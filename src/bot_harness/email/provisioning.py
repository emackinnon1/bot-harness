"""Email provisioning for new accounts.

Two modes, switched by `email_mode` in Settings:
- plus:    {base}+{platform}-{account}@{domain}  (e.g. you+reddit-gardener@gmail.com)
- catchall: {platform}-{account}@{domain}         (e.g. reddit-gardener@yourdomain.com)

Plus-addressing needs zero setup on an existing mailbox. Catch-all requires
owning a domain with forwarding configured (Cloudflare Email Routing is free).
"""

from __future__ import annotations

import re

from bot_harness.config import Settings


def provision_email(settings: Settings, *, platform: str, account: str) -> str:
    """Return the email address to register `account` on `platform` with."""
    if settings.email_mode == "catchall":
        if not settings.email_domain:
            raise ValueError("email_domain is required for catchall mode")
        return f"{platform}-{account}@{settings.email_domain}"
    # plus-addressing (default)
    if not settings.email_base_address:
        raise ValueError("email_base_address is required for plus mode")
    base, _, domain = settings.email_base_address.partition("@")
    if not domain:
        raise ValueError(f"invalid email_base_address: {settings.email_base_address!r}")
    return f"{base}+{platform}-{account}@{domain}"


def suggest_username(base: str, platform: str) -> str:
    """Suggest a username from a base word + platform (sanitized)."""
    slug = re.sub(r"[^a-z0-9_]", "", base.lower()) or "user"
    return f"{slug}_{platform}"[:30]
