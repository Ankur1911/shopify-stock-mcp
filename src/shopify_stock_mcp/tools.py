"""Turn a few GraphQL queries into compact answers about products and stock."""

from __future__ import annotations

import re
from typing import Any

from . import queries
from .client import LocationNamesDenied, ShopifyClient, ShopifyError

QUANTITY_NAMES = (
    "available", "on_hand", "committed", "incoming", "reserved", "damaged", "safety_stock", "quality_control",
)
DEFAULT_NAMES = ("available", "on_hand", "committed", "incoming")
VARIANTS_PER_PAGE = 10
LEVELS_PER_VARIANT = 10
MORE_LEVELS_PER_PAGE = 50
MAX_LEVEL_PAGES = 10

NAMES_HINT = "Location names are hidden: grant the optional read_locations scope to see them."


def _short(gid: str) -> str:
    return gid.rsplit("/", 1)[-1]


def _gid(value: str, kind: str) -> str:
    match = re.fullmatch(rf"(?:gid://shopify/{kind}/)?(\d+)", value.strip())
    if not match:
        raise ShopifyError(f"{value!r} is not a {kind} id. Pass the number or gid://shopify/{kind}/<number>.")
    return f"gid://shopify/{kind}/{match.group(1)}"


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def check_access(client: ShopifyClient) -> dict[str, Any]:
    data = await client.query(queries.ACCESS)
    scopes = sorted(s["handle"] for s in data["currentAppInstallation"]["accessScopes"])

    def has(scope: str) -> bool:  # a write scope includes the matching read scope
        return scope in scopes or scope.replace("read_", "write_") in scopes

    result: dict[str, Any] = {
        "shop": data["shop"]["name"],
        "domain": data["shop"]["myshopifyDomain"],
        "scopes": scopes,
        "missing_required_scopes": [s for s in ("read_products", "read_inventory") if not has(s)],
        "location_names": has("read_locations"),
    }
    write = [s for s in scopes if s.startswith("write_")]
    if write:
        result["warning"] = (
            f"The token has write scopes ({', '.join(write)}). This server never writes, but a read-only token is safer."
        )
    return result


async def search_products(client: ShopifyClient, query: str, limit: int = 10, cursor: str | None = None) -> dict[str, Any]:
    if not query.strip():
        raise ShopifyError("Give a search term.")
    data = await client.query(queries.SEARCH_PRODUCTS, {"query": query.strip(), "first": limit, "after": cursor})
    connection = data["products"]
    products = []
    for node in connection["nodes"]:
        product = {
            "product_id": _short(node["id"]),
            "title": node["title"],
            "handle": node["handle"],
            "status": node["status"],
            "vendor": node["vendor"],
            "variants": [
                {
                    "variant_id": _short(v["id"]),
                    "title": v["title"],
                    "sku": v["sku"],
                    "barcode": v["barcode"],
                    "price": v["price"],
                    "sellable_quantity": v["inventoryQuantity"],
                }
                for v in node["variants"]["nodes"]
            ],
        }
        if node["variants"]["pageInfo"]["hasNextPage"]:
            product["more_variants"] = "Only the first 10 are listed; get_stock with this product_id pages through all."
        products.append(product)
    result: dict[str, Any] = {"count": len(products), "products": products}
    if connection["pageInfo"]["hasNextPage"]:
        result["next_cursor"] = connection["pageInfo"]["endCursor"]
    if not products:
        result["note"] = f"No product matches {query.strip()!r}."
    return result


class _Stock:
    """One get_stock call. Falls back to id-only location queries if names are refused."""

    def __init__(self, client: ShopifyClient, names: list[str]) -> None:
        self.client = client
        self.names = names
        self.documents = queries.NAMED

    async def query(self, key: str, levels: int = LEVELS_PER_VARIANT, **variables: Any) -> dict[str, Any]:
        variables = {"names": self.names, "levels": levels, "levelsAfter": None, **variables}
        try:
            return await self.client.query(self.documents[key], variables)
        except LocationNamesDenied:
            self.documents = queries.ID_ONLY
            return await self.client.query(self.documents[key], variables)

    async def variant(self, node: dict[str, Any]) -> dict[str, Any]:
        item = node["inventoryItem"]
        connection = item["inventoryLevels"]
        levels = list(connection["nodes"])
        pages = 0
        while connection["pageInfo"]["hasNextPage"] and pages < MAX_LEVEL_PAGES:
            data = await self.query(
                "more_levels", MORE_LEVELS_PER_PAGE, id=item["id"], levelsAfter=connection["pageInfo"]["endCursor"],
            )
            connection = data["inventoryItem"]["inventoryLevels"]
            levels += connection["nodes"]
            pages += 1

        totals = dict.fromkeys(self.names, 0)
        locations = []
        for level in levels:
            row: dict[str, Any] = {"location_id": _short(level["location"]["id"])}
            if level["location"].get("name") is not None:
                row["location"] = level["location"]["name"]
            for quantity in level["quantities"]:
                row[quantity["name"]] = quantity["quantity"]
                totals[quantity["name"]] += quantity["quantity"]
            locations.append(row)

        result: dict[str, Any] = {
            "variant_id": _short(node["id"]),
            "variant": node["title"],
            "sku": node["sku"],
            "barcode": node["barcode"],
            "product_id": _short(node["product"]["id"]),
            "product": node["product"]["title"],
            "product_status": node["product"]["status"],
            "tracked": item["tracked"],
            "total": totals,
            "locations": locations,
        }
        if not item["tracked"]:
            result["note"] = "Shopify does not track inventory for this variant, so these numbers do not limit sales."
        elif not locations:
            result["note"] = "This variant is not stocked at any active location."
        if connection["pageInfo"]["hasNextPage"]:
            result["incomplete"] = "Too many locations to read them all; the totals are partial."
        return result


async def get_stock(
    client: ShopifyClient,
    sku: str | None = None,
    barcode: str | None = None,
    product: str | None = None,
    variant_id: str | None = None,
    location: str | None = None,
    quantity_names: list[str] | None = None,
    cursor: str | None = None,
) -> dict[str, Any]:
    given = {k: v.strip() for k, v in
             {"sku": sku, "barcode": barcode, "product": product, "variant_id": variant_id}.items() if v and v.strip()}
    if len(given) != 1:
        raise ShopifyError("Give exactly one of sku, barcode, product (id or handle) or variant_id.")
    [(kind, value)] = given.items()
    names = list(dict.fromkeys(quantity_names or DEFAULT_NAMES))
    unknown = [n for n in names if n not in QUANTITY_NAMES]
    if unknown:
        raise ShopifyError(f"Unknown quantity name(s) {unknown}. Valid: {', '.join(QUANTITY_NAMES)}.")

    stock = _Stock(client, names)
    paging = {"first": VARIANTS_PER_PAGE, "after": cursor}
    page: dict[str, Any] = {}
    if kind in ("sku", "barcode"):
        data = await stock.query("variants_by_search", query=f"{kind}:{_quoted(value)}", **paging)
        connection = data["productVariants"]
        page = connection["pageInfo"]
        # Shopify search is tokenised, so keep exact matches only.
        nodes = [n for n in connection["nodes"] if (n[kind] or "").casefold() == value.casefold()]
        if not nodes and not page["hasNextPage"]:
            raise ShopifyError(f"Unknown product: no variant has {kind} {value!r}. Try search_products.")
    elif kind == "variant_id":
        data = await stock.query("variant_by_id", id=_gid(value, "ProductVariant"))
        if data["productVariant"] is None:
            raise ShopifyError(f"Unknown product: no variant with id {value!r}. Try search_products.")
        nodes = [data["productVariant"]]
    else:
        if value.isdigit() or value.startswith("gid://"):
            data = await stock.query("product_by_id", id=_gid(value, "Product"), **paging)
        else:
            data = await stock.query("product_by_handle", handle=value, **paging)
        if data["product"] is None:
            raise ShopifyError(f"Unknown product: nothing has the id or handle {value!r}. Try search_products.")
        nodes = data["product"]["variants"]["nodes"]
        page = data["product"]["variants"]["pageInfo"]

    variants = [await stock.variant(n) for n in nodes]

    if location:
        wanted = location.strip().casefold().removeprefix("gid://shopify/location/")
        known: set[str] = set()
        matched = False
        for variant in variants:
            rows = variant["locations"]
            known.update(r.get("location", r["location_id"]) for r in rows)
            keep = [r for r in rows if wanted in (r["location_id"], r.get("location", "").casefold())]
            matched = matched or bool(keep)
            variant["locations"] = keep
            variant["total"] = {n: sum(r.get(n, 0) for r in keep) for n in names}
            if rows and not keep:
                variant["note"] = f"Not stocked at {location!r}."
        if variants and known and not matched:
            raise ShopifyError(f"No stock record at location {location!r}. These variants are stocked at: {sorted(known)}."
                               + (f" {NAMES_HINT}" if stock.documents is queries.ID_ONLY else ""))

    result: dict[str, Any] = {"variant_count": len(variants), "variants": variants}
    if location:
        result["totals_cover"] = f"only location {location!r}"
    if len(variants) > 1:
        result["total_all_listed_variants"] = {n: sum(v["total"][n] for v in variants) for n in names}
    if page.get("hasNextPage"):
        result["next_cursor"] = page["endCursor"]
        result["note"] = "More variants exist; totals here cover only this page. Pass cursor=next_cursor."
    if stock.documents is queries.ID_ONLY:
        result["location_names"] = NAMES_HINT
    return result
