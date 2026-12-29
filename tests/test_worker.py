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
        target="u/a",
    )

    async def fail(behavior):
        raise RuntimeError("Behavior did not complete: invalid planner action at step 2")

    monkeypatch.setattr(worker.executor, "_run_behavior", fail)
    job_id = await worker.jobs.submit(account["id"], "behavior", {"name": "one"})
    await worker.execute(await worker.jobs.claim(worker.owner))
    assert (await worker.jobs.get(job_id))["status"] == "outcome_unknown"
    assert (await worker.jobs.get(job_id))["error"] == (
        "RuntimeError: Behavior did not complete: invalid planner action at step 2"
    )
    await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_behavior_runtime_error_preserves_agent_loop_reason(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.core.agent_loop import LoopResult
    from bot_harness.worker import Worker

    worker = Worker(Settings(data_dir=tmp_path))
    await worker.store.init()
    driver = SimpleNamespace(
        launch=AsyncMock(return_value=SimpleNamespace(url="https://www.reddit.com/r/haiku/")),
        close=AsyncMock(),
    )
    navigate = AsyncMock()
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", navigate)
    monkeypatch.setattr("bot_harness.daemon.BrowserDriver", lambda *_: driver)
    monkeypatch.setattr("bot_harness.daemon.load_platform_policy", lambda *_: PlatformPolicy(
        enabled=True, dry_run=False,
    ))
    loop = AsyncMock(return_value=LoopResult(
        1, False, "invalid planner action at step 2: missing visual target",
    ))
    monkeypatch.setattr("bot_harness.core.agent_loop.run_agent_loop", loop)

    try:
        with pytest.raises(
            RuntimeError,
            match=("Behavior did not complete: invalid planner action at step 2: "
                   "missing visual target"),
        ):
            await worker.executor._run_behavior({
                "name": "first-post", "platform": "reddit", "account": "local",
                "dry_run": False, "start_urls": "", "prompt": "Post an update",
                "interval_minutes": 240, "target": "u/local",
            })
        driver.close.assert_awaited_once()
        navigate.assert_awaited_once_with(
            driver.launch.return_value, "https://www.reddit.com/user/local/submit/"
        )
        assert loop.call_args.kwargs["required_reddit_composer"] == (
            "https://www.reddit.com/user/local/submit/"
        )
        assert "Required Reddit destination: u/local" in loop.call_args.kwargs["goal"]
    finally:
        await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_reddit_behavior_requires_target_before_browser_launch(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    worker = Worker(Settings(data_dir=tmp_path))
    await worker.store.init()
    launch = AsyncMock()
    driver = SimpleNamespace(launch=launch, close=AsyncMock())
    monkeypatch.setattr("bot_harness.daemon.BrowserDriver", lambda *_: driver)

    try:
        with pytest.raises(ValueError, match="requires target u/<username>"):
            await worker.executor._run_behavior({
                "name": "legacy", "platform": "reddit", "account": "local",
                "dry_run": False, "start_urls": "https://www.reddit.com/r/haiku/",
                "prompt": "Post an update", "interval_minutes": 240, "target": None,
            })
        launch.assert_not_awaited()
    finally:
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
                                  title="Original title",
                                  recur_every_seconds=60)
    job_id = await jobs.submit(account["id"], "queue", source_key=f"queue:{item_id}")
    when = time.time()-100
    assert await store.update_queue_item(item_id, platform="reddit", kind="post",
                                         account="a",
                                         scheduled_at=when, exact_text="one",
                                         title="Updated title",
                                         recur_every_seconds=60)
    assert (await jobs.get(job_id))["due_at"] == when
    assert await store.claim_queue_item(item_id, account["id"])
    item = (await store.list_queue())[0]
    await store.complete_queue_item(item)
    await store.complete_queue_item(item)
    rows = await store.list_queue()
    assert len(rows) == 2 and rows[0]["status"] == "done"
    assert all(row["title"] == "Updated title" for row in rows)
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
async def test_status_job_defers_busy_profile_preserves_snapshot_and_retries(tmp_path, monkeypatch):
    import fcntl
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    settings = Settings(data_dir=tmp_path, profiles_dir=tmp_path / "profiles")
    worker = Worker(settings)
    try:
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="a", username="a")
        account = await worker.store.get_account("reddit", "a")
        await worker.store.upsert_account_status(
            platform="reddit", account="a", username="a", metrics={"karma": "41"},
            source="browser",
        )
        before = (await worker.store.list_account_status())[0]
        job_id = await worker.jobs.submit(account["id"], "status")
        directory = settings.profile_dir("reddit", "a")
        directory.mkdir(parents=True)
        with (directory / ".harness.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            await worker.execute(await worker.jobs.claim(worker.owner))
            job = await worker.jobs.get(job_id)
            assert job["status"] == "pending"
            assert job["due_at"] > time.time()
            assert job["owner"] is None and job["lease_until"] is None
            assert "waiting" in job["error"]
            assert (await worker.store.list_account_status())[0] == before
            assert (await worker.store.get_account("reddit", "a"))["status"] == "active"

        driver = SimpleNamespace(launch=AsyncMock(return_value=object()), close=AsyncMock())
        monkeypatch.setattr("bot_harness.browser.driver.BrowserDriver", lambda _: driver)
        monkeypatch.setattr("bot_harness.actions.human.human_navigate", AsyncMock())
        monkeypatch.setattr("bot_harness.perception.capture.perceive", AsyncMock(
            return_value=SimpleNamespace(to_text=lambda: "karma 42"),
        ))
        async with worker.store._connect() as db:
            await db.execute("UPDATE jobs SET due_at=? WHERE id=?", (time.time() - 1, job_id))
            await db.commit()

        await worker.execute(await worker.jobs.claim(worker.owner))

        job = await worker.jobs.get(job_id)
        assert job["status"] == "succeeded" and job["attempts"] == 2 and job["error"] is None
        snapshot = (await worker.store.list_account_status())[0]
        assert snapshot["error"] is None and snapshot["metrics"] == {"karma": "42"}
        driver.close.assert_awaited_once()
    finally:
        await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_status_browser_error_is_still_failed_and_driver_is_closed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    driver = SimpleNamespace(launch=AsyncMock(side_effect=RuntimeError("Browser launch failed")),
                             close=AsyncMock())
    monkeypatch.setattr("bot_harness.browser.driver.BrowserDriver", lambda _: driver)
    worker = Worker(Settings(data_dir=tmp_path))
    try:
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="a", username="a")
        account = await worker.store.get_account("reddit", "a")
        job_id = await worker.jobs.submit(account["id"], "status")

        await worker.execute(await worker.jobs.claim(worker.owner))

        job = await worker.jobs.get(job_id)
        assert job["status"] == "failed" and job["error"] == "Browser launch failed"
        driver.close.assert_awaited_once()
    finally:
        await worker.executor.ai.close()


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
                                       prompt="test", enabled=True, target="u/a")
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("last_path", "expected_status"), [
    ("user/gobblesprang/comments/abc123/test/", "done"),
    ("user/gobblesprang/submit", "outcome_unknown"),
])
async def test_reddit_queue_passes_profile_target_and_claimed_is_not_done(
    tmp_path, monkeypatch, last_path, expected_status,
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.core.agent_loop import LoopResult, StepRecord
    from bot_harness.platforms.browser_adapter import RedditAdapter
    from bot_harness.worker import Worker

    worker = Worker(Settings(
        data_dir=tmp_path, dry_run_default=False,
        audit_log_path=tmp_path / "audit.jsonl", paused_file=tmp_path / "PAUSED",
        kill_switch_file=tmp_path / "KILL",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    ))
    await worker.store.init()
    await worker.store.upsert_account(platform="reddit", account="local", username="gobblesprang")
    account = await worker.store.get_account("reddit", "local")
    item_id = await worker.store.enqueue(
        platform="reddit", account="local", kind="post", target="u/gobblesprang",
        scheduled_at=time.time() - 1, exact_text="Profile test",
        title="A profile update",
    )
    job_id = await worker.jobs.submit(account["id"], "queue", {"item_id": item_id},
                                      source_key=f"queue:{item_id}")
    page = SimpleNamespace(url="https://www.reddit.com/r/all/")
    driver = SimpleNamespace(launch=AsyncMock(return_value=page), close=AsyncMock())
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def loop(**kwargs):
        calls.append(kwargs)
        started.set()
        await finish.wait()
        return LoopResult(3, True, "planner reported done", last_step=StepRecord(
            3, f"https://www.reddit.com/{last_path}",
            "Test", "done", None, "",
        ))

    async def adapter_for(platform, guardrails, *, account):
        return RedditAdapter(driver=driver, ai=worker.executor.ai, guardrails=guardrails)

    monkeypatch.setattr("bot_harness.daemon.load_platform_policy", lambda *_: PlatformPolicy(
        enabled=True, dry_run=False, posting_hours_start=0, posting_hours_end=24,
    ))
    monkeypatch.setattr(worker.executor, "_adapter_for", adapter_for)
    monkeypatch.setattr("bot_harness.platforms.browser_adapter.run_agent_loop", loop)
    navigate = AsyncMock()
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", navigate)
    execution = asyncio.create_task(worker.execute(await worker.jobs.claim(worker.owner)))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await worker.store.list_queue())[0]["status"] == "claimed"
        assert (await worker.jobs.get(job_id))["status"] == "running"
        assert "u/gobblesprang" in calls[0]["goal"]
        assert "Use this exact title: A profile update" in calls[0]["goal"]
        navigate.assert_awaited_once_with(
            page, "https://www.reddit.com/user/gobblesprang/submit",
        )
        finish.set()
        await asyncio.wait_for(execution, 2)
        item = (await worker.store.list_queue())[0]
        assert item["status"] == expected_status
        job = await worker.jobs.get(job_id)
        assert job["status"] == ("succeeded" if expected_status == "done" else expected_status)
        if expected_status == "outcome_unknown":
            assert "could not verify" in item["last_error"]
            assert job["error"] == item["last_error"]
        driver.close.assert_awaited_once()
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_queue_brief_generation_failure_preserves_details(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from bot_harness.ai.client import AIClient
    from bot_harness.config import Settings
    from bot_harness.worker import Worker

    def timeout(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        raise httpx.ReadTimeout("", request=request)

    settings = Settings(data_dir=tmp_path, planner_model="brief-model")
    worker = Worker(settings)
    await worker.executor.ai.close()
    async with httpx.AsyncClient(
        base_url="http://localhost/v1", transport=httpx.MockTransport(timeout),
    ) as client:
        worker.executor.ai = AIClient(settings, client=client)
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="local", username="local")
        account = await worker.store.get_account("reddit", "local")
        assert account is not None
        item_id = await worker.store.enqueue(
            platform="reddit", account="local", kind="post",
            brief="A garden update", scheduled_at=time.time() - 1,
        )
        job_id = await worker.jobs.submit(account["id"], "queue", {"item_id": item_id},
                                          source_key=f"queue:{item_id}")
        adapter_for = AsyncMock()
        monkeypatch.setattr(worker.executor, "_adapter_for", adapter_for)

        await worker.execute(await worker.jobs.claim(worker.owner))

        item = (await worker.store.list_queue())[0]
        job = await worker.jobs.get(job_id)
        assert item["status"] == job["status"] == "failed"
        assert item["last_error"] == job["error"]
        assert item["last_error"].startswith("AI content generation failed:")
        assert "model=brief-model" in item["last_error"]
        assert "ReadTimeout" in item["last_error"]
        adapter_for.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_exact_body_bypasses_generation_and_reaches_adapter(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.platforms.base import PostResult
    from bot_harness.worker import Worker

    worker = Worker(Settings(
        data_dir=tmp_path, dry_run_default=False, audit_log_path=tmp_path / "audit.jsonl",
        paused_file=tmp_path / "PAUSED", kill_switch_file=tmp_path / "KILL",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    ))
    try:
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="local", username="local")
        account = await worker.store.get_account("reddit", "local")
        assert account is not None
        exact_body = "The exact queued body"
        item_id = await worker.store.enqueue(
            platform="reddit", account="local", kind="post", exact_text=exact_body,
            target="u/local", scheduled_at=time.time() - 1,
        )
        job_id = await worker.jobs.submit(account["id"], "queue", {"item_id": item_id},
                                          source_key=f"queue:{item_id}")
        adapter = AsyncMock()
        adapter.post_to.return_value = PostResult(ok=True)
        monkeypatch.setattr(worker.executor, "_adapter_for", AsyncMock(return_value=adapter))
        generate = AsyncMock()
        monkeypatch.setattr("bot_harness.daemon.generate_content", generate)
        monkeypatch.setattr("bot_harness.daemon.load_platform_policy", lambda *_: PlatformPolicy(
            enabled=True, dry_run=False, posting_hours_start=0, posting_hours_end=24,
        ))

        await worker.execute(await worker.jobs.claim(worker.owner))

        assert (await worker.store.list_queue())[0]["status"] == "done"
        assert (await worker.jobs.get(job_id))["status"] == "succeeded"
        adapter.post_to.assert_awaited_once_with(exact_body, "u/local")
        generate.assert_not_awaited()
    finally:
        await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_queue_browser_closure_preserves_operation_details(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from patchright._impl._errors import TargetClosedError

    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.worker import Worker

    worker = Worker(Settings(
        data_dir=tmp_path, dry_run_default=False, audit_log_path=tmp_path / "audit.jsonl",
        paused_file=tmp_path / "PAUSED", kill_switch_file=tmp_path / "KILL",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    ))
    try:
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="local", username="local")
        account = await worker.store.get_account("reddit", "local")
        assert account is not None
        item_id = await worker.store.enqueue(
            platform="reddit", account="local", kind="post",
            exact_text="A garden update", scheduled_at=time.time() - 1,
        )
        job_id = await worker.jobs.submit(account["id"], "queue", {"item_id": item_id},
                                          source_key=f"queue:{item_id}")
        monkeypatch.setattr("bot_harness.daemon.load_platform_policy", lambda *_: PlatformPolicy(
            enabled=True, dry_run=False, posting_hours_start=0, posting_hours_end=24,
        ))
        adapter = AsyncMock()
        adapter.post.side_effect = TargetClosedError("Page.screenshot: browser closed")
        monkeypatch.setattr(worker.executor, "_adapter_for", AsyncMock(return_value=adapter))
        job = await worker.jobs.claim(worker.owner)
        assert job is not None

        await worker.execute(job)

        item = (await worker.store.list_queue())[0]
        job = await worker.jobs.get(job_id)
        assert item["status"] == job["status"] == "outcome_unknown"
        assert item["last_error"] == job["error"]
        assert "TargetClosedError: Page.screenshot: browser closed" in item["last_error"]
        adapter.post.assert_awaited_once()
        adapter.close.assert_awaited_once()
    finally:
        await worker.executor.ai.close()


@pytest.mark.asyncio
async def test_reddit_title_is_checked_by_guardrails_before_browser_launch(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from bot_harness.config import PlatformPolicy, Settings
    from bot_harness.worker import Worker

    worker = Worker(Settings(
        data_dir=tmp_path, dry_run_default=False, audit_log_path=tmp_path / "audit.jsonl",
        paused_file=tmp_path / "PAUSED", kill_switch_file=tmp_path / "KILL",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    ))
    try:
        await worker.store.init()
        await worker.store.upsert_account(platform="reddit", account="a", username="a")
        account = await worker.store.get_account("reddit", "a")
        item_id = await worker.store.enqueue(
            platform="reddit", account="a", kind="post", title="A forbidden title",
            exact_text="Allowed body", target="u/a", scheduled_at=time.time() - 1,
        )
        job_id = await worker.jobs.submit(account["id"], "queue", {"item_id": item_id},
                                          source_key=f"queue:{item_id}")
        monkeypatch.setattr("bot_harness.daemon.load_platform_policy", lambda *_: PlatformPolicy(
            enabled=True, dry_run=False, blocked_terms=["forbidden"],
            posting_hours_start=0, posting_hours_end=24,
        ))
        adapter_for = AsyncMock()
        monkeypatch.setattr(worker.executor, "_adapter_for", adapter_for)

        await worker.execute(await worker.jobs.claim(worker.owner))

        item = (await worker.store.list_queue())[0]
        assert item["status"] == "skipped" and "blocked term" in item["last_error"]
        assert (await worker.jobs.get(job_id))["status"] == "failed"
        adapter_for.assert_not_awaited()
    finally:
        await worker.executor.ai.close()