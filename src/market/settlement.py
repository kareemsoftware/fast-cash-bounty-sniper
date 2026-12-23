"""Settlement poller: follow submitted market deliveries until money moves."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.market.base import MarketAdapter
from src.market.models import MarketTask
from src.market.registry import build_adapters
from src.notify.telegram import send_telegram_text
from src.storage.state import StateStore

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _is_cash_action(action: dict[str, Any]) -> bool:
    return str(action.get("reward_unit") or "").lower() == "usd"


def _payout_confirmed_message(action: dict[str, Any], slug: str, *, suffix: str = "") -> str:
    title = str(action.get("title", ""))[:140]
    url = str(action.get("url") or "")
    link = f"\n{url}" if url else ""
    if _is_cash_action(action):
        return f"Market cash payout confirmed{suffix}: {action.get('reward')} {action.get('reward_unit')} on {slug}\n{title}{link}"
    return (
        f"Market delivery confirmed{suffix}: {action.get('reward')} {action.get('reward_unit')} on {slug}\n"
        f"{title}{link}\nNote: platform credits are non-withdrawable and have no cash value."
    )


def _record_payout(state: StateStore, action: dict[str, Any], *, paid: bool) -> None:
    payouts = state.data.setdefault("expected_payouts", [])
    action_id = str(action.get("id") or "")
    existing = next((p for p in payouts if str(p.get("id")) == action_id), None)
    if existing is not None:
        if paid:
            existing["paid_confirmed"] = True
            existing["paid_at"] = _now()
        return
    cash = _is_cash_action(action)
    try:
        reward = float(action.get("reward") or 0)
    except (TypeError, ValueError):
        reward = 0.0
    entry: dict[str, Any] = {
        "id": action_id,
        "source": f"market:{action.get('market', '')}",
        "title": action.get("title"),
        "url": action.get("url"),
        "amount_usd": reward if cash else None,
        "credits": None if cash else reward,
        "currency": "USDC" if cash else "credits",
        "cash_value_usd": reward if cash else 0.0,
        "withdrawable": cash,
        "rail": "onchain" if cash else "platform_credits",
        "reward_unit": action.get("reward_unit") or ("usd" if cash else "credits"),
        "submitted_at": action.get("submitted_at") or action.get("at"),
        "recorded_at": _now(),
        "paid_confirmed": paid,
    }
    if paid:
        entry["paid_at"] = _now()
    payouts.append(entry)


def _positive_amount(entry: dict[str, Any]) -> float:
    for key in ("amount", "credits", "delta", "value", "reward"):
        if key in entry and entry[key] is not None:
            try:
                return float(entry[key])
            except (TypeError, ValueError):
                continue
    return 0.0


def _ledger_matches_task(entry: dict[str, Any], task_id: str) -> bool:
    if not task_id:
        return False
    for key in ("task_id", "taskId", "ref", "reference", "memo", "note", "description"):
        value = str(entry.get(key) or "")
        if task_id in value:
            return True
    return False


def _remind_unpaid_cash(config: dict[str, Any], state: StateStore, result: dict[str, Any]) -> None:
    """One Telegram reminder per accepted cash delivery that stays unpaid."""
    market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
    try:
        hours = float(market_cfg.get("unpaid_reminder_hours", 24))
    except (TypeError, ValueError):
        hours = 24.0
    if hours <= 0:
        return
    now = datetime.now(timezone.utc)
    for action in state.data.get("market_actions") or []:
        if not isinstance(action, dict) or action.get("status") != "accepted":
            continue
        if not _is_cash_action(action) or action.get("payment_reminder_at"):
            continue
        settled = str(action.get("settled_at") or action.get("submitted_at") or "")
        try:
            dt = datetime.fromisoformat(settled.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if (now - dt).total_seconds() < hours * 3600:
            continue
        action["payment_reminder_at"] = _now()
        result["payment_reminders"] = int(result.get("payment_reminders", 0)) + 1
        send_telegram_text(
            config,
            f"Cash payout still unpaid after {int(hours)}h: {action.get('reward')} {action.get('reward_unit')} "
            f"on {action.get('market')}\n{str(action.get('title') or '')[:140]}\n{action.get('url') or ''}",
        )


def poll_market_settlements(config: dict[str, Any], state: StateStore) -> dict[str, Any]:
    result: dict[str, Any] = {"checked": 0, "accepted": 0, "paid": 0, "rejected": 0, "errors": []}
    market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
    if not market_cfg.get("enabled", True):
        return result
    actions = state.data.get("market_actions") or []
    pending = [a for a in actions if isinstance(a, dict) and a.get("status") in {"submitted", "accepted"}]
    if not pending:
        return result

    adapters: dict[str, MarketAdapter] = {a.slug: a for a in build_adapters(config)}
    ledgers: dict[str, list[dict[str, Any]]] = {}
    for action in pending:
        slug = str(action.get("market") or "")
        adapter = adapters.get(slug)
        if adapter is None:
            continue
        task = MarketTask(
            market=slug,
            task_id=str(action.get("task_id") or ""),
            title=str(action.get("title") or ""),
            url=str(action.get("url") or ""),
        )
        result["checked"] += 1
        try:
            status = adapter.poll(task, action)
        except Exception as e:
            result["errors"].append(f"{slug}/{task.task_id}: {e}")
            status = {}
        new_status = str((status or {}).get("status") or "")
        if new_status in {"accepted", "paid"}:
            action["status"] = new_status
            action["settled_at"] = _now()
            if status.get("score") is not None:
                action["score"] = status.get("score")
            _record_payout(state, action, paid=new_status == "paid")
            if new_status == "paid":
                result["paid"] += 1
                send_telegram_text(config, _payout_confirmed_message(action, slug))
            else:
                result["accepted"] += 1
                task_url = str(action.get("url") or "")
                accepted_lines = [
                    f"Market delivery accepted: {slug} — {action.get('reward')} {action.get('reward_unit')}",
                    str(action.get("title", ""))[:140],
                ]
                if task_url:
                    accepted_lines.append(task_url)
                send_telegram_text(config, "\n".join(accepted_lines))
        elif new_status == "rejected":
            action["status"] = "rejected"
            action["settled_at"] = _now()
            action["error"] = "delivery rejected"
            result["rejected"] += 1
            send_telegram_text(config, f"Market delivery rejected on {slug}: {action.get('title', '')[:140]}")

    # Ledger cross-check: a positive ledger entry referencing the task confirms payment
    # even when the task detail endpoint doesn't expose a winner field.
    for action in pending:
        if action.get("status") not in {"submitted", "accepted"}:
            continue
        slug = str(action.get("market") or "")
        adapter = adapters.get(slug)
        if adapter is None:
            continue
        if slug not in ledgers:
            try:
                ledgers[slug] = adapter.ledger()
            except Exception as e:
                result["errors"].append(f"{slug} ledger: {e}")
                ledgers[slug] = []
        for entry in ledgers.get(slug) or []:
            if _ledger_matches_task(entry, str(action.get("task_id") or "")) and _positive_amount(entry) > 0:
                action["status"] = "paid"
                action["settled_at"] = _now()
                _record_payout(state, action, paid=True)
                result["paid"] += 1
                send_telegram_text(
                    config,
                    _payout_confirmed_message(action, slug, suffix=" (ledger)"),
                )
                break
    _remind_unpaid_cash(config, state, result)
    return result
