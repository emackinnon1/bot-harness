"""Mastodon adapter via the official REST API (no browser needed)."""

from __future__ import annotations

import httpx

from bot_harness.config import Settings
from bot_harness.platforms.base import PlatformAdapter, PostResult


class MastodonAdapter(PlatformAdapter):
    name = "mastodon"

    def __init__(
        self,
        base_url: str,
        access_token: str,
        *,
        client: httpx.AsyncClient | None = None,
        settings: Settings | None = None,
        proxy: dict | None = None,
    ) -> None:
        # Credentials come from the accounts registry (or legacy .env via
        # `from_settings`).
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.settings = settings
        client_kwargs: dict = {
            "base_url": self.base_url,
            "headers": {"Authorization": f"Bearer {access_token}"},
            "timeout": 30.0,
        }
        if proxy and proxy.get("type") != "wireguard" and proxy.get("server"):
            client_kwargs["proxy"] = proxy["server"]
        self._client = client or httpx.AsyncClient(**client_kwargs)

    @classmethod
    def from_settings(cls, settings: Settings) -> MastodonAdapter:
        return cls(settings.mastodon_base_url, settings.mastodon_access_token)

    async def _status(self, text: str, in_reply_to_id: str | None = None) -> PostResult:
        payload: dict = {"status": text}
        if in_reply_to_id:
            payload["in_reply_to_id"] = in_reply_to_id
        resp = await self._client.post("/api/v1/statuses", json=payload)
        if resp.status_code >= 400:
            return PostResult(ok=False, error=f"{resp.status_code}: {resp.text[:200]}")
        return PostResult(ok=True, url=resp.json().get("url"))

    async def get_account_status(self) -> dict:
        """Account counts via verify_credentials. Returns {username, metrics, error}."""
        try:
            resp = await self._client.get("/api/v1/accounts/verify_credentials")
            resp.raise_for_status()
            data = resp.json()
            return {
                "username": data.get("acct") or data.get("username"),
                "metrics": {
                    "followers": data.get("followers_count"),
                    "following": data.get("following_count"),
                    "posts": data.get("statuses_count"),
                },
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - status is best-effort
            return {"username": None, "metrics": {}, "error": str(exc)}

    async def post(self, text: str) -> PostResult:
        return await self._status(text)

    async def reply(self, target_id: str, text: str) -> PostResult:
        return await self._status(text, in_reply_to_id=target_id)

    async def close(self) -> None:
        await self._client.aclose()
