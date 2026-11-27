"""In-process cron scheduler for `serve`. Jobs run one at a time; the Postgres run lock
additionally keeps them from overlapping with manual or externally scheduled runs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from croniter import croniter

from bargain_goblin.config import Schedules

log = logging.getLogger(__name__)

JobFn = Callable[[], Coroutine[Any, Any, object]]


def next_runs(schedules: Schedules, tz: str, now: datetime) -> dict[str, datetime]:
    local = now.astimezone(ZoneInfo(tz))
    return {
        "check": croniter(schedules.price_check, local).get_next(datetime),
        "discover": croniter(schedules.product_discovery, local).get_next(datetime),
        "prune": croniter(schedules.prune, local).get_next(datetime),
    }


async def run_forever(
    schedules: Schedules,
    tz: str,
    jobs: dict[str, JobFn],
    stop: asyncio.Event,
    clock: Callable[[], datetime],
) -> None:
    upcoming = next_runs(schedules, tz, clock())
    log.info("scheduler started", extra={"next": {k: v.isoformat() for k, v in upcoming.items()}})
    while not stop.is_set():
        name, when = min(upcoming.items(), key=lambda kv: kv[1])
        delay = (when - clock()).total_seconds()
        if delay > 0:
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                break  # stop requested while waiting
            except TimeoutError:
                pass
        job = asyncio.create_task(jobs[name]())
        stopper = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait({job, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if job not in done:
            # Shutting down mid-run. Per-observation transactions keep the DB consistent;
            # an undelivered notification is retried on the next run.
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            log.info("job cancelled for shutdown", extra={"job": name})
            break
        stopper.cancel()
        if (exc := job.exception()) is not None:
            log.error("job crashed", extra={"job": name}, exc_info=exc)
        else:
            log.info(
                "job summary", extra={"job": name, "summary": json.dumps(job.result(), default=str)}
            )
        # Recompute from now, skipping any slots missed while the job ran.
        upcoming[name] = next_runs(schedules, tz, clock())[name]
    log.info("scheduler stopped")
