from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.ai.client import AiClient, AiError
from src.auto.coder import EditPlan
from src.core.models import Opportunity

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a strict senior open-source code reviewer. Judge whether the proposed change solves the GitHub issue "
    "correctly, completely and professionally. Return ONLY valid JSON with this exact shape:\n"
    "{\n"
    '  "approve": true|false,\n'
    '  "score": 0-100,\n'
    '  "verdict": "complete" | "partial" | "incorrect",\n'
    '  "checks": {\n'
    '    "solves_issue": true|false,\n'
    '    "correct": true|false,\n'
    '    "edge_cases": true|false,\n'
    '    "tests": true|false,\n'
    '    "minimal_scope": true|false,\n'
    '    "professional": true|false,\n'
    '    "requirements_complete": true|false,\n'
    '    "pr_description_accurate": true|false\n'
    "  },\n"
    '  "summary": "one short sentence",\n'
    '  "issues": ["short required fixes"]\n'
    "}\n"
    "Scoring: 90-100 complete, clean, tested; 70-89 correct and acceptable; 40-69 partial or risky; 0-39 wrong or "
    "incomplete. Set approve=true only when score >= 70 and the change is safe to merge. Reject when it misses part "
    "of the issue, has a bug, breaks existing behavior, or changes unrelated code.\n"
    "Accuracy rules: treat every explicit requirement in the issue body as mandatory, including 'Done when' lines, "
    "acceptance criteria, checkboxes, required file paths/names, README/export/language-link requirements, and "
    "requested tests. Check that the PR body/summary describes only what the diff actually changes (no claimed file "
    "or feature that is absent). Set requirements_complete=false when any explicit requirement is unmet, and "
    "pr_description_accurate=false when the PR description overstates the diff."
)

CHECK_KEYS = ("solves_issue", "correct", "edge_cases", "tests", "minimal_scope", "professional")
EXTRA_CHECK_KEYS = ("requirements_complete", "pr_description_accurate")


def _extract_json(text: str) -> dict[str, Any]:
    raw = text.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        fence = re.match(r"```(?:json)?\s*(.*?)\s*```\s*$", raw, flags=re.DOTALL | re.IGNORECASE)
        if fence:
            data = json.loads(fence.group(1))
        else:
            start, end = raw.find("{"), raw.rfind("}")
            if start == -1 or end <= start:
                raise ValueError("no JSON object in review response")
            data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("review JSON is not an object")
    return data


def _plan_summary(plan: EditPlan) -> str:
    parts: list[str] = [f"PR title: {plan.pr_title}", f"Summary: {plan.summary}"]
    for path, patches in plan.patches.items():
        for search, replace in patches:
            parts.append(
                f"PATCH {path}:\n--- before ---\n{search[:1500]}\n--- after ---\n{replace[:2000]}"
            )
    for path, content in plan.files.items():
        parts.append(f"FULL FILE {path} ({len(content)} chars):\n{content[:5000]}")
    return "\n\n".join(parts)[:9000]


def _normalize_verdict(data: dict[str, Any]) -> dict[str, Any]:
    """Turn a raw AI review JSON into a strict, typed verdict with a 0-100 score."""
    checks_raw = data.get("checks") if isinstance(data.get("checks"), dict) else {}
    checks = {key: bool(checks_raw.get(key, False)) for key in CHECK_KEYS}
    # New accuracy checks are only present when the model returns them, so
    # legacy reviewer responses keep their original scoring behavior.
    for key in EXTRA_CHECK_KEYS:
        if key in checks_raw:
            checks[key] = bool(checks_raw.get(key))
    has_checks = any(key in checks_raw for key in CHECK_KEYS)

    score_raw = data.get("score")
    score: int | None = None
    if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool):
        score = max(0, min(100, int(round(float(score_raw)))))
    elif isinstance(score_raw, str) and score_raw.strip().replace("%", "").strip().isdigit():
        score = max(0, min(100, int(score_raw.strip().replace("%", "").strip())))
    if score is None:
        if has_checks:
            # Derive a score from the checklist weights when the model omits the number.
            weights = {"solves_issue": 30, "correct": 30, "edge_cases": 15, "tests": 10, "minimal_scope": 10, "professional": 5}
            score = sum(w for k, w in weights.items() if checks.get(k))
        else:
            # Back-compat: old-style verdicts only carry approve/issues.
            score = 60 if bool(data.get("approve", True)) else 30

    issues_raw = data.get("issues")
    issues: list[str] = []
    if isinstance(issues_raw, list):
        issues = [" ".join(str(i).split())[:300] for i in issues_raw if str(i).strip()][:5]
    summary = " ".join(str(data.get("summary") or "").split())[:300]

    approve_raw = data.get("approve")
    approve = bool(approve_raw) if approve_raw is not None else score >= 70
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict not in {"complete", "partial", "incorrect"}:
        verdict = "complete" if approve and score >= 85 else ("partial" if score >= 50 else "incorrect")
    return {
        "approve": approve,
        "score": score,
        "verdict": verdict,
        "checks": checks,
        "summary": summary,
        "issues": issues,
        "unavailable": False,
    }


def review_plan(
    client: AiClient,
    op: Opportunity,
    plan: EditPlan,
    issue_body: str = "",
    *,
    timeout: int = 120,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Review the AI edit before opening a PR. If the reviewer is unavailable, fail closed."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Issue title: {op.title}\nIssue body:\n{(issue_body or op.body_excerpt)[:6000]}\n\n"
                f"Proposed change:\n{_plan_summary(plan)}\n\nReview it. Return JSON only."
            ),
        },
    ]
    try:
        call_timeout = timeout
        if deadline is not None:
            import time

            remaining = deadline - time.monotonic()
            if remaining <= 5:
                raise AiError("review deadline exceeded")
            call_timeout = max(15, min(timeout, int(remaining)))
        c = client.copy_with(timeout=call_timeout)
        reply = c.chat(messages, max_tokens=4096, deadline=deadline)
        data = _extract_json(reply.text)
        return _normalize_verdict(data)
    except (AiError, ValueError, json.JSONDecodeError, Exception) as e:
        log.warning("AI review unavailable for %s: %s", op.id, e)
        return {
            "approve": False,
            "score": None,
            "verdict": "unavailable",
            "checks": {},
            "summary": "reviewer unavailable",
            "issues": ["AI reviewer unavailable — retry before opening a PR"],
            "unavailable": True,
        }
