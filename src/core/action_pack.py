from __future__ import annotations

from src.core.models import Opportunity


def _scope_hint(op: Opportunity) -> str:
    tags = set(op.skill_tags)
    if "docs" in tags or "translation" in tags:
        return "a small docs-focused PR"
    if "tests" in tags:
        return "a focused test PR"
    if "bugfix" in tags:
        return "a small, scoped fix PR"
    return "a small, scoped PR"


def build_action_pack(op: Opportunity) -> Opportunity:
    scope = _scope_hint(op)
    amount = op.bounty_label

    op.claim_draft = (
        f"Hi! I'd like to take this issue ({amount}). "
        f"I've reviewed the requirements and can deliver {scope}. "
        "If no one is actively working on it, I can start now and share progress shortly."
    )

    plan: list[str] = []
    plan.append("Open the issue and confirm there is no active assignee or linked PR.")
    plan.append("Reproduce/understand the requested change locally (keep scope minimal).")

    tags = set(op.skill_tags)
    if "docs" in tags or "translation" in tags:
        plan.append("Draft the doc/translation update and verify links/formatting.")
        plan.append("Open a PR with a clear before/after summary and screenshots if relevant.")
    elif "bugfix" in tags:
        plan.append("Implement the smallest fix that resolves the reported behavior.")
        plan.append("Add/adjust a test or reproducible verification steps, then open PR.")
    elif "tests" in tags:
        plan.append("Add the missing test coverage and run the relevant test command.")
        plan.append("Open a PR with test results in the description.")
    else:
        plan.append("Implement the smallest viable change and validate it.")
        plan.append("Open a PR with a concise summary and verification notes.")

    plan.append("Respond quickly to maintainer review to maximize merge speed (payout speed).")
    op.plan_draft = plan

    if not op.why_now:
        op.why_now.append("Matches the configured bounty-hunting criteria.")
    if op.human_required:
        op.risks.insert(
            0,
            "Platform marks this listing as human-only (HUMAN_ONLY); automated "
            "participation may violate platform rules (account suspension risk).",
        )
    if not op.risks:
        op.risks.append("Confirm payout/ownership expectations before deep work.")

    return op
