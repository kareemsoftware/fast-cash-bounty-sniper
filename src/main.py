from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

# Allow running as: python -m src.main OR python src/main.py
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.collectors.algora import collect_algora_bounties
from src.collectors.github_search import search_github_issues
from src.core.action_pack import build_action_pack
from src.core.config import load_config
from src.core.models import Opportunity, utc_now_iso
from src.core.score import score_opportunity
from src.notify.telegram import notify_opportunities, notify_summary
from src.storage.state import StateStore

log = logging.getLogger("bounty_sniper")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def merge_opportunities(items: list[Opportunity]) -> list[Opportunity]:
    """Merge duplicates by id, preferring richer/more recent data."""
    merged: dict[str, Opportunity] = {}
    for op in items:
        existing = merged.get(op.id)
        if existing is None:
            merged[op.id] = op
            continue
        # Prefer known bounty amount.
        if existing.bounty_amount_usd is None and op.bounty_amount_usd is not None:
            existing.bounty_amount_usd = op.bounty_amount_usd
        # Prefer longer title/body.
        if len(op.title) > len(existing.title):
            existing.title = op.title
        if len(op.body_excerpt) > len(existing.body_excerpt):
            existing.body_excerpt = op.body_excerpt
        # Merge labels.
        labels = list(dict.fromkeys([*existing.labels, *op.labels]))
        existing.labels = labels
        # Prefer more informative metadata.
        existing.comments_count = max(existing.comments_count, op.comments_count)
        existing.has_assignee = existing.has_assignee or op.has_assignee
        existing.linked_pr_count = max(existing.linked_pr_count, op.linked_pr_count)
        existing.updated_at = max(filter(None, [existing.updated_at, op.updated_at]), default=existing.updated_at)
        existing.created_at = existing.created_at or op.created_at
        # Keep source as combined for traceability.
        if op.source not in existing.source:
            existing.source = f"{existing.source}+{op.source}"
    return list(merged.values())


def collect_all(config: dict[str, Any]) -> list[Opportunity]:
    items: list[Opportunity] = []
    try:
        algora_items = collect_algora_bounties(config)
        log.info("Collected %s opportunities from Algora", len(algora_items))
        items.extend(algora_items)
    except Exception as e:
        log.exception("Algora collector error: %s", e)

    try:
        gh_items = search_github_issues(config)
        log.info("Collected %s opportunities from GitHub search", len(gh_items))
        items.extend(gh_items)
    except Exception as e:
        log.exception("GitHub collector error: %s", e)

    return items


def rank_and_prepare(items: list[Opportunity], config: dict[str, Any]) -> list[Opportunity]:
    prepared: list[Opportunity] = []
    for op in items:
        scored = score_opportunity(op, config)
        prepared.append(build_action_pack(scored))
    prepared.sort(key=lambda x: (x.score, x.updated_at or "", x.created_at or ""), reverse=True)
    return prepared


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fast-Cash Bounty Sniper - find and rank quick bounty opportunities.")
    parser.add_argument("--config", help="Path to TOML config file", default=None)
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram notifications or write notified state")
    parser.add_argument("--once", action="store_true", help="Run one cycle (default behavior)")
    parser.add_argument("--limit", type=int, default=None, help="Max opportunities to print")
    parser.add_argument("--verbose", action="store_true", help="DEBUG logging")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    if args.verbose:
        config["app"]["log_level"] = "DEBUG"
    if args.dry_run:
        config["app"]["dry_run"] = True

    setup_logging(config.get("app", {}).get("log_level", "INFO"))
    log.info("Starting %s", config.get("app", {}).get("name", "Bounty Sniper"))
    log.info("Config: %s", config.get("_meta", {}).get("config_path"))

    state = StateStore.load(config.get("app", {}).get("state_path", "data/state.json"))
    started_at = utc_now_iso()

    raw_items = collect_all(config)
    merged = merge_opportunities(raw_items)
    ranked = rank_and_prepare(merged, config)

    # Mark seen + find new
    new_items: list[Opportunity] = []
    for op in ranked:
        is_new = state.mark_seen(op.to_dict())
        if is_new:
            new_items.append(op)

    min_notify = int(config.get("app", {}).get("min_score_notify", 75))
    notifiable = [op for op in new_items if op.score >= min_notify and op.recommended_action == "claim_now"]
    notifiable = [op for op in notifiable if not state.is_notified(op.id)]

    # Console report
    print_report(ranked, new_items, notifiable, limit=args.limit or 15)

    dry_run = bool(config.get("app", {}).get("dry_run", False))
    notify_result: dict[str, Any] = {"sent": 0, "skipped": len(notifiable), "errors": [], "sent_ids": []}
    if dry_run:
        log.info("Dry run enabled: skipping Telegram and notified-state writes")
    else:
        notify_result = notify_opportunities(config, notifiable)
        sent_ids = set(notify_result.get("sent_ids", []))
        for op in notifiable[: int(config.get("app", {}).get("max_notifications_per_run", 3))]:
            # Mark only successfully delivered notifications to avoid duplicates on partial failure.
            if op.id in sent_ids:
                state.mark_notified(op.to_dict())

    summary = {
        "started_at": started_at,
        "finished_at": utc_now_iso(),
        "fetched_total": len(raw_items),
        "merged_total": len(merged),
        "new_count": len(new_items),
        "notifiable_count": len(notifiable),
        "notified_count": notify_result.get("sent", 0),
        "top_score": ranked[0].score if ranked else 0,
        "dry_run": dry_run,
        "errors": notify_result.get("errors", []),
    }
    state.record_run(summary)
    state.prune_seen()
    if not dry_run:
        state.save()
        if not notifiable and config.get("telegram", {}).get("send_summary_when_no_new", False):
            notify_summary(config, summary)
    else:
        log.info("Dry run: state not saved")

    log.info(
        "Run complete | fetched=%s merged=%s new=%s notifiable=%s notified=%s top_score=%s",
        summary["fetched_total"],
        summary["merged_total"],
        summary["new_count"],
        summary["notifiable_count"],
        summary["notified_count"],
        summary["top_score"],
    )
    return 0


def print_report(ranked: list[Opportunity], new_items: list[Opportunity], notifiable: list[Opportunity], limit: int = 15) -> None:
    print("")
    print("=" * 72)
    print("FAST-CASH BOUNTY SNIPER - RUN REPORT")
    print("=" * 72)
    print(f"Total ranked: {len(ranked)} | New: {len(new_items)} | Notifiable now: {len(notifiable)}")
    print("")

    show = ranked[:limit]
    if not show:
        print("No opportunities found. Check config queries/orgs or network access.")
        return

    for idx, op in enumerate(show, start=1):
        badge = "*" if op in notifiable else " "
        print(f"{badge} {idx:>2}. [{op.score:>3}] {op.bounty_label} | {op.title}")
        print(f"      {op.repo} | {op.source} | {op.recommended_action}")
        print(f"      {op.url}")
        if op.why_now:
            print(f"      why: {op.why_now[0]}")
        if op.risks:
            print(f"      risk: {op.risks[0]}")
    print("")
    print("* = would notify now")
    print("")


if __name__ == "__main__":
    raise SystemExit(main())
