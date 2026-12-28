"""Configuration: environment settings and per-platform YAML policies."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Persona(BaseModel):
    """Browser identity. Deliberately x86_64 Chrome so nothing leaks ARM/Pi/headless.

    All fields must be internally consistent: the UA OS string, viewport,
    locale, timezone, and Accept-Language must agree with each other and
    with the account's exit-IP region.
    """

    name: str = "default"
    user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    os_string: str = "Linux x86_64"  # must match the UA's OS token
    viewport_width: int = 1280
    viewport_height: int = 800
    locale: str = "en-US"
    timezone_id: str = "America/New_York"
    accept_language: str = "en-US,en;q=0.9"
    hardware_concurrency: int = 8
    device_memory: int = 8


def load_personas(config_dir: Path) -> dict[str, Persona]:
    """Load config/personas.yaml into {name: Persona}. Empty if missing."""
    path = config_dir / "personas.yaml"
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    personas = {}
    for name, values in (data.get("personas") or {}).items():
        personas[name] = Persona(name=name, **values)
    return personas


def load_proxy_config(config_dir: Path) -> dict[str, dict]:
    """Load config/proxies.yaml into {account: proxy dict}. Empty if missing."""
    path = config_dir / "proxies.yaml"
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    return data.get("accounts") or {}


class RateLimits(BaseModel):
    actions_per_hour: int = 20
    posts_per_day: int = 5
    comments_per_day: int = 10


class PlatformPolicy(BaseModel):
    """Per-platform guardrails. `enabled=False` means the adapter refuses to act."""

    enabled: bool = False
    dry_run: bool = True
    rate_limits: RateLimits = Field(default_factory=RateLimits)
    # Empty list = no restriction. Non-empty = only these targets are allowed.
    allowed_targets: list[str] = Field(default_factory=list)
    blocked_terms: list[str] = Field(default_factory=list)
    posting_hours_start: int = 8
    posting_hours_end: int = 22
    max_actions_per_session: int = 20


class Behavior(BaseModel):
    """A named, prompt-driven autonomous behavior definition."""

    name: str
    platform: str
    account: str = "default"
    prompt: str  # free-form persona/goal, e.g. "You are a funny gardening hobbyist..."
    start_urls: list[str] = Field(default_factory=list)
    interval_minutes: float = 240.0
    enabled: bool = False
    dry_run: bool = True


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ai_base_url: str = "http://localhost:11434/v1"
    ai_api_key: str = "test-token-123"
    planner_model: str = "meta/muse-glimmer-1.5"
    content_generation_read_timeout_seconds: float = Field(
        default=300.0, gt=0, allow_inf_nan=False,
    )
    visual_planning_read_timeout_seconds: float = Field(
        default=300.0, gt=0, allow_inf_nan=False,
    )
    grounding_model: str = "meta/muse-glimmer-1.5"
    grounding_reasoning_effort: Literal["low", "medium", "high", "xhigh"] = "low"
    grounding_coordinate_mode: Literal["pixels", "normalized"] = "pixels"
    capture_low_confidence_grounding: bool = False

    # Daemon tuning
    daemon_poll_seconds: float = 30.0
    status_refresh_minutes: float = 60.0
    # Opt-in hybrid perception: CDP accessibility tree (experimental).
    ax_tree_enabled: bool = False

    data_dir: Path = Path("data")
    profiles_dir: Path = Path("data/profiles")
    audit_log_path: Path = Path("data/audit.jsonl")
    dry_run_default: bool = True
    kill_switch_file: Path = Path("data/KILL")
    # Dashboard control flags (file-based, like the kill switch, so the
    # sync guardrail/scheduler code can read them without a DB round-trip).
    paused_file: Path = Path("data/PAUSED")
    dry_run_override_file: Path = Path("data/DRY_RUN_OVERRIDE")

    dashboard_token: str = ""
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8080

    persona: Persona = Field(default_factory=Persona)

    # Accounts registry encryption (see secrets.py). Generate with
    # `bot-harness secrets init`. If lost, stored credentials are unrecoverable.
    harness_master_key: str = ""

    # Email provisioning: plus-addressing on an existing mailbox, or a
    # catch-all domain you control (Cloudflare Email Routing).
    email_mode: str = "plus"  # "plus" | "catchall"
    email_base_address: str = ""  # e.g. you@gmail.com (plus mode)
    email_domain: str = ""  # e.g. yourdomain.com (catchall mode)

    # IMAP verification-code retrieval (app password, not main password).
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_poll_seconds: float = 10.0

    # Legacy single-account fields (deprecated; migrated into the accounts
    # registry on first Store.init() when the table is empty).
    bluesky_handle: str = ""
    bluesky_password: str = ""
    mastodon_base_url: str = "https://mastodon.social"
    mastodon_access_token: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "harness.db"

    def profile_dir(self, platform: str, account: str) -> Path:
        return self.profiles_dir / f"{platform}-{account}"

    def persona_for(self, account: str, config_dir: Path | None = None) -> Persona:
        """Resolve the persona for an account.

        Lookup order: account slug matches a persona name in
        config/personas.yaml, then the first persona in the file, then the
        built-in default. Each account should get its own persona so
        fingerprints don't correlate across accounts.
        """
        personas = load_personas(config_dir or Path("config"))
        if account in personas:
            return personas[account]
        if personas:
            return next(iter(personas.values()))
        return self.persona

    def proxy_for(self, account: str, config_dir: Path | None = None) -> dict | None:
        """Return the proxy binding for an account, or None (direct connection)."""
        return load_proxy_config(config_dir or Path("config")).get(account)


def load_platform_policy(config_dir: Path, platform: str) -> PlatformPolicy:
    """Load config/<platform>.yaml; fall back to the safest defaults if absent."""
    path = config_dir / f"{platform}.yaml"
    if not path.exists():
        return PlatformPolicy()
    data = yaml.safe_load(path.read_text()) or {}
    return PlatformPolicy.model_validate(data)
