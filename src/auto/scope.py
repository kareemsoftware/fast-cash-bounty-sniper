"""Detect issues that ask contributors to confirm scope BEFORE opening a PR.

Some maintainers explicitly request a comment/confirmation first. Opening a PR
anyway looks pushy and wastes the work. The bot posts a short scoped question
and waits for a maintainer reply (see monitor_pending_prs).
"""

from __future__ import annotations

import re

CONFIRM_BEFORE_PR_RE = re.compile(
    r"(?:"
    r"\bplease\s+(?:confirm|reply|comment|ask|contact|wait)\b[^\n.]{0,90}\b(?:before|first|prior)\b"
    r"|\b(?:confirm|check)\s+(?:the\s+|your\s+|our\s+)?(?:scope|approach|plan|amount|payout|eligibility)\b"
    r"[^\n.]{0,70}\b(?:before|first|with\s+(?:us|me|maintainers?)|on\s+(?:this|the)\s+issue)\b"
    r"|\b(?:do\s+not|don't|dont|never)\s+(?:open|submit|create)\s+(?:a\s+|any\s+)?(?:pr|pull request)\b[^\n.]{0,70}\b(?:until|before|without)\b"
    r"|\bwait\s+for\s+(?:a\s+|the\s+)?(?:maintainer|confirmation|approval|reply|response|go[- ]ahead)\b"
    r"|\b(?:ask|check|confirm|contact)\s+(?:us|me|maintainers?|the\s+team)\s+(?:first|before)\b"
    r"|\b(?:want|need|require)\s+(?:a\s+)?(?:confirmation|approval|go[- ]ahead)\s+(?:first|before)\b"
    r"|\b(?:reply|comment)\s+(?:here|below|first|on\s+this\s+issue)\s+(?:before|and\s+wait|to\s+confirm)\b"
    r"|\b(?:let|assign)\s+(?:me|us)\s+know\s+(?:first|before)\b"
    r"|\bproposal\s+only\b"
    r"|\bdiscuss\s+(?:first|before\s+(?:opening|submitting|sending|any))\b"
    r"|\b(?:confirm|claim)\s+(?:first|before\s+(?:opening|submitting|sending|starting))\b"
    r")",
    re.IGNORECASE,
)


def requires_confirmation(text: str) -> str | None:
    """Return the matched phrase when the text asks for confirmation before a PR."""
    if not text:
        return None
    match = CONFIRM_BEFORE_PR_RE.search(str(text))
    if not match:
        return None
    return " ".join(match.group(0).split())
