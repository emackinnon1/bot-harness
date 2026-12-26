import pytest

from bot_harness.config import PlatformPolicy, RateLimits, Settings
from bot_harness.guardrails.policy import Guardrails


@pytest.fixture()
def guardrails(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
    )
    policy = PlatformPolicy(
        enabled=True,
        dry_run=False,
        rate_limits=RateLimits(actions_per_hour=2, posts_per_day=5, comments_per_day=10),
        allowed_targets=["r/technology"],
        blocked_terms=["spammy"],
        posting_hours_start=0,
        posting_hours_end=24,
    )
    return Guardrails(settings=settings, policy=policy, platform="reddit", account="default")


def test_allows_valid_action(guardrails):
    assert guardrails.check(action="scroll").allowed


def test_blocks_when_disabled(tmp_path):
    settings = Settings(data_dir=tmp_path)
    g = Guardrails(settings=settings, policy=PlatformPolicy(), platform="reddit", account="x")
    assert not g.check(action="scroll").allowed


def test_rate_limit(guardrails):
    guardrails.record(action="scroll")
    guardrails.record(action="scroll")
    decision = guardrails.check(action="scroll")
    assert not decision.allowed and "rate limit" in decision.reason


def test_allowlist(guardrails):
    assert not guardrails.check(action="comment", target="r/politics").allowed
    assert guardrails.check(action="comment", target="r/technology").allowed


def test_blocked_term_and_duplicate(guardrails):
    assert not guardrails.check(action="comment", content="this is spammy").allowed
    assert guardrails.check(action="comment", content="hello world").allowed
    guardrails.record(action="comment", content="hello world")
    assert not guardrails.check(action="comment", content="Hello World").allowed


def test_typing_does_not_count_as_published_content(guardrails):
    guardrails.record(action="type_ref", content="testie")
    assert guardrails.check(action="type_ref", content="testie").allowed
    assert guardrails.check(action="post", content="testie").allowed
    assert not guardrails.check(action="type_ref", content="spammy").allowed


@pytest.mark.parametrize("action", ["post", "comment", "reply"])
def test_published_duplicates_stay_blocked_but_form_typing_is_allowed(guardrails, action):
    guardrails.record(action=action, content="testie")
    assert not guardrails.check(action=action, content="TESTIE").allowed
    assert guardrails.check(action="type_ref", content="testie").allowed


@pytest.mark.asyncio
async def test_only_published_content_is_persisted(guardrails):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    mark_seen = AsyncMock()
    guardrails.store = SimpleNamespace(mark_seen=mark_seen)
    guardrails.record(action="type_ref", content="testie")
    await asyncio.sleep(0)
    mark_seen.assert_not_called()
    guardrails.record(action="post", content="testie")
    await asyncio.sleep(0)
    mark_seen.assert_awaited_once()


def test_kill_switch(guardrails):
    guardrails.settings.kill_switch_file.parent.mkdir(parents=True, exist_ok=True)
    guardrails.settings.kill_switch_file.touch()
    assert not guardrails.check(action="scroll").allowed


def test_audit_writes_jsonl(guardrails):
    decision = guardrails.check(action="scroll")
    guardrails.audit(decision, "scroll")
    lines = guardrails.settings.audit_log_path.read_text().strip().splitlines()
    assert len(lines) == 1 and '"allowed": true' in lines[0]


@pytest.mark.parametrize(("account", "utc_time", "allowed"), [
    ("east", "2026-12-25T21:16:00+00:00", True),
    ("west", "2026-12-25T21:16:00+00:00", True),
    ("london", "2026-12-25T21:16:00+00:00", False),
    ("unmapped", "2026-12-25T21:16:00+00:00", True),
    ("east", "2026-12-25T13:59:00+00:00", False),
    ("east", "2026-12-25T14:00:00+00:00", True),
    ("east", "2026-12-26T02:00:00+00:00", False),
    ("east", "2026-07-25T13:00:00+00:00", True),
    ("east", "2026-07-26T01:00:00+00:00", False),
])
def test_posting_window_uses_account_fingerprint_timezone(
    tmp_path, monkeypatch, account, utc_time, allowed,
):
    from datetime import datetime

    instant = datetime.fromisoformat(utc_time)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    config = tmp_path / "config"
    config.mkdir()
    (config / "personas.yaml").write_text(
        "personas:\n"
        "  east:\n    timezone_id: America/New_York\n"
        "  west:\n    timezone_id: America/Los_Angeles\n"
        "  london:\n    timezone_id: Europe/London\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bot_harness.guardrails.policy.datetime", FrozenDateTime)
    settings = Settings(
        data_dir=tmp_path, paused_file=tmp_path / "PAUSED", kill_switch_file=tmp_path / "KILL",
    )
    policy = PlatformPolicy(enabled=True, posting_hours_start=9, posting_hours_end=21)
    guardrails = Guardrails(settings, policy, "reddit", account)

    decision = guardrails.check(action="post")

    assert decision.allowed is allowed
    if not allowed:
        assert "outside posting hours" in decision.reason
        assert settings.persona_for(account).timezone_id in decision.reason
    assert guardrails.check(action="scroll").allowed
