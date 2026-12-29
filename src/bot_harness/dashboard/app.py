# ruff: noqa: E501 - embedded HTML/JS strings are long by nature.
"""Local dashboard: read-only views over the audit log + SQLite, plus
token-gated controls (pause/resume, dry-run toggle, kill switch).

Runs as its own process/service so a dashboard failure cannot affect the
agent loop. Controls only touch flag files / policy state - they never drive
the browser or call the AI endpoint.

Security: binds to localhost by default; set DASHBOARD_HOST=0.0.0.0 only on a
trusted LAN. Mutating endpoints require `Authorization: Bearer <token>` (or
`?token=` for form posts) when DASHBOARD_TOKEN is set; if unset, controls are
disabled entirely rather than left open.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from bot_harness.config import Settings, load_platform_policy
from bot_harness.guardrails.policy import load_audit_log
from bot_harness.services.accounts import AccountService
from bot_harness.storage.db import Store, validate_queue_title

log = logging.getLogger(__name__)
CONFIG_DIR = Path("config")
PLATFORMS = ["bluesky", "mastodon", "reddit", "instagram", "tiktok"]


def _queue_content_fields(
    *, use_brief: bool, text: str, brief: str,
) -> tuple[str | None, str | None]:
    if use_brief:
        if text:
            raise HTTPException(status_code=422, detail="brief mode cannot include exact text")
        if not brief:
            raise HTTPException(status_code=422, detail="provide a brief in brief mode")
        return None, brief
    if brief:
        raise HTTPException(status_code=422, detail="brief requires use_brief=true")
    if not text:
        raise HTTPException(status_code=422, detail="provide exact text or enable brief mode")
    return text, None


def _fmt_ts(epoch: float | None) -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _hourly_usage(entries: list[dict]) -> dict[str, int]:
    """Allowed actions in the last hour per platform, from the audit tail."""
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    counts: dict[str, int] = {}
    for entry in entries:
        if entry.get("allowed") and str(entry.get("ts", "")) >= cutoff:
            counts[entry["platform"]] = counts.get(entry["platform"], 0) + 1
    return counts


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(title="Bot Harness Dashboard", docs_url=None, redoc_url=None)

    assets = Path(__file__).parent
    templates = Jinja2Templates(directory=str(assets / "templates"))
    asset_versions = {
        name: hashlib.sha256((assets / "static" / name).read_bytes()).hexdigest()[:12]
        for name in ("accounts.js", "accounts.css")
    }
    app.mount("/static", StaticFiles(directory=str(assets / "static")), name="static")
    sessions: dict[str, tuple[float, str]] = {}
    login_attempts: dict[str, list[float]] = {}
    dashboard_store = Store(settings.db_path)
    store_init_lock = asyncio.Lock()
    store_initialized = False

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        protected = (request.url.path.startswith("/api/")
                     and request.url.path not in {"/api/login", "/api/session"}) \
            or request.url.path.startswith("/accounts/")
        if protected:
            header = request.headers.get("authorization", "")
            bearer = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
            session = sessions.get(request.cookies.get("bh_session", ""))
            if session and session[0] <= time.time():
                session = None
            token = bearer or request.query_params.get("token", "")
            if not settings.dashboard_token:
                return JSONResponse({"detail": "Dashboard token is not configured"}, status_code=403)
            if not session and not secrets.compare_digest(token, settings.dashboard_token):
                return JSONResponse({"detail": "Authentication required"}, status_code=401)
            bearer_valid = bool(bearer) and secrets.compare_digest(bearer, settings.dashboard_token)
            if session and not bearer_valid and request.method not in {"GET", "HEAD"}:
                if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), session[1]):
                    return JSONResponse({"detail": "Invalid CSRF token"}, status_code=403)
            request.state.dashboard_authenticated = True
        response = await call_next(request)
        if protected:
            response.headers["Cache-Control"] = "no-store"
        return response

    def require_token(authorization: str | None, token: str | None) -> None:
        pass

    def _touch(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/login")
    async def login(request: Request, token: str = Form(...)):
        now = time.time()
        host = request.client.host if request.client else "unknown"
        for key in list(login_attempts):
            login_attempts[key] = [stamp for stamp in login_attempts[key] if now - stamp < 60]
            if not login_attempts[key]:
                del login_attempts[key]
        attempts = login_attempts.setdefault(host, [])
        if len(attempts) >= 10 or len(login_attempts) > 1000:
            raise HTTPException(status_code=429, detail="Too many attempts; try again in one minute")
        attempts.append(now)
        for key in list(sessions):
            if sessions[key][0] <= now:
                del sessions[key]
        if not settings.dashboard_token or not secrets.compare_digest(token, settings.dashboard_token):
            raise HTTPException(status_code=401, detail="Invalid dashboard token")
        session_id, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        sessions[session_id] = (time.time() + 3600, csrf)
        response = JSONResponse({"csrf": csrf})
        response.set_cookie("bh_session", session_id, max_age=3600, httponly=True,
                            samesite="strict", secure=request.url.scheme == "https")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/session")
    async def session_info(request: Request):
        session = sessions.get(request.cookies.get("bh_session", ""))
        response = JSONResponse({"csrf": session[1] if session else ""})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        sessions.pop(request.cookies.get("bh_session", ""), None)
        response = JSONResponse({"signed_out": True})
        response.delete_cookie("bh_session")
        return response

    async def account_service():
        nonlocal store_initialized
        if not store_initialized:
            async with store_init_lock:
                if not store_initialized:
                    await dashboard_store.init()
                    store_initialized = True
        return AccountService(settings, dashboard_store)

    @app.get("/api/accounts")
    async def account_overview():
        return await (await account_service()).overview()

    @app.get("/api/accounts/{account_id}")
    async def account_detail(account_id: int):
        try:
            return await (await account_service()).detail(account_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/accounts/{account_id}/disable")
    async def disable_account(account_id: int):
        service = await account_service()
        account = await service.accounts.get(account_id)
        if not account:
            raise HTTPException(status_code=404, detail="Account not found")
        await service.store.set_account_status(account.platform, account.slug, "disabled")
        return {"disabled": True}

    @app.post("/api/accounts/{account_id}/enable")
    async def enable_account(account_id: int):
        service = await account_service()
        account = await service.accounts.get(account_id)
        if not account:
            raise HTTPException(status_code=404, detail="Account not found")
        if not account.username:
            raise HTTPException(status_code=409, detail="Configure the account identity first")
        await service.store.set_account_status(account.platform, account.slug, "active")
        return {"enabled": True}

    @app.post("/api/accounts/{account_id}/refresh")
    async def refresh_account(account_id: int):
        service = await account_service()
        if not await service.accounts.get(account_id):
            raise HTTPException(status_code=404, detail="Account not found")
        return {"job_id": await service.jobs.submit(account_id, "status")}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: int):
        if not await (await account_service()).jobs.cancel(job_id):
            raise HTTPException(status_code=409, detail="Job cannot be cancelled in this state")
        return {"cancelled": True}

    @app.post("/api/jobs/{job_id}/handoff")
    async def handoff_job(job_id: int):
        if not await (await account_service()).jobs.handoff(job_id):
            raise HTTPException(status_code=409, detail="Job is not waiting for input")
        return {"resumed": True}

    @app.get("/api/status")
    async def api_status() -> JSONResponse:
        entries = load_audit_log(settings.audit_log_path, limit=200)
        store = Store(settings.db_path)
        try:
            await store.init()
            scheduler = await store.list_scheduler_state()
            behaviors = await store.list_behaviors()
            queue = await store.list_queue(limit=100)
            accounts = await store.list_account_status()
            registry = _mask_accounts(await store.list_accounts())
            registration_jobs = await store.list_registration_jobs()
        except Exception:  # noqa: BLE001 - dashboard must degrade, not crash
            log.warning("dashboard: could not read store", exc_info=True)
            scheduler, behaviors, queue, accounts, registry = [], [], [], [], []
            registration_jobs = []
        platforms = []
        for name in PLATFORMS:
            policy = load_platform_policy(CONFIG_DIR, name)
            platforms.append({
                "name": name,
                "enabled": policy.enabled,
                "dry_run": policy.dry_run or settings.dry_run_default,
                "actions_per_hour_limit": policy.rate_limits.actions_per_hour,
                "posts_per_day": policy.rate_limits.posts_per_day,
                "comments_per_day": policy.rate_limits.comments_per_day,
                "posting_hours": [policy.posting_hours_start, policy.posting_hours_end],
            })
        return JSONResponse({
            "controls_enabled": bool(settings.dashboard_token),
            "kill_switch": settings.kill_switch_file.exists(),
            "paused": settings.paused_file.exists(),
            "dry_run_default": settings.dry_run_default,
            "ai_base_url": settings.ai_base_url,
            "planner_model": settings.planner_model,
            "grounding_model": settings.grounding_model,
            "hourly_usage": _hourly_usage(entries),
            "platforms": platforms,
            "scheduler": scheduler,
            "behaviors": behaviors,
            "queue": queue,
            "accounts": accounts,
            "registry": registry,
            "registration_jobs": registration_jobs,
            "recent_audit": entries[-50:][::-1],
        })

    @app.post("/api/pause")
    async def api_pause(
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        _touch(settings.paused_file)
        return {"paused": True}

    @app.post("/api/resume")
    async def api_resume(
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        settings.paused_file.unlink(missing_ok=True)
        return {"paused": False}

    @app.post("/api/dry-run")
    async def api_dry_run(
        value: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if value.lower() not in ("true", "false"):
            raise HTTPException(status_code=422, detail="value must be true or false")
        settings.dry_run_override_file.parent.mkdir(parents=True, exist_ok=True)
        settings.dry_run_override_file.write_text(value.lower(), encoding="utf-8")
        return {"dry_run": value.lower() == "true"}

    @app.post("/api/kill")
    async def api_kill(
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        _touch(settings.kill_switch_file)
        return {"kill_switch": True}

    @app.post("/api/behavior")
    async def api_behavior(
        name: str = Form(...),
        enabled: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        ok = await store.set_behavior_enabled(name, enabled.lower() == "true")
        if not ok:
            raise HTTPException(status_code=404, detail=f"no behavior named {name!r}")
        return {"name": name, "enabled": enabled.lower() == "true"}

    @app.post("/api/behavior/save")
    async def api_behavior_save(
        name: str = Form(...),
        platform: str = Form(...),
        account: str = Form(default="default"),
        prompt: str = Form(...),
        start_urls: str = Form(default=""),
        target: str = Form(default=""),
        interval_minutes: float = Form(default=240.0),
        enabled: str = Form(default="false"),
        dry_run: str = Form(default="true"),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if platform not in PLATFORMS:
            raise HTTPException(status_code=422, detail=f"unknown platform {platform!r}")
        if interval_minutes <= 0:
            raise HTTPException(status_code=422, detail="interval_minutes must be positive")
        if not prompt.strip():
            raise HTTPException(status_code=422, detail="prompt is required")
        try:
            normalized_target = Store.normalize_behavior_target(platform, target)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if platform == "reddit" and start_urls.strip():
            raise HTTPException(
                status_code=422,
                detail="Reddit behavior start URL is derived from its required destination",
            )
        store = Store(settings.db_path)
        await store.init()
        existing = {b["name"] for b in await store.list_behaviors()}
        if name in existing:
            ok = await store.update_behavior(
                name=name, platform=platform, account=account or "default",
                prompt=prompt.strip(), start_urls=start_urls.strip(),
                interval_minutes=interval_minutes,
                enabled=enabled.lower() == "true", dry_run=dry_run.lower() == "true",
                target=normalized_target,
            )
            if not ok:
                raise HTTPException(status_code=404, detail=f"no behavior named {name!r}")
            return {"name": name, "updated": True}
        await store.upsert_behavior(
            name=name, platform=platform, account=account or "default",
            prompt=prompt.strip(), start_urls=start_urls.strip(),
            interval_minutes=interval_minutes,
            enabled=enabled.lower() == "true", dry_run=dry_run.lower() == "true",
            target=normalized_target,
        )
        return {"name": name, "created": True}

    @app.post("/api/behavior/delete")
    async def api_behavior_delete(
        name: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        ok = await store.delete_behavior(name)
        if not ok:
            raise HTTPException(status_code=404, detail=f"no behavior named {name!r}")
        return {"name": name, "deleted": True}

    @app.post("/api/queue")
    async def api_queue_add(
        platform: str = Form(...),
        account: str = Form(default="default"),
        kind: str = Form(...),
        text: str = Form(default=""),
        use_brief: bool = Form(default=False),
        title: str = Form(default=""),
        brief: str = Form(default=""),
        target: str = Form(default=""),
        in_minutes: float = Form(default=0.0),
        scheduled_at: float = Form(default=0.0),
        recur_every_seconds: float = Form(default=0.0),
        recur_until: float = Form(default=0.0),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if platform not in PLATFORMS:
            raise HTTPException(status_code=422, detail=f"unknown platform {platform!r}")
        if kind not in ("post", "comment", "reply"):
            raise HTTPException(status_code=422, detail="kind must be post|comment|reply")
        exact_text, brief_text = _queue_content_fields(
            use_brief=use_brief, text=text, brief=brief,
        )
        try:
            validate_queue_title(platform, kind, title)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        when = scheduled_at if scheduled_at else time.time() + in_minutes * 60
        store = Store(settings.db_path)
        await store.init()
        item_id = await store.enqueue(
            platform=platform, account=account, kind=kind,
            scheduled_at=when, exact_text=exact_text, brief=brief_text,
            target=target or None,
            title=title,
            recur_every_seconds=recur_every_seconds or None,
            recur_until=recur_until or None,
        )
        return {"id": item_id}

    @app.post("/api/queue/update")
    async def api_queue_update(
        request: Request,
        item_id: int = Form(...),
        platform: str = Form(...),
        account: str = Form(default="default"),
        kind: str = Form(...),
        text: str = Form(default=""),
        use_brief: bool = Form(default=False),
        title: str = Form(default=""),
        brief: str = Form(default=""),
        target: str = Form(default=""),
        in_minutes: float = Form(default=0.0),
        scheduled_at: float = Form(default=0.0),
        recur_every_seconds: float = Form(default=0.0),
        recur_until: float = Form(default=0.0),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if platform not in PLATFORMS:
            raise HTTPException(status_code=422, detail=f"unknown platform {platform!r}")
        if kind not in ("post", "comment", "reply"):
            raise HTTPException(status_code=422, detail="kind must be post|comment|reply")
        exact_text, brief_text = _queue_content_fields(
            use_brief=use_brief, text=text, brief=brief,
        )
        submitted_title = title if "title" in await request.form() else None
        try:
            validate_queue_title(platform, kind, submitted_title)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        when = scheduled_at if scheduled_at else time.time() + in_minutes * 60
        store = Store(settings.db_path)
        await store.init()
        ok = await store.update_queue_item(
            item_id, platform=platform, account=account, kind=kind, scheduled_at=when,
            exact_text=exact_text, brief=brief_text, target=target or None,
            title=submitted_title,
            recur_every_seconds=recur_every_seconds or None,
            recur_until=recur_until or None,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="no pending item with that id")
        return {"id": item_id, "updated": True}

    @app.post("/api/queue/cancel")
    async def api_queue_cancel(
        item_id: int = Form(...),
        platform: str = Form(default=""),
        account: str = Form(default=""),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        ok = await store.cancel_queue_item(
            item_id, platform=platform or None, account=account or None
        )
        if not ok:
            raise HTTPException(status_code=404, detail="no pending item with that id")
        return {"id": item_id, "cancelled": True}

    @app.post("/api/account/save")
    async def api_account_save(
        platform: str = Form(...),
        account: str = Form(...),
        username: str = Form(...),
        email: str = Form(default=""),
        password: str = Form(default=""),
        api_token: str = Form(default=""),
        totp_secret: str = Form(default=""),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if platform not in PLATFORMS:
            raise HTTPException(status_code=422, detail=f"unknown platform {platform!r}")
        store = Store(settings.db_path)
        await store.init()
        existing = await store.get_account(platform, account)
        from bot_harness.secrets import encrypt_value

        key = settings.harness_master_key
        # Blank secret fields keep the existing value (write-only on edit).
        await store.upsert_account(
            platform=platform, account=account, username=username,
            email=email or None,
            password_encrypted=encrypt_value(password, key) if password else (
                existing.get("password_encrypted") if existing else None
            ),
            api_token_encrypted=encrypt_value(api_token, key) if api_token else (
                existing.get("api_token_encrypted") if existing else None
            ),
            totp_secret_encrypted=encrypt_value(totp_secret, key) if totp_secret else (
                existing.get("totp_secret_encrypted") if existing else None
            ),
            status=existing["status"] if existing else "active",
        )
        return {"platform": platform, "account": account, "saved": True}

    @app.post("/api/account/delete")
    async def api_account_delete(
        platform: str = Form(...),
        account: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        ok = await store.delete_account(platform, account)
        if not ok:
            raise HTTPException(status_code=404, detail="no such account")
        return {"platform": platform, "account": account, "deleted": True}

    @app.post("/api/account/totp")
    async def api_account_totp(
        platform: str = Form(...),
        account: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        row = await store.get_account(platform, account)
        if not row or not row.get("totp_secret_encrypted"):
            raise HTTPException(status_code=404, detail="no TOTP secret for this account")
        import pyotp

        from bot_harness.secrets import decrypt_value

        secret = decrypt_value(row["totp_secret_encrypted"], settings.harness_master_key)
        totp = pyotp.TOTP(secret)
        return {"code": totp.now(), "remaining_seconds": 30 - (int(time.time()) % 30)}

    @app.post("/api/register")
    async def api_register_start(
        platform: str = Form(...),
        account: str = Form(...),
        username: str = Form(default=""),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        if platform not in PLATFORMS:
            raise HTTPException(status_code=422, detail=f"unknown platform {platform!r}")
        try:
            return await (await account_service()).register(platform, account, username)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/register/status")
    async def api_register_status(
        platform: str = Query(...),
        account: str = Query(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        store = Store(settings.db_path)
        await store.init()
        persisted = await store.get_registration_job(platform, account)
        if persisted is None:
            raise HTTPException(status_code=404, detail="no such registration job")
        return persisted

    @app.post("/api/register/handoff-done")
    async def api_register_handoff(
        platform: str = Form(...),
        account: str = Form(...),
        authorization: str | None = Header(default=None),
        query_token: str | None = Query(default=None, alias="token"),
    ):
        require_token(authorization, query_token)
        service = await account_service()
        row = await service.store.get_account(platform, account)
        jobs = await service.jobs.list_for_account(row["id"]) if row else []
        job = next((job for job in jobs if job["kind"] == "registration"), None)
        if not job or not await service.jobs.handoff(job["id"]):
            raise HTTPException(status_code=404, detail="no awaiting job for this account")
        return {"platform": platform, "account": account, "resumed": True}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request=request, name="accounts.html",
                                          context={"account_id": None, "platforms": PLATFORMS,
                                                   "asset_versions": asset_versions})

    @app.get("/accounts/{account_id}", response_class=HTMLResponse)
    async def account_page(request: Request, account_id: int):
        return templates.TemplateResponse(request=request, name="accounts.html",
                                          context={"account_id": account_id, "platforms": PLATFORMS,
                                                   "asset_versions": asset_versions})

    return app


def _mask_accounts(rows: list[dict]) -> list[dict]:
    """Strip ciphertext from registry rows before they reach the UI."""
    safe = []
    for row in rows:
        safe.append({
            "platform": row["platform"], "account": row["account"],
            "username": row["username"], "email": row.get("email"),
            "status": row["status"],
            "has_password": bool(row.get("password_encrypted")),
            "has_api_token": bool(row.get("api_token_encrypted")),
            "has_totp": bool(row.get("totp_secret_encrypted")),
        })
    return safe


def _metrics_line(a: dict) -> str:
    metrics = a.get("metrics") or {}
    if not metrics:
        return "no metrics"
    return ", ".join(f"{k}: {v}" for k, v in metrics.items())


def _queue_actions(q: dict) -> str:
    if q.get("status") != "pending":
        return ""
    qid = html.escape(str(q["id"]), quote=True)
    return (
        f"<button type='button' class='bh-edit-queue' data-id='{qid}'>edit</button> "
        "<button type='button' class='bh-control' data-action='/api/queue/cancel'"
        f" data-form=\"item_id={qid}\">cancel</button>"
    )


def _controls_note(d: dict) -> str:
    if not d.get("controls_enabled"):
        return "Controls are disabled: DASHBOARD_TOKEN is not set on the server."
    return (
        "Enter your dashboard token to enable controls (kept in this tab only). "
        "They only set flag files - they never drive the browser."
    )


def _render(d: dict) -> str:
    def esc(v) -> str:  # noqa: ANN001
        return html.escape(str(v), quote=True)

    rows = "".join(
        f"<tr><td>{esc(e.get('ts'))}</td><td>{esc(e.get('platform'))}</td>"
        f"<td>{esc(e.get('action'))}</td>"
        f"<td class=\"{'ok' if e.get('allowed') else 'bad'}\">"
        f"{'allowed' if e.get('allowed') else 'blocked'}</td>"
        f"<td>{esc(e.get('reason'))}</td><td>{esc(e.get('dry_run'))}</td></tr>"
        for e in d.get("recent_audit", [])
    ) or "<tr><td colspan='6'>No audit entries yet.</td></tr>"

    cards = "".join(
        f"<div class='card'><h3>{esc(p['name'])}</h3>"
        f"<p>enabled: <b>{p['enabled']}</b> - dry-run: <b>{p['dry_run']}</b></p>"
        f"<p>hourly limit: {p['actions_per_hour_limit']} "
        f"(used last hour: {d.get('hourly_usage', {}).get(p['name'], 0)})</p>"
        f"<p>posts/day: {p['posts_per_day']} - comments/day: {p['comments_per_day']}</p>"
        f"<p>posting hours: {p['posting_hours'][0]}:00-{p['posting_hours'][1]}:00</p></div>"
        for p in d.get("platforms", [])
    )

    behaviors = "".join(
        f"<tr><td>{esc(b['name'])}</td><td>{esc(b['platform'])}</td>"
        f"<td>{esc(b.get('target') or '')}</td>"
        f"<td>{esc(b['interval_minutes'])}m</td>"
        f"<td>{'on' if b['enabled'] else 'off'}</td>"
        f"<td>{'dry-run' if b['dry_run'] else 'live'}</td>"
        f"<td>{_fmt_ts(b.get('next_run_at'))}</td>"
        "<td>"
        f"<button type='button' class='bh-control' data-action='/api/behavior'"
        f" data-form=\"name={esc(b['name'])}&enabled={'false' if b['enabled'] else 'true'}\">"
        f"{'disable' if b['enabled'] else 'enable'}</button> "
        f"<button type='button' class='bh-edit-behavior' data-name='{esc(b['name'])}'>edit</button>"
        f" <button type='button' class='bh-delete-behavior' data-name='{esc(b['name'])}'>delete</button>"
        "</td></tr>"
        for b in d.get("behaviors", [])
    ) or "<tr><td colspan='8'>No behaviors defined.</td></tr>"

    queue = "".join(
        f"<tr><td>{esc(q['id'])}</td><td>{esc(q['platform'])}</td><td>{esc(q['kind'])}</td>"
        f"<td>{_fmt_ts(q.get('scheduled_at'))}</td><td>{esc(q['status'])}</td>"
        f"<td>{esc((q.get('exact_text') or q.get('brief') or '')[:60])}"
        f"{' (recurring)' if q.get('recur_every_seconds') else ''}</td>"
        f"<td>{esc(q.get('last_error') or '')}</td>"
        f"<td>{_queue_actions(q)}</td></tr>"
        for q in d.get("queue", [])
    ) or "<tr><td colspan='8'>Queue is empty.</td></tr>"

    accounts = "".join(
        f"<div class='card'><h3>{esc(a['platform'])}</h3>"
        f"<p>username: <b>{esc(a.get('username') or '-')}</b></p>"
        f"<p>{esc(_metrics_line(a))}</p>"
        f"<p>source: {esc(a.get('source'))} - fetched: {_fmt_ts(a.get('fetched_at'))}</p>"
        f"<p class='bad'>{esc(a.get('error') or '')}</p></div>"
        for a in d.get("accounts", [])
    ) or "<p>No account status yet.</p>"

    registration_rows = "".join(
        f"<tr><td>{esc(j['platform'])}</td><td>{esc(j['account'])}</td>"
        f"<td>{esc(j['username'])}</td><td>{esc(j['email'])}</td>"
        f"<td>{esc(j['status'])}</td><td>{esc(j.get('error') or '')}</td>"
        f"<td>{_fmt_ts(j.get('updated_at'))}</td></tr>"
        for j in d.get("registration_jobs", [])
    ) or "<tr><td colspan='7'>No registration jobs yet.</td></tr>"

    registry_rows = "".join(
        f"<tr><td>{esc(a['platform'])}</td><td>{esc(a['account'])}</td>"
        f"<td>{esc(a['username'])}</td><td>{esc(a.get('email') or '-')}</td>"
        f"<td class=\"{'bad' if a['status'] == 'needs_relogin' else ''}\">{esc(a['status'])}</td>"
        f"<td>{'yes' if a.get('has_password') else '-'}/{ 'yes' if a.get('has_api_token') else '-'}/"
        f"{'yes' if a.get('has_totp') else '-'}</td>"
        "<td>"
        f"<button type='button' class='bh-edit-account' data-platform='{esc(a['platform'])}'"
        f" data-account='{esc(a['account'])}'>edit</button> "
        f"<button type='button' class='bh-delete-account' data-platform='{esc(a['platform'])}'"
        f" data-account='{esc(a['account'])}'>delete</button>"
        "</td></tr>"
        for a in d.get("registry", [])
    ) or "<tr><td colspan='7'>No accounts registered yet.</td></tr>"

    kill = "ENGAGED" if d.get("kill_switch") else "off"
    paused = "PAUSED" if d.get("paused") else "running"
    ai_line = (
        f"AI: {esc(d.get('ai_base_url'))} - planner: {esc(d.get('planner_model'))}"
        f" - grounding: {esc(d.get('grounding_model'))}"
    )
    dry_default = esc(d.get("dry_run_default"))
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        # No <meta refresh>: it reloads unconditionally and wipes open
        # modals / in-progress typing. The JS timer below skips the reload
        # while a modal is open or a form field has focus.
        "<title>Bot Harness Dashboard</title>",
        "<style>",
        "body { font-family: system-ui, sans-serif; margin: 2rem auto; "
        "max-width: 1100px; padding: 0 1rem; }",
        ".cards { display: grid; grid-template-columns: repeat(auto-fill, "
        "minmax(220px, 1fr)); gap: 1rem; }",
        ".card { border: 1px solid #ccc; border-radius: 8px; padding: 1rem; }",
        "table { border-collapse: collapse; width: 100%; margin-top: .5rem; }",
        "th, td { border-bottom: 1px solid #ddd; padding: .4rem .6rem; "
        "text-align: left; font-size: .9rem; }",
        ".ok { color: green; } .bad { color: red; }",
        ".badge { display: inline-block; padding: .2rem .6rem; border-radius: 999px; "
        "background: #eee; margin-right: .5rem; }",
        "form { display: inline; } button { padding: .4rem .8rem; cursor: pointer; }",
        ".modal-overlay { display: none; position: fixed; inset: 0; "
        "background: rgba(0,0,0,.5); z-index: 10; align-items: flex-start; "
        "justify-content: center; padding-top: 4rem; }",
        ".modal-overlay.open { display: flex; }",
        ".modal { background: #fff; border-radius: 8px; padding: 1.5rem; "
        "max-width: 560px; width: 92%; box-shadow: 0 8px 30px rgba(0,0,0,.3); }",
        ".modal h2 { margin-top: 0; } .modal label { display: block; "
        "margin: .6rem 0; font-size: .9rem; }",
        ".modal input, .modal select, .modal textarea { width: 100%; "
        "box-sizing: border-box; padding: .4rem; margin-top: .2rem; }",
        ".modal .row { display: flex; gap: 1rem; } .modal .row > * { flex: 1; }",
        ".modal .error { color: red; min-height: 1.2em; font-size: .9rem; }",
        "</style></head><body>",
        "<h1>Bot Harness Dashboard</h1>",
        f'<p><span class="badge">kill switch: <b>{kill}</b></span> '
        f'<span class="badge">scheduler: <b>{paused}</b></span> '
        f'<span class="badge">dry-run default: <b>{dry_default}</b></span> '
        f'<span class="badge">{ai_line}</span></p>',
        f'<p id="controls-note">{esc(_controls_note(d))}</p>',
        '<label>Dashboard token <input id="token" type="password" '
        'autocomplete="off" placeholder="DASHBOARD_TOKEN"></label>',
        '<button type="button" onclick="saveToken()">Save token</button>',
        '<span id="token-status"></span>',
        '<div id="controls">',
        '<button type="button" data-action="/api/pause">Pause scheduler</button>',
        '<button type="button" data-action="/api/resume">Resume scheduler</button>',
        '<button type="button" data-action="/api/dry-run" data-value="true">'
        "Force dry-run ON</button>",
        '<button type="button" data-action="/api/dry-run" data-value="false">'
        "Force dry-run OFF</button>",
        '<button type="button" data-action="/api/kill" '
        'data-confirm="Engage kill switch?">Kill switch</button>',
        "</div>",
        "<script>",
        "const tokenInput = document.getElementById('token');",
        "const statusEl = document.getElementById('token-status');",
        "function saveToken() {",
        "  const t = tokenInput.value.trim();",
        "  if (t) { sessionStorage.setItem('bh_token', t);",
        "    statusEl.textContent = ' token saved for this tab'; }",
        "}",
        "if (sessionStorage.getItem('bh_token')) {",
        "  statusEl.textContent = ' token loaded from this tab'; }",
        "async function postForm(action, body) {",
        "  const t = sessionStorage.getItem('bh_token') || '';",
        "  if (!t) return { ok: false, status: 0, text: 'enter and save a token first' };",
        "  const resp = await fetch(action, { method: 'POST',",
        "    headers: { 'Authorization': 'Bearer ' + t }, body });",
        "  return { ok: resp.ok, status: resp.status, text: await resp.text() };",
        "}",
        "document.querySelectorAll('.bh-control').forEach(btn =>",
        "  btn.addEventListener('click', async () => {",
        "  if (btn.dataset.confirm && !confirm(btn.dataset.confirm)) return;",
        "  const body = new URLSearchParams(btn.dataset.form || '');",
        "  if (btn.dataset.value) body.set('value', btn.dataset.value);",
        "  const r = await postForm(btn.dataset.action, body);",
        "  statusEl.textContent = ' -> ' + r.status + ' ' + r.text;",
        "  if (r.ok) setTimeout(() => location.reload(), 800);",
        "}));",
        "function openModal(id) { document.getElementById(id).classList.add('open'); }",
        "function closeModal(id) { document.getElementById(id).classList.remove('open'); }",
        "// Auto-refresh every 30s, but never while a modal is open or the user",
        "// is typing in a form field (that would wipe their input).",
        "setInterval(() => {",
        "  const modalOpen = document.querySelector('.modal-overlay.open');",
        "  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);",
        "  if (!modalOpen && !typing) location.reload();",
        "}, 30000);",
        "document.querySelectorAll('.modal-overlay').forEach(ov =>",
        "  ov.addEventListener('click', e => { if (e.target === ov) ov.classList.remove('open'); }));",
        "</script>",
        f"<h2>Platforms</h2><div class='cards'>{cards}</div>",
        "<h2>Accounts <button type='button' id='add-account-btn'>+ Add existing account</button>"
        " <button type='button' id='create-account-btn'>+ Create new account</button></h2><table>"
        "<tr><th>Platform</th><th>Account</th><th>Username</th><th>Email</th>"
        "<th>Status</th><th>Password/Token/TOTP</th><th></th></tr>"
        f"{registry_rows}</table>",
        "<h2>Registration jobs</h2><table>"
        "<tr><th>Platform</th><th>Account</th><th>Username</th><th>Email</th>"
        "<th>Status</th><th>Error</th><th>Updated</th></tr>"
        f"{registration_rows}</table>",
        "<h2>Account status</h2><div class='cards'>"
        f"{accounts}</div>",
        "<h2>Behaviors <button type='button' id='add-behavior-btn'>+ Add behavior</button></h2><table>"
        "<tr><th>Name</th><th>Platform</th><th>Destination</th><th>Interval</th><th>Enabled</th>"
        "<th>Mode</th><th>Next run</th><th></th></tr>"
        f"{behaviors}</table>",
        "<h2>Queue <button type='button' id='add-queue-btn'>+ Add queue item</button></h2><table>"
        "<tr><th>Id</th><th>Platform</th><th>Kind</th><th>Scheduled</th>"
        "<th>Status</th><th>Content</th><th>Error</th><th></th></tr>"
        f"{queue}</table>",
        "<h2>Scheduler</h2><table>"
        "<tr><th>Platform</th><th>Next run< (paused while a modal is open or "
        "you're typing). C{sched}</table>",
        "<h2>Recent audit decisions</h2><table>",
        "<tr><th>Time</th><th>Platform</th><th>Action</th><th>Decision</th>"
        "<th>Reason</th><th>Dry-run</th></tr>",
        rows,
        "</table>",
        "<p><small>Auto-refreshes every 30s. Read-only views; "
        "controls are token-gated.</small></p>",
        _behavior_modal(d),
        _queue_modal(d),
        _account_modal(d),
        _register_modal(),
        "</body></html>",
    ]
    return "\n".join(parts)


def _platform_options(selected: str = "") -> str:
    return "".join(
        f"<option value='{p}'{' selected' if p == selected else ''}>{p}</option>"
        for p in PLATFORMS
    )


def _behavior_modal(d: dict) -> str:
    """Behavior add/edit modal. Data is embedded as JSON for edit prefill."""
    behaviors = {b["name"]: b for b in d.get("behaviors", [])}
    return (
        "<div class='modal-overlay' id='behavior-modal'><div class='modal'>"
        "<h2 id='behavior-title'>Add behavior</h2>"
        "<form id='behavior-form'>"
        "<label>Name <input name='name' required></label>"
        "<label>Platform <select name='platform'>" + _platform_options() + "</select></label>"
        "<label>Account <input name='account' value='default'></label>"
        "<label>Reddit destination (u/username or r/subreddit) "
        "<input name='target' placeholder='u/gobblesprang'></label>"
        "<label>Prompt / persona <textarea name='prompt' rows='4' required></textarea></label>"
        "<label>Start URLs (comma-separated) <input name='start_urls'></label>"
        "<div class='row'><label>Interval "
        "<input name='interval_minutes' type='number' step='any' min='1' value='240'></label>"
        "<label><input type='checkbox' name='enabled'> Enabled</label>"
        "<label><input type='checkbox' name='dry_run' checked> Dry-run</label></div>"
        "<p class='error' id='behavior-error'></p>"
        "<button type='submit'>Save behavior</button> "
        "<button type='button' onclick=\"closeModal('behavior-modal')\">Cancel</button>"
        "</form></div></div>"
        "<script>"
        "const BEHAVIORS = " + json.dumps(behaviors) + ";"
        "function openBehavior(name) {"
        "  const f = document.getElementById('behavior-form');"
        "  f.reset();"
        "  const destinationInput = f.elements.namedItem('target');"
        "  if (name && BEHAVIORS[name]) {"
        "    const b = BEHAVIORS[name];"
        "    document.getElementById('behavior-title').textContent = 'Edit behavior';"
        "    f.name.value = b.name; f.name.disabled = true;"
        "    f.platform.value = b.platform; f.account.value = b.account || 'default';"
        "    destinationInput.value = b.target || '';"
        "    f.prompt.value = b.prompt; f.start_urls.value = (b.start_urls || '').replace(/,/g, ', ');"
        "    f.interval_minutes.value = b.interval_minutes;"
        "    f.enabled.checked = !!b.enabled; f.dry_run.checked = !!b.dry_run;"
        "  } else {"
        "    document.getElementById('behavior-title').textContent = 'Add behavior';"
        "    f.name.disabled = false; f.dry_run.checked = true;"
        "  }"
        "  const updateDestinationFields = () => {"
        "    const reddit = f.platform.value === 'reddit';"
        "    destinationInput.parentElement.hidden = !reddit; destinationInput.required = reddit;"
        "    f.start_urls.parentElement.hidden = reddit; f.start_urls.disabled = reddit;"
        "    if (reddit) f.start_urls.value = ''; else destinationInput.value = '';"
        "  };"
        "  f.platform.onchange = updateDestinationFields;"
        "  updateDestinationFields();"
        "  openModal('behavior-modal');"
        "}"
        "document.querySelectorAll('.bh-edit-behavior').forEach(b =>"
        "  b.addEventListener('click', () => openBehavior(b.dataset.name)));"
        "document.getElementById('add-behavior-btn').addEventListener('click', () => openBehavior());"
        "document.querySelectorAll('.bh-delete-behavior').forEach(b =>"
        "  b.addEventListener('click', async () => {"
        "    if (!confirm('Delete behavior ' + b.dataset.name + '?')) return;"
        "    const r = await postForm('/api/behavior/delete', new URLSearchParams({ name: b.dataset.name }));"
        "    statusEl.textContent = ' -> ' + r.status + ' ' + r.text;"
        "    if (r.ok) setTimeout(() => location.reload(), 800);"
        "  }));"
        "document.getElementById('behavior-form').addEventListener('submit', async e => {"
        "  e.preventDefault(); const f = e.target; const err = document.getElementById('behavior-error');"
        "  const body = new URLSearchParams({"
        "    name: f.name.value, platform: f.platform.value, account: f.account.value,"
        "    target: f.elements.namedItem('target').value,"
        "    prompt: f.prompt.value, start_urls: f.start_urls.value,"
        "    interval_minutes: f.interval_minutes.value,"
        "    enabled: String(f.enabled.checked), dry_run: String(f.dry_run.checked) });"
        "  const r = await postForm('/api/behavior/save', body);"
        "  if (r.ok) { closeModal('behavior-modal'); setTimeout(() => location.reload(), 400); }"
        "  else err.textContent = r.status + ' ' + r.text;"
        "});"
        "</script>"
    )


def _queue_modal(d: dict) -> str:
    """Queue add/edit modal. Data is embedded as JSON for edit prefill."""
    queue = {str(q["id"]): q for q in d.get("queue", [])}
    return (
        "<div class='modal-overlay' id='queue-modal'><div class='modal'>"
        "<h2 id='queue-title'>Add queue item</h2>"
        "<form id='queue-form'>"
        "<input type='hidden' name='item_id'>"
        "<label>Platform <select name='platform'>" + _platform_options() + "</select></label>"
        "<div class='row'><label>Kind <select name='kind'>"
        "<option value='post'>post</option><option value='comment'>comment</option>"
        "<option value='reply'>reply</option></select></label>"
        "<label>Target (for comment/reply) <input name='target'></label></div>"
        "<label><input type='checkbox' name='use_brief'> Generate text with AI from a brief"
        " (unchecked = use exact text)</label>"
        "<label id='content-label'><span>Exact text</span> "
        "<textarea name='content' rows='4' required></textarea></label>"
        "<div class='row'><label>Schedule: in "
        "<input name='in_amount' type='number' min='0' value='0'></label>"
        "<label><select name='in_unit'><option value='60'>minutes</option>"
        "<option value='3600'>hours</option><option value='86400'>days</option></select></label></div>"
        "<label>...or at exact time <input name='scheduled_at' type='datetime-local'></label>"
        "<div class='row'><label>Recur every "
        "<input name='recur_amount' type='number' min='0' value='0'></label>"
        "<label><select name='recur_unit'><option value='60'>minutes</option>"
        "<option value='3600'>hours</option><option value='86400'>days</option></select></label></div>"
        "<label>Recur until <input name='recur_until' type='datetime-local'></label>"
        "<p class='error' id='queue-error'></p>"
        "<button type='submit'>Save queue item</button> "
        "<button type='button' onclick=\"closeModal('queue-modal')\">Cancel</button>"
        "</form></div></div>"
        "<script>"
        "const QUEUE = " + json.dumps(queue) + ";"
        "function openQueue(id) {"
        "  const f = document.getElementById('queue-form'); f.reset();"
        "  if (id && QUEUE[String(id)]) {"
        "    const q = QUEUE[String(id)];"
        "    document.getElementById('queue-title').textContent = 'Edit queue item';"
        "    f.item_id.value = q.id; f.platform.value = q.platform; f.kind.value = q.kind;"
        "    f.target.value = q.target || '';"
        "    if (q.brief) { f.use_brief.checked = true; f.content.value = q.brief; }"
        "    else { f.use_brief.checked = false; f.content.value = q.exact_text || ''; }"
        "    const dt = new Date(q.scheduled_at * 1000);"
        "    f.scheduled_at.value = dt.toISOString().slice(0, 16);"
        "    if (q.recur_every_seconds) { f.recur_amount.value = q.recur_every_seconds / 3600; f.recur_unit.value = '3600'; }"
        "    if (q.recur_until) f.recur_until.value = new Date(q.recur_until * 1000).toISOString().slice(0, 16);"
        "  } else {"
        "    document.getElementById('queue-title').textContent = 'Add queue item';"
        "    f.item_id.value = '';"
        "  }"
        "  f.use_brief.onchange = () => {"
        "    document.querySelector('#content-label span').textContent = "
        "      f.use_brief.checked ? 'AI brief' : 'Exact text';"
        "  };"
        "  f.use_brief.onchange();"
        "  openModal('queue-modal');"
        "}"
        "document.querySelectorAll('.bh-edit-queue').forEach(b =>"
        "  b.addEventListener('click', () => openQueue(b.dataset.id)));"
        "document.getElementById('add-queue-btn').addEventListener('click', () => openQueue());"
        "document.getElementById('queue-form').addEventListener('submit', async e => {"
        "  e.preventDefault(); const f = e.target; const err = document.getElementById('queue-error');"
        "  const body = new URLSearchParams({"
        "    platform: f.platform.value, kind: f.kind.value, target: f.target.value,"
        "    text: f.use_brief.checked ? '' : f.content.value,"
        "    brief: f.use_brief.checked ? f.content.value : '',"
        "    use_brief: String(f.use_brief.checked),"
        "    in_minutes: Number(f.in_amount.value) * Number(f.in_unit.value) / 60,"
        "    scheduled_at: f.scheduled_at.value ? new Date(f.scheduled_at.value).getTime() / 1000 : 0,"
        "    recur_every_seconds: Number(f.recur_amount.value) * Number(f.recur_unit.value),"
        "    recur_until: f.recur_until.value ? new Date(f.recur_until.value).getTime() / 1000 : 0 });"
        "  const action = f.item_id.value ? '/api/queue/update' : '/api/queue';"
        "  if (f.item_id.value) body.set('item_id', f.item_id.value);"
        "  const r = await postForm(action, body);"
        "  if (r.ok) { closeModal('queue-modal'); setTimeout(() => location.reload(), 400); }"
        "  else err.textContent = r.status + ' ' + r.text;"
        "});"
        "</script>"
    )


def _account_modal(d: dict) -> str:
    """Account add/edit modal. Secrets are write-only (blank = keep existing)."""
    registry = {f"{a['platform']}/{a['account']}": a for a in d.get("registry", [])}
    return (
        "<div class='modal-overlay' id='account-modal'><div class='modal'>"
        "<h2 id='account-title'>Add account</h2>"
        "<form id='account-form'>"
        "<label>Platform <select name='platform'>" + _platform_options() + "</select></label>"
        "<label>Account slug <input name='account' required></label>"
        "<label>Username <input name='username' required></label>"
        "<label>Email <input name='email'></label>"
        "<label>Password (leave blank to keep) <input name='password' type='password'></label>"
        "<label>API token (leave blank to keep) <input name='api_token' type='password'></label>"
        "<label>TOTP secret (leave blank to keep) <input name='totp_secret' type='password'></label>"
        "<p class='error' id='account-error'></p>"
        "<button type='submit'>Save account</button> "
        "<button type='button' onclick=\"closeModal('account-modal')\">Cancel</button>"
        "</form></div></div>"
        "<script>"
        "const REGISTRY = " + json.dumps(registry) + ";"
        "function openAccount(platform, account) {"
        "  const f = document.getElementById('account-form'); f.reset();"
        "  if (platform && account && REGISTRY[platform + '/' + account]) {"
        "    const a = REGISTRY[platform + '/' + account];"
        "    document.getElementById('account-title').textContent = 'Edit account';"
        "    f.platform.value = a.platform; f.account.value = a.account;"
        "    f.username.value = a.username || ''; f.email.value = a.email || '';"
        "  } else {"
        "    document.getElementById('account-title').textContent = 'Add account';"
        "  }"
        "  openModal('account-modal');"
        "}"
        "document.querySelectorAll('.bh-edit-account').forEach(b =>"
        "  b.addEventListener('click', () => openAccount(b.dataset.platform, b.dataset.account)));"
        "document.getElementById('add-account-btn').addEventListener('click', () => openAccount());"
        "document.querySelectorAll('.bh-delete-account').forEach(b =>"
        "  b.addEventListener('click', async () => {"
        "    if (!confirm('Delete account ' + b.dataset.platform + '/' + b.dataset.account + '?')) return;"
        "    const r = await postForm('/api/account/delete', new URLSearchParams({ platform: b.dataset.platform, account: b.dataset.account }));"
        "    statusEl.textContent = ' -> ' + r.status + ' ' + r.text;"
        "    if (r.ok) setTimeout(() => location.reload(), 800);"
        "  }));"
        "document.getElementById('account-form').addEventListener('submit', async e => {"
        "  e.preventDefault(); const f = e.target; const err = document.getElementById('account-error');"
        "  const body = new URLSearchParams({"
        "    platform: f.platform.value, account: f.account.value, username: f.username.value,"
        "    email: f.email.value, password: f.password.value,"
        "    api_token: f.api_token.value, totp_secret: f.totp_secret.value });"
        "  const r = await postForm('/api/account/save', body);"
        "  if (r.ok) { closeModal('account-modal'); setTimeout(() => location.reload(), 400); }"
        "  else err.textContent = r.status + ' ' + r.text;"
        "});"
        "</script>"
    )


def _register_modal() -> str:
    """Registration wizard modal: start a job, poll status, signal handoff."""
    return (
        "<div class='modal-overlay' id='register-modal'><div class='modal'>"
        "<h2>Create new account</h2>"
        "<form id='register-form'>"
        "<label>Platform <select name='platform'>" + _platform_options() + "</select></label>"
        "<label>Account slug <input name='account' required></label>"
        "<label>Username (optional, auto-generated if blank) <input name='username'></label>"
        "<p class='error' id='register-error'></p>"
        "<button type='submit'>Start registration</button> "
        "<button type='button' onclick=\"closeModal('register-modal')\">Cancel</button>"
        "</form>"
        "<div id='register-status' style='margin-top:1rem'></div>"
        "<button type='button' id='handoff-done-btn' style='display:none'>"
        "I've completed the verification step</button>"
        "</div></div>"
        "<script>"
        "let regPoll = null;"
        "document.getElementById('create-account-btn').addEventListener('click', () => openModal('register-modal'));"
        "document.getElementById('register-form').addEventListener('submit', async e => {"
        "  e.preventDefault(); const f = e.target; const err = document.getElementById('register-error');"
        "  const body = new URLSearchParams({ platform: f.platform.value, account: f.account.value, username: f.username.value });"
        "  const r = await postForm('/api/register', body);"
        "  if (!r.ok) { err.textContent = r.status + ' ' + r.text; return; }"
        "  const job = JSON.parse(r.text);"
        "  document.getElementById('register-status').textContent = "
        "    'Started: ' + job.platform + '/' + job.account + ' as ' + job.username + ' (' + job.email + ')';"
        "  pollRegistration(job.platform, job.account);"
        "});"
        "async function pollRegistration(platform, account) {"
        "  clearInterval(regPoll);"
        "  regPoll = setInterval(async () => {"
        "    const t = sessionStorage.getItem('bh_token') || '';"
        "    const resp = await fetch('/api/register/status?platform=' + encodeURIComponent(platform)"
        "      + '&account=' + encodeURIComponent(account), { headers: { 'Authorization': 'Bearer ' + t } });"
        "    if (!resp.ok) return;"
        "    const job = await resp.json();"
        "    document.getElementById('register-status').textContent = "
        "      'Status: ' + job.status + (job.error ? ' - ' + job.error : '');"
        "    document.getElementById('handoff-done-btn').style.display = "
        "      job.status === 'awaiting_handoff' ? '' : 'none';"
        "    if (['done', 'failed'].includes(job.status)) { clearInterval(regPoll); }"
        "  }, 3000);"
        "}"
        "document.getElementById('handoff-done-btn').addEventListener('click', async () => {"
        "  const f = document.getElementById('register-form');"
        "  const r = await postForm('/api/register/handoff-done', new URLSearchParams({ platform: f.platform.value, account: f.account.value }));"
        "  statusEl.textContent = ' -> ' + r.status + ' ' + r.text;"
        "});"
        "</script>"
    )


def run_dashboard() -> None:
    """Entry point: `bot-harness dashboard`."""
    import uvicorn

    settings = Settings()
    if not settings.dashboard_token:
        log.warning("DASHBOARD_TOKEN is unset - control endpoints are disabled")
    uvicorn.run(
        create_app(settings),
        host=settings.dashboard_host,
        port=settings.dashboard_port,
        log_level="info",
    )
