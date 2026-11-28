"""Stores without an allowed search page: discovery from the product sitemap, prices from JSON-LD.

Central Computers and UNIXSurplus both disallow their search pages in robots.txt but publish
product sitemaps (plan.md "Second survey", 2026-11-28). So:

- discover: fetch the product sitemap(s), at most once a day per store, and keep the URLs whose
  slug contains every one of the product's include phrases (compared with punctuation removed,
  so "RTX A5000" matches ".../pny-vcnrtxa5000-pb..." and ".../rtx-a5000-24gb..."). Fetch up to
  MAX_CANDIDATES of those pages; identity matching on the real title then decides.
- check: fetch the listing's page.
- price and availability come from the page's JSON-LD Product/Offer. Condition and shipping
  are per store (subclasses): a platform's JSON-LD defaults are not trusted for them.

Only the sitemaps and product pages are fetched, never a disallowed path.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from bargain_goblin.adapters.base import ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.shopify import condition_from_title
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

SITEMAP_TTL_SECONDS = 24 * 3600.0
MAX_CANDIDATES = 8
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")

_AVAILABILITY = {
    "instock": Availability.IN_STOCK,
    "limitedavailability": Availability.IN_STOCK,
    "onlineonly": Availability.IN_STOCK,
    "outofstock": Availability.OUT_OF_STOCK,
    "soldout": Availability.OUT_OF_STOCK,
    "discontinued": Availability.OUT_OF_STOCK,
    "backorder": Availability.BACKORDERED,
    "preorder": Availability.PREORDER,
    "presale": Availability.PREORDER,
}


def compact(text: str) -> str:
    return _NON_ALNUM.sub("", text.casefold())


def slug_matches(url: str, product: Product) -> bool:
    phrases = product.match.include or [product.name]
    slug = compact(urlsplit(url).path)
    return all(compact(p) in slug for p in phrases)


def canonical(url: str) -> str:
    s = urlsplit(url)
    return urlunsplit((s.scheme, s.netloc.lower(), s.path, "", ""))


def jsonld_product(soup: BeautifulSoup) -> dict[str, Any] | None:
    """The page's own schema.org Product from its JSON-LD (top level, in a list or @graph).

    Pages also carry "related products" as Product blocks (TechMikeNY has five on one page), so
    the one whose name matches the page's <h1> wins; without an <h1> match, the first.
    """
    products: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" in types:
                products.append(node)
            elif "@graph" in node:
                walk(node["@graph"])

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            walk(json.loads(script.string or ""))
        except ValueError:
            continue
    if not products:
        return None
    h1 = soup.find("h1")
    heading = compact(h1.get_text(" ", strip=True)) if h1 else ""
    if heading:
        for p in products:
            if compact(str(p.get("name") or "")) == heading:
                return p
    return products[0]


def _offer(product: dict[str, Any]) -> dict[str, Any]:
    offers = product.get("offers")
    if isinstance(offers, list):
        offers = next((o for o in offers if isinstance(o, dict)), None)
    return offers if isinstance(offers, dict) else {}


def _decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value).replace(",", "").replace("$", ""))
    except InvalidOperation:
        return None
    return d if d > 0 else None


def availability_of(offer: dict[str, Any]) -> Availability:
    raw = str(offer.get("availability") or "").rsplit("/", 1)[-1].casefold()
    return _AVAILABILITY.get(raw, Availability.UNKNOWN)


class SitemapJsonLdAdapter:
    """Shared machinery. Subclasses set name/base and decide condition and shipping."""

    name: str
    base: str
    sitemap_urls: tuple[str, ...]
    support = SupportLevel.FIXTURE_TESTED
    can_discover = True

    def __init__(
        self,
        config: Config,
        client: httpx.AsyncClient,
        http: PoliteFetcher | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._retailer: Retailer = config.retailers.get(self.name) or Retailer()
        self._http = http or PoliteFetcher(
            client, self.name, self._retailer.min_request_interval_seconds
        )
        self._monotonic = monotonic
        self._urls: tuple[float, list[str]] | None = None
        self._host = (urlsplit(self.base).hostname or "").removeprefix("www.")

    def handles(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        return host == self._host or host.endswith("." + self._host)

    def item_key(self, url: str) -> str:
        return canonical(url)

    def is_product_url(self, url: str) -> bool:
        return self.handles(url)

    async def _sitemap(self) -> list[str]:
        if self._urls and self._monotonic() - self._urls[0] < SITEMAP_TTL_SECONDS:
            return self._urls[1]
        urls: list[str] = []
        queue: list[str] = list(self.sitemap_urls)
        seen: set[str] = set()
        while queue:
            sm = queue.pop(0)
            if sm in seen or len(seen) >= 20:
                continue
            seen.add(sm)
            text = (await self._http.get(sm)).text
            locs = _LOC.findall(text)
            if "<sitemapindex" in text:
                queue += [u.replace("&amp;", "&") for u in locs if self.wanted_sitemap(u)]
            else:
                urls += [canonical(u) for u in locs if self.is_product_url(u)]
        if not urls:
            raise ScrapeError(ErrorKind.PARSER, "product sitemap has no product URLs")
        self._urls = (self._monotonic(), urls)
        return urls

    def wanted_sitemap(self, url: str) -> bool:
        """Which child sitemaps of an index hold products."""
        return True

    async def candidates(self, product: Product) -> list[str]:
        """Product-page URLs that may be this product. Default: from the product sitemap."""
        return [u for u in await self._sitemap() if slug_matches(u, product)]

    async def discover(self, product: Product) -> list[Observation]:
        candidates = await self.candidates(product)
        out: list[Observation] = []
        for url in candidates[:MAX_CANDIDATES]:
            try:
                out.append(await self.fetch(url, product))
            except ScrapeError as exc:
                if exc.kind in (ErrorKind.RATE_LIMITED, ErrorKind.ACCESS_DENIED):
                    raise  # the store is pushing back: stop, don't hammer the rest
                log.warning(
                    "candidate fetch failed",
                    extra={"retailer": self.name, "product": product.id, "kind": str(exc.kind)},
                )
        return out

    async def fetch(self, url: str, product: Product) -> Observation:
        resp = await self._http.get(canonical(url))
        return self.parse(resp.text, canonical(str(resp.url)), product.id)

    # --- per store -------------------------------------------------------------------------

    def parse(self, html: str, url: str, product_id: str) -> Observation:
        soup = BeautifulSoup(html, "lxml")
        node = jsonld_product(soup)
        if node is None:
            raise ScrapeError(ErrorKind.PARSER, "no JSON-LD Product on the page")
        offer = _offer(node)
        title = str(node.get("name") or "").strip()
        if not title:
            raise ScrapeError(ErrorKind.PARSER, "JSON-LD Product without a name")
        currency = str(offer.get("priceCurrency") or "USD")
        condition, shipping, cost = self.condition_and_shipping(soup, title)
        availability = self.availability(soup, offer)
        brand = node.get("brand")
        return Observation(
            product_id=product_id,
            retailer=self.name,
            url=url,
            title=title,
            manufacturer=(brand.get("name") if isinstance(brand, dict) else brand) or None,
            mpn=str(node["mpn"]) if node.get("mpn") else None,
            retailer_sku=str(node["sku"]) if node.get("sku") else None,
            seller=None,
            is_marketplace=False,
            condition=condition,
            price=_decimal(offer.get("price") or offer.get("lowPrice")),
            currency=currency,
            shipping_cost=cost,
            availability=availability,
            shipping=shipping,
            pickup=Shipping.UNAVAILABLE if self._retailer.online_only else Shipping.UNKNOWN,
            strategy=ExtractionStrategy.JSON_LD,
        )

    def availability(self, soup: BeautifulSoup, offer: dict[str, Any]) -> Availability:
        return availability_of(offer)

    def condition_and_shipping(
        self, soup: BeautifulSoup, title: str
    ) -> tuple[Condition, Shipping, Decimal | None]:
        condition = condition_from_title(title) or self._retailer.default_condition
        declared = self._retailer.online_only or self._retailer.ships_to_home
        return (
            condition or Condition.UNKNOWN,
            Shipping.AVAILABLE if declared else Shipping.UNKNOWN,
            None,
        )


class CentralComputersAdapter(SitemapJsonLdAdapter):
    """Magento; ClaudeBot explicitly allowed, /catalogsearch/ disallowed. Product pages are
    https://www.centralcomputer.com/<slug>.html. A store chain: whether a listing ships isn't on
    the page, so shipping is the retailer's declaration (ships_to_home), else unknown."""

    name = "centralcomputer"
    base = "https://www.centralcomputer.com"
    sitemap_urls = ("https://www.centralcomputer.com/media/sitemap_product.xml",)

    def is_product_url(self, url: str) -> bool:
        return self.handles(url) and urlsplit(url).path.endswith(".html")


_UNIX_CONDITIONS = {
    "new": Condition.NEW,
    "brand new": Condition.NEW,
    "new open box": Condition.OPEN_BOX,
    "open box": Condition.OPEN_BOX,
    "refurbished": Condition.REFURBISHED,
    "used": Condition.USED,
}


class UnixSurplusAdapter(SitemapJsonLdAdapter):
    """BigCommerce; AI crawlers get Crawl-delay 10, so keep min_request_interval_seconds >= 10.
    Its JSON-LD itemCondition is the platform default ("New" on a refurbished Tesla P40), so
    condition comes from the page's "Condition:" detail, and shipping from "Shipping:"."""

    name = "unixsurplus"
    base = "https://unixsurplus.com"
    sitemap_urls = ("https://unixsurplus.com/xmlsitemap.php",)

    def wanted_sitemap(self, url: str) -> bool:
        return "type=products" in url

    def _details(self, soup: BeautifulSoup) -> dict[str, str]:
        out = {}
        for item in soup.select(".productView-info-item"):
            name = item.select_one(".productView-info-name")
            value = item.select_one(".productView-info-value")
            if name and value:
                key = name.get_text(" ", strip=True).rstrip(":").casefold()
                out[key] = value.get_text(" ", strip=True)
        return out

    def condition_and_shipping(
        self, soup: BeautifulSoup, title: str
    ) -> tuple[Condition, Shipping, Decimal | None]:
        details = self._details(soup)
        listed = details.get("condition", "").casefold()
        condition = (
            _UNIX_CONDITIONS.get(listed)
            or (condition_from_title(listed) if listed else None)
            or condition_from_title(title)
            or self._retailer.default_condition
            or Condition.UNKNOWN
        )
        ship_text = details.get("shipping", "")
        if not ship_text:
            declared = self._retailer.online_only or self._retailer.ships_to_home
            return condition, (Shipping.AVAILABLE if declared else Shipping.UNKNOWN), None
        if "free" in ship_text.casefold():
            return condition, Shipping.AVAILABLE, Decimal("0.00")
        return condition, Shipping.AVAILABLE, _decimal(ship_text)
