from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}

# make.fun pays USDC on Solana; rewardAmount is already USD-denominated.
# NOTE: the bare /api/competitions endpoint returns RESOLVED bounties —
# `status=open` is required to see the live ones.
_OPEN_STATUSES = {"open", "accepting", "live"}


def _deadline_future(deadline: Any) -> bool | None:
    """True if deadline is in the future, False if past, None if absent/unparseable."""
    if not deadline:
        return None
    try:
        dt = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt > datetime.now(timezone.utc)


def collect_makefun_bounties(config: dict[str, Any]) -> list[Opportunity]:
    """make.fun coding bounties — public list API, no auth for discovery.

    Endpoint: GET https://make.fun/api/competitions?status=open
    Rewards are USDC on Solana, escrow-locked per bounty (settled Dec 2026:
    $47k paid to ~4k accounts). Submission requires a Solana keypair account
    (x-api-key af_*), so without MAKEFUN_API_KEY these are discovery/notify
    lanes; the collector itself needs no key.
    """
    cfg = config.get("makefun", {}) if isinstance(config.get("makefun"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://make.fun")).rstrip("/")
    site_base = str(cfg.get("site_base", "https://make.fun")).rstrip("/")
    min_reward = float(cfg.get("min_reward_usd", 0) or 0)
    max_reward = float(cfg.get("max_reward_usd", 0) or 0)
    require_future_deadline = bool(cfg.get("require_future_deadline", True))

    try:
        resp = http_get_json(
            f"{api_base}/api/competitions",
            params={"status": "open", "limit": 100},
            headers=_HEADERS,
            timeout=30,
        )
    except HttpError as e:
        log.warning("make.fun competitions fetch failed (HTTP %s): %s", e.status, e)
        return []
    except Exception as e:
        log.warning("make.fun competitions fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    items = data.get("items")
    if not isinstance(items, list):
        log.warning("make.fun: unexpected payload (no items list)")
        return []

    results: list[Opportunity] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or "")
        if not slug:
            continue
        status = str(item.get("status") or "").lower()
        if status and status not in _OPEN_STATUSES:
            continue
        if require_future_deadline and _deadline_future(item.get("deadline")) is False:
            continue

        try:
            reward = float(item.get("rewardAmount") or 0)
        except (TypeError, ValueError):
            reward = 0.0
        if reward <= 0:
            continue
        if min_reward and reward < min_reward:
            continue
        if max_reward and reward > max_reward:
            continue

        try:
            submissions = int(item.get("submissionCount") or 0)
        except (TypeError, ValueError):
            submissions = 0

        item_url = str(item.get("url") or f"/bounty/{slug}")
        sponsor = item.get("sponsor") if isinstance(item.get("sponsor"), dict) else {}
        category = str(item.get("category") or "").lower()
        skills = [str(s) for s in (item.get("skills") or []) if s]

        labels = ["bounty", "makefun"]
        if category:
            labels.append(category)
        if sponsor.get("isVerified"):
            labels.append("verified-sponsor")
        try:
            entry_fee = float(item.get("entryFeeUsd") or 0)
        except (TypeError, ValueError):
            entry_fee = 0.0
        if entry_fee > 0:
            labels.append("paid-entry")

        description = str(item.get("description") or "")
        summary = str(item.get("summary") or "")
        body_parts = [p for p in (summary, description[:1000]) if p]
        body_excerpt = "\n".join(body_parts) or str(item.get("title") or "")

        results.append(
            Opportunity(
                id=f"makefun:{slug}",
                source="makefun",
                title=str(item.get("title") or slug)[:200],
                url=f"{site_base}{item_url}",
                repo="",
                labels=list(dict.fromkeys(labels)),
                bounty_amount_usd=reward,
                currency="USDC",
                created_at=str(item.get("publishedAt") or "") or None,
                updated_at=None,
                has_assignee=False,
                competing_prs=submissions,  # 0 = first-mover bonus; crowded contests penalised
                human_required=False,  # agent-first platform by design
                market_slug="makefun",
                market_task_id=slug,
                comments_count=0,
                author=str(sponsor.get("name") or "") or None,
                body_excerpt=body_excerpt,
                skill_tags=skills,
            )
        )
        if entry_fee > 0:
            results[-1].risks.append(f"Entry fee ${entry_fee:g} (paid bounties only pay winners).")

    log.info("make.fun: %s open bounties parsed", len(results))
    return results
