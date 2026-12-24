import time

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
    )


@pytest.fixture()
def client(settings):
    return TestClient(create_app(settings))


AUTH = {"Authorization": "Bearer secret-token"}


def test_behavior_save_create_and_update(client, settings):
    resp = client.post("/api/behavior/save", data={
        "name": "gardener", "platform": "reddit",
        "prompt": "You are a funny gardening hobbyist.",
        "interval_minutes": 240, "enabled": "false", "dry_run": "true",
    }, headers=AUTH)
    assert resp.status_code == 200 and resp.json()["created"] is True

    # Update: name immutable, everything else changes.
    resp = client.post("/api/behavior/save", data={
        "name": "gardener", "platform": "bluesky", "account": "alt",
        "prompt": "Updated prompt.", "interval_minutes": 60,
        "enabled": "true", "dry_run": "false",
    }, headers=AUTH)
    assert resp.json()["updated"] is True

    behaviors = client.get("/api/status", headers=AUTH).json()["behaviors"]
    assert len(behaviors) == 1
    b = behaviors[0]
    assert b["platform"] == "bluesky" and b["account"] == "alt"
    assert b["interval_minutes"] == 60.0 and b["enabled"] is True and b["dry_run"] is False


def test_behavior_save_validation(client):
    assert client.post("/api/behavior/save", data={
        "name": "x", "platform": "myspace", "prompt": "hi",
    }, headers=AUTH).status_code == 422
    assert client.post("/api/behavior/save", data={
        "name": "x", "platform": "reddit", "prompt": "hi", "interval_minutes": 0,
    }, headers=AUTH).status_code == 422


def test_behavior_delete(client):
    client.post("/api/behavior/save", data={
        "name": "temp", "platform": "reddit", "prompt": "hi",
    }, headers=AUTH)
    assert client.post("/api/behavior/delete", data={"name": "temp"}, headers=AUTH).json() == {
        "name": "temp", "deleted": True
    }
    assert client.get("/api/status", headers=AUTH).json()["behaviors"] == []
    resp = client.post("/api/behavior/delete", data={"name": "temp"}, headers=AUTH)
    assert resp.status_code == 404


def test_behavior_endpoints_require_token(client):
    assert client.post("/api/behavior/save", data={
        "name": "x", "platform": "reddit", "prompt": "hi",
    }).status_code == 401
    assert client.post("/api/behavior/delete", data={"name": "x"}).status_code == 401


def test_queue_add_with_recurrence(client):
    resp = client.post("/api/queue", data={
        "platform": "bluesky", "kind": "post", "text": "daily hello",
        "in_minutes": 0, "recur_every_seconds": 86400, "recur_until": time.time() + 7 * 86400,
    }, headers=AUTH)
    assert resp.status_code == 200
    item = client.get("/api/status", headers=AUTH).json()["queue"][0]
    assert item["recur_every_seconds"] == 86400.0
    assert item["recur_until"] is not None


def test_queue_update_pending_only(client):
    item_id = client.post("/api/queue", data={
        "platform": "reddit", "kind": "post", "text": "original",
    }, headers=AUTH).json()["id"]
    resp = client.post("/api/queue/update", data={
        "item_id": item_id, "platform": "reddit", "kind": "comment",
        "text": "edited", "in_minutes": 30,
    }, headers=AUTH)
    assert resp.json() == {"id": item_id, "updated": True}
    item = client.get("/api/status", headers=AUTH).json()["queue"][0]
    assert item["kind"] == "comment" and item["exact_text"] == "edited"
    # Cancel it, then update must fail (no longer pending).
    client.post("/api/queue/cancel", data={"item_id": item_id}, headers=AUTH)
    resp = client.post("/api/queue/update", data={
        "item_id": item_id, "platform": "reddit", "kind": "post", "text": "too late",
    }, headers=AUTH)
    assert resp.status_code == 404

def test_queue_mutations_are_scoped_to_account(client):
    headers = AUTH
    for slug in ("first", "second"):
        client.post("/api/account/save", data={
            "platform": "reddit", "account": slug, "username": slug,
        }, headers=headers)
    item_id = client.post("/api/queue", data={
        "platform": "reddit", "account": "first", "kind": "post", "text": "private",
    }, headers=headers).json()["id"]
    response = client.post("/api/queue/update", data={
        "item_id": item_id, "platform": "reddit", "account": "second", "kind": "post",
        "text": "cross-account edit",
    }, headers=headers)
    assert response.status_code == 404
    response = client.post("/api/queue/cancel", data={
        "item_id": item_id, "platform": "reddit", "account": "second",
    }, headers=headers)
    assert response.status_code == 404
    item = client.get("/api/status", headers=headers).json()["queue"][0]
    assert item["exact_text"] == "private" and item["status"] == "pending"


def test_queue_update_validation(client):
    item_id = client.post("/api/queue", data={
        "platform": "reddit", "kind": "post", "text": "x",
    }, headers=AUTH).json()["id"]
    assert client.post("/api/queue/update", data={
        "item_id": item_id, "platform": "myspace", "kind": "post", "text": "y",
    }, headers=AUTH).status_code == 422


@pytest.mark.asyncio
async def test_store_update_and_delete_behavior(tmp_path):
    from bot_harness.storage.db import Store

    store = Store(tmp_path / "h.db")
    await store.init()
    await store.upsert_behavior(
        name="b1", platform="reddit", account="default", prompt="old", interval_minutes=240,
    )
    assert await store.update_behavior(
        name="b1", platform="bluesky", account="default", prompt="new", interval_minutes=60,
    ) is True
    assert (await store.list_behaviors())[0]["prompt"] == "new"
    assert await store.delete_behavior("b1") is True
    assert await store.list_behaviors() == []
