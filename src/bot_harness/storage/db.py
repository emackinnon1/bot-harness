"""SQLite persistence: action history, dedup hashes, scheduler state,
behaviors, queue items, and account status snapshots.

Multiple processes (daemon, one-off CLI runs, dashboard) open this database
from separate containers, so WAL mode + a busy timeout are mandatory, and
queue claiming is a single atomic statement to prevent double execution.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from bot_harness.storage.connection import connect
from bot_harness.storage.migrations import (
    migrate_account_ids,
    migrate_behavior_target,
    migrate_jobs,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    content_hash TEXT,
    allowed INTEGER NOT NULL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_actions_platform ON actions(platform, ts);

CREATE TABLE IF NOT EXISTS seen_content (
    hash TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    first_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler_state (
    platform TEXT PRIMARY KEY,
    next_run_at REAL NOT NULL,
    last_run_at REAL
);

CREATE TABLE IF NOT EXISTS behaviors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT 'default',
    prompt TEXT NOT NULL,
    start_urls TEXT NOT NULL DEFAULT '',
    target TEXT,
    interval_minutes REAL NOT NULL DEFAULT 240,
    enabled INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 1,
    next_run_at REAL,
    last_run_at REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT 'default',
    kind TEXT NOT NULL,
    target TEXT,
    scheduled_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    exact_text TEXT,
    title TEXT,
    brief TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    claimed_by TEXT,
    recur_every_seconds REAL,
    recur_until REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_queue_due ON queue_items(status, scheduled_at);

CREATE TABLE IF NOT EXISTS account_status (
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    username TEXT,
    metrics TEXT NOT NULL DEFAULT '{}',
    fetched_at REAL NOT NULL,
    source TEXT NOT NULL,
    error TEXT,
    PRIMARY KEY (platform, account)
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    username TEXT NOT NULL,
    email TEXT,
    password_encrypted TEXT,
    api_token_encrypted TEXT,
    totp_secret_encrypted TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT,
    UNIQUE (platform, account)
);

CREATE TABLE IF NOT EXISTS registration_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    username TEXT NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (platform, account)
);
"""

# Queue item lifecycle: pending -> claimed -> done | failed | skipped.
QUEUE_STATUSES = {"pending", "claimed", "done", "failed", "skipped", "outcome_unknown"}


def validate_queue_title(platform: str, kind: str, title: str | None) -> str | None:
    title = title.strip() if title else None
    if not title:
        return None
    if platform != "reddit" or kind != "post":
        raise ValueError("Post titles are supported only for Reddit posts")
    if len(title) > 300:
        raise ValueError("Reddit post title must be at most 300 characters")
    return title


class Store:
    def __init__(self, path) -> None:  # noqa: ANN001 - Path or str
        self.path = str(path)

    def _connect(self):
        return connect(self.path)

    async def init(self, settings=None) -> None:
        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.executescript(SCHEMA)
            if settings is not None:
                await self._migrate_legacy_accounts(settings)
            # Additive migrations for older queue schemas.
            await db.execute("BEGIN IMMEDIATE")
            for column, decl in (
                ("recur_every_seconds", "REAL"),
                ("recur_until", "REAL"),
                ("title", "TEXT"),
            ):
                cur = await db.execute(
                    f"SELECT 1 FROM pragma_table_info('queue_items') WHERE name = '{column}'"
                )
                if await cur.fetchone() is None:
                    await db.execute(f"ALTER TABLE queue_items ADD COLUMN {column} {decl}")
            await db.commit()
            await migrate_account_ids(db)
            await migrate_jobs(db)
            await migrate_behavior_target(db)

    async def _migrate_legacy_accounts(self, settings) -> None:
        """Seed the accounts registry from legacy .env fields, once."""
        if await self.list_accounts():
            return
        from bot_harness.secrets import encrypt_value

        key = getattr(settings, "harness_master_key", "")
        if settings.bluesky_handle and settings.bluesky_password:
            await self.upsert_account(
                platform="bluesky", account="default",
                username=settings.bluesky_handle,
                password_encrypted=encrypt_value(settings.bluesky_password, key),
                status="active",
            )
        if settings.mastodon_access_token:
            await self.upsert_account(
                platform="mastodon", account="default",
                username=settings.mastodon_base_url,
                api_token_encrypted=encrypt_value(settings.mastodon_access_token, key),
                status="active",
            )

    async def record_action(
        self, *, ts: str, platform: str, account: str, action: str,
        target: str | None = None, content_hash: str | None = None,
        allowed: bool, reason: str,
    ) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO actions"
                " (ts, platform, account, action, target, content_hash, allowed, reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, platform, account, action, target, content_hash, int(allowed), reason),
            )
            await db.commit()

    async def count_allowed_since(
        self, *, platform: str, account: str, actions: set[str], since_epoch: float
    ) -> int:
        """Count allowed mutating actions for one platform/account since a time."""
        if not actions:
            return 0
        placeholders = ",".join("?" for _ in actions)
        async with self._connect() as db:
            cur = await db.execute(
                f"SELECT COUNT(*) FROM actions WHERE platform = ? AND account = ?"
                f" AND action IN ({placeholders}) AND allowed = 1"
                " AND ts >= datetime(?, 'unixepoch')",
                (platform, account, *sorted(actions), since_epoch),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def is_duplicate(self, content_hash: str) -> bool:
        async with self._connect() as db:
            cur = await db.execute("SELECT 1 FROM seen_content WHERE hash = ?", (content_hash,))
            return await cur.fetchone() is not None

    async def mark_seen(self, content_hash: str, platform: str, ts: str) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO seen_content (hash, platform, first_seen) VALUES (?, ?, ?)",
                (content_hash, platform, ts),
            )
            await db.commit()

    async def get_next_run(self, platform: str) -> float | None:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT next_run_at FROM scheduler_state WHERE platform = ?", (platform,)
            )
            row = await cur.fetchone()
            return float(row[0]) if row else None

    async def list_scheduler_state(self) -> list[dict]:
        """All scheduler rows, for the dashboard."""
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT platform, next_run_at, last_run_at FROM scheduler_state ORDER BY platform"
            )
            rows = await cur.fetchall()
        return [
            {
                "platform": r[0],
                "next_run_at": float(r[1]),
                "last_run_at": float(r[2]) if r[2] else None,
            }
            for r in rows
        ]

    async def set_next_run(
        self, platform: str, next_run_at: float, last_run_at: float | None
    ) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO scheduler_state (platform, next_run_at, last_run_at) VALUES (?, ?, ?)"
                " ON CONFLICT(platform) DO UPDATE SET next_run_at = excluded.next_run_at,"
                " last_run_at = excluded.last_run_at",
                (platform, next_run_at, last_run_at),
            )
            await db.commit()

    # ---- behaviors ----

    @staticmethod
    def normalize_behavior_target(platform: str, target: str | None) -> str | None:
        target = target.strip() if target else None
        if platform != "reddit":
            if target:
                raise ValueError("behavior destinations are supported only for Reddit")
            return None
        if not target or re.fullmatch(r"(?:u|r)/[A-Za-z0-9_-]+", target) is None:
            raise ValueError("Reddit behavior requires target u/<username> or r/<subreddit>")
        _, name = target.split("/", 1)
        if target.startswith("r/") and name.lower() in {"all", "popular"}:
            raise ValueError("Reddit behavior target cannot be r/all or r/popular")
        return target

    async def upsert_behavior(
        self, *, name: str, platform: str, account: str, prompt: str,
        start_urls: str = "", interval_minutes: float = 240.0,
        enabled: bool = False, dry_run: bool = True, target: str | None = None,
    ) -> None:
        target = self.normalize_behavior_target(platform, target)
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO behaviors"
                " (name, platform, account, prompt, start_urls, target, interval_minutes,"
                " enabled, dry_run, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET platform = excluded.platform,"
                " account = excluded.account, prompt = excluded.prompt,"
                " start_urls = excluded.start_urls,"
                " target = excluded.target,"
                " interval_minutes = excluded.interval_minutes,"
                " enabled = excluded.enabled, dry_run = excluded.dry_run",
                (name, platform, account, prompt, start_urls, target, interval_minutes,
                 int(enabled), int(dry_run), time.strftime("%Y-%m-%dT%H:%M:%S")),
            )
            await db.commit()

    async def update_behavior(
        self, *, name: str, platform: str, account: str, prompt: str,
        start_urls: str = "", interval_minutes: float = 240.0,
        enabled: bool = False, dry_run: bool = True, target: str | None = None,
    ) -> bool:
        """Update every field except the name (the immutable key)."""
        target = self.normalize_behavior_target(platform, target)
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE behaviors SET platform = ?, account = ?, prompt = ?,"
                " start_urls = ?, target = ?, interval_minutes = ?, enabled = ?, dry_run = ?"
                " WHERE name = ?",
                (platform, account, prompt, start_urls, target, interval_minutes,
                 int(enabled), int(dry_run), name),
            )
            await db.commit()
            return cur.rowcount > 0

    async def delete_behavior(self, name: str) -> bool:
        async with self._connect() as db:
            cur = await db.execute("DELETE FROM behaviors WHERE name = ?", (name,))
            await db.commit()
            return cur.rowcount > 0

    async def set_behavior_enabled(self, name: str, enabled: bool) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE behaviors SET enabled = ? WHERE name = ?", (int(enabled), name)
            )
            await db.commit()
            return cur.rowcount > 0

    async def list_behaviors(self) -> list[dict]:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT name, platform, account, prompt, start_urls, target, interval_minutes,"
                " enabled, dry_run, next_run_at, last_run_at FROM behaviors ORDER BY name"
            )
            rows = await cur.fetchall()
        return [
            {
                "name": r[0], "platform": r[1], "account": r[2], "prompt": r[3],
                "start_urls": r[4], "target": r[5], "interval_minutes": float(r[6]),
                "enabled": bool(r[7]), "dry_run": bool(r[8]),
                "next_run_at": float(r[9]) if r[9] else None,
                "last_run_at": float(r[10]) if r[10] else None,
            }
            for r in rows
        ]

    async def due_behaviors(self, now: float | None = None) -> list[dict]:
        """Enabled behaviors whose next_run_at is due (or unset)."""
        now = now if now is not None else time.time()
        behaviors = await self.list_behaviors()
        return [b for b in behaviors if b["enabled"] and (b["next_run_at"] or 0) <= now]

    async def mark_behavior_ran(self, name: str, next_run_at: float) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE behaviors SET next_run_at = ?, last_run_at = ? WHERE name = ?",
                (next_run_at, time.time(), name),
            )
            await db.commit()

    # ---- queue ----

    async def enqueue(
        self, *, platform: str, account: str, kind: str, scheduled_at: float,
        exact_text: str | None = None, brief: str | None = None, target: str | None = None,
        title: str | None = None,
        recur_every_seconds: float | None = None, recur_until: float | None = None,
    ) -> int:
        if kind not in ("post", "comment", "reply"):
            raise ValueError(f"invalid queue kind: {kind!r}")
        if recur_every_seconds is not None and recur_every_seconds <= 0:
            raise ValueError("recur_every_seconds must be positive")
        title = validate_queue_title(platform, kind, title)
        async with self._connect() as db:
            cur = await db.execute(
                "INSERT INTO queue_items"
                " (platform, account, kind, target, scheduled_at, status, exact_text,"
                " brief, title, recur_every_seconds, recur_until, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)",
                (platform, account, kind, target, scheduled_at, exact_text, brief,
                 title, recur_every_seconds, recur_until, time.strftime("%Y-%m-%dT%H:%M:%S")),
            )
            await db.commit()
            return int(cur.lastrowid)

    async def update_queue_item(
        self, item_id: int, *, platform: str, kind: str, scheduled_at: float,
        account: str = "default",
        exact_text: str | None = None, brief: str | None = None, target: str | None = None,
        title: str | None = None,
        recur_every_seconds: float | None = None, recur_until: float | None = None,
    ) -> bool:
        """Edit a pending item. Returns False if the item is not pending.

        An omitted title preserves it; an empty string clears it.
        """
        if kind not in ("post", "comment", "reply"):
            raise ValueError(f"invalid queue kind: {kind!r}")
        normalized_title = validate_queue_title(platform, kind, title)
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE queue_items SET platform = ?, kind = ?, target = ?,"
                " scheduled_at = ?, exact_text = ?, brief = ?,"
                " title = CASE WHEN ? IS NULL AND ? = 'post' THEN title ELSE ? END,"
                " recur_every_seconds = ?, recur_until = ?, updated_at = ?"
                " WHERE id = ? AND status = 'pending' AND platform = ? AND account = ?",
                (platform, kind, target, scheduled_at, exact_text, brief,
                 title, kind, normalized_title,
                 recur_every_seconds, recur_until,
                 time.strftime("%Y-%m-%dT%H:%M:%S"), item_id, platform, account),
            )
            if cur.rowcount:
                await db.execute(
                    "UPDATE jobs SET due_at=?, updated_at=? WHERE source_key=? "
                    "AND status='pending'",
                    (scheduled_at, time.time(), f"queue:{item_id}"),
                )
            await db.commit()
            return cur.rowcount > 0

    async def claim_due(self, *, platform: str | None = None, limit: int = 10) -> list[dict]:
        """Atomically claim up to `limit` due pending items.

        The claim is a single UPDATE ... WHERE id IN (SELECT ... WHERE
        status='pending'), so concurrent writers cannot double-claim. Only
        rows claimed by THIS call are returned (tracked via a claim token).
        """
        now = time.time()
        token = f"claim-{time.time_ns()}"
        async with self._connect() as db:
            if platform:
                cur = await db.execute(
                    "UPDATE queue_items SET status = 'claimed', attempts = attempts + 1,"
                    " updated_at = ?, claimed_by = ? WHERE id IN ("
                    "   SELECT id FROM queue_items WHERE status = 'pending'"
                    "   AND scheduled_at <= ? AND platform = ?"
                    "   ORDER BY scheduled_at LIMIT ?)",
                    (time.strftime("%Y-%m-%dT%H:%M:%S"), token, now, platform, limit),
                )
            else:
                cur = await db.execute(
                    "UPDATE queue_items SET status = 'claimed', attempts = attempts + 1,"
                    " updated_at = ?, claimed_by = ? WHERE id IN ("
                    "   SELECT id FROM queue_items WHERE status = 'pending'"
                    "   AND scheduled_at <= ? ORDER BY scheduled_at LIMIT ?)",
                    (time.strftime("%Y-%m-%dT%H:%M:%S"), token, now, limit),
                )
            await db.commit()
            cur = await db.execute(
                "SELECT id, platform, account, kind, target, scheduled_at, exact_text, brief,"
                " attempts, recur_every_seconds, recur_until, title"
                " FROM queue_items WHERE status = 'claimed' AND claimed_by = ?"
                " ORDER BY scheduled_at LIMIT ?",
                (token, limit),
            )
            rows = await cur.fetchall()
        return [
            {
                "id": r[0], "platform": r[1], "account": r[2], "kind": r[3],
                "target": r[4], "scheduled_at": float(r[5]), "exact_text": r[6],
                "brief": r[7], "attempts": int(r[8]),
                "recur_every_seconds": float(r[9]) if r[9] else None,
                "recur_until": float(r[10]) if r[10] else None,
                "title": r[11],
            }
            for r in rows
        ]

    async def mark_queue_result(self, item_id: int, status: str, error: str | None = None) -> None:
        if status not in QUEUE_STATUSES:
            raise ValueError(f"invalid queue status: {status!r}")
        async with self._connect() as db:
            await db.execute(
                "UPDATE queue_items SET status = ?, last_error = ?, claimed_by = NULL,"
                " updated_at = ? WHERE id = ?",
                (status, error, time.strftime("%Y-%m-%dT%H:%M:%S"), item_id),
            )
            await db.commit()

    async def claim_queue_item(self, item_id: int, account_id: int) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE queue_items SET status='claimed',attempts=attempts+1 "
                "WHERE id=? AND account_id=? AND status='pending' AND scheduled_at<=?",
                (item_id, account_id, time.time()),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def complete_queue_item(self, item: dict) -> None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "UPDATE queue_items SET status='done',last_error=NULL,claimed_by=NULL,"
                "updated_at=? WHERE id=? AND status='claimed' RETURNING id",
                (time.strftime("%Y-%m-%dT%H:%M:%S"), item["id"]),
            )
            changed = await cursor.fetchone()
            every = item.get("recur_every_seconds")
            if changed and every:
                next_at = item["scheduled_at"] + every
                now = time.time()
                if next_at <= now:
                    next_at += (int((now - next_at) // every) + 1) * every
                until = item.get("recur_until")
                if until is None or next_at <= until:
                    await db.execute(
                        "INSERT INTO queue_items(platform,account,kind,target,scheduled_at,"
                        "exact_text,brief,title,recur_every_seconds,recur_until,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (item["platform"], item["account"], item["kind"], item.get("target"),
                         next_at, item.get("exact_text"), item.get("brief"), item.get("title"),
                         every, until,
                         time.strftime("%Y-%m-%dT%H:%M:%S")),
                    )
            await db.commit()

    async def list_queue(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        async with self._connect() as db:
            if status:
                cur = await db.execute(
                    "SELECT id, platform, account, kind, target, scheduled_at, status,"
                    " exact_text, brief, attempts, last_error, created_at, updated_at,"
                    " recur_every_seconds, recur_until, title"
                    " FROM queue_items WHERE status = ? ORDER BY scheduled_at LIMIT ?",
                    (status, limit),
                )
            else:
                cur = await db.execute(
                    "SELECT id, platform, account, kind, target, scheduled_at, status,"
                    " exact_text, brief, attempts, last_error, created_at, updated_at,"
                    " recur_every_seconds, recur_until, title"
                    " FROM queue_items ORDER BY scheduled_at LIMIT ?",
                    (limit,),
                )
            rows = await cur.fetchall()
        return [
            {
                "id": r[0], "platform": r[1], "account": r[2], "kind": r[3],
                "target": r[4], "scheduled_at": float(r[5]), "status": r[6],
                "exact_text": r[7], "brief": r[8], "attempts": int(r[9]),
                "last_error": r[10], "created_at": r[11], "updated_at": r[12],
                "recur_every_seconds": float(r[13]) if r[13] else None,
                "recur_until": float(r[14]) if r[14] else None,
                "title": r[15],
            }
            for r in rows
        ]

    async def cancel_queue_item(
        self, item_id: int, *, platform: str | None = None, account: str | None = None,
    ) -> bool:
        async with self._connect() as db:
            if platform is not None and account is not None:
                cur = await db.execute(
                    "UPDATE queue_items SET status='skipped',updated_at=? WHERE id=? "
                    "AND status='pending' AND platform=? AND account=?",
                    (time.strftime("%Y-%m-%dT%H:%M:%S"), item_id, platform, account),
                )
            else:
                cur = await db.execute(
                    "UPDATE queue_items SET status = 'skipped', updated_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (time.strftime("%Y-%m-%dT%H:%M:%S"), item_id),
                )
            if cur.rowcount:
                await db.execute(
                    "UPDATE jobs SET status='cancelled',cancel_requested=1,updated_at=? "
                    "WHERE source_key=? AND status='pending'",
                    (time.time(), f"queue:{item_id}"),
                )
            await db.commit()
            return cur.rowcount > 0

    # ---- account status ----

    async def upsert_account_status(
        self, *, platform: str, account: str, username: str | None,
        metrics: dict[str, Any], source: str, error: str | None = None,
    ) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO account_status"
                " (platform, account, username, metrics, fetched_at, source, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(platform, account) DO UPDATE SET "
                " username = COALESCE(excluded.username, account_status.username),"
                " metrics = CASE WHEN excluded.error IS NULL THEN excluded.metrics "
                " ELSE account_status.metrics END,"
                " fetched_at = CASE WHEN excluded.error IS NULL THEN excluded.fetched_at "
                " ELSE account_status.fetched_at END,"
                " source = excluded.source, error = excluded.error",
                (platform, account, username, json.dumps(metrics), time.time(), source, error),
            )
            await db.commit()

    # ---- accounts registry ----

    async def upsert_account(
        self, *, platform: str, account: str, username: str,
        email: str | None = None, password_encrypted: str | None = None,
        api_token_encrypted: str | None = None, totp_secret_encrypted: str | None = None,
        status: str = "active",
    ) -> None:
        """Insert or update an account. Encrypted fields are stored as-is."""
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO accounts"
                " (platform, account, username, email, password_encrypted,"
                " api_token_encrypted, totp_secret_encrypted, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(platform, account) DO UPDATE SET username = excluded.username,"
                " email = excluded.email,"
                " password_encrypted = COALESCE("
                " excluded.password_encrypted, password_encrypted),"
                " api_token_encrypted = COALESCE("
                " excluded.api_token_encrypted, api_token_encrypted),"
                " totp_secret_encrypted = COALESCE("
                " excluded.totp_secret_encrypted, totp_secret_encrypted),"
                " status = excluded.status, updated_at = excluded.updated_at",
                (platform, account, username, email, password_encrypted,
                 api_token_encrypted, totp_secret_encrypted, status,
                 time.strftime("%Y-%m-%dT%H:%M:%S")),
            )
            await db.commit()

    async def get_account(self, platform: str, account: str) -> dict | None:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT platform, account, username, email, password_encrypted,"
                " api_token_encrypted, totp_secret_encrypted, status, created_at, updated_at, id"
                " FROM accounts WHERE platform = ? AND account = ?",
                (platform, account),
            )
            row = await cur.fetchone()
        if not row:
            return None
        return {
            "platform": row[0], "account": row[1], "username": row[2],
            "email": row[3], "password_encrypted": row[4],
            "api_token_encrypted": row[5], "totp_secret_encrypted": row[6],
            "status": row[7], "created_at": row[8], "updated_at": row[9], "id": row[10],
        }

    async def list_accounts(self, platform: str | None = None) -> list[dict]:
        """All accounts (secrets included — callers must mask before display)."""
        async with self._connect() as db:
            if platform:
                cur = await db.execute(
                    "SELECT platform, account, username, email, password_encrypted,"
                    " api_token_encrypted, totp_secret_encrypted, status, created_at, updated_at,"
                    " id"
                    " FROM accounts WHERE platform = ? ORDER BY account",
                    (platform,),
                )
            else:
                cur = await db.execute(
                    "SELECT platform, account, username, email, password_encrypted,"
                    " api_token_encrypted, totp_secret_encrypted, status, created_at, updated_at,"
                    " id"
                    " FROM accounts ORDER BY platform, account"
                )
            rows = await cur.fetchall()
        return [
            {
                "platform": r[0], "account": r[1], "username": r[2],
                "email": r[3], "password_encrypted": r[4],
                "api_token_encrypted": r[5], "totp_secret_encrypted": r[6],
                "status": r[7], "created_at": r[8], "updated_at": r[9], "id": r[10],
            }
            for r in rows
        ]

    async def delete_account(self, platform: str, account: str) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "DELETE FROM accounts WHERE platform = ? AND account = ?",
                (platform, account),
            )
            await db.commit()
            return cur.rowcount > 0

    async def set_account_status(self, platform: str, account: str, status: str) -> bool:
        if status not in ("active", "needs_relogin", "disabled"):
            raise ValueError(f"invalid account status: {status!r}")
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE accounts SET status = ?, updated_at = ?"
                " WHERE platform = ? AND account = ?",
                (status, time.strftime("%Y-%m-%dT%H:%M:%S"), platform, account),
            )
            await db.commit()
            return cur.rowcount > 0

    async def upsert_registration_job(
        self, *, platform: str, account: str, username: str,
        email: str, status: str, error: str | None = None,
        started_at: float | None = None,
    ) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO registration_jobs"
                " (platform, account, username, email, status, error, started_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(platform, account) DO UPDATE SET username = excluded.username,"
                " email = excluded.email, status = excluded.status, error = excluded.error,"
                " updated_at = excluded.updated_at",
                (platform, account, username, email, status, error,
                 started_at or time.time(), time.time()),
            )
            await db.commit()

    async def get_registration_job(self, platform: str, account: str) -> dict | None:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT platform, account, username, email, status, error, started_at, updated_at"
                " FROM registration_jobs WHERE platform = ? AND account = ?",
                (platform, account),
            )
            row = await cur.fetchone()
        if not row:
            return None
        return {
            "platform": row[0], "account": row[1], "username": row[2],
            "email": row[3], "status": row[4], "error": row[5],
            "started_at": float(row[6]), "updated_at": float(row[7]),
        }

    async def list_registration_jobs(self) -> list[dict]:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT platform, account, username, email, status, error, started_at, updated_at"
                " FROM registration_jobs ORDER BY updated_at DESC"
            )
            rows = await cur.fetchall()
        return [
            {
                "platform": r[0], "account": r[1], "username": r[2],
                "email": r[3], "status": r[4], "error": r[5],
                "started_at": float(r[6]), "updated_at": float(r[7]),
            }
            for r in rows
        ]

    async def list_account_status(self) -> list[dict]:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT platform, account, username, metrics, fetched_at, source, error"
                " FROM account_status ORDER BY platform, account"
            )
            rows = await cur.fetchall()
        return [
            {
                "platform": r[0], "account": r[1], "username": r[2],
                "metrics": json.loads(r[3]), "fetched_at": float(r[4]),
                "source": r[5], "error": r[6],
            }
            for r in rows
        ]
