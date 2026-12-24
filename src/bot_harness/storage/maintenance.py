"""Offline migration with a consistent backup and preservation checks."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from bot_harness.storage.db import Store

TABLES = ("accounts", "actions", "seen_content", "scheduler_state", "behaviors",
          "queue_items", "account_status", "registration_jobs", "jobs")


def backup_database(path: Path, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = directory / f"{path.stem}-{stamp}-{uuid4().hex[:8]}.db"
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(target)) as destination:
            source.backup(destination)
    return target


async def migrate_database(path: Path, directory: Path) -> dict:
    path = Path(path)
    backup = backup_database(path, directory) if path.exists() else None
    previous = {}
    if backup:
        with closing(sqlite3.connect(backup)) as db:
            for table in TABLES:
                columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                if columns:
                    selected = ",".join(columns)
                    previous[table] = (selected, db.execute(
                        f"SELECT {selected} FROM {table} ORDER BY rowid"
                    ).fetchall())
    try:
        await Store(path).init()
        with closing(sqlite3.connect(path)) as db:
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Foreign key validation failed")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Database integrity validation failed")
            for table, (selected, rows) in previous.items():
                current = db.execute(f"SELECT {selected} FROM {table} ORDER BY rowid").fetchall()
                if (current[:len(rows)] != rows
                    or (table != "accounts" and len(current) != len(rows))):
                    raise RuntimeError(f"Existing records changed in {table}")
            return {
                "database": str(path), "backup": str(backup) if backup else None,
                "versions": [row[0] for row in db.execute(
                    "SELECT version FROM schema_migrations ORDER BY version")],
                "counts": {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                           for table in TABLES},
                "disabled_accounts": db.execute(
                    "SELECT count(*) FROM accounts WHERE status='disabled'").fetchone()[0],
                "integrity": "ok", "foreign_keys": "ok", "preserved": True,
            }
    except Exception:
        if backup:
            with closing(sqlite3.connect(backup)) as source:
                with closing(sqlite3.connect(path)) as destination:
                    source.backup(destination)
        raise