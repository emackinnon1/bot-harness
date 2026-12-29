import time

import pytest

from bot_harness.config import PlatformPolicy, RateLimits, Settings
from bot_harness.guardrails.policy import Guardrails
from bot_harness.storage.db import Store


@pytest.mark.asyncio
async def test_offline_migration_backup_and_preservation(tmp_path):
    import sqlite3

    from bot_harness.storage.db import SCHEMA
    from bot_harness.storage.maintenance import migrate_database

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO accounts(platform,account,username,password_encrypted,created_at) "
                   "VALUES ('reddit','one','user','ciphertext','old')")
    result = await migrate_database(path, tmp_path / "backups")
    assert result["versions"] == [1, 2, 3]
    assert result["preserved"] and result["counts"]["accounts"] == 1
    with sqlite3.connect(result["backup"]) as db:
        assert db.execute("SELECT password_encrypted FROM accounts").fetchone()[0] == "ciphertext"
        assert "account_id" not in [row[1] for row in db.execute("PRAGMA table_info(actions)")]
    assert (await migrate_database(path, tmp_path / "backups"))["preserved"]


@pytest.mark.asyncio
async def test_failed_status_preserves_last_successful_metrics(tmp_path):
    store = Store(tmp_path / "db")
    await store.init()
    await store.upsert_account_status(platform="reddit", account="a", username="user",
                                      metrics={"karma": "42"}, source="browser")
    original = (await store.list_account_status())[0]
    await store.upsert_account_status(platform="reddit", account="a", username=None,
                                      metrics={}, source="browser", error="Session expired")
    stale = (await store.list_account_status())[0]
    assert stale["metrics"] == original["metrics"]
    assert stale["fetched_at"] == original["fetched_at"]
    assert stale["username"] == "user" and stale["error"] == "Session expired"


@pytest.mark.asyncio
async def test_account_id_backfill_preserves_legacy_records(tmp_path):
    import aiosqlite

    from bot_harness.storage.db import SCHEMA

    path = tmp_path / "legacy.db"
    async with aiosqlite.connect(path) as db:
        await db.executescript(SCHEMA)
        await db.execute(
            "INSERT INTO accounts (id, platform, account, username, password_encrypted, "
            "created_at) VALUES (42, 'reddit', 'known', 'gardener', 'ciphertext', 'old')"
        )
        for account in ("known", "missing"):
            await db.execute(
                "INSERT INTO queue_items (platform, account, kind, scheduled_at, "
                "exact_text, created_at) VALUES ('reddit', ?, 'post', 100, 'original', 'old')",
                (account,),
            )
        await db.commit()
    store = Store(path)
    await store.init()
    await store.init()
    async with store._connect() as db:
        cursor = await db.execute(
            "SELECT q.account, q.account_id, q.exact_text, a.status "
            "FROM queue_items q JOIN accounts a ON a.id=q.account_id ORDER BY q.id"
        )
        rows = await cursor.fetchall()
        assert rows[0] == ("known", 42, "original", "active")
        assert rows[1][0] == "missing" and rows[1][3] == "disabled"
        cursor = await db.execute("SELECT password_encrypted FROM accounts WHERE id=42")
        assert (await cursor.fetchone())[0] == "ciphertext"
        cursor = await db.execute("PRAGMA foreign_key_check")
        assert await cursor.fetchall() == []
        cursor = await db.execute("SELECT count(*) FROM schema_migrations")
        assert (await cursor.fetchone())[0] == 3


@pytest.mark.asyncio
async def test_legacy_inserts_link_accounts_and_reject_orphan_ids(store):
    import sqlite3

    await store.init()
    item_id = await store.enqueue(
        platform="reddit", account="gardener", kind="post",
        scheduled_at=time.time(), exact_text="hello",
    )
    async with store._connect() as db:
        cursor = await db.execute(
            "SELECT q.account_id, a.account FROM queue_items q "
            "JOIN accounts a ON a.id=q.account_id WHERE q.id=?", (item_id,),
        )
        account_id, slug = await cursor.fetchone()
        assert account_id and slug == "gardener"
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("UPDATE queue_items SET account_id=-1 WHERE id=?", (item_id,))
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("DELETE FROM accounts WHERE id=?", (account_id,))


@pytest.mark.asyncio
async def test_account_id_cannot_reference_a_different_account(store):
    import sqlite3

    await store.init()
    for slug in ("first", "second"):
        await store.upsert_account(platform="reddit", account=slug, username=slug)
    first, second = await store.list_accounts()
    assert first["id"] != second["id"]
    assert (await store.get_account("reddit", "first"))["id"] == first["id"]
    item_id = await store.enqueue(
        platform="reddit", account="first", kind="post",
        scheduled_at=time.time(), exact_text="hello",
    )
    async with store._connect() as db:
        with pytest.raises(sqlite3.IntegrityError, match="account identity mismatch"):
            await db.execute(
                "UPDATE queue_items SET account_id=? WHERE id=?", (second["id"], item_id),
            )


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
async def test_queue_title_migration_preserves_legacy_body_and_is_idempotent(tmp_path):
    import asyncio
    import sqlite3

    from bot_harness.storage.db import SCHEMA

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA.replace("    title TEXT,\n", ""))
        db.execute(
            "INSERT INTO queue_items(platform,account,kind,scheduled_at,exact_text,created_at) "
            "VALUES ('reddit','one','post',0,'Original body','old')"
        )
    store = Store(path)
    await asyncio.gather(store.init(), Store(path).init())
    await store.init()
    item = (await store.list_queue())[0]
    assert item["exact_text"] == "Original body" and item["title"] is None
    claimed = (await store.claim_due())[0]
    assert claimed["exact_text"] == "Original body" and claimed["title"] is None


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
        enabled=True, dry_run=True, target="u/gobblesprang",
    )
    behaviors = await store.list_behaviors()
    assert len(behaviors) == 1 and behaviors[0]["name"] == "gardener"
    assert behaviors[0]["target"] == "u/gobblesprang"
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
