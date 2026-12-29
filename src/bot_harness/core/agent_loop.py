"""Agent loop: perceive -> plan -> guardrail check -> act -> verify -> log.

Dry-run mode plans and audits but never acts. The loop stops on `done`,
on a blocked decision, or when the kill switch appears. Screenshot-only
planning uses visual intent and grounding instead of inventing element refs.
"""

from __future__ import annotations

import logging
import math
from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from patchright.async_api import Page

from bot_harness.actions import human
from bot_harness.ai.client import AIClient, AIError, Plan
from bot_harness.guardrails.policy import Guardrails
from bot_harness.perception.capture import perceive
from bot_harness.perception.models import Observation

log = logging.getLogger(__name__)
MIN_GROUNDING_CONFIDENCE = 0.7


class ActionError(RuntimeError):
    pass


@dataclass(frozen=True)
class StepRecord:
    """One perceive/plan iteration, kept so a failed run can be diagnosed."""

    step: int
    url: str
    title: str
    action: str
    ref_id: str | None
    reasoning: str
    intent: str | None = None


@dataclass
class LoopResult:
    steps: int
    completed: bool
    reason: str
    last_step: StepRecord | None = None
    history: list[StepRecord] = field(default_factory=list)


def describe_step(step: StepRecord) -> str:
    target = f" ref={step.ref_id}" if step.ref_id else ""
    if step.intent:
        target += f" intent={step.intent}"
    reasoning = step.reasoning.strip().replace("\n", " ")
    if len(reasoning) > 120:
        reasoning = reasoning[:117] + "..."
    suffix = f" — {reasoning}" if reasoning else ""
    return f"step {step.step}: {step.action}{target} on {step.url}{suffix}"


def _save_grounding_frame(path: Path, screenshot_b64: str) -> str:
    try:
        image = b64decode(screenshot_b64, validate=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as frame:
            temporary_path = Path(frame.name)
            try:
                frame.write(image)
                frame.close()
                temporary_path.replace(path)
            finally:
                temporary_path.unlink(missing_ok=True)
    except (OSError, Base64Error) as exc:
        return f"; diagnostic screenshot could not be saved: {exc}"
    return f"; diagnostic screenshot saved locally at {path}"


def _action_target_error(plan: Plan, observation: Observation) -> str | None:
    if plan.action not in {"click_ref", "type_ref"}:
        return None
    if plan.action == "type_ref" and not plan.text:
        return "type_ref requires non-empty text"
    el = observation.element_by_ref(plan.ref_id) if plan.ref_id else None
    if el is not None and el.width > 0 and el.height > 0:
        return None
    intent = plan.intent or (el.name if el is not None else None)
    if not intent or not observation.screenshot_b64:
        return ("click_ref/type_ref requires a valid ref_id or visual intent "
                "with a screenshot")
    return None


def _reddit_destination_state(current_url: str, composer_url: str) -> str | None:
    expected = urlsplit(composer_url)
    current = urlsplit(current_url)
    if current.scheme != "https" or current.hostname not in {
        "reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com",
    }:
        return None
    expected_parts = expected.path.strip("/").lower().split("/")
    current_parts = current.path.strip("/").lower().split("/")
    if len(expected_parts) != 3 or expected_parts[2] != "submit":
        return None
    if current_parts == expected_parts:
        return "composer"
    expected_route, expected_name = expected_parts[:2]
    permalink_roots = {(expected_route, expected_name)}
    if expected_route == "user":
        permalink_roots.add(("r", f"u_{expected_name}"))
    if (
        len(current_parts) >= 5
        and tuple(current_parts[:2]) in permalink_roots
        and current_parts[2] == "comments"
    ):
        return "permalink"
    return None


def _reddit_destination_change_error(
    plan: Plan, observation: Observation,
) -> str | None:
    if plan.action != "click_ref":
        return None
    element = observation.element_by_ref(plan.ref_id) if plan.ref_id else None
    description = " ".join((plan.intent or "", element.name if element else "")).lower()
    if any(term in description for term in ("community", "subreddit", "destination")):
        return "refusing to change the explicitly configured Reddit destination"
    return None


async def _execute(
    page: Page, plan: Plan, observation: Observation, ai: AIClient,
    *, grounding_capture: Path | None, normalized_grounding: bool,
) -> None:
    if plan.action in {"click_ref", "type_ref"}:
        if plan.action == "type_ref" and not plan.text:
            raise ActionError("type_ref requires non-empty text")
        el = observation.element_by_ref(plan.ref_id) if plan.ref_id else None
        if el is not None and el.width > 0 and el.height > 0:
            x, y = el.center
        else:
            intent = plan.intent or (el.name if el is not None else None)
            if not intent or not observation.screenshot_b64:
                raise ActionError("click_ref/type_ref requires a valid ref_id or visual intent "
                                  "with a screenshot")
            try:
                point = await ai.ground(intent=intent, screenshot_b64=observation.screenshot_b64)
            except AIError as exc:
                raise ActionError(f"Visual grounding failed: {exc}") from exc
            if not math.isfinite(point.confidence) or not (
                MIN_GROUNDING_CONFIDENCE <= point.confidence <= 1
            ):
                reason = (f"Visual grounding confidence {point.confidence} is below "
                          f"the required {MIN_GROUNDING_CONFIDENCE}, or invalid")
                if grounding_capture is not None and (
                    0 <= point.confidence < MIN_GROUNDING_CONFIDENCE
                ):
                    reason += _save_grounding_frame(grounding_capture, observation.screenshot_b64)
                raise ActionError(reason)
            viewport = page.viewport_size
            x, y = point.x, point.y
            if viewport is not None and normalized_grounding:
                x = x / 1000 * viewport["width"]
                y = y / 1000 * viewport["height"]
            if viewport is None or not (
                math.isfinite(x) and math.isfinite(y)
                and 0 <= x < viewport["width"] and 0 <= y < viewport["height"]
            ):
                raise ActionError("Visual grounding coordinates are outside the viewport "
                                  "or viewport bounds are unavailable")
            log.info("visual grounding intent=%s x=%.1f y=%.1f confidence=%.2f",
                     intent, x, y, point.confidence)
        await human.human_click(page, x, y)
        if plan.action == "type_ref" and plan.text is not None:
            await human.human_type(page, plan.text)
    elif plan.action == "scroll":
        await human.human_scroll(page)
    elif plan.action == "navigate" and plan.url:
        await human.human_navigate(page, plan.url)
    elif plan.action == "wait":
        await human.human_wait(page)
    else:
        raise ActionError(f"Unsupported or incomplete action {plan.action!r}")


async def run_agent_loop(
    *,
    page: Page,
    ai: AIClient,
    guardrails: Guardrails,
    goal: str,
    exact_text: str | None = None,
    exact_title: str | None = None,
    required_reddit_composer: str | None = None,
    max_steps: int = 15,
) -> LoopResult:
    history: list[StepRecord] = []
    grounding_capture = (
        guardrails.settings.data_dir / "last-low-confidence-grounding.png"
        if guardrails.settings.capture_low_confidence_grounding else None
    )
    for step in range(1, max_steps + 1):
        if guardrails.kill_switch_active():
            last = history[-1] if history else None
            reason = "kill switch active"
            if last is not None:
                reason += f" (last: {describe_step(last)})"
            return LoopResult(step - 1, False, reason, last_step=last, history=history)
        destination_state = None
        if required_reddit_composer is not None:
            destination_state = _reddit_destination_state(page.url, required_reddit_composer)
            if destination_state is None:
                reason = (
                    f"required Reddit destination changed: expected composer "
                    f"{required_reddit_composer}, current page {page.url}"
                )
                log.warning("%s", reason)
                return LoopResult(step - 1, False, reason,
                                  last_step=history[-1] if history else None, history=history)
        observation = await perceive(page, ax_tree=guardrails.settings.ax_tree_enabled)
        try:
            if observation.elements:
                plan = await ai.plan(goal=goal, observation_text=observation.to_text())
            else:
                plan = await ai.plan(goal=goal, observation_text=observation.to_text(),
                                     screenshot_b64=observation.screenshot_b64)
        except AIError as exc:
            reason = f"planning failed at step {step} on {observation.url}: {exc}"
            log.warning("%s", reason)
            return LoopResult(step - 1, False, reason, last_step=history[-1] if history else None,
                              history=history)
        if plan.action == "type_ref":
            if plan.text_target == "body" and exact_text is not None:
                plan = plan.model_copy(update={"text": exact_text})
            elif plan.text_target == "title" and exact_title is not None:
                plan = plan.model_copy(update={"text": exact_title})
        record = StepRecord(
            step=step, url=observation.url, title=observation.title,
            action=plan.action, ref_id=plan.ref_id, reasoning=plan.reasoning, intent=plan.intent,
        )
        if required_reddit_composer is not None:
            target_change_error = _reddit_destination_change_error(plan, observation)
            if target_change_error:
                reason = f"blocked: {target_change_error}"
                return LoopResult(
                    step - 1, False, f"{reason} (last: {describe_step(record)})",
                    last_step=record, history=[*history, record],
                )
        if (
            history
            and plan.action == "click_ref"
            and plan.text is None
            and plan.url is None
            and history[-1].action == "click_ref"
            and history[-1].url == observation.url
            and history[-1].intent == plan.intent
        ):
            return LoopResult(
                step - 1, False,
                f"blocked: repeated click on unchanged page (last: {describe_step(record)})",
                last_step=record, history=[*history, record],
            )
        history.append(record)
        log.info(
            "step %d plan=%s ref=%s intent=%s reasoning=%s",
            step, plan.action, plan.ref_id, plan.intent, plan.reasoning,
        )

        if plan.action == "done":
            if required_reddit_composer is not None and destination_state != "permalink":
                reason = (
                    "blocked: behavior reported done before a post permalink for the "
                    f"required destination was visible ({page.url})"
                )
                return LoopResult(step - 1, False, f"{reason} (last: {describe_step(record)})",
                                  last_step=record, history=history)
            # Audit terminal decisions too, so every run leaves a trace.
            decision = guardrails.check(action="done", target=observation.url)
            guardrails.audit(decision, "done", ref_id=plan.ref_id, reasoning=plan.reasoning)
            return LoopResult(step, True, "planner reported done",
                              last_step=record, history=history)

        if required_reddit_composer is not None and destination_state == "permalink":
            reason = ("blocked: refusing further browser actions after reaching the "
                      f"destination post permalink {page.url}")
            return LoopResult(step - 1, False, f"{reason} (last: {describe_step(record)})",
                              last_step=record, history=history)

        decision = guardrails.check(
            action=plan.action,
            target=plan.url or plan.ref_id,
            content=plan.text,
        )
        if not decision.allowed:
            guardrails.audit(decision, plan.action, ref_id=plan.ref_id, reasoning=plan.reasoning)
            return LoopResult(step - 1, False,
                              f"blocked: {decision.reason} (last: {describe_step(record)})",
                              last_step=record, history=history)
        target_error = _action_target_error(plan, observation)
        if target_error:
            reason = f"invalid planner action at step {step}: {target_error}"
            log.warning("%s", reason)
            return LoopResult(step - 1, False, f"{reason} (last: {describe_step(record)})",
                              last_step=record, history=history)
        guardrails.audit(decision, plan.action, ref_id=plan.ref_id, reasoning=plan.reasoning)
        if guardrails.dry_run:
            log.info("dry-run: would execute %s", plan.action)
            continue

        try:
            await _execute(
                page, plan, observation, ai, grounding_capture=grounding_capture,
                normalized_grounding=guardrails.settings.grounding_coordinate_mode == "normalized",
            )
        except ActionError as exc:
            reason = f"action failed: {exc} (last: {describe_step(record)})"
            log.warning("%s", reason)
            return LoopResult(step - 1, False, reason, last_step=record, history=history)
        guardrails.record(action=plan.action, target=plan.url or plan.ref_id, content=plan.text)
        await human.human_wait(page)

    last = history[-1] if history else None
    reason = "max steps reached"
    if last is not None:
        reason += f" (last: {describe_step(last)})"
    return LoopResult(max_steps, False, reason, last_step=last, history=history)
