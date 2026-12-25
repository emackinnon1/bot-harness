import pytest

from bot_harness.ai.client import Plan
from bot_harness.config import PlatformPolicy, Settings
from bot_harness.core.agent_loop import run_agent_loop
from bot_harness.guardrails.policy import Guardrails
from bot_harness.perception.models import Observation


class FakeAI:
    def __init__(self, plans):
        self._plans = list(plans)

    async def plan(self, *, goal, observation_text):
        return self._plans.pop(0)


@pytest.fixture()
def guardrails(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        kill_switch_file=tmp_path / "KILL",
        paused_file=tmp_path / "PAUSED",
        dry_run_override_file=tmp_path / "DRY_RUN_OVERRIDE",
    )
    policy = PlatformPolicy(
        enabled=True, dry_run=False,
        posting_hours_start=0, posting_hours_end=24,
        max_actions_per_session=100,
    )
    return Guardrails(settings=settings, policy=policy, platform="reddit", account="x")


@pytest.mark.asyncio
async def test_max_steps_reason_names_last_step(guardrails, monkeypatch):
    async def fake_perceive(page, ax_tree=False):
        return Observation(url="https://www.reddit.com/register/", title="Sign up",
                          screenshot_b64="")

    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", fake_perceive)
    ai = FakeAI([Plan(action="wait", reasoning="looking for the form")] * 3)

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="register", max_steps=3)

    assert not result.completed and result.steps == 3
    assert "max steps reached" in result.reason
    assert "step 3: wait on https://www.reddit.com/register/" in result.reason
    assert "looking for the form" in result.reason
    assert len(result.history) == 3 and result.last_step.step == 3


@pytest.mark.asyncio
async def test_blocked_reason_names_last_step(guardrails, monkeypatch):
    async def fake_perceive(page, ax_tree=False):
        return Observation(url="https://example.com/", title="Example", screenshot_b64="")

    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", fake_perceive)
    guardrails.settings.paused_file.touch()
    ai = FakeAI([Plan(action="click_ref", ref_id="e1", reasoning="submit")])

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="register", max_steps=5)

    assert not result.completed
    assert "blocked: worker paused" in result.reason
    assert "step 1: click_ref ref=e1 on https://example.com/" in result.reason


@pytest.mark.asyncio
async def test_done_result_carries_history(guardrails, monkeypatch):
    async def fake_perceive(page, ax_tree=False):
        return Observation(url="https://example.com/", title="Example", screenshot_b64="")

    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", fake_perceive)
    ai = FakeAI([Plan(action="done", reasoning="account created")])

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="register", max_steps=5)

    assert result.completed and result.reason == "planner reported done"
    assert result.last_step.action == "done" and len(result.history) == 1
