import pytest

from bot_harness.ai.client import Plan
from bot_harness.config import PlatformPolicy, Settings
from bot_harness.core.agent_loop import run_agent_loop
from bot_harness.guardrails.policy import Guardrails
from bot_harness.perception.models import Observation


class FakeAI:
    def __init__(self, plans):
        self._plans = list(plans)

    async def plan(self, *, goal, observation_text, screenshot_b64=None):
        self.screenshot_b64 = screenshot_b64
        return self._plans.pop(0)


@pytest.fixture()
def guardrails(tmp_path):
    settings = Settings(
        dry_run_default=True,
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
    ai = FakeAI([Plan(action="wait", text_target="other",
                      reasoning="looking for the form")] * 3)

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
    ai = FakeAI([Plan(action="click_ref", ref_id="e1", text_target="other",
                      reasoning="submit")])

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="register", max_steps=5)

    assert not result.completed
    assert "blocked: worker paused" in result.reason
    assert "step 1: click_ref ref=e1 on https://example.com/" in result.reason


@pytest.mark.asyncio
async def test_type_action_without_target_fails_before_audit(guardrails, monkeypatch):
    from unittest.mock import AsyncMock

    observation = Observation("https://example.com/submit", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    ai = FakeAI([Plan(action="type_ref", text_target="body", text="Exact body")])

    result = await run_agent_loop(
        page=None, ai=ai, guardrails=guardrails, goal="Create a post", max_steps=1,
    )

    assert not result.completed
    assert result.steps == 0
    assert "invalid planner action at step 1" in result.reason
    assert "valid ref_id or visual intent" in result.reason
    assert guardrails._session_actions == 0
    assert not guardrails.settings.audit_log_path.exists()


@pytest.mark.asyncio
async def test_reddit_behavior_stops_if_page_leaves_required_destination(
    guardrails, monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    perceive = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", perceive)
    ai = FakeAI([])
    page = SimpleNamespace(url="https://www.reddit.com/r/haiku/submit/")

    result = await run_agent_loop(
        page=page, ai=ai, guardrails=guardrails, goal="Post a haiku",
        required_reddit_composer="https://www.reddit.com/user/gobblesprang/submit/",
    )

    assert not result.completed
    assert "required Reddit destination changed" in result.reason
    assert "r/haiku/submit" in result.reason
    perceive.assert_not_awaited()
    assert guardrails._session_actions == 0


@pytest.mark.asyncio
async def test_reddit_behavior_blocks_destination_picker_click_before_execution(
    guardrails, monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.perception.models import ElementRef

    observation = Observation(
        "https://www.reddit.com/user/gobblesprang/submit/",
        "Create post", "cG5n",
        elements=[ElementRef("e1", "button", "Choose community", 0, 0, 1, 1)],
    )
    monkeypatch.setattr(
        "bot_harness.core.agent_loop.perceive",
        AsyncMock(return_value=observation),
    )
    click = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    ai = FakeAI([Plan(
        action="click_ref", ref_id="e1", intent="Click the button",
        text_target="other",
    )])
    page = SimpleNamespace(
        url=observation.url, viewport_size={"width": 800, "height": 600},
    )

    result = await run_agent_loop(
        page=page, ai=ai, guardrails=guardrails, goal="Post a haiku",
        required_reddit_composer=observation.url,
    )

    assert not result.completed
    assert "refusing to change the explicitly configured Reddit destination" in result.reason
    click.assert_not_awaited()
    assert guardrails._session_actions == 0


@pytest.mark.parametrize(("current", "expected"), [
    ("https://www.reddit.com/user/gobblesprang/submit/", "composer"),
    ("https://www.reddit.com/user/gobblesprang/comments/abc123/title/", "permalink"),
    ("https://www.reddit.com/r/u_gobblesprang/comments/abc123/title/", "permalink"),
    ("https://www.reddit.com/r/haiku/submit/", None),
    ("https://example.com/user/gobblesprang/submit/", None),
])
def test_reddit_destination_url_classifier(current, expected):
    from bot_harness.core.agent_loop import _reddit_destination_state

    assert _reddit_destination_state(
        current, "https://www.reddit.com/user/gobblesprang/submit/"
    ) == expected


@pytest.mark.asyncio
async def test_done_result_carries_history(guardrails, monkeypatch):
    async def fake_perceive(page, ax_tree=False):
        return Observation(url="https://example.com/", title="Example", screenshot_b64="")

    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", fake_perceive)
    ai = FakeAI([Plan(action="done", text_target="other", reasoning="account created")])

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="register", max_steps=5)

    assert result.completed and result.reason == "planner reported done"
    assert result.last_step.action == "done" and len(result.history) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "raw", "confidence", "pixels"), [
    ("pixels", (240, 180), 0.7, (240, 180)),
    ("normalized", (250, 450), 0.98, (480, 486)),
])
async def test_screenshot_only_loop_grounds_and_types_without_dom(
    guardrails, monkeypatch, mode, raw, confidence, pixels,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import Grounding

    observation = Observation("https://example.com/submit", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    click, type_text = AsyncMock(), AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_type", type_text)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_wait", AsyncMock())
    guardrails.settings.dry_run_default = False
    guardrails.settings.grounding_coordinate_mode = mode
    ai = FakeAI([Plan(action="type_ref", intent="the post title field",
                      text_target="title", text="Test title")])
    ai.ground = AsyncMock(return_value=Grounding(x=raw[0], y=raw[1], confidence=confidence))
    page = SimpleNamespace(viewport_size={"width": 1920, "height": 1080})

    result = await run_agent_loop(page=page, ai=ai, guardrails=guardrails,
                                  goal="Create a post", max_steps=1)

    assert ai.screenshot_b64 == "cG5n"
    ai.ground.assert_awaited_once_with(intent="the post title field", screenshot_b64="cG5n")
    click.assert_awaited_once_with(page, *pixels)
    type_text.assert_awaited_once_with(page, "Test title")
    assert result.history[0].intent == "the post title field"


@pytest.mark.asyncio
@pytest.mark.parametrize(("text_target", "exact_text", "exact_title", "expected"), [
    ("body", "Exact queued body", "Exact queued title", "Exact queued body"),
    ("title", "Exact queued body", "Exact queued title", "Exact queued title"),
])
async def test_type_ref_uses_application_supplied_post_text(
    guardrails, monkeypatch, text_target, exact_text, exact_title, expected,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import Grounding

    observation = Observation("https://example.com/submit", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    click = AsyncMock()
    type_text = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_type", type_text)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_wait", AsyncMock())
    guardrails.settings.dry_run_default = False
    ai = FakeAI([Plan(
        action="type_ref", intent=f"the post {text_target} field",
        text_target=text_target, text="planner-generated replacement",
    )])
    ai.ground = AsyncMock(return_value=Grounding(x=240, y=180, confidence=0.9))
    page = SimpleNamespace(viewport_size={"width": 800, "height": 600})

    result = await run_agent_loop(
        page=page, ai=ai, guardrails=guardrails, goal="Create a post",
        exact_text=exact_text, exact_title=exact_title, max_steps=1,
    )

    assert not result.completed
    type_text.assert_awaited_once_with(page, expected)


@pytest.mark.asyncio
async def test_repeated_title_typing_is_not_blocked_as_a_duplicate_post(guardrails, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import Grounding

    observation = Observation("https://www.reddit.com/user/test/submit/", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", AsyncMock())
    type_text = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_type", type_text)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_wait", AsyncMock())
    guardrails.settings.dry_run_default = False
    ai = FakeAI([
        Plan(action="type_ref", intent="Title field", text_target="title", text="testie"),
        Plan(action="type_ref", intent="Title field", text_target="title", text="testie"),
        Plan(action="done", text_target="other"),
    ])
    ai.ground = AsyncMock(return_value=Grounding(x=240, y=180, confidence=0.9))
    page = SimpleNamespace(viewport_size={"width": 800, "height": 600})

    result = await run_agent_loop(page=page, ai=ai, guardrails=guardrails,
                                  goal="Create a post", max_steps=3)

    assert result.completed
    assert type_text.await_count == 2
    assert guardrails.check(action="post", content="testie").allowed


@pytest.mark.asyncio
@pytest.mark.parametrize(("x", "y", "confidence", "capture", "mode"), [
    (240, 180, 0.69, False, "pixels"), (240, 180, 0.69, True, "pixels"),
    (240, 180, float("nan"), True, "pixels"), (-1, 180, 0.9, True, "pixels"),
    (800, 180, 0.9, False, "pixels"), (240, 600, 0.9, False, "pixels"),
    (float("nan"), 180, 0.9, False, "pixels"),
    (250, 1000, 0.98, False, "normalized"), (250, -1, 0.98, False, "normalized"),
    (250, 450, 0.69, False, "normalized"),
])
async def test_invalid_visual_grounding_is_reported_without_click(
    guardrails, monkeypatch, x, y, confidence, capture, mode,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import Grounding

    observation = Observation("https://example.com/submit", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    click = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    guardrails.settings.dry_run_default = False
    guardrails.settings.capture_low_confidence_grounding = capture
    guardrails.settings.grounding_coordinate_mode = mode
    ai = FakeAI([Plan(action="click_ref", intent="the Post button", text_target="other")])
    ai.ground = AsyncMock(return_value=Grounding(x=x, y=y, confidence=confidence))
    page = SimpleNamespace(viewport_size={"width": 800, "height": 600})

    result = await run_agent_loop(page=page, ai=ai, guardrails=guardrails,
                                  goal="Create a post", max_steps=1)

    assert not result.completed and "action failed:" in result.reason
    assert "grounding" in result.reason.lower()
    click.assert_not_awaited()
    assert guardrails._session_actions == 0
    frame = guardrails.settings.data_dir / "last-low-confidence-grounding.png"
    if capture and confidence == 0.69:
        assert frame.read_bytes() == b"png"
        assert frame.stat().st_mode & 0o777 == 0o600
        assert str(frame) in result.reason
    else:
        assert not frame.exists()


@pytest.mark.asyncio
async def test_existing_element_action_does_not_need_visual_grounding(guardrails, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.perception.models import ElementRef

    observation = Observation("https://example.com/", "Example", "cG5n",
                              [ElementRef("e1", "button", "Post", 100, 80, 40, 20)])
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    click = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_wait", AsyncMock())
    guardrails.settings.dry_run_default = False
    ai = FakeAI([Plan(action="click_ref", ref_id="e1", text_target="other")])
    ai.ground = AsyncMock()
    page = SimpleNamespace()

    await run_agent_loop(page=page, ai=ai, guardrails=guardrails, goal="Post", max_steps=1)

    click.assert_awaited_once_with(page, 120, 90)
    ai.ground.assert_not_awaited()
    assert ai.screenshot_b64 is None


@pytest.mark.asyncio
async def test_invalid_reference_is_not_silently_recorded_as_executed(guardrails, monkeypatch):
    from unittest.mock import AsyncMock

    observation = Observation("https://example.com/", "Example", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    click = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    guardrails.settings.dry_run_default = False
    ai = FakeAI([Plan(action="click_ref", ref_id="invented", text_target="other")])

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="Post", max_steps=1)

    assert "requires a valid ref_id or visual intent" in result.reason
    assert guardrails._session_actions == 0
    click.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeated_click_on_unchanged_page_stops_before_rate_limit(
    guardrails, monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import Grounding

    observation = Observation("https://example.com/submit", "Create post", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive",
                        AsyncMock(return_value=observation))
    click = AsyncMock()
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_click", click)
    monkeypatch.setattr("bot_harness.core.agent_loop.human.human_wait", AsyncMock())
    guardrails.settings.dry_run_default = False
    plan = Plan(action="click_ref", intent="the title field", text_target="other")
    ai = FakeAI([plan, plan])
    ai.ground = AsyncMock(return_value=Grounding(x=240, y=180, confidence=0.9))
    page = SimpleNamespace(viewport_size={"width": 800, "height": 600})

    result = await run_agent_loop(page=page, ai=ai, guardrails=guardrails,
                                  goal="Create a post", max_steps=5)

    assert not result.completed
    assert "repeated click on unchanged page" in result.reason
    assert click.await_count == 1
    assert guardrails._session_actions == 1


@pytest.mark.asyncio
async def test_vision_planning_error_is_visible_in_loop_result(guardrails, monkeypatch):
    from unittest.mock import AsyncMock

    from bot_harness.ai.client import AIError

    observation = Observation("https://example.com/", "Example", "cG5n")
    monkeypatch.setattr("bot_harness.core.agent_loop.perceive", AsyncMock(return_value=observation))
    ai = FakeAI([])
    ai.plan = AsyncMock(side_effect=AIError("Configured model does not accept images"))

    result = await run_agent_loop(page=None, ai=ai, guardrails=guardrails,
                                  goal="Post", max_steps=1)

    assert not result.completed and result.steps == 0
    assert "planning failed at step 1" in result.reason
    assert "does not accept images" in result.reason
