import time

import pytest

from bot_harness.storage.jobs import JobRepository


@pytest.mark.asyncio
async def test_jobs_claim_isolation_recovery_and_dedup(tmp_path):
    from bot_harness.storage.db import Store

    store = Store(tmp_path / "db")
    await store.init()
    await store.upsert_account(platform="reddit", account="a", username="a")
    account_id = (await store.get_account("reddit", "a"))["id"]
    jobs = JobRepository(store.path)
    first = await jobs.submit(account_id, "test", source_key="one")
    assert await jobs.submit(account_id, "test", source_key="one") == first
    second = await jobs.submit(account_id, "test")
    assert (await jobs.claim("worker1"))["id"] == first
    assert await jobs.claim("worker2") is None
    async with store._connect() as db:
        await db.execute("UPDATE jobs SET lease_until=? WHERE id=?", (time.time()-1, first))
        await db.commit()
    assert (await jobs.claim("worker2"))["id"] == second
    assert (await jobs.get(first))["status"] == "outcome_unknown"
    await jobs.finish(second, "worker2", "succeeded")
    assert (await jobs.get(second))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_pending_cancel_and_state_specific_handoff(tmp_path):
    from bot_harness.storage.db import Store

    store = Store(tmp_path / "db")
    await store.init()
    await store.upsert_account(platform="reddit", account="a", username="a")
    jobs = JobRepository(store.path)
    job_id = await jobs.submit((await store.get_account("reddit", "a"))["id"], "test")
    assert not await jobs.handoff(job_id)
    assert await jobs.cancel(job_id)
    assert await jobs.claim("worker") is None


@pytest.mark.asyncio
async def test_worker_blocks_disabled_account_and_reports_uncertain_failure(tmp_path, monkeypatch):
    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    settings = Settings(data_dir=tmp_path)
    worker = Worker(settings)
    await worker.store.init()
    await worker.store.upsert_account(
        platform="reddit", account="a", username="a", status="disabled"
    )
    account = await worker.store.get_account("reddit", "a")
    job_id = await worker.jobs.submit(account["id"], "behavior", {"name": "one"})
    await worker.execute(await worker.jobs.claim(worker.owner))
    assert (await worker.jobs.get(job_id))["status"] == "failed"
    await worker.store.set_account_status("reddit", "a", "active")
    await worker.store.upsert_behavior(
        name="one", platform="reddit", account="a", prompt="test", enabled=True,
    )

    async def fail(behavior):
        raise RuntimeError("potential side effect")

    monkeypatch.setattr(worker.executor, "_run_behavior", fail)
    job_id = await worker.jobs.submit(account["id"], "behavior", {"name": "one"})
    await worker.execute(await worker.jobs.claim(worker.owner))
    assert (await worker.jobs.get(job_id))["status"] == "outcome_unknown"
    await worker.executor.ai.close()


def test_per_behavior_dry_run_preserves_dashboard_override(tmp_path):
    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.guardrails.policy import Guardrails

    settings = Settings(data_dir=tmp_path, dry_run_override_file=tmp_path / "override")
    settings.dry_run_override_file.write_text("false")
    guardrails = Guardrails(settings, PlatformPolicy(), "reddit", "a", force_dry_run=True)
    assert guardrails.dry_run is True
    assert settings.dry_run_override_file.read_text() == "false"


@pytest.mark.asyncio
async def test_queue_edit_cancel_and_atomic_recurrence(tmp_path):
    from bot_harness.storage.db import Store

    store = Store(tmp_path / "db")
    await store.init()
    await store.upsert_account(platform="reddit", account="a", username="a")
    account = await store.get_account("reddit", "a")
    jobs = JobRepository(store.path)
    item_id = await store.enqueue(platform="reddit", account="a", kind="post",
                                  scheduled_at=time.time()-1000, exact_text="one",
                                  recur_every_seconds=60)
    job_id = await jobs.submit(account["id"], "queue", source_key=f"queue:{item_id}")
    when = time.time()-100
    assert await store.update_queue_item(item_id, platform="reddit", kind="post",
                                         account="a",
                                         scheduled_at=when, exact_text="one",
                                         recur_every_seconds=60)
    assert (await jobs.get(job_id))["due_at"] == when
    assert await store.claim_queue_item(item_id, account["id"])
    item = (await store.list_queue())[0]
    await store.complete_queue_item(item)
    await store.complete_queue_item(item)
    rows = await store.list_queue()
    assert len(rows) == 2 and rows[0]["status"] == "done"
    assert rows[1]["scheduled_at"] > time.time()
    next_id = rows[1]["id"]
    next_job = await jobs.submit(account["id"], "queue", source_key=f"queue:{next_id}")
    assert not await store.cancel_queue_item(next_id, platform="reddit", account="other")
    assert await store.cancel_queue_item(next_id, platform="reddit", account="a")
    assert (await jobs.get(next_job))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_profile_lock_fails_before_browser_launch(tmp_path):
    import fcntl

    from bot_harness.browser.driver import BrowserDriver, ProfileBusy
    from bot_harness.config import Settings

    settings = Settings(profiles_dir=tmp_path)
    directory = settings.profile_dir("reddit", "a")
    directory.mkdir(parents=True)
    with (directory / ".harness.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        driver = BrowserDriver(settings)
        with pytest.raises(ProfileBusy):
            await driver.launch("reddit", "a")
        assert driver._playwright is None
        await driver.close()


@pytest.mark.asyncio
async def test_active_job_cancellation_records_uncertainty(tmp_path, monkeypatch):
    import asyncio

    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    worker = Worker(Settings(data_dir=tmp_path, paused_file=tmp_path / "PAUSED",
                              kill_switch_file=tmp_path / "KILL"))
    await worker.store.init()
    await worker.store.upsert_account(platform="reddit", account="a", username="a")
    await worker.store.upsert_behavior(name="one", platform="reddit", account="a",
                                       prompt="test", enabled=True)
    account = await worker.store.get_account("reddit", "a")
    job_id = await worker.jobs.submit(account["id"], "behavior", {"name": "one"})
    started = asyncio.Event()

    async def execute(behavior):
        started.set()
        await asyncio.Future()

    async def no_schedule():
        pass

    monkeypatch.setattr(worker.executor, "_run_behavior", execute)
    monkeypatch.setattr(worker, "schedule", no_schedule)
    task = asyncio.create_task(worker.tick())
    await asyncio.wait_for(started.wait(), 2)
    await worker.jobs.cancel(job_id)
    await asyncio.wait_for(task, 3)
    assert (await worker.jobs.get(job_id))["status"] == "outcome_unknown"
    await worker.executor.ai.close()