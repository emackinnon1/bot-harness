"""Registration wizard backend.

Drives sign-up via the browser agent loop with a handoff protocol: when the
loop hits a CAPTCHA or 2FA step it pauses and waits for the user to complete it
manually (dashboard "I've completed it" signal), then resumes. On success,
credentials are saved encrypted to the accounts registry.

Registration flows are per-platform and fragile (sign-up pages change often);
they are best-effort with manual handoff as the safety net. Manual credential
entry remains a first-class path via `bot-harness account add` / the dashboard.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from bot_harness.ai.client import AIClient
from bot_harness.browser.driver import BrowserDriver
from bot_harness.config import Settings, load_platform_policy
from bot_harness.email.provisioning import provision_email, suggest_username
from bot_harness.guardrails.policy import Guardrails
from bot_harness.secrets import encrypt_value, random_password
from bot_harness.storage.db import Store

log = logging.getLogger(__name__)

# Sign-up entry points per platform.
SIGNUP_URLS = {
    "reddit": "https://www.reddit.com/register/",
    "instagram": "https://www.instagram.com/accounts/signup/",
    "tiktok": "https://www.tiktok.com/signup",
    "bluesky": "https://bsky.app/",
    "mastodon": "",  # instance-specific; set via the wizard
}

# The wizard runs at most two agent-loop segments (20 + 10 steps), each
# recording at most one action. Posting caps sized for routine posting would
# abort sign-up mid-form, so registration gets this bounded budget instead.
REGISTRATION_ACTION_BUDGET = 40


def _registration_policy(policy):
    """Force live execution and relax only the volume caps for registration."""
    policy.enabled = True
    policy.dry_run = False
    policy.rate_limits.actions_per_hour = max(
        policy.rate_limits.actions_per_hour, REGISTRATION_ACTION_BUDGET
    )
    policy.max_actions_per_session = max(
        policy.max_actions_per_session, REGISTRATION_ACTION_BUDGET
    )
    return policy


# Phrases that indicate a CAPTCHA / 2FA handoff point in an observation.
HANDOFF_MARKERS = (
    "verify you are human", "i'm not a robot", "captcha",
    "enter the code", "verification code", "two-factor", "authenticator",
)


@dataclass
class RegistrationJob:
    platform: str
    account: str
    username: str
    email: str
    password: str
    status: str = "pending"  # pending | running | awaiting_handoff | done | failed
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    worker_job_id: int | None = None


class RegistrationManager:
    """Tracks in-flight registration jobs and their handoff state."""

    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self.jobs: dict[str, RegistrationJob] = {}
        self._handoff_events: dict[str, asyncio.Event] = {}

    def start(self, *, platform: str, account: str, username: str | None = None) -> RegistrationJob:
        if platform not in SIGNUP_URLS:
            raise ValueError(f"no registration flow for {platform!r}")
        job = RegistrationJob(
            platform=platform,
            account=account,
            username=username or suggest_username(account, platform),
            email=provision_email(self.settings, platform=platform, account=account),
            password=random_password(),
        )
        self.jobs[f"{platform}/{account}"] = job
        self._handoff_events[f"{platform}/{account}"] = asyncio.Event()
        return job

    async def persist(self, job: RegistrationJob) -> None:
        await self.store.upsert_registration_job(
            platform=job.platform,
            account=job.account,
            username=job.username,
            email=job.email,
            status=job.status,
            error=job.error,
            started_at=job.started_at,
        )

    def get(self, platform: str, account: str) -> RegistrationJob | None:
        return self.jobs.get(f"{platform}/{account}")

    def signal_handoff_done(self, platform: str, account: str) -> bool:
        """Called by the dashboard when the user finishes a CAPTCHA/2FA step."""
        event = self._handoff_events.get(f"{platform}/{account}")
        if event is None:
            return False
        event.set()
        return True

    async def _run_with_handoff(self, page, ai, guardrails, job: RegistrationJob):
        """Run the agent loop in segments, pausing at CAPTCHA/2FA handoffs.

        After each segment we check the latest observation for handoff markers;
        if found, the job waits (up to 10 minutes) for the user to signal
        completion via `signal_handoff_done`, then resumes with a fresh goal.
        """
        from bot_harness.core.agent_loop import run_agent_loop
        from bot_harness.perception.capture import perceive

        base_goal = (
            f"Register a new account on {job.platform} with username "
            f"{job.username}, email {job.email}, and password {job.password}. "
            "Fill in the sign-up form. If you see a CAPTCHA or verification "
            "code step, stop and wait - the user will complete it manually."
        )
        result = await run_agent_loop(
            page=page, ai=ai, guardrails=guardrails, goal=base_goal, max_steps=20
        )
        event = self._handoff_events.get(f"{job.platform}/{job.account}")
        while True:
            observation = await perceive(page)
            text = observation.to_text().lower()
            if not any(marker in text for marker in HANDOFF_MARKERS):
                return result
            job.status = "awaiting_handoff"
            await self.persist(job)
            log.info("registration %s/%s awaiting manual handoff", job.platform, job.account)
            try:
                if job.worker_job_id is not None:
                    from bot_harness.storage.jobs import JobRepository

                    jobs = JobRepository(self.store.path)
                    await jobs.awaiting_input(job.worker_job_id)
                    deadline = time.time() + 600
                    while time.time() < deadline:
                        state = await jobs.get(job.worker_job_id)
                        if state["cancel_requested"]:
                            raise RuntimeError("Registration cancelled")
                        if state["input_received"]:
                            await jobs.resume(job.worker_job_id)
                            break
                        await asyncio.sleep(2)
                    else:
                        raise TimeoutError
                else:
                    await asyncio.wait_for(event.wait(), timeout=600)
            except TimeoutError:
                job.error = "handoff timed out after 10 minutes"
                await self.persist(job)
                raise TimeoutError(job.error) from None
            if event is not None:
                event.clear()
            job.status = "running"
            await self.persist(job)
            log.info("registration %s/%s resuming after handoff", job.platform, job.account)
            result = await run_agent_loop(
                page=page, ai=ai, guardrails=guardrails,
                goal=f"Continue registering {job.username} on {job.platform}. "
                     "The user has completed the verification step.",
                max_steps=10,
            )

    async def run(self, job: RegistrationJob) -> RegistrationJob:
        """Drive registration for one job. Returns the finished job."""
        job.status = "running"
        await self.persist(job)
        driver = BrowserDriver(self.settings)
        try:
            page = await driver.launch(job.platform, job.account)
            from bot_harness.actions import human

            signup_url = SIGNUP_URLS[job.platform]
            if signup_url and page.url == "about:blank":
                await human.human_navigate(page, signup_url)

            ai = AIClient(self.settings)
            try:
                policy = _registration_policy(
                    load_platform_policy(Path("config"), job.platform)
                )
                guardrails = Guardrails(
                    settings=self.settings, policy=policy,
                    platform=job.platform, account=job.account, store=self.store,
                    allow_live=True,
                )
                result = await self._run_with_handoff(page, ai, guardrails, job)
            finally:
                await ai.close()

            if not result.completed or job.error:
                job.status = "failed"
                job.error = job.error or result.reason
                if result.history:
                    from bot_harness.core.agent_loop import describe_step

                    trace = "\n".join(describe_step(step) for step in result.history)
                    log.info("registration %s/%s failed; step trace:\n%s",
                             job.platform, job.account, trace)
                    job.error = f"{job.error}\nStep trace:\n{trace}"
                await self.persist(job)
                return job

            await self.store.upsert_account(
                platform=job.platform, account=job.account, username=job.username,
                email=job.email,
                password_encrypted=encrypt_value(job.password, self.settings.harness_master_key),
                status="needs_relogin",
            )
            job.status = "needs_verification"
            job.error = "Registration flow completed; signed-in identity must be verified manually"
            await self.persist(job)
            log.info("registration complete for %s/%s", job.platform, job.account)
            return job
        except Exception as exc:  # noqa: BLE001 - wizard must report, not crash
            job.status = "failed"
            job.error = str(exc)
            await self.persist(job)
            log.exception("registration failed for %s/%s", job.platform, job.account)
            return job
        finally:
            await driver.close()

        

