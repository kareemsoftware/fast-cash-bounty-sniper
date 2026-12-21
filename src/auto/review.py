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
    "You are a strict open-source code reviewer. Check whether the proposed change fully and safely solves "
    "the GitHub issue without breaking existing behavior. Return ONLY valid JSON: "
    '{"approve": true|false, "issues": [short strings explaining required fixes]}. '
    "Approve when the change is minimal, correct and complete. Reject when it misses the issue, contains a bug, "
    "or changes unrelated code."
)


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
    return "\n\n".join(parts)[:12000]


def review_plan(
    client: AiClient,
    op: Opportunity,
    plan: EditPlan,
    issue_body: str = "",
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    """Self-review the AI edit before opening a PR. Failures default to approve (never block forever)."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Issue title: {op.title}\nIssue body:\n{(issue_body or op.body_excerpt)[:4000]}\n\n"
                f"Proposed change:\n{_plan_summary(plan)}\n\nReview it. Return JSON only."
            ),
        },
    ]
    try:
        c = client.copy_with(timeout=timeout)
        reply = c.chat(messages, max_tokens=2048)
        data = _extract_json(reply.text)
    except (AiError, ValueError, json.JSONDecodeError, Exception) as e:
        log.warning("AI review unavailable for %s: %s", op.id, e)
        return {"approve": True, "issues": [], "unavailable": True}
    approve = bool(data.get("approve", True))
    issues_raw = data.get("issues")
    issues: list[str] = []
    if isinstance(issues_raw, list):
        issues = [" ".join(str(i).split())[:300] for i in issues_raw if str(i).strip()][:5]
    return {"approve": approve, "issues": issues}
