import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from bot_harness.config import PlatformPolicy, Settings
from bot_harness.dashboard.app import create_app
from bot_harness.guardrails.policy import Guardrails


@pytest.fixture()
def settings(tmp_path):
    return Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
        dashboard_token="secret-token",
    )


@pytest.fixture()
def client(settings):
    return TestClient(create_app(settings))


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_status_is_read_only_and_reports_state(client, settings):
    settings.audit_log_path.write_text(
        json.dumps({"ts": "2026-12-20T10:00:00", "platform": "reddit", "action": "scroll",
                    "allowed": True, "reason": "ok", "dry_run": True}) + "\n"
    )
    resp = client.get("/api/status", headers={"Authorization": "Bearer secret-token"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["kill_switch"] is False and data["paused"] is False
    assert len(data["recent_audit"]) == 1
    assert {p["name"] for p in data["platforms"]} == {
        "bluesky", "mastodon", "reddit", "instagram", "tiktok"
    }


def test_controls_require_token(client, settings):
    assert client.post("/api/pause").status_code == 401
    assert not settings.paused_file.exists()


def test_pause_resume_with_bearer_token(client, settings):
    headers = {"Authorization": "Bearer secret-token"}
    assert client.post("/api/pause", headers=headers).json() == {"paused": True}
    assert settings.paused_file.exists()
    assert client.get("/api/status", headers=headers).json()["paused"] is True
    assert client.post("/api/resume", headers=headers).json() == {"paused": False}
    assert not settings.paused_file.exists()


def test_wrong_token_rejected(client, settings):
    resp = client.post("/api/kill", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401
    assert not settings.kill_switch_file.exists()


def test_query_token_accepted(client, settings):
    # The UI's fetch uses a Bearer header; ?token= is the curl-friendly path.
    assert client.post("/api/pause?token=secret-token").json() == {"paused": True}
    assert settings.paused_file.exists()
    assert client.post("/api/resume?token=wrong").status_code == 401


def test_kill_and_dry_run_override(client, settings):
    headers = {"Authorization": "Bearer secret-token"}
    assert client.post("/api/kill", headers=headers).json() == {"kill_switch": True}
    assert settings.kill_switch_file.exists()

    resp = client.post("/api/dry-run", data={"value": "false"}, headers=headers)
    assert resp.json() == {"dry_run": False}
    assert settings.dry_run_override_file.read_text() == "false"

    # The override must actually flip Guardrails.dry_run.
    g = Guardrails(
        settings=settings, policy=PlatformPolicy(dry_run=True), platform="reddit", account="x"
    )
    assert g.dry_run is False


def test_controls_disabled_without_token(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
        dashboard_token="",
    )
    resp = TestClient(create_app(settings)).post("/api/pause")
    assert resp.status_code == 403
    assert not settings.paused_file.exists()


def test_index_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Bot Harness Dashboard" in resp.text and "Accounts" in resp.text
    assert "secret-token" not in resp.text


@pytest.mark.parametrize("path", ["/", "/accounts/1"])
def test_dashboard_assets_are_versioned_by_content(client, path):
    response = client.get(path, headers={"Authorization": "Bearer secret-token"})
    assert response.status_code == 200
    urls = re.findall(r'(?:src|href)="(/static/accounts\.(?:js|css)\?v=[0-9a-f]+)"',
                      response.text)
    assert len(urls) == 2
    for url in urls:
        asset = client.get(url)
        assert asset.status_code == 200
        assert url.split("?v=")[1] == hashlib.sha256(asset.content).hexdigest()[:12]


def test_private_reads_require_authentication(client):
    for path in ("/api/status", "/api/accounts", "/api/accounts/1", "/accounts/1",
                 "/api/register/status?platform=reddit&account=x"):
        assert client.get(path).status_code == 401
    bootstrap = client.get("/api/session")
    assert bootstrap.status_code == 200 and bootstrap.json() == {"csrf": ""}
    assert bootstrap.headers["cache-control"] == "no-store"


def test_cookie_session_csrf_and_logout(client):
    login = client.post("/api/login", data={"token": "secret-token"})
    assert login.status_code == 200
    assert "HttpOnly" in login.headers["set-cookie"]
    assert "SameSite=strict" in login.headers["set-cookie"]
    assert client.get("/api/accounts").status_code == 200
    assert client.post("/api/pause").status_code == 403
    assert client.post("/api/pause", headers={"Authorization": "Bearer wrong"}).status_code == 403
    headers = {"X-CSRF-Token": login.json()["csrf"]}
    assert client.post("/api/pause", headers=headers).status_code == 200
    assert client.post("/api/logout", headers=headers).status_code == 200
    assert client.get("/api/accounts").status_code == 401


def test_login_rate_limit(client):
    for _ in range(10):
        assert client.post("/api/login", data={"token": "wrong"}).status_code == 401
    assert client.post("/api/login", data={"token": "wrong"}).status_code == 429


def test_account_detail_is_scoped(client):
    headers = {"Authorization": "Bearer secret-token"}
    for account in ("first", "second"):
        assert client.post("/api/account/save", data={
            "platform": "reddit", "account": account, "username": account,
        }, headers=headers).status_code == 200
        assert client.post("/api/queue", data={
            "platform": "reddit", "account": account, "kind": "post", "text": account,
        }, headers=headers).status_code == 200
    accounts = client.get("/api/accounts", headers=headers).json()
    detail = client.get(f"/api/accounts/{accounts[0]['id']}", headers=headers).json()
    assert [item["exact_text"] for item in detail["queue"]] == ["first"]
    assert "password_encrypted" not in json.dumps(detail)
    assert client.get("/api/accounts/999", headers=headers).status_code == 404
