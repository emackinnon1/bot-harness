import pytest
from fastapi.testclient import TestClient

from bot_harness.config import Settings
from bot_harness.dashboard.app import create_app


@pytest.fixture()
def settings(tmp_path):
    return Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
        dashboard_token="secret-token",
        email_mode="plus",
        email_base_address="you@gmail.com",
    )


@pytest.fixture()
def client(settings, monkeypatch):
    # Never launch a real browser from tests: stub the job runner.
    import bot_harness.platforms.registration as reg

    async def _noop_run(self, job):
        job.status = "done"
        return job

    monkeypatch.setattr(reg.RegistrationManager, "run", _noop_run)
    return TestClient(create_app(settings))


AUTH = {"Authorization": "Bearer secret-token"}


def test_register_start_creates_job(client):
    resp = client.post("/api/register", data={
        "platform": "reddit", "account": "gardener",
    }, headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["platform"] == "reddit" and body["account"] == "gardener"
    assert body["email"] == "you+reddit-gardener@gmail.com"
    assert body["username"].startswith("gardener")


def test_register_start_unknown_platform(client):
    assert client.post("/api/register", data={
        "platform": "myspace", "account": "x",
    }, headers=AUTH).status_code == 422


def test_register_requires_token(client):
    assert client.post("/api/register", data={
        "platform": "reddit", "account": "x",
    }).status_code == 401


def test_register_status_and_handoff(client):
    client.post("/api/register", data={"platform": "reddit", "account": "gardener"}, headers=AUTH)
    resp = client.get(
        "/api/register/status?platform=reddit&account=gardener",
        headers=AUTH,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    # Only an awaiting-input job can accept a handoff, not a pending job.
    resp = client.post("/api/register/handoff-done", data={
        "platform": "reddit", "account": "gardener",
    }, headers=AUTH)
    assert resp.status_code == 404
    # Unknown job -> 404.
    assert client.post("/api/register/handoff-done", data={
        "platform": "reddit", "account": "nope",
    }, headers=AUTH).status_code == 404


def test_registration_policy_relaxes_volume_caps(tmp_path):
    from bot_harness.config import PlatformPolicy, RateLimits
    from bot_harness.guardrails.policy import Guardrails
    from bot_harness.platforms.registration import _registration_policy

    policy = _registration_policy(PlatformPolicy(
        enabled=False,
        dry_run=True,
        rate_limits=RateLimits(actions_per_hour=12, posts_per_day=2, comments_per_day=5),
        max_actions_per_session=15,
    ))
    assert policy.enabled and not policy.dry_run
    assert policy.rate_limits.actions_per_hour >= 30
    assert policy.max_actions_per_session >= 30

    guardrails = Guardrails(
        settings=Settings(
            data_dir=tmp_path,
            kill_switch_file=tmp_path / "KILL",
            paused_file=tmp_path / "PAUSED",
            dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
        ),
        policy=policy, platform="reddit", account="gardener",
    )
    for _ in range(12):
        guardrails.record(action="click_ref")
    assert guardrails.check(action="type_ref").allowed


def test_register_modal_rendered(client):
    html = client.get("/").text
    assert "register-modal" in html and "create-account-btn" in html


@pytest.mark.asyncio
async def test_registration_job_store_roundtrip(tmp_path):
    from bot_harness.storage.db import Store

    store = Store(tmp_path / "h.db")
    await store.init()
    await store.upsert_registration_job(
        platform="reddit", account="gardener", username="gardener_reddit",
        email="you+reddit-gardener@gmail.com", status="failed",
        error="browser launch failed", started_at=123.0,
    )
    row = await store.get_registration_job("reddit", "gardener")
    assert row["status"] == "failed"
    assert row["error"] == "browser launch failed"
    jobs = await store.list_registration_jobs()
    assert jobs[0]["account"] == "gardener"


def test_auto_refresh_pauses_while_typing_or_modal_open(client):
    html = client.get("/").text
    # The unconditional meta refresh must be gone (it wiped form input).
    assert 'http-equiv="refresh"' not in html
    script = client.get("/static/accounts.js").text
    assert "if(!$('#editor').open)renderDetail()" in script
    assert "location.reload" not in script
