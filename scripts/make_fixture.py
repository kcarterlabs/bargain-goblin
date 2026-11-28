"""Reduce a saved retailer page to a sanitized test fixture.

Keeps only what the parsers read (JSON-LD, the buying panel, search tiles) inside the same
element ids/classes, and drops everything else: other scripts, hidden inputs and tokens,
tracking, styles, and most of the retailer's content.

    uv run python -I scripts/make_fixture.py microcenter-product raw.html > tests/fixtures/...
    uv run python -I scripts/make_fixture.py microcenter-search raw.html > tests/fixtures/...
    uv run python -I scripts/make_fixture.py jsonld-product raw.html > ...       # Central Computers
    uv run python -I scripts/make_fixture.py bigcommerce-product raw.html > ...  # UNIXSurplus
    uv run python -I scripts/make_fixture.py sitemap raw.xml "rtx,tesla" > ...    # cut a sitemap
"""

from __future__ import annotations

import sys
from pathlib import Path

from bs4 import BeautifulSoup, Tag

KEEP_ATTRS = {
    "id",
    "class",
    "href",
    "type",
    "data-name",
    "data-brand",
    "data-price",
    "data-category",
    "data-id",
}


def _clean(el: Tag) -> str:
    for tag in el.find_all(["script", "style", "svg", "img", "input", "iframe", "noscript"]):
        if tag.name == "script" and tag.get("type") == "application/ld+json":
            continue
        tag.decompose()
    for tag in [el, *el.find_all(True)]:
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in KEEP_ATTRS}
    return str(el)


def microcenter_product(soup: BeautifulSoup) -> list[str]:
    parts = [str(s) for s in soup.find_all("script", type="application/ld+json")]
    for sel in ("#pnlInventory", ".shippingOption", ".pickupOption"):
        el = soup.select_one(sel)
        if el is not None:
            parts.append(_clean(el))
    return parts


def microcenter_search(soup: BeautifulSoup) -> list[str]:
    tiles = []
    for li in soup.select("li.product_wrapper"):
        named, link = li.select_one("a[data-name]"), li.select_one("a[href*='/product/']")
        stock = li.select_one("[class*=stock]")
        keep = [x for x in (named, link, stock) if x is not None]
        tiles.append(
            '<li class="product_wrapper">'
            + "".join(_clean(BeautifulSoup(str(x), "lxml").find(x.name)) for x in keep)
            + "</li>"
        )
    return ["<ul>", *tiles, "</ul>"]


def jsonld_product(soup: BeautifulSoup) -> list[str]:
    """Any JSON-LD product page: the JSON-LD and the page title (Central Computers)."""
    parts = [str(s) for s in soup.find_all("script", type="application/ld+json")]
    h1 = soup.find("h1")
    if h1 is not None:
        parts.append(_clean(h1))
    return parts


def bigcommerce_product(soup: BeautifulSoup) -> list[str]:
    """BigCommerce (UNIXSurplus): JSON-LD plus the details block with Condition/Shipping."""
    parts = jsonld_product(soup)
    info = soup.select(".productView-info-item")
    if info:
        parts.append(
            '<div class="productView-info">'
            + "".join(_clean(BeautifulSoup(str(i), "lxml").find("div")) for i in info)
            + "</div>"
        )
    return parts


def serversupply_search(soup: BeautifulSoup) -> list[str]:
    """ServerSupply search results: the product tiles (link, title, price)."""
    return [_clean(box) for box in soup.select("div.productbox")]


def serversupply_product(soup: BeautifulSoup) -> list[str]:
    """ServerSupply product page: JSON-LD, the title, the Item Overview table and the
    description's bold Condition/Availability line."""
    parts = jsonld_product(soup)
    head = soup.find("td", class_="itemhead", string=lambda s: s and "Item Overview" in s)
    if head is not None and head.find_parent("table") is not None:
        parts.append(_clean(head.find_parent("table")))
    for b in soup.find_all("b"):
        if "Availability" in b.get_text():
            parts.append(_clean(b))
            break
    return parts


def collection_links(soup: BeautifulSoup) -> list[str]:
    """A category page reduced to its product links (TechMikeNY collections)."""
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = a["href"].split("?")[0]
        if href.startswith("/products/") and href not in seen:
            seen.add(href)
            out.append(f'<a href="{href}">{a.get_text(" ", strip=True)[:120]}</a>')
    return out


def sitemap(text: str, keep: str) -> str:
    """A product sitemap cut to the URLs containing `keep` (comma-separated substrings)."""
    import re

    subs = [k.strip().lower() for k in keep.split(",")]
    locs = [u for u in re.findall(r"<loc>([^<]+)</loc>", text) if any(k in u.lower() for k in subs)]
    body = "".join(f"<url><loc>{u}</loc></url>" for u in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'
    )


KINDS = {
    "microcenter-product": microcenter_product,
    "microcenter-search": microcenter_search,
    "jsonld-product": jsonld_product,
    "bigcommerce-product": bigcommerce_product,
    "serversupply-search": serversupply_search,
    "serversupply-product": serversupply_product,
    "collection-links": collection_links,
}

if __name__ == "__main__":
    kind, path = sys.argv[1], Path(sys.argv[2])
    if kind == "sitemap":  # make_fixture.py sitemap raw.xml "rtx-a5000,rtx-6000"
        print(sitemap(path.read_text(encoding="utf-8", errors="replace"), sys.argv[3]))
        sys.exit(0)
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "lxml")
    body = "\n".join(KINDS[kind](soup))
    print(
        f"<!doctype html>\n<!-- sanitized fixture: {kind} -->\n<html><body>\n{body}\n</body></html>"
    )
