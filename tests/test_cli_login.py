import asyncio
import os
from argparse import Namespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot_harness import cli
from bot_harness.browser import driver as browser_driver
from bot_harness.browser.driver import ProfileBusy
from bot_harness.config import Settings


@pytest.mark.asyncio
async def test_saved_profile_launches_a_visible_browser(tmp_path, monkeypatch):
    page = Mock(evaluate=AsyncMock())
    context = Mock(pages=[page], close=AsyncMock())
    launch = AsyncMock(return_value=context)
    playwright = Mock(chromium=Mock(launch_persistent_context=launch), stop=AsyncMock())
    monkeypatch.setattr(browser_driver, "async_playwright",
                        lambda: Mock(start=AsyncMock(return_value=playwright)))
    driver = browser_driver.BrowserDriver(Settings(profiles_dir=tmp_path))
    try:
        assert await driver.launch("reddit", "visible-profile") is page
        assert launch.call_args.kwargs["headless"] is False
    finally:
        await driver.close()
    context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [b"\n", b""])
async def test_login_close_waits_for_enter_or_reports_disconnect(monkeypatch, line):
    reader, writer = os.pipe()
    with os.fdopen(reader) as stream:
        monkeypatch.setattr(cli.sys, "stdin", Mock(
            isatty=Mock(return_value=True), fileno=Mock(return_value=stream.fileno()),
            readline=stream.readline,
        ))
        try:
            os.write(writer, line)
        finally:
            os.close(writer)
        if line:
            await cli._wait_for_login_close()
        else:
            with pytest.raises(EOFError, match="disconnected"):
                await cli._wait_for_login_close()


@pytest.mark.asyncio
async def test_login_close_requires_interactive_terminal(monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", Mock(isatty=Mock(return_value=False)))
    with pytest.raises(RuntimeError, match="interactive terminal"):
        await cli._wait_for_login_close()


@pytest.mark.asyncio
async def test_manual_login_uses_saved_profile_and_closes_without_ai(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, profiles_dir=tmp_path / "profiles")
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    page = Mock()
    driver = Mock(launch=AsyncMock(return_value=page), close=AsyncMock())
    factory = Mock(return_value=driver)
    monkeypatch.setattr(cli, "BrowserDriver", factory)
    ai = Mock(side_effect=AssertionError("Manual login must not use AI"))
    monkeypatch.setattr(cli, "AIClient", ai)
    navigate = AsyncMock()
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", navigate)
    prompt = AsyncMock()
    monkeypatch.setattr(cli, "_wait_for_login_close", prompt)

    assert await cli.cmd_login(Namespace(platform="reddit", account="gobblesprang")) == 0
    factory.assert_called_once_with(settings)
    driver.launch.assert_awaited_once_with("reddit", "gobblesprang")
    navigate.assert_awaited_once_with(page, "https://www.reddit.com/login/")
    prompt.assert_awaited_once()
    driver.close.assert_awaited_once()
    ai.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ProfileBusy("busy"), RuntimeError("browser failed")])
async def test_manual_login_surfaces_launch_errors_and_cleans_up(monkeypatch, failure):
    driver = Mock(launch=AsyncMock(side_effect=failure), close=AsyncMock())
    monkeypatch.setattr(cli, "BrowserDriver", lambda settings: driver)
    with pytest.raises(type(failure), match=str(failure)):
        await cli.cmd_login(Namespace(platform="reddit", account="gobblesprang"))
    driver.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_login_closes_when_terminal_disconnects(monkeypatch):
    driver = Mock(launch=AsyncMock(return_value=Mock()), close=AsyncMock())
    monkeypatch.setattr(cli, "BrowserDriver", lambda settings: driver)
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", AsyncMock())
    monkeypatch.setattr(cli, "_wait_for_login_close",
                        AsyncMock(side_effect=EOFError("disconnected")))
    with pytest.raises(EOFError, match="disconnected"):
        await cli.cmd_login(Namespace(platform="reddit", account="gobblesprang"))
    driver.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_login_closes_on_cancellation(monkeypatch):
    driver = Mock(launch=AsyncMock(return_value=Mock()), close=AsyncMock())
    monkeypatch.setattr(cli, "BrowserDriver", lambda settings: driver)
    monkeypatch.setattr("bot_harness.actions.human.human_navigate", AsyncMock())
    waiting = asyncio.Event()

    async def wait_for_close():
        waiting.set()
        await asyncio.Future()

    monkeypatch.setattr(cli, "_wait_for_login_close", wait_for_close)
    task = asyncio.create_task(cli.cmd_login(Namespace(platform="reddit", account="gobblesprang")))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    driver.close.assert_awaited_once()
