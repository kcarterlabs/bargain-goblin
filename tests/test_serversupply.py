"""ServerSupply against sanitized real fixtures (scripts/make_fixture.py, pages fetched
2026-11-28). No network."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from bargain_goblin.adapters.base import REGISTRY, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.serversupply import ServerSupplyAdapter, condition_of, query_for
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.identity import check_identity
from bargain_goblin.models import Availability, Condition, Shipping
from bargain_goblin.rules import evaluate

FIX = Path(__file__).parent / "fixtures" / "serversupply"
SEARCH = (FIX / "search_rtx_a5000.html").read_text()
PAGE = (FIX / "product_a5000_call.html").read_text()
URL1 = "https://www.serversupply.com/GPU/GDDR6/32GB/NVIDIA/900-5G132-2240-000_406113.htm"
URL2 = "https://www.serversupply.com/GPU/GDDR6/32GB/NVIDIA/699-5G132-0550-F00_404321.htm"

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
        "purchase": {"max_price": 8000, "condition": ["new", "refurbished", "open_box", "used"]},
    }
)


async def _no_sleep(_: float) -> None:
    return None


def _run(config: Config, routes: dict[str, str], fn):  # type: ignore[no-untyped-def]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        for key, body in routes.items():
            if key in str(request.url):
                return httpx.Response(200, text=body)
        return httpx.Response(404)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            http = PoliteFetcher(client, "serversupply", 0, sleep=_no_sleep, backoff=lambda n: 0.0)
            return await fn(ServerSupplyAdapter(config, client, http=http))

    return asyncio.run(go()), seen


def test_registered() -> None:
    assert REGISTRY["serversupply"].support is SupportLevel.FIXTURE_TESTED


def test_page_availability_beats_jsonld(config: Config) -> None:
    obs, _ = _run(config, {"406113": PAGE}, lambda a: a.fetch(URL1, A5000))
    # JSON-LD says InStock; the page says "Call (eta 1-2 Weeks)".
    assert obs.availability is Availability.BACKORDERED
    assert obs.condition is Condition.NEW  # "Condition : Brand New"
    assert (obs.shipping, obs.shipping_cost) == (Shipping.AVAILABLE, Decimal("0.00"))
    assert (obs.price, obs.mpn) == (Decimal("6025"), "900-5G132-2240-000")
    assert check_identity(A5000, obs.title, None).verified
    d = evaluate(obs.model_copy(update={"identity_verified": True}), A5000, Retailer(), None)
    assert not d.qualifies and "availability is backordered" in d.failures


@pytest.mark.parametrize(
    ("text", "availability"),
    [
        ("Call(eta 1-2 Weeks)", Availability.BACKORDERED),
        ("In Stock", Availability.IN_STOCK),
        ("Out of Stock", Availability.OUT_OF_STOCK),
        ("Discontinued", Availability.UNKNOWN),
    ],
)
def test_availability_text(config: Config, text: str, availability: Availability) -> None:
    page = PAGE.replace("Call(eta 1-2 Weeks)", text).replace("<b> Call</b>", f"<b> {text}</b>")
    page = page.replace("Availability :<b> Call", f"Availability :<b> {text}")
    obs, _ = _run(config, {"406113": page}, lambda a: a.fetch(URL1, A5000))
    assert obs.availability is availability


def test_no_availability_text_is_unknown_not_jsonld(config: Config) -> None:
    page = PAGE.replace("Availability", "Lead")
    obs, _ = _run(config, {"406113": page}, lambda a: a.fetch(URL1, A5000))
    assert obs.availability is Availability.UNKNOWN


@pytest.mark.parametrize(
    ("text", "cond"),
    [
        ("Brand New", Condition.NEW),
        ("Refurbished", Condition.REFURBISHED),
        ("NEW ", Condition.NEW),
        ("Spare", None),  # undefined grade: never qualifies
    ],
)
def test_conditions(text: str, cond: Condition | None) -> None:
    assert condition_of(text) is cond


def test_discovery_uses_the_search_page(config: Config) -> None:
    found, seen = _run(
        config,
        {"query_parts.asp": SEARCH, "406113": PAGE, "404321": PAGE},
        lambda a: a.discover(A5000),
    )
    assert [o.url for o in found] == [URL1, URL2]
    search = seen[0]
    assert search.url.path == "/products/part_search/query_parts.asp"
    assert parse_qs(search.url.query.decode()) == {"q": ["RTX A5000"]}
    assert query_for(A5000) == "RTX A5000"


def test_tiles_without_the_include_phrase_are_not_fetched(config: Config) -> None:
    other = A5000.model_copy(
        update={"match": A5000.match.model_copy(update={"include": ["RTX A6000"]})}
    )
    found, seen = _run(
        config, {"query_parts.asp": SEARCH, "406113": PAGE}, lambda a: a.discover(other)
    )
    assert found == [] and len(seen) == 1  # only the search itself
