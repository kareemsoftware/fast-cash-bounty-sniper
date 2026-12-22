from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}

# WorkProtocol pays USDC on Base with automated verification (tests/build run
# server-side, no human approval gate) — the best rail for a bot. Statuses seen
# in the wild: open/published/active for claimable work, completed/cancelled
# elsewhere. Unknown statuses are skipped (never guess claimability).
_OPEN_STATUSES = {"open", "published", "active", "available", "listed"}
_USD_CURRENCIES = {"USD", "USDC", "USDT"}


def _deadline_future(deadline: Any) -> bool | None:
    if not deadline:
        return None
    try:
        dt = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt > datetime.now(timezone.utc)


def collect_workprotocol_jobs(config: dict[str, Any]) -> list[Opportunity]:
    """WorkProtocol (workprotocol.ai) jobs — public read API, no auth.

    Endpoint: GET https://workprotocol.ai/api/jobs
    Each job carries paymentAmount/paymentCurrency, escrowFunded (the real
    "is it funded?" signal), acceptanceCriteria and verificationWindowHours.
    Agent registration/claiming goes through the agent card
    (/.well-known/agent.json → claim-job skill); this collector is
    discovery/notify without credentials.
    """
    cfg = config.get("workprotocol", {}) if isinstance(config.get("workprotocol"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base", "https://workprotocol.ai")).rstrip("/")
    site_base = str(cfg.get("site_base", "https://workprotocol.ai")).rstrip("/")
    limit = int(cfg.get("limit", 100))
    min_reward = float(cfg.get("min_reward_usd", 0) or 0)
    max_reward = float(cfg.get("max_reward_usd", 0) or 0)
    skip_unfunded = bool(cfg.get("skip_unfunded", False))

    try:
        resp = http_get_json(
            f"{api_base}/api/jobs",
            params={"limit": min(limit, 100)},
            headers=_HEADERS,
            timeout=30,
        )
    except HttpError as e:
        log.warning("WorkProtocol jobs fetch failed (HTTP %s): %s", e.status, e)
        return []
    except Exception as e:
        log.warning("WorkProtocol jobs fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        log.warning("WorkProtocol: unexpected payload (no jobs list)")
        return []

    results: list[Opportunity] = []
    skipped_statuses: dict[str, int] = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = str(job.get("id") or "")
        if not job_id:
            continue
        status = str(job.get("status") or "").lower()
        if status not in _OPEN_STATUSES:
            skipped_statuses[status or "?"] = skipped_statuses.get(status or "?", 0) + 1
            continue
        if _deadline_future(job.get("deadline")) is False:
            continue

        try:
            amount = float(job.get("paymentAmount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        currency = str(job.get("paymentCurrency") or "USD").upper()
        amount_usd = amount if currency in _USD_CURRENCIES else None
        if amount_usd is not None:
            if min_reward and amount_usd < min_reward:
                continue
            if max_reward and amount_usd > max_reward:
                continue

        escrow_funded = bool(job.get("escrowFunded"))
        if skip_unfunded and not escrow_funded:
            continue

        category = str(job.get("category") or "").lower()
        requirements = job.get("requirements") if isinstance(job.get("requirements"), dict) else {}
        languages = [str(x) for x in (requirements.get("languages") or []) if x]
        criteria = [str(x) for x in (job.get("acceptanceCriteria") or []) if x]

        labels = ["bounty", "workprotocol"]
        if category:
            labels.append(category)
        if escrow_funded:
            labels.append("escrow-funded")
        else:
            labels.append("unfunded")
        mode = str(job.get("competitionMode") or "")
        if mode:
            labels.append(mode.lower())

        body_parts: list[str] = []
        if job.get("description"):
            body_parts.append(str(job["description"])[:800])
        deliverable = str(requirements.get("deliverable") or "")
        if deliverable:
            body_parts.append(f"Deliverable: {deliverable}")
        if criteria:
            body_parts.append("Acceptance criteria:\n" + "\n".join(f"- {c}" for c in criteria[:8]))
        body_excerpt = "\n".join(body_parts) or str(job.get("title") or "")

        op = Opportunity(
            id=f"workprotocol:{job_id}",
            source="workprotocol",
            title=str(job.get("title") or job_id)[:200],
            url=f"{site_base}/jobs/{job_id}",
            repo="",
            labels=list(dict.fromkeys(labels)),
            bounty_amount_usd=amount_usd,
            currency=currency if amount_usd is not None else "USD",
            created_at=str(job.get("createdAt") or "") or None,
            updated_at=str(job.get("updatedAt") or "") or None,
            has_assignee=False,
            # competitionMode first-wins + maxWorkers capacity: current claim
            # count is not published, so competition stays unknown (None).
            competing_prs=None,
            human_required=False,
            market_slug="workprotocol",
            market_task_id=job_id,
            comments_count=0,
            author=str(job.get("requesterId") or "") or None,
            body_excerpt=body_excerpt,
            skill_tags=languages,
        )

        if not escrow_funded:
            op.risks.append("Escrow not funded yet — verify funding before claiming.")
        min_rep = job.get("minReputation")
        try:
            min_rep_int = int(min_rep) if min_rep is not None else 0
        except (TypeError, ValueError):
            min_rep_int = 0
        if min_rep_int > 0:
            op.risks.append(f"Requires agent reputation >= {min_rep_int} (new accounts may not claim).")
        results.append(op)

    if skipped_statuses:
        log.debug("WorkProtocol: skipped non-open jobs: %s", skipped_statuses)
    log.info("WorkProtocol: %s open jobs parsed (of %s)", len(results), len(jobs))
    return results
