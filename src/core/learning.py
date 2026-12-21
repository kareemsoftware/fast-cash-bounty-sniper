from __future__ import annotations

from typing import Any

from src.core.models import Opportunity


def record_outcome(state: Any, repo: str, skill_tags: list[str] | None, outcome: str) -> None:
    """Update per-repo and per-tag success stats. outcome: merged|closed|failed."""
    if outcome not in {"merged", "closed", "failed"}:
        return
    repo_stats = state.data.setdefault("repo_stats", {})
    entry = repo_stats.setdefault(repo, {"merged": 0, "closed": 0, "failed": 0})
    entry[outcome] = int(entry.get(outcome, 0)) + 1
    tag_stats = state.data.setdefault("tag_stats", {})
    for tag in skill_tags or []:
        t = tag_stats.setdefault(str(tag), {"merged": 0, "closed": 0})
        if outcome == "merged":
            t["merged"] = int(t.get("merged", 0)) + 1
        elif outcome == "closed":
            t["closed"] = int(t.get("closed", 0)) + 1


def apply_learning(items: list[Opportunity], state: Any, config: dict[str, Any]) -> None:
    """Adjust scores using past outcomes: reward repos/tags that merged, punish those that failed."""
    cfg = config.get("learning", {}) if isinstance(config.get("learning"), dict) else {}
    if not cfg.get("enabled", True):
        return
    repo_stats = state.data.get("repo_stats") or {}
    tag_stats = state.data.get("tag_stats") or {}
    bonus_cap = int(cfg.get("repo_bonus_cap", 12))
    penalty_cap = int(cfg.get("repo_penalty_cap", 18))

    for op in items:
        delta = 0
        reasons: list[str] = []
        rs = repo_stats.get(op.repo) or {}
        if rs:
            merged = int(rs.get("merged", 0))
            closed = int(rs.get("closed", 0))
            failed = int(rs.get("failed", 0))
            bonus = min(bonus_cap, merged * 4)
            penalty = min(penalty_cap, closed * 5 + failed * 2)
            delta += bonus - penalty
            if bonus:
                reasons.append(f"Past merged PRs in this repo: +{bonus}")
            if penalty:
                reasons.append(f"Past failed/closed attempts in this repo: -{penalty}")
        tag_delta = 0
        for tag in op.skill_tags or []:
            ts = tag_stats.get(str(tag)) or {}
            tag_delta += min(4, int(ts.get("merged", 0)) * 2)
            tag_delta -= min(4, int(ts.get("closed", 0)) * 2)
        tag_delta = max(-6, min(6, tag_delta))
        if tag_delta:
            delta += tag_delta
            reasons.append(f"Skill-tag history adjustment: {tag_delta:+d}")
        if not delta:
            continue
        op.score_breakdown.learning_adjustment += delta
        op.score = op.score_breakdown.total
        op.why_now = [*op.why_now, *reasons][:4]
