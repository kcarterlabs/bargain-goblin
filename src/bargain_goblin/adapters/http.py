"""Polite HTTP for adapters: per-retailer minimum interval, bounded retries with jittered
backoff, Retry-After, and classification of every failure into an ErrorKind."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx

from bargain_goblin import metrics
from bargain_goblin.adapters.base import ScrapeError
from bargain_goblin.models import ErrorKind
from bargain_goblin.retry import backoff_seconds, is_retryable_status, retry_after_seconds

Sleep = Callable[[float], Awaitable[None]]

# Markers of a bot-protection interstitial. Seeing one means "access denied": we stop and
# report it, never try to get around it.
_CHALLENGE_MARKERS = ("<title>Just a moment...</title>", "cf-chl-", "/cdn-cgi/challenge-platform")


def is_challenge(resp: httpx.Response) -> bool:
    if resp.headers.get("cf-mitigated") == "challenge":
        return True
    if resp.status_code in (403, 429, 503):
        head = resp.text[:20000]
        return any(m in head for m in _CHALLENGE_MARKERS)
    return False


class PoliteFetcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        retailer: str,
        min_interval: float,
        max_attempts: int = 3,
        sleep: Sleep = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        backoff: Callable[[int], float] = backoff_seconds,
    ):
        self._client = client
        self._retailer = retailer
        self._min_interval = min_interval
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._monotonic = monotonic
        self._backoff = backoff
        self._lock = asyncio.Lock()
        self._last: float | None = None

    async def _wait_turn(self) -> None:
        if self._last is not None:
            remaining = self._min_interval - (self._monotonic() - self._last)
            if remaining > 0:
                await self._sleep(remaining)
        self._last = self._monotonic()

    async def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """GET with retries. Returns a 2xx response or raises ScrapeError."""
        async with self._lock:
            last_kind, last_detail = ErrorKind.NETWORK, "not attempted"
            for attempt in range(1, self._max_attempts + 1):
                await self._wait_turn()
                try:
                    resp = await self._client.get(url, params=params, headers=headers)
                except httpx.TimeoutException as exc:
                    last_kind, last_detail = ErrorKind.NETWORK, f"timeout ({type(exc).__name__})"
                    delay: float | None = None
                except httpx.TransportError as exc:
                    last_kind, last_detail = ErrorKind.NETWORK, type(exc).__name__
                    delay = None
                else:
                    if resp.is_success:
                        return resp
                    if is_challenge(resp):
                        raise ScrapeError(
                            ErrorKind.ACCESS_DENIED,
                            f"bot-protection challenge (HTTP {resp.status_code})",
                        )
                    if resp.status_code in (404, 410):
                        raise ScrapeError(ErrorKind.REMOVED, f"HTTP {resp.status_code}")
                    if resp.status_code in (401, 403):
                        raise ScrapeError(ErrorKind.ACCESS_DENIED, f"HTTP {resp.status_code}")
                    if not is_retryable_status(resp.status_code):
                        raise ScrapeError(ErrorKind.INVALID_RESPONSE, f"HTTP {resp.status_code}")
                    if resp.status_code == 429:
                        metrics.RATE_LIMITED.labels(self._retailer).inc()
                        last_kind = ErrorKind.RATE_LIMITED
                    else:
                        last_kind = ErrorKind.NETWORK
                    last_detail = f"HTTP {resp.status_code}"
                    delay = retry_after_seconds(resp)
                if attempt < self._max_attempts:
                    await self._sleep(delay if delay is not None else self._backoff(attempt))
            raise ScrapeError(last_kind, f"{last_detail} after {self._max_attempts} attempts")
