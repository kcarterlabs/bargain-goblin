import asyncio
import json
from decimal import Decimal

import httpx
import pytest

from bargain_goblin.config import Config, Ntfy
from bargain_goblin.notify.base import Deliverer, Message, format_event
from bargain_goblin.notify.ntfy import NtfyNotifier, split_topic_url
from bargain_goblin.retry import backoff_seconds, retry_after_seconds
from bargain_goblin.rules import EventKind, NotifyEvent, Reason
from tests.conftest import make_obs

MSG = Message(title="Deal: Intel Arc Pro B65™ $949.99", body="body", click_url="https://x/p")


def _notifier(handler, **cfg) -> tuple[NtfyNotifier, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return NtfyNotifier(Ntfy(url="https://ntfy.sh/deals-abc", **cfg), client), client


def _run(coro):
    return asyncio.run(coro)


def test_split_topic_url() -> None:
    assert split_topic_url("https://ntfy.sh/deals-abc") == ("https://ntfy.sh", "deals-abc")
    assert split_topic_url("https://h.lan/ntfy/topic") == ("https://h.lan/ntfy", "topic")
    with pytest.raises(ValueError):
        split_topic_url("https://ntfy.sh/")


def test_ntfy_posts_json_with_unicode_title() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"id": "x"})

    notifier, client = _notifier(handler, token="tk_secret")

    async def go() -> None:
        async with client:
            await notifier.send(MSG)

    _run(go())
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "https://ntfy.sh/"
    assert body["topic"] == "deals-abc"
    assert body["title"].endswith("™ $949.99")
    assert body["priority"] == 4
    assert body["click"] == "https://x/p"
    assert seen[0].headers["Authorization"] == "Bearer tk_secret"


def _deliver(responses: list[httpx.Response | Exception], attempts: int = 4):
    calls = iter(responses)
    sleeps: list[float] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nxt = next(calls)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    notifier, client = _notifier(handler)

    async def go():
        async with client:
            return await Deliverer(attempts, fake_sleep, lambda n: float(n)).deliver(notifier, MSG)

    return _run(go()), sleeps


def test_retries_transient_errors_then_succeeds() -> None:
    result, sleeps = _deliver(
        [httpx.ConnectError("boom"), httpx.Response(503), httpx.Response(200)]
    )
    assert result.sent and result.attempts == 3
    assert sleeps == [1.0, 2.0]


def test_honours_retry_after() -> None:
    result, sleeps = _deliver(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    )
    assert result.sent
    assert sleeps == [7.0]


def test_does_not_retry_client_errors() -> None:
    result, sleeps = _deliver([httpx.Response(403)])
    assert not result.sent and result.attempts == 1
    assert result.error == "ntfy returned HTTP 403"
    assert sleeps == []


def test_gives_up_after_max_attempts_without_leaking_topic() -> None:
    result, _ = _deliver([httpx.Response(500)] * 3, attempts=3)
    assert not result.sent and result.attempts == 3
    assert "deals-abc" not in (result.error or "")


def test_backoff_has_jitter_and_cap() -> None:
    assert backoff_seconds(1, rng=lambda: 1.0) == 1.0
    assert backoff_seconds(4, rng=lambda: 1.0) == 8.0
    assert backoff_seconds(20, rng=lambda: 1.0) == 60.0
    assert backoff_seconds(4, rng=lambda: 0.5) == 4.0


def test_retry_after_http_date_and_cap() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    r = httpx.Response(429, headers={"Retry-After": "Fri, 27 Nov 2026 12:00:30 GMT"})
    assert retry_after_seconds(r, now) == 30.0
    assert retry_after_seconds(httpx.Response(429, headers={"Retry-After": "99999"})) == 300.0
    assert retry_after_seconds(httpx.Response(429)) is None


def test_format_event_has_required_fields(config: Config) -> None:
    obs = make_obs(seller="Newegg", shipping_cost="0.00")
    ev = NotifyEvent(EventKind.DEAL, Reason.PRICE_DROP, "k")
    msg = format_event(
        config.product("intel-arc-pro-b65"), obs, ev, Decimal("1049.99"), "America/Los_Angeles"
    )
    assert msg.title == "Deal: Intel Arc Pro B65 $949.99 at newegg"
    for fragment in [
        "sold by Newegg",
        "$949.99",
        "previous $1,049.99",
        "target $1,000.00",
        "Shipping: available (free)",
        "2026-11-27 04:00 PST",
        obs.url,
    ]:
        assert fragment in msg.body
    assert msg.click_url == obs.url
