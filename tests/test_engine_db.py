"""Pipeline tests against the Compose Postgres, with in-memory fake adapters and notifier.
These cover persistence, dedup across runs, the run lock and retailer failure isolation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from bargain_goblin.adapters.base import ScrapeError, SupportLevel
from bargain_goblin.config import Config, Product
from bargain_goblin.db import repo
from bargain_goblin.db.schema import (
    ExecutionRow,
    ListingRow,
    NotificationRow,
    NotificationStatus,
    ObservationRow,
)
from bargain_goblin.db.session import run_lock
from bargain_goblin.engine import ExitCode, Job, Runtime, run_prune, run_scrape_job
from bargain_goblin.models import Availability, ErrorKind, Observation, Shipping
from bargain_goblin.notify.base import Deliverer, DeliveryError, Message
from tests.conftest import NOW, make_obs

pytestmark = pytest.mark.db

URL = "https://www.newegg.com/p/N82E1"


class FakeAdapter:
    support = SupportLevel.FIXTURE_TESTED
    can_discover = True

    def __init__(self, name: str, produce: Callable[[str, Product], Observation]):
        self.name = name
        self.produce = produce
        self.calls = 0

    def handles(self, url: str) -> bool:
        return self.name in url

    def item_key(self, url: str) -> str:
        return url

    async def fetch(self, url: str, product: Product) -> Observation:
        self.calls += 1
        return self.produce(url, product)

    async def discover(self, product: Product) -> list[Observation]:
        return [
            self.produce(URL, product),
            make_obs(url=URL + "-wb", title="Water block for Intel Arc Pro B65 32GB"),
        ]


class FakeNotifier:
    name = "fake"

    def __init__(self, fail: bool = False):
        self.sent: list[Message] = []
        self.fail = fail

    async def send(self, message: Message) -> None:
        if self.fail:
            raise DeliveryError("HTTP 500", retryable=True)
        self.sent.append(message)


async def _no_sleep(_: float) -> None:
    return None


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _config(config: Config) -> Config:
    # Only one product, with a direct newegg URL; all retailer throttling off.
    product = config.product("intel-arc-pro-b65").model_copy(update={"urls": [URL]})
    retailers = {
        k: v.model_copy(update={"min_request_interval_seconds": 0, "enabled": True})
        for k, v in config.retailers.items()
    }
    return config.model_copy(update={"products": [product], "retailers": retailers})


def _rt(
    db: Engine,
    config: Config,
    adapters: dict[str, Any],
    notifier: Any,
    clock: Clock,
    skipped: dict[str, str] | None = None,
) -> Runtime:
    return Runtime(
        config=_config(config),
        db=db,
        adapters=adapters,
        skipped=skipped
        if skipped is not None
        else {r: "not_implemented" for r in config.retailers if r not in adapters},
        notifier=notifier,
        deliverer=Deliverer(max_attempts=2, sleep=_no_sleep),
        clock=clock,
    )


def _count(db: Engine, model: Any) -> int:
    with Session(db) as s:
        return int(s.execute(select(func.count()).select_from(model)).scalar_one())


def _check(rt: Runtime, **kw: Any) -> tuple[dict[str, Any], ExitCode]:
    return asyncio.run(run_scrape_job(rt, Job.CHECK, **kw))


def _seq(*observations: dict[str, Any]) -> Callable[[str, Product], Observation]:
    """Adapter output that changes on each call; observed_at follows the clock."""
    state = {"i": 0}

    def produce(url: str, product: Product) -> Observation:
        kw = observations[min(state["i"], len(observations) - 1)]
        state["i"] += 1
        return make_obs(url=url, identity_verified=False, **kw)

    return produce


def test_check_persists_and_notifies_once(db: Engine, config: Config) -> None:
    clock = Clock()
    notifier = FakeNotifier()
    produce = _seq({"observed_at": NOW}, {"observed_at": NOW + timedelta(minutes=30)})
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, clock)

    summary, code = _check(rt)
    assert code is ExitCode.OK, summary
    assert summary["qualifying"] == 1 and summary["notified"] == 1
    assert len(notifier.sent) == 1
    assert "Intel Arc Pro B65" in notifier.sent[0].title

    clock.now += timedelta(minutes=30)
    summary2, _ = _check(rt)
    assert summary2["notified"] == 0  # unchanged listing: no duplicate
    assert len(notifier.sent) == 1
    assert _count(db, ObservationRow) == 2  # history is appended, not overwritten
    assert _count(db, ListingRow) == 1
    assert _count(db, ExecutionRow) == 2
    with Session(db) as s:
        n = s.execute(select(NotificationRow)).scalar_one()
        assert n.status is NotificationStatus.SENT and n.price == Decimal("949.99")


def test_offer_candidate_is_stored_and_alerted_once(db: Engine, config: Config) -> None:
    clock = Clock()
    notifier = FakeNotifier()
    close = {"price": "1100.00", "accepts_offers": True}  # the B65's max is 1000
    produce = _seq({**close, "observed_at": NOW}, {**close, "observed_at": NOW + timedelta(days=2)})
    newegg = config.retailers["newegg"].model_copy(update={"offer_within_percent": Decimal(20)})
    config = config.model_copy(update={"retailers": {**config.retailers, "newegg": newegg}})
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, clock)

    summary, _ = _check(rt)
    assert summary["qualifying"] == 0 and summary["notified"] == 1, summary
    assert notifier.sent[0].title.startswith("Make an offer:")

    clock.now += timedelta(days=2)  # past the deal cooldown: offers don't remind
    summary2, _ = _check(rt)
    assert summary2["notified"] == 0 and len(notifier.sent) == 1
    with Session(db) as s:
        assert all(o.offer_candidate for o in s.execute(select(ObservationRow)).scalars())


def test_price_drop_and_restock_cycle(db: Engine, config: Config) -> None:
    clock = Clock()
    notifier = FakeNotifier()
    t = [NOW + timedelta(minutes=30 * i) for i in range(5)]
    produce = _seq(
        {"observed_at": t[0], "price": "999.00"},
        {"observed_at": t[1], "price": "990.00"},  # <10% drop: quiet
        {"observed_at": t[2], "price": "880.00"},  # >10% drop: notify
        {"observed_at": t[3], "price": "880.00", "availability": Availability.OUT_OF_STOCK},
        {"observed_at": t[4], "price": "880.00"},  # back in stock: notify
    )
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, clock)
    sent_counts = []
    for when in t:
        clock.now = when
        _check(rt)
        sent_counts.append(len(notifier.sent))
    assert sent_counts == [1, 1, 2, 2, 3]
    assert "dropped further" in notifier.sent[1].body
    assert "back in stock" in notifier.sent[2].body


def test_failed_scrape_is_not_out_of_stock(db: Engine, config: Config) -> None:
    clock = Clock()
    notifier = FakeNotifier()
    state = {"i": 0}

    def produce(url: str, product: Product) -> Observation:
        state["i"] += 1
        if state["i"] == 2:
            raise ScrapeError(ErrorKind.NETWORK, "connection reset")
        return make_obs(url=url, observed_at=clock.now)

    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, clock)
    for i in range(3):
        clock.now = NOW + timedelta(minutes=30 * i)
        summary, code = _check(rt)
        if i == 1:
            assert code is ExitCode.FAILED
            assert summary["retailers"]["newegg"]["failures"][0]["kind"] == "network"
    # The failure in the middle must not count as out-of-stock -> back-in-stock.
    assert len(notifier.sent) == 1
    assert _count(db, ObservationRow) == 2


def test_one_retailer_failing_does_not_stop_others(db: Engine, config: Config) -> None:
    def broken(url: str, product: Product) -> Observation:
        raise RuntimeError("adapter bug")

    cfg = _config(config)
    product = cfg.products[0].model_copy(
        update={"urls": [URL, "https://www.bhphotovideo.com/c/product/1"]}
    )
    notifier = FakeNotifier()
    rt = _rt(
        db,
        config,
        {
            "newegg": FakeAdapter("newegg", lambda u, p: make_obs(url=u)),
            "bhphoto": FakeAdapter("bhphoto", broken),
        },
        notifier,
        Clock(),
    )
    rt.config = cfg.model_copy(update={"products": [product]})
    summary, code = _check(rt)
    assert code is ExitCode.PARTIAL
    assert summary["retailers"]["newegg"]["status"] == "ok"
    assert summary["retailers"]["bhphoto"]["failures"][0]["kind"] == "parser"
    assert len(notifier.sent) == 1


def test_pickup_only_listing_does_not_notify(db: Engine, config: Config) -> None:
    notifier = FakeNotifier()
    produce = _seq({"shipping": Shipping.UNAVAILABLE, "pickup": Shipping.AVAILABLE})
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, Clock())
    summary, _ = _check(rt)
    assert summary["qualifying"] == 0
    assert notifier.sent == []


def test_failed_delivery_is_recorded_and_retried_next_run(db: Engine, config: Config) -> None:
    clock = Clock()
    notifier = FakeNotifier(fail=True)
    produce = _seq({"observed_at": NOW}, {"observed_at": NOW + timedelta(minutes=30)})
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, notifier, clock)
    summary, _ = _check(rt)
    assert summary["notify_failed"] == 1
    with Session(db) as s:
        n = s.execute(select(NotificationRow)).scalar_one()
        assert n.status is NotificationStatus.FAILED and n.attempts == 2
    notifier.fail = False
    clock.now += timedelta(minutes=30)
    summary2, _ = _check(rt)
    assert summary2["notified"] == 1


def test_overlapping_run_is_refused(db: Engine, config: Config) -> None:
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", _seq({}))}, FakeNotifier(), Clock())
    with run_lock(db, "check"):
        _, code = _check(rt)
    assert code is ExitCode.LOCKED
    assert _count(db, ExecutionRow) == 0


def test_concurrent_claims_send_once(db: Engine, config: Config) -> None:
    """Two runs racing on the same event: the unique dedup key lets only one claim it."""
    from bargain_goblin.rules import EventKind, NotifyEvent, Reason

    cfg = _config(config)
    with Session(db) as s, s.begin():
        repo.sync_config(s, cfg, {"newegg": "fixture_tested"})
        lid = repo.upsert_listing(s, make_obs())
    ev = NotifyEvent(EventKind.DEAL, Reason.FIRST, "deal|949.99|in_stock|after:0")
    with Session(db) as s1, Session(db) as s2:
        oid = None
        a = repo.claim_notification(s1, lid, oid, ev, Decimal("949.99"))  # type: ignore[arg-type]
        s1.commit()
        b = repo.claim_notification(s2, lid, oid, ev, Decimal("949.99"))  # type: ignore[arg-type]
        s2.commit()
    assert a is not None and b is None


def test_no_runnable_adapters_is_an_honest_failure(db: Engine, config: Config) -> None:
    rt = _rt(db, config, {}, FakeNotifier(), Clock())
    summary, code = _check(rt)
    assert code is ExitCode.FAILED
    assert "nothing ran" in summary["note"]
    assert set(summary["skipped_retailers"]) == {
        "newegg",
        "bhphoto",
        "microcenter",
        "provantage",
        "ebay",
    }


def test_discover_stores_only_identity_matches(db: Engine, config: Config) -> None:
    notifier = FakeNotifier()
    rt = _rt(
        db,
        config,
        {"newegg": FakeAdapter("newegg", lambda u, p: make_obs(url=u))},
        notifier,
        Clock(),
    )
    summary, code = asyncio.run(run_scrape_job(rt, Job.DISCOVER))
    assert code is ExitCode.OK
    assert summary["retailers"]["newegg"]["identity_rejected"] == 1
    with Session(db) as s:
        assert list(s.execute(select(ListingRow.url)).scalars()) == [URL]


def test_discover_finding_nothing_is_ok(db: Engine, config: Config) -> None:
    """A search that runs and matches nothing (the retailer doesn't carry it) isn't a failure."""
    adapter = FakeAdapter("newegg", lambda u, p: make_obs(url=u))
    adapter.discover = _found_nothing  # type: ignore[method-assign]
    rt = _rt(db, config, {"newegg": adapter}, FakeNotifier(), Clock())
    summary, code = asyncio.run(run_scrape_job(rt, Job.DISCOVER))
    assert code is ExitCode.OK
    assert summary["note"] == "no matching listings found"
    assert summary["retailers"]["newegg"]["status"] == "ok"


def test_check_with_no_listings_yet_is_ok(db: Engine, config: Config) -> None:
    """Before the first discover finds anything, check has nothing to fetch: ok, with a note."""
    adapter = FakeAdapter("newegg", lambda u, p: make_obs(url=u))
    rt = _rt(db, config, {"newegg": adapter}, FakeNotifier(), Clock())
    rt.config = rt.config.model_copy(
        update={"products": [p.model_copy(update={"urls": []}) for p in rt.config.products]}
    )
    summary, code = _check(rt)
    assert code is ExitCode.OK
    assert adapter.calls == 0
    assert summary["note"].startswith("no listings to check yet")


async def _found_nothing(product: Product) -> list[Observation]:
    return []


def test_prune_respects_retention(db: Engine, config: Config) -> None:
    clock = Clock()
    produce = _seq({"observed_at": NOW - timedelta(days=400)}, {"observed_at": NOW})
    rt = _rt(db, config, {"newegg": FakeAdapter("newegg", produce)}, None, clock)
    _check(rt)
    _check(rt)
    summary, code = run_prune(rt)
    assert code is ExitCode.OK
    assert summary["deleted_observations"] == 1
    assert _count(db, ObservationRow) == 1
