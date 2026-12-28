from unittest.mock import AsyncMock

import pytest

from bot_harness.actions.human import human_type


@pytest.mark.asyncio
async def test_human_type_selects_existing_value_before_typing():
    keyboard = AsyncMock()
    page = type("Page", (), {"keyboard": keyboard, "wait_for_timeout": AsyncMock()})()

    await human_type(page, "contrite mice")

    assert keyboard.press.await_args_list[0].args == ("Control+a",)
    typed = "".join(call.args[0] for call in keyboard.type.await_args_list)
    assert typed == "contrite mice"
