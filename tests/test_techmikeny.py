"""TechMikeNY against sanitized real fixtures (scripts/make_fixture.py, pages fetched
2026-11-28). No network."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import httpx

from bargain_goblin.adapters.base import REGISTRY, SupportLevel
from bargain_goblin.adapters.http import PoliteFetcher
from bargain_goblin.adapters.techmikeny import TechMikeNyAdapter
from bargain_goblin.config import Config, Product, Retailer
from bargain_goblin.models import Availability, Condition, Shipping

FIX = Path(__file__).parent / "fixtures" / "techmikeny"
COLLECTION = (FIX / "collection_graphics_cards.html").read_text()
PAGE = (FIX / "product_quadro_k1200.html").read_text()
K1200_URL = (
    "https://techmikeny.com/products/dell-nvidia-quadro-k1200-4gb-gddr5-4xminidp-pcie-video-card"
)
A5500_URL = (
    "https://techmikeny.com/products/"
    "dell-0pxxdt-nvidia-rtx-a5500-24gb-gddr6-230w-pcie-4-0-x16-fhfl-dual-slot-gpu"
)


def _product(include: list[str]) -> Product:
    return Product.model_validate(
        {"id": "x", "name": "X", "manufacturer": "NVIDIA", "match": {"include": include}}
    )


STORE = Retailer(online_only=True, default_condition=Condition.USED, min_request_interval_seconds=0)


async def _no_sleep(_: float) -> None:
    return None


def _run(config: Config, retailer: Retailer, routes: dict[str, str], fn):  # type: ignore[no-untyped-def]
    cfg = config.model_copy(update={"retailers": {**config.retailers, "techmikeny": retailer}})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        for key, body in routes.items():
            if key in url:
                return httpx.Response(200, text=body)
        return httpx.Response(404)

    async def go():  # type: ignore[no-untyped-def]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            http = PoliteFetcher(client, "techmikeny", 0, sleep=_no_sleep, backoff=lambda n: 0.0)
            return await fn(TechMikeNyAdapter(cfg, client, http=http))

    return asyncio.run(go()), seen


def test_registered() -> None:
    assert REGISTRY["techmikeny"].support is SupportLevel.FIXTURE_TESTED


def test_page_product_not_the_related_ones(config: Config) -> None:
    """Five JSON-LD Products on the page (the card plus power cables); the <h1> one wins."""
    obs, _ = _run(
        config, STORE, {"quadro-k1200": PAGE}, lambda a: a.fetch(K1200_URL, _product(["K1200"]))
    )
    assert obs.title.startswith("Nvidia Quadro K1200 4GB")
    assert obs.price == Decimal("39.95")  # not a $9.95 cable
    assert obs.availability is Availability.OUT_OF_STOCK
    assert obs.retailer_sku == "NVIDIA_K1200"
    assert (obs.condition, obs.shipping, obs.pickup) == (
        Condition.USED,
        Shipping.AVAILABLE,
        Shipping.UNAVAILABLE,
    )


def test_without_declarations_nothing_is_assumed(config: Config) -> None:
    obs, _ = _run(
        config,
        Retailer(),
        {"quadro-k1200": PAGE},
        lambda a: a.fetch(K1200_URL, _product(["K1200"])),
    )
    assert (obs.condition, obs.shipping) == (Condition.UNKNOWN, Shipping.UNKNOWN)


def test_discovery_from_the_gpu_collections(config: Config) -> None:
    """Both collection pages are read; only slug-matching products are fetched."""
    found, seen = _run(
        config,
        STORE,
        {"/collections/graphics-cards": COLLECTION, "rtx-a5500": PAGE},
        lambda a: a.discover(_product(["RTX A5500"])),
    )
    assert [u for u in seen if "/collections/" in u] == [
        "https://techmikeny.com/collections/graphics-cards",
        "https://techmikeny.com/collections/graphics-cards-value",
    ]
    assert [u for u in seen if "/products/" in u] == [A5500_URL]
    assert len(found) == 1


def test_no_match_fetches_no_product_pages(config: Config) -> None:
    found, seen = _run(
        config, STORE, {"/collections/": COLLECTION}, lambda a: a.discover(_product(["RTX 3090"]))
    )
    assert found == [] and not any("/products/" in u for u in seen)
