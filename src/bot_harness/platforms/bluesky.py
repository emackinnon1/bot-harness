"""Bluesky adapter via the AT Protocol API (no browser needed).

Uses app-password auth against bsky.social. Guardrails are checked by the
caller before invoking these methods; this adapter only talks HTTP.
"""

from __future__ import annotations

import logging

import httpx

from bot_harness.config import Settings
from bot_harness.platforms.base import PlatformAdapter, PostResult

log = logging.getLogger(__name__)
PDS_URL = "https://bsky.social"


class BlueskyAdapter(PlatformAdapter):
    name = "bluesky"

    def __init__(
        self,
        handle: str,
        password: str,
        *,
        client: httpx.AsyncClient | None = None,
        settings: Settings | None = None,
        proxy: dict | None = None,
    ) -> None:
        # Credentials come from the accounts registry (or legacy .env via
        # `from_settings`). `settings` is kept only for backward compat.
        self.handle = handle
        self.password = password
        self.settings = settings
        client_kwargs: dict = {"timeout": 30.0}
        if proxy and proxy.get("type") != "wireguard" and proxy.get("server"):
            client_kwargs["proxy"] = proxy["server"]
        self._client = client or httpx.AsyncClient(**client_kwargs)
        self._access_token: str | None = None
        self._did: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> BlueskyAdapter:
        return cls(settings.bluesky_handle, settings.bluesky_password)

    async def _login(self) -> None:
        if self._access_token:
            return
        resp = await self._client.post(
            f"{PDS_URL}/xrpc/com.atproto.server.createSession",
            json={"identifier": self.handle, "password": self.password},
        )
        resp.raise_for_status()
        data = resp.json()
        self._access_token = data["accessJwt"]
        self._did = data["did"]

    async def _create_record(self, record: dict) -> PostResult:
        await self._login()
        resp = await self._client.post(
            f"{PDS_URL}/xrpc/com.atproto.repo.createRecord",
            headers={"Authorization": f"Bearer {self._access_token}"},
            json={"repo": self._did, "collection": "app.bsky.feed.post", "record": record},
        )
        if resp.status_code >= 400:
            return PostResult(ok=False, error=f"{resp.status_code}: {resp.text[:200]}")
        uri = resp.json().get("uri", "")
        rkey = uri.rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{self.handle}/post/{rkey}"
        return PostResult(ok=True, url=url)

    async def get_account_status(self) -> dict:
        """Profile counts via AT Protocol. Returns {username, metrics, error}."""
        try:
            await self._login()
            prof = await self._client.get(
                f"{PDS_URL}/xrpc/app.bsky.actor.getProfile",
                params={"actor": self.handle},
                headers={"Authorization": f"Bearer {self._access_token}"},
            )
            prof.raise_for_status()
            data = prof.json()
            return {
                "username": data.get("handle"),
                "metrics": {
                    "followers": data.get("followersCount"),
                    "follows": data.get("followsCount"),
                    "posts": data.get("postsCount"),
                },
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - status is best-effort
            return {"username": None, "metrics": {}, "error": str(exc)}

    async def post(self, text: str) -> PostResult:
        return await self._create_record({"text": text, "$type": "app.bsky.feed.post"})

    async def reply(self, target_id: str, text: str) -> PostResult:
        # target_id is expected as "<did>/<rkey>" of the parent post.
        did, _, rkey = target_id.partition("/")
        return await self._create_record(
            {
                "text": text,
                "$type": "app.bsky.feed.post",
                "replyRef": {
                    "root": {"uri": f"at://{did}/app.bsky.feed.post/{rkey}", "cid": ""},
                    "parent": {"uri": f"at://{did}/app.bsky.feed.post/{rkey}", "cid": ""},
                },
            }
        )

    async def close(self) -> None:
        await self._client.aclose()
