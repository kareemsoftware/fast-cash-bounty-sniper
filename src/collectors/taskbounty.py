from __future__ import annotations

import logging
import re
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "fast-cash-bounty-sniper",
}

# short_summary format: "owner/repo issue #123" or "owner/repo"
_SHORT_SUMMARY_RE = re.compile(r"([\w.-]+/[\w.-]+)\s+issue\s+#(\d+)", re.IGNORECASE)


def _parse_short_summary(summary: str) -> tuple[str, int | None]:
    """Parse 'owner/repo issue #123' -> ('owner/repo', 123)."""
    if not summary:
        return "", None
    m = _SHORT_SUMMARY_RE.search(summary)
    if m:
        return m.group(1), int(m.group(2))
    # Fallback: just owner/repo without issue number
    parts = summary.strip().split()
    if parts and "/" in parts[0]:
        return parts[0], None
    return "", None


def _cents_to_usd(cents: Any) -> float | None:
    """Convert bounty_cents (integer) to USD float."""
    if cents is None:
        return None
    try:
        return float(cents) / 100.0
    except (TypeError, ValueError):
        return None


def collect_taskbounty_bounties(config: dict[str, Any]) -> list[Opportunity]:
    """TaskBounty open tasks feed (public, no auth).

    Endpoint: GET {api_base}/tasks?state=open — public JSON list.
    Each task has bounty_cents, submission_count, and short_summary
    with the GitHub repo/issue reference.

    Ids use taskbounty:{uuid} scheme.
    """
    cfg = config.get("taskbounty", {}) if isinstance(config.get("taskbounty"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://www.task-bounty.com/api/v1")).rstrip("/")
    max_items = int(cfg.get("max_items", 50))

    try:
        resp = http_get_json(
            f"{api_base}/tasks",
            params={"state": "open", "limit": max_items},
            headers=_HEADERS,
            timeout=25,
        )
    except HttpError as e:
        if e.status in {401, 403, 429}:
            log.warning("TaskBounty tasks unavailable (HTTP %s): %s", e.status, e)
        else:
            log.warning("TaskBounty tasks fetch failed: %s", e)
        return []
    except Exception as e:
        log.warning("TaskBounty tasks fetch failed: %s", e)
        return []

    data = resp.data
    if not isinstance(data, dict):
        log.warning("TaskBounty: unexpected payload type %s", type(data).__name__)
        return []

    items = data.get("data") or []
    if not isinstance(items, list):
        log.warning("TaskBounty: 'data' is not a list")
        return []

    results: list[Opportunity] = []
    for item in items:
        if not isinstance(item, dict):
            continue

        task_id = str(item.get("id") or "")
        if not task_id:
            continue

        title = str(item.get("title") or "").strip()
        if not title:
            continue

        # Only include OPEN tasks that are claimable
        status = str(item.get("status") or "").upper()
        if status != "OPEN":
            continue

        # Parse GitHub repo/issue from short_summary
        short_summary = str(item.get("short_summary") or "")
        repo, issue_number = _parse_short_summary(short_summary)

        # If no repo parsed, try to extract from slug (format: "repo-name-N-...")
        if not repo:
            slug = str(item.get("slug") or "")
            # slug doesn't reliably contain owner/repo, skip
            pass

        bounty_cents = item.get("bounty_cents")
        bounty_usd = _cents_to_usd(bounty_cents)

        # Build URL — taskbounty task page
        slug = str(item.get("slug") or "")
        url = f"https://www.task-bounty.com/task/{slug}" if slug else f"https://www.task-bounty.com/task/{task_id}"

        # Build labels from category + tags
        labels: list[str] = ["bounty", "taskbounty"]
        category = str(item.get("category") or "").strip()
        if category:
            labels.append(category.lower().replace(" ", "-"))
        for tag in (item.get("tags") or []):
            t = str(tag).strip().lower()
            if t and t not in labels:
                labels.append(t)

        # Submission count = competition signal (0 means nobody has submitted yet)
        submission_count = int(item.get("submission_count") or 0)

        # Build body excerpt from short_summary + description snippet
        body_excerpt = short_summary
        desc = str(item.get("description") or "")
        if desc:
            # Take first 500 chars of description
            body_excerpt = f"{short_summary}\n\n{desc[:500]}"

        results.append(
            Opportunity(
                id=f"taskbounty:{task_id}",
                source="taskbounty",
                title=title,
                url=url,
                repo=repo,
                issue_number=issue_number,
                labels=labels,
                bounty_amount_usd=bounty_usd,
                currency="USD",
                created_at=str(item.get("published_at") or item.get("created_at") or ""),
                updated_at=None,
                has_assignee=False,  # TaskBounty doesn't have assignees
                competing_prs=submission_count,  # 0 = nobody submitted yet (first-mover bonus)
                human_required=False,  # TaskBounty explicitly allows AI agents
                comments_count=0,
                author=None,
                body_excerpt=body_excerpt,
            )
        )

    log.info("TaskBounty: %s open tasks parsed", len(results))
    return results