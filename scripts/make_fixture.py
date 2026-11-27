"""Reduce a saved retailer page to a sanitized test fixture.

Keeps only what the parsers read (JSON-LD, the buying panel, search tiles) inside the same
element ids/classes, and drops everything else: other scripts, hidden inputs and tokens,
tracking, styles, and most of the retailer's content.

    uv run python -I scripts/make_fixture.py microcenter-product raw.html > tests/fixtures/...
    uv run python -I scripts/make_fixture.py microcenter-search raw.html > tests/fixtures/...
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


KINDS = {"microcenter-product": microcenter_product, "microcenter-search": microcenter_search}

if __name__ == "__main__":
    kind, path = sys.argv[1], Path(sys.argv[2])
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "lxml")
    body = "\n".join(KINDS[kind](soup))
    print(
        f"<!doctype html>\n<!-- sanitized fixture: {kind} -->\n<html><body>\n{body}\n</body></html>"
    )
