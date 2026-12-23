"""Adapter factory: map a platform name to the right adapter.

API platforms (Bluesky, Mastodon) get direct HTTP adapters; browser platforms
(Reddit, Instagram, TikTok) get the agent-loop-backed browser adapter. The
factory is the single place that knows which is which.
"""

from __future__ import annotations

from bot_harness.ai.client import AIClient
from bot_harness.browser.driver import BrowserDriver
from bot_harness.config import Settings
from bot_harness.guardrails.policy import Guardrails
from bot_harness.platforms.base import PlatformAdapter
from bot_harness.platforms.bluesky import BlueskyAdapter
from bot_harness.platforms.browser_adapter import (
    InstagramAdapter,
    RedditAdapter,
    TikTokAdapter,
)
from bot_harness.platforms.mastodon import MastodonAdapter

API_PLATFORMS = {"bluesky", "mastodon"}
BROWSER_PLATFORMS = {"reddit", "instagram", "tiktok"}


def get_adapter(
    platform: str,
    settings: Settings,
    *,
    driver: BrowserDriver | None = None,
    ai: AIClient | None = None,
    guardrails: Guardrails | None = None,
    account: str = "default",
    credentials: dict | None = None,
) -> PlatformAdapter:
    """Return the adapter for `platform`. Raises ValueError for unknown names.

    API adapters take explicit credentials (from the accounts registry via
    `credentials`, or legacy .env via `from_settings` when omitted).
    """
    platform = platform.lower()
    proxy = settings.proxy_for(account) if account else None
    if platform == "bluesky":
        if credentials:
            return BlueskyAdapter(
                credentials["username"], credentials.get("password", ""), proxy=proxy
            )
        return BlueskyAdapter.from_settings(settings)
    if platform == "mastodon":
        if credentials:
            return MastodonAdapter(
                credentials.get("base_url") or settings.mastodon_base_url,
                credentials.get("api_token", ""),
                proxy=proxy,
            )
        return MastodonAdapter.from_settings(settings)
    if platform in BROWSER_PLATFORMS:
        if driver is None or ai is None or guardrails is None:
            raise ValueError(
                f"browser platform {platform!r} requires driver, ai, and guardrails"
            )
        cls = {
            "reddit": RedditAdapter,
            "instagram": InstagramAdapter,
            "tiktok": TikTokAdapter,
        }[platform]
        return cls(driver=driver, ai=ai, guardrails=guardrails)
    raise ValueError(f"unknown platform: {platform!r}")
