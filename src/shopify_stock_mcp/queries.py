"""Every GraphQL document this server is able to send, and the guard that keeps them read-only.

The client refuses any document that is not in ALLOWED, and ALLOWED is checked with
assert_query_only when this module is imported.
"""

from __future__ import annotations

import re


class ReadOnlyViolation(Exception):
    """Raised before anything is sent if a document is not a known, pure query."""


_IGNORED = re.compile(r'"""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*', re.DOTALL)
_TOKEN = re.compile(r"[{}()]|[_A-Za-z][_0-9A-Za-z]*")


def assert_query_only(document: str) -> None:
    """Accept a document only if every top-level definition is a `query` (or a `fragment`)."""
    depth = 0
    in_definition = False
    queries = 0
    for token in _TOKEN.findall(_IGNORED.sub(" ", document)):
        if depth == 0 and not in_definition:
            # First token of a definition. A bare "{" is GraphQL's query shorthand; it is refused too.
            if token not in ("query", "fragment"):
                raise ReadOnlyViolation(f"Refused: only GraphQL queries can be sent, found {token!r}.")
            queries += token == "query"
            in_definition = True
        if token in ("{", "("):
            depth += 1
        elif token in ("}", ")"):
            depth -= 1
            if depth < 0:
                raise ReadOnlyViolation("Refused: unbalanced GraphQL document.")
            if depth == 0 and token == "}":
                in_definition = False
    if depth or in_definition or queries != 1:
        raise ReadOnlyViolation("Refused: expected exactly one complete GraphQL query.")


ACCESS = """
query Access {
  shop { name myshopifyDomain }
  currentAppInstallation { accessScopes { handle } }
}
"""

SEARCH_PRODUCTS = """
query SearchProducts($query: String!, $first: Int!, $after: String) {
  products(first: $first, after: $after, query: $query) {
    nodes {
      id title handle status vendor
      variants(first: 10) {
        nodes { id title sku barcode price inventoryQuantity }
        pageInfo { hasNextPage }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_LEVELS = """
  inventoryLevels(first: $levels, after: $levelsAfter) {
    nodes {
      location { %(location)s }
      quantities(names: $names) { name quantity }
    }
    pageInfo { hasNextPage endCursor }
  }
"""

_VARIANT = """
fragment StockVariant on ProductVariant {
  id title sku barcode
  product { id title handle status }
  inventoryItem {
    id tracked
    %(levels)s
  }
}
"""


def _stock_queries(location: str) -> dict[str, str]:
    levels = _LEVELS % {"location": location}
    fragment = _VARIANT % {"levels": levels}
    header = "$names: [String!]!, $levels: Int!, $levelsAfter: String"
    product = """
    id title handle status
    variants(first: $first, after: $after) {
      nodes { ...StockVariant }
      pageInfo { hasNextPage endCursor }
    }
    """
    return {
        "variants_by_search": (
            f"query VariantsBySearch($query: String!, $first: Int!, $after: String, {header}) {{\n"
            "  productVariants(first: $first, after: $after, query: $query) {\n"
            "    nodes { ...StockVariant }\n    pageInfo { hasNextPage endCursor }\n  }\n}\n" + fragment
        ),
        "variant_by_id": f"query VariantById($id: ID!, {header}) {{\n  productVariant(id: $id) {{ ...StockVariant }}\n}}\n" + fragment,
        "product_by_id": (
            f"query ProductById($id: ID!, $first: Int!, $after: String, {header}) {{\n  product(id: $id) {{{product}}}\n}}\n"
            + fragment
        ),
        "product_by_handle": (
            f"query ProductByHandle($handle: String!, $first: Int!, $after: String, {header}) {{\n"
            f"  product: productByIdentifier(identifier: {{handle: $handle}}) {{{product}}}\n}}\n" + fragment
        ),
        "more_levels": (
            f"query MoreLevels($id: ID!, {header}) {{\n  inventoryItem(id: $id) {{{levels}}}\n}}\n"
        ),
    }


# Location names need read_locations; the id alone is readable with read_inventory.
NAMED = _stock_queries("id name")
ID_ONLY = _stock_queries("id")

ALLOWED: frozenset[str] = frozenset({ACCESS, SEARCH_PRODUCTS, *NAMED.values(), *ID_ONLY.values()})

for _document in ALLOWED:
    assert_query_only(_document)
