"""Guardrail policy engine + JSONL audit log.

Every action the agent wants to take passes through `check()` first. Decisions
(allowed or blocked, with a reason) are appended to the audit log so behavior
is fully reviewable after the fact. The kill switch is a file: create
`data/KILL` and the loop stops acting immediately.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bot_harness.config import PlatformPolicy, Settings

log = logging.getLogger(__name__)

# Actions that change state on a platform (vs. read-only browsing).
MUTATING_ACTIONS = {"post", "comment", "reply", "like", "follow", "upvote", "click_ref", "type_ref"}
PUBLISHING_ACTIONS = {"post", "comment", "reply"}


@dataclass
class Decision:
    allowed: bool
    reason: str


@dataclass
class Guardrails:
    settings: Settings
    policy: PlatformPolicy
    platform: str
    account: str
    # Optional Store-backed persistence: when set, daily post/comment limits
    # and duplicate detection survive restarts and are shared across processes
    # (daemon + one-off CLI runs). In-memory state remains as a fast path.
    store: Any | None = None  # bot_harness.storage.db.Store
    allow_live: bool = False  # explicit opt-in for account registration workflows
    force_dry_run: bool = False
    _recent_actions: deque[float] = field(default_factory=deque)
    _seen_hashes: set[str] = field(default_factory=set)
    _session_actions: int = 0
    _posting_timezone: ZoneInfo = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._posting_timezone = ZoneInfo(self.settings.persona_for(self.account).timezone_id)

    @property
    def dry_run(self) -> bool:
        if self.force_dry_run:
            return True
        if self.allow_live:
            return False
        # Dashboard override wins over both the policy file and the env default.
        override = self.settings.dry_run_override_file
        if override.exists():
            try:
                value = override.read_text(encoding="utf-8").strip().lower()
            except OSError:
                value = ""
            if value in ("true", "false"):
                return value == "true"
        return self.policy.dry_run or self.settings.dry_run_default

    def kill_switch_active(self) -> bool:
        return self.settings.kill_switch_file.exists()

    def check(
        self,
        *,
        action: str,
        target: str | None = None,
        content: str | None = None,
    ) -> Decision:
        """Decide whether an action may proceed. Pure logic — no side effects."""
        if self.kill_switch_active():
            return Decision(False, "kill switch active")
        if self.settings.paused_file.exists():
            return Decision(False, "worker paused")
        if not self.policy.enabled:
            return Decision(False, f"{self.platform} adapter disabled in policy")
        if self._session_actions >= self.policy.max_actions_per_session:
            return Decision(False, "max actions per session reached")

        now = time.time()
        while self._recent_actions and now - self._recent_actions[0] > 3600:
            self._recent_actions.popleft()
        if len(self._recent_actions) >= self.policy.rate_limits.actions_per_hour:
            return Decision(False, "hourly action rate limit reached")

        if target and self.policy.allowed_targets and target not in self.policy.allowed_targets:
            return Decision(False, f"target {target!r} not in allowlist")

        if content:
            lowered = content.lower()
            for term in self.policy.blocked_terms:
                if term.lower() in lowered:
                    return Decision(False, f"blocked term present: {term!r}")
            if action in PUBLISHING_ACTIONS:
                digest = hashlib.sha256(content.strip().lower().encode()).hexdigest()
                if digest in self._seen_hashes:
                    return Decision(False, "duplicate content already posted")

        local_time = datetime.now(self._posting_timezone)
        if action in MUTATING_ACTIONS and not (
            self.policy.posting_hours_start <= local_time.hour < self.policy.posting_hours_end
        ):
            return Decision(
                False, f"outside posting hours ({local_time:%Y-%m-%d %H:%M %Z}; "
                f"window {self.policy.posting_hours_start:02d}:00-"
                f"{self.policy.posting_hours_end:02d}:00 in {self._posting_timezone.key})",
            )

        return Decision(True, "ok")

    def _daily_limit_for(self, action: str) -> int | None:
        """Daily cap for a mutating action, or None if unlimited."""
        if action in ("post",):
            return self.policy.rate_limits.posts_per_day
        if action in ("comment", "reply"):
            return self.policy.rate_limits.comments_per_day
        return None

    async def check_async(
        self,
        *,
        action: str,
        target: str | None = None,
        content: str | None = None,
    ) -> Decision:
        """check() plus the Store-backed daily post/comment limit.

        The daily count lives in the actions table, so it survives restarts
        and is shared between the daemon and one-off CLI runs.
        """
        decision = self.check(action=action, target=target, content=content)
        if not decision.allowed or self.store is None:
            return decision
        if action not in MUTATING_ACTIONS:
            return decision
        daily_limit = self._daily_limit_for(action)
        if daily_limit is None:
            return decision
        count = await self.store.count_allowed_since(
            platform=self.platform,
            account=self.account,
            actions={action},
            since_epoch=time.time() - 86400,
        )
        if count >= daily_limit:
            return Decision(False, f"daily {action} limit reached ({daily_limit})")
        return decision

    def record(self, *, action: str, target: str | None = None, content: str | None = None) -> None:
        """Record an allowed action (call only after a passing check)."""
        self._recent_actions.append(time.time())
        self._session_actions += 1
        if content and action in PUBLISHING_ACTIONS:
            digest = hashlib.sha256(content.strip().lower().encode()).hexdigest()
            self._seen_hashes.add(digest)
            if self.store is not None:
                import asyncio

                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(self.store.mark_seen(
                        digest, self.platform, time.strftime("%Y-%m-%dT%H:%M:%S")
                    ))

    def audit(self, decision: Decision, action: str, **context: Any) -> None:
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "platform": self.platform,
            "account": self.account,
            "action": action,
            "allowed": decision.allowed,
            "reason": decision.reason,
            "dry_run": self.dry_run,
            **context,
        }
        path: Path = self.settings.audit_log_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        log.info(
            "audit %s action=%s allowed=%s reason=%s",
            self.platform, action, decision.allowed, decision.reason,
        )


def load_audit_log(path: Path, limit: int = 100) -> list[dict[str, Any]]:
    """Read the tail of the audit log (for status/dashboard)."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").strip().splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
