"""Platform adapter interface. API adapters and browser adapters both implement it."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class PostResult:
    ok: bool
    url: str | None = None
    error: str | None = None


class PlatformAdapter(ABC):
    name: str = "base"

    @abstractmethod
    async def post(self, text: str) -> PostResult: ...

    async def post_to(self, text: str, target: str) -> PostResult:
        return PostResult(ok=False, error=f"{self.name} does not support post target {target!r}")

    @abstractmethod
    async def reply(self, target_id: str, text: str) -> PostResult: ...
