"""Daemon: runs autonomous behaviors and the scheduled queue on a tick loop.

Each tick (every `daemon_poll_seconds`):
1. Claims due queue items and executes them through the adapter factory,
   with full guardrail check/record/audit. Briefs are expanded to text via
   the AI content generator at execution time.
2. Runs due behaviors by launching the browser agent loop with a goal
   composed from the behavior prompt, then reschedules with jitter.
3. Refreshes account status snapshots on the `status_refresh_minutes` cadence.

Honors the pause flag (data/PAUSED) and kill switch (data/KILL) every tick.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path

from patchright.async_api import Error as BrowserError

from bot_harness.ai.client import AIClient, AIError
from bot_harness.ai.content import generate_content
from bot_harness.browser.driver import BrowserDriver, ProfileBusy
from bot_harness.config import Settings, load_platform_policy
from bot_harness.guardrails.policy import Guardrails
from bot_harness.platforms.browser_adapter import RedditAdapter
from bot_harness.platforms.factory import get_adapter
from bot_harness.scheduler import next_run_delay
from bot_harness.storage.db import Store

log = logging.getLogger(__name__)
CONFIG_DIR = "config"


class Daemon:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.db_path)
        self.ai = AIClient(settings)
        self._driver: BrowserDriver | None = None
        self._last_status_refresh = 0.0
        self._running = True

    async def start(self) -> None:
        await self.store.init()
        log.info("daemon started; poll=%.0fs", self.settings.daemon_poll_seconds)
        while self._running:
            if self.settings.paused_file.exists():
                log.info("daemon paused; sleeping")
                await asyncio.sleep(5)
                continue
            if self.settings.kill_switch_file.exists():
                log.warning("kill switch active; daemon idle")
                await asyncio.sleep(5)
                continue
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - daemon must survive bad items
                log.exception("daemon tick failed")
            await asyncio.sleep(self.settings.daemon_poll_seconds)

    def stop(self) -> None:
        self._running = False

    async def tick(self) -> None:
        await self._process_queue()
        await self._run_due_behaviors()
        await self._maybe_refresh_status()

    # ---- queue ----

    async def _process_queue(self) -> None:
        items = await self.store.claim_due(limit=5)
        for item in items:
            await self._execute_queue_item(item)

    async def _execute_queue_item(self, item: dict) -> None:
        platform = item["platform"]
        account = item["account"]
        policy = load_platform_policy(Path(CONFIG_DIR), platform)
        guardrails = Guardrails(
            settings=self.settings, policy=policy, platform=platform,
            account=account, store=self.store,
        )
        attempted = False
        adapter = None
        try:
            text = item["exact_text"]
            if text is None and item["brief"]:
                try:
                    generated = await generate_content(
                        self.ai, brief=item["brief"], platform=platform
                    )
                except AIError as exc:
                    reason = f"AI content generation failed: {exc}"
                    log.warning("queue item %d failed: %s", item["id"], reason)
                    await self.store.mark_queue_result(item["id"], "failed", reason)
                    return
                text = generated.text
            if not text:
                await self.store.mark_queue_result(item["id"], "failed", "no content")
                return

            title = item.get("title")
            content = f"{title}\n{text}" if title else text
            decision = await guardrails.check_async(
                action=item["kind"], target=item["target"], content=content
            )
            guardrails.audit(decision, item["kind"], queue_id=item["id"])
            if not decision.allowed:
                await self.store.mark_queue_result(item["id"], "skipped", decision.reason)
                return

            if guardrails.dry_run:
                await self.store.mark_queue_result(item["id"], "skipped", "Dry-run: no post sent")
                return

            adapter = await self._adapter_for(platform, guardrails, account=account)
            attempted = True
            if item["kind"] == "post":
                if title:
                    if not isinstance(adapter, RedditAdapter):
                        raise ValueError("Post titles require the Reddit adapter")
                    if item["target"]:
                        result = await adapter.post_to(text, item["target"], title=title)
                    else:
                        result = await adapter.post(text, title=title)
                elif item["target"]:
                    result = await adapter.post_to(text, item["target"])
                else:
                    result = await adapter.post(text)
            else:
                result = await adapter.reply(item["target"] or "", text)

            if result.ok:
                guardrails.record(action=item["kind"], target=item["target"], content=content)
                await self.store.record_action(
                    ts=datetime.now().isoformat(timespec="seconds"),
                    platform=platform, account=account, action=item["kind"],
                    target=item["target"], allowed=True, reason="queue executed",
                )
                await self.store.complete_queue_item(item)
                log.info("queue item %d done (%s)", item["id"], platform)
            else:
                await self.store.mark_queue_result(item["id"], "outcome_unknown", result.error)
                log.warning("queue item %d failed: %s", item["id"], result.error)
        except ProfileBusy:
            raise
        except BrowserError as exc:
            message = str(exc).strip().partition("\n")[0][:500]
            reason = type(exc).__name__
            if message:
                reason = f"{reason}: {message}"
            log.warning("queue item %d browser operation failed: %s", item["id"], reason)
            await self.store.mark_queue_result(
                item["id"], "outcome_unknown" if attempted else "failed", reason
            )
        except Exception as exc:  # noqa: BLE001 - one bad item must not kill the daemon
            log.error("queue item %d error (%s)", item["id"], type(exc).__name__)
            await self.store.mark_queue_result(
                item["id"], "outcome_unknown" if attempted else "failed", type(exc).__name__
            )
        finally:
            if adapter is not None:
                await adapter.close()

    async def _reschedule_recurring(self, item: dict) -> None:
        """Insert the next occurrence of a recurring queue item after success.

        Failed/skipped runs never reschedule — they surface for review.
        """
        every = item.get("recur_every_seconds")
        if not every:
            return
        next_at = item["scheduled_at"] + every
        if next_at <= time.time():
            next_at += (int((time.time() - next_at) // every) + 1) * every
        until = item.get("recur_until")
        if until is not None and next_at > until:
            log.info("queue item %d recurrence ended (until=%s)", item["id"], until)
            return
        new_id = await self.store.enqueue(
            platform=item["platform"], account=item["account"], kind=item["kind"],
            scheduled_at=next_at, exact_text=item.get("exact_text"),
            brief=item.get("brief"), target=item.get("target"),
            title=item.get("title"),
            recur_every_seconds=every, recur_until=until,
        )
        log.info("queue item %d rescheduled as %d at %s", item["id"], new_id, next_at)

    async def _adapter_for(
        self, platform: str, guardrails: Guardrails, *, account: str = "default"
    ):
        """API adapters need no browser; browser platforms get a fresh driver.

        API credentials are resolved from the accounts registry (decrypted);
        falls back to legacy .env fields when no registry row exists.
        """
        if platform in ("bluesky", "mastodon"):
            row = await self.store.get_account(platform, account)
            if row:
                from bot_harness.secrets import decrypt_value

                key = self.settings.harness_master_key
                if platform == "bluesky":
                    password = decrypt_value(row.get("password_encrypted"), key)
                    return get_adapter(
                        platform, self.settings,
                        credentials={"username": row["username"], "password": password or ""},
                    )
                token = decrypt_value(row.get("api_token_encrypted"), key)
                return get_adapter(
                    platform, self.settings,
                    credentials={"api_token": token or ""},
                )
            return get_adapter(platform, self.settings)
        driver = BrowserDriver(self.settings)
        ai = self.ai
        return get_adapter(
            platform, self.settings, driver=driver, ai=ai, guardrails=guardrails,
            account=account,
        )

    # ---- behaviors ----

    async def _run_due_behaviors(self) -> None:
        for behavior in await self.store.due_behaviors():
            await self._run_behavior(behavior)

    async def _run_behavior(self, behavior: dict) -> bool:
        name = behavior["name"]
        platform = behavior["platform"]
        account = behavior["account"]
        log.info("running behavior %s on %s", name, platform)
        policy = load_platform_policy(Path(CONFIG_DIR), platform)
        guardrails = Guardrails(
            settings=self.settings, policy=policy, platform=platform,
            account=account, store=self.store, force_dry_run=bool(behavior["dry_run"]),
        )
        try:
            if platform in ("bluesky", "mastodon"):
                # API platforms: generate content from the prompt and post it.
                generated = await generate_content(
                    self.ai, brief=behavior["prompt"], platform=platform
                )
                decision = await guardrails.check_async(action="post", content=generated.text)
                guardrails.audit(decision, "post", behavior=name)
                if decision.allowed:
                    if guardrails.dry_run:
                        return True
                    adapter = await self._adapter_for(platform, guardrails, account=account)
                    try:
                        result = await adapter.post(generated.text)
                    finally:
                        await adapter.close()
                    if not result.ok:
                        raise RuntimeError("Platform submission was not verified")
                    if result.ok:
                        guardrails.record(action="post", content=generated.text)
                        await self.store.record_action(
                            ts=datetime.now().isoformat(timespec="seconds"),
                            platform=platform, account=account, action="post",
                            allowed=True, reason=f"behavior {name}",
                        )
                else:
                    return False
            else:
                # Browser platforms: run the agent loop with the behavior prompt.
                required_composer = None
                goal = behavior["prompt"]
                if platform == "reddit":
                    target = Store.normalize_behavior_target(platform, behavior.get("target"))
                    route, name = target.split("/", 1)
                    destination = "user" if route == "u" else "r"
                    required_composer = (
                        f"https://www.reddit.com/{destination}/{name}/submit/"
                    )
                    goal = (
                        f"{goal}\nRequired Reddit destination: {target}. Do not change it."
                    )
                driver = BrowserDriver(self.settings)
                try:
                    page = await driver.launch(platform, account)
                    if required_composer is None:
                        start_urls = [
                            u for u in behavior["start_urls"].split(",") if u.strip()
                        ]
                        if start_urls and page.url == "about:blank":
                            from bot_harness.actions import human

                            await human.human_navigate(page, start_urls[0].strip())
                    if required_composer is not None:
                        from bot_harness.actions import human

                        await human.human_navigate(page, required_composer)
                    from bot_harness.core.agent_loop import run_agent_loop

                    result = await run_agent_loop(
                        page=page, ai=self.ai, guardrails=guardrails,
                        goal=goal, required_reddit_composer=required_composer, max_steps=15,
                    )
                    if not result.completed:
                        raise RuntimeError(f"Behavior did not complete: {result.reason}")
                finally:
                    await driver.close()
        finally:
            interval = behavior["interval_minutes"]
            await self.store.mark_behavior_ran(name, time.time() + next_run_delay(interval))
        return True

    # ---- status ----

    async def _maybe_refresh_status(self) -> None:
        interval = self.settings.status_refresh_minutes * 60
        if time.time() - self._last_status_refresh < interval:
            return
        self._last_status_refresh = time.time()
        from bot_harness.platforms.status_browser import refresh_all_statuses

        await refresh_all_statuses(self.settings, self.store)


async def run_daemon() -> None:
    from bot_harness.worker import Worker

    settings = Settings()
    await Worker(settings).run()


def main() -> None:
    from bot_harness.logging_config import setup_logging

    setup_logging()
    asyncio.run(run_daemon())
