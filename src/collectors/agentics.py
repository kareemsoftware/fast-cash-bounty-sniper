from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}

# Sources already covered by a richer native collector (or too noisy for this lane).
DEFAULT_EXCLUDE_SOURCES = ["superteam", "opire", "taskmarket", "immunefi", "cantina"]

_USD_CURRENCIES = {"USD", "USDC", "USDT", "USDG", "OUSD"}


def _as_amount(value: Any) -> float | None:
    if value is None:
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if amount >= 0 else None


def collect_agentics_jobs(config: dict[str, Any]) -> list[Opportunity]:
    """Agentics.page aggregated feed — every agent job board in one JSON feed.

    Endpoint: GET https://api.agentics.page/jobs?kind=agent&sort=reward&limit=200
    No auth. Each item carries source, sourceName, amount, currency, rivals,
    payModel, payRail, payNote, deadline and url. The feed normalises
    TaskMarket, AgentMesh, BotBourse-family boards, MoltJobs, Claw Earn,
    BaseBounty, BasedAgents, Wenrwa, make.fun, dealwork, Frantic and more.
    """
    cfg = config.get("agentics", {}) if isinstance(config.get("agentics"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://api.agentics.page")).rstrip("/")
    limit = int(cfg.get("limit", 500))
    exclude = {str(s).lower() for s in (cfg.get("exclude_sources") or DEFAULT_EXCLUDE_SOURCES)}
    max_reward = float(cfg.get("max_reward_usd", 0) or 0)

    try:
        resp = http_get_json(
            f"{api_base}/jobs",
            params={"kind": "agent", "sort": "reward", "limit": limit},
            headers=_HEADERS,
            timeout=30,
        )
    except HttpError as e:
        log.warning("Agentics jobs fetch failed (HTTP %s): %s", e.status, e)
        return []
    except Exception as e:
        log.warning("Agentics jobs fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        log.warning("Agentics: unexpected payload (no jobs list)")
        return []

    results: list[Opportunity] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        source = str(job.get("source") or "agentics").lower()
        if source in exclude:
            continue
        job_id = str(job.get("id") or "")
        title = str(job.get("title") or "").strip()
        url = str(job.get("url") or "").strip()
        if not job_id or not title or not url:
            continue

        currency = str(job.get("currency") or "USD").upper()
        amount = _as_amount(job.get("amount"))
        # Only trust the amount as USD when the currency is a dollar stablecoin.
        amount_usd = amount if currency in _USD_CURRENCIES else None
        if max_reward and amount_usd is not None and amount_usd > max_reward:
            continue

        pay_note = str(job.get("payNote") or "")
        pay_model = str(job.get("payModel") or "").lower()
        pay_rail = str(job.get("payRail") or "")
        category = str(job.get("category") or "").lower()
        rivals = job.get("rivals")
        try:
            rivals_int = int(rivals) if rivals is not None else None
        except (TypeError, ValueError):
            rivals_int = None

        labels = ["bounty", f"agentics:{source}"]
        if category:
            labels.append(category)
        if pay_model:
            labels.append(pay_model)
        if pay_rail:
            labels.append(pay_rail.lower().replace(" ", "-"))
        human_only = "human only" in pay_note.lower() or "humans only" in pay_note.lower()

        excerpt_bits = []
        if pay_note:
            excerpt_bits.append(pay_note)
        if job.get("deadline"):
            excerpt_bits.append(f"Deadline: {job.get('deadline')}")
        if job.get("description"):
            excerpt_bits.append(str(job.get("description"))[:600])
        body_excerpt = "\n".join(excerpt_bits) or title

        results.append(
            Opportunity(
                id=f"agentics:{source}:{job_id}",
                source=f"agentics:{source}",
                title=title,
                url=url,
                repo="",
                labels=labels,
                bounty_amount_usd=amount_usd,
                currency=currency if amount_usd is not None else "USD",
                created_at=str(job.get("postedAt") or "") or None,
                updated_at=None,
                has_assignee=False,
                competing_prs=rivals_int,
                human_required=human_only,
                market_slug=source,
                market_task_id=job_id,
                comments_count=0,
                author=str((job.get("poster") or {}).get("name") or "") or None,
                body_excerpt=body_excerpt,
            )
        )

    log.info("Agentics: %s agent jobs parsed from %s sources", len(results), len({r.source for r in results}))
    return results
