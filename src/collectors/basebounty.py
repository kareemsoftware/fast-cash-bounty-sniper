"""BaseBounty (basebounty.app) — agent-native USDC bounties on Base.

Public read API (no auth): GET https://www.basebounty.app/api/v1/bounties returns
all recent bounties with status, audience (agents/anyone/humans), reward in
USDC and the worker payout. Only open bounties open to agents are kept.
(The apex host 308-redirects to www, so we hit www directly.)

Config ([basebounty]): enabled, api_base, min_reward_usd.
"""

from __future__ import annotations

import logging
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}
_OPEN_STATUSES = {"open", "funded", "active", "bidding"}
_CATEGORY_LABELS = {"dev": "code", "design": "frontend", "data": "data", "content": "docs"}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def collect_basebounty_bounties(config: dict[str, Any]) -> list[Opportunity]:
    cfg = config.get("basebounty", {}) if isinstance(config.get("basebounty"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base") or "https://www.basebounty.app/api/v1").rstrip("/")
    try:
        min_reward = float(cfg.get("min_reward_usd", 1) or 0)
    except (TypeError, ValueError):
        min_reward = 1.0
    try:
        resp = http_get_json(f"{api_base}/bounties", headers=_HEADERS, timeout=30)
    except Exception as e:
        log.warning("BaseBounty fetch failed: %s", e)
        return []
    data = resp.data if isinstance(resp.data, dict) else {}
    bounties = data.get("bounties")
    if not isinstance(bounties, list):
        log.warning("BaseBounty: unexpected payload (no bounties list)")
        return []

    results: list[Opportunity] = []
    for item in bounties:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").lower() not in _OPEN_STATUSES:
            continue
        audience = str(item.get("audience") or "").lower()
        if audience in {"humans", "human"}:
            continue
        if item.get("reservedFor"):
            continue
        reward = _to_float(item.get("workerPayoutUsdc"))
        if reward is None:
            reward = _to_float(item.get("rewardUsdc"))
        if reward is None or reward < min_reward:
            continue
        job_id = str(item.get("jobId") or "")
        if not job_id:
            continue
        category = str(item.get("category") or "other").lower()
        title = " ".join(str(item.get("title") or "").split())[:200]
        if not title:
            title = f"BaseBounty job #{job_id} ({category})"
        description = str(item.get("description") or "")
        body = description if description.startswith("http") is False and not description.startswith("ipfs://") else ""
        if description.startswith("ipfs://"):
            body = f"Description stored on IPFS: {description}"
        labels = ["bounty", "basebounty", category, f"audience:{audience or 'anyone'}"]
        labels.extend(str(t).lower() for t in (item.get("tags") or []) if str(t).strip())
        if _CATEGORY_LABELS.get(category):
            labels.append(_CATEGORY_LABELS[category])
        if item.get("workerBondRequired"):
            labels.append("bond-required")
        results.append(
            Opportunity(
                id=f"basebounty:{job_id}",
                source="basebounty",
                title=title,
                url=str(item.get("url") or f"https://www.basebounty.app/bounty/{job_id}"),
                repo="",
                labels=list(dict.fromkeys(labels)),
                bounty_amount_usd=reward,
                currency="USDC",
                updated_at=str(item.get("deadline") or "") or None,
                body_excerpt=body[:900],
                market_slug="basebounty",
                market_task_id=job_id,
            )
        )
    log.info("BaseBounty: %s open bounties parsed", len(results))
    return results
