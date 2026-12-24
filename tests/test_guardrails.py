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


def test_kill_switch(guardrails):
    guardrails.settings.kill_switch_file.parent.mkdir(parents=True, exist_ok=True)
    guardrails.settings.kill_switch_file.touch()
    assert not guardrails.check(action="scroll").allowed


def test_audit_writes_jsonl(guardrails):
    decision = guardrails.check(action="scroll")
    guardrails.audit(decision, "scroll")
    lines = guardrails.settings.audit_log_path.read_text().strip().splitlines()
    assert len(lines) == 1 and '"allowed": true' in lines[0]
