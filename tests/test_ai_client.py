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


@pytest.mark.asyncio
async def test_grounding_error_preserves_server_rejections_for_both_formats():
    def handler(request):
        payload = json.loads(request.content)
        fmt = payload["response_format"]["type"]
        message = ("Schema rejected: confidence must be required" if fmt == "json_schema"
                   else "json_object is not supported")
        return httpx.Response(400, json={"error": {"message": message}})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(grounding_model="vision-model"), client=mock)
    try:
        with pytest.raises(AIError) as error:
            await client.ground(intent="Title field", screenshot_b64="cG5n")
        detail = str(error.value)
        assert "Schema rejected: confidence must be required" in detail
        assert "json_object is not supported" in detail
        assert "vision-model" in detail and "json_schema" in detail and "HTTP 400" in detail
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_grounding_error_bounds_large_server_response():
    def handler(request):
        return httpx.Response(400, text="Invalid image: " + "x" * 10000)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        with pytest.raises(AIError) as error:
            await client.ground(intent="Title field", screenshot_b64="cG5n")
        detail = str(error.value)
        assert "Invalid image:" in detail and "[truncated]" in detail
        assert len(detail) < 4000
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_grounding_still_retries_with_json_object_after_schema_rejection():
    formats = []

    def handler(request):
        fmt = json.loads(request.content)["response_format"]["type"]
        formats.append(fmt)
        if fmt == "json_schema":
            return httpx.Response(400, json={"error": {"message": "Unsupported format"}})
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"x": 120, "y": 240, "confidence": 0.9}',
        }}]})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        point = await client.ground(intent="Title field", screenshot_b64="cG5n")
        assert point.x == 120 and point.y == 240 and point.confidence == 0.9
        assert formats == ["json_schema", "json_object"]
    finally:
        await client.close()
