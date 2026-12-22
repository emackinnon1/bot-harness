"""Agent loop: perceive -> plan -> guardrail check -> act -> verify -> log.

Dry-run mode plans and audits but never acts. The loop stops on `done`,
on a blocked decision, or when the kill switch appears.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from patchright.async_api import Page

from bot_harness.actions import human
from bot_harness.ai.client import AIClient, Plan
from bot_harness.guardrails.policy import Guardrails
from bot_harness.perception.capture import perceive
from bot_harness.perception.models import Observation

log = logging.getLogger(__name__)


@dataclass
class LoopResult:
    steps: int
    completed: bool
    reason: str


async def _execute(page: Page, plan: Plan, observation: Observation) -> None:
    if plan.action == "click_ref" and plan.ref_id:
        el = observation.element_by_ref(plan.ref_id)
        if el is not None:
            await human.human_click(page, *el.center)
    elif plan.action == "type_ref" and plan.ref_id and plan.text:
        el = observation.element_by_ref(plan.ref_id)
        if el is not None:
            await human.human_click(page, *el.center)
            await human.human_type(page, plan.text)
    elif plan.action == "scroll":
        await human.human_scroll(page)
    elif plan.action == "navigate" and plan.url:
        await human.human_navigate(page, plan.url)
    elif plan.action == "wait":
        await human.human_wait(page)


async def run_agent_loop(
    *,
    page: Page,
    ai: AIClient,
    guardrails: Guardrails,
    goal: str,
    max_steps: int = 15,
) -> LoopResult:
    for step in range(1, max_steps + 1):
        if guardrails.kill_switch_active():
            return LoopResult(step - 1, False, "kill switch active")
        observation = await perceive(page, ax_tree=guardrails.settings.ax_tree_enabled)
        plan: Plan = await ai.plan(goal=goal, observation_text=observation.to_text())
        log.info(
            "step %d plan=%s ref=%s reasoning=%s",
            step, plan.action, plan.ref_id, plan.reasoning,
        )

        if plan.action == "done":
            # Audit terminal decisions too, so every run leaves a trace.
            decision = guardrails.check(action="done", target=observation.url)
            guardrails.audit(decision, "done", ref_id=plan.ref_id, reasoning=plan.reasoning)
            return LoopResult(step, True, "planner reported done")

        decision = guardrails.check(
            action=plan.action,
            target=plan.url or plan.ref_id,
            content=plan.text,
        )
        guardrails.audit(decision, plan.action, ref_id=plan.ref_id, reasoning=plan.reasoning)
        if not decision.allowed:
            return LoopResult(step - 1, False, f"blocked: {decision.reason}")
        if guardrails.dry_run:
            log.info("dry-run: would execute %s", plan.action)
            continue

        await _execute(page, plan, observation)
        guardrails.record(action=plan.action, target=plan.url or plan.ref_id, content=plan.text)
        await human.human_wait(page)

    return LoopResult(max_steps, False, "max steps reached")
