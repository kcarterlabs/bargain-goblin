"""TechMikeNY (techmikeny.com): a headless Shopify (Hydrogen) storefront.

Inspected 2026-11-28 (plan.md "Second survey"): `/products.json` answers 404 and robots.txt
disallows `/search` (only its own `/search/` sub-path is allowed, with queries disallowed), so
Shopify's JSON and search aren't used. The sitemap is huge (236 product sitemaps, ~59,000
products, mostly server configurations), so discovery reads the GPU **collection pages** instead,
which are listed in its collections sitemap and server-rendered with plain product links:
`/collections/graphics-cards` (8 products on 2026-11-28, no pagination) and
`/collections/graphics-cards-value`. Candidates are the product links whose slug contains the
product's include phrases; product pages carry JSON-LD (price, availability) for the page's own
product plus several related products, which `jsonld_product` sorts out by the <h1>.

Condition and shipping aren't on the page in a parseable form: they're the owner's
declarations for this retailer (`default_condition`, `online_only`), as for the other refurbished
enterprise sellers; explicit title words still win.
"""

from __future__ import annotations

from bs4 import BeautifulSoup

from bargain_goblin.adapters.sitemap import SitemapJsonLdAdapter, slug_matches
from bargain_goblin.config import Product

COLLECTIONS = (
    "https://techmikeny.com/collections/graphics-cards",
    "https://techmikeny.com/collections/graphics-cards-value",
)


class TechMikeNyAdapter(SitemapJsonLdAdapter):
    name = "techmikeny"
    base = "https://techmikeny.com"
    sitemap_urls = ()

    def is_product_url(self, url: str) -> bool:
        return self.handles(url) and "/products/" in url

    async def candidates(self, product: Product) -> list[str]:
        urls: list[str] = []
        for collection in COLLECTIONS:
            resp = await self._http.get(collection)
            soup = BeautifulSoup(resp.text, "lxml")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).split("?")[0]
                if href.startswith("/products/"):
                    url = self.base + href
                    if url not in urls and slug_matches(url, product):
                        urls.append(url)
        return urls
