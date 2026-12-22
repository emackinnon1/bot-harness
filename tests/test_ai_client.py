import httpx
import pytest

from bot_harness.ai.client import AIClient, AIError, Plan
from bot_harness.config import Settings


@pytest.mark.asyncio
async def test_plan_parses_structured_json():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"action": "done", "reasoning": "ok"}'}}]
        })

    mock = httpx.AsyncClient(
        base_url="http://localhost:11434/v1", transport=httpx.MockTransport(handler)
    )
    client = AIClient(Settings(), client=mock)
    plan = await client.plan(goal="test", observation_text="URL: x")
    assert isinstance(plan, Plan) and plan.action == "done"
    await client.close()


@pytest.mark.asyncio
async def test_plan_raises_after_retries_on_bad_json():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})

    mock = httpx.AsyncClient(
        base_url="http://localhost:11434/v1", transport=httpx.MockTransport(handler)
    )
    client = AIClient(Settings(), client=mock)
    with pytest.raises(AIError):
        await client.plan(goal="test", observation_text="URL: x")
    await client.close()
