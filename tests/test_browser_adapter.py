from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_harness.core.agent_loop import LoopResult, StepRecord
from bot_harness.platforms.browser_adapter import RedditAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "composer", "permalink"), [
    ("u/gobblesprang", "user/gobblesprang/submit",
     "user/gobblesprang/comments/abc123/test/"),
    ("u/gobblesprang", "user/gobblesprang/submit",
     "r/u_gobblesprang/comments/abc123/test/"),
    ("r/test", "r/test/submit", "r/test/comments/abc123/test/"),
])
async def test_reddit_target_reaches_composer_and_goal(target, composer, permalink, monkeypatch):
    page = SimpleNamespace(url="https://www.reddit.com/r/all/")
    driver = SimpleNamespace(launch=AsyncMock(return_value=page), close=AsyncMock())
    adapter = RedditAdapter(driver=driver, ai=None,
                            guardrails=SimpleNamespace(account="local-slug"))
    navigate = AsyncMock()
    loop = AsyncMock(return_value=LoopResult(
        3, True, "planner reported done",
        last_step=StepRecord(3, f"https://www.reddit.com/{permalink}",
                             "Test", "done", None, "Published"),
    ))
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", navigate)
    monkeypatch.setattr("bot_harness.platforms.browser_adapter.run_agent_loop", loop)

    result = await adapter.post_to("Exact test content", target)

    driver.launch.assert_awaited_once_with("reddit", "local-slug")
    navigate.assert_awaited_once_with(page, f"https://www.reddit.com/{composer}")
    goal = loop.call_args.kwargs["goal"]
    assert target in goal and "Exact test content" in goal
    assert result.ok and result.url == f"https://www.reddit.com/{permalink}"
    await adapter.close()
    driver.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://www.reddit.com/user/gobblesprang/submit",
    "https://www.reddit.com/r/test/comments/abc123/test/",
    "https://www.reddit.com/user/someone_else/comments/abc123/test/",
    "https://example.com/user/gobblesprang/comments/abc123/test/",
])
async def test_reddit_target_requires_matching_post_permalink(url):
    adapter = RedditAdapter(driver=None, ai=None, guardrails=None)
    adapter._run_goal = AsyncMock(return_value=LoopResult(
        1, True, "planner reported done",
        last_step=StepRecord(1, url, "Page", "done", None, ""),
    ))

    result = await adapter.post_to("Test content", "u/gobblesprang")

    assert not result.ok
    assert "could not verify" in result.error
    assert "u/gobblesprang" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["gobblesprang", "u/name/extra", "r/all", "r/popular"])
async def test_reddit_invalid_destination_does_not_launch_browser(target):
    driver = SimpleNamespace(launch=AsyncMock())
    adapter = RedditAdapter(driver=driver, ai=None, guardrails=None)

    result = await adapter.post_to("Test content", target)

    assert not result.ok and result.error
    driver.launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_reddit_untargeted_post_preserves_existing_goal():
    adapter = RedditAdapter(driver=None, ai=None, guardrails=None)
    adapter._run_goal = AsyncMock(return_value=LoopResult(1, True, "planner reported done"))

    assert (await adapter.post("Test content")).ok
    adapter._run_goal.assert_awaited_once_with(
        "Post this content on reddit: Test content", exact_text="Test content"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["u/gobblesprang", "r/test", None])
async def test_reddit_supplied_title_reaches_planner_without_title_generation(target):
    adapter = RedditAdapter(driver=None, ai=None, guardrails=None)
    adapter._run_goal = AsyncMock(return_value=LoopResult(1, False, "max steps reached"))

    if target:
        await adapter.post_to("Exact body", target, title="Exact title")
    else:
        await adapter.post("Exact body", title="Exact title")

    goal = adapter._run_goal.call_args.args[0]
    assert "Use this exact title: Exact title" in goal
    assert "Exact body" in goal
    assert "Choose a short appropriate title" not in goal
    assert adapter._run_goal.call_args.kwargs["exact_text"] == "Exact body"
    assert adapter._run_goal.call_args.kwargs["exact_title"] == "Exact title"


@pytest.mark.asyncio
async def test_unsupported_post_target_is_not_silently_ignored():
    from bot_harness.platforms.browser_adapter import InstagramAdapter

    adapter = InstagramAdapter(driver=None, ai=None, guardrails=None)
    adapter.post = AsyncMock()

    result = await adapter.post_to("Test content", "u/gobblesprang")

    assert not result.ok and "does not support post target" in result.error
    adapter.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_reddit_login_redirect_reports_required_profile_without_wait_loop(monkeypatch):
    page = SimpleNamespace(url="about:blank")
    driver = SimpleNamespace(launch=AsyncMock(return_value=page))
    adapter = RedditAdapter(driver=driver, ai=None,
                            guardrails=SimpleNamespace(account="local-slug"))

    async def navigate(page, url):
        page.url = "https://www.reddit.com/login/?dest=" + url

    loop = AsyncMock()
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", navigate)
    monkeypatch.setattr("bot_harness.platforms.browser_adapter.run_agent_loop", loop)

    result = await adapter.post_to("Test content", "u/gobblesprang")

    assert not result.ok
    assert "Reddit login required" in result.error
    assert "local-slug" in result.error
    assert "/login/" in result.error
    loop.assert_not_awaited()
