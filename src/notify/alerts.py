"""Telegram watchdog for stalled runs and repeated failures.

Two signals only, each rate-limited so the chat is not spammed:

* zero_actions: no claim and no PR for ``zero_actions_hours`` (nothing lands).
* repeat_failure: the same failure category appears ``repeat_failure_threshold``
  times inside ``window_hours`` (the loop is stuck on the same wall).

State keys used: ``last_progress_at``, ``last_watchdog_alert_at``,
``last_failure_alert_at`` (stored in state.json, preserved across runs).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from src.notify.telegram import send_telegram_text


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def maybe_alert_anomalies(
    config: dict[str, Any],
    state: Any,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send at most one stall alert and one repeated-failure alert. Never raises."""
    result: dict[str, Any] = {"enabled": False, "sent": 0}
    cfg = config.get("alerts", {}) if isinstance(config.get("alerts"), dict) else {}
    if not cfg.get("enabled", True):
        return result
    if config.get("app", {}).get("dry_run", False):
        return result
    tg = config.get("telegram", {}) if isinstance(config.get("telegram"), dict) else {}
    if not tg.get("enabled", True):
        return result
    result["enabled"] = True
    now = datetime.now(timezone.utc)
    summary = summary or {}

    progress_now = int(summary.get("auto_claimed") or 0) + int(summary.get("auto_submitted") or 0)
    progress_now += int(summary.get("market_submitted") or 0)
    if progress_now:
        state.data["last_progress_at"] = _iso(now)
    last_progress = _parse_ts(state.data.get("last_progress_at")) or _parse_ts(
        state.data.get("created_at")
    ) or now
    state.data.setdefault("last_progress_at", _iso(last_progress))

    # 1) Stalled: no claim and no PR for a full window.
    try:
        zero_hours = float(cfg.get("zero_actions_hours", 24))
    except (TypeError, ValueError):
        zero_hours = 24.0
    last_alert = _parse_ts(state.data.get("last_watchdog_alert_at"))
    if zero_hours > 0 and now - last_progress >= timedelta(hours=zero_hours):
        if last_alert is None or now - last_alert >= timedelta(hours=zero_hours):
            opened = sum(
                1 for a in (state.data.get("auto_actions") or []) if a.get("status") == "submitted"
            )
            if send_telegram_text(
                config,
                f"Bounty Sniper watchdog: no claim or PR for {int(zero_hours)}h.\n"
                f"Open PRs: {opened} | Runs recorded: {len(state.data.get('runs') or [])}\n"
                "Check the workflow logs and the daily report.",
            ):
                state.data["last_watchdog_alert_at"] = _iso(now)
                result["sent"] += 1

    # 2) Same failure category repeats inside the window.
    try:
        threshold = int(cfg.get("repeat_failure_threshold", 3))
        window_h = float(cfg.get("window_hours", 24))
        repeat_h = float(cfg.get("repeat_alert_hours", 12))
    except (TypeError, ValueError):
        threshold, window_h, repeat_h = 3, 24.0, 12.0
    cutoff = now - timedelta(hours=window_h)
    counts: dict[str, int] = {}
    for action in state.data.get("auto_actions") or []:
        if not isinstance(action, dict):
            continue
        cat = str(action.get("failure_category") or "")
        when = _parse_ts(action.get("at"))
        if cat and when is not None and when >= cutoff:
            counts[cat] = counts.get(cat, 0) + 1
    top_cat, top_count = ("", 0)
    for cat, count in counts.items():
        if count > top_count:
            top_cat, top_count = cat, count
    if threshold > 0 and top_count >= threshold:
        last_fail_alert = _parse_ts(state.data.get("last_failure_alert_at"))
        if last_fail_alert is None or now - last_fail_alert >= timedelta(hours=repeat_h):
            if send_telegram_text(
                config,
                f"Bounty Sniper watchdog: failure '{top_cat}' happened {top_count} times "
                f"in the last {int(window_h)}h.\n"
                "Tune the loop or inspect a recent action in data/state.json.",
            ):
                state.data["last_failure_alert_at"] = _iso(now)
                result["sent"] += 1
    return result
