# shopify-stock-mcp

A small, read-only [Model Context Protocol](https://modelcontextprotocol.io) server that answers product and stock questions about **your own** Shopify store through the [GraphQL Admin API](https://shopify.dev/docs/api/admin-graphql): "how many of SKU TEE-M do we have, and where?"

Shopify's [Storefront Catalog MCP](https://shopify.dev/docs/agents/catalog/storefront-catalog) is meant for shoppers, and its documented responses report availability as true or false. This server returns counts, per location and in total, to the store owner. Broader Admin API servers exist that also handle orders, customers or writes; this one only does product and stock lookup.

> **Status: not yet run against a live store.** It is tested with mocked, hand-written responses, and its queries were validated offline against the 2026-01 Admin API schema. The default API version is 2026-10, and neither that version nor the authentication steps below have been exercised for real. Check a few figures against your Shopify admin before relying on it.

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Ankur1911/shopify-stock-mcp && cd shopify-stock-mcp
uv sync
```

### 1. Create an app and get a token

Custom apps can no longer be newly created in the store admin; use the [Dev Dashboard](https://shopify.dev/docs/apps/build/dev-dashboard/create-apps-using-dev-dashboard).

1. Create an app and give its version these Admin API scopes: `read_products`, `read_inventory`. Add `read_locations` if you want location names (see below). Add no write scopes.
2. Release the version and install the app on your store.
3. For an app and store in the same organisation, exchange the client ID and secret for a token with the [client credentials grant](https://shopify.dev/docs/apps/build/dev-dashboard/get-api-access-tokens). It is one form-encoded request:

```http
POST https://YOUR-STORE.myshopify.com/admin/oauth/access_token
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials&client_id=YOUR_CLIENT_ID&client_secret=YOUR_CLIENT_SECRET
```

The `access_token` field of the answer is the token.

**These tokens expire after 24 hours.** The server does not renew them (it never sees your client secret), so fetch a new one and restart the server, for example from a small launch script. A token from another grant type works the same way if you already have one.

### 2. Add it to an MCP client

```json
{
  "mcpServers": {
    "shopify-stock": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/shopify-stock-mcp", "shopify-stock-mcp"],
      "env": {
        "SHOPIFY_STORE_DOMAIN": "your-store.myshopify.com",
        "SHOPIFY_ACCESS_TOKEN": "paste-the-token-here"
      }
    }
  }
}
```

Keep that config file private, or set the two variables in the environment that starts the client. The server uses stdio only.

## Scopes and location names

| Scope | Needed for |
|---|---|
| `read_products` | product and variant search |
| `read_inventory` | stock quantities and location ids |
| `read_locations` (optional) | location names |

With only the first two, stock is still reported per location, but each location is identified by its numeric id, because Shopify [limits other location fields](https://shopify.dev/changelog/location-id-queryable-with-inventory-scopes) to `read_locations`. The server notices the refusal and repeats the query without names.

## Tools

| Tool | What it returns |
|---|---|
| `get_stock` | For one `sku`, `barcode`, `product` (id or handle) or `variant_id`: each variant's total and per-location quantities. Defaults to `available`, `on_hand`, `committed`, `incoming`; `reserved`, `damaged`, `safety_stock` and `quality_control` can be requested. Optional `location` filter. |
| `search_products` | Products matching a text or Shopify search query, with variants, SKUs, barcodes, prices and the single sellable quantity. |
| `check_access` | The connected store, the token's scopes, missing required scopes, and a warning if any write scope is present. |

Errors name the problem: a missing scope, a rejected or expired token, throttling (with a suggested wait), or an unknown product.

## Read-only by construction

- The package contains only a fixed set of GraphQL queries. No tool accepts GraphQL from the caller.
- Before any request, the document must pass a check that it is a single `query`, and must be one of the built-in documents. Tests confirm that write operations are rejected before any HTTP traffic.
- There is one HTTP call site, redirects are off, and the token is only sent to a `*.myshopify.com` host.
- The token is read from `SHOPIFY_ACCESS_TOKEN` and is not logged or included in error messages.

Read-only scopes on the app are still your strongest safeguard.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SHOPIFY_STORE_DOMAIN` | required | `your-store.myshopify.com` |
| `SHOPIFY_ACCESS_TOKEN` | required | Admin API access token |
| `SHOPIFY_API_VERSION` | `2026-10` | Admin API version |
| `SHOPIFY_TIMEOUT` | `30` | Request timeout in seconds |
| `SHOPIFY_RETRIES` | `2` | Retries on throttling, server errors and network failures |
| `SHOPIFY_MAX_WAIT` | `10` | Longest single wait in seconds; a longer one is reported to the caller instead |

## Limits

- One store per server process.
- Only active locations are listed. `incoming` stock is not part of `on_hand`.
- `get_stock` handles 10 variants per page; for larger products the totals cover one page and a cursor is returned.
- Up to 510 locations are read per variant; beyond that the result is marked incomplete.
- SKU and barcode lookups match the whole value, ignoring case.
- Query costs have not been measured against a live store.
- Product titles and other store text are passed to the model as data; treat them as untrusted if others can edit your catalogue.

## Development

```bash
uv sync
uv run pytest
```

Tests use `respx`; no network or store is needed.

## Licence

MIT. Author: Ankur Kapuriya. Not affiliated with or endorsed by Shopify.
