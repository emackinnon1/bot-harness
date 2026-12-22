from pathlib import Path

import pytest

from bot_harness.config import load_platform_policy
from bot_harness.storage.db import Store


def test_missing_policy_falls_back_to_disabled():
    policy = load_platform_policy(Path("tests"), "nonexistent")
    assert policy.enabled is False and policy.dry_run is True


@pytest.mark.asyncio
async def test_store_roundtrip(tmp_path):
    store = Store(tmp_path / "h.db")
    await store.init()
    assert await store.is_duplicate("abc") is False
    await store.mark_seen("abc", "reddit", "2026-12-20T00:00:00")
    assert await store.is_duplicate("abc") is True
    await store.set_next_run("reddit", 123.0, None)
    assert await store.get_next_run("reddit") == 123.0
