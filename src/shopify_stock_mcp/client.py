"""Minimal Shopify GraphQL Admin API client that can only send the queries in queries.ALLOWED."""

from __future__ import annotations

import asyncio
import math
import os
import re
from typing import Any

import httpx

from . import queries

DEFAULT_API_VERSION = "2026-10"
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]*\.myshopify\.com")
_VERSION = re.compile(r"\d{4}-\d{2}|unstable")
_SCOPE = re.compile(r"\b(?:read|write)_[a-z_]+")


class ShopifyError(Exception):
    """A failure with a message that is safe to show to a model (never contains the token)."""


class MissingScope(ShopifyError):
    pass


class LocationNamesDenied(ShopifyError):
    """Only the location name fields were refused; the query can be repeated with ids."""


def _number_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _settings() -> tuple[str, str]:
    """Return (endpoint URL, token), read from the environment on every call."""
    domain = os.environ.get("SHOPIFY_STORE_DOMAIN", "").strip().lower()
    domain = domain.removeprefix("https://").rstrip("/")
    token = os.environ.get("SHOPIFY_ACCESS_TOKEN", "").strip()
    if not domain or not token:
        raise ShopifyError("Set SHOPIFY_STORE_DOMAIN (your-store.myshopify.com) and SHOPIFY_ACCESS_TOKEN.")
    # The token is sent to this host, so only real myshopify.com domains are accepted.
    if not _DOMAIN.fullmatch(domain):
        raise ShopifyError("SHOPIFY_STORE_DOMAIN must look like your-store.myshopify.com.")
    if not (token.isascii() and token.isprintable()):
        raise ShopifyError("SHOPIFY_ACCESS_TOKEN contains characters that cannot be sent in a header.")
    version = os.environ.get("SHOPIFY_API_VERSION", DEFAULT_API_VERSION).strip()
    if not _VERSION.fullmatch(version):
        raise ShopifyError("SHOPIFY_API_VERSION must look like 2026-10.")
    return f"https://{domain}/admin/api/{version}/graphql.json", token


def _throttle_wait(payload: dict[str, Any]) -> float:
    cost = (payload.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    try:
        missing = float(cost["requestedQueryCost"]) - float(status["currentlyAvailable"])
        return max(1.0, math.ceil(missing / float(status["restoreRate"])))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 2.0


class ShopifyClient:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._loop is not loop:
            self._loop = loop
            # Redirects stay off so the token header is never replayed to another host.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(_number_env("SHOPIFY_TIMEOUT", 30.0), connect=10.0),
                headers={"Accept": "application/json", "User-Agent": "shopify-stock-mcp/0.1"},
                follow_redirects=False,
            )
        return self._client

    async def query(self, document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one allow-listed query and return `data`. This is the only HTTP call in the package."""
        queries.assert_query_only(document)
        if document not in queries.ALLOWED:
            raise queries.ReadOnlyViolation("Refused: this document is not one of the server's built-in queries.")
        url, token = _settings()
        retries = max(0, int(_number_env("SHOPIFY_RETRIES", 2)))
        max_wait = _number_env("SHOPIFY_MAX_WAIT", 10.0)
        for attempt in range(retries + 1):
            last = attempt >= retries
            try:
                resp = await self._http().post(
                    url,
                    json={"query": document, "variables": variables or {}},
                    headers={"X-Shopify-Access-Token": token},
                )
            except httpx.HTTPError as exc:
                if not last:
                    await asyncio.sleep(min(2.0**attempt, max_wait))
                    continue
                # Only the exception type: its text is not under our control.
                raise ShopifyError(f"Could not reach Shopify ({type(exc).__name__}). Retry later.") from None

            if resp.status_code == 429 or resp.status_code >= 500:
                try:
                    wait = float(resp.headers.get("Retry-After", 2.0**attempt))
                except ValueError:
                    wait = 2.0**attempt
                if not last and wait <= max_wait:
                    await asyncio.sleep(wait)
                    continue
                if resp.status_code == 429:
                    raise ShopifyError(f"Shopify is throttling requests (HTTP 429). Retry in about {math.ceil(wait)} s.")
                raise ShopifyError(f"Shopify returned HTTP {resp.status_code}. Retry later.")
            self._check_status(resp.status_code)

            try:
                payload = resp.json()
                errors = payload.get("errors") or []
            except (ValueError, AttributeError):
                raise ShopifyError(f"Shopify returned an unreadable answer (HTTP {resp.status_code}).") from None
            if not errors:
                if not isinstance(payload.get("data"), dict):
                    raise ShopifyError("Shopify returned no data.")
                return payload["data"]

            if isinstance(errors, str):
                errors = [{"message": errors}]
            codes = {(e.get("extensions") or {}).get("code") for e in errors}
            if "THROTTLED" in codes:
                wait = _throttle_wait(payload)
                if not last and wait <= max_wait:
                    await asyncio.sleep(wait)
                    continue
                raise ShopifyError(f"Shopify is throttling requests (query cost limit). Retry in about {math.ceil(wait)} s.")
            self._raise_errors(errors, token)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _check_status(status: int) -> None:
        messages = {
            401: "Shopify rejected the token (HTTP 401). It is wrong, revoked or expired; client-credentials tokens "
                 "last 24 hours. Set a fresh SHOPIFY_ACCESS_TOKEN and restart the server.",
            402: "The store is frozen or has an unpaid bill (HTTP 402).",
            403: "Shopify refused the request (HTTP 403). Check the app is installed on this store and has the scopes.",
            404: "Store or API version not found (HTTP 404). Check SHOPIFY_STORE_DOMAIN and SHOPIFY_API_VERSION.",
            423: "The store is locked (HTTP 423).",
        }
        if status != 200:
            raise ShopifyError(messages.get(status, f"Shopify returned HTTP {status}."))

    @staticmethod
    def _raise_errors(errors: list[dict[str, Any]], token: str) -> None:
        denied = [e for e in errors if (e.get("extensions") or {}).get("code") == "ACCESS_DENIED"]
        if denied:
            paths = [e.get("path") or [] for e in denied]
            if len(denied) == len(errors) and all("location" in p and p[-1] != "location" for p in paths):
                raise LocationNamesDenied("Location names need the read_locations scope.")
            scopes: set[str] = set()
            for e in denied:
                text = f"{(e.get('extensions') or {}).get('requiredAccess', '')} {e.get('message', '')}"
                scopes.update(_SCOPE.findall(text))
            needed = ", ".join(sorted(scopes)) or "read_products and read_inventory"
            field = ".".join(str(p) for p in paths[0]) or "a requested field"
            raise MissingScope(
                f"Missing access scope: {needed} (refused on {field}). Add it to the app, approve the new version "
                "on the store, then get a new token."
            )
        text = "; ".join(str(e.get("message", "unknown error")) for e in errors[:3])
        raise ShopifyError(f"Shopify GraphQL error: {text.replace(token, '[token]')[:500]}")
