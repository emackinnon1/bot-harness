import json

import httpx
import pytest

from bot_harness.ai.client import AIClient, AIError, Grounding, Plan
from bot_harness.ai.content import generate_content
from bot_harness.config import Settings


@pytest.mark.asyncio
async def test_chat_read_timeout_overrides_are_scoped(monkeypatch, grounding_response):
    monkeypatch.setenv("CONTENT_GENERATION_READ_TIMEOUT_SECONDS", "275")
    monkeypatch.setenv("VISUAL_PLANNING_READ_TIMEOUT_SECONDS", "290")
    settings = Settings(planner_model="shared-model", grounding_model="shared-model")

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["model"] == "shared-model"
        if request.url.path == "/v1/responses":
            assert request.extensions["timeout"] == default
            return httpx.Response(200, json=grounding_response)
        user_content = payload["messages"][1]["content"]
        if isinstance(user_content, list):
            assert request.extensions["timeout"] == {**default, "read": 290.0}
            content = '{"action": "done", "text_target": "other"}'
        elif user_content.startswith("Brief:"):
            assert request.extensions["timeout"] == {**default, "read": 275.0}
            content = '{"text": "A garden update"}'
        else:
            assert request.extensions["timeout"] == default
            content = '{"action": "done", "text_target": "other"}'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    timeout = httpx.Timeout(120.0)
    default = timeout.as_dict()
    async with httpx.AsyncClient(
        base_url="http://localhost/v1", transport=httpx.MockTransport(handler), timeout=timeout,
    ) as mock:
        client = AIClient(settings, client=mock)
        assert (await generate_content(client, brief="A garden update")).text == "A garden update"
        assert (await client.plan(goal="test", observation_text="URL: x")).action == "done"
        plan = await client.plan(goal="test", observation_text="URL: x", screenshot_b64="cG5n")
        assert plan.action == "done"
        assert (await client.ground(intent="Title field", screenshot_b64="cG5n")).confidence == 0.9


@pytest.mark.asyncio
async def test_plan_parses_structured_json():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={
            "choices": [{"message": {"content":
                                     '{"action": "done", "text_target": "other", '
                                     '"reasoning": "ok"}'}}]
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
        schema = payload["response_format"]["json_schema"]["schema"]
        assert "text_target" in schema["required"]
        content = payload["messages"][1]["content"]
        assert content[0]["type"] == "text" and "Goal: test" in content[0]["text"]
        assert content[1] == {
            "type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"},
        }
        system_prompt = payload["messages"][0]["content"].lower()
        assert "do not wait for element references" in system_prompt
        assert '"text_target": "title"|"body"|"other"' in system_prompt
        assert "without a non-empty visual intent" in system_prompt
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "action": "click_ref", "intent": "the Create Post button",
            "text_target": "other", "reasoning": "Open composer",
        })}}]})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(planner_model="text-model", grounding_model="vision-model"),
                      client=mock)
    try:
        plan = await client.plan(goal="test", observation_text="URL: x", screenshot_b64="cG5n")
        assert plan.intent == "the Create Post button" and plan.ref_id is None
        assert plan.text_target == "other"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_json_error_preserves_server_rejections_for_both_formats():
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
            await client.chat_json(model=client.settings.grounding_model, messages=[],
                                   schema=Grounding)
        detail = str(error.value)
        assert "Schema rejected: confidence must be required" in detail
        assert "json_object is not supported" in detail
        assert "vision-model" in detail and "json_schema" in detail and "HTTP 400" in detail
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_json_error_bounds_large_server_response():
    def handler(request):
        return httpx.Response(400, text="Invalid image: " + "x" * 10000)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        with pytest.raises(AIError) as error:
            await client.chat_json(model=client.settings.grounding_model, messages=[],
                                   schema=Grounding)
        detail = str(error.value)
        assert "Invalid image:" in detail and "[truncated]" in detail
        assert len(detail) < 4000
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_json_retries_with_json_object_after_schema_rejection():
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
        point = await client.chat_json(model=client.settings.grounding_model, messages=[],
                                      schema=Grounding)
        assert point.x == 120 and point.y == 240 and point.confidence == 0.9
        assert formats == ["json_schema", "json_object"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_json_retries_timeout_without_changing_response_format():
    formats = []

    def handler(request):
        formats.append(json.loads(request.content)["response_format"]["type"])
        if len(formats) == 1:
            raise httpx.ReadTimeout("", request=request)
        if formats[-1] != "json_schema":
            return httpx.Response(400, json={
                "error": "'response_format.type' must be 'json_schema' or 'text'",
            })
        return httpx.Response(200, json={"choices": [{"message": {
            "content": '{"x": 120, "y": 240, "confidence": 0.9}',
        }}]})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        point = await client.chat_json(model=client.settings.grounding_model, messages=[],
                                      schema=Grounding)
        assert point.x == 120 and point.y == 240
        assert formats == ["json_schema", "json_schema"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_json_reports_exception_type_for_empty_timeout():
    def handler(request):
        raise httpx.ReadTimeout("", request=request)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        with pytest.raises(AIError, match="ReadTimeout"):
            await client.chat_json(model=client.settings.grounding_model, messages=[],
                                   schema=Grounding)
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    '{"x": 120, "y": 240, "confidence": 0.9}',
    '{"x": "invalid coordinate", "y": 240, "confidence": 0.9}',
])
async def test_chat_json_falls_back_to_text_but_still_validates_coordinates(content):
    formats = []

    def handler(request):
        fmt = json.loads(request.content)["response_format"]["type"]
        formats.append(fmt)
        if fmt != "text":
            return httpx.Response(400, json={"error": "Unsupported response_format"})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        if "invalid coordinate" in content:
            with pytest.raises(AIError, match="ValidationError"):
                await client.chat_json(model=client.settings.grounding_model, messages=[],
                                       schema=Grounding)
        else:
            point = await client.chat_json(model=client.settings.grounding_model, messages=[],
                                          schema=Grounding)
            assert point.x == 120 and point.y == 240 and point.confidence == 0.9
        assert formats == ["json_schema", "json_object", "text"]
    finally:
        await client.close()


@pytest.fixture()
def grounding_response():
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": [
                {"type": "summary_text", "text": '{"x": 999, "y": 999, "confidence": 1}'},
            ]},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"x": 120, "y": 240, "confidence": 0.9}'},
            ]},
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("effort", "mode", "coordinates"), [
    ("low", "pixels", "screenshot pixels"),
    ("high", "normalized", "normalized coordinates from 0 to 1000"),
])
async def test_grounding_uses_responses_image_input_and_per_request_reasoning(
    grounding_response, effort, mode, coordinates,
):
    def handler(request):
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        assert payload["model"] == "vision-model"
        assert payload["reasoning"] == {"effort": effort}
        assert payload["store"] is False
        assert payload["input"] == [{
            "role": "user", "content": [
                {"type": "input_text", "text": "Locate the UI element for: Title field"},
                {"type": "input_image", "image_url": "data:image/png;base64,cG5n"},
            ],
        }]
        assert coordinates in payload["instructions"]
        fmt = payload["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True
        assert set(fmt["schema"]["required"]) == {"x", "y", "confidence"}
        assert fmt["schema"]["additionalProperties"] is False
        assert "messages" not in payload and "response_format" not in payload
        return httpx.Response(200, json=grounding_response)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(
        grounding_model="vision-model", grounding_reasoning_effort=effort,
        grounding_coordinate_mode=mode,
    ), client=mock)
    try:
        point = await client.ground(intent="Title field", screenshot_b64="cG5n")
        assert point == Grounding(x=120, y=240, confidence=0.9)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_responses_grounding_retries_timeout_without_changing_format(grounding_response):
    formats = []

    def handler(request):
        assert request.url.path == "/v1/responses"
        formats.append(json.loads(request.content)["text"]["format"]["type"])
        if len(formats) == 1:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, json=grounding_response)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        point = await client.ground(intent="Title field", screenshot_b64="cG5n")
        assert point.x == 120
        assert formats == ["json_schema", "json_schema"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_responses_grounding_falls_back_to_validated_text(grounding_response):
    formats = []

    def handler(request):
        assert request.url.path == "/v1/responses"
        fmt = json.loads(request.content)["text"]["format"]["type"]
        formats.append(fmt)
        if fmt == "json_schema":
            return httpx.Response(400, json={"error": "Unsupported structured output"})
        return httpx.Response(200, json=grounding_response)

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(Settings(), client=mock)
    try:
        point = await client.ground(intent="Title field", screenshot_b64="cG5n")
        assert point.x == 120
        assert formats == ["json_schema", "text"]
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "expected"), [
    ("incomplete", "max_output_tokens"),
    ("refusal", "refused grounding"),
    ("reasoning-only", "no answer text"),
    ("bad-json", "ValidationError"),
    ("bad-coordinate", "ValidationError"),
    ("non-assistant", "non-assistant message"),
])
async def test_responses_grounding_rejects_unusable_answers(grounding_response, failure, expected):
    if failure == "incomplete":
        grounding_response["status"] = "incomplete"
        grounding_response["incomplete_details"] = {"reason": "max_output_tokens"}
    elif failure == "refusal":
        grounding_response["output"][1]["content"] = [
            {"type": "refusal", "refusal": "Cannot locate"},
        ]
    elif failure == "reasoning-only":
        grounding_response["output"].pop()
    elif failure == "bad-json":
        grounding_response["output"][1]["content"][0]["text"] = "not JSON"
    elif failure == "non-assistant":
        grounding_response["output"][1]["role"] = "user"
    else:
        grounding_response["output"][1]["content"][0]["text"] = (
            '{"x": "invalid coordinate", "y": 240, "confidence": 0.9}'
        )
    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=grounding_response),
    ))
    client = AIClient(Settings(), client=mock)
    try:
        with pytest.raises(AIError, match=expected):
            await client.ground(intent="Title field", screenshot_b64="cG5n")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_responses_grounding_preserves_http_error_and_reasoning_context():
    def handler(request):
        assert request.url.path == "/v1/responses"
        return httpx.Response(400, json={"error": "Unsupported reasoning effort low"})

    mock = httpx.AsyncClient(base_url="http://localhost/v1", transport=httpx.MockTransport(handler))
    client = AIClient(
        Settings(grounding_model="vision-model", grounding_reasoning_effort="low"), client=mock,
    )
    try:
        with pytest.raises(AIError) as error:
            await client.ground(intent="Title field", screenshot_b64="cG5n")
        detail = str(error.value)
        assert "api=responses" in detail and "model=vision-model" in detail
        assert "reasoning_effort=low" in detail and "HTTP 400" in detail
        assert "Unsupported reasoning effort low" in detail and "attempt 3 (text)" in detail
    finally:
        await client.close()
