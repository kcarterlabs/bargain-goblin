"""Shopify adapter against real predictive-search responses (tests/fixtures/shopify). No network."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from bargain_goblin.adapters.base import REGISTRY, ScrapeError, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.shopify import ShopifyAdapter, condition_from_title
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.identity import check_identity
from bargain_goblin.models import Availability, Condition, ErrorKind, Shipping
from bargain_goblin.rules import evaluate

FIX = Path(__file__).parent / "fixtures" / "shopify"
ALTA = json.loads((FIX / "alta_suggest_rtx_a5000.json").read_text())
SMS = json.loads((FIX / "savemyserver_suggest_tesla.json").read_text())

A5000 = Product.model_validate(
    {
        "id": "nvidia-rtx-a5000",
        "name": "NVIDIA RTX A5000",
        "manufacturer": "NVIDIA",
        "match": {
            "include": ["RTX A5000"],
            "exclude": ["Ada", "Mobile"],
            "brand_terms": ["Quadro"],
        },
        "purchase": {"max_price": 2500, "condition": ["new", "refurbished", "open_box", "used"]},
    }
)
STORE = Retailer(online_only=True, default_condition=Condition.USED, min_request_interval_seconds=0)
A5000_URL = (
    "https://altatechnologies.com/products/hp-video-cards-and-accelerators?variant=50646279684381"
)


async def _no_sleep(_: float) -> None:
    return None


def _run(
    config: Config, retailer: Retailer | None, handler, fn, base="https://altatechnologies.com"
):  # type: ignore[no-untyped-def]
    name = "altatechnologies" if "alta" in base else "savemyserver"
    retailers = dict(config.retailers)
    if retailer is not None:
        retailers[name] = retailer
    cfg = config.model_copy(update={"retailers": retailers})
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            http = PoliteFetcher(client, name, 0, sleep=_no_sleep, backoff=lambda n: 0.0)
            return await fn(ShopifyAdapter(name, base, cfg, client, http=http))

    return asyncio.run(go()), requests


def _serve(body: object):  # type: ignore[no-untyped-def]
    return lambda request: httpx.Response(200, json=body)


@pytest.mark.parametrize(
    ("title", "cond"),
    [
        ("NVIDIA Tesla T4 16GB - New Open Box", Condition.OPEN_BOX),
        ("Dell RTX A5000 24GB Refurbished", Condition.REFURBISHED),
        ("PNY RTX A6000 48GB pulled from working system", Condition.USED),
        ("HPE Tesla V100 32GB Pre-Owned", Condition.USED),
        ("NVIDIA A100 40GB Brand New Factory Sealed", Condition.NEW),
        ("RTX 3090 for parts, no display", Condition.UNKNOWN),
        ("GPU NVIDIA RTX A5000 24Gb DDR6", None),  # nothing said: the store default decides
    ],
)
def test_condition_from_title(title: str, cond: Condition | None) -> None:
    assert condition_from_title(title) is cond


def test_registered_stores() -> None:
    for name in ("altatechnologies", "savemyserver"):
        entry = REGISTRY[name]
        assert entry.support is SupportLevel.FIXTURE_TESTED and entry.factory is not None


def test_variants_become_listings(config: Config) -> None:
    found, reqs = _run(config, STORE, _serve(ALTA), lambda a: a.discover(A5000))
    by_url = {o.url: o for o in found}
    o = by_url[A5000_URL]
    assert o.title == "Video cards and accelerators - GPU NVIDIA RTX A5000 24Gb DDR6"
    assert (o.price, o.availability) == (Decimal("2199.00"), Availability.IN_STOCK)
    assert o.condition is Condition.USED  # the store's declared default; the title says nothing
    assert (o.shipping, o.pickup) == (Shipping.AVAILABLE, Shipping.UNAVAILABLE)
    assert o.is_marketplace is False and o.seller is None

    (req,) = reqs
    assert req.url.path == "/search/suggest.json"
    q = parse_qs(req.url.query.decode())
    assert q == {
        "q": ["NVIDIA RTX A5000"],
        "resources[type]": ["product"],
        "resources[limit]": ["10"],
    }


def test_quote_only_items_have_no_price(config: Config) -> None:
    found, _ = _run(config, STORE, _serve(ALTA), lambda a: a.discover(A5000))
    a2000 = [o for o in found if "A2000" in o.title]
    assert a2000 and all(o.price is None for o in a2000)  # $0.00 = request a quote
    assert all(o.availability is Availability.OUT_OF_STOCK for o in a2000)


def test_without_store_facts_nothing_is_assumed(config: Config) -> None:
    found, _ = _run(
        config, Retailer(min_request_interval_seconds=0), _serve(ALTA), lambda a: a.discover(A5000)
    )
    o = next(o for o in found if o.url == A5000_URL)
    assert (o.condition, o.shipping) == (Condition.UNKNOWN, Shipping.UNKNOWN)
    d = evaluate(o.model_copy(update={"identity_verified": True}), A5000, Retailer(), None)
    assert not d.qualifies
    assert "condition unknown not accepted" in d.failures and "shipping is unknown" in d.failures


def test_identity_and_rules_on_the_real_response(config: Config) -> None:
    found, _ = _run(config, STORE, _serve(ALTA), lambda a: a.discover(A5000))
    o = next(o for o in found if o.url == A5000_URL)
    assert check_identity(A5000, o.title, None).verified
    d = evaluate(o.model_copy(update={"identity_verified": True}), A5000, STORE, None)
    assert d.qualifies, d.failures
    # The A2000s don't pass identity for the A5000.
    assert not any(
        check_identity(A5000, x.title, None).verified for x in found if "A2000" in x.title
    )


def test_product_without_variant_detail(config: Config) -> None:
    tesla = A5000.model_copy(update={"id": "x", "name": "Tesla"})
    found, _ = _run(
        config, STORE, _serve(SMS), lambda a: a.discover(tesla), base="https://savemyserver.com"
    )
    (o,) = found
    assert o.price == Decimal("3659.99") and o.availability is Availability.IN_STOCK
    assert o.url.startswith("https://savemyserver.com/products/dell-vxrail-v570f")


def test_check_uses_one_search_per_product(config: Config) -> None:
    async def check(a: ShopifyAdapter):  # type: ignore[no-untyped-def]
        first = await a.fetch(A5000_URL, A5000)
        again = await a.fetch(A5000_URL + "&_pos=1", A5000)  # tracking params don't matter
        return first, again

    (first, again), reqs = _run(config, STORE, _serve(ALTA), check)
    assert first.price == again.price == Decimal("2199.00")
    assert len(reqs) == 1


def test_listing_missing_from_results_is_unknown_not_out_of_stock(config: Config) -> None:
    async def gone(a: ShopifyAdapter):  # type: ignore[no-untyped-def]
        await a.fetch("https://altatechnologies.com/products/some-other-gpu?variant=1", A5000)

    with pytest.raises(ScrapeError) as err:
        _run(config, STORE, _serve(ALTA), gone)
    assert err.value.kind is ErrorKind.UNKNOWN_AVAILABILITY


def test_rate_limit_is_classified(config: Config) -> None:
    with pytest.raises(ScrapeError) as err:
        _run(
            config,
            STORE,
            lambda r: httpx.Response(429, headers={"Retry-After": "1"}),
            lambda a: a.discover(A5000),
        )
    assert err.value.kind is ErrorKind.RATE_LIMITED


def test_handles_only_its_own_store(config: Config) -> None:
    async def check(a: ShopifyAdapter):  # type: ignore[no-untyped-def]
        return (
            a.handles("https://altatechnologies.com/products/x"),
            a.handles("https://www.altatechnologies.com/products/x"),
            a.handles("https://savemyserver.com/products/x"),
        )

    result, _ = _run(config, STORE, _serve(ALTA), check)
    assert result == (True, True, False)
