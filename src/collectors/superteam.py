from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "fast-cash-bounty-sniper",
}

# Tokens treated as ~1:1 with USD for bounty scoring.
_STABLE_TOKENS = {"USDC", "USDG", "USDT", "DAI", "USD"}

_LISTING_URL = "https://earn.superteam.fun/listing/{slug}"


def _deadline_ok(deadline: Any, now: datetime) -> bool:
    """Keep listings with no deadline or a deadline in the future."""
    if not deadline:
        return True
    try:
        dt = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except ValueError:
        return True  # unparseable: do not drop the listing
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= now


def collect_superteam_listings(config: dict[str, Any]) -> list[Opportunity]:
    """Superteam Earn global listings (bounties/projects/hackathons, USDC payouts).

    Endpoint: GET {api_base}/api/listings?take=N (public, no auth; take <= 100).
    rewardAmount is the total reward pool in whole token units. Listings whose
    agentAccess is HUMAN_ONLY are marked human_required so the auto runner
    never claims them (Superteam pays human contributors only).
    """
    cfg = config.get("superteam", {}) if isinstance(config.get("superteam"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://superteam.fun")).rstrip("/")
    take = max(1, min(int(cfg.get("take", 100)), 100))

    try:
        resp = http_get_json(f"{api_base}/api/listings", params={"take": take}, headers=_HEADERS, timeout=25)
    except HttpError as e:
        if e.status in {401, 403, 429}:
            log.warning("Superteam listings unavailable (HTTP %s): %s", e.status, e)
        else:
            log.warning("Superteam listings fetch failed: %s", e)
        return []
    except Exception as e:
        log.warning("Superteam listings fetch failed: %s", e)
        return []

    data = resp.data
    if not isinstance(data, list):
        log.warning("Superteam listings: unexpected payload type %s", type(data).__name__)
        return []

    now = datetime.now(timezone.utc)
    results: list[Opportunity] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").upper() != "OPEN":
            continue
        if not _deadline_ok(item.get("deadline"), now):
            continue
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue

        token = str(item.get("token") or "").upper()
        try:
            amount = float(item.get("rewardAmount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        if token in _STABLE_TOKENS and amount > 0:
            amount_usd: float | None = amount
            currency = "USD"
        else:
            amount_usd = None  # non-stablecoin pool: never guess a USD value
            currency = token or "USD"

        sponsor = item.get("sponsor") if isinstance(item.get("sponsor"), dict) else {}
        listing_type = str(item.get("type") or "").lower()
        labels = ["bounty", listing_type] if listing_type else ["bounty"]
        if item.get("isFeatured"):
            labels.append("featured")

        results.append(
            Opportunity(
                id=f"superteam:{slug}",
                source="superteam",
                title=str(item.get("title") or "").strip(),
                url=_LISTING_URL.format(slug=slug),
                repo=str(sponsor.get("name") or "superteam"),
                issue_number=None,
                labels=labels,
                bounty_amount_usd=amount_usd,
                currency=currency,
                created_at=item.get("createdAt"),
                updated_at=None,
                has_assignee=False,
                human_required=str(item.get("agentAccess") or "").upper() == "HUMAN_ONLY",
                author=str(sponsor.get("name") or "") or None,
                body_excerpt="",
            )
        )

    log.info("Superteam: %s open listings parsed", len(results))
    return results