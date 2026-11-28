"""Central Computers and UNIXSurplus against sanitized real fixtures (made with
scripts/make_fixture.py from pages fetched 2026-11-28). No network."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from bargain_goblin.adapters.base import REGISTRY, ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.sitemap import (
    CentralComputersAdapter,
    SitemapJsonLdAdapter,
    UnixSurplusAdapter,
    slug_matches,
)
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.identity import check_identity
from bargain_goblin.models import Availability, Condition, ErrorKind, Shipping
from bargain_goblin.rules import evaluate

FIX = Path(__file__).parent / "fixtures"
CEN_PAGE = (FIX / "centralcomputer" / "product_rtx6000ada.html").read_text()
CEN_SITEMAP = (FIX / "centralcomputer" / "sitemap_product.xml").read_text()
UX_PAGE = (FIX / "unixsurplus" / "product_tesla_p40.html").read_text()
UX_INDEX = (FIX / "unixsurplus" / "sitemap_index.xml").read_text()
UX_PRODUCTS = (FIX / "unixsurplus" / "sitemap_products.xml").read_text()

CEN_URL = (
    "https://www.centralcomputer.com/pny-nvidia-quadro-rtx-6000-ada-graphics-card-48gb-gddr6-"
    "with-ecc-18176-cuda-cores-pci-express-4-0-x16-300w-vcnrtx6000ada-pb.html"
)
UX_URL = "https://unixsurplus.com/nvidia-tesla-p40-24gb-gddr5-gpu/"


def _product(pid: str, name: str, include: list[str], **purchase) -> Product:  # type: ignore[no-untyped-def]
    return Product.model_validate(
        {
            "id": pid,
            "name": name,
            "manufacturer": "NVIDIA",
            "match": {"include": include},
            "purchase": {"max_price": 10000, **purchase},
        }
    )


RTX6000ADA = _product("rtx-6000-ada", "NVIDIA RTX 6000 Ada", ["RTX 6000 Ada"])
P40 = _product("tesla-p40", "NVIDIA Tesla P40", ["Tesla P40"], condition=["refurbished"])


async def _no_sleep(_: float) -> None:
    return None


def _run(cls: type[SitemapJsonLdAdapter], config: Config, retailer: Retailer, routes, fn):  # type: ignore[no-untyped-def]
    cfg = config.model_copy(update={"retailers": {**config.retailers, cls.name: retailer}})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        for key, body in routes.items():
            if key in url:
                return body if isinstance(body, httpx.Response) else httpx.Response(200, text=body)
        return httpx.Response(404)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            http = PoliteFetcher(client, cls.name, 0, sleep=_no_sleep, backoff=lambda n: 0.0)
            return await fn(cls(cfg, client, http=http))

    return asyncio.run(go()), seen


def test_registered() -> None:
    for name in ("centralcomputer", "unixsurplus"):
        assert REGISTRY[name].support is SupportLevel.FIXTURE_TESTED


@pytest.mark.parametrize(
    ("url", "include", "ok"),
    [
        ("https://x.com/pny-vcnrtxa5000-pb.html", ["RTX A5000"], True),  # punctuation ignored
        ("https://x.com/nvidia-rtx-a5000-24gb-gddr6.html", ["RTX A5000"], True),
        ("https://x.com/nvidia-rtx-a5000-24gb-gddr6.html", ["RTX A5000", "16GB"], False),
        (
            "https://x.com/power-cable-for-rtx-3090ti.html",
            ["RTX 3090"],
            True,
        ),  # identity rejects later
        ("https://x.com/rtx-6000-ada.html", ["RTX A6000"], False),
    ],
)
def test_slug_matching(url: str, include: list[str], ok: bool) -> None:
    p = _product("x", "X", include)
    assert slug_matches(url, p) is ok


# --- Central Computers ---------------------------------------------------------------------


def test_central_page_from_jsonld(config: Config) -> None:
    obs, _ = _run(
        CentralComputersAdapter,
        config,
        Retailer(ships_to_home=True, default_condition=Condition.NEW),
        {CEN_URL: CEN_PAGE},
        lambda a: a.fetch(CEN_URL, RTX6000ADA),
    )
    assert obs.title.startswith("PNY NVIDIA RTX 6000 Ada Graphics Card 48GB")
    assert (obs.price, obs.currency) == (Decimal("8999.99"), "USD")
    assert obs.availability is Availability.OUT_OF_STOCK
    assert (obs.condition, obs.shipping) == (Condition.NEW, Shipping.AVAILABLE)
    assert obs.manufacturer == "PNY" and obs.retailer_sku == "VGAPNY6000AR"


def test_central_without_declarations_assumes_nothing(config: Config) -> None:
    obs, _ = _run(
        CentralComputersAdapter,
        config,
        Retailer(),
        {CEN_URL: CEN_PAGE},
        lambda a: a.fetch(CEN_URL, RTX6000ADA),
    )
    assert (obs.condition, obs.shipping) == (Condition.UNKNOWN, Shipping.UNKNOWN)


def test_central_discovery_from_sitemap(config: Config) -> None:
    found, seen = _run(
        CentralComputersAdapter,
        config,
        Retailer(ships_to_home=True),
        {"sitemap_product.xml": CEN_SITEMAP, CEN_URL: CEN_PAGE},
        lambda a: a.discover(RTX6000ADA),
    )
    assert [o.url for o in found] == [CEN_URL]
    # Only the sitemap and the one matching page: the two power-cable URLs weren't fetched.
    assert len(seen) == 2


def test_sitemap_is_fetched_once_a_day(config: Config) -> None:
    async def twice(a: CentralComputersAdapter):  # type: ignore[no-untyped-def]
        await a.discover(RTX6000ADA)
        await a.discover(RTX6000ADA)

    _, seen = _run(
        CentralComputersAdapter,
        config,
        Retailer(),
        {"sitemap_product.xml": CEN_SITEMAP, CEN_URL: CEN_PAGE},
        twice,
    )
    assert sum("sitemap" in u for u in seen) == 1


def test_rate_limit_stops_discovery(config: Config) -> None:
    sitemap = CEN_SITEMAP.replace(
        "</urlset>", f"<url><loc>{CEN_URL[:-5]}-2.html</loc></url></urlset>"
    )
    with pytest.raises(ScrapeError) as err:
        _run(
            CentralComputersAdapter,
            config,
            Retailer(),
            {"sitemap_product.xml": sitemap, "vcnrtx6000ada": httpx.Response(429)},
            lambda a: a.discover(RTX6000ADA),
        )
    assert err.value.kind is ErrorKind.RATE_LIMITED


# --- UNIXSurplus ---------------------------------------------------------------------------


def test_unixsurplus_condition_and_shipping_from_details(config: Config) -> None:
    obs, _ = _run(
        UnixSurplusAdapter, config, Retailer(), {UX_URL: UX_PAGE}, lambda a: a.fetch(UX_URL, P40)
    )
    # JSON-LD says NewCondition; the page says Refurbished, and the page wins.
    assert obs.condition is Condition.REFURBISHED
    assert (obs.shipping, obs.shipping_cost) == (Shipping.AVAILABLE, Decimal("0.00"))
    assert (obs.price, obs.availability) == (Decimal("350"), Availability.IN_STOCK)
    assert check_identity(P40, obs.title, None).verified
    d = evaluate(obs.model_copy(update={"identity_verified": True}), P40, Retailer(), None)
    assert d.qualifies, d.failures


def test_unixsurplus_discovery_through_the_sitemap_index(config: Config) -> None:
    found, seen = _run(
        UnixSurplusAdapter,
        config,
        Retailer(),
        {"type=products": UX_PRODUCTS, "xmlsitemap.php": UX_INDEX, UX_URL: UX_PAGE},
        lambda a: a.discover(P40),
    )
    assert [o.url for o in found] == [UX_URL]
    # index, then only its products sitemap (not pages/categories/brands), then the one page
    assert [u for u in seen if "xmlsitemap" in u] == [
        "https://unixsurplus.com/xmlsitemap.php",
        "https://unixsurplus.com/xmlsitemap.php?type=products&page=1",
    ]


def test_page_without_jsonld_is_a_parser_failure(config: Config) -> None:
    with pytest.raises(ScrapeError) as err:
        _run(
            UnixSurplusAdapter,
            config,
            Retailer(),
            {UX_URL: "<html><body><h1>Moved</h1></body></html>"},
            lambda a: a.fetch(UX_URL, P40),
        )
    assert err.value.kind is ErrorKind.PARSER


def test_removed_page(config: Config) -> None:
    with pytest.raises(ScrapeError) as err:
        _run(UnixSurplusAdapter, config, Retailer(), {}, lambda a: a.fetch(UX_URL, P40))
    assert err.value.kind is ErrorKind.REMOVED
