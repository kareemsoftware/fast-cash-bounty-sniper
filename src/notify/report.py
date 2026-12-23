from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.notify.telegram import send_telegram_text
from src.payments.wallet import get_primary_payment_address


def _avg_review_score(entries: list[dict[str, Any]]) -> str:
    scores = [float(e.get("review_score")) for e in entries if isinstance(e.get("review_score"), (int, float))]
    if not scores:
        return "n/a"
    return f"{sum(scores) / len(scores):.0f}/100 ({len(scores)} reviewed)"


def _is_credit_payout(payout: dict[str, Any]) -> bool:
    currency = str(payout.get("currency") or "").lower()
    if currency in {"credits", "credit", "cc"}:
        return True
    if payout.get("amount_usd") is None and payout.get("credits") is not None:
        return True
    return False


def _format_wallet_balances(data: dict[str, Any]) -> str:
    """Human-readable multi-rail balance summary; zeros are compressed."""
    networks = data.get("networks") if isinstance(data.get("networks"), dict) else {}
    positive: list[str] = []
    if networks:
        for network in sorted(networks):
            balances = networks.get(network) or {}
            if not isinstance(balances, dict):
                continue
            for asset in sorted(balances):
                try:
                    value = float(balances.get(asset) or 0)
                except (TypeError, ValueError):
                    continue
                if value > 0:
                    positive.append(f"{value:g} {asset} ({network})")
    else:
        eth = float(data.get("eth") or 0)
        usdc = float(data.get("usdc") or 0)
        if eth > 0:
            positive.append(f"{eth:.6f} ETH (ethereum)")
        if usdc > 0:
            positive.append(f"{usdc:.2f} USDC (ethereum)")
    if positive:
        return "Wallet balance: " + " | ".join(positive)
    return "Wallet balance: 0 across all tracked payout rails (EVM/Tron/Solana/Bitcoin)"


def build_daily_report(config: dict[str, Any], state: Any, payments_state: Any = None) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    runs = [r for r in (state.data.get("runs") or []) if str(r.get("finished_at", "")).startswith(today)]
    fetched = sum(int(r.get("fetched_total") or 0) for r in runs)
    new_count = sum(int(r.get("new_count") or 0) for r in runs)
    notified = sum(int(r.get("notified_count") or 0) for r in runs)
    enriched = sum(int(r.get("ai_enriched") or 0) for r in runs)
    claimed = sum(int(r.get("auto_claimed") or 0) for r in runs)
    submitted = sum(int(r.get("auto_submitted") or 0) for r in runs)
    market_submitted = sum(int(r.get("market_submitted") or 0) for r in runs)
    market_paid = sum(int(r.get("market_paid") or 0) for r in runs)

    actions = state.data.get("auto_actions") or []
    actions_today = [a for a in actions if str(a.get("at", "")).startswith(today)]
    total_merged = sum(1 for a in actions if a.get("status") == "merged")
    total_submitted = sum(1 for a in actions if a.get("status") in {"submitted", "merged", "closed"})

    lines = [
        f"Bounty Sniper daily report ({today} UTC)",
        f"Runs today: {len(runs)} | fetched: {fetched} | new: {new_count}",
        f"Alerts sent: {notified} | AI-enriched: {enriched}",
        f"Claims today: {claimed} | PRs opened today: {submitted}",
        f"Market deliveries today: {market_submitted} | payouts confirmed: {market_paid}",
        f"All-time: PRs opened {total_submitted} | merged {total_merged}",
        f"Review quality (avg score): {_avg_review_score(state.data.get('auto_actions') or [])}",
    ]
    failed_today_cats: dict[str, int] = {}
    for a in actions_today:
        cat = str(a.get("failure_category") or "")
        if cat:
            failed_today_cats[cat] = failed_today_cats.get(cat, 0) + 1
    if failed_today_cats:
        breakdown = ", ".join(f"{k} {v}" for k, v in sorted(failed_today_cats.items(), key=lambda x: -x[1]))
        lines.append(f"Failed attempts today: {sum(failed_today_cats.values())} ({breakdown})")
    # Merge rate per source and skill-tag outcomes: shows where PRs actually land.
    actions_all = [a for a in actions if isinstance(a, dict)]
    by_source: dict[str, list[int]] = {}
    for a in actions_all:
        src = str(a.get("source") or "unknown").split("+")[0] or "unknown"
        row = by_source.setdefault(src, [0, 0])
        if a.get("status") in {"submitted", "merged", "closed"}:
            row[0] += 1
            if a.get("status") == "merged":
                row[1] += 1
    if by_source:
        parts = []
        for src, (total, merged) in sorted(by_source.items(), key=lambda x: -x[1][0]):
            rate = f"{merged * 100 // total}%" if total else "0%"
            parts.append(f"{src} {merged}/{total} ({rate})")
        lines.append("Merge rate by source: " + " | ".join(parts[:6]))
    tag_outcomes = state.data.get("tag_stats") or {}
    if isinstance(tag_outcomes, dict) and tag_outcomes:
        parts = []
        for tag, stat in sorted(
            tag_outcomes.items(),
            key=lambda x: -(int((x[1] or {}).get("merged", 0)) if isinstance(x[1], dict) else 0),
        )[:6]:
            if not isinstance(stat, dict):
                continue
            parts.append(
                f"{tag} merged {int(stat.get('merged', 0))}/closed {int(stat.get('closed', 0))}"
            )
        if parts:
            lines.append("Skill-tag outcomes: " + " | ".join(parts))
    payouts = state.data.get("expected_payouts") or []
    if payouts:
        pending = [p for p in payouts if not p.get("paid_confirmed")]
        cash_pending = [p for p in pending if not _is_credit_payout(p)]
        pending_usd = sum(float(p.get("amount_usd") or 0) for p in cash_pending)
        pending_credits = sum(
            float(p.get("credits") or p.get("amount_usd") or 0)
            for p in pending
            if _is_credit_payout(p)
        )
        parts = [f"Expected payouts: {len(pending)} pending"]
        if cash_pending or not pending_credits:
            parts.append(f"cash ≈ ${pending_usd:.0f}")
        if pending_credits:
            parts.append(f"{pending_credits:g} credits (platform credits, non-withdrawable, no cash value)")
        lines.append(" | ".join(parts) + f" ({len(payouts)} recorded total)")
    if payments_state is not None:
        wallet = get_primary_payment_address(config)
        data = (payments_state.data.get("payments") or {}).get(wallet) or {}
        receipts_today = [
            r for r in (payments_state.data.get("received_payments") or [])
            if isinstance(r, dict) and str(r.get("received_at", "")).startswith(today)
        ]
        received_today = [
            item for item in (data.get("history") or [])
            if str(item.get("at", "")).startswith(today)
        ]
        if receipts_today:
            total_text = ", ".join(
                f"{r.get('amount')} {r.get('asset')} ({r.get('network')})"
                + (
                    " → " + ", ".join(str(x) for x in (r.get("matched_payouts") or []))
                    if r.get("matched_payouts")
                    else ""
                )
                for r in receipts_today
            )
            lines.append(f"Payments received today (balance-confirmed): {total_text}")
        elif received_today:
            total_text = ", ".join(
                f"{i.get('amount')} {i.get('asset')}" + (f" ({i.get('network')})" if i.get("network") else "")
                for i in received_today
            )
            lines.append(f"Payments received today: {total_text}")
        else:
            lines.append("Payments received today: none")
        if data:
            lines.append(_format_wallet_balances(data))
    return "\n".join(lines)


def build_monthly_report(config: dict[str, Any], state: Any, payments_state: Any = None) -> str:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    runs = [r for r in (state.data.get("runs") or []) if str(r.get("finished_at", "")).startswith(month)]
    fetched = sum(int(r.get("fetched_total") or 0) for r in runs)
    new_count = sum(int(r.get("new_count") or 0) for r in runs)
    submitted = sum(int(r.get("auto_submitted") or 0) for r in runs)

    actions = state.data.get("auto_actions") or []
    month_actions = [a for a in actions if str(a.get("submitted_at") or a.get("at") or "").startswith(month)]
    month_submitted = sum(1 for a in month_actions if a.get("pr_url"))
    month_merged = sum(1 for a in month_actions if a.get("status") == "merged")
    total_merged = sum(1 for a in actions if a.get("status") == "merged")
    total_submitted = sum(1 for a in actions if a.get("status") in {"submitted", "merged", "closed"})

    lines = [
        f"Bounty Sniper monthly report ({month})",
        f"Runs: {len(runs)} | fetched: {fetched} | new: {new_count} | PRs opened: {month_submitted} | merged: {month_merged}",
        f"All-time: PRs opened {total_submitted} | merged {total_merged}",
        f"Review quality (avg score): {_avg_review_score(state.data.get('auto_actions') or [])}",
    ]
    month_fail_cats: dict[str, int] = {}
    for a in month_actions:
        cat = str(a.get("failure_category") or "")
        if cat:
            month_fail_cats[cat] = month_fail_cats.get(cat, 0) + 1
    if month_fail_cats:
        breakdown = ", ".join(f"{k} {v}" for k, v in sorted(month_fail_cats.items(), key=lambda x: -x[1]))
        lines.append(f"Failed attempts this month: {sum(month_fail_cats.values())} ({breakdown})")
    all_fail = state.data.get("failure_stats") or {}
    if isinstance(all_fail, dict) and all_fail:
        top = sorted(all_fail.items(), key=lambda x: -int(x[1] or 0))[:6]
        lines.append("Failure reasons (all-time): " + ", ".join(f"{k} {v}" for k, v in top))
    month_market = [
        a for a in (state.data.get("market_actions") or [])
        if str(a.get("submitted_at") or a.get("at") or "").startswith(month)
    ]
    if month_market:
        m_submitted = sum(1 for a in month_market if a.get("status") in {"submitted", "accepted", "paid"})
        m_paid = sum(1 for a in month_market if a.get("status") == "paid")
        lines.append(f"Market deliveries: {m_submitted} submitted | {m_paid} paid")
    month_payouts = [
        p for p in (state.data.get("expected_payouts") or []) if str(p.get("merged_at") or "").startswith(month)
    ]
    if month_payouts:
        cash_payouts = [p for p in month_payouts if not _is_credit_payout(p)]
        pending_usd = sum(float(p.get("amount_usd") or 0) for p in cash_payouts if not p.get("paid_confirmed"))
        confirmed_usd = sum(float(p.get("amount_usd") or 0) for p in cash_payouts if p.get("paid_confirmed"))
        lines.append(
            f"Merged-PR payouts: ${pending_usd:.0f} pending payment, "
            f"${confirmed_usd:.0f} confirmed ({len(month_payouts)} PRs this month)"
        )
        credits = sum(
            float(p.get("credits") or p.get("amount_usd") or 0)
            for p in month_payouts
            if _is_credit_payout(p)
        )
        if credits:
            lines.append(f"Platform credits this month: {credits:g} credits (non-withdrawable, no cash value)")
    if payments_state is not None:
        wallet = get_primary_payment_address(config)
        data = (payments_state.data.get("payments") or {}).get(wallet) or {}
        receipts_month = [
            r for r in (payments_state.data.get("received_payments") or [])
            if isinstance(r, dict) and str(r.get("received_at", "")).startswith(month)
        ]
        totals: dict[str, float] = {}
        if receipts_month:
            for item in receipts_month:
                asset = str(item.get("asset") or "?")
                totals[asset] = totals.get(asset, 0.0) + float(item.get("amount") or 0)
        else:
            for item in data.get("history") or []:
                if str(item.get("at", "")).startswith(month):
                    asset = str(item.get("asset") or "?")
                    totals[asset] = totals.get(asset, 0.0) + float(item.get("amount") or 0)
        if totals:
            label = "Income this month (balance-confirmed)" if receipts_month else "Income this month"
            lines.append(label + ": " + ", ".join(f"{v:g} {k}" for k, v in sorted(totals.items())))
        else:
            lines.append("Income this month: none yet")
        if data:
            lines.append(_format_wallet_balances(data))
    return "\n".join(lines)


def maybe_send_monthly_report(config: dict[str, Any], state: Any, payments_state: Any = None) -> dict[str, Any]:
    """Send one monthly Telegram report on/after the configured day. Never raises."""
    app = config.get("app", {})
    result: dict[str, Any] = {"sent": False}
    if not app.get("send_monthly_report", True):
        return result
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")
    day = int(app.get("monthly_report_day", 1))
    if now.day < day:
        return result
    if state.data.get("last_monthly_report") == month:
        return result
    text = build_monthly_report(config, state, payments_state)
    if send_telegram_text(config, text):
        state.data["last_monthly_report"] = month
        result["sent"] = True
    result["text"] = text
    return result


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
