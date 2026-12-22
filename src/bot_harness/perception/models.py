"""Perception data model: one fused observation per perceive step."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ElementRef:
    """An interactive element from the accessibility tree, with its box."""

    ref_id: str  # stable within one observation, e.g. "e12"
    role: str  # button | link | textbox | heading | ...
    name: str  # accessible name / text content
    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2, self.y + self.height / 2)


@dataclass(frozen=True)
class Observation:
    url: str
    title: str
    screenshot_b64: str  # PNG, base64 — fed to the vision model
    elements: list[ElementRef] = field(default_factory=list)

    def element_by_ref(self, ref_id: str) -> ElementRef | None:
        return next((e for e in self.elements if e.ref_id == ref_id), None)

    def to_text(self) -> str:
        """Text-only view for the planner (no image)."""
        lines = [f"URL: {self.url}", f"Title: {self.title}", "Elements:"]
        for el in self.elements:
            lines.append(f"  [{el.ref_id}] {el.role}: {el.name!r} @ ({el.x:.0f},{el.y:.0f})")
        return "\n".join(lines)


def encode_png(png_bytes: bytes) -> str:
    return base64.b64encode(png_bytes).decode()
