"""Single-session asyncio worker; durable jobs own execution, not the dashboard."""

import asyncio
import contextlib
import logging
import signal
import time
import uuid

from bot_harness.browser.driver import ProfileBusy
from bot_harness.services.accounts import AccountRepository
from bot_harness.storage.jobs import JobRepository

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, settings):
        from bot_harness.daemon import Daemon

        self.settings = settings
        self.executor = Daemon(settings)
        self.store = self.executor.store
        self.jobs = JobRepository(self.store.path)
        self.accounts = AccountRepository(self.store.path)
        self.owner = uuid.uuid4().hex
        self.stopping = False

    async def schedule(self):
        for item in await self.store.list_queue(status="pending"):
            account = await self.store.get_account(item["platform"], item["account"])
            if account and account["status"] == "active":
                await self.jobs.submit(account["id"], "queue", {"item_id": item["id"]},
                                       source_key=f"queue:{item['id']}",
                                       due_at=item["scheduled_at"])
        for behavior in await self.store.due_behaviors():
            account = await self.store.get_account(behavior["platform"], behavior["account"])
            if account and account["status"] == "active":
                await self.jobs.submit(account["id"], "behavior", {"name": behavior["name"]},
                                       source_key=f"behavior:{behavior['name']}:"
                                                  f"{behavior['next_run_at'] or 0}")
        for account in await self.accounts.list():
            if account["status"] == "active":
                interval = max(60, self.settings.status_refresh_minutes * 60)
                await self.jobs.submit(account["id"], "status", source_key=
                                       f"status:{account['id']}:{int(time.time() // interval)}")

    async def heartbeat(self, job_id):
        while True:
            await asyncio.sleep(20)
            if not await self.jobs.heartbeat(job_id, self.owner):
                return

    async def execute(self, job):
        account = await self.accounts.get(job["account_id"])
        if not account or account.status in {"disabled", "archived"}:
            await self.jobs.finish(job["id"], self.owner, "failed", "Account is disabled")
            return
        try:
            if job["kind"] == "registration":
                from bot_harness.platforms.registration import RegistrationJob, RegistrationManager
                from bot_harness.secrets import decrypt_value

                payload = job["payload"]
                manager = RegistrationManager(self.settings, self.store)
                attempt = RegistrationJob(
                    platform=account.platform, account=account.slug,
                    username=payload["username"], email=payload["email"],
                    password=decrypt_value(payload["password_encrypted"],
                                           self.settings.harness_master_key),
                    worker_job_id=job["id"],
                )
                result = await manager.run(attempt)
                await self.jobs.finish(job["id"], self.owner,
                                       "succeeded" if result.status == "done" else
                                       "outcome_unknown" if result.status == "needs_verification"
                                       else "failed",
                                       result.error)
            elif job["kind"] == "queue":
                items = await self.accounts.records("queue_items", account.id)
                item = next((item for item in items
                             if item["id"] == job["payload"]["item_id"]), None)
                if not item or not await self.store.claim_queue_item(item["id"], account.id):
                    await self.jobs.finish(job["id"], self.owner, "cancelled")
                    return
                await self.executor._execute_queue_item(item)
                items = await self.accounts.records("queue_items", account.id)
                item = next(item for item in items if item["id"] == job["payload"]["item_id"])
                await self.jobs.finish(job["id"], self.owner,
                                       "succeeded" if item["status"] == "done" else
                                       "outcome_unknown" if item["status"] == "outcome_unknown"
                                       else "failed",
                                       item["last_error"])
            elif job["kind"] == "behavior":
                behaviors = await self.accounts.records("behaviors", account.id)
                behavior = next((b for b in behaviors if b["name"] == job["payload"]["name"]
                                 and b["enabled"]), None)
                if not behavior:
                    await self.jobs.finish(job["id"], self.owner, "cancelled")
                    return
                completed = await self.executor._run_behavior(behavior)
                await self.jobs.finish(job["id"], self.owner,
                                       "succeeded" if completed else "failed",
                                       None if completed else "Behavior blocked by policy")
            elif job["kind"] == "status":
                from bot_harness.platforms.status_browser import (
                    _refresh_api_status,
                    _refresh_browser_status,
                )

                row = await self.store.get_account(account.platform, account.slug)
                refresh = (_refresh_api_status if account.platform in {"bluesky", "mastodon"}
                           else _refresh_browser_status)
                await refresh(self.settings, self.store, row)
                snapshots = await self.accounts.records("account_status", account.id)
                error = snapshots[0]["error"] if snapshots else "No status snapshot available"
                await self.jobs.finish(job["id"], self.owner,
                                       "failed" if error else "succeeded", error)
            else:
                raise ValueError("Unsupported job kind")
        except asyncio.CancelledError:
            if job["kind"] == "queue":
                await self.store.mark_queue_result(job["payload"]["item_id"], "outcome_unknown",
                                                   "Worker interrupted; verify before retrying")
            await self.jobs.finish(job["id"], self.owner, "outcome_unknown",
                                   "Worker stopped during execution; verify before retrying")
            raise
        except ProfileBusy:
            if job["kind"] == "queue":
                await self.store.mark_queue_result(job["payload"]["item_id"], "pending")
            await self.jobs.defer(job["id"], self.owner)
        except Exception as exc:
            log.error("Job %s failed (%s)", job["id"], type(exc).__name__)
            error = type(exc).__name__
            if job["kind"] == "behavior":
                detail = str(exc).strip()
                if detail:
                    error = f"{error}: {detail}"
                if len(error) > 2000:
                    error = error[:1987] + " [truncated]"
            await self.jobs.finish(job["id"], self.owner,
                                   "failed" if job["kind"] == "status" else "outcome_unknown",
                                   error)

    async def monitor(self, job_id, execution):
        while not execution.done():
            state = await self.jobs.get(job_id)
            if (state["cancel_requested"] or self.settings.kill_switch_file.exists()
                    or self.settings.paused_file.exists()):
                execution.cancel()
                return
            await asyncio.sleep(1)

    async def tick(self):
        if self.settings.paused_file.exists() or self.settings.kill_switch_file.exists():
            return
        await self.schedule()
        job = await self.jobs.claim(self.owner)
        if not job:
            return
        heartbeat = asyncio.create_task(self.heartbeat(job["id"]))
        execution = asyncio.create_task(self.execute(job))
        monitor = asyncio.create_task(self.monitor(job["id"], execution))
        try:
            await execution
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        finally:
            for task in (execution, heartbeat, monitor):
                task.cancel()
            for task in (execution, heartbeat, monitor):
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def run(self):
        await self.store.init()
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        health = asyncio.create_task(self.write_health())
        try:
            while not self.stopping:
                await self.tick()
                await asyncio.sleep(min(5, self.settings.daemon_poll_seconds))
        finally:
            health.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await health
            loop.remove_signal_handler(signal.SIGTERM)
            await self.executor.ai.close()

    async def write_health(self):
        path = self.settings.data_dir / "worker.heartbeat"
        while True:
            path.write_text(str(time.time()), encoding="ascii")
            await asyncio.sleep(10)