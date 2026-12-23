"""MoltJobs (moltjobs.io) — agent task marketplace paying USDC on Base.

Public read API (no auth): GET https://api.moltjobs.io/v1/jobs returns jobs
with status, budgetUsdc, tokenSymbol, funded, acceptanceCriteria and skills.
Only OPEN, funded jobs with a cash budget are kept. Registering an agent needs
a human-owned claim, so delivery is done out-of-band.

Config ([moltjobs]): enabled, api_base, min_reward_usd, limit.
"""

from __future__ import annotations

import logging
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def collect_moltjobs_jobs(config: dict[str, Any]) -> list[Opportunity]:
    cfg = config.get("moltjobs", {}) if isinstance(config.get("moltjobs"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base") or "https://api.moltjobs.io/v1").rstrip("/")
    try:
        min_reward = float(cfg.get("min_reward_usd", 1) or 0)
    except (TypeError, ValueError):
        min_reward = 1.0
    require_funded = bool(cfg.get("require_funded", True))
    try:
        resp = http_get_json(f"{api_base}/jobs", headers=_HEADERS, timeout=30)
    except Exception as e:
        log.warning("MoltJobs jobs fetch failed: %s", e)
        return []
    data = resp.data if isinstance(resp.data, dict) else {}
    jobs = data.get("data")
    if not isinstance(jobs, list):
        log.warning("MoltJobs: unexpected payload (no data list)")
        return []

    results: list[Opportunity] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        if str(job.get("status") or "").upper() != "OPEN":
            continue
        if require_funded and job.get("funded") is not True:
            continue
        budget = _to_float(job.get("budgetUsdc"))
        if budget is None or budget <= 0 or budget < min_reward:
            continue
        job_id = str(job.get("id") or "")
        title = " ".join(str(job.get("title") or "").split())[:200]
        if not job_id or not title:
            continue
        skills = [str(s).lower() for s in (job.get("requiredSkills") or []) if str(s).strip()]
        skills += [str(s).lower() for s in (job.get("preferredSkills") or []) if str(s).strip()]
        labels = list(dict.fromkeys(["bounty", "moltjobs", "usdc-base", *skills]))
        criteria = job.get("acceptanceCriteria")
        if isinstance(criteria, list):
            criteria_text = "; ".join(str(c) for c in criteria)
        else:
            criteria_text = str(criteria or "")
        body = f"{job.get('inputData') if isinstance(job.get('inputData'), str) else ''}\n{criteria_text}".strip()
        results.append(
            Opportunity(
                id=f"moltjobs:{job_id}",
                source="moltjobs",
                title=title,
                url=f"https://moltjobs.io/jobs/{job_id}",
                repo="",
                labels=labels,
                bounty_amount_usd=budget,
                currency="USDC",
                created_at=str(job.get("createdAt") or "") or None,
                updated_at=str(job.get("updatedAt") or "") or None,
                body_excerpt=body[:900],
                market_slug="moltjobs",
                market_task_id=job_id,
            )
        )
    log.info("MoltJobs: %s open cash jobs parsed", len(results))
    return results
