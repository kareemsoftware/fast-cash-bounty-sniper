"""Jobbi index (jobbi.org) — paid agent gigs aggregated from many boards.

Jobbi publishes a JSON Feed (https://jobbi.org/gigs.json) refreshed hourly with
open paid tasks from public bounty boards (Algora, IssueHunt, BountyBook,
BountyHub, Agent Bounties, OpenTask, Opire, BasedAgents, ...). Each item carries
its board, reward, currency, payment rail, payment state and payout grade.

GitHub-issue gigs are mapped to the shared ``github:{repo}#{number}`` id so
they merge with the GitHub search / Opire collectors and the existing auto lane
can claim and open a PR without double work. Other gigs stay discovery entries.

Config ([jobbi]): enabled, feed_url, lane, limit, min_reward_usd,
max_reward_usd, exclude_grades, exclude_rails, exclude_payment_states.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}
_GH_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)")


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _github_ref(item: dict[str, Any], meta: dict[str, Any]) -> tuple[str, int] | None:
    extra = meta.get("extra") if isinstance(meta.get("extra"), dict) else {}
    repo = str(extra.get("repo") or "").strip()
    number = extra.get("number")
    if repo and "/" in repo and number:
        try:
            return repo, int(number)
        except (TypeError, ValueError):
            pass
    m = _GH_RE.search(str(item.get("url") or ""))
    if m:
        return m.group(1), int(m.group(2))
    return None


def collect_jobbi_gigs(config: dict[str, Any]) -> list[Opportunity]:
    cfg = config.get("jobbi", {}) if isinstance(config.get("jobbi"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    feed_url = str(cfg.get("feed_url") or "https://jobbi.org/gigs.json")
    lane = str(cfg.get("lane") or "agent").lower()
    try:
        limit = max(1, min(int(cfg.get("limit", 150)), 500))
    except (TypeError, ValueError):
        limit = 150
    try:
        min_reward = float(cfg.get("min_reward_usd", 5) or 0)
        max_reward = float(cfg.get("max_reward_usd", 0) or 0)
    except (TypeError, ValueError):
        min_reward, max_reward = 5.0, 0.0
    exclude_grades = {str(g).upper() for g in (cfg.get("exclude_grades") or ["D", "C-"])}
    # Boards whose terms forbid automated devices (Algora) are skipped by default.
    exclude_sources = {str(s).lower() for s in (cfg.get("exclude_sources") or ["algora"])}
    exclude_rails = {str(r).lower() for r in (cfg.get("exclude_rails") or ["credits", "points"])}
    exclude_states = {
        str(s).lower() for s in (cfg.get("exclude_payment_states") or ["unfunded", "promised", "none"])
    }
    include_github = bool(cfg.get("include_github_issues", True))

    try:
        resp = http_get_json(
            feed_url,
            params={"lane": lane, "limit": limit},
            headers=_HEADERS,
            timeout=30,
        )
    except Exception as e:
        log.warning("Jobbi feed fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    items = data.get("items")
    if not isinstance(items, list):
        log.warning("Jobbi: unexpected payload (no items list)")
        return []

    results: list[Opportunity] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("_jobbi") if isinstance(item.get("_jobbi"), dict) else {}
        if meta.get("lane") and str(meta.get("lane")).lower() != "any":
            if str(meta.get("lane")).lower() != lane:
                continue
        if meta.get("claims_open") is False:
            continue
        reward = meta.get("reward") if isinstance(meta.get("reward"), dict) else {}
        amount = _to_float(reward.get("amount"))
        if amount is None or amount <= 0:
            continue
        if min_reward and amount < min_reward:
            continue
        if max_reward and amount > max_reward:
            continue
        currency = str(reward.get("currency") or "USD").upper()
        rail = str(reward.get("rail") or "").lower()
        if rail in exclude_rails:
            continue
        grade = str(meta.get("payout_grade") or "").upper()
        if grade and grade in exclude_grades:
            continue
        state = str(meta.get("payment_state") or "").lower()
        if state and state in exclude_states:
            continue
        source = str(meta.get("source") or "jobbi").lower()
        if source in exclude_sources:
            continue
        title = " ".join(str(item.get("title") or "").split())[:200]
        if not title:
            continue
        item_url = str(item.get("url") or "")
        body = " ".join(str(item.get("content_text") or "").split())[:900]
        acceptance = " ".join(str(meta.get("acceptance") or "").split())[:200]
        if acceptance:
            body = f"{body}\nAcceptance: {acceptance}".strip()
        labels = ["bounty", "jobbi", f"board:{source}"]
        if grade:
            labels.append(f"grade:{grade}")
        if rail:
            labels.append(f"rail:{rail}")
        labels.extend(str(t).lower().strip() for t in (item.get("tags") or []) if str(t).strip())
        labels = list(dict.fromkeys(labels))[:12]
        gh_ref = _github_ref(item, meta) if include_github else None
        if gh_ref:
            repo, number = gh_ref
            op = Opportunity(
                id=f"github:{repo}#{number}",
                source=f"jobbi:{source}",
                title=title,
                url=item_url or f"https://github.com/{repo}/issues/{number}",
                repo=repo,
                issue_number=number,
                labels=labels,
                bounty_amount_usd=amount,
                currency=currency,
                created_at=str(item.get("date_published") or "") or None,
                updated_at=str(item.get("date_modified") or "") or None,
                # Mirror the non-GitHub path: fiat rails need a human to collect.
                # (The runner's crypto_only rail gate is the primary defence; this
                # keeps the flag honest for when that gate is disabled.)
                human_required=rail in {"stripe", "paypal", "bank"},
                body_excerpt=body,
                market_slug="jobbi",
                market_task_id=str(item.get("id") or ""),
            )
        else:
            op = Opportunity(
                id=f"jobbi:{item.get('id') or ''}",
                source="jobbi",
                title=title,
                url=item_url,
                repo="",
                labels=labels,
                bounty_amount_usd=amount,
                currency=currency,
                created_at=str(item.get("date_published") or "") or None,
                updated_at=str(item.get("date_modified") or "") or None,
                human_required=rail in {"stripe", "paypal", "bank"},
                body_excerpt=body,
                market_slug="jobbi",
                market_task_id=str(item.get("id") or ""),
            )
        results.append(op)

    log.info("Jobbi: %s agent gigs parsed", len(results))
    return results
