from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "fast-cash-bounty-sniper",
}


def _parse_github_issue_url(url: str) -> tuple[str, int | None]:
    """https://github.com/owner/repo/issues/123 -> ('owner/repo', 123)."""
    try:
        parts = (url or "").rstrip("/").split("/")
        idx = parts.index("issues")
        repo = f"{parts[idx - 2]}/{parts[idx - 1]}"
        number = int(parts[idx + 1])
        return repo, number
    except (ValueError, IndexError):
        return "", None


def _parse_github_repo_url(url: str) -> str:
    """https://github.com/owner/repo -> 'owner/repo'."""
    try:
        parts = (url or "").rstrip("/").split("/")
        return f"{parts[-2]}/{parts[-1]}"
    except IndexError:
        return ""


def _epoch_ms_to_iso(value: Any) -> str | None:
    """Opire createdAt is epoch milliseconds; normalize to ISO for downstream code."""
    if isinstance(value, (int, float)) and value > 0:
        from datetime import datetime, timezone

        try:
            return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        return value
    return None


def _price_to_usd(price: Any) -> float | None:
    """Opire pendingPrice: {"value": 10000, "unit": "USD_CENT"} -> 100.0."""
    if not isinstance(price, dict):
        return None
    try:
        value = float(price.get("value") or 0)
    except (TypeError, ValueError):
        return None
    unit = str(price.get("unit") or "").upper().replace("-", "_")
    if unit in {"USD_CENT", "USDCENT", "CENT", "CENTS"}:
        value /= 100.0
    elif unit not in {"USD", "USDC", "DOLLAR"}:
        return None  # unknown unit: do not guess
    return value


def collect_opire_bounties(config: dict[str, Any]) -> list[Opportunity]:
    """Opire global rewards feed (GitHub issues with real USD bounties).

    Endpoint: GET {api_base}/rewards — public JSON list, no auth needed.
    Ids use the github:owner/repo#number scheme so the same issue found by
    GitHub search merges into one opportunity (sources joined with '+').
    """
    cfg = config.get("opire", {}) if isinstance(config.get("opire"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://api.opire.dev")).rstrip("/")
    max_items = int(cfg.get("max_items", 100))

    try:
        resp = http_get_json(f"{api_base}/rewards", headers=_HEADERS, timeout=25)
    except HttpError as e:
        if e.status in {401, 403, 429}:
            log.warning("Opire rewards unavailable (HTTP %s): %s", e.status, e)
        else:
            log.warning("Opire rewards fetch failed: %s", e)
        return []
    except Exception as e:
        log.warning("Opire rewards fetch failed: %s", e)
        return []

    data = resp.data
    if not isinstance(data, list):
        log.warning("Opire rewards: unexpected payload type %s", type(data).__name__)
        return []

    results: list[Opportunity] = []
    for item in data[:max_items]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        repo, number = _parse_github_issue_url(url)
        if not repo or number is None:
            project_repo = _parse_github_repo_url(str((item.get("project") or {}).get("url") or ""))
            if project_repo:
                repo = project_repo
        reward_id = str(item.get("id") or "")
        if repo and number is not None:
            oid = f"github:{repo}#{number}"
        elif reward_id:
            oid = f"opire:{reward_id}"
        else:
            continue

        claimers = item.get("claimerUsers") or []
        triers = item.get("tryingUsers") or []
        languages = [str(x) for x in (item.get("programmingLanguages") or []) if x]

        # Zero-competition signal: nobody claimed and nobody is trying it.
        competing = 0 if (not claimers and not triers) else None

        results.append(
            Opportunity(
                id=oid,
                source="opire",
                title=str(item.get("title") or "").strip(),
                url=url or f"https://github.com/{repo}/issues/{number}",
                repo=repo,
                issue_number=number,
                labels=["bounty", *languages],
                bounty_amount_usd=_price_to_usd(item.get("pendingPrice")),
                currency="USD",
                created_at=_epoch_ms_to_iso(item.get("createdAt")),
                updated_at=None,
                has_assignee=bool(claimers) or bool(triers),
                competing_prs=competing,
                author=None,
                body_excerpt="",
            )
        )

    log.info("Opire: %s rewards parsed", len(results))
    return results