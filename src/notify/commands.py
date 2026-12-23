from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.notify.telegram import send_telegram_text
from src.payments.wallet import get_payment_addresses, get_primary_payment_address
from src.storage.state import StateStore

log = logging.getLogger(__name__)

HELP_TEXT = (
    "Bounty Sniper commands:\n"
    "/status - current state and stats\n"
    "/payments - confirmed wallet receipts and balances\n"
    "/pause - stop claiming/PRs\n"
    "/resume - continue claiming/PRs\n"
    "/limit N - max actions per run (0 = use config)\n"
    "/help - this message"
)


def _status_text(config: dict[str, Any], state: Any) -> str:
    actions = state.data.get("auto_actions") or []
    submitted = sum(1 for a in actions if a.get("status") in {"submitted", "merged", "closed"})
    merged = sum(1 for a in actions if a.get("status") == "merged")
    runs = state.data.get("runs") or []
    last = runs[-1] if runs else {}
    addresses = get_payment_addresses(config)
    wallet = get_primary_payment_address(config)
    primary = ("evm", "tron", "sol", "sol_extra", "btc", "ltc", "doge")
    labels = {"evm": "EVM", "sol_extra": "SOL-EXTRA"}
    rails = ", ".join(labels.get(k, k.upper()) for k in primary if k in addresses)
    lines = [
        "Bounty Sniper status",
        f"Paused: {'yes' if state.data.get('paused') else 'no'}",
        f"Last run: {last.get('finished_at') or 'never'} | fetched {last.get('fetched_total', 0)} | new {last.get('new_count', 0)}",
        f"PRs opened: {submitted} | merged: {merged}",
        f"Auto limit override: {state.data.get('auto_limit_override') or 'config'}",
        f"Wallet: {wallet}",
    ]
    if rails:
        lines.append(f"Payout rails: {rails}")
    return "\n".join(lines)


def _payments_text(config: dict[str, Any], state: Any) -> str:
    path = str((config.get("app") or {}).get("payments_state_path") or "data/payments_state.json")
    pstate = StateStore.load(path)
    receipts = [
        r for r in (pstate.data.get("received_payments") or []) if isinstance(r, dict)
    ]
    lines = ["Payment confirmations (balance-verified)"]
    if receipts:
        for r in list(reversed(receipts))[:5]:
            matched = r.get("matched_payouts") or []
            extra = " | payout(s): " + ", ".join(str(x) for x in matched) if matched else ""
            lines.append(
                f"✅ {r.get('received_at')} +{r.get('amount')} {r.get('asset')} on {r.get('network')}"
                f" (balance {r.get('balance_after')}){extra}"
            )
        if len(receipts) > 5:
            lines.append(f"... and {len(receipts) - 5} more confirmed receipt(s)")
    else:
        lines.append("No confirmed receipts yet.")
    data = (pstate.data.get("payments") or {}).get(get_primary_payment_address(config)) or {}
    if data:
        from src.notify.report import _format_wallet_balances

        lines.append(_format_wallet_balances(data))
    return "\n".join(lines)


def handle_command(text: str, config: dict[str, Any], state: Any) -> str | None:
    """Handle one bot command; returns the reply text, or None for unknown text."""
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().split("@")[0]
    if cmd == "/status":
        return _status_text(config, state)
    if cmd == "/payments":
        return _payments_text(config, state)
    if cmd == "/pause":
        state.data["paused"] = True
        return "Paused. Auto claiming/PRs are stopped. Send /resume to continue."
    if cmd == "/resume":
        state.data["paused"] = False
        return "Resumed. Auto mode is active again."
    if cmd == "/limit":
        if len(parts) >= 2 and parts[1].isdigit():
            value = int(parts[1])
            if value <= 0:
                state.data.pop("auto_limit_override", None)
                return "Limit override cleared. Using config value."
            state.data["auto_limit_override"] = min(value, 10)
            return f"Limit set: max {state.data['auto_limit_override']} action(s) per run."
        return "Usage: /limit N (1-10, or 0 to clear)."
    if cmd in {"/help", "/start"}:
        return HELP_TEXT
    return None


def poll_commands(config: dict[str, Any], state: Any) -> dict[str, Any]:
    """Process pending Telegram commands from the configured chat. Never raises."""
    result: dict[str, Any] = {"enabled": False, "processed": 0, "replies": 0}
    tg = config.get("telegram", {})
    if not tg.get("commands_enabled", True):
        return result
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not token or not chat_id:
        return result
    result["enabled"] = True
    offset = state.data.get("telegram_update_offset")
    params: dict[str, Any] = {"timeout": 0, "allowed_updates": '["message"]'}
    if offset:
        params["offset"] = int(offset)
    try:
        body = http_get_json(f"https://api.telegram.org/bot{token}/getUpdates", params=params, timeout=20).data or {}
    except Exception as e:
        log.debug("Telegram getUpdates failed: %s", e)
        return result
    if not body.get("ok"):
        return result
    max_id = int(offset or 0) - 1
    for upd in body.get("result") or []:
        upd_id = int(upd.get("update_id") or 0)
        max_id = max(max_id, upd_id)
        msg = upd.get("message") or {}
        sender_chat = str((msg.get("chat") or {}).get("id") or "")
        if sender_chat != chat_id:
            continue  # ignore other chats
        text = str(msg.get("text") or "")
        if not text.startswith("/"):
            continue
        reply = handle_command(text, config, state)
        if reply is None:
            continue
        result["processed"] += 1
        if send_telegram_text(config, reply):
            result["replies"] += 1
    if max_id >= int(offset or 0):
        state.data["telegram_update_offset"] = max_id + 1
    return result
