from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.notify.telegram import send_telegram_text


def build_daily_report(config: dict[str, Any], state: Any, payments_state: Any = None) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    runs = [r for r in (state.data.get("runs") or []) if str(r.get("finished_at", "")).startswith(today)]
    fetched = sum(int(r.get("fetched_total") or 0) for r in runs)
    new_count = sum(int(r.get("new_count") or 0) for r in runs)
    notified = sum(int(r.get("notified_count") or 0) for r in runs)
    enriched = sum(int(r.get("ai_enriched") or 0) for r in runs)
    claimed = sum(int(r.get("auto_claimed") or 0) for r in runs)
    submitted = sum(int(r.get("auto_submitted") or 0) for r in runs)

    actions = state.data.get("auto_actions") or []
    actions_today = [a for a in actions if str(a.get("at", "")).startswith(today)]
    total_merged = sum(1 for a in actions if a.get("status") == "merged")
    total_submitted = sum(1 for a in actions if a.get("status") in {"submitted", "merged", "closed"})

    lines = [
        f"Bounty Sniper daily report ({today} UTC)",
        f"Runs today: {len(runs)} | fetched: {fetched} | new: {new_count}",
        f"Alerts sent: {notified} | AI-enriched: {enriched}",
        f"Claims today: {claimed} | PRs opened today: {submitted}",
        f"All-time: PRs opened {total_submitted} | merged {total_merged}",
    ]
    if payments_state is not None:
        wallet = str((config.get("payments") or {}).get("wallet_address") or "")
        data = (payments_state.data.get("payments") or {}).get(wallet) or {}
        received_today = []
        for item in data.get("history") or []:
            if str(item.get("at", "")).startswith(today):
                received_today.append(item)
        if received_today:
            total_text = ", ".join(f"{i.get('amount')} {i.get('asset')}" for i in received_today)
            lines.append(f"Payments received today: {total_text}")
        else:
            lines.append("Payments received today: none")
        if data:
            lines.append(f"Wallet balance: {float(data.get('eth') or 0):.6f} ETH | {float(data.get('usdc') or 0):.2f} USDC")
    return "\n".join(lines)


def maybe_send_daily_report(config: dict[str, Any], state: Any, payments_state: Any = None) -> dict[str, Any]:
    """Send one daily Telegram report after the configured UTC hour. Never raises."""
    app = config.get("app", {})
    result: dict[str, Any] = {"sent": False}
    if not app.get("send_daily_report", True):
        return result
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    hour = int(app.get("daily_report_hour_utc", 8))
    if now.hour < hour:
        return result
    if state.data.get("last_daily_report") == today:
        return result
    text = build_daily_report(config, state, payments_state)
    ok = send_telegram_text(config, text)
    if ok:
        state.data["last_daily_report"] = today
        result["sent"] = True
    result["text"] = text
    return result
