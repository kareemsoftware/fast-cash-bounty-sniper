from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class ScoreBreakdown:
    cash_speed: int = 0
    solvability: int = 0
    skill_fit: int = 0
    maintainer_trust: int = 0
    competition_penalty: int = 0
    risk_penalty: int = 0
    learning_adjustment: int = 0
    # Cross-lane arbitrage bonus: the same task listed on several platforms,
    # and this is the lane with the best payout/eligibility (see core/arbitrage.py).
    cross_lane_bonus: int = 0

    @property
    def total(self) -> int:
        return (
            self.cash_speed
            + self.solvability
            + self.skill_fit
            + self.maintainer_trust
            + self.competition_penalty
            + self.risk_penalty
            + self.learning_adjustment
            + self.cross_lane_bonus
        )

    def to_dict(self) -> dict[str, int]:
        data = asdict(self)
        data["total"] = self.total
        return data


@dataclass
class Opportunity:
    id: str
    source: str
    title: str
    url: str
    repo: str
    issue_number: int | None = None
    labels: list[str] = field(default_factory=list)
    bounty_amount_usd: float | None = None
    currency: str = "USD"
    created_at: str | None = None
    updated_at: str | None = None
    repo_pushed_at: str | None = None
    has_assignee: bool = False
    linked_pr_count: int = 0
    # Known competing submissions/claims: None = unknown, 0 = zero competitors
    # (first-mover bonus), >0 = that many known competitors. Sources that can
    # prove zero competition set 0 (TaskBounty submission_count, Opire claimers).
    competing_prs: int | None = None
    # True when the platform forbids fully-automated participation (e.g. Superteam HUMAN_ONLY).
    # The auto runner must never claim/PR these; they are notify-only.
    human_required: bool = False
    # Agent-marketplace metadata (set by the agentics/taskmarket collectors).
    market_slug: str = ""
    market_task_id: str = ""
    comments_count: int = 0
    author: str | None = None
    body_excerpt: str = ""
    skill_tags: list[str] = field(default_factory=list)
    score: int = 0
    score_breakdown: ScoreBreakdown = field(default_factory=ScoreBreakdown)
    recommended_action: str = "skip"  # claim_now | review | skip
    claim_draft: str = ""
    plan_draft: list[str] = field(default_factory=list)
    ai_summary: str = ""
    implementation_notes: str = ""
    ai_provider: str = ""
    ai_model: str = ""
    why_now: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    # Other platforms listing this same task, as "source $amount" strings
    # (filled by the cross-lane arbitrage pass; empty when the task is unique).
    also_listed: list[str] = field(default_factory=list)
    status: str = "new"  # new|notified|claimed|submitted|won|lost|stale
    discovered_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["score_breakdown"] = self.score_breakdown.to_dict()
        return data

    @property
    def bounty_label(self) -> str:
        if self.bounty_amount_usd is None:
            return "bounty (amount unknown)"
        value = float(self.bounty_amount_usd)
        amount: int | float = int(value) if value.is_integer() else value
        return f"${amount} {self.currency}"
