"""Browser-based adapters (Reddit, Instagram, TikTok).

These do not implement post/reply directly — they drive the shared agent loop
against a platform's web UI after a manual one-time login into the persistent
profile. Keeping them thin means all stealth/guardrail logic lives in one place.
"""

from __future__ import annotations

import logging

from bot_harness.ai.client import AIClient
from bot_harness.browser.driver import BrowserDriver
from bot_harness.core.agent_loop import LoopResult, run_agent_loop
from bot_harness.guardrails.policy import Guardrails
from bot_harness.platforms.base import PlatformAdapter, PostResult

log = logging.getLogger(__name__)


class BrowserPlatformAdapter(PlatformAdapter):
    name = "browser"
    start_url: str = ""

    def __init__(self, *, driver: BrowserDriver, ai: AIClient, guardrails: Guardrails) -> None:
        self.driver = driver
        self.ai = ai
        self.guardrails = guardrails

    async def _run_goal(self, goal: str) -> LoopResult:
        page = await self.driver.launch(self.name, self.guardrails.account)
        if self.start_url and page.url == "about:blank":
            from bot_harness.actions import human

            await human.human_navigate(page, self.start_url)
        return await run_agent_loop(
            page=page, ai=self.ai, guardrails=self.guardrails, goal=goal
        )

    async def post(self, text: str) -> PostResult:
        result = await self._run_goal(f"Post this content on {self.name}: {text}")
        return PostResult(ok=result.completed, error=None if result.completed else result.reason)

    async def reply(self, target_id: str, text: str) -> PostResult:
        result = await self._run_goal(
            f"Reply to {target_id} on {self.name} with: {text}"
        )
        return PostResult(ok=result.completed, error=None if result.completed else result.reason)


class RedditAdapter(BrowserPlatformAdapter):
    name = "reddit"
    start_url = "https://www.reddit.com/"


class InstagramAdapter(BrowserPlatformAdapter):
    name = "instagram"
    start_url = "https://www.instagram.com/"


class TikTokAdapter(BrowserPlatformAdapter):
    name = "tiktok"
    start_url = "https://www.tiktok.com/"
