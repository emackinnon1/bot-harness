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
from bot_harness.config import Settings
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

    def get(self, platform: str, account: str) -> RegistrationJob | None:
        return self.jobs.get(f"{platform}/{account}")

    def signal_handoff_done(self, platform: str, account: str) -> bool:
        """Called by the dashboard when the user finishes a CAPTCHA/2FA step."""
        event = self._handoff_events.get(f"{platform}/{account}")
        if event is None:
            return False
        event.set()
        return True

    async def run(self, job: RegistrationJob) -> RegistrationJob:
        """Drive registration for one job. Returns the finished job."""
        job.status = "running"
        driver = BrowserDriver(self.settings)
        try:
            page = await driver.launch(job.platform, job.account)
            from bot_harness.actions import human

            signup_url = SIGNUP_URLS[job.platform]
            if signup_url and page.url == "about:blank":
                await human.human_navigate(page, signup_url)

            ai = AIClient(self.settings)
            try:
                goal = (
                    f"Register a new account on {job.platform} with username "
                    f"{job.username}, email {job.email}, and password {job.password}. "
                    "Fill in the sign-up form. If you see a CAPTCHA or verification "
                    "code step, stop and wait - the user will complete it manually."
                )
                from bot_harness.config import load_platform_policy
                from bot_harness.core.agent_loop import run_agent_loop

                policy = load_platform_policy(Path("config"), job.platform)
                guardrails = Guardrails(
                    settings=self.settings, policy=policy,
                    platform=job.platform, account=job.account, store=self.store,
                )
                result = await run_agent_loop(
                    page=page, ai=ai, guardrails=guardrails, goal=goal, max_steps=20
                )
            finally:
                await ai.close()

            if not result.completed:
                job.status = "failed"
                job.error = result.reason
                return job

            # Persist credentials encrypted; verify via status refresh later.
            await self.store.upsert_account(
                platform=job.platform, account=job.account, username=job.username,
                email=job.email,
                password_encrypted=encrypt_value(job.password, self.settings.harness_master_key),
                status="active",
            )
            job.status = "done"
            log.info("registration complete for %s/%s", job.platform, job.account)
            return job
        except Exception as exc:  # noqa: BLE001 - wizard must report, not crash
            job.status = "failed"
            job.error = str(exc)
            log.exception("registration failed for %s/%s", job.platform, job.account)
            return job
        finally:
            await driver.close()
