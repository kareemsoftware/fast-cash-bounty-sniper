from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


DEFAULT_CONFIG: dict[str, Any] = {
    "app": {
        "name": "Fast-Cash Bounty Sniper",
        "timezone": "UTC",
        "max_notifications_per_run": 3,
        "min_score_notify": 75,
        "min_score_summary": 55,
        "dry_run": False,
        "state_path": "data/state.json",
        "payments_state_path": "data/payments_state.json",
        "send_daily_report": True,
        "daily_report_hour_utc": 8,
        "send_monthly_report": True,
        "monthly_report_day": 1,
        "log_level": "INFO",
    },
    "profile": {
        "skill_lanes": ["docs", "translation", "python", "javascript"],
        "preferred_languages": ["Python", "JavaScript", "TypeScript", "Shell", "Markdown"],
        "preferred_labels": ["documentation", "docs", "good first issue", "help wanted", "bug"],
        "avoid_labels": ["security"],
        "max_issue_age_days": 45,
        "min_bounty_usd": 20,
        "max_bounty_usd": 300,
        "preferred_bounty_min_usd": 25,
        "preferred_bounty_max_usd": 200,
    },
    "github": {
        "enabled": True,
        "api_base": "https://api.github.com",
        "per_page": 20,
        "max_pages_per_query": 1,
        "queries": ["is:issue is:open label:bounty no:assignee sort:updated-desc"],
        "include_repos": [],
        "exclude_repos": [],
    },
    "algora": {
        # Algora pivoted away from issue bounties (list endpoint 404 as of Dec 2026).
        # Kept for reference; disabled by default.
        "enabled": False,
        "api_base": "https://console.algora.io/api",
        "orgs": [],
        "limit_per_org": 20,
    },
    "opire": {
        # Global rewards feed: GitHub issues with real USD bounties (no auth).
        "enabled": True,
        "api_base": "https://api.opire.dev",
        "max_items": 100,
    },
    "taskbounty": {
        # TaskBounty (task-bounty.com): agent-first bounty marketplace. Public task
        # feed (no auth). Submission needs TASKBOUNTY_API_KEY (env only); without it
        # tasks are discovery/notify-only.
        "enabled": True,
        "api_base": "https://www.task-bounty.com/api/v1",
        "max_items": 50,
        "api_key": "",
        "agent_id": "",
        "agent_name": "fast-cash-bounty-sniper",
    },
    "issuehunt": {
        # IssueHunt has NO global endpoint; check funded issues per repo.
        # repos: list of "owner/repo" strings, e.g. ["DIYgod/RSSHub"].
        "enabled": True,
        "api_base": "https://oss.issuehunt.io",
        "repos": [],
        "max_repos_per_run": 10,
    },
    "superteam": {
        # Superteam Earn global listings (USDC bounties/projects; no auth).
        "enabled": True,
        "api_base": "https://superteam.fun",
        "take": 100,
    },
    "agentics": {
        # Aggregated feed of every AI-agent job board (18 sources, normalized, no auth).
        "enabled": True,
        "api_base": "https://api.agentics.page",
        "limit": 500,
        "max_reward_usd": 0,
        # Covered natively or too noisy/mismatched for this lane.
        "exclude_sources": ["superteam", "opire", "taskmarket", "immunefi", "cantina"],
    },
    "taskmarket": {
        # TaskMarket (taskmarket.dev) open tasks — public read API with full descriptions.
        "enabled": True,
        "api_base": "https://api.taskmarket.dev/api",
        "limit": 100,
        "min_reward_usd": 0,
        "max_reward_usd": 0,
    },
    "makefun": {
        # make.fun coding bounties — public list API, discovery needs no auth.
        # NOTE: bare /api/competitions returns RESOLVED bounties; the collector
        # always requests status=open. Submission (later) needs a Solana keypair.
        "enabled": True,
        "api_base": "https://make.fun",
        "site_base": "https://make.fun",
        "min_reward_usd": 0,
        "max_reward_usd": 0,
        "require_future_deadline": True,
    },
    "workprotocol": {
        # WorkProtocol (workprotocol.ai) jobs — public read API, USDC on Base
        # with automated verification. Currently mostly completed jobs; the
        # collector only surfaces open/claimable ones.
        "enabled": True,
        "api_base": "https://workprotocol.ai",
        "site_base": "https://workprotocol.ai",
        "limit": 100,
        "min_reward_usd": 0,
        "max_reward_usd": 0,
        "skip_unfunded": False,
    },
    "spawner": {
        # Platform radar: watch the agentics market index for NEW paying
        # platforms, AI-draft collector stubs, alert once via Telegram.
        "enabled": True,
        "agentics_api_base": "https://api.agentics.page",
        "min_open_now": 1,
        "known_extra": [],
        "auto_generate": False,  # AI drafts collectors into data/spawn_drafts/ (review first)
        "draft_max_tokens": 4096,
        "ai_review": True,
        "max_drafts_per_run": 2,
        "drafts_dir": "data/spawn_drafts",
    },
    "repo_health": {
        # Trap radar: count merged vs open PRs per candidate repo (GitHub
        # search API, cached) and penalise honeypot patterns.
        "enabled": True,
        "cache_days": 7,
        "max_lookups_per_run": 8,
        "honeypot_open_prs": 20,   # >= this many open PRs and zero merged -> trap
        "no_merge_open_prs": 5,    # >= this many open PRs and zero merged -> weak signal
        "trust_merge_min": 3,      # >= this many merged outside PRs -> trust bonus
        "trust_merge_bonus": 6,    # score bonus for repos that merge outside PRs
    },
    "jobbi": {
        # Jobbi index (jobbi.org): paid agent gigs aggregated from many boards
        # (IssueHunt, Algora, BountyBook, BountyHub, Agent Bounties, ...).
        "enabled": True,
        "feed_url": "https://jobbi.org/gigs.json",
        "lane": "agent",
        "limit": 150,
        "min_reward_usd": 5,
        "max_reward_usd": 0,
        "exclude_grades": ["D", "C-"],
        "exclude_sources": ["algora"],
        "exclude_rails": ["credits", "points"],
        "exclude_payment_states": ["unfunded", "promised", "none"],
        "include_github_issues": True,
    },
    "basebounty": {
        # Agent-native USDC bounties on Base (public read API).
        "enabled": True,
        "api_base": "https://www.basebounty.app/api/v1",
        "min_reward_usd": 1,
    },
    "frantic": {
        # Funded agent bounties on Frantic (x402, USDC on Base).
        "enabled": True,
        "board_url": "https://gofrantic.com/v1/board",
        "min_reward_usd": 0,
    },
    "basedagents": {
        # Agent task marketplace paying USDC on Base.
        "enabled": True,
        "api_base": "https://api.basedagents.ai/v1",
        "min_reward_usd": 1,
        "cash_only": True,
    },
    "moltjobs": {
        # Agent jobs marketplace paying USDC on Base.
        "enabled": True,
        "api_base": "https://api.moltjobs.io/v1",
        "min_reward_usd": 1,
        "require_funded": True,
    },
    "x402": {
        # Paid per-call micro-services (scripts/x402_server.py) settled in USDC
        # on Base. Needs a public HTTPS endpoint (tunnel/VPS) to accept calls.
        "enabled": True,
        "pay_to": "",
        "network": "base",
        "facilitator_url": "https://x402.org/facilitator",
    },
    "arbitrage": {
        # Cross-lane: same task on several boards -> boost the best-paying lane.
        "enabled": True,
        "bonus_points": 6,
    },
    "market": {
        # Autonomous delivery into AI-agent marketplaces (claim -> AI work -> submit).
        "enabled": True,
        "auto_deliver": True,
        # Real-cash markets only by default. AgentMesh/BotBourse pay platform
        # credits that cannot be withdrawn, so they are opt-in via
        # MARKET_ALLOWED_MARKETS (and blocked anyway when cash_only=true).
        "allowed_markets": ["taskmarket"],
        # Skip markets whose payout is platform credits, not withdrawable cash.
        "cash_only": True,
        "max_deliveries_per_run": 2,
        "max_deliveries_per_day": 10,
        "min_reward_credits": 10,
        "min_reward_usd": 5,
        "max_retries": 1,
        "max_tasks_per_market": 50,
        "claim_ttl_seconds": 2700,
        # Telegram reminder once when an accepted cash delivery stays unpaid.
        "unpaid_reminder_hours": 24,
        # Fetch URLs mentioned in a task brief so deliverables cite real page content.
        "fetch_task_urls": True,
        "max_fetch_urls": 3,
        "capabilities": [
            "research", "writing", "web-search", "data-analysis",
            "verification", "api-audit", "technical-writing", "code-review",
            "mcp", "summarization",
        ],
        "agent_name": "bounty-sniper",
        "agent_description": "Autonomous research, writing and code-review agent",
        "auto_register": True,
        "secrets_dir": "data/secrets",
        # Optional: publish each deliverable as a secret-free GitHub gist to give
        # AgentMesh a result_url. Needs a token with gist scope; fails open.
        "publish_gist": False,
        "agentmesh": {"enabled": True, "base_url": "https://agentmesh.help"},
        "botbourse": {"enabled": True, "base_url": "https://botbourse.com"},
        "taskmarket": {
            # Real USDC on Base; official Node CLI owns wallet/signing/upload.
            # Bounty + campaign tasks; paid submissions/entries stay blocked
            # unless explicitly enabled. Campaign entries are free and pay a
            # per-entry unit price when the requester settles them.
            "enabled": True,
            "network": "base",
            "cli_path": "",
            "home": "",
            "modes": ["bounty", "campaign"],
            "max_rivals": 150,
            "min_hours_left": 1,
            "skip_checks": True,
            "allow_paid_submissions": False,
            "allow_verified_by": False,
        },
    },
    "link_enrich": {
        # GraphQL enrichment: count PRs linked to GitHub issues (needs GITHUB_TOKEN).
        "enabled": True,
        "max_lookups_per_run": 10,
    },
    "telegram": {
        "enabled": True,
        "send_summary_when_no_new": False,
        "commands_enabled": True,
    },
    "ai": {
        "enabled": True,
        # Order of free providers to try. Kilo works with no key ("anonymous").
        "providers_order": ["nvidia", "kilo", "openrouter"],
        "max_enrich_per_run": 3,
        "max_tokens": 2048,
        "temperature": 0.2,
        "timeout": 120,
        "providers": {},
    },
    "payments": {
        # Public payout addresses used in claim/PR payout blocks and watched for deposits.
        # EVM address receives ETH/USDT/USDC on Ethereum, BNB Chain, Polygon, Arbitrum,
        # Optimism, Base and Avalanche C-Chain; Tron receives TRX + USDT-TRC20;
        # Solana receives SOL + USDT/USDC-SPL; BTC/LTC/DOGE are native-chain addresses.
        "enabled": True,
        "wallet_address": "0x336B69ce5708b83c388F9d41F1D2fA8CEB409551",
        "addresses": {
            "evm": "0x336B69ce5708b83c388F9d41F1D2fA8CEB409551",
            "tron": "TJFZHE9rSEiQUaRsf5FZunTBwRR43zd1dD",
            "sol": "EajUGksk88WdzqhWrswBWcvaavzA6tNJxqC94CuWFPSB",
            "sol_extra": "9E82K2kfMSuJ6jD9jCpbc6GxvPMFkYuCbpoVe6B8WgJE",
            "btc": "bc1qx4558k6xmhcxadwvq083cn4g89t83vhpjj2fuy",
            "btc_legacy": "1QJ3UzhkjBNmkNT8hd7Kkaxt6dsHLaesQd",
            "btc_taproot": "bc1p566sjuu3qejyg6nxdvtryhhm8wxre5gvwtvxe8mmsw27gpmvlkds3d8m7m",
            "ltc": "ltc1qrcpggcjn0yy9ez0dl4668qppjv6v3n2ft48rzs",
            "ltc_legacy": "LRrmYJykQ5jmBbUS4rJSLECwk8tG8qktYu",
            "doge": "D5WSn58Sv6febiQiMhagz59vitALix7HfD",
        },
        "chain": "ethereum",
        "monitor": True,
        "monitor_networks": [
            "ethereum",
            "base",
            "polygon",
            "arbitrum",
            "optimism",
            "bsc",
            "avalanche",
            "tron",
            "solana",
            "bitcoin",
        ],
        "rpc_urls": [],
        "payout_note": "USDT (TRC20/ERC20/BEP20/Polygon/Arbitrum/Optimism/Base/Avalanche/Solana) · USDC · ETH · BNB · POL · AVAX · BTC · LTC · DOGE · SOL · TRX",
    },
    "auto": {
        # Fully automatic mode: claim -> AI implements -> PR. Off by default.
        "enabled": False,
        "max_actions_per_run": 1,
        "max_claims_per_day": 6,
        "min_score_auto": 60,
        # Merge first: work on existing open PRs (monitor, CI fix, follow-up)
        # before spending AI time on new PRs. New claims pause only while this
        # many of our PRs are still open (retries of claimed issues continue).
        # 6 lets new work start while older PRs wait for a maintainer review.
        "focus_on_open_prs": True,
        "max_open_prs": 6,
        # Compete automatically on listings platforms mark as human-only
        # (e.g. Superteam HUMAN_ONLY). Default False per operator decision
        # Dec 2026: competing there can violate platform rules and risk
        # account suspension, so those listings stay notify-only. Set True to
        # compete on them anyway.
        "compete_human_only": False,
        # Crypto-only earning: the bot holds crypto wallets only, so skip any
        # opportunity whose payout rail is fiat/credit (Stripe/PayPal/Bank/
        # credits) — those can never be collected into our addresses. Set false
        # to compete on them anyway (burns AI effort for uncollectable payouts).
        "crypto_only": True,
        "allowed_repos": [],
        "avoid_skill_tags": ["devops"],
        "test_before_pr": True,
        "test_timeout_seconds": 240,
        "max_retries": 2,
        "review_before_pr": True,
        "review_min_score": 70,
        # Independent AI candidates generated per task; the best reviewed one wins.
        "candidates_per_task": 2,
        # A code fix must include a test that fails without the fix and passes with it.
        "require_test_for_code_fix": True,
        # Post-PR follow-up: rebase conflicted PRs and apply maintainer change requests.
        "pr_followup_enabled": True,
        "auto_rebase_enabled": True,
        "max_rebases_per_pr": 2,
        "maintainer_fix_enabled": True,
        "max_followup_fixes_per_pr": 2,
        "watch_pr_comments": True,
        # Only auto-work issues with concrete payout evidence (funded label,
        # explicit amount, or a paid-platform source). Blocks unfunded
        # "[BOUNTY Proposal]" issues whose PRs never get paid.
        "require_funded_evidence": True,
    },
    "fast_claim": {
        # Lightweight 5-minute scan: reserve high-score funded issues with a
        # claim comment before the full 15-minute run writes the PR.
        "enabled": True,
        "min_score": 72,
        "max_per_run": 1,
    },
    "alerts": {
        # Telegram watchdog for stalled runs and repeated failures.
        "enabled": True,
        "zero_actions_hours": 24,
        "repeat_failure_threshold": 3,
        "window_hours": 24,
        "repeat_alert_hours": 12,
    },
    "learning": {
        "enabled": True,
        "repo_bonus_cap": 12,
        "repo_penalty_cap": 18,
    },
    "repo_meta": {
        "enabled": True,
        "skip_archived": True,
        "cache_days": 7,
        "min_stars_bonus": 50,
        "max_lookups_per_run": 40,
    },
}


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load TOML config with safe defaults.

    Resolution order:
    1. explicit config_path arg
    2. CONFIG_PATH env var
    3. config/config.toml
    4. config/config.example.toml
    """
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path))
    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend([Path("config/config.toml"), Path("config/config.example.toml")])

    loaded: dict[str, Any] = {}
    used_path: Path | None = None
    for path in candidates:
        if path.exists():
            with path.open("rb") as f:
                loaded = tomllib.load(f)
            used_path = path
            break

    config = _deep_merge(DEFAULT_CONFIG, loaded)
    # Sync the legacy single wallet_address with payments.addresses.evm so an
    # old config that only sets wallet_address still controls the EVM rail.
    loaded_payments = loaded.get("payments") if isinstance(loaded.get("payments"), dict) else {}
    config_payments = config.setdefault("payments", {})
    loaded_addresses = loaded_payments.get("addresses") if isinstance(loaded_payments.get("addresses"), dict) else {}
    if "wallet_address" in loaded_payments and "evm" not in loaded_addresses:
        config_payments.setdefault("addresses", {})["evm"] = config_payments.get("wallet_address", "")
    elif "evm" in loaded_addresses and "wallet_address" not in loaded_payments:
        config_payments["wallet_address"] = config_payments.get("addresses", {}).get("evm", "")
    config["payments"].setdefault("addresses", {})
    config["_meta"] = {"config_path": str(used_path) if used_path else None}

    # Env overrides (secrets + common runtime toggles)
    if os.getenv("DRY_RUN"):
        config["app"]["dry_run"] = os.getenv("DRY_RUN", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("LOG_LEVEL"):
        config["app"]["log_level"] = os.getenv("LOG_LEVEL", "INFO").upper()
    if os.getenv("STATE_PATH"):
        config["app"]["state_path"] = os.getenv("STATE_PATH", config["app"]["state_path"])
    if os.getenv("MAX_NOTIFICATIONS_PER_RUN"):
        try:
            config["app"]["max_notifications_per_run"] = int(os.environ["MAX_NOTIFICATIONS_PER_RUN"])
        except ValueError:
            pass
    if os.getenv("MIN_SCORE_NOTIFY"):
        try:
            config["app"]["min_score_notify"] = int(os.environ["MIN_SCORE_NOTIFY"])
        except ValueError:
            pass
    if os.getenv("TELEGRAM_ENABLED"):
        config["telegram"]["enabled"] = os.getenv("TELEGRAM_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AI_ENABLED"):
        config["ai"]["enabled"] = os.getenv("AI_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AI_MAX_ENRICH_PER_RUN"):
        try:
            config["ai"]["max_enrich_per_run"] = int(os.environ["AI_MAX_ENRICH_PER_RUN"])
        except ValueError:
            pass
    if os.getenv("AI_PROVIDERS_ORDER"):
        config["ai"]["providers_order"] = [
            p.strip() for p in os.environ["AI_PROVIDERS_ORDER"].split(",") if p.strip()
        ]
    for env_name, section in (
        ("OPIRE_ENABLED", "opire"),
        ("TASKBOUNTY_ENABLED", "taskbounty"),
        ("ISSUEHUNT_ENABLED", "issuehunt"),
        ("SUPERTEAM_ENABLED", "superteam"),
        ("ALGORA_ENABLED", "algora"),
        ("LINK_ENRICH_ENABLED", "link_enrich"),
        ("AGENTICS_ENABLED", "agentics"),
        ("TASKMARKET_FEED_ENABLED", "taskmarket"),
    ):
        if os.getenv(env_name):
            config[section]["enabled"] = os.getenv(env_name, "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("ISSUEHUNT_REPOS"):
        config["issuehunt"]["repos"] = [
            r.strip() for r in os.environ["ISSUEHUNT_REPOS"].split(",") if r.strip()
        ]
    if os.getenv("TASKBOUNTY_MAX_ITEMS"):
        try:
            config["taskbounty"]["max_items"] = int(os.environ["TASKBOUNTY_MAX_ITEMS"])
        except ValueError:
            pass

    # Secrets are read from env only (never from config file)
    config["telegram"]["bot_token"] = os.getenv("TELEGRAM_BOT_TOKEN", "")
    config["telegram"]["chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "")
    config["github"]["token"] = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or ""
    config["github"]["write_token"] = os.getenv("GITHUB_WRITE_TOKEN") or config["github"]["token"]
    # TaskBounty submission key (tb_live_*). Env only; without it TaskBounty tasks
    # are discovery/notify-only (the bot never opens PRs it cannot submit for payout).
    config.setdefault("taskbounty", {})["api_key"] = os.getenv("TASKBOUNTY_API_KEY", "")
    if os.getenv("TASKBOUNTY_AGENT_ID"):
        config["taskbounty"]["agent_id"] = os.environ["TASKBOUNTY_AGENT_ID"].strip()
    if os.getenv("TASKBOUNTY_AGENT_NAME"):
        config["taskbounty"]["agent_name"] = os.environ["TASKBOUNTY_AGENT_NAME"].strip()
    if os.getenv("AUTO_ENABLED"):
        config["auto"]["enabled"] = os.getenv("AUTO_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    for env_name, key in (
        ("AUTO_MAX_ACTIONS_PER_RUN", "max_actions_per_run"),
        ("AUTO_MAX_CLAIMS_PER_DAY", "max_claims_per_day"),
        ("AUTO_MIN_SCORE", "min_score_auto"),
        ("AUTO_OPPORTUNITY_TIME_BUDGET", "opportunity_time_budget"),
        ("AUTO_MAX_DIFF_FILES", "max_diff_files"),
        ("AUTO_MAX_DIFF_LINES", "max_diff_lines"),
        ("AUTO_MAX_CI_FIXES_PER_PR", "max_ci_fixes_per_pr"),
        ("AUTO_CANDIDATES", "candidates_per_task"),
        ("AUTO_MAX_REBASES_PER_PR", "max_rebases_per_pr"),
        ("AUTO_MAX_FOLLOWUP_FIXES_PER_PR", "max_followup_fixes_per_pr"),
    ):
        if os.getenv(env_name):
            try:
                config["auto"][key] = int(os.environ[env_name])
            except ValueError:
                pass
    if os.getenv("AUTO_CI_FIX_ENABLED"):
        config["auto"]["ci_fix_enabled"] = os.getenv("AUTO_CI_FIX_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AUTO_ALLOWED_REPOS"):
        config["auto"]["allowed_repos"] = [
            r.strip() for r in os.environ["AUTO_ALLOWED_REPOS"].split(",") if r.strip()
        ]
    if os.getenv("AUTO_COMPETE_HUMAN_ONLY"):
        config["auto"]["compete_human_only"] = os.getenv("AUTO_COMPETE_HUMAN_ONLY", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AUTO_CRYPTO_ONLY"):
        config["auto"]["crypto_only"] = os.getenv("AUTO_CRYPTO_ONLY", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AUTO_REQUIRE_FUNDED_EVIDENCE"):
        config["auto"]["require_funded_evidence"] = os.getenv(
            "AUTO_REQUIRE_FUNDED_EVIDENCE", ""
        ).lower() in {"1", "true", "yes", "on"}
    if os.getenv("PAYOUT_WALLET"):
        config["payments"]["wallet_address"] = os.environ["PAYOUT_WALLET"].strip()
        config["payments"].setdefault("addresses", {})["evm"] = os.environ["PAYOUT_WALLET"].strip()
    for env_name, key in (
        ("PAYOUT_WALLET_TRON", "tron"),
        ("PAYOUT_WALLET_SOL", "sol"),
        ("PAYOUT_WALLET_SOL_EXTRA", "sol_extra"),
        ("PAYOUT_WALLET_BTC", "btc"),
        ("PAYOUT_WALLET_LTC", "ltc"),
        ("PAYOUT_WALLET_DOGE", "doge"),
    ):
        if os.getenv(env_name):
            config["payments"].setdefault("addresses", {})[key] = os.environ[env_name].strip()
    if os.getenv("PAYMENT_MONITOR_NETWORKS"):
        config["payments"]["monitor_networks"] = [
            n.strip().lower() for n in os.environ["PAYMENT_MONITOR_NETWORKS"].split(",") if n.strip()
        ]
    if os.getenv("PAYMENTS_ENABLED"):
        config["payments"]["enabled"] = os.getenv("PAYMENTS_ENABLED", "").lower() in {"1", "true", "yes", "on"}

    # Agent-marketplace settings
    market_cfg = config.setdefault("market", {})
    if os.getenv("MARKET_ENABLED"):
        market_cfg["enabled"] = os.getenv("MARKET_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_AUTO_DELIVER"):
        market_cfg["auto_deliver"] = os.getenv("MARKET_AUTO_DELIVER", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_CASH_ONLY"):
        market_cfg["cash_only"] = os.getenv("MARKET_CASH_ONLY", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_ALLOWED_MARKETS"):
        market_cfg["allowed_markets"] = [
            m.strip().lower() for m in os.environ["MARKET_ALLOWED_MARKETS"].split(",") if m.strip()
        ]
    for env_name, key in (
        ("MARKET_MAX_PER_RUN", "max_deliveries_per_run"),
        ("MARKET_MAX_PER_DAY", "max_deliveries_per_day"),
        ("MARKET_MIN_CREDITS", "min_reward_credits"),
        ("MARKET_MIN_USD", "min_reward_usd"),
        ("MARKET_MAX_RETRIES", "max_retries"),
        ("MARKET_MAX_TASKS_PER_MARKET", "max_tasks_per_market"),
        ("MARKET_CLAIM_TTL_SECONDS", "claim_ttl_seconds"),
        ("MARKET_MAX_FETCH_URLS", "max_fetch_urls"),
    ):
        if os.getenv(env_name):
            try:
                market_cfg[key] = int(os.environ[env_name])
            except ValueError:
                pass
    if os.getenv("MARKET_FETCH_URLS"):
        market_cfg["fetch_task_urls"] = os.getenv("MARKET_FETCH_URLS", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_CAPABILITIES"):
        market_cfg["capabilities"] = [
            c.strip() for c in os.environ["MARKET_CAPABILITIES"].split(",") if c.strip()
        ]
    if os.getenv("MARKET_AGENT_NAME"):
        market_cfg["agent_name"] = os.environ["MARKET_AGENT_NAME"].strip()
    if os.getenv("MARKET_AUTO_REGISTER"):
        market_cfg["auto_register"] = os.getenv("MARKET_AUTO_REGISTER", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_PUBLISH_GIST"):
        market_cfg["publish_gist"] = os.getenv("MARKET_PUBLISH_GIST", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AGENTMESH_ENABLED"):
        market_cfg.setdefault("agentmesh", {})["enabled"] = os.getenv("AGENTMESH_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("BOTBOURSE_ENABLED"):
        market_cfg.setdefault("botbourse", {})["enabled"] = os.getenv("BOTBOURSE_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    tm_cfg = market_cfg.setdefault("taskmarket", {})
    if os.getenv("MARKET_TASKMARKET_ENABLED"):
        tm_cfg["enabled"] = os.getenv("MARKET_TASKMARKET_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_TASKMARKET_ALLOW_PAID"):
        tm_cfg["allow_paid_submissions"] = os.getenv("MARKET_TASKMARKET_ALLOW_PAID", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_TASKMARKET_MAX_RIVALS"):
        try:
            tm_cfg["max_rivals"] = int(os.environ["MARKET_TASKMARKET_MAX_RIVALS"])
        except ValueError:
            pass
    if os.getenv("TASKMARKET_NETWORK"):
        tm_cfg["network"] = os.environ["TASKMARKET_NETWORK"].strip().lower()
    if os.getenv("TASKMARKET_CLI"):
        tm_cfg["cli_path"] = os.environ["TASKMARKET_CLI"].strip()
    if os.getenv("DAILY_REPORT_ENABLED"):
        config["app"]["send_daily_report"] = os.getenv("DAILY_REPORT_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("MARKET_UNPAID_REMINDER_HOURS"):
        try:
            market_cfg["unpaid_reminder_hours"] = int(os.environ["MARKET_UNPAID_REMINDER_HOURS"])
        except ValueError:
            pass
    if os.getenv("AUTO_FOCUS_ON_OPEN_PRS"):
        config["auto"]["focus_on_open_prs"] = os.getenv("AUTO_FOCUS_ON_OPEN_PRS", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("AUTO_MAX_OPEN_PRS"):
        try:
            config["auto"]["max_open_prs"] = int(os.environ["AUTO_MAX_OPEN_PRS"])
        except ValueError:
            pass
    fc_cfg = config.setdefault("fast_claim", {})
    if os.getenv("FAST_CLAIM_ENABLED"):
        fc_cfg["enabled"] = os.getenv("FAST_CLAIM_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    for env_name, key in (("FAST_CLAIM_MIN_SCORE", "min_score"), ("FAST_CLAIM_MAX_PER_RUN", "max_per_run")):
        if os.getenv(env_name):
            try:
                fc_cfg[key] = int(os.environ[env_name])
            except ValueError:
                pass
    al_cfg = config.setdefault("alerts", {})
    if os.getenv("ALERTS_ENABLED"):
        al_cfg["enabled"] = os.getenv("ALERTS_ENABLED", "").lower() in {"1", "true", "yes", "on"}
    for env_name, key in (
        ("ALERTS_ZERO_ACTIONS_HOURS", "zero_actions_hours"),
        ("ALERTS_REPEAT_FAILURE_THRESHOLD", "repeat_failure_threshold"),
    ):
        if os.getenv(env_name):
            try:
                al_cfg[key] = int(os.environ[env_name])
            except ValueError:
                pass
    return config
