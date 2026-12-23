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
    # The stubbed runner completes immediately; any terminal state is fine.
    assert resp.json()["status"] in ("pending", "running", "done")
    # Handoff signal works for a known job.
    resp = client.post("/api/register/handoff-done", data={
        "platform": "reddit", "account": "gardener",
    }, headers=AUTH)
    assert resp.status_code == 200
    # Unknown job -> 404.
    assert client.post("/api/register/handoff-done", data={
        "platform": "reddit", "account": "nope",
    }, headers=AUTH).status_code == 404


def test_register_modal_rendered(client):
    html = client.get("/").text
    assert "register-modal" in html and "create-account-btn" in html
