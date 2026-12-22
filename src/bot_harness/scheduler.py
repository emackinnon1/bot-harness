"""Jittered scheduler: non-uniform intervals so runs don't look clockwork."""

from __future__ import annotations

import logging
import random
import time

log = logging.getLogger(__name__)


def next_run_delay(base_minutes: float, jitter_pct: float = 0.4) -> float:
    """Seconds until the next run, with +/- jitter_pct variation."""
    factor = random.uniform(1 - jitter_pct, 1 + jitter_pct)
    return base_minutes * 60 * factor


def is_paused(paused_file) -> bool:
    """True while the dashboard/CLI has engaged the scheduler pause flag."""
    return paused_file.exists()


async def wait_until_next_run(store, platform: str, base_minutes: float, paused_file=None) -> None:
    """Sleep until the persisted next-run time (or schedule one if unset).

    While the pause flag exists, sleep in short chunks and re-check instead of
    waking up and running — so a dashboard pause takes effect immediately.
    """
    import asyncio

    next_at = await store.get_next_run(platform)
    if next_at is None:
        next_at = time.time() + next_run_delay(base_minutes)
        await store.set_next_run(platform, next_at, None)
    log.info("scheduler: %s next run in %.0fs", platform, max(0.0, next_at - time.time()))
    while True:
        if paused_file is not None and is_paused(paused_file):
            log.info("scheduler: %s paused by flag; waiting", platform)
            await asyncio.sleep(5)
            continue
        remaining = next_at - time.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, 5.0))


def mark_ran(store, platform: str, base_minutes: float) -> None:
    """Record a run and schedule the next one (fire-and-forget helper)."""
    import asyncio

    async def _mark() -> None:
        await store.set_next_run(platform, time.time() + next_run_delay(base_minutes), time.time())

    asyncio.create_task(_mark())
