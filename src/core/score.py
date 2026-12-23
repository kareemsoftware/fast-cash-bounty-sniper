from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from src.core.models import Opportunity, ScoreBreakdown


DOC_KEYWORDS = {
    "doc", "docs", "documentation", "readme", "typo", "guide", "tutorial", "blog",
    "translation", "translate", "i18n", "localization", "copy", "spell",
}
BUG_KEYWORDS = {"bug", "fix", "error", "regression", "broken", "issue", "crash"}
TEST_KEYWORDS = {"test", "tests", "coverage", "unit test", "e2e"}
FRONTEND_KEYWORDS = {"ui", "frontend", "css", "react", "nextjs", "tailwind", "button", "page"}
PYTHON_KEYWORDS = {"python", "django", "flask", "fastapi"}
JS_KEYWORDS = {"javascript", "typescript", "node", "react", "next", "vue"}
DEVOPS_KEYWORDS = {"docker", "ci", "github actions", "workflow", "deploy"}

RISK_KEYWORDS = {
    "security", "vulnerability", "exploit", "pentest", "smart contract", "audit",
    "migration", "redesign", "architecture", "refactor entire", "rewrite",
    # Work an automated PR cannot finish or get accepted:
    "sandbox", "kyc", "human verification", "verify by video", "demo video",
    "record a video", "stake", "interview", "design mockup", "figma",
}
SMALL_SCOPE_KEYWORDS = {
    "typo", "small", "minor", "quick", "simple", "docs", "readme", "add test",
    "fix typo", "update docs", "documentation", "spelling", "grammar", "i18n",
    "translation", "rename", "whitespace", "formatting", "lint", "cleanup",
}


def _norm(text: str | None) -> str:
    return (text or "").lower()


@lru_cache(maxsize=512)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])")


def _contains_any(text: str, keywords: set[str]) -> bool:
    # Whole-word matching: 'test' must not match 'latest', 'ci' must not match 'social'.
    return any(_keyword_pattern(k).search(text) for k in keywords)


def _parse_bounty_from_text(text: str) -> float | None:
    # Common patterns: $100, USD 100, 100 USD, /bounty $50
    patterns = [
        r"\$\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
        r"(?:usd|usdc)\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)",
        r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]{1,2})?)\s*(?:usd|usdc)\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


def extract_bounty_amount(op: Opportunity) -> float | None:
    if op.bounty_amount_usd is not None:
        return op.bounty_amount_usd

    # Labels like "💎 $100", "$50"
    for label in op.labels:
        amount = _parse_bounty_from_text(label)
        if amount is not None:
            return amount

    # Title/body hints
    for text in (op.title, op.body_excerpt):
        amount = _parse_bounty_from_text(text or "")
        if amount is not None:
            return amount
    return None


def detect_skill_tags(op: Opportunity) -> list[str]:
    text = " ".join([op.title, op.body_excerpt, " ".join(op.labels)]).lower()
    tags: list[str] = []
    if _contains_any(text, DOC_KEYWORDS):
        tags.append("docs")
    if _contains_any(text, {"translation", "translate", "i18n", "localization"}):
        tags.append("translation")
    if _contains_any(text, PYTHON_KEYWORDS):
        tags.append("python")
    if _contains_any(text, JS_KEYWORDS):
        tags.append("javascript")
    if _contains_any(text, FRONTEND_KEYWORDS):
        tags.append("frontend")
    if _contains_any(text, DEVOPS_KEYWORDS):
        tags.append("devops")
    if _contains_any(text, BUG_KEYWORDS):
        tags.append("bugfix")
    if _contains_any(text, TEST_KEYWORDS):
        tags.append("tests")
    # Fallback: infer from labels
    for label in op.labels:
        l = label.lower()
        if "doc" in l and "docs" not in tags:
            tags.append("docs")
        if "bug" in l and "bugfix" not in tags:
            tags.append("bugfix")
    return sorted(set(tags))


def _days_since(iso_ts: str | int | float | None) -> float | None:
    if not iso_ts:
        return None
    # Some sources (e.g. Opire) send epoch timestamps instead of ISO strings.
    if isinstance(iso_ts, (int, float)):
        ts = float(iso_ts)
        if ts > 1e11:  # epoch milliseconds
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
    return delta.total_seconds() / 86400


def score_opportunity(op: Opportunity, config: dict[str, Any]) -> Opportunity:
    profile = config.get("profile", {})
    min_bounty = float(profile.get("min_bounty_usd", 20))
    max_bounty = float(profile.get("max_bounty_usd", 300))
    pref_min = float(profile.get("preferred_bounty_min_usd", 25))
    pref_max = float(profile.get("preferred_bounty_max_usd", 150))
    skill_lanes = {str(x).lower() for x in profile.get("skill_lanes", [])}
    preferred_labels = {str(x).lower() for x in profile.get("preferred_labels", [])}
    avoid_labels = {str(x).lower() for x in profile.get("avoid_labels", [])}

    text = " ".join([op.title or "", op.body_excerpt or "", " ".join(op.labels)]).lower()
    labels_lower = {l.lower() for l in op.labels}

    op.bounty_amount_usd = extract_bounty_amount(op)
    op.skill_tags = detect_skill_tags(op)

    breakdown = ScoreBreakdown()

    # Cash speed
    amount = op.bounty_amount_usd
    if amount is None:
        # Unknown amount but explicitly bounty-labeled still has value.
        if any("bounty" in l for l in labels_lower) or "bounty" in text:
            breakdown.cash_speed = 8
            op.risks.append("Bounty amount unknown; confirm payout before investing time.")
        else:
            breakdown.cash_speed = 0
    elif amount < min_bounty:
        breakdown.cash_speed = 3
        op.risks.append(f"Bounty is small (${amount:g}); only worth it if fix is trivial.")
    elif pref_min <= amount <= pref_max:
        breakdown.cash_speed = 30
        op.why_now.append(f"Sweet-spot bounty size (${amount:g}) for fast turnaround.")
        if amount >= 50:
            # Same effort as a $10 docs task but several times the payout.
            breakdown.solvability += 3
            op.why_now.append(f"Higher-value bounty (${amount:g}) — same effort, bigger payout.")
        if amount <= 30:
            # Small, clear payouts get less competition and are accepted faster.
            breakdown.solvability += 4
            op.why_now.append(f"Small clear payout (${amount:g}) — fast to accept, low competition.")
    elif amount <= max_bounty:
        breakdown.cash_speed = 20
        op.why_now.append(f"Moderate bounty (${amount:g}) with manageable scope potential.")
    else:
        breakdown.cash_speed = 10
        op.risks.append(f"Large bounty (${amount:g}) may attract heavy competition or complex scope.")
    # Docs/typo tasks are fast to ship -> extra cash speed confidence
    if _contains_any(text, DOC_KEYWORDS) and amount is not None and amount >= min_bounty:
        breakdown.cash_speed = min(30, breakdown.cash_speed + 3)

    # Solvability
    if _contains_any(text, SMALL_SCOPE_KEYWORDS):
        breakdown.solvability += 18
        op.why_now.append("Scope looks small/clear (docs/typo/simple fix signal).")
    if _contains_any(text, DOC_KEYWORDS):
        breakdown.solvability += 7
    if _contains_any(text, BUG_KEYWORDS):
        breakdown.solvability += 6
    if _contains_any(text, TEST_KEYWORDS):
        breakdown.solvability += 4
    if "good first issue" in labels_lower or "good first issue" in text:
        breakdown.solvability += 5
        op.why_now.append("Marked as beginner/good-first-issue.")
    # Quick-win bonus: very low competition thread
    if op.comments_count <= 2:
        breakdown.solvability += 4
        op.why_now.append("Low comment volume (low competition, fast claim).")
    breakdown.solvability = min(25, breakdown.solvability)

    # Skill fit
    lane_hits = skill_lanes.intersection(set(op.skill_tags))
    if lane_hits:
        breakdown.skill_fit = 20 if len(lane_hits) >= 2 else 16
        op.why_now.append(f"Matches skill lane(s): {', '.join(sorted(lane_hits))}.")
    else:
        # Soft match from preferred labels
        label_hits = preferred_labels.intersection(labels_lower)
        if label_hits:
            breakdown.skill_fit = 10
            op.why_now.append(f"Partial fit via labels: {', '.join(sorted(label_hits))}.")
        else:
            breakdown.skill_fit = 0
            op.risks.append("No clear match to configured skill lanes.")

    # Maintainer trust / freshness
    updated_days = _days_since(op.updated_at)
    pushed_days = _days_since(op.repo_pushed_at)
    if updated_days is not None:
        if updated_days <= 3:
            breakdown.maintainer_trust += 10
            op.why_now.append("Recently updated (active thread).")
        elif updated_days <= 14:
            breakdown.maintainer_trust += 7
        elif updated_days <= 45:
            breakdown.maintainer_trust += 3
        else:
            breakdown.maintainer_trust += 0
            op.risks.append("Issue is stale (no recent updates).")
    if pushed_days is not None:
        if pushed_days <= 14:
            breakdown.maintainer_trust += 5
        elif pushed_days <= 60:
            breakdown.maintainer_trust += 2
    breakdown.maintainer_trust = min(15, breakdown.maintainer_trust)

    # Competition penalty
    if op.has_assignee:
        breakdown.competition_penalty -= 15
        op.risks.append("Already assigned.")
    if op.linked_pr_count > 0:
        breakdown.competition_penalty -= 25
        op.risks.append("Linked PR already exists.")
    if op.comments_count >= 15:
        breakdown.competition_penalty -= 15
        op.risks.append("Very high comment volume (heavy competition).")
    elif op.comments_count >= 10:
        breakdown.competition_penalty -= 10
        op.risks.append("High comment volume (possible competition/noise).")
    elif op.comments_count >= 5:
        breakdown.competition_penalty -= 5

    # Known-competition signal (TaskBounty submission_count, Opire claimers).
    # 0 = provably zero competitors -> first-mover bonus; >0 scales the penalty.
    if op.competing_prs is not None:
        if op.competing_prs == 0:
            breakdown.competition_penalty += 12
            op.why_now.append("Zero competing submissions — first-mover advantage.")
        elif op.competing_prs >= 5:
            breakdown.competition_penalty -= 15
            op.risks.append(f"{op.competing_prs} competing submissions already (crowded).")
        elif op.competing_prs >= 1:
            breakdown.competition_penalty -= 6
            op.risks.append(f"{op.competing_prs} competing submission(s) already.")

    # Risk penalty
    if _contains_any(text, RISK_KEYWORDS):
        breakdown.risk_penalty -= 15
        op.risks.append("Contains high-risk/complex keywords (security/refactor/rewrite).")
    if any(l in avoid_labels for l in labels_lower):
        breakdown.risk_penalty -= 10
        op.risks.append("Matched an avoided label.")
    if len((op.body_excerpt or "").strip()) < 30 and op.bounty_amount_usd is None:
        breakdown.risk_penalty -= 5
        op.risks.append("Issue description is too thin; clarify scope before claiming.")

    # Age penalty (soft)
    created_days = _days_since(op.created_at)
    max_age = int(profile.get("max_issue_age_days", 45))
    if created_days is not None and created_days > max_age:
        breakdown.risk_penalty -= 10
        op.risks.append(f"Issue is older than {max_age} days.")

    if any(str(l).strip().lower() in {"human only", "human-only", "humans only"} for l in op.labels):
        breakdown.risk_penalty -= 12
        op.risks.append("Marked human-only; automated work is often rejected.")

    op.score_breakdown = breakdown
    op.score = breakdown.total

    min_notify = int(config.get("app", {}).get("min_score_notify", 75))
    min_summary = int(config.get("app", {}).get("min_score_summary", 55))
    if op.score >= min_notify and op.linked_pr_count == 0 and not op.has_assignee:
        op.recommended_action = "claim_now"
    elif op.score >= min_summary:
        op.recommended_action = "review"
    else:
        op.recommended_action = "skip"

    # Keep reasons compact
    op.why_now = op.why_now[:4]
    op.risks = op.risks[:4]
    return op
