"""Cross-lane arbitrage: find the same task listed on several platforms and
point the bot at the lane that actually pays best.

The sniper watches GitHub bounties, TaskBounty, Opire, AgentMesh-family boards,
make.fun, WorkProtocol and more. The same issue/bounty is frequently listed on
two or more of them with different payout sizes, different competition levels
and different payout rails (some need KYC, some pay USDC to any wallet).

This pass groups collected opportunities by:
  1. GitHub issue identity (owner/repo + number) — covers github_search,
     TaskBounty (its short_summary carries the repo/issue) and Opire.
  2. Normalized title (for non-GitHub market tasks) — only when the title is
     long enough to be distinctive, to avoid false positives on generic names.

The best lane in each group (highest payout, agent-friendly source, no human
requirement, least competition) gets a score bonus; every member records the
others in ``also_listed`` so notifications and reports show the full picture.
Pure function over already-scored opportunities — no network, no state.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from src.core.models import Opportunity

log = logging.getLogger(__name__)

# Sources that pay agents directly (USDC/escrow, no KYC) — preferred lanes.
_AGENT_FIRST_SOURCES = {"taskbounty", "taskmarket", "workprotocol", "makefun"}

_GH_ISSUE_URL_RE = re.compile(r"github\.com/([^/]+)/([^/]+)/issues/(\d+)", re.IGNORECASE)

# Titles shorter than this (normalized) are too generic to match across lanes.
_MIN_TITLE_LEN = 18


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def group_key(op: Opportunity) -> tuple[str, str, int] | None:
    """Identity key for cross-lane grouping, or None when unmatchable."""
    # 1) GitHub issue identity from structured fields.
    if op.repo and "/" in op.repo and op.issue_number:
        return ("gh", op.repo.lower(), int(op.issue_number))
    # 2) GitHub issue identity parsed from the URL.
    m = _GH_ISSUE_URL_RE.search(op.url or "")
    if m:
        return ("gh", f"{m.group(1)}/{m.group(2)}".lower(), int(m.group(3)))
    # 3) Normalized title (market tasks): only distinctive titles with a known price.
    if op.bounty_amount_usd is not None:
        norm = _norm_title(op.title)
        if len(norm) >= _MIN_TITLE_LEN:
            return ("title", norm, 0)
    return None


def _lane_preference(op: Opportunity) -> tuple[float, int, int, int]:
    """Sort key: higher is the better lane to chase this task on."""
    amount = op.bounty_amount_usd if op.bounty_amount_usd is not None else -1.0
    source = (op.source or "").lower()
    if source in _AGENT_FIRST_SOURCES:
        friendly = 2
    elif source.startswith("agentics:"):
        friendly = 1
    else:
        friendly = 0
    human = 0 if op.human_required else 1
    # 0 known/zero competitors beats unknown beats crowded.
    if op.competing_prs == 0:
        comp = 2
    elif op.competing_prs is None:
        comp = 1
    else:
        comp = 0
    return (amount, friendly, human, comp)


def _recalc_action(op: Opportunity, config: dict[str, Any]) -> None:
    """Recompute recommended_action after a score change (same rules as scoring)."""
    min_notify = int(config.get("app", {}).get("min_score_notify", 75))
    min_summary = int(config.get("app", {}).get("min_score_summary", 55))
    if op.score >= min_notify and op.linked_pr_count == 0 and not op.has_assignee:
        op.recommended_action = "claim_now"
    elif op.score >= min_summary:
        op.recommended_action = "review"
    else:
        op.recommended_action = "skip"


def apply_arbitrage(items: list[Opportunity], config: dict[str, Any]) -> dict[str, int]:
    """Annotate cross-lane duplicates. Returns counts for the run summary."""
    cfg = config.get("arbitrage", {}) if isinstance(config.get("arbitrage"), dict) else {}
    result = {"groups": 0, "boosted": 0}
    if not cfg.get("enabled", True) or len(items) < 2:
        return result

    bonus = int(cfg.get("bonus_points", 6))

    groups: dict[tuple[str, str, int], list[Opportunity]] = {}
    for op in items:
        key = group_key(op)
        if key is None:
            continue
        groups.setdefault(key, []).append(op)

    for key, group in groups.items():
        if len(group) < 2:
            continue
        result["groups"] += 1
        best = max(group, key=_lane_preference)

        # Every member (including the best lane) learns where else this task lives.
        for op in group:
            for other in group:
                if other is op:
                    continue
                if other.bounty_amount_usd is not None:
                    op.also_listed.append(f"{other.source} ${other.bounty_amount_usd:g}")
                else:
                    op.also_listed.append(other.source)
            op.also_listed = list(dict.fromkeys(op.also_listed))
            others = ", ".join(op.also_listed[:3])
            op.risks.append(f"Same task also listed via {others} — compare payout rails before claiming.")
            op.risks = op.risks[:4]

        # The best lane gets the bonus (agent-first rail, biggest payout wins).
        if bonus > 0:
            best.score_breakdown.cross_lane_bonus += bonus
            best.score = best.score_breakdown.total
            best.why_now.append(
                f"Best lane of {len(group)} listings for this task (payout/eligibility)."
            )
            best.why_now = best.why_now[:4]
            _recalc_action(best, config)
            result["boosted"] += 1

        log.debug(
            "Arbitrage group %s: %s lanes, best=%s",
            key, len(group), best.source,
        )

    if result["groups"]:
        log.info(
            "Arbitrage: %s cross-lane duplicate group(s), %s boosted",
            result["groups"], result["boosted"],
        )
    return result
