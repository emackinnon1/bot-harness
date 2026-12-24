import pytest
from fastapi.testclient import TestClient

from bot_harness.config import Settings
from bot_harness.dashboard.app import create_app
from bot_harness.email.imap_client import extract_code, load_patterns
from bot_harness.email.provisioning import provision_email
from bot_harness.secrets import (
    SecretsError,
    decrypt_value,
    encrypt_value,
    generate_master_key,
)
from bot_harness.storage.db import Store


@pytest.mark.asyncio
async def test_account_details_redact_secret_errors(client, settings):
    secret = "never-expose-me"
    client.post("/api/account/save", data={"platform": "reddit", "account": "private",
                "username": "user", "password": secret}, headers=AUTH)
    store = Store(settings.db_path)
    await store.upsert_account_status(platform="reddit", account="private", username="user",
                                      metrics={}, source="browser", error=f"Failure: {secret}")
    account = await store.get_account("reddit", "private")
    response = client.get(f"/api/accounts/{account['id']}", headers=AUTH)
    assert response.status_code == 200
    assert secret not in response.text and "[redacted]" in response.text


@pytest.fixture()
def key():
    return generate_master_key()


def test_encrypt_decrypt_roundtrip(key):
    cipher = encrypt_value("hunter2", key)
    assert cipher != "hunter2"
    assert decrypt_value(cipher, key) == "hunter2"


def test_wrong_key_fails(key):
    cipher = encrypt_value("secret", key)
    with pytest.raises(SecretsError):
        decrypt_value(cipher, generate_master_key())


def test_empty_values_pass_through(key):
    assert encrypt_value(None, key) is None
    assert encrypt_value("", key) is None
    assert decrypt_value(None, key) is None


@pytest.mark.asyncio
async def test_account_registry_crud(tmp_path, key):
    store = Store(tmp_path / "h.db")
    await store.init()
    await store.upsert_account(
        platform="reddit", account="gardener", username="gardener1",
        email="you+reddit-gardener@gmail.com",
        password_encrypted=encrypt_value("pw", key),
    )
    row = await store.get_account("reddit", "gardener")
    assert row["username"] == "gardener1"
    assert decrypt_value(row["password_encrypted"], key) == "pw"
    # Blank secret on update keeps the existing ciphertext.
    await store.upsert_account(
        platform="reddit", account="gardener", username="gardener2",
    )
    row = await store.get_account("reddit", "gardener")
    assert row["username"] == "gardener2"
    assert decrypt_value(row["password_encrypted"], key) == "pw"
    assert len(await store.list_accounts()) == 1
    assert await store.set_account_status("reddit", "gardener", "needs_relogin") is True
    assert (await store.get_account("reddit", "gardener"))["status"] == "needs_relogin"
    assert await store.delete_account("reddit", "gardener") is True
    assert await store.list_accounts() == []


def test_provisioning_plus_mode():
    settings = Settings(email_mode="plus", email_base_address="you@gmail.com")
    assert provision_email(settings, platform="reddit", account="gardener") == (
        "you+reddit-gardener@gmail.com"
    )


def test_provisioning_catchall_mode():
    settings = Settings(email_mode="catchall", email_domain="example.com")
    assert provision_email(settings, platform="instagram", account="main") == (
        "instagram-main@example.com"
    )


def test_otp_extraction():
    assert extract_code("Your verification code is 482913. Do not share it.") == "482913"
    assert extract_code("Code: 1234") == "1234"
    assert extract_code("No code here") is None


def test_patterns_load():
    patterns = load_patterns()
    assert "reddit" in patterns and "instagram" in patterns


@pytest.fixture()
def settings(tmp_path, key):
    return Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
        dashboard_token="secret-token",
        harness_master_key=key,
    )


@pytest.fixture()
def client(settings):
    return TestClient(create_app(settings))


AUTH = {"Authorization": "Bearer secret-token"}


def test_account_save_masks_secrets(client, settings):
    resp = client.post("/api/account/save", data={
        "platform": "reddit", "account": "gardener", "username": "gardener1",
        "email": "you+reddit-gardener@gmail.com", "password": "hunter2",
    }, headers=AUTH)
    assert resp.status_code == 200
    registry = client.get("/api/status", headers=AUTH).json()["registry"]
    assert len(registry) == 1
    assert registry[0]["has_password"] is True
    assert "password_encrypted" not in registry[0]
    # Stored ciphertext decrypts back to the original.
    import asyncio

    row = asyncio.run(Store(settings.db_path).get_account("reddit", "gardener"))
    from bot_harness.secrets import decrypt_value

    assert decrypt_value(row["password_encrypted"], settings.harness_master_key) == "hunter2"


def test_account_save_requires_token(client):
    assert client.post("/api/account/save", data={
        "platform": "reddit", "account": "x", "username": "y",
    }).status_code == 401


def test_totp_endpoint(client, settings):

    from bot_harness.secrets import encrypt_value

    async def _seed():
        store = Store(settings.db_path)
        await store.init()
        await store.upsert_account(
            platform="reddit", account="gardener", username="g1",
            totp_secret_encrypted=encrypt_value("JBSWY3DPEHPK3PXP", settings.harness_master_key),
        )

    import asyncio

    asyncio.run(_seed())
    resp = client.post("/api/account/totp", data={
        "platform": "reddit", "account": "gardener",
    }, headers=AUTH)
    assert resp.status_code == 200
    assert len(resp.json()["code"]) == 6
