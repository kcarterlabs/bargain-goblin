"""Micro Center adapter against sanitized fixtures (tests/fixtures/microcenter, made with
scripts/make_fixture.py from pages fetched 2026-11-27). No network."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from bargain_goblin.adapters.base import REGISTRY, ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.microcenter import (
    MicroCenterAdapter,
    canonical_url,
    item_id,
    parse_product_page,
    parse_search_tiles,
)
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.identity import check_identity
from bargain_goblin.models import Availability, Condition, ErrorKind, ExtractionStatus, Shipping
from bargain_goblin.rules import evaluate

FIX = Path(__file__).parent / "fixtures" / "microcenter"
SHIPPABLE = (FIX / "product_shippable.html").read_text()
IN_STORE = (FIX / "product_in_store_only.html").read_text()
SEARCH_GPU = (FIX / "search_gpu.html").read_text()
SEARCH_SYSTEMS = (FIX / "search_systems.html").read_text()

GPU_URL = (
    "https://www.microcenter.com/product/713300/"
    "asus-nvidia-geforce-rtx-5090-rog-astral-edition-20-oc-quad-fan-graphics-card"
)
KB_URL = "https://www.microcenter.com/product/693722/protoarc-foldable-portable-bluetooth-keyboard"

RTX5090 = Product(
    id="rtx-5090",
    name="NVIDIA GeForce RTX 5090",
    manufacturer="NVIDIA",
    match={"include": ["RTX 5090"]},
    purchase={"max_price": 4000},
)


def test_shippable_product_page() -> None:
    obs = parse_product_page(SHIPPABLE, KB_URL, "kb")
    assert obs.url == KB_URL
    assert obs.title == "ProtoArc Foldable Portable Bluetooth Keyboard"
    assert obs.price == Decimal("49.99")
    assert obs.availability is Availability.IN_STOCK
    assert obs.shipping is Shipping.AVAILABLE
    assert obs.pickup is Shipping.UNKNOWN  # no store selected
    assert obs.condition is Condition.NEW
    assert (obs.mpn, obs.retailer_sku) == ("CP012684", "841833")
    assert obs.seller == "Micro Center" and obs.is_marketplace is False
    assert obs.status is ExtractionStatus.OK


def test_in_store_only_product_is_never_shippable() -> None:
    obs = parse_product_page(IN_STORE, GPU_URL, "rtx-5090")
    assert obs.url == GPU_URL
    assert obs.title.startswith("ASUS NVIDIA GeForce RTX 5090")  # brand prepended
    assert obs.mpn == "ROGAST509032G20"
    assert obs.price is None
    assert obs.availability is Availability.OUT_OF_STOCK
    assert obs.shipping is Shipping.UNAVAILABLE
    assert obs.pickup is Shipping.AVAILABLE
    assert obs.status is ExtractionStatus.PARTIAL


def test_in_store_only_fails_shipping_rules() -> None:
    obs = parse_product_page(IN_STORE, GPU_URL, "rtx-5090")
    obs = obs.model_copy(update={"identity_verified": True})
    decision = evaluate(obs, RTX5090, Retailer(), None)
    assert not decision.qualifies
    assert "shipping is unavailable" in decision.failures
    assert "may be pickup-only" in decision.failures


def test_store_only_marker_wins_even_if_ship_button_looks_active() -> None:
    html = SHIPPABLE.replace("Usually ships in 5-7 business days.", "BUY IN STORE")
    assert parse_product_page(html, KB_URL, "kb").shipping is Shipping.UNAVAILABLE


def test_missing_buying_panel_is_unknown_not_shippable() -> None:
    start = SHIPPABLE.index('<button class="shippingOption')
    end = SHIPPABLE.index("</button>", start) + len("</button>")
    obs = parse_product_page(SHIPPABLE[:start] + SHIPPABLE[end:], KB_URL, "kb")
    assert obs.shipping is Shipping.UNKNOWN
    assert obs.status is ExtractionStatus.PARTIAL


def test_page_without_product_json_ld_is_a_parser_error() -> None:
    with pytest.raises(ScrapeError) as info:
        parse_product_page("<html><body>maintenance</body></html>", KB_URL, "kb")
    assert info.value.kind is ErrorKind.PARSER


def test_unparseable_price_is_a_parser_error() -> None:
    with pytest.raises(ScrapeError) as info:
        parse_product_page(SHIPPABLE.replace('"49.99"', '"call us"'), KB_URL, "kb")
    assert info.value.kind is ErrorKind.PARSER


def test_search_tiles() -> None:
    tiles = parse_search_tiles(SEARCH_GPU)
    assert [u for u, _ in tiles] == [
        "https://www.microcenter.com/product/714878/asus-rog-gr70-full-system-mini-pc",
        GPU_URL,
    ]
    assert tiles[1][1].startswith("ASUS NVIDIA GeForce RTX 5090 ROG Astral")


def test_systems_containing_a_gpu_are_not_the_gpu(config: Config) -> None:
    b70 = config.product("intel-arc-pro-b70")
    titles = [t for _, t in parse_search_tiles(SEARCH_SYSTEMS)]
    assert titles
    assert not [t for t in titles if check_identity(b70, t, None).verified]
    mini_pc = parse_search_tiles(SEARCH_GPU)[0][1]
    rtx5070 = Product(
        id="rtx-5070",
        name="NVIDIA GeForce RTX 5070",
        manufacturer="NVIDIA",
        match={"include": ["RTX 5070"]},
    )
    assert not check_identity(rtx5070, mini_pc, None).verified


def test_urls() -> None:
    assert item_id(GPU_URL) == "713300"
    assert item_id("https://www.microcenter.com/search/search_results.aspx") is None
    assert canonical_url("/product/1/x?src=y#top") == "https://www.microcenter.com/product/1/x"


# --- adapter over HTTP ------------------------------------------------------------------


async def _no_sleep(_: float) -> None:
    return None


def _adapter(
    config: Config, handler: Callable[[httpx.Request], httpx.Response]
) -> tuple[MicroCenterAdapter, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    http = PoliteFetcher(
        client, "microcenter", 0, max_attempts=3, sleep=_no_sleep, backoff=lambda n: 0.0
    )
    return MicroCenterAdapter(config, client, http=http), client


def _run(config: Config, handler, coro_fn):
    adapter, client = _adapter(config, handler)

    async def go():
        async with client:
            return await coro_fn(adapter)

    return asyncio.run(go())


def test_fetch_ok(config: Config) -> None:
    obs = _run(
        config,
        lambda r: httpx.Response(200, text=SHIPPABLE),
        lambda a: a.fetch(KB_URL + "?utm=x", RTX5090),
    )
    assert obs.url == KB_URL and obs.price == Decimal("49.99")


@pytest.mark.parametrize(
    ("response", "kind"),
    [
        (httpx.Response(404), ErrorKind.REMOVED),
        (httpx.Response(403, text="<title>Just a moment...</title>"), ErrorKind.ACCESS_DENIED),
        (httpx.Response(403, headers={"cf-mitigated": "challenge"}), ErrorKind.ACCESS_DENIED),
        (httpx.Response(400), ErrorKind.INVALID_RESPONSE),
        (httpx.Response(503), ErrorKind.NETWORK),
        (httpx.Response(429), ErrorKind.RATE_LIMITED),
    ],
)
def test_fetch_errors_are_classified(config: Config, response, kind) -> None:
    with pytest.raises(ScrapeError) as info:
        _run(config, lambda r: response, lambda a: a.fetch(KB_URL, RTX5090))
    assert info.value.kind is kind


def test_redirect_away_from_product_means_removed(config: Config) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if "/product/" in req.url.path:
            return httpx.Response(302, headers={"Location": "/search/search_results.aspx?Ntt=x"})
        return httpx.Response(200, text=SEARCH_GPU)

    with pytest.raises(ScrapeError) as info:
        _run(config, handler, lambda a: a.fetch(KB_URL, RTX5090))
    assert info.value.kind is ErrorKind.REMOVED


def test_retry_after_429_then_success(config: Config) -> None:
    responses = iter(
        [httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200, text=SHIPPABLE)]
    )
    obs = _run(config, lambda r: next(responses), lambda a: a.fetch(KB_URL, RTX5090))
    assert obs.price == Decimal("49.99")


def test_discover_fetches_only_identity_matches(config: Config) -> None:
    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(req.url.path)
        if req.url.path.startswith("/search/"):
            assert req.url.params["Ntt"] == "NVIDIA GeForce RTX 5090"
            return httpx.Response(200, text=SEARCH_GPU)
        return httpx.Response(200, text=IN_STORE)

    found = _run(config, handler, lambda a: a.discover(RTX5090))
    assert requested == ["/search/search_results.aspx", "/product/713300/" + GPU_URL.split("/")[-1]]
    assert [o.url for o in found] == [GPU_URL]


def test_registered_and_runnable() -> None:
    entry = REGISTRY["microcenter"]
    assert entry.support is SupportLevel.FIXTURE_TESTED and entry.factory is not None


def test_fetcher_spaces_requests() -> None:
    sleeps: list[float] = []
    now = [100.0]

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    http = PoliteFetcher(client, "microcenter", 5.0, sleep=fake_sleep, monotonic=lambda: now[0])

    async def go() -> None:
        async with client:
            await http.get("https://www.microcenter.com/a")
            now[0] += 1.5
            await http.get("https://www.microcenter.com/b")

    asyncio.run(go())
    assert sleeps == [3.5]


@pytest.mark.live
def test_live_product_page() -> None:
    """Opt-in: `make test-live`. Fetches one real page politely."""
    from bargain_goblin.config import parse_config

    cfg = parse_config("products:\n  - {id: kb, name: Keyboard, manufacturer: ProtoArc}\n", {})

    async def go():
        async with httpx.AsyncClient(
            headers={"User-Agent": cfg.settings.user_agent}, follow_redirects=True, timeout=30
        ) as client:
            return await MicroCenterAdapter(cfg, client).fetch(KB_URL, cfg.products[0])

    obs = asyncio.run(go())
    assert obs.title and obs.availability is not Availability.UNKNOWN
    assert obs.shipping is not Shipping.UNKNOWN
