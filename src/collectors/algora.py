from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)


def _to_usd_amount(amount: Any, currency: str) -> float | None:
    if amount is None:
        return None
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    # Algora API amounts are commonly in cents for USD (e.g. 10000 => $100.00).
    if (currency or "USD").upper() == "USD" and value >= 100:
        # Heuristic: treat integer-like large values as cents.
        if abs(value - round(value)) < 1e-9:
            return round(value / 100.0, 2)
    return value


def collect_algora_bounties(config: dict[str, Any]) -> list[Opportunity]:
    algora = config.get("algora", {})
    if not algora.get("enabled", True):
        return []

    api_base = algora.get("api_base", "https://console.algora.io/api").rstrip("/")
    orgs = algora.get("orgs", []) or []
    limit = int(algora.get("limit_per_org", 20))

    opportunities: list[Opportunity] = []
    seen: set[str] = set()

    for org in orgs:
        org_name = str(org).strip()
        if not org_name:
            continue
        url = f"{api_base}/orgs/{org_name}/bounties"
        try:
            resp = http_get_json(url, params={"limit": limit}, timeout=25)
        except HttpError as e:
            # Endpoint shapes can change; keep this non-fatal.
            level = logging.INFO if e.status == 404 else logging.WARNING
            log.log(level, "Algora fetch skipped for org %s: %s", org_name, e)
            continue

        payload = resp.data or {}
        items = payload.get("items", []) or []
        log.info("Algora org %s returned %s bounties", org_name, len(items))

        for item in items:
            status = str(item.get("status", "")).lower()
            if status and status not in {"active", "open"}:
                continue

            repo_owner = item.get("repo_owner") or org_name
            repo_name = item.get("repo_name")
            number = item.get("number")
            if not repo_name or not number:
                continue

            repo = f"{repo_owner}/{repo_name}"
            issue_url = f"https://github.com/{repo_owner}/{repo_name}/issues/{number}"
            oid = f"github:{repo}#{number}"
            if oid in seen:
                continue
            seen.add(oid)

            currency = str(item.get("currency") or "USD").upper()
            amount_usd = _to_usd_amount(item.get("amount"), currency)

            # Some APIs include title; if absent, make a clear placeholder.
            title = (item.get("title") or f"Bounty issue #{number} in {repo}").strip()
            labels = item.get("labels") or []
            if isinstance(labels, str):
                labels = [labels]
            labels = [str(x) for x in labels]
            if "bounty" not in [l.lower() for l in labels]:
                labels.append("bounty")

            op = Opportunity(
                id=oid,
                source="algora",
                title=title,
                url=issue_url,
                repo=repo,
                issue_number=int(number),
                labels=labels,
                bounty_amount_usd=amount_usd,
                currency=currency,
                created_at=item.get("created_at"),
                updated_at=item.get("updated_at"),
                has_assignee=False,
                linked_pr_count=0,
                comments_count=0,
                author=None,
                body_excerpt="",
            )
            opportunities.append(op)

    return opportunities
