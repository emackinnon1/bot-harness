import json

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


@pytest.mark.asyncio
async def test_screenshot_plan_uses_vision_model_and_visual_intent():
    def handler(request):
        payload = json.loads(request.content)
        assert payload["model"] == "vision-model"
        content = payload["messages"][1]["content"]
        assert content[0]["type"] == "text" and "Goal: test" in content[0]["text"]
        assert content[1] == {
            "type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"},
        }
        assert "do not wait for element references" in payload["messages"][0]["content"].lower()
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "action": "click_ref", "intent": "the Create Post button", "reasoning": "Open composer",
        })}}]})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(planner_model="text-model", grounding_model="vision-model"),
                      client=mock)
    try:
        plan = await client.plan(goal="test", observation_text="URL: x", screenshot_b64="cG5n")
        assert plan.intent == "the Create Post button" and plan.ref_id is None
    finally:
        await client.close()
