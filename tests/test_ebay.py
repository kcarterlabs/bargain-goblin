"""eBay adapter against synthetic fixtures (tests/fixtures/ebay/README.md). No network."""

from __future__ import annotations

import asyncio
import base64
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from bargain_goblin.adapters.base import AdapterUnavailable, ScrapeError
from bargain_goblin.adapters.ebay import (
    EbayAdapter,
    condition_filter,
    legacy_id,
    search_filter,
)
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.engine import build_adapters
from bargain_goblin.identity import check_identity
from bargain_goblin.models import Availability, Condition, ErrorKind, Shipping
from bargain_goblin.rules import evaluate

FIX = Path(__file__).parent / "fixtures" / "ebay"
TOKEN = json.loads((FIX / "token.json").read_text())
SEARCH = json.loads((FIX / "search_rtx3090.json").read_text())
ITEM_ACTIVE = json.loads((FIX / "item_active.json").read_text())
ITEM_ENDED = json.loads((FIX / "item_ended.json").read_text())
ENV = {"EBAY_CLIENT_ID": "test-client-id", "EBAY_CLIENT_SECRET": "s3cret-never-shown"}

RTX3090 = Product.model_validate(
    {
        "id": "nvidia-rtx-3090",
        "name": "NVIDIA GeForce RTX 3090",
        "manufacturer": "NVIDIA",
        "match": {"include": ["RTX 3090"], "exclude": ["3090 Ti"], "brand_terms": ["GeForce"]},
        "purchase": {
            "max_price": 1100,
            "exceptional_price": 850,
            "condition": ["new", "refurbished", "open_box", "used"],
        },
    }
)
A5000 = Product.model_validate(
    {
        "id": "nvidia-rtx-a5000",
        "name": "NVIDIA RTX A5000",
        "manufacturer": "NVIDIA",
        "match": {"include": ["RTX A5000"]},
        "purchase": {"max_price": 850, "condition": ["new", "refurbished", "open_box", "used"]},
    }
)
EBAY = Retailer(
    allow_marketplace=True,
    min_seller_feedback_score=100,
    min_seller_feedback_percent=Decimal("98.5"),
)


class Fake:
    """A MockTransport handler that records requests and answers by path."""

    def __init__(self, routes: dict[str, list[httpx.Response]]):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for path, responses in self.routes.items():
            if request.url.path.endswith(path):
                return responses.pop(0) if len(responses) > 1 else responses[0]
        return httpx.Response(404, json={"errors": [{"errorId": 11001}]})

    def calls(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(path)]


def _ok(body: object) -> httpx.Response:
    return httpx.Response(200, json=body)


def _routes(**extra: list[httpx.Response]) -> dict[str, list[httpx.Response]]:
    return {"/oauth2/token": [_ok(TOKEN)], "/item_summary/search": [_ok(SEARCH)], **extra}


async def _no_sleep(_: float) -> None:
    return None


def _run(config: Config, fake: Fake, fn, env=ENV, clock=None):  # type: ignore[no-untyped-def]
    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
            http = PoliteFetcher(client, "ebay", 0, sleep=_no_sleep, backoff=lambda n: 0.0)
            kw = {"monotonic": clock} if clock else {}
            adapter = EbayAdapter(config, client, http=http, env=env, **kw)
            return await fn(adapter)

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.ebay.com/itm/110000000001", "110000000001"),
        ("https://www.ebay.com/itm/110000000001?hash=item1a&var=0", "110000000001"),
        ("https://www.ebay.com/itm/asus-rtx-3090-oc/110000000001", "110000000001"),
        ("https://www.ebay.com/sch/i.html?_nkw=3090", None),
    ],
)
def test_legacy_id(url: str, expected: str | None) -> None:
    assert legacy_id(url) == expected


def test_search_filter_follows_the_products_rules() -> None:
    f = search_filter(RTX3090)
    assert "buyingOptions:{FIXED_PRICE}" in f
    assert "deliveryCountry:US" in f
    # A floor at a quarter of max_price keeps accessories out of the cheapest 50.
    assert "price:[275..1100.00],priceCurrency:USD" in f
    assert condition_filter([Condition.NEW, Condition.OPEN_BOX]) == "conditionIds:{1000|1500}"
    refurb = condition_filter([Condition.REFURBISHED]) or ""
    assert all(i in refurb for i in ("2000", "2010", "2020", "2030", "2500"))
    # Never "for parts" (7000) or "new with defects" (1750), whatever is accepted.
    everything = condition_filter(list(Condition)) or ""
    assert "7000" not in everything and "1750" not in everything


def test_search_stays_in_the_graphics_card_category(config: Config) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "oauth2/token" in str(request.url):
            return httpx.Response(200, json=TOKEN)
        return httpx.Response(200, json=SEARCH)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            http = PoliteFetcher(client, "ebay", 0)
            await EbayAdapter(config, client, http=http, env=ENV).discover(RTX3090)

    asyncio.run(run())
    search = next(r for r in seen if "item_summary/search" in str(r.url))
    assert search.url.params["category_ids"] == "27386"


def test_missing_credentials_skip_the_retailer(config: Config, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    cfg = config.model_copy(
        update={"retailers": {**config.retailers, "ebay": Retailer(allow_marketplace=True)}}
    )
    with pytest.raises(AdapterUnavailable):
        EbayAdapter(cfg, httpx.AsyncClient(), env={})
    adapters, skipped = build_adapters(cfg, httpx.AsyncClient())
    assert "ebay" not in adapters
    assert skipped["ebay"].startswith("unavailable: EBAY_CLIENT_ID")


def test_discover_maps_search_results(config: Config) -> None:
    fake = Fake(_routes())
    found = _run(config, fake, lambda a: a.discover(RTX3090))
    by_id = {o.retailer_sku: o for o in found}
    assert set(by_id) == {f"11000000000{i}" for i in range(1, 6)}

    o = by_id["110000000001"]
    assert o.url == "https://www.ebay.com/itm/110000000001"  # canonical, tracking params gone
    assert (o.price, o.currency, o.condition) == (Decimal("799.99"), "USD", Condition.USED)
    assert (o.availability, o.shipping, o.shipping_cost) == (
        Availability.IN_STOCK,
        Shipping.AVAILABLE,
        Decimal("0.00"),
    )
    assert o.seller is None  # usernames are never kept
    assert (o.seller_feedback_score, o.seller_feedback_percent) == (5120, Decimal("99.8"))
    assert o.is_marketplace is True

    assert by_id["110000000002"].condition is Condition.OPEN_BOX
    assert by_id["110000000003"].shipping_cost is None  # calculated: unknown, still ships
    assert by_id["110000000004"].condition is Condition.UNKNOWN  # for parts never qualifies
    assert by_id["110000000005"].availability is Availability.UNKNOWN  # auction only

    # The search request itself.
    # Two: up to max_price, and (the example config sets offer_within_percent) the offer band.
    search, offers = fake.calls("/item_summary/search")
    assert "BEST_OFFER" in offers.url.params["filter"]
    assert "price:[1100.00..1320.00]" in offers.url.params["filter"]
    q = parse_qs(search.url.query.decode())
    assert q["q"] == ["NVIDIA GeForce RTX 3090"] and q["sort"] == ["price"]
    assert search.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    assert search.headers["Authorization"] == "Bearer " + TOKEN["access_token"]


def test_token_request_and_reuse(config: Config) -> None:
    fake = Fake(_routes())

    async def twice(a: EbayAdapter):  # type: ignore[no-untyped-def]
        await a.discover(RTX3090)
        await a.discover(A5000)

    _run(config, fake, twice)
    (tok,) = fake.calls("/oauth2/token")  # one token for both searches
    assert tok.method == "POST"
    expected = base64.b64encode(b"test-client-id:s3cret-never-shown").decode()
    assert tok.headers["Authorization"] == f"Basic {expected}"
    body = parse_qs(tok.content.decode())
    assert body == {
        "grant_type": ["client_credentials"],
        "scope": ["https://api.ebay.com/oauth/api_scope"],
    }


def test_token_renewed_before_expiry(config: Config) -> None:
    fake = Fake(_routes())
    now = [0.0]

    async def later(a: EbayAdapter):  # type: ignore[no-untyped-def]
        await a.discover(RTX3090)
        now[0] += 7200 - 300 + 1  # inside the 5-minute margin
        await a.discover(A5000)

    _run(config, fake, later, clock=lambda: now[0])
    assert len(fake.calls("/oauth2/token")) == 2


def test_rejected_credentials_never_leak(config: Config) -> None:
    fake = Fake(_routes(**{"/oauth2/token": [httpx.Response(401, text="invalid_client s3cret")]}))
    with pytest.raises(ScrapeError) as err:
        _run(config, fake, lambda a: a.discover(RTX3090))
    assert err.value.kind is ErrorKind.ACCESS_DENIED
    assert "s3cret" not in str(err.value) and "test-client-id" not in str(err.value)


def test_expired_token_is_replaced_once(config: Config) -> None:
    fake = Fake(
        _routes(
            **{"/item_summary/search": [httpx.Response(401), _ok(SEARCH)]},
        )
    )
    found = _run(config, fake, lambda a: a.discover(RTX3090))
    assert len(found) == 5
    assert len(fake.calls("/oauth2/token")) == 2


def test_check_uses_one_search_per_product(config: Config) -> None:
    fake = Fake(_routes())

    async def check(a: EbayAdapter):  # type: ignore[no-untyped-def]
        return [
            await a.fetch(f"https://www.ebay.com/itm/11000000000{i}", RTX3090) for i in (1, 2, 3)
        ]

    obs = _run(config, fake, check)
    assert [o.price for o in obs] == [Decimal("799.99"), Decimal("1049.00"), Decimal("999.00")]
    # The main search and the offer band's, however many listings are checked.
    assert len(fake.calls("/item_summary/search")) == 2
    assert fake.calls("/get_item_by_legacy_id") == []


def test_listing_missing_from_search_is_fetched_alone(config: Config) -> None:
    fake = Fake(_routes(**{"/get_item_by_legacy_id": [_ok(ITEM_ACTIVE)]}))
    o = _run(config, fake, lambda a: a.fetch("https://www.ebay.com/itm/110000000009", A5000))
    (req,) = fake.calls("/get_item_by_legacy_id")
    assert parse_qs(req.url.query.decode()) == {"legacy_item_id": ["110000000009"]}
    assert (o.price, o.availability, o.shipping_cost) == (
        Decimal("1150.00"),
        Availability.IN_STOCK,
        Decimal("15.00"),
    )
    # Above max_price: it is recorded (price history) but doesn't qualify.
    assert not evaluate(
        o.model_copy(update={"identity_verified": True}), A5000, EBAY, None
    ).qualifies


def test_ended_listing_is_removed_and_not_fetched_again(config: Config) -> None:
    fake = Fake(_routes(**{"/get_item_by_legacy_id": [_ok(ITEM_ENDED)]}))

    async def twice(a: EbayAdapter):  # type: ignore[no-untyped-def]
        kinds = []
        for _ in range(2):
            try:
                await a.fetch("https://www.ebay.com/itm/110000000010", A5000)
            except ScrapeError as exc:
                kinds.append(exc.kind)
        return kinds

    assert _run(config, fake, twice) == [ErrorKind.REMOVED, ErrorKind.REMOVED]
    assert len(fake.calls("/get_item_by_legacy_id")) == 1


def test_identity_and_rules_on_ebay_results(config: Config) -> None:
    """End to end on the fixture: which results would alert for the RTX 3090 product."""
    fake = Fake(_routes())
    found = _run(config, fake, lambda a: a.discover(RTX3090))
    verdict = {}
    for o in found:
        ident = check_identity(RTX3090, o.title, o.mpn)
        o = o.model_copy(update={"identity_verified": ident.verified})
        d = evaluate(o, RTX3090, EBAY, None)
        verdict[o.retailer_sku] = (ident.verified, d.qualifies, d.exceptional, d.failures)
    assert verdict["110000000001"][:3] == (True, True, True)  # used, $799.99, 5120 / 99.8%
    assert verdict["110000000002"][:2] == (True, False)  # 97.9% < 98.5%
    assert any("feedback 97.9%" in f for f in verdict["110000000002"][3])
    assert verdict["110000000003"][0] is False  # 3090 Ti excluded
    assert verdict["110000000004"][0] is False  # "for parts" (default exclude)
    assert verdict["110000000005"][1] is False  # auction only: availability unknown


def test_unknown_feedback_fails_the_rule(config: Config) -> None:
    fake = Fake(_routes())
    (o, *_) = _run(config, fake, lambda a: a.discover(RTX3090))
    o = o.model_copy(
        update={
            "identity_verified": True,
            "seller_feedback_score": None,
            "seller_feedback_percent": None,
        }
    )
    failures = evaluate(o, RTX3090, EBAY, None).failures
    assert "seller feedback score unknown" in failures
    assert "seller feedback percent unknown" in failures
