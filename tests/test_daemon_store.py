import time

import pytest

from bot_harness.config import PlatformPolicy, RateLimits, Settings
from bot_harness.guardrails.policy import Guardrails
from bot_harness.storage.db import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "h.db")
    return s


@pytest.mark.asyncio
async def test_queue_enqueue_claim_done(store):
    await store.init()
    item_id = await store.enqueue(
        platform="reddit", account="default", kind="post",
        scheduled_at=time.time() - 10, exact_text="hello",
    )
    assert item_id > 0
    claimed = await store.claim_due()
    assert len(claimed) == 1 and claimed[0]["id"] == item_id
    # Claimed items are no longer pending.
    assert await store.claim_due() == []
    await store.mark_queue_result(item_id, "done")
    pending = await store.list_queue(status="pending")
    assert pending == []
    done = await store.list_queue(status="done")
    assert len(done) == 1 and done[0]["status"] == "done"


@pytest.mark.asyncio
async def test_queue_not_due_yet(store):
    await store.init()
    await store.enqueue(
        platform="reddit", account="default", kind="post",
        scheduled_at=time.time() + 3600, exact_text="later",
    )
    assert await store.claim_due() == []


@pytest.mark.asyncio
async def test_queue_cancel_pending_only(store):
    await store.init()
    item_id = await store.enqueue(
        platform="reddit", account="default", kind="post",
        scheduled_at=time.time() - 10, exact_text="x",
    )
    assert await store.cancel_queue_item(item_id) is True
    assert await store.cancel_queue_item(item_id) is False  # already skipped


@pytest.mark.asyncio
async def test_queue_rejects_bad_kind(store):
    await store.init()
    with pytest.raises(ValueError):
        await store.enqueue(
            platform="reddit", account="default", kind="delete",
            scheduled_at=time.time(), exact_text="x",
        )


@pytest.mark.asyncio
async def test_behaviors_upsert_and_due(store):
    await store.init()
    await store.upsert_behavior(
        name="gardener", platform="reddit", account="default",
        prompt="You are a funny gardening hobbyist.", interval_minutes=60,
        enabled=True, dry_run=True,
    )
    behaviors = await store.list_behaviors()
    assert len(behaviors) == 1 and behaviors[0]["name"] == "gardener"
    # Unset next_run_at means due immediately.
    due = await store.due_behaviors()
    assert len(due) == 1
    await store.mark_behavior_ran("gardener", time.time() + 3600)
    assert await store.due_behaviors() == []
    assert await store.set_behavior_enabled("gardener", False) is True
    assert await store.due_behaviors() == []


@pytest.mark.asyncio
async def test_account_status_roundtrip(store):
    await store.init()
    await store.upsert_account_status(
        platform="bluesky", account="default", username="@test",
        metrics={"followers": 10}, source="api",
    )
    rows = await store.list_account_status()
    assert len(rows) == 1
    assert rows[0]["username"] == "@test" and rows[0]["metrics"]["followers"] == 10
    # Upsert replaces.
    await store.upsert_account_status(
        platform="bluesky", account="default", username="@test",
        metrics={"followers": 11}, source="api",
    )
    rows = await store.list_account_status()
    assert rows[0]["metrics"]["followers"] == 11


@pytest.mark.asyncio
async def test_daily_limit_enforcement(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    )
    store = Store(tmp_path / "h.db")
    await store.init()
    policy = PlatformPolicy(
        enabled=True, dry_run=False,
        rate_limits=RateLimits(actions_per_hour=100, posts_per_day=2, comments_per_day=10),
        posting_hours_start=0, posting_hours_end=24,
    )
    g = Guardrails(settings=settings, policy=policy, platform="reddit",
                    account="default", store=store)
    assert (await g.check_async(action="post", content="one")).allowed
    await store.record_action(
        ts=time.strftime("%Y-%m-%dT%H:%M:%S"), platform="reddit", account="default",
        action="post", allowed=True, reason="test",
    )
    assert (await g.check_async(action="post", content="two")).allowed
    await store.record_action(
        ts=time.strftime("%Y-%m-%dT%H:%M:%S"), platform="reddit", account="default",
        action="post", allowed=True, reason="test",
    )
    decision = await g.check_async(action="post", content="three")
    assert not decision.allowed and "daily post limit" in decision.reason


@pytest.mark.asyncio
async def test_wal_mode_enabled(tmp_path):
    store = Store(tmp_path / "h.db")
    await store.init()
    import aiosqlite

    async with aiosqlite.connect(store.path) as db:
        cur = await db.execute("PRAGMA journal_mode")
        row = await cur.fetchone()
        assert row[0].lower() == "wal"
