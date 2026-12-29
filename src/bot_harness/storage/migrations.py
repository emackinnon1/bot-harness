"""Versioned, additive migrations supporting legacy Store callers."""

import time

from bot_harness.storage.jobs import JOB_SCHEMA

ACCOUNT_TABLES = (
    "actions", "behaviors", "queue_items", "account_status", "registration_jobs",
)


async def migrate_account_ids(db) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
    )
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute("SELECT 1 FROM schema_migrations WHERE version = 1")
        if await cursor.fetchone():
            await db.commit()
            return
        for table in ACCOUNT_TABLES:
            cursor = await db.execute(f"PRAGMA table_info({table})")
            columns = {row[1] for row in await cursor.fetchall()}
            if "account_id" not in columns:
                await db.execute(
                    f"ALTER TABLE {table} ADD COLUMN account_id INTEGER "
                    "REFERENCES accounts(id) ON DELETE RESTRICT"
                )
            await db.execute(
                "INSERT OR IGNORE INTO accounts "
                "(platform, account, username, status, created_at) "
                f"SELECT DISTINCT platform, account, '', 'disabled', "
                f"strftime('%Y-%m-%dT%H:%M:%S', 'now') FROM {table}"
            )
            await db.execute(
                f"UPDATE {table} SET account_id = (SELECT id FROM accounts "
                f"WHERE platform = {table}.platform AND account = {table}.account)"
            )
            await db.execute(f"CREATE INDEX idx_{table}_account_id ON {table}(account_id)")
            for event in ("INSERT", "UPDATE OF account_id"):
                suffix = "insert" if event == "INSERT" else "update"
                await db.execute(
                    f"CREATE TRIGGER {table}_validate_account_{suffix} "
                    f"BEFORE {event} ON {table} WHEN NEW.account_id IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM accounts WHERE id = NEW.account_id "
                    "AND platform = NEW.platform AND account = NEW.account) "
                    "BEGIN SELECT RAISE(ABORT, 'account identity mismatch'); END"
                )
            for event in ("INSERT", "UPDATE OF platform, account"):
                suffix = "insert" if event == "INSERT" else "update"
                await db.execute(
                    f"CREATE TRIGGER {table}_account_{suffix} AFTER {event} ON {table} "
                    "BEGIN "
                    "INSERT OR IGNORE INTO accounts "
                    "(platform, account, username, status, created_at) VALUES "
                    "(NEW.platform, NEW.account, '', 'disabled', "
                    "strftime('%Y-%m-%dT%H:%M:%S', 'now')); "
                    f"UPDATE {table} SET account_id = (SELECT id FROM accounts "
                    "WHERE platform = NEW.platform AND account = NEW.account) "
                    "WHERE rowid = NEW.rowid; END"
                )
        await db.execute(
            "UPDATE behaviors SET enabled = 0 WHERE account_id IN "
            "(SELECT id FROM accounts WHERE status = 'disabled' AND username = '')"
        )
        await db.execute("INSERT INTO schema_migrations VALUES (1, ?)", (time.time(),))
        cursor = await db.execute("PRAGMA foreign_key_check")
        if await cursor.fetchall():
            raise RuntimeError("Account migration produced invalid foreign keys")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def migrate_jobs(db):
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute("SELECT 1 FROM schema_migrations WHERE version=2")
        if await cursor.fetchone():
            await db.commit()
            return
        for statement in JOB_SCHEMA.split(";"):
            if statement.strip():
                await db.execute(statement)
        await db.execute("INSERT INTO schema_migrations VALUES (2, ?)", (time.time(),))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


async def migrate_behavior_target(db):
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute("SELECT 1 FROM schema_migrations WHERE version=3")
        if await cursor.fetchone():
            await db.commit()
            return
        cursor = await db.execute("PRAGMA table_info(behaviors)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "target" not in columns:
            await db.execute("ALTER TABLE behaviors ADD COLUMN target TEXT")
        await db.execute("INSERT INTO schema_migrations VALUES (3, ?)", (time.time(),))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise