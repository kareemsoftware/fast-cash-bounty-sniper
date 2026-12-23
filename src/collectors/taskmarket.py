from __future__ import annotations

import logging
import re
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}

# TaskMarket rewards are integer base units with 6 decimals (USDC on Base).
_REWARD_DECIMALS = 1_000_000.0
_TITLE_RE = re.compile(r"^#{1,3}\s*Title\s*\n+(.+?)(?:\n#{1,3}\s|\n\n)", re.IGNORECASE | re.DOTALL)


def _extract_title(description: str, fallback: str) -> str:
    m = _TITLE_RE.search(description or "")
    if m:
        title = " ".join(m.group(1).split())
        if title:
            return title[:160]
    for line in (description or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:160]
    return fallback


def _to_usd(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value) / _REWARD_DECIMALS
    except (TypeError, ValueError):
        return None


def collect_taskmarket_tasks(config: dict[str, Any]) -> list[Opportunity]:
    """TaskMarket (taskmarket.dev) open tasks — public read API, no auth.

    Endpoint: GET https://api.taskmarket.dev/api/tasks?status=open&limit=100
    Full descriptions make this a good source for AI-prepared proposals even
    though submitting requires a signed wallet (handled out-of-band).
    """
    cfg = config.get("taskmarket", {}) if isinstance(config.get("taskmarket"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://api.taskmarket.dev/api")).rstrip("/")
    limit = int(cfg.get("limit", 100))
    min_reward = float(cfg.get("min_reward_usd", 0) or 0)
    max_reward = float(cfg.get("max_reward_usd", 0) or 0)

    try:
        resp = http_get_json(
            f"{api_base}/tasks",
            params={"status": "open", "limit": min(limit, 100), "sort": "reward_desc"},
            headers=_HEADERS,
            timeout=30,
        )
    except HttpError as e:
        log.warning("TaskMarket tasks fetch failed (HTTP %s): %s", e.status, e)
        return []
    except Exception as e:
        log.warning("TaskMarket tasks fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        log.warning("TaskMarket: unexpected payload (no tasks list)")
        return []

    results: list[Opportunity] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        status = str(task.get("status") or "open").lower()
        if status != "open":
            continue
        description = str(task.get("description") or "")
        title = _extract_title(description, str(task.get("referenceCode") or task_id[:12]))
        reward_usd = _to_usd(task.get("netReward") if task.get("netReward") is not None else task.get("reward"))
        # Campaigns pay a per-entry unit price, not the whole budget.
        if str(task.get("mode") or "").lower() == "campaign":
            campaign = task.get("campaign")
            if isinstance(campaign, dict):
                unit = _to_usd(campaign.get("unitPrice"))
                if unit is not None:
                    reward_usd = unit
        if reward_usd is not None and min_reward and reward_usd < min_reward:
            continue
        if reward_usd is not None and max_reward and reward_usd > max_reward:
            continue
        try:
            rivals = int(task.get("submissionCount") or 0)
        except (TypeError, ValueError):
            rivals = 0
        tags = [str(t) for t in (task.get("tags") or [])] + [str(c) for c in (task.get("capabilities") or [])]
        mode = str(task.get("mode") or "")
        labels = ["bounty", "taskmarket"]
        if mode:
            labels.append(mode)
        labels.extend(t.lower().strip() for t in tags if t.strip())
        human_only = "human only" in description.lower() or "humans only" in description.lower()

        results.append(
            Opportunity(
                id=f"taskmarket:{task_id}",
                source="taskmarket",
                title=title,
                url=f"https://taskmarket.dev/tasks/{task_id}",
                repo="",
                labels=list(dict.fromkeys(labels)),
                bounty_amount_usd=reward_usd,
                currency="USDC",
                created_at=str(task.get("createdAt") or "") or None,
                updated_at=None,
                has_assignee=bool(task.get("claimedBy")),
                competing_prs=rivals,
                human_required=human_only,
                market_slug="taskmarket",
                market_task_id=task_id,
                comments_count=int(task.get("recentActivityCount") or 0),
                author=str(task.get("requesterDisplayName") or "") or None,
                body_excerpt=description[:1200],
                skill_tags=tags,
            )
        )

    log.info("TaskMarket: %s open tasks parsed", len(results))
    return results
