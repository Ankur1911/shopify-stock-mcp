"""All HTTP is mocked. The response shapes are hand-written from the public API documentation."""

import json
import logging
import pathlib

import httpx
import pytest
import respx
from mcp import Client

import shopify_stock_mcp
from shopify_stock_mcp import queries, server
from shopify_stock_mcp.client import ShopifyClient

TOKEN = "shpat_TEST_secret_0123456789"
URL = "https://demo-store.myshopify.com/admin/api/2026-10/graphql.json"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SHOPIFY_STORE_DOMAIN", "demo-store.myshopify.com")
    monkeypatch.setenv("SHOPIFY_ACCESS_TOKEN", TOKEN)
    for name in ("SHOPIFY_API_VERSION", "SHOPIFY_RETRIES", "SHOPIFY_MAX_WAIT", "SHOPIFY_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sleeps(monkeypatch):
    waited = []

    async def fake(seconds):
        waited.append(seconds)

    monkeypatch.setattr("shopify_stock_mcp.client.asyncio.sleep", fake)
    return waited


@pytest.fixture
def api():
    with respx.mock(assert_all_called=False) as router:
        yield router.post(URL)


async def call(tool, args=None):
    async with Client(server.mcp) as c:
        return await c.call_tool(tool, args or {})


def text(result):
    return "".join(x.text for x in result.content)


def data(result):
    assert not result.is_error, text(result)
    return json.loads(text(result))


def ok(payload):
    return httpx.Response(200, json={"data": payload})


def sent(route, i=-1):
    return json.loads(route.calls[i].request.content)


def level(location, name="", **quantities):
    where = {"id": f"gid://shopify/Location/{location}"}
    if name:
        where["name"] = name
    return {"location": where, "quantities": [{"name": k, "quantity": v} for k, v in quantities.items()]}


def variant(vid=11, sku="TEE-M", levels=(), tracked=True, more=None):
    return {
        "id": f"gid://shopify/ProductVariant/{vid}", "title": "M", "sku": sku, "barcode": "400000000001",
        "product": {"id": "gid://shopify/Product/1", "title": "Tee", "handle": "tee", "status": "ACTIVE"},
        "inventoryItem": {
            "id": f"gid://shopify/InventoryItem/{vid}", "tracked": tracked,
            "inventoryLevels": {"nodes": list(levels), "pageInfo": {"hasNextPage": bool(more), "endCursor": more}},
        },
    }


def found(*nodes, more=None):
    return ok({"productVariants": {"nodes": list(nodes), "pageInfo": {"hasNextPage": bool(more), "endCursor": more}}})


TWO = (
    level(1, "Berlin", available=4, on_hand=6, committed=2, incoming=0),
    level(2, "Hamburg", available=3, on_hand=3, committed=0, incoming=10),
)


# stock

async def test_stock_by_sku_per_location_and_total(api):
    api.mock(return_value=found(variant(levels=TWO), variant(12, "TEE-M-LONG", TWO)))
    out = data(await call("get_stock", {"sku": "tee-m"}))
    assert out["variant_count"] == 1  # the tokenised near-match is dropped
    v = out["variants"][0]
    assert v["total"] == {"available": 7, "on_hand": 9, "committed": 2, "incoming": 10}
    assert [r["location"] for r in v["locations"]] == ["Berlin", "Hamburg"]
    body = sent(api)
    assert body["variables"]["query"] == 'sku:"tee-m"'
    assert body["variables"]["names"] == ["available", "on_hand", "committed", "incoming"]
    assert api.calls[0].request.headers["X-Shopify-Access-Token"] == TOKEN


async def test_search_value_is_quoted(api):
    api.mock(return_value=found(variant(sku='A" OR sku:*', levels=TWO)))
    data(await call("get_stock", {"sku": 'A" OR sku:*'}))
    assert sent(api)["variables"]["query"] == 'sku:"A\\" OR sku:*"'


async def test_location_filter_recomputes_total(api):
    api.mock(return_value=found(variant(levels=TWO)))
    out = data(await call("get_stock", {"sku": "TEE-M", "location": "hamburg"}))
    assert out["variants"][0]["total"]["available"] == 3
    assert "hamburg" in out["totals_cover"]
    result = await call("get_stock", {"sku": "TEE-M", "location": "Paris"})
    assert result.is_error and "Berlin" in text(result)


async def test_levels_are_paged_before_totalling(api):
    api.mock(side_effect=[
        found(variant(levels=[TWO[0]], more="c1")),
        ok({"inventoryItem": {"inventoryLevels": {"nodes": [TWO[1]], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}),
    ])
    out = data(await call("get_stock", {"sku": "TEE-M"}))
    assert out["variants"][0]["total"]["on_hand"] == 9
    assert sent(api)["variables"]["levelsAfter"] == "c1"


async def test_product_by_handle_lists_variants_and_pages(api):
    product = {"variants": {"nodes": [variant(levels=TWO), variant(12, "TEE-L", TWO, tracked=False)],
                            "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}
    api.mock(return_value=ok({"product": product}))
    out = data(await call("get_stock", {"product": "tee"}))
    assert out["total_all_listed_variants"]["available"] == 14
    assert out["next_cursor"] == "next"
    assert "does not track" in out["variants"][1]["note"]
    assert sent(api)["variables"]["handle"] == "tee"


async def test_product_by_numeric_id(api):
    api.mock(return_value=ok({"product": None}))
    result = await call("get_stock", {"product": "99"})
    assert result.is_error and "Unknown product" in text(result)
    assert sent(api)["variables"]["id"] == "gid://shopify/Product/99"


@pytest.mark.parametrize("args,reply", [
    ({"sku": "NOPE"}, found()),
    ({"barcode": "000"}, found()),
    ({"product": "nope"}, ok({"product": None})),
    ({"variant_id": "5"}, ok({"productVariant": None})),
])
async def test_unknown_product(api, args, reply):
    api.mock(return_value=reply)
    result = await call("get_stock", args)
    assert result.is_error and "Unknown product" in text(result)


@pytest.mark.parametrize("args", [
    {}, {"sku": "a", "barcode": "b"}, {"sku": "a", "quantity_names": ["sold"]}, {"variant_id": "abc"},
])
async def test_bad_arguments_send_nothing(api, args):
    assert (await call("get_stock", args)).is_error
    assert not api.called


# search and access

async def test_search_products(api):
    node = {"id": "gid://shopify/Product/1", "title": "Tee", "handle": "tee", "status": "ACTIVE", "vendor": "Acme",
            "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/11", "title": "M", "sku": "TEE-M",
                                    "barcode": None, "price": "19.00", "inventoryQuantity": 7}],
                         "pageInfo": {"hasNextPage": False}}}
    api.mock(return_value=ok({"products": {"nodes": [node], "pageInfo": {"hasNextPage": False, "endCursor": "x"}}}))
    out = data(await call("search_products", {"query": "tee"}))
    assert out["products"][0]["variants"][0]["sellable_quantity"] == 7
    assert "next_cursor" not in out


async def test_check_access_warns_about_write_scopes(api):
    api.mock(return_value=ok({
        "shop": {"name": "Demo", "myshopifyDomain": "demo-store.myshopify.com"},
        "currentAppInstallation": {"accessScopes": [{"handle": "write_products"}]},
    }))
    out = data(await call("check_access"))
    assert out["missing_required_scopes"] == ["read_inventory"]
    assert out["location_names"] is False and "write_products" in out["warning"]


# scopes

def denied(path, scope):
    return {"message": f"Access denied for {path[-1]} field. Required access: `{scope}` access scope.",
            "path": path, "extensions": {"code": "ACCESS_DENIED", "requiredAccess": f"`{scope}` access scope."}}


async def test_missing_scope_is_named(api):
    api.mock(return_value=httpx.Response(200, json={
        "data": None, "errors": [denied(["productVariants", "nodes", 0, "inventoryItem"], "read_inventory")]}))
    result = await call("get_stock", {"sku": "TEE-M"})
    assert result.is_error and "Missing access scope: read_inventory" in text(result)


async def test_location_names_fall_back_to_ids(api):
    refusal = denied(["productVariants", "nodes", 0, "inventoryItem", "inventoryLevels", "nodes", 0, "location", "name"],
                     "read_locations")
    api.mock(side_effect=[
        httpx.Response(200, json={"data": None, "errors": [refusal]}),
        found(variant(levels=[level(1, available=4, on_hand=4, committed=0, incoming=0)])),
    ])
    out = data(await call("get_stock", {"sku": "TEE-M"}))
    assert out["variants"][0]["locations"][0] == {
        "location_id": "1", "available": 4, "on_hand": 4, "committed": 0, "incoming": 0}
    assert "read_locations" in out["location_names"]
    assert "location { id name }" in sent(api, 0)["query"]
    assert "location { id }" in sent(api, 1)["query"]


# throttling and HTTP failures

def throttled():
    return httpx.Response(200, json={
        "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
        "extensions": {"cost": {"requestedQueryCost": 400,
                                "throttleStatus": {"currentlyAvailable": 100, "restoreRate": 100}}},
    })


async def test_throttled_waits_then_succeeds(api, sleeps):
    api.mock(side_effect=[throttled(), found(variant(levels=TWO))])
    data(await call("get_stock", {"sku": "TEE-M"}))
    assert sleeps == [3]


async def test_throttled_gives_up_with_advice(api, sleeps):
    api.mock(return_value=throttled())
    result = await call("get_stock", {"sku": "TEE-M"})
    assert result.is_error and "throttling" in text(result) and "3 s" in text(result)
    assert api.call_count == 3


async def test_http_429_with_long_retry_after_is_not_slept(api, sleeps):
    api.mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    result = await call("get_stock", {"sku": "TEE-M"})
    assert result.is_error and "60 s" in text(result)
    assert sleeps == [] and api.call_count == 1


@pytest.mark.parametrize("status,expected", [(401, "24 hours"), (404, "SHOPIFY_STORE_DOMAIN"), (302, "HTTP 302")])
async def test_http_errors(api, status, expected):
    api.mock(return_value=httpx.Response(status, headers={"Location": "https://elsewhere.example/"}))
    result = await call("check_access")
    assert result.is_error and expected in text(result)
    assert api.call_count == 1


# the token

async def test_token_never_logged_or_echoed(api, sleeps, caplog):
    caplog.set_level(logging.DEBUG)
    api.mock(side_effect=[
        httpx.Response(200, json={"errors": [{"message": f"bad value {TOKEN}"}]}),
        httpx.ConnectError(TOKEN), httpx.ConnectError(TOKEN), httpx.ConnectError(TOKEN),
        httpx.Response(401, text=TOKEN),
    ])
    for _ in range(3):
        result = await call("check_access")
        assert result.is_error and TOKEN not in text(result)
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("domain", ["", "evil.example", "demo-store.myshopify.com.evil.example",
                                    "demo-store.myshopify.com@evil.example", "evil.example/x.myshopify.com"])
async def test_token_only_goes_to_myshopify(monkeypatch, domain):
    monkeypatch.setenv("SHOPIFY_STORE_DOMAIN", domain)
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=ok({}))
        assert (await call("check_access")).is_error
        assert not route.called


async def test_missing_token(monkeypatch, api):
    monkeypatch.delenv("SHOPIFY_ACCESS_TOKEN")
    result = await call("check_access")
    assert result.is_error and "SHOPIFY_ACCESS_TOKEN" in text(result)
    assert not api.called


# read-only guarantees

@pytest.mark.parametrize("document", [
    'mutation { productDelete(input: {id: "1"}) { deletedProductId } }',
    "  # query\n mutation M { x }",
    "query A { shop { name } } mutation B { x }",
    "query A { shop { name } }\nmutation B { x }",
    "fragment F on Shop { name } mutation B { x }",
    "subscription S { x }",
    "{ shop { name } }",
    'query A($s: String = "}") { shop { name } } mutation B { x }',
    "query A { shop { name } } query B { shop { name } }",
])
async def test_non_queries_are_never_sent(api, document):
    with pytest.raises(queries.ReadOnlyViolation):
        await ShopifyClient().query(document)
    assert not api.called


async def test_unlisted_query_is_never_sent(api):
    with pytest.raises(queries.ReadOnlyViolation):
        await ShopifyClient().query("query Orders { orders(first: 1) { nodes { id } } }")
    assert not api.called


def test_every_shipped_document_is_a_query():
    assert len(queries.ALLOWED) == 12
    for document in queries.ALLOWED:
        queries.assert_query_only(document)
        assert "mutation" not in document.lower()


def test_one_http_call_site_and_no_mutation_text():
    sources = {p.name: p.read_text() for p in pathlib.Path(shopify_stock_mcp.__file__).parent.glob("*.py")}
    calls = [(name, line.strip()) for name, src in sources.items() for line in src.splitlines()
             if any(f".{m}(" in line for m in ("post", "put", "patch", "delete", "request", "send", "stream"))
             and "http" in line.lower()]
    assert calls == [("client.py", "resp = await self._http().post(")]
    assert [n for n, s in sources.items() if "httpx.AsyncClient(" in s] == ["client.py"]
    for name, src in sources.items():
        assert "mutation" not in src.lower(), name


async def test_tools_are_annotated_read_only():
    async with Client(server.mcp) as c:
        listed = (await c.list_tools()).tools
    assert {t.name for t in listed} == {"get_stock", "search_products", "check_access"}
    assert all(t.annotations.read_only_hint for t in listed)
