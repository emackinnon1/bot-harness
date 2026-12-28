"""Humanized actions: jittered timing, chunked scrolling, curved mouse paths.

Bots are usually caught on *timing regularity* and *instantaneous* movement,
not on any single click. Everything here randomizes within human-plausible
ranges instead of using fixed delays.
"""

from __future__ import annotations

import hashlib
import math
import random

from patchright.async_api import Page


def seed_for_account(account: str) -> None:
    """Seed the RNG per account so timing patterns differ between accounts."""
    digest = hashlib.sha256(account.encode()).digest()
    random.seed(int.from_bytes(digest[:8], "big"))


def lognormal_delay(mean_ms: float = 900, sigma: float = 0.45) -> float:
    """Human reaction-time-ish delay (ms)."""
    return max(150.0, random.lognormvariate(math.log(mean_ms), sigma))


async def human_wait(page: Page, mean_ms: float = 900) -> None:
    await page.wait_for_timeout(lognormal_delay(mean_ms))


def _bezier(p0: tuple[float, float], p1: tuple[float, float],
            p2: tuple[float, float], p3: tuple[float, float], t: float) -> tuple[float, float]:
    mt = 1 - t
    return (
        mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0],
        mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1],
    )


# Mouse position tracked in Python state only — never on `window`, where a
# custom global is itself a detectable automation fingerprint.
_mouse_pos: dict[int, tuple[float, float]] = {}


async def human_move_to(page: Page, x: float, y: float) -> None:
    """Move the mouse along a curved path instead of teleporting."""
    start = _mouse_pos.get(id(page), (640.0, 400.0))
    # Control points offset perpendicular to the straight line.
    dx, dy = x - start[0], y - start[1]
    length = max(1.0, math.hypot(dx, dy))
    perp = (-dy / length, dx / length)
    bend = random.uniform(-0.25, 0.25) * length
    p1 = (start[0] + dx * 0.3 + perp[0] * bend, start[1] + dy * 0.3 + perp[1] * bend)
    p2 = (start[0] + dx * 0.7 - perp[0] * bend * 0.6, start[1] + dy * 0.7 - perp[1] * bend * 0.6)
    steps = max(8, int(length / 25))
    for i in range(1, steps + 1):
        px, py = _bezier(start, p1, p2, (x, y), i / steps)
        await page.mouse.move(px, py)
        await page.wait_for_timeout(random.uniform(8, 30))
    _mouse_pos[id(page)] = (x, y)


async def human_click(page: Page, x: float, y: float) -> None:
    await human_move_to(page, x, y)
    await page.wait_for_timeout(random.uniform(60, 220))
    await page.mouse.down()
    await page.wait_for_timeout(random.uniform(30, 90))
    await page.mouse.up()


async def human_type(page: Page, text: str) -> None:
    """Replace the focused field's current value, then type with jitter."""
    await page.keyboard.press("Control+a")
    await page.wait_for_timeout(random.uniform(40.0, 120.0))
    for ch in text:
        await page.keyboard.type(ch)
        delay = random.lognormvariate(math.log(85), 0.5)
        if ch in ".!?,":
            delay += random.uniform(120, 350)  # humans pause at punctuation
        await page.wait_for_timeout(max(20.0, delay))


async def human_scroll(page: Page, direction: int = 1) -> None:
    """Scroll in small chunks with pauses, like reading."""
    for _ in range(random.randint(2, 4)):
        await page.mouse.wheel(0, direction * random.randint(180, 420))
        await page.wait_for_timeout(random.uniform(250, 700))


async def human_navigate(page: Page, url: str) -> None:
    await human_wait(page, mean_ms=600)
    await page.goto(url, wait_until="domcontentloaded")
    # Re-apply fingerprint normalization lost on the full page load.
    from bot_harness.browser.driver import BrowserDriver

    driver = getattr(page, "_bh_driver", None)
    if isinstance(driver, BrowserDriver):
        await driver.apply_persona_mask(page)
    await human_wait(page, mean_ms=1200)
