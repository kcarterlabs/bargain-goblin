"""ServerSupply (serversupply.com): its own search page, JSON-LD product pages.

Inspected 2026-11-28 (plan.md "Second survey"): robots.txt disallows nothing; Cloudflare, no
challenge. The search form is GET /products/part_search/query_parts.asp?q=..., and results are
`div.productbox` tiles (link, a title like "NEW | NVIDIA 900-5G132-2240-000 ... RTX A5000 24 GB",
price). Product pages (/<category>/.../<part>_<id>.htm) carry a JSON-LD Product/Offer with price,
MPN and a $0 US shipping rate, but **its availability is not trusted**: an A5000 marked
schema.org InStock reads "Availability : Call (eta 1-2 Weeks)" on the page. So:

- availability comes from the page's "Availability :" text: "In Stock" -> in stock; "Call" /
  an ETA -> backordered (order and wait); "Out of Stock" -> out of stock; anything else unknown.
- condition from the page's "Condition :" text ("Brand New", "Refurbished"...), else the title's
  "NEW |" / "REFURBISHED |" prefix. "Spare" (a ServerSupply grade not defined on the page) stays
  unknown, so it never qualifies.
- shipping from the JSON-LD OfferShippingDetails to the US (rate 0 = free); without it, unknown.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup

from bargain_goblin.adapters.shopify import condition_from_title
from bargain_goblin.adapters.sitemap import SitemapJsonLdAdapter, _decimal, compact, jsonld_product
from bargain_goblin.config import Product
from bargain_goblin.models import Availability, Condition, Shipping

SEARCH = "https://www.serversupply.com/products/part_search/query_parts.asp"
_FIELD = r"{}\s*:\s*([^\n.]+)"
_CONDITIONS = {
    "brand new": Condition.NEW,
    "new": Condition.NEW,
    "factory sealed": Condition.NEW,
    "new open box": Condition.OPEN_BOX,
    "open box": Condition.OPEN_BOX,
    "refurbished": Condition.REFURBISHED,
    "used": Condition.USED,
    "pulled": Condition.USED,
}


def _field(text: str, name: str) -> str:
    m = re.search(_FIELD.format(name), text, re.I)
    return m.group(1).strip() if m else ""


def condition_of(text: str) -> Condition | None:
    value = text.casefold().strip()
    return _CONDITIONS.get(value) or condition_from_title(value)


def query_for(product: Product) -> str:
    """The include phrases are what titles must contain, so they make the most precise query."""
    return " ".join(product.match.include) if product.match.include else product.name


class ServerSupplyAdapter(SitemapJsonLdAdapter):
    name = "serversupply"
    base = "https://www.serversupply.com"
    sitemap_urls = ()  # search is allowed, so discovery doesn't need the sitemap

    def is_product_url(self, url: str) -> bool:
        return self.handles(url) and url.split("?")[0].endswith(".htm")

    async def candidates(self, product: Product) -> list[str]:
        resp = await self._http.get(SEARCH, params={"q": query_for(product)})
        soup = BeautifulSoup(resp.text, "lxml")
        wanted = [compact(p) for p in (product.match.include or [product.name])]
        urls = []
        for box in soup.select("div.productbox"):
            link = box.select_one("a.pdes[href]") or box.select_one("a[href]")
            if link is None:
                continue
            title = compact(link.get_text(" ", strip=True))
            # The tile title must already contain every include phrase; the page then decides.
            if all(w in title for w in wanted):
                href = str(link["href"])
                urls.append(href if href.startswith("http") else self.base + href)
        return [u for u in urls if self.is_product_url(u)]

    def _overview(self, soup: BeautifulSoup) -> str:
        return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    def availability(self, soup: BeautifulSoup, offer: dict[str, Any]) -> Availability:
        value = _field(self._overview(soup), "Availability").casefold()
        if not value:
            return Availability.UNKNOWN  # JSON-LD's InStock is not trusted here
        if "out of stock" in value:
            return Availability.OUT_OF_STOCK
        if "in stock" in value:
            return Availability.IN_STOCK
        if value.startswith("call") or "eta" in value:
            return Availability.BACKORDERED
        return Availability.UNKNOWN

    def condition_and_shipping(
        self, soup: BeautifulSoup, title: str
    ) -> tuple[Condition, Shipping, Decimal | None]:
        listed = _field(self._overview(soup), "Condition")
        prefix = title.split("|", 1)[0] if "|" in title else ""
        condition = (
            (condition_of(listed) if listed else None)
            or (condition_of(prefix) if prefix else None)
            or Condition.UNKNOWN
        )
        node = jsonld_product(soup) or {}
        offer = node.get("offers") if isinstance(node.get("offers"), dict) else {}
        details = (offer or {}).get("shippingDetails")
        details = details if isinstance(details, dict) else {}
        region = details.get("shippingDestination") or {}
        rate = details.get("shippingRate") or {}
        if (
            isinstance(region, dict)
            and region.get("addressCountry") == "US"
            and isinstance(rate, dict)
        ):
            value = rate.get("value")
            cost = Decimal("0.00") if value in (0, "0", "0.00") else _decimal(value)
            return condition, Shipping.AVAILABLE, cost
        return condition, Shipping.UNKNOWN, None
