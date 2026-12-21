# Fast-Cash Bounty Sniper

A zero-cost automation agent that scans public bounty sources, ranks opportunities by **speed-to-cash**, and sends you actionable alerts (Telegram) with a ready-to-execute plan.

Built for a practical constraint: **no budget, limited time, and a need to land the first paid win fast**.

## What It Does

- Collects open bounty opportunities from:
  - **GitHub Issues Search** (primary, documented API) — `label:bounty`, `good first issue`, docs/bug variants
  - **Algora** org bounties (optional, best-effort adapter)
- Normalizes and deduplicates opportunities
- Scores each opportunity using a crisis-focused model:
  - cash size (sweet spot)
  - solvability (small scope)
  - skill fit
  - maintainer activity / trust
  - competition and risk penalties
- Generates an **Action Pack** for top opportunities:
  - why this is worth taking now
  - risks to check
  - 30–90 minute execution plan
  - ready-to-paste claim message draft
- Sends top alerts to Telegram
- Persists state (`data/state.json`) to avoid duplicate notifications

## Why This Strategy (Crisis Mode)

In a 7-day, no-capital scenario, the highest-probability path is not passive income. It is:
1. find a small paid task with clear scope,
2. claim fast,
3. ship a clean PR,
4. get merged/paid.

This project automates steps (1) and part of (2) so you spend your time on delivery.

## Architecture

```text
GitHub Actions (cron) 
  -> Collectors (GitHub Search + optional Algora)
  -> Normalizer + Deduper
  -> Scoring Engine
  -> Action Pack Generator
  -> Telegram Notifier
  -> state.json (dedupe memory)
```

## Project Structure

```text
.
├── .github/workflows/sniper.yml   # Scheduled automation (every 30 min)
├── config/
│   └── config.example.toml        # Main configuration (copy to config.toml)
├── data/
│   └── .gitkeep                   # Runtime state folder (state.json is created at runtime)
├── scripts/
│   └── run_local.sh               # Local run helper
├── src/
│   ├── collectors/                # GitHub + optional Algora source adapters
│   ├── core/                      # Config, scoring, action-pack, HTTP utils
│   ├── notify/                    # Telegram notifier
│   ├── storage/                   # JSON state store
│   └── main.py                    # Orchestrator entrypoint
├── tests/
│   └── test_scoring.py            # Smoke tests for scoring/action-pack
├── .env.example
├── LICENSE
├── requirements.txt
└── README.md
```

## Quick Start (Local)

### 1) Requirements
- Python **3.11+** (uses `tomllib` from stdlib)
- No external pip dependencies

### 2) Configure
Copy the example config:

```bash
cp config/config.example.toml config/config.toml
```

Edit `config/config.toml` to match your skills (lanes), target orgs, and queries.

### 3) Set environment variables (optional but recommended)

```bash
export GITHUB_TOKEN="ghp_xxx"            # improves GitHub API rate limits
export TELEGRAM_BOT_TOKEN="123456:ABC..." # optional for local alerts
export TELEGRAM_CHAT_ID="123456789"       # optional for local alerts
```

> Never commit tokens. Use env vars or GitHub Actions secrets.

### 4) Run

```bash
python -m src.main --config config/config.toml --dry-run
```

Remove `--dry-run` to send Telegram alerts.

## GitHub Actions Setup (Free)

The workflow runs every 30 minutes and can also be triggered manually.

### Required repository secrets
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

### Built-in secret
- `GITHUB_TOKEN` is provided automatically by GitHub Actions (used for GitHub API search).

### Enable
1. Push this repo to GitHub (public recommended for free Actions usage).
2. Add the two Telegram secrets in: **Settings → Secrets and variables → Actions**.
3. Open **Actions** tab and enable workflows.
4. Run manually once via **Workflow dispatch** to verify.

The workflow commits `data/state.json` back to the repo to keep dedupe memory across runs.

## Telegram Setup (2 minutes)

1. Open Telegram and chat with **@BotFather**
2. Create a bot (`/newbot`) and copy the bot token
3. Get your chat ID (message your bot, then use `getUpdates` or a chat-id bot)
4. Add both values as env vars / GitHub secrets

## Configuration Guide

Key settings in `config/config.example.toml`:

- `[profile]`
  - `skill_lanes`: what you can actually solve fast (`docs`, `translation`, `python`, `javascript`, ...)
  - `min_bounty_usd` / `max_bounty_usd`: filter noise
  - `preferred_bounty_min_usd` / `preferred_bounty_max_usd`: sweet spot for speed
- `[github]`
  - `queries`: GitHub search queries (keep small to respect rate limits)
- `[algora]`
  - optional/best-effort; GitHub Search is the primary source
  - `orgs`: org slugs to monitor (enable only if you have confirmed slugs)
- `[app]`
  - `min_score_notify`: alert threshold
  - `max_notifications_per_run`: avoid spam

## Scoring Model (MVP)

Total score = `CashSpeed + Solvability + SkillFit + MaintainerTrust - CompetitionPenalty - RiskPenalty`

The system prioritizes:
- small, clear scope (docs/typo/test/small bug)
- fresh/active issues
- no assignee / no linked PR
- bounty sizes that are realistic to win quickly

It de-prioritizes:
- stale issues
- vague/complex/security-heavy tasks
- already-claimed or already-in-PR opportunities

## 7-Day Crisis Playbook

- **Day 0:** setup repo + Telegram + dry run
- **Day 1:** claim first good-fit issue and open smallest possible PR
- **Day 2-3:** submit 2-5 high-quality attempts total
- **Day 4-5:** respond fast to reviews, push to merge
- **Day 6-7:** follow payout / repeat with the same winning pattern

**Rule:** one clean merged PR beats ten half-started attempts.

## Safety & Ethics

- No credential harvesting, no spam, no fake claims
- No automatic claiming/commenting on your behalf (human confirmation required)
- Uses only public data endpoints and your own tokens
- Respect platform Terms of Service and repository contribution rules

## Limitations (MVP)

- GitHub search/cron timing can be delayed or rate-limited
- "Linked PR" detection is not fully enriched in MVP (conservative heuristics)
- Not all bounties are paid instantly; payout timing depends on maintainer/platform
- This tool improves odds and speed; it does not guarantee income

## Local Commands

```bash
# Dry run (no Telegram, no state write)
python -m src.main --config config/config.toml --dry-run

# Real run (sends Telegram if configured, writes state)
python -m src.main --config config/config.toml

# Verbose logs
python -m src.main --config config/config.toml --dry-run --verbose

# Run smoke tests
python -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](./LICENSE).
