"""Account status collection: API platforms first, browser scraping fallback.

API platforms (Bluesky, Mastodon) expose profile counts directly. Browser
platforms (Reddit, Instagram, TikTok) require a logged-in persistent profile;
when the session expires the page redirects to a login wall, which we detect
and record as an error snapshot instead of scraping garbage numbers.
"""

from __future__ import annotations

import logging

from bot_harness.browser.driver import ProfileBusy
from bot_harness.config import Settings
from bot_harness.storage.db import Store

log = logging.getLogger(__name__)

# Profile URL templates per browser platform.
PROFILE_URLS = {
    "reddit": "https://www.reddit.com/user/{username}/",
    "instagram": "https://www.instagram.com/{username}/",
    "tiktok": "https://www.tiktok.com/@{username}",
}

# Metrics we try to extract from profile pages (best-effort).
BROWSER_METRICS = {
    "reddit": ["karma", "cake day"],
    "instagram": ["followers", "following", "posts"],
    "tiktok": ["followers", "following", "likes"],
}


async def refresh_all_statuses(settings: Settings, store: Store) -> None:
    """Refresh account status for every account in the registry."""

    accounts = await store.list_accounts()
    for row in accounts:
        if row["status"] == "disabled":
            continue
        platform = row["platform"]
        try:
            if platform in ("bluesky", "mastodon"):
                await _refresh_api_status(settings, store, row)
            elif platform in PROFILE_URLS:
                await _refresh_browser_status(settings, store, row)
        except ProfileBusy:
            log.info("status refresh deferred for %s/%s: browser profile is in use",
                     platform, row["account"])
        except Exception as exc:  # noqa: BLE001 - status failures must not crash the daemon
            log.warning("status refresh failed for %s/%s: %s", platform, row["account"], exc)


async def _refresh_api_status(settings: Settings, store: Store, row: dict) -> None:
    """Bluesky/Mastodon profile counts via official APIs, per account."""
    from bot_harness.secrets import decrypt_value

    platform = row["platform"]
    try:
        if platform == "bluesky":
            password = decrypt_value(row.get("password_encrypted"), settings.harness_master_key)
            if not password:
                raise ValueError("Account password is not configured")
            from bot_harness.platforms.bluesky import BlueskyAdapter

            adapter = BlueskyAdapter(row["username"], password)
            try:
                status = await adapter.get_account_status()
            finally:
                await adapter.close()
        else:
            token = decrypt_value(row.get("api_token_encrypted"), settings.harness_master_key)
            if not token:
                raise ValueError("Account API token is not configured")
            from bot_harness.platforms.mastodon import MastodonAdapter

            adapter = MastodonAdapter(settings.mastodon_base_url, token)
            try:
                status = await adapter.get_account_status()
            finally:
                await adapter.close()
        await store.upsert_account_status(
            platform=platform, account=row["account"], username=status.get("username"),
            metrics=status.get("metrics", {}), source="api", error=status.get("error"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("api status refresh failed for %s/%s: %s", platform, row["account"], exc)
        await store.upsert_account_status(
            platform=platform, account=row["account"], username=None,
            metrics={}, source="api", error=str(exc),
        )


async def _refresh_browser_status(settings: Settings, store: Store, row: dict) -> None:
    """Scrape profile pages from the persistent (manually logged-in) profile."""
    from bot_harness.browser.driver import BrowserDriver
    from bot_harness.perception.capture import perceive

    platform = row["platform"]
    account = row["account"]
    username = row.get("username")
    if not username:
        await store.upsert_account_status(
            platform=platform, account=account, username=None,
            metrics={}, source="browser",
            error="no username configured; log in manually first",
        )
        return
    driver = BrowserDriver(settings)
    try:
        page = await driver.launch(platform, account)
        url = PROFILE_URLS[platform].format(username=username)
        from bot_harness.actions import human

        await human.human_navigate(page, url)
        observation = await perceive(page)
        metrics = _extract_metrics(observation.to_text(), platform)
        login_wall = _looks_like_login_wall(observation.to_text())
        if login_wall:
            # Session expired: flag the account for manual re-login.
            await store.set_account_status(platform, account, "needs_relogin")
        await store.upsert_account_status(
            platform=platform, account=account, username=username,
            metrics=metrics, source="browser",
            error="profile session expired - re-login required" if login_wall else None,
        )
    except ProfileBusy:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("browser status refresh failed for %s/%s: %s", platform, account, exc)
        await store.upsert_account_status(
            platform=platform, account=account, username=None,
            metrics={}, source="browser", error=str(exc),
        )
    finally:
        await driver.close()


def _looks_like_login_wall(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in ("log in", "sign in", "login to continue"))


def _extract_metrics(text: str, platform: str) -> dict[str, str]:
    """Pull metric values out of the observation text (best-effort)."""
    metrics: dict[str, str] = {}
    for label in BROWSER_METRICS.get(platform, []):
        idx = text.lower().find(label)
        if idx == -1:
            continue
        # Grab the number nearest the label (before or after).
        window = text[max(0, idx - 40): idx + 60]
        import re

        match = re.search(r"([\d,\.]+[kKmM]?)", window)
        if match:
            metrics[label] = match.group(1)
    return metrics
