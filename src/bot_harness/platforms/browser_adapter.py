"""Browser-based adapters (Reddit, Instagram, TikTok).

These do not implement post/reply directly — they drive the shared agent loop
against a platform's web UI after a manual one-time login into the persistent
profile. Keeping them thin means all stealth/guardrail logic lives in one place.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from bot_harness.ai.client import AIClient
from bot_harness.browser.driver import BrowserDriver
from bot_harness.core.agent_loop import LoopResult, describe_step, run_agent_loop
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

    async def _run_goal(
        self, goal: str, *, start_url: str | None = None,
        exact_text: str | None = None, exact_title: str | None = None,
    ) -> LoopResult:
        page = await self.driver.launch(self.name, self.guardrails.account)
        destination = start_url or self.start_url
        if destination and (start_url is not None or page.url == "about:blank"):
            from bot_harness.actions import human

            await human.human_navigate(page, destination)
        if self.name == "reddit" and start_url is not None:
            current = urlsplit(page.url)
            if (
                current.hostname in {"reddit.com", "www.reddit.com", "old.reddit.com",
                                     "new.reddit.com"}
                and current.path.rstrip("/") in {"/login", "/account/login"}
            ):
                return LoopResult(
                    0, False, f"Reddit login required for saved browser profile "
                    f"{self.guardrails.account!r}; sign in to that profile on the worker "
                    f"machine before retrying. Last page: {page.url}",
                )
        return await run_agent_loop(
            page=page, ai=self.ai, guardrails=self.guardrails, goal=goal,
            exact_text=exact_text, exact_title=exact_title,
        )

    async def post(self, text: str) -> PostResult:
        result = await self._run_goal(
            f"Post this content on {self.name}: {text}", exact_text=text
        )
        return PostResult(ok=result.completed, error=None if result.completed else result.reason)

    async def reply(self, target_id: str, text: str) -> PostResult:
        result = await self._run_goal(
            f"Reply to {target_id} on {self.name} with: {text}", exact_text=text
        )
        return PostResult(ok=result.completed, error=None if result.completed else result.reason)

    async def close(self) -> None:
        await self.driver.close()


class RedditAdapter(BrowserPlatformAdapter):
    name = "reddit"
    start_url = "https://www.reddit.com/"

    async def post(self, text: str, *, title: str | None = None) -> PostResult:
        if not title:
            return await super().post(text)
        result = await self._run_goal(
            f"Post this content on reddit: {text}\n"
            f"Use this exact title: {title}. Do not change the title or body.",
            exact_text=text, exact_title=title,
        )
        return PostResult(ok=result.completed, error=None if result.completed else result.reason)

    async def post_to(self, text: str, target: str, *, title: str | None = None) -> PostResult:
        match = re.fullmatch(r"(u|r)/([A-Za-z0-9_-]+)", target)
        if match is None:
            return PostResult(ok=False, error="Reddit post target must be u/<username> "
                              "or r/<subreddit>")
        kind, name = match.groups()
        if kind == "r" and name.lower() in {"all", "popular"}:
            return PostResult(ok=False, error=f"{target} is a feed, not a posting destination")
        route = "user" if kind == "u" else "r"
        composer = f"https://www.reddit.com/{route}/{name}/submit"
        title_instruction = (f"Use this exact title: {title}. " if title
                             else "Choose a short appropriate title. ")
        goal = (
            f"Publish exactly one text post to {target} on reddit with this content: {text}\n"
            f"The destination is {'the user profile' if kind == 'u' else 'the subreddit'} "
            f"{target}, not r/all or another destination. "
            f"{title_instruction}Use the exact supplied content as the body. "
            "Do not switch destinations if posting is unavailable. "
            "If login or human verification is required, do not bypass it. "
            "After submission, open the new post's permalink and check its destination and body. "
            "Only report done when the post is visible at that permalink; do not submit twice."
        )
        result = await self._run_goal(
            goal, start_url=composer, exact_text=text, exact_title=title
        )
        if not result.completed:
            trace = "\n".join(describe_step(step) for step in result.history)
            error = f"{result.reason}\nStep trace:\n{trace}" if trace else result.reason
            return PostResult(ok=False, error=error)
        url = result.last_step.url if result.last_step else ""
        parsed = urlsplit(url)
        path = parsed.path.strip("/").split("/")
        destinations = {(route, name.lower())}
        if kind == "u":
            destinations.add(("r", f"u_{name.lower()}"))
        if (
            parsed.scheme == "https"
            and parsed.hostname in {"reddit.com", "www.reddit.com", "old.reddit.com",
                                    "new.reddit.com"}
            and len(path) >= 4
            and (path[0].lower(), path[1].lower()) in destinations
            and path[2] == "comments"
            and re.fullmatch(r"[a-z0-9]+", path[3])
        ):
            return PostResult(ok=True, url=url)
        return PostResult(ok=False, error=f"Planner reported done, but could not verify a post "
                          f"permalink for {target}; last page: {url or '(unavailable)'}. "
                          "Check the profile before retrying to avoid duplicate posts.")


class InstagramAdapter(BrowserPlatformAdapter):
    name = "instagram"
    start_url = "https://www.instagram.com/"


class TikTokAdapter(BrowserPlatformAdapter):
    name = "tiktok"
    start_url = "https://www.tiktok.com/"
