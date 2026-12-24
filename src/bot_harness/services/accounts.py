"""Account queries and durable registration submission."""

import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass

from bot_harness.storage.connection import connect
from bot_harness.storage.jobs import JobRepository


@dataclass(frozen=True)
class AccountIdentity:
    id: int
    platform: str
    slug: str
    username: str
    status: str
    email: str | None


class AccountRepository:
    def __init__(self, path):
        self.path = str(path)

    async def get(self, account_id):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "SELECT id, platform, account, username, status, email FROM accounts WHERE id=?",
                (account_id,),
            )
            row = await cursor.fetchone()
        return AccountIdentity(*row) if row else None

    async def list(self):
        async with connect(self.path) as db:
            cursor = await db.execute(
                "SELECT a.id, a.platform, a.account, a.username, a.status, "
                "(SELECT count(*) FROM queue_items q WHERE q.account_id=a.id "
                "AND q.status='pending') AS pending_queue, "
                "(SELECT min(run_at) FROM ("
                "SELECT q.scheduled_at AS run_at FROM queue_items q WHERE q.account_id=a.id "
                "AND q.status='pending' UNION ALL "
                "SELECT j.due_at FROM jobs j WHERE j.account_id=a.id AND j.status='pending' "
                "UNION ALL SELECT COALESCE(b.next_run_at,0) FROM behaviors b "
                "WHERE b.account_id=a.id AND b.enabled=1)) AS next_run "
                "FROM accounts a ORDER BY a.platform,a.account"
            )
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]

    async def create_registration(self, platform, slug, username, email, password):
        now = time.time()
        try:
            async with connect(self.path) as db:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "INSERT INTO accounts(platform,account,username,email,password_encrypted,"
                    "status,created_at) VALUES (?,?,?,?,?,'pending_registration',?) RETURNING id",
                    (platform, slug, username, email, password, time.strftime("%Y-%m-%dT%H:%M:%S")),
                )
                account_id = (await cursor.fetchone())[0]
                cursor = await db.execute(
                    "INSERT INTO jobs(account_id,kind,source_key,payload,due_at,created_at,"
                    "updated_at) VALUES (?,'registration',?,?,?,?,?) RETURNING id",
                    (account_id, uuid.uuid4().hex, json.dumps({"username": username,
                     "email": email, "password_encrypted": password}), now, now, now),
                )
                job_id = (await cursor.fetchone())[0]
                await db.execute(
                    "INSERT INTO registration_jobs(platform,account,username,email,status,"
                    "started_at,updated_at) VALUES (?,?,?,?,'pending',?,?)",
                    (platform, slug, username, email, now, now),
                )
                await db.commit()
                return account_id, job_id
        except sqlite3.IntegrityError as exc:
            raise ValueError("Account already exists; reconnect or edit it instead") from exc

    async def records(self, table, account_id, limit=100):
        if table not in {"queue_items", "behaviors", "actions", "account_status",
                         "registration_jobs"}:
            raise ValueError("Unsupported account resource")
        async with connect(self.path) as db:
            cursor = await db.execute(
                f"SELECT * FROM {table} WHERE account_id=? ORDER BY rowid DESC LIMIT ?",
                (account_id, limit),
            )
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]


class AccountService:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.accounts = AccountRepository(store.path)
        self.jobs = JobRepository(store.path)

    async def overview(self):
        return await self.accounts.list()

    async def detail(self, account_id):
        account = await self.accounts.get(account_id)
        if not account:
            raise LookupError("Account not found")
        result = {
            "account": {"id": account.id, "platform": account.platform, "slug": account.slug,
                        "username": account.username, "status": account.status,
                        "email": account.email},
            "queue": await self.accounts.records("queue_items", account_id),
            "behaviors": await self.accounts.records("behaviors", account_id),
            "activity": await self.accounts.records("actions", account_id),
            "snapshots": await self.accounts.records("account_status", account_id),
            "registrations": await self.accounts.records("registration_jobs", account_id),
            "jobs": await self.jobs.list_for_account(account_id),
        }
        from bot_harness.secrets import SecretsError, decrypt_value

        values = [self.settings.ai_api_key, self.settings.dashboard_token,
                  self.settings.harness_master_key, self.settings.imap_password]
        credentials = await self.store.get_account(account.platform, account.slug)
        for name in ("password_encrypted", "api_token_encrypted", "totp_secret_encrypted"):
            try:
                values.append(decrypt_value(
                    credentials.get(name), self.settings.harness_master_key
                ))
            except SecretsError:
                pass
        for group in ("queue", "snapshots", "registrations", "jobs"):
            for record in result[group]:
                for field in ("error", "last_error"):
                    if record.get(field):
                        text = str(record[field])
                        for secret in values:
                            if secret:
                                text = text.replace(secret, "[redacted]")
                        text = re.sub(r"(?i)(Bearer\s+)\S+", r"\1[redacted]", text)
                        record[field] = re.sub(
                            r"(?i)((?:password|token|api[_-]?key|secret)\s*[=:]\s*)[^\s&]+",
                            r"\1[redacted]", text,
                        )
        return result

    async def register(self, platform, slug, username=""):
        from bot_harness.email.provisioning import provision_email, suggest_username
        from bot_harness.secrets import encrypt_value, random_password

        if await self.store.get_account(platform, slug):
            raise ValueError("Account already exists; reconnect or edit it instead")
        email = provision_email(self.settings, platform=platform, account=slug)
        username = username or suggest_username(slug, platform)
        password = encrypt_value(random_password(), self.settings.harness_master_key)
        account_id, job_id = await self.accounts.create_registration(
            platform, slug, username, email, password
        )
        return {"job_id": job_id, "account_id": account_id, "platform": platform,
                "account": slug, "username": username, "email": email, "status": "pending"}