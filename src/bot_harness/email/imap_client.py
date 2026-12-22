"""IMAP verification-code retrieval.

Polls the mailbox for platform verification emails and extracts OTP codes.
Uses `imaplib` in a thread (it is blocking) via asyncio.to_thread. Requires
an app password, not your main mailbox password.
"""

from __future__ import annotations

import asyncio
import email as email_lib
import imaplib
import logging
import re
from email.header import decode_header
from pathlib import Path

import yaml

from bot_harness.config import Settings

log = logging.getLogger(__name__)
PATTERNS_PATH = Path("config/email_patterns.yaml")

# Fallback patterns when config/email_patterns.yaml is missing.
DEFAULT_PATTERNS: dict[str, dict] = {
    "reddit": {"senders": ["reddit.com"], "subjects": ["verification", "confirm"]},
    "instagram": {"senders": ["instagram.com"], "subjects": ["confirmation", "security code"]},
    "tiktok": {"senders": ["tiktok.com"], "subjects": ["verification"]},
    "bluesky": {"senders": ["bsky.app"], "subjects": ["verification"]},
    "mastodon": {"senders": [], "subjects": ["confirmation"]},
}

OTP_REGEXES = [
    re.compile(r"\b(\d{6})\b"),
    re.compile(r"\b(\d{4,8})\b"),
]


def load_patterns(path: Path = PATTERNS_PATH) -> dict[str, dict]:
    if not path.exists():
        return DEFAULT_PATTERNS
    data = yaml.safe_load(path.read_text()) or {}
    return {**DEFAULT_PATTERNS, **data}


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    out = []
    for part, charset in parts:
        if isinstance(part, bytes):
            out.append(part.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(str(part))
    return "".join(out)


def extract_code(body: str) -> str | None:
    """Extract the first plausible OTP code from an email body."""
    for pattern in OTP_REGEXES:
        match = pattern.search(body)
        if match:
            return match.group(1)
    return None


def _message_text(msg: email_lib.message.Message) -> str:
    parts = []
    def _decode_part(part) -> str | None:
        payload = part.get_payload(decode=True)
        if not payload:
            return None
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                text = _decode_part(part)
                if text:
                    parts.append(text)
    else:
        text = _decode_part(msg)
        if text:
            parts.append(text)
    return "\n".join(parts)


def _matches_platform(platform: str, sender: str, subject: str, patterns: dict) -> bool:
    spec = patterns.get(platform, {})
    senders = [s.lower() for s in spec.get("senders", [])]
    subjects = [s.lower() for s in spec.get("subjects", [])]
    if senders and not any(s in sender.lower() for s in senders):
        return False
    if subjects and not any(s in subject.lower() for s in subjects):
        return False
    return True


def _poll_once(settings: Settings, platform: str, patterns: dict) -> str | None:
    """One synchronous IMAP poll. Returns a code or None."""
    if not settings.imap_host or not settings.imap_user:
        raise RuntimeError("IMAP is not configured (imap_host/imap_user)")
    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as client:
        client.login(settings.imap_user, settings.imap_password)
        client.select("INBOX")
        status, data = client.search(None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return None
        for msg_id in data[0].split()[-10:]:  # newest few unseen messages
            status, msg_data = client.fetch(msg_id, "(RFC822)")
            if status != "OK" or not msg_data:
                continue
            raw = msg_data[0][1]
            msg = email_lib.message_from_bytes(raw)
            sender = _decode(msg.get("From", ""))
            subject = _decode(msg.get("Subject", ""))
            if not _matches_platform(platform, sender, subject, patterns):
                continue
            code = extract_code(_message_text(msg))
            if code:
                client.store(msg_id, "+FLAGS", "\\Seen")
                return code
    return None


async def wait_for_code(
    settings: Settings, *, platform: str, timeout_seconds: float = 300.0
) -> str | None:
    """Poll IMAP until a verification code for `platform` appears or timeout."""
    patterns = load_patterns()
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        try:
            code = await asyncio.to_thread(_poll_once, settings, platform, patterns)
        except Exception as exc:  # noqa: BLE001 - transient IMAP errors are expected
            log.warning("IMAP poll failed for %s: %s", platform, exc)
            code = None
        if code:
            return code
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(settings.imap_poll_seconds)
