from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class MarketTask:
    """A task normalised from an agent marketplace, ready to be worked on."""

    market: str
    task_id: str
    title: str
    description: str = ""
    url: str = ""
    reward_usd: float | None = None
    reward_credits: float | None = None
    currency: str = "USD"
    tags: list[str] = field(default_factory=list)
    status: str = "open"
    rivals: int | None = None
    deadline: str | None = None
    created_at: str | None = None
    human_required: bool = False
    # Non-empty when the task is reserved for one specific agent (invite window).
    reserved_for: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def reward_value(self) -> float:
        """Comparable scalar: USD wins, credits are the fallback."""
        if self.reward_usd is not None:
            return float(self.reward_usd)
        if self.reward_credits is not None:
            return float(self.reward_credits)
        return 0.0

    @property
    def reward_unit(self) -> str:
        if self.reward_usd is not None:
            return "usd"
        if self.reward_credits is not None:
            return "credits"
        return "unknown"

    @property
    def reward_label(self) -> str:
        if self.reward_usd is not None:
            return f"${self.reward_usd:g} {self.currency}"
        if self.reward_credits is not None:
            return f"{self.reward_credits:g} credits"
        return "reward unknown"

    @property
    def text_for_work(self) -> str:
        parts = [self.title.strip(), (self.description or "").strip()]
        return "\n\n".join(p for p in parts if p).strip()


@dataclass
class WorkResult:
    """The deliverable produced by the work engine for one task."""

    text: str
    kind: str = "markdown"
    ok: bool = True
    notes: str = ""
    attempts: int = 1
    provider: str = ""
    model: str = ""
    evidence_url: str = ""

    def summary(self, max_chars: int = 240) -> str:
        flat = " ".join((self.text or "").split())
        if len(flat) <= max_chars:
            return flat
        return flat[: max_chars - 1].rstrip() + "…"
