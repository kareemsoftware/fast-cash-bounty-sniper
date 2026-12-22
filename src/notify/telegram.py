from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_post_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)


def _format_opportunity(op: Opportunity, rank: int) -> str:
    lines: list[str] = []
    lines.append(f"#{rank} [{op.score}] {op.bounty_label}")
    lines.append(op.title)
    lines.append(f"Repo: {op.repo} | Source: {op.source}")
    if op.labels:
        lines.append("Labels: " + ", ".join(op.labels[:6]))
    lines.append(f"URL: {op.url}")
    if op.also_listed:
        lines.append("Also listed via: " + " | ".join(op.also_listed[:4]))

    if op.ai_summary:
        lines.append("")
        lines.append(f"AI ({op.ai_provider or 'ai'}): {op.ai_summary}")

    if op.why_now:
        lines.append("")
        lines.append("Why now:")
        for reason in op.why_now[:3]:
            lines.append(f"- {reason}")

    if op.risks:
        lines.append("Risks:")
        for risk in op.risks[:2]:
            lines.append(f"- {risk}")

    if op.plan_draft:
        lines.append("")
        lines.append("Fast plan:")
        for step in op.plan_draft[:4]:
            lines.append(f"- {step}")

    if op.implementation_notes:
        lines.append("")
        lines.append("Implementation:")
        lines.append(op.implementation_notes[:800])

    if op.claim_draft:
        lines.append("")
        lines.append("Claim draft:")
        lines.append(op.claim_draft)

    return "\n".join(lines)


def send_telegram_message(*, token: str, chat_id: str, text: str, disable_preview: bool = True) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": disable_preview,
    }
    http_post_json(url, payload=payload, timeout=20)


def notify_opportunities(config: dict[str, Any], opportunities: list[Opportunity]) -> dict[str, Any]:
    tg = config.get("telegram", {})
    enabled = bool(tg.get("enabled", True))
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()

    result: dict[str, Any] = {"enabled": enabled, "sent": 0, "skipped": 0, "errors": [], "sent_ids": []}

    if not enabled:
        result["skipped"] = len(opportunities)
        return result
    if not token or not chat_id:
        msg = "Telegram enabled but TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing; skipping notifications."
        log.warning(msg)
        result["errors"].append(msg)
        result["skipped"] = len(opportunities)
        return result

    max_notifications = int(config.get("app", {}).get("max_notifications_per_run", 3))
    selected = opportunities[:max_notifications]

    for i, op in enumerate(selected, start=1):
        text = _format_opportunity(op, i)
        # Telegram limit is 4096 chars; keep margin.
        if len(text) > 4000:
            text = text[:3990] + "\n...[truncated]"
        try:
            send_telegram_message(token=token, chat_id=chat_id, text=text)
            result["sent"] += 1
            result["sent_ids"].append(op.id)
        except HttpError as e:
            log.warning("Telegram send failed for %s: %s", op.id, e)
            result["errors"].append(f"{op.id}: {e}")

    result["skipped"] = max(0, len(opportunities) - len(selected))
    return result


def send_telegram_text(config: dict[str, Any], text: str) -> bool:
    """Send a plain Telegram alert. Returns True on success, never raises."""
    tg = config.get("telegram", {})
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not tg.get("enabled", True) or not token or not chat_id:
        return False
    try:
        send_telegram_message(token=token, chat_id=chat_id, text=text[:4000])
        return True
    except Exception as e:
        log.warning("Telegram send failed: %s", e)
        return False


def notify_summary(config: dict[str, Any], summary: dict[str, Any]) -> None:
    tg = config.get("telegram", {})
    if not tg.get("enabled", True) or not tg.get("send_summary_when_no_new", False):
        return
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not token or not chat_id:
        return
    text = (
        "Bounty Sniper run complete\n"
        f"Fetched: {summary.get('fetched_total', 0)}\n"
        f"New: {summary.get('new_count', 0)}\n"
        f"Notified: {summary.get('notified_count', 0)}\n"
        f"Top score: {summary.get('top_score', 0)}"
    )
    try:
        send_telegram_message(token=token, chat_id=chat_id, text=text)
    except HttpError as e:
        log.warning("Telegram summary send failed: %s", e)
