"""Content generation for queue briefs and behavior-driven posts.

Queue items may carry either exact text (posted verbatim) or a brief
(topic + persona). This module turns a brief into final text using the
planner model, with structured JSON output validated by pydantic.
"""

from __future__ import annotations

from pydantic import BaseModel

from bot_harness.ai.client import AIClient


class GeneratedContent(BaseModel):
    text: str
    rationale: str = ""


CONTENT_SYSTEM = """You write social media posts and comments as a persona.
Given a brief (topic, tone, platform) and optional persona description, produce
content that fits the platform and persona. Reply with JSON only:
{"text": "<final content>", "rationale": "<one sentence>"}
Keep it natural, varied, and within reasonable length for the platform.
Never include placeholders or instructions in the text."""


async def generate_content(
    ai: AIClient,
    *,
    brief: str,
    persona: str = "",
    platform: str = "",
) -> GeneratedContent:
    """Generate post/comment text from a brief using the planner model."""
    user = f"Brief: {brief}"
    if persona:
        user += f"\nPersona: {persona}"
    if platform:
        user += f"\nPlatform: {platform}"
    return await ai.chat_json(
        model=ai.settings.planner_model,
        messages=[
            {"role": "system", "content": CONTENT_SYSTEM},
            {"role": "user", "content": user},
        ],
        schema=GeneratedContent,
        read_timeout_seconds=ai.settings.content_generation_read_timeout_seconds,
    )
