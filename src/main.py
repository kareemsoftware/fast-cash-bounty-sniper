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

from src.ai.enrich import enrich_opportunities
from src.auto.runner import monitor_pending_prs, run_automation, run_fast_claim
from src.collectors.agentics import collect_agentics_jobs
from src.collectors.algora import collect_algora_bounties
from src.collectors.basebounty import collect_basebounty_bounties
from src.collectors.basedagents import collect_basedagents_tasks
from src.collectors.frantic import collect_frantic_bounties
from src.collectors.github_search import search_github_issues
from src.collectors.jobbi import collect_jobbi_gigs
from src.collectors.moltjobs import collect_moltjobs_jobs
from src.collectors.issuehunt import collect_issuehunt_bounties
from src.collectors.makefun import collect_makefun_bounties
from src.collectors.opire import collect_opire_bounties
from src.collectors.superteam import collect_superteam_listings
from src.collectors.taskbounty import collect_taskbounty_bounties
from src.collectors.taskmarket import collect_taskmarket_tasks
from src.collectors.workprotocol import collect_workprotocol_jobs
from src.core.action_pack import build_action_pack
from src.core.arbitrage import apply_arbitrage
from src.core.config import load_config
from src.core.learning import apply_learning
from src.core.link_enrich import enrich_linked_prs
from src.core.models import Opportunity, utc_now_iso
from src.core.repo_health import apply_repo_health
from src.core.repo_meta import apply_repo_meta
from src.core.score import score_opportunity
from src.health import run_health_checks
from src.market.executor import MarketExecutor
from src.market.settlement import poll_market_settlements
from src.notify.alerts import maybe_alert_anomalies
from src.notify.commands import poll_commands
from src.notify.report import (
    build_daily_report,
    build_monthly_report,
    maybe_send_daily_report,
    maybe_send_monthly_report,
)
from src.notify.telegram import notify_opportunities, notify_summary
from src.payments.wallet import check_payments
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
        # Known competition: keep the most conservative (highest) count; None means unknown.
        if op.competing_prs is not None:
            existing.competing_prs = (
                op.competing_prs
                if existing.competing_prs is None
                else max(existing.competing_prs, op.competing_prs)
            )
        existing.updated_at = max(filter(None, [existing.updated_at, op.updated_at]), default=existing.updated_at)
        existing.created_at = existing.created_at or op.created_at
        # Keep source as combined for traceability.
        if op.source not in existing.source:
            existing.source = f"{existing.source}+{op.source}"
    return list(merged.values())


MARKET_COLLECTORS = (
    ("Agentics", collect_agentics_jobs),
    ("TaskMarket", collect_taskmarket_tasks),
    ("make.fun", collect_makefun_bounties),
    ("WorkProtocol", collect_workprotocol_jobs),
    ("Jobbi", collect_jobbi_gigs),
    ("BaseBounty", collect_basebounty_bounties),
    ("Frantic", collect_frantic_bounties),
    ("BasedAgents", collect_basedagents_tasks),
    ("MoltJobs", collect_moltjobs_jobs),
)


def collect_all(config: dict[str, Any], *, market_only: bool = False) -> list[Opportunity]:
    items: list[Opportunity] = []
    collectors = MARKET_COLLECTORS if market_only else (
        ("GitHub search", search_github_issues),
        ("TaskBounty", collect_taskbounty_bounties),
        ("Opire", collect_opire_bounties),
        ("IssueHunt", collect_issuehunt_bounties),
        ("Superteam", collect_superteam_listings),
        ("Algora", collect_algora_bounties),
        *MARKET_COLLECTORS,
    )
    for name, collector in collectors:
        try:
            got = collector(config)
            log.info("Collected %s opportunities from %s", len(got), name)
            items.extend(got)
        except Exception as e:
            log.exception("%s collector error: %s", name, e)
    return items


def rank_and_prepare(items: list[Opportunity], config: dict[str, Any], state: Any = None) -> list[Opportunity]:
    prepared: list[Opportunity] = []
    for op in items:
        scored = score_opportunity(op, config)
        prepared.append(build_action_pack(scored))
    if state is not None:
        apply_learning(prepared, state, config)
    prepared.sort(key=lambda x: (x.score, x.updated_at or "", x.created_at or ""), reverse=True)
    return prepared


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fast-Cash Bounty Sniper - find and rank quick bounty opportunities.")
    parser.add_argument("--config", help="Path to TOML config file", default=None)
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram notifications or write notified state")
    parser.add_argument("--once", action="store_true", help="Run one cycle (default behavior)")
    parser.add_argument("--limit", type=int, default=None, help="Max opportunities to print")
    parser.add_argument("--min-score", type=int, default=None, help="Override min_score_notify threshold")
    parser.add_argument("--verbose", action="store_true", help="DEBUG logging")
    parser.add_argument("--no-ai", action="store_true", help="Disable AI enrichment (rule-based action packs only)")
    parser.add_argument("--ai-provider", choices=["nvidia", "kilo"], default=None, help="Use one free AI provider only")
    parser.add_argument("--auto", action="store_true", help="Fully automatic mode: claim, implement with AI, open PR")
    parser.add_argument("--health", action="store_true", help="Check GitHub, Telegram, AI, RPC and exit")
    parser.add_argument("--payments-only", action="store_true", help="Only check the payout wallet and exit")
    parser.add_argument("--report", action="store_true", help="Print daily + monthly earnings report and exit")
    parser.add_argument(
        "--market-only",
        action="store_true",
        help="Agent-marketplace lane only: collect agent jobs, deliver work, poll settlements",
    )
    parser.add_argument("--no-market", action="store_true", help="Disable the agent-marketplace lane for this run")
    parser.add_argument(
        "--fast-claim",
        action="store_true",
        help="Lightweight pass: reserve high-score funded issues with a claim comment only",
    )
    return parser.parse_args()


def _run_fast_claim_mode(config: dict[str, Any]) -> int:
    """Lightweight 5-minute pass: score GitHub/Opire issues and reserve the best."""
    state = StateStore.load(config.get("app", {}).get("state_path", "data/state.json"))
    poll_commands(config, state)
    started_at = utc_now_iso()
    items: list[Opportunity] = []
    for name, collector in (
        ("GitHub search", search_github_issues),
        ("Opire", collect_opire_bounties),
        ("Jobbi", collect_jobbi_gigs),
    ):
        try:
            items.extend(collector(config))
        except Exception as e:
            log.exception("Fast claim %s collector error: %s", name, e)
    merged = merge_opportunities(items)
    ranked = rank_and_prepare(merged, config, state)
    # No link/health lookups here: this pass must finish in well under a minute.
    try:
        claim_result = run_fast_claim(ranked[:80], config, state)
    except Exception as e:
        claim_result = {"enabled": False, "claimed": 0, "errors": [str(e)]}
        log.warning("Fast claim error: %s", e)
    print(
        f"Fast claim done | fetched={len(merged)} ranked={len(ranked)} "
        f"claimed={claim_result.get('claimed', 0)} errors={len(claim_result.get('errors', []))}"
    )
    for err in claim_result.get("errors", []):
        log.warning("Fast claim note: %s", err)
    if not config.get("app", {}).get("dry_run", False):
        state.record_run(
            {
                "started_at": started_at,
                "finished_at": utc_now_iso(),
                "fetched_total": len(items),
                "merged_total": len(merged),
                "new_count": 0,
                "notifiable_count": 0,
                "notified_count": 0,
                "top_score": ranked[0].score if ranked else 0,
                "dry_run": False,
                "fast_claimed": claim_result.get("claimed", 0),
            }
        )
        state.save()
    return 0


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    if args.verbose:
        config["app"]["log_level"] = "DEBUG"
    if args.dry_run:
        config["app"]["dry_run"] = True
    if args.min_score is not None:
        config["app"]["min_score_notify"] = args.min_score
    if args.no_ai:
        config["ai"]["enabled"] = False
    if args.ai_provider:
        config["ai"]["providers_order"] = [args.ai_provider]
    if args.auto:
        config["auto"]["enabled"] = True
    if args.no_market:
        config.setdefault("market", {})["enabled"] = False

    setup_logging(config.get("app", {}).get("log_level", "INFO"))

    if args.health:
        checks = run_health_checks(config)
        print("BOUNTY SNIPER HEALTH CHECK")
        print("=" * 40)
        failed = 0
        for c in checks:
            mark = "OK  " if c["ok"] else "FAIL"
            if not c["ok"]:
                failed += 1
            print(f"[{mark}] {c['name']}: {c['detail']}")
        return 0 if failed == 0 else 1

    if args.report:
        r_state = StateStore.load(config.get("app", {}).get("state_path", "data/state.json"))
        p_state = StateStore.load(config.get("app", {}).get("payments_state_path", "data/payments_state.json"))
        print(build_daily_report(config, r_state, p_state))
        print("")
        print(build_monthly_report(config, r_state, p_state))
        return 0

    if args.payments_only:
        p_state = StateStore.load(config.get("app", {}).get("payments_state_path", "data/payments_state.json"))
        p_res = check_payments(config, p_state)
        for msg in p_res.get("new_payments", []):
            print(msg)
        for err in p_res.get("errors", []):
            print(f"payment check error: {err}")
        if not config.get("app", {}).get("dry_run", False) and p_res.get("enabled"):
            p_state.save()
        print(
            f"payments check done | checked={p_res.get('checked')} "
            f"new={len(p_res.get('new_payments', []))} "
            f"confirmed={len(p_res.get('confirmed_payments', []))}"
        )
        return 0

    if args.fast_claim:
        return _run_fast_claim_mode(config)

    log.info("Starting %s", config.get("app", {}).get("name", "Bounty Sniper"))
    log.info("Config: %s", config.get("_meta", {}).get("config_path"))

    state = StateStore.load(config.get("app", {}).get("state_path", "data/state.json"))
    started_at = utc_now_iso()

    # Handle Telegram commands (/status, /pause, /resume, /limit N) before acting.
    cmd_result = poll_commands(config, state)
    if cmd_result.get("processed"):
        log.info("Telegram commands processed: %s", cmd_result["processed"])

    raw_items = collect_all(config, market_only=args.market_only)
    merged = merge_opportunities(raw_items)

    # Competitor signal: count linked PRs on GitHub issues before scoring
    # (token-gated, bounded; silently skipped without GITHUB_TOKEN).
    if not args.market_only:
        try:
            enrich_linked_prs(merged, config)
        except Exception as e:
            log.exception("Link enrichment error: %s", e)

    ranked = rank_and_prepare(merged, config, state)
    if not args.market_only:
        apply_repo_meta(ranked, config, state)
        # Trap radar: honeypot-repo detection from real merge history (cached,
        # bounded GitHub search calls).
        try:
            health_result = apply_repo_health(ranked, config, state)
            if health_result.get("flagged") or health_result.get("trusted"):
                log.info(
                    "Repo health: checked=%s flagged=%s trusted=%s",
                    health_result.get("checked", 0),
                    health_result.get("flagged", 0),
                    health_result.get("trusted", 0),
                )
        except Exception as e:
            log.warning("Repo health pass error: %s", e)
        # Cross-lane arbitrage: same task on multiple boards -> boost best lane.
        try:
            arb_result = apply_arbitrage(ranked, config)
        except Exception as e:
            arb_result = {"groups": 0, "boosted": 0}
            log.warning("Arbitrage pass error: %s", e)
        ranked.sort(key=lambda x: (x.score, x.updated_at or "", x.created_at or ""), reverse=True)
    else:
        health_result = {"checked": 0, "flagged": 0, "trusted": 0}
        arb_result = {"groups": 0, "boosted": 0}

    # Mark seen + find new
    new_items: list[Opportunity] = []
    for op in ranked:
        is_new = state.mark_seen(op.to_dict())
        if is_new:
            new_items.append(op)

    min_notify = int(config.get("app", {}).get("min_score_notify", 75))
    notifiable = [op for op in new_items if op.score >= min_notify and op.recommended_action == "claim_now"]
    notifiable = [op for op in notifiable if not state.is_notified(op.id)]

    # Let the free AI model (NVIDIA NIM, fallback Kilo) complete the action pack
    # for the top new opportunities. Falls back silently to the rule-based pack.
    ai_result = enrich_opportunities(new_items, config)
    if ai_result.get("enabled"):
        log.info(
            "AI enrichment: attempted=%s enriched=%s",
            ai_result.get("attempted"),
            ai_result.get("enriched"),
        )

    # Fully automatic mode runs AFTER PR monitor / CI fix / follow-up below, so
    # open PRs get the AI time first (merge first).

    # Agent-marketplace lane: claim -> AI deliverable -> submit, then poll settlements.
    market_result: dict[str, Any] = {"enabled": False, "attempted": 0, "claimed": 0, "submitted": 0, "errors": []}
    settlement_result: dict[str, Any] = {"checked": 0, "accepted": 0, "paid": 0, "rejected": 0, "errors": []}
    if config.get("market", {}).get("enabled", True):
        try:
            market_result = MarketExecutor(config, state).run()
            if market_result.get("enabled"):
                log.info(
                    "Market lane: scanned=%s attempted=%s submitted=%s errors=%s",
                    market_result.get("scanned"),
                    market_result.get("attempted"),
                    market_result.get("submitted"),
                    len(market_result.get("errors", [])),
                )
            settlement_result = poll_market_settlements(config, state)
            if settlement_result.get("checked"):
                log.info(
                    "Market settlement: checked=%s accepted=%s paid=%s rejected=%s",
                    settlement_result.get("checked"),
                    settlement_result.get("accepted"),
                    settlement_result.get("paid"),
                    settlement_result.get("rejected"),
                )
        except Exception as e:
            market_result["errors"] = [*market_result.get("errors", []), str(e)]
            log.exception("Market lane error: %s", e)

    # Track submitted PRs: mark merged/closed, alert, request payout after merge.
    if args.market_only:
        pr_result: dict[str, Any] = {"checked": 0, "merged": 0, "closed": 0, "errors": []}
    else:
        pr_result = monitor_pending_prs(config, state)
    if pr_result.get("checked"):
        log.info(
            "PR monitor: checked=%s merged=%s closed=%s",
            pr_result.get("checked"),
            pr_result.get("merged"),
            pr_result.get("closed"),
        )

    # CI fix loop: watch the checks on our open PRs; when CI fails, ask the AI
    # for a minimal fix and push it to the same branch (capped per PR).
    ci_result: dict[str, Any] = {}
    if not args.market_only:
        try:
            from src.auto.ci_fix import run_ci_fix_loop

            ci_result = run_ci_fix_loop(config, state)
            if ci_result.get("checked"):
                log.info(
                    "CI fix loop: checked=%s fixed=%s waiting=%s green=%s errors=%s",
                    ci_result.get("checked"),
                    ci_result.get("fixed"),
                    ci_result.get("waiting"),
                    ci_result.get("green"),
                    len(ci_result.get("errors", [])),
                )
        except Exception as e:
            ci_result = {"errors": [str(e)]}
            log.warning("CI fix loop error: %s", e)

    # Post-PR follow-up: rebase conflicted PRs and apply maintainer change requests
    # (AI fix + local tests + pushed commit + reply on the PR).
    followup_result: dict[str, Any] = {}
    if not args.market_only:
        try:
            from src.auto.followup import run_pr_followup

            followup_result = run_pr_followup(config, state)
            if followup_result.get("rebased") or followup_result.get("fixes_pushed"):
                log.info(
                    "PR follow-up: rebased=%s fixes_pushed=%s errors=%s",
                    followup_result.get("rebased"),
                    followup_result.get("fixes_pushed"),
                    len(followup_result.get("errors", [])),
                )
        except Exception as e:
            followup_result = {"errors": [str(e)]}
            log.warning("PR follow-up error: %s", e)

    # Fully automatic mode: claim + implement + open PR for top new opportunities.
    if args.market_only:
        auto_result: dict[str, Any] = {"enabled": False, "attempted": 0, "claimed": 0, "submitted": 0, "errors": []}
    else:
        auto_result = run_automation(new_items, config, state)
    if auto_result.get("enabled"):
        log.info(
            "Auto mode: attempted=%s claimed=%s submitted=%s errors=%s",
            auto_result.get("attempted"),
            auto_result.get("claimed"),
            auto_result.get("submitted"),
            len(auto_result.get("errors", [])),
        )

    # Platform radar: watch the agentics market index for NEW paying platforms,
    # AI-draft collectors for them, alert once via Telegram.
    spawner_result: dict[str, Any] = {"enabled": False, "new_platforms": 0, "drafted": 0, "errors": []}
    if not args.market_only:
        try:
            from src.auto.spawn import run_platform_radar

            spawner_result = run_platform_radar(config, state)
            if spawner_result.get("new_platforms"):
                log.info(
                    "Platform radar: new=%s drafted=%s alerted=%s",
                    spawner_result.get("new_platforms"),
                    spawner_result.get("drafted"),
                    spawner_result.get("alerted"),
                )
        except Exception as e:
            spawner_result["errors"] = [str(e)]
            log.warning("Platform radar error: %s", e)

    # Items already claimed/submitted by auto mode need no Telegram alert.
    notifiable = [op for op in notifiable if op.status not in {"claimed", "submitted"}]

    # Check the payout wallet for new ETH/USDC deposits (alerts via Telegram on increase).
    payments_state = StateStore.load(config.get("app", {}).get("payments_state_path", "data/payments_state.json"))
    if args.market_only:
        payments_result = {
            "enabled": False,
            "checked": False,
            "new_payments": [],
            "confirmed_payments": [],
            "errors": [],
        }
    else:
        payments_result = check_payments(config, payments_state)
        if payments_result.get("new_payments"):
            for msg in payments_result["new_payments"]:
                log.info(msg)
        if payments_result.get("errors") and payments_result.get("enabled"):
            log.debug("Payment check notes: %s", payments_result["errors"])

    # Daily Telegram report (once per day after the configured hour).
    daily_result = {"sent": False}
    monthly_result = {"sent": False}
    if not args.market_only:
        daily_result = maybe_send_daily_report(config, state, payments_state)
        if daily_result.get("sent"):
            log.info("Daily report sent")
        monthly_result = maybe_send_monthly_report(config, state, payments_state)
        if monthly_result.get("sent"):
            log.info("Monthly report sent")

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
        "ai_enabled": ai_result.get("enabled", False),
        "ai_enriched": ai_result.get("enriched", 0),
        "ai_errors": ai_result.get("errors", []),
        "auto_enabled": auto_result.get("enabled", False),
        "auto_claimed": auto_result.get("claimed", 0),
        "auto_submitted": auto_result.get("submitted", 0),
        "auto_errors": auto_result.get("errors", []),
        "market_enabled": market_result.get("enabled", False),
        "market_scanned": market_result.get("scanned", 0),
        "market_submitted": market_result.get("submitted", 0),
        "market_errors": market_result.get("errors", []),
        "market_paid": settlement_result.get("paid", 0),
        "market_accepted": settlement_result.get("accepted", 0),
        "payments_checked": payments_result.get("checked", False),
        "new_payments": payments_result.get("new_payments", []),
        "confirmed_payments": payments_result.get("confirmed_payments", []),
        "prs_checked": pr_result.get("checked", 0),
        "prs_merged": pr_result.get("merged", 0),
        "prs_closed": pr_result.get("closed", 0),
        "ci_fixed": ci_result.get("fixed", 0),
        "ci_fix_errors": ci_result.get("errors", []),
        "prs_rebased": followup_result.get("rebased", 0),
        "followup_fixes": followup_result.get("fixes_pushed", 0),
        "followup_errors": followup_result.get("errors", []),
        "repo_health_flagged": health_result.get("flagged", 0),
        "arbitrage_groups": arb_result.get("groups", 0),
        "arbitrage_boosted": arb_result.get("boosted", 0),
        "new_platforms": spawner_result.get("new_platforms", 0),
        "spawner_drafts": spawner_result.get("drafted", 0),
    }
    try:
        alerts_result = maybe_alert_anomalies(config, state, summary)
        if alerts_result.get("sent"):
            log.info("Watchdog alerts sent: %s", alerts_result.get("sent"))
    except Exception as e:
        log.warning("Watchdog alert error: %s", e)
    state.record_run(summary)
    state.prune_seen()
    if not dry_run:
        state.save()
        if payments_result.get("enabled") and not args.market_only:
            payments_state.save()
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

    notifiable_ids = {o.id for o in notifiable}
    for idx, op in enumerate(show, start=1):
        badge = "*" if op.id in notifiable_ids else " "
        print(f"{badge} {idx:>2}. [{op.score:>3}] {op.bounty_label} | {op.title}")
        print(f"      {op.repo} | {op.source} | {op.recommended_action}")
        print(f"      {op.url}")
        if op.ai_summary:
            print(f"      ai: {op.ai_summary}")
        if op.why_now:
            print(f"      why: {op.why_now[0]}")
        if op.implementation_notes:
            print(f"      impl: {op.implementation_notes}")
        if op.risks:
            print(f"      risk: {op.risks[0]}")
    print("")
    print("* = would notify now")
    print("")


if __name__ == "__main__":
    raise SystemExit(main())
