"""OpenAI-compatible AI client.

Works against Ollama, llama.cpp, vLLM, LM Studio, etc. — anything exposing
`/v1/chat/completions` for planning and `/v1/responses` for visual grounding.
Structured JSON output is requested and validated with pydantic; malformed
replies raise instead of being silently trusted.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from bot_harness.config import Settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class AIError(RuntimeError):
    pass


class AIClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            base_url=settings.ai_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.ai_api_key}"},
            timeout=120.0,
        )

    async def close(self) -> None:
        await self._client.aclose()

    @classmethod
    def _failure_detail(cls, exc: Exception) -> str:
        if isinstance(exc, httpx.HTTPStatusError):
            body = exc.response.text.strip()
            if len(body) > 1000:
                body = body[:1000] + " [truncated]"
            return f"HTTP {exc.response.status_code}: {body or '(empty response body)'}"
        return f"{type(exc).__name__}: {str(exc) or 'no additional details'}"

    @classmethod
    def _response_output_text(cls, data: Any) -> str:
        if not isinstance(data, dict):
            raise AIError("Responses API returned an invalid response object")
        if data.get("status") != "completed":
            detail = str(data.get("incomplete_details") or data.get("error") or "")[:1000]
            raise AIError(f"Responses API status={data.get('status')!r}: {detail}")
        output = data.get("output")
        if not isinstance(output, list):
            raise AIError("Responses API returned an invalid output list")
        chunks: list[str] = []
        for item in output:
            if not isinstance(item, dict):
                raise AIError("Responses API returned an invalid output item")
            if item.get("type") != "message":
                continue
            if item.get("role") != "assistant":
                raise AIError("Responses API returned a non-assistant message")
            content = item.get("content")
            if not isinstance(content, list):
                raise AIError("Responses API returned invalid message content")
            for part in content:
                if not isinstance(part, dict):
                    raise AIError("Responses API returned an invalid content item")
                if part.get("type") == "refusal":
                    raise AIError("Responses API model refused grounding")
                if part.get("type") == "output_text":
                    text = part.get("text")
                    if not isinstance(text, str):
                        raise AIError("Responses API returned invalid output text")
                    chunks.append(text)
        text = "".join(chunks)
        if not text.strip():
            raise AIError("Responses API returned no answer text; reasoning is not an answer")
        return text

    async def chat_json(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        schema: type[T],
        max_retries: int = 2,
        read_timeout_seconds: float | None = None,
    ) -> T:
        """Call chat completions and parse the reply into `schema`.

        Structured output is requested as a strict JSON schema derived from
        the pydantic model. Some servers (e.g. LM Studio) reject
        `json_object` but accept `json_schema`; others do the reverse. On
        HTTP 400, try alternative formats, ending with text output that is
        still schema-validated. Other failures retry the same format.
        """
        formats: list[dict[str, Any]] = [
            {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__.lower(),
                    "schema": schema.model_json_schema(),
                    "strict": True,
                },
            },
            {"type": "json_object"},
            {"type": "text"},
        ]
        format_index = 0
        timeout = self._client.timeout
        if read_timeout_seconds is not None:
            timeout = httpx.Timeout(
                connect=timeout.connect, read=read_timeout_seconds,
                write=timeout.write, pool=timeout.pool,
            )
        last_error: Exception | None = None
        failures: list[str] = []
        for attempt in range(max_retries + 1):
            fmt = formats[format_index]
            payload = {
                "model": model,
                "messages": messages,
                "temperature": 0.4,
                "response_format": fmt,
            }
            try:
                resp = await self._client.post("/chat/completions", json=payload, timeout=timeout)
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                return schema.model_validate_json(content)
            except (
                httpx.HTTPError, KeyError, IndexError, ValidationError, json.JSONDecodeError
            ) as exc:
                last_error = exc
                detail = self._failure_detail(exc)
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400:
                    format_index = min(format_index + 1, len(formats) - 1)
                failure = f"attempt {attempt + 1} ({fmt['type']}): {detail}"
                failures.append(failure)
                log.warning("AI call failed (model=%s): %s", model, failure)
        raise AIError(
            f"AI call failed after {max_retries + 1} attempts (model={model}):\n"
            + "\n".join(failures)
        ) from last_error

    async def plan(
        self, *, goal: str, observation_text: str, screenshot_b64: str | None = None,
    ) -> Plan:
        content: str | list[dict[str, Any]] = f"Goal: {goal}\n\nPage:\n{observation_text}"
        if screenshot_b64:
            content = [
                {"type": "text", "text": content},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{screenshot_b64}",
                }},
            ]
        return await self.chat_json(
            model=self.settings.grounding_model if screenshot_b64 else self.settings.planner_model,
            messages=[
                {"role": "system", "content": VISION_PLANNER_SYSTEM if screenshot_b64
                 else PLANNER_SYSTEM},
                {"role": "user", "content": content},
            ],
            schema=Plan,
            read_timeout_seconds=(
                self.settings.visual_planning_read_timeout_seconds if screenshot_b64 else None
            ),
        )

    async def ground(self, *, intent: str, screenshot_b64: str) -> Grounding:
        schema = Grounding.model_json_schema()
        schema.update(additionalProperties=False, required=list(schema["properties"]))
        formats: list[dict[str, Any]] = [
            {"type": "json_schema", "name": "grounding", "schema": schema, "strict": True},
            {"type": "text"},
        ]
        format_index = 0
        failures: list[str] = []
        last_error: Exception | None = None
        model = self.settings.grounding_model
        effort = self.settings.grounding_reasoning_effort
        coordinates = (
            "normalized coordinates from 0 to 1000 on each axis, with the origin at "
            "the top left. Do not return pixel coordinates"
            if self.settings.grounding_coordinate_mode == "normalized" else "screenshot pixels"
        )
        for attempt in range(3):
            fmt = formats[format_index]
            payload = {
                "model": model,
                "instructions": GROUNDING_SYSTEM.replace("{coordinates}", coordinates),
                "input": [{
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": f"Locate the UI element for: {intent}"},
                        {"type": "input_image",
                         "image_url": f"data:image/png;base64,{screenshot_b64}"},
                    ],
                }],
                "reasoning": {"effort": effort},
                "text": {"format": fmt},
                "temperature": 0.4,
                "store": False,
            }
            try:
                response = await self._client.post("/responses", json=payload)
                response.raise_for_status()
                return Grounding.model_validate_json(self._response_output_text(response.json()))
            except (httpx.HTTPError, json.JSONDecodeError, ValidationError, AIError) as exc:
                last_error = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400:
                    format_index = min(format_index + 1, len(formats) - 1)
                failure = f"attempt {attempt + 1} ({fmt['type']}): {self._failure_detail(exc)}"
                failures.append(failure)
                log.warning(
                    "AI grounding failed (api=responses, model=%s, reasoning_effort=%s): %s",
                    model, effort, failure,
                )
        raise AIError(
            f"AI grounding failed after 3 attempts "
            f"(api=responses, model={model}, reasoning_effort={effort}):\n"
            + "\n".join(failures)
        ) from last_error


class Plan(BaseModel):
    """One planner decision. `action` is one of the supported primitives."""

    action: str  # click_ref | type_ref | scroll | navigate | done | wait
    ref_id: str | None = None
    intent: str | None = None
    text_target: Literal["title", "body", "other"]
    text: str | None = None
    url: str | None = None
    reasoning: str = ""


class Grounding(BaseModel):
    x: float
    y: float
    confidence: float = 0.0


PLANNER_SYSTEM = """You are a browser agent. Given a goal and a list of page elements
(each with an id like [e12], role, name, and position), choose exactly ONE next action.
Reply with JSON only:
{"action": "click_ref"|"type_ref"|"scroll"|"navigate"|"done"|"wait",
 "ref_id": "...", "text_target": "title"|"body"|"other",
 "text": "...", "url": "...", "reasoning": "..."}
Use click_ref/type_ref with a ref_id from the list. Use done when the goal is achieved.
Always set text_target: use title/body for those post fields and other otherwise.
For type_ref, classify the target field as title, body, or other. Never invent element ids.
Never return click_ref/type_ref without a ref_id from the listed elements."""

VISION_PLANNER_SYSTEM = """You are a browser agent operating from the attached screenshot.
Choose exactly ONE next action based on what is actually visible.
Reply with JSON only:
{"action": "click_ref"|"type_ref"|"scroll"|"navigate"|"done"|"wait",
 "intent": "precise visual description of the target control",
 "text_target": "title"|"body"|"other",
 "text": "...", "url": "...", "reasoning": "..."}
For click_ref/type_ref, provide intent describing the visible button or field
and its location; do not invent ref_id values. For type_ref, also provide text.
Never return click_ref/type_ref without a non-empty visual intent.
For type_ref, classify a post title field as title, the post body editor as body,
and any other text field as other. The application may replace the text for title
or body targets with the exact supplied content. Always set text_target to other
when the action does not type into a title or body field.
For an empty input or text editor with visible placeholder text inside it, quote
the placeholder and ask to click the center of that text, not the field border.
Describe nearby controls to distinguish the field. Do not mistake a separate label
for a placeholder or describe the field as below its own placeholder.
If a field already shows incorrect text, use type_ref with the exact required
text instead of clicking it again; typing replaces the focused field's value.
Do not wait for element references: screenshots are your source of page controls.
Use wait only for a visible loading state. Use done only when the goal is visibly achieved.
Never solve or bypass a CAPTCHA or human verification; stop for manual completion."""

GROUNDING_SYSTEM = """You are a visual grounding model. Given a screenshot and an intent,
return JSON only: {"x": <number>, "y": <number>, "confidence": 0.0-1.0}
for the center of the target UI element. If the intent asks for the center of
text inside an element, target the text instead. Use {coordinates}. Do not guess
when the target is absent or ambiguous: report confidence below 0.7."""
