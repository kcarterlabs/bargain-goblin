"""Shopify stores, through the storefront's predictive search (`/search/suggest.json`).

Inspected 2026-11-28 on altatechnologies.com and savemyserver.com (plan.md "Second survey"):

- `/search/suggest.json` answers both stores with products including `price`, `available`,
  `tags` and, on stores that expose them, `variants` (title, price, available, id). It is the
  only source used: `/products/<handle>.json` returned HTTP 429 on the first request at both
  stores, and `/products.json` is the whole catalog (too heavy to poll).
- One query per product serves `discover` and `check` (cached for a few minutes), like eBay.
  Results are capped at 10 per query, so a tracked listing that drops out of them is reported
  as `unknown_availability`, never as out of stock.
- A product with variants becomes one listing per variant: Alta sells GPUs as variants of
  "Video cards and accelerators", so identity is matched on "<product> - <variant>".
- A price of 0.00 means "request a quote" (Alta lists many items that way): price unknown.
- Shopify has no condition field. Explicit title words decide it; otherwise the retailer's
  configured `default_condition`; otherwise unknown (never qualifies). Shipping is AVAILABLE
  only for a store configured `online_only` (it has no counter); otherwise unknown.

A store is one REGISTRY entry naming its base URL (adapters/base.py).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from bargain_goblin.adapters.base import ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.models import (
    Availability,
    Condition,
    ErrorKind,
    ExtractionStrategy,
    Observation,
    Shipping,
)

log = logging.getLogger(__name__)

SEARCH_TTL_SECONDS = 600.0
SUGGEST_LIMIT = "10"  # Shopify's maximum for predictive search

# Checked in order; the first phrase found in the (lowercased) title wins.
_CONDITION_WORDS: tuple[tuple[str, Condition], ...] = (
    ("for parts", Condition.UNKNOWN),
    ("open box", Condition.OPEN_BOX),
    ("open-box", Condition.OPEN_BOX),
    ("refurbished", Condition.REFURBISHED),
    ("refurb", Condition.REFURBISHED),
    ("renewed", Condition.REFURBISHED),
    ("pre-owned", Condition.USED),
    ("used", Condition.USED),
    ("pulled", Condition.USED),
    ("pull ", Condition.USED),
    ("brand new", Condition.NEW),
    ("factory sealed", Condition.NEW),
    ("new in box", Condition.NEW),
    ("new sealed", Condition.NEW),
)


def condition_from_title(title: str) -> Condition | None:
    text = f" {title.casefold()} "
    for phrase, cond in _CONDITION_WORDS:
        if phrase in text:
            return cond
    return None


def _price(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    return price if price > 0 else None  # 0.00 = "request a quote"


def _handle(url: str) -> str | None:
    m = re.match(r"^/products/([^/?#]+)", urlsplit(url).path)
    return m.group(1) if m else None


def _variant(url: str) -> str | None:
    v = parse_qs(urlsplit(url).query).get("variant")
    return v[0] if v else None


class ShopifyAdapter:
    support = SupportLevel.FIXTURE_TESTED
    can_discover = True

    def __init__(
        self,
        name: str,
        base_url: str,
        config: Config,
        client: httpx.AsyncClient,
        http: PoliteFetcher | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.name = name
        self._base = base_url.rstrip("/")
        self._host = urlsplit(self._base).hostname or ""
        self._retailer: Retailer = config.retailers.get(name) or Retailer()
        self._http = http or PoliteFetcher(
            client, name, self._retailer.min_request_interval_seconds
        )
        self._monotonic = monotonic
        self._searches: dict[str, tuple[float, dict[str, Observation]]] = {}

    def handles(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        bare = self._host.removeprefix("www.")
        return host == bare or host.endswith("." + bare)

    def item_key(self, url: str) -> str:
        handle, variant = _handle(url), _variant(url)
        if handle is None:
            return url
        return f"{handle}#{variant}" if variant else handle

    def _url(self, handle: str, variant_id: object = None) -> str:
        url = f"{self._base}/products/{handle}"
        return f"{url}?variant={variant_id}" if variant_id else url

    def _observations(self, hit: Mapping[str, Any], product: Product) -> list[Observation]:
        handle = hit.get("handle") or _handle(str(hit.get("url") or ""))
        title = str(hit.get("title") or "").strip()
        if not handle or not title:
            return []
        variants = [v for v in hit.get("variants") or [] if isinstance(v, dict)]
        if not variants:
            # No variant detail: the product's own price, if it isn't a range.
            lo, hi = _price(hit.get("price_min")), _price(hit.get("price_max"))
            price = _price(hit.get("price")) if lo == hi else None
            return [
                self._obs(product, self._url(handle), title, handle, price, hit.get("available"))
            ]
        out = []
        for v in variants:
            vtitle = str(v.get("title") or "").strip()
            full = title if vtitle in ("", "Default Title") else f"{title} - {vtitle}"
            vid = v.get("id")
            out.append(
                self._obs(
                    product,
                    self._url(handle, vid),
                    full,
                    f"{handle}#{vid}" if vid else handle,
                    _price(v.get("price")),
                    v.get("available"),
                )
            )
        return out

    def _obs(
        self,
        product: Product,
        url: str,
        title: str,
        sku: str,
        price: Decimal | None,
        available: object,
    ) -> Observation:
        if available is True:
            availability = Availability.IN_STOCK
        elif available is False:
            availability = Availability.OUT_OF_STOCK
        else:
            availability = Availability.UNKNOWN
        condition = condition_from_title(title)
        if condition is None:
            condition = self._retailer.default_condition or Condition.UNKNOWN
        return Observation(
            product_id=product.id,
            retailer=self.name,
            url=url,
            title=title,
            retailer_sku=sku,
            seller=None,
            is_marketplace=False,
            condition=condition,
            price=price,
            currency="USD",
            availability=availability,
            shipping=(
                Shipping.AVAILABLE
                if self._retailer.online_only or self._retailer.ships_to_home
                else Shipping.UNKNOWN
            ),
            pickup=Shipping.UNAVAILABLE if self._retailer.online_only else Shipping.UNKNOWN,
            strategy=ExtractionStrategy.API,
        )

    async def _search(self, product: Product) -> dict[str, Observation]:
        cached = self._searches.get(product.id)
        if cached and self._monotonic() - cached[0] < SEARCH_TTL_SECONDS:
            return cached[1]
        resp = await self._http.get(
            f"{self._base}/search/suggest.json",
            params={
                "q": product.name,
                "resources[type]": "product",
                "resources[limit]": SUGGEST_LIMIT,
            },
        )
        try:
            body = resp.json()
            hits = body["resources"]["results"]["products"]
        except (ValueError, KeyError, TypeError):
            raise ScrapeError(ErrorKind.INVALID_RESPONSE, "predictive search response") from None
        found: dict[str, Observation] = {}
        for hit in hits if isinstance(hits, list) else []:
            if isinstance(hit, dict):
                for obs in self._observations(hit, product):
                    found[self.item_key(obs.url)] = obs
        self._searches[product.id] = (self._monotonic(), found)
        return found

    async def discover(self, product: Product) -> list[Observation]:
        return list((await self._search(product)).values())

    async def fetch(self, url: str, product: Product) -> Observation:
        if _handle(url) is None:
            raise ScrapeError(ErrorKind.INVALID_RESPONSE, "not a Shopify product URL")
        obs = (await self._search(product)).get(self.item_key(url))
        if obs is None:
            # Predictive search returns at most 10 products; absence proves nothing about stock.
            raise ScrapeError(
                ErrorKind.UNKNOWN_AVAILABILITY, "not in the store's search results this time"
            )
        return obs
