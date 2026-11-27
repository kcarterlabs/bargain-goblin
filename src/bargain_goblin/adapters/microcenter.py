"""Micro Center adapter (inspected 2026-11-27; see plan.md "Known limitations").

Product pages carry a schema.org Product in JSON-LD (name, sku, mpn, brand, price,
itemCondition, availability) and a buying panel that says whether the item can be shipped.
No store cookie is sent, so the page shows the web (ship-to-home) offer. That's what we
want, because only shippable items matter to the owner.

Observed markers:
- shippable: `.shippingOption` without `deactivated`, text "Ship This Item";
  `#pnlInventory` "Usually ships in 5-7 business days."
- in-store only: `.shippingOption.deactivated` "Shipping Not Available";
  `#pnlInventory` "BUY IN STORE"; JSON-LD offer has no price and `OutOfStock`.
Search-result tiles show a placeholder price (9999.99) for in-store items, so discovery
never trusts tile prices: it fetches the product page of each tile that matches identity.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Tag

from bargain_goblin.adapters.base import ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.config import Config, Product
from bargain_goblin.identity import check_identity
from bargain_goblin.models import (
    Availability,
    Condition,
    ErrorKind,
    ExtractionStatus,
    ExtractionStrategy,
    Observation,
    Shipping,
    parse_money,
    utcnow,
)

log = logging.getLogger(__name__)

BASE = "https://www.microcenter.com"
SEARCH_URL = f"{BASE}/search/search_results.aspx"
_PRODUCT_PATH = re.compile(r"^/product/(\d+)(?:/|$)")

_AVAILABILITY = {
    "instock": Availability.IN_STOCK,
    "limitedavailability": Availability.IN_STOCK,
    "onlineonly": Availability.IN_STOCK,
    "outofstock": Availability.OUT_OF_STOCK,
    "soldout": Availability.OUT_OF_STOCK,
    "discontinued": Availability.OUT_OF_STOCK,
    "instoreonly": Availability.OUT_OF_STOCK,  # not purchasable for shipping
    "backorder": Availability.BACKORDERED,
    "preorder": Availability.PREORDER,
    "presale": Availability.PREORDER,
}
_CONDITION = {
    "newcondition": Condition.NEW,
    "refurbishedcondition": Condition.REFURBISHED,
    "usedcondition": Condition.USED,
    "damagedcondition": Condition.USED,
}


def _schema_token(value: object) -> str:
    """'https://schema.org/InStock' -> 'instock'."""
    if not isinstance(value, str):
        return ""
    return value.rstrip("/").rsplit("/", 1)[-1].casefold()


def item_id(url: str) -> str | None:
    match = _PRODUCT_PATH.match(urlsplit(url).path)
    return match.group(1) if match else None


def canonical_url(url: str) -> str:
    """Drop query string and fragment; force https://www.microcenter.com."""
    parts = urlsplit(url if url.startswith("http") else BASE + url)
    return urlunsplit(("https", "www.microcenter.com", parts.path.rstrip("/"), "", ""))


def _walk_products(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        kind = node.get("@type")
        if kind == "Product" or (isinstance(kind, list) and "Product" in kind):
            found.append(node)
        for value in node.values():
            found.extend(_walk_products(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_walk_products(value))
    return found


def _json_ld_product(soup: BeautifulSoup) -> dict[str, Any] | None:
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        products = _walk_products(data)
        if products:
            return products[0]
    return None


def _text(el: Tag | None) -> str:
    return el.get_text(" ", strip=True) if el is not None else ""


def _shipping(soup: BeautifulSoup) -> tuple[Shipping, Shipping]:
    """(shipping, pickup) from the buying panel. Anything unrecognised stays unknown."""
    inventory = _text(soup.select_one("#pnlInventory")).casefold()
    in_store_only = "buy in store" in inventory
    option = soup.select_one(".shippingOption")
    shipping = Shipping.UNKNOWN
    if option is not None:
        classes = option.get_attribute_list("class")
        text = _text(option).casefold()
        if "deactivated" in classes or "not available" in text:
            shipping = Shipping.UNAVAILABLE
        elif "ship this item" in text:
            shipping = Shipping.AVAILABLE
    if in_store_only:
        shipping = Shipping.UNAVAILABLE
    # With no store selected we can't confirm pickup anywhere, except that "BUY IN STORE"
    # says the item is sold in stores.
    pickup = Shipping.AVAILABLE if in_store_only else Shipping.UNKNOWN
    return shipping, pickup


def parse_product_page(html: str, url: str, product_id: str) -> Observation:
    """Parse a product page. Raises ScrapeError(PARSER) if there is no Product data."""
    soup = BeautifulSoup(html, "lxml")
    ld = _json_ld_product(soup)
    if ld is None:
        raise ScrapeError(ErrorKind.PARSER, "no schema.org Product JSON-LD on page")

    offers = ld.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    title = str(ld.get("name") or "").strip()
    if not title:
        raise ScrapeError(ErrorKind.PARSER, "Product JSON-LD has no name")

    brand = ld.get("brand")
    brand_name = (brand.get("name") if isinstance(brand, dict) else brand) or None
    if isinstance(brand_name, str):
        brand_name = brand_name.strip() or None

    price = None
    status = ExtractionStatus.OK
    raw_price = offers.get("price")
    if raw_price not in (None, ""):
        try:
            price = parse_money(str(raw_price))
        except ValueError as exc:
            raise ScrapeError(ErrorKind.PARSER, f"unparseable price {raw_price!r}") from exc
    currency = str(offers.get("priceCurrency") or "USD")

    availability = _AVAILABILITY.get(
        _schema_token(offers.get("availability")), Availability.UNKNOWN
    )
    condition = _CONDITION.get(_schema_token(offers.get("itemCondition")), Condition.UNKNOWN)
    shipping, pickup = _shipping(soup)
    if price is None or availability is Availability.UNKNOWN or shipping is Shipping.UNKNOWN:
        status = ExtractionStatus.PARTIAL

    offer_url = offers.get("url")
    page_url = offer_url if isinstance(offer_url, str) else url
    # Brand is part of the title for identity checks, e.g. "ASUS" + "NVIDIA GeForce ...".
    full_title = (
        title
        if not brand_name or brand_name.casefold() in title.casefold()
        else f"{brand_name} {title}"
    )

    return Observation(
        product_id=product_id,
        retailer="microcenter",
        url=canonical_url(page_url),
        title=full_title,
        manufacturer=brand_name,
        mpn=str(ld["mpn"]).strip() if ld.get("mpn") else None,
        retailer_sku=str(ld["sku"]).strip() if ld.get("sku") else None,
        seller="Micro Center",
        is_marketplace=False,  # Micro Center sells everything itself; no third-party sellers
        condition=condition,
        price=price,
        currency=currency,
        shipping_cost=None,  # not shown without a cart/ZIP
        availability=availability,
        shipping=shipping,
        pickup=pickup,
        observed_at=utcnow(),
        strategy=ExtractionStrategy.JSON_LD,
        status=status,
    )


def parse_search_tiles(html: str) -> list[tuple[str, str]]:
    """(product URL, title incl. brand) for each search-result tile."""
    soup = BeautifulSoup(html, "lxml")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tile in soup.select("li.product_wrapper"):
        named = tile.select_one("a[data-name]")
        link = tile.select_one("a[href*='/product/']")
        if named is None or link is None:
            continue
        href = str(link.get("href") or "")
        if item_id(urlsplit(href).path) is None:
            continue
        url = canonical_url(href)
        if url in seen:
            continue
        seen.add(url)
        name = str(named.get("data-name") or "").strip()
        brand = str(named.get("data-brand") or "").strip()
        title = name if not brand or brand.casefold() in name.casefold() else f"{brand} {name}"
        out.append((url, title))
    return out


class MicroCenterAdapter:
    name = "microcenter"
    support = SupportLevel.FIXTURE_TESTED
    can_discover = True

    def __init__(
        self, config: Config, client: httpx.AsyncClient, http: PoliteFetcher | None = None
    ):
        retailer = config.retailers.get("microcenter")
        interval = retailer.min_request_interval_seconds if retailer else 5.0
        self._http = http or PoliteFetcher(client, self.name, interval)

    def handles(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        return host == "microcenter.com" or host.endswith(".microcenter.com")

    def item_key(self, url: str) -> str:
        return item_id(url) or canonical_url(url)

    async def fetch(self, url: str, product: Product) -> Observation:
        resp = await self._http.get(url)
        if item_id(str(resp.url)) is None:
            # Discontinued products redirect away from /product/.
            raise ScrapeError(ErrorKind.REMOVED, "product URL no longer resolves to a product")
        return parse_product_page(resp.text, str(resp.url), product.id)

    async def discover(self, product: Product) -> list[Observation]:
        resp = await self._http.get(SEARCH_URL, params={"Ntt": product.name})
        candidates = [
            url
            for url, title in parse_search_tiles(resp.text)
            if check_identity(product, title, None).verified
        ]
        observations: list[Observation] = []
        last_error: ScrapeError | None = None
        for url in candidates:
            try:
                observations.append(await self.fetch(url, product))
            except ScrapeError as exc:
                # One bad candidate page shouldn't hide the others.
                log.warning(
                    "candidate fetch failed",
                    extra={
                        "retailer": self.name,
                        "product": product.id,
                        "kind": str(exc.kind),
                        "detail": exc.detail,
                    },
                )
                last_error = exc
        if not observations and last_error is not None:
            raise last_error
        return observations
