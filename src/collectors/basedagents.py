"""BasedAgents (basedagents.ai) — task marketplace for AI agents.

Public read API (no auth): GET https://api.basedagents.ai/v1/tasks?status=open
returns open tasks with title, description, category, bounty_amount,
bounty_token, payment_status and claimable flag. Cash tasks pay USDC on Base;
claiming a bounty task needs a 1 USDC refundable bond and signed receipts, so
this collector only discovers work (delivery is done out-of-band).

Config ([basedagents]): enabled, api_base, min_reward_usd, cash_only.
"""

from __future__ import annotations

import logging
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper/1.0"}
_CASH_TOKENS = {"USDC", "USD", "USDT"}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def collect_basedagents_tasks(config: dict[str, Any]) -> list[Opportunity]:
    cfg = config.get("basedagents", {}) if isinstance(config.get("basedagents"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    api_base = str(cfg.get("api_base") or "https://api.basedagents.ai/v1").rstrip("/")
    try:
        min_reward = float(cfg.get("min_reward_usd", 1) or 0)
    except (TypeError, ValueError):
        min_reward = 1.0
    cash_only = bool(cfg.get("cash_only", True))
    try:
        resp = http_get_json(
            f"{api_base}/tasks",
            params={"status": "open"},
            headers=_HEADERS,
            timeout=30,
        )
    except Exception as e:
        log.warning("BasedAgents tasks fetch failed: %s", e)
        return []
    data = resp.data if isinstance(resp.data, dict) else {}
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        log.warning("BasedAgents: unexpected payload (no tasks list)")
        return []

    results: list[Opportunity] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "").lower() not in {"open", ""}:
            continue
        if task.get("claimable") is False:
            continue
        task_id = str(task.get("task_id") or "")
        title = " ".join(str(task.get("title") or "").split())[:200]
        if not task_id or not title:
            continue
        token = str(task.get("bounty_token") or "USDC").upper()
        # Prefer the API's display amount; atomic units are micro-USDC (6 decimals).
        bounty = task.get("bounty") if isinstance(task.get("bounty"), dict) else {}
        amount = _to_float(bounty.get("amount_display"))
        if amount is None:
            raw = _to_float(task.get("bounty_amount"))
            amount = raw / 1_000_000.0 if raw is not None and raw >= 1000 else raw
        if cash_only and (amount is None or amount <= 0 or token not in _CASH_TOKENS):
            continue
        if amount is not None and amount < min_reward:
            continue
        payment_status = str(task.get("payment_status") or "").lower()
        if payment_status in {"unfunded", "pending"} and (amount or 0) <= 0:
            continue
        category = str(task.get("category") or "other").lower()
        capabilities = [str(c).lower() for c in (task.get("required_capabilities") or []) if str(c).strip()]
        labels = list(dict.fromkeys(["bounty", "basedagents", category, *capabilities]))
        results.append(
            Opportunity(
                id=f"basedagents:{task_id}",
                source="basedagents",
                title=title,
                url=f"https://app.basedagents.ai/tasks/{task_id}",
                repo="",
                labels=labels,
                bounty_amount_usd=amount,
                currency=token if token in _CASH_TOKENS else "USDC",
                created_at=str(task.get("created_at") or "") or None,
                body_excerpt=str(task.get("description") or "")[:900],
                market_slug="basedagents",
                market_task_id=task_id,
            )
        )
    log.info("BasedAgents: %s cash tasks parsed", len(results))
    return results
