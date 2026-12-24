"""Durable worker jobs and account-scoped query repository."""

import json
import time
import uuid

from bot_harness.storage.connection import connect

JOB_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    kind TEXT NOT NULL,
    source_key TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    due_at REAL NOT NULL,
    owner TEXT,
    lease_until REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    input_received INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, due_at);
CREATE INDEX IF NOT EXISTS idx_jobs_account ON jobs(account_id, updated_at);
"""


class JobRepository:
    def __init__(self, path):
        self.path = str(path)

    async def submit(self, account_id, kind, payload=None, *, source_key=None, due_at=None):
        now = time.time()
        async with connect(self.path) as db:
            cursor = await db.execute(
                "INSERT INTO jobs(account_id, kind, source_key, payload, due_at, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source_key) DO NOTHING RETURNING id",
                (account_id, kind, source_key or uuid.uuid4().hex,
                 json.dumps(payload or {}), due_at if due_at is not None else now, now, now),
            )
            row = await cursor.fetchone()
            await db.commit()
            if row:
                return row[0]
            cursor = await db.execute("SELECT id FROM jobs WHERE source_key=?", (source_key,))
            return (await cursor.fetchone())[0]

    async def claim(self, owner, lease_seconds=120):
        now = time.time()
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "UPDATE queue_items SET status='outcome_unknown', last_error='Worker lease "
                "expired; verify before retrying' WHERE status='claimed' AND EXISTS "
                "(SELECT 1 FROM jobs j WHERE j.source_key='queue:' || queue_items.id "
                "AND j.status IN ('running','awaiting_input') AND j.lease_until<?)", (now,),
            )
            await db.execute(
                "UPDATE jobs SET status='outcome_unknown', error='Worker lease expired; "
                "verify the platform outcome before retrying', owner=NULL, updated_at=? "
                "WHERE status IN ('running', 'awaiting_input') AND lease_until < ?",
                (now, now),
            )
            cursor = await db.execute(
                "UPDATE jobs SET status='running', owner=?, lease_until=?, "
                "attempts=attempts+1, updated_at=? WHERE id=(SELECT j.id FROM jobs j "
                "WHERE j.status='pending' AND j.due_at<=? AND NOT EXISTS "
                "(SELECT 1 FROM jobs active WHERE active.account_id=j.account_id "
                "AND active.status IN ('running', 'awaiting_input')) "
                "ORDER BY j.due_at,j.id LIMIT 1) RETURNING *",
                (owner, now + lease_seconds, now, now),
            )
            row = await cursor.fetchone()
            columns = [column[0] for column in cursor.description]
            await db.commit()
        return self._row(columns, row) if row else None

    @staticmethod
    def _row(columns, row):
        result = dict(zip(columns, row, strict=True))
        result["payload"] = json.loads(result["payload"])
        return result

    async def get(self, job_id):
        async with connect(self.path) as db:
            cursor = await db.execute("SELECT * FROM jobs WHERE id=?", (job_id,))
            row = await cursor.fetchone()
            return self._row([column[0] for column in cursor.description], row) if row else None

    async def finish(self, job_id, owner, status, error=None):
        if status not in ("succeeded", "failed", "cancelled", "outcome_unknown"):
            raise ValueError("Invalid terminal job status")
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE jobs SET status=?, error=?, owner=NULL, lease_until=NULL, "
                "updated_at=? WHERE id=? AND owner=?",
                (status, error, time.time(), job_id, owner),
            )
            await db.commit()

    async def defer(self, job_id, owner):
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE jobs SET status='pending', due_at=?, owner=NULL, lease_until=NULL,"
                "error='Account browser is in use; waiting',updated_at=? WHERE id=? AND owner=?",
                (time.time() + 30, time.time(), job_id, owner),
            )
            await db.commit()

    async def heartbeat(self, job_id, owner):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "UPDATE jobs SET lease_until=?, updated_at=? WHERE id=? AND owner=? "
                "AND status IN ('running','awaiting_input')",
                (time.time() + 120, time.time(), job_id, owner),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def cancel(self, job_id):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "UPDATE jobs SET cancel_requested=1, status=CASE WHEN status='pending' "
                "THEN 'cancelled' ELSE status END, updated_at=? "
                "WHERE id=? AND status IN ('pending','running','awaiting_input')",
                (time.time(), job_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def handoff(self, job_id):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "UPDATE jobs SET input_received=1, updated_at=? "
                "WHERE id=? AND status='awaiting_input'", (time.time(), job_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def awaiting_input(self, job_id):
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE jobs SET status='awaiting_input', input_received=0, updated_at=? "
                "WHERE id=? AND status='running'", (time.time(), job_id),
            )
            await db.commit()

    async def resume(self, job_id):
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE jobs SET status='running', input_received=0 WHERE id=? "
                "AND status='awaiting_input'", (job_id,),
            )
            await db.commit()

    async def list_for_account(self, account_id, limit=100):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "SELECT id, kind, status, due_at, attempts, error, updated_at "
                "FROM jobs WHERE account_id=? ORDER BY updated_at DESC LIMIT ?",
                (account_id, limit),
            )
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]