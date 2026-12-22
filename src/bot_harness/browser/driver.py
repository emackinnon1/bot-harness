"""Patchright driver: persistent, headed-under-Xvfb Chromium with a masked persona.

Stealth notes:
- Patchright patches the CDP-level automation leaks Playwright exposes.
- We launch headed (Xvfb) so there is no `--headless` marker in the UA or
  `navigator.webdriver` heuristics.
- The user agent is an x86_64 desktop Chrome string, consistent with the
  viewport/locale/timezone persona. Nothing says ARM, Pi, or headless.
- No remote-debugging port is exposed; profiles persist on a mounted volume so
  logins survive container restarts and no credentials live in this codebase.
"""

from __future__ import annotations

import os

from patchright.async_api import BrowserContext, Page, async_playwright

from bot_harness.config import Persona, Settings

# Flags that remove automation fingerprints without breaking normal browsing.
STEALTH_ARGS = [
    "--no-sandbox",  # required inside Docker; not a detection signal by itself
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--password-store=basic",
    "--use-gl=swiftshader",  # software WebGL so GPU fingerprint looks generic
]


class BrowserDriver:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._playwright = None
        self.context: BrowserContext | None = None

    async def launch(self, platform: str, account: str) -> Page:
        """Open (or reuse) a persistent context for one account and return its page."""
        profile_dir = self.settings.profile_dir(platform, account)
        profile_dir.mkdir(parents=True, exist_ok=True)

        self._playwright = await async_playwright().start()
        persona = self.settings.persona
        kwargs: dict = {
            "user_agent": persona.user_agent,
            "viewport": {"width": persona.viewport_width, "height": persona.viewport_height},
            "locale": persona.locale,
            "timezone_id": persona.timezone_id,
            "args": STEALTH_ARGS,
        }
        executable = os.environ.get("BROWSER_EXECUTABLE_PATH")
        if executable:
            kwargs["executable_path"] = executable
        self.context = await self._playwright.chromium.launch_persistent_context(
            str(profile_dir), **kwargs
        )
        pages = self.context.pages
        return pages[0] if pages else await self.context.new_page()

    async def close(self) -> None:
        if self.context is not None:
            await self.context.close()
            self.context = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


def persona_from_settings(settings: Settings) -> Persona:
    return settings.persona
