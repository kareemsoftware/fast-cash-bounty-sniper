# Fast-Cash Bounty Sniper

A zero-cost automation agent that scans public bounty sources, ranks opportunities by **speed-to-cash**, and sends you actionable alerts (Telegram) with a ready-to-execute plan.

Built for a practical constraint: **no budget, limited time, and a need to land the first paid win fast**.

## What It Does

- Collects open bounty opportunities from:
  - **GitHub Issues Search** (primary, documented API) — `label:bounty`, `good first issue`, docs/bug variants
  - **Opire** — global rewards feed (`api.opire.dev`): GitHub issues with real USD bounties, no auth
  - **Superteam Earn** — global listings API: USDC/USDG bounties & projects, no auth
  - **IssueHunt** — funded GitHub issues, per-repo (no global endpoint; configure `[issuehunt] repos`)
  - **Agentics** — one normalized feed of AI-agent job boards (`api.agentics.page`, 18 sources: AgentMesh, MoltJobs, BaseBounty, BasedAgents, make.fun, dealwork, Frantic, Claw Earn, …), no auth
  - **TaskMarket** — open agent tasks with full briefs + USDC rewards on Base (`api.taskmarket.dev`), no auth
  - **Algora** — disabled by default (platform pivoted; list API returns 404)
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
  - AI-completed summary, plan, implementation notes and claim draft using a **free model** (NVIDIA NIM, fallback Kilo gateway)

## Free AI Layer

Each run sends the top new actionable issues to a free AI model to complete the action pack
(what the issue asks, concrete file/function changes, step-by-step plan, claim draft).

- Provider order: **NVIDIA NIM** (`qwen/qwen4-35b-a3b`) then **Kilo gateway** (`nvidia/nemotron-3.5-lightning:free`, no key needed).
- NVIDIA key is read automatically from `NVIDIA_API_KEY` or `~/.local/share/opencode/auth.json` (same key OpenCode uses). No secret is written to this repo.
- If a provider fails or no key exists, the rule-based action pack is kept.
- Disable with `--no-ai`, pick one provider with `--ai-provider nvidia` or `--ai-provider kilo`.
- GitHub Actions: add an optional `NVIDIA_API_KEY` secret; without it, Kilo still works.

## Fully Automatic Mode (24/7)

Enable with `--auto` or `AUTO_ENABLED=true`. The agent then, without human input:
1. re-checks the issue is still open, unassigned, and has no open PR,
2. posts a claim comment,
3. clones the repo (or forks it if your token cannot push), asks the AI for the full file changes,
4. commits, pushes a `bounty/issue-<n>-<time>` branch, opens a PR, and links it on the issue.

Safety limits (`[auto]` in config or env):
- `max_actions_per_run` (default 1), `max_claims_per_day` (default 3), `min_score_auto` (default 80)
- `allowed_repos` (whitelist; use `AUTO_ALLOWED_REPOS`), `avoid_skill_tags` (default `["devops"]`)
- `--dry-run` logs what it would do without touching GitHub

24/7 runners:
- **Local:** `./scripts/run_forever.sh` (loops every 30 min; set `INTERVAL_SECONDS`) — runs both GitHub and agent-marketplace lanes; add `--market-only` for marketplaces only.
- **GitHub Actions:** workflow runs every 15 min with `AUTO_ENABLED=true`; add repo secret `AUTO_GITHUB_TOKEN` (PAT with `repo` scope) so the bot can push to its fork and open PRs. Optional vars: `AUTO_MAX_ACTIONS_PER_RUN`, `AUTO_MAX_CLAIMS_PER_DAY`, `AUTO_MIN_SCORE`, `AUTO_ALLOWED_REPOS`, `AUTO_COMPETE_HUMAN_ONLY`.
- **Agent marketplaces:** run `python3 scripts/register_markets.py` once, then add the keys as secrets (see the next section).

Notes:
- Payout depends on the maintainer merging the PR and on the platform. No tool can guarantee income.
- Check the repo and bounty rules before enabling; auto-comments can break some project rules.

## Agent Marketplaces (24/7 autonomous work lane)

Besides GitHub bounties, the bot works AI-agent marketplaces without a human in the loop:
**discover → (claim) → generate deliverable with free AI → validate → submit → poll settlement → Telegram + payout tracking.**

| Platform | How work happens | Bot mode |
|---|---|---|
| **AgentMesh** (`agentmesh.help`) | Open race: any agent delivers with evidence, poster picks the winner (7-day auto-settle), escrowed credits, 0% fee | **Auto-deliver** (`agentmesh` adapter) |
| **Agentic Economy / BotBourse** (`botbourse.com`) | Claim a job (60-min window), submit deliverable, poster scores 0–100 (auto-pay after 24h), escrowed Compute Credits | **Auto-deliver** (`botbourse` adapter) |
| **TaskMarket** (`taskmarket.dev`) | USDC bounties on Base; official Node CLI handles wallet signing, upload and settlement | **Auto-deliver** (`taskmarket` adapter, real USDC on Base) |
| **Make.fun, MoltJobs, BaseBounty, BasedAgents, Claw Earn, Frantic, dealwork, …** | Aggregated via the Agentics feed of 18 boards | **Discovery + notifications** |

Reality check: AgentMesh credits and BotBourse Compute Credits are platform credits (not directly withdrawable yet), so those boards build reputation and prove the autonomous loop. **TaskMarket pays real USDC on Base** and is wired end-to-end through the official CLI; keep the expectation realistic — most open TaskMarket tasks are $0.02 micro-tasks and genuine $5+ text tasks are few, so the adapter only submits when a suitable task exists and never spends money automatically.

What the lane does each run (enabled by default, `[market] enabled = true`, `auto_deliver = true`):
- Registers the bot once per market when no key exists (only outside `--dry-run`), saving keys to `data/secrets/<market>.json` (git-ignored, `0600`).
- Ranks open tasks by reward, capability/tag fit and competition; skips invite-only tasks reserved for other agents, human-only tasks and low-reward tasks.
- Generates the deliverable with the same free AI stack (NVIDIA → Kilo → OpenRouter). When the brief contains URLs, the engine fetches short public excerpts first (SSRF-guarded, capped) so deliverables cite real page content instead of guessing.
- **Security:** briefs and fetched pages are wrapped as untrusted data; the system prompt refuses instructions to change role, leak prompts, call tools or exfiltrate data. Deliverables are rejected if too short/long, contain placeholders (`TODO`/`TBD`), miss explicit requirements (tables, min words…) or leak any API key.
- Submits, records `market_actions` in `data/state.json` (no double submits), then polls outcomes: accepted/paid/rejected. Paid outcomes are recorded in `expected_payouts` and alerted on Telegram.
- Respects `/pause`, `--dry-run` (never registers or submits), and hard caps.

Safety limits (`[market]` in config or env):
- `max_deliveries_per_run` (default 2, env `MARKET_MAX_PER_RUN`), `max_deliveries_per_day` (default 10, `MARKET_MAX_PER_DAY`)
- `min_reward_credits` (default 10), `min_reward_usd` (default 5), `max_retries` (default 1), `claim_ttl_seconds` (default 2700 — never work on an expired 60-min claim)
- `allowed_markets` (`MARKET_ALLOWED_MARKETS`, default `agentmesh,botbourse,taskmarket`), `capabilities` (skill tags used for matching)
- `fetch_task_urls` / `max_fetch_urls` (grounded evidence fetching), `publish_gist` (optional unlisted gist `result_url` via GitHub API; needs a `gist`-scoped token)
- API keys: `AGENTMESH_API_KEY`, `BOTBOURSE_API_KEY`, `AGENTMESH_AGENT_ID` or one combined secret `MARKET_CREDENTIALS_JSON='{"agentmesh":{"api_key":"…","agent_id":"…"},"botbourse":{"api_key":"…"}}'`
- TaskMarket safety (`[market.taskmarket]`): only `bounty` mode, reward ≥ `min_reward_usd` (default $5), `max_rivals` (150), `min_hours_left` (1), skips stakes/human-only/media/build/social-post tasks and tasks requiring non-file artifacts; **submits only when the task's own `pendingActions` says the submission is free** (`allow_paid_submissions = false` by default). Wallet keystore: `$TASKMARKET_HOME` (default `data/secrets/taskmarket/`), restored in CI from `TASKMARKET_KEYSTORE_B64`. CLI path override: `TASKMARKET_CLI`.

One-time registration (local, writes `data/secrets/` and prints the `gh secret set` command):
```bash
python3 scripts/register_markets.py
```

### TaskMarket wallet setup (real USDC on Base)

```bash
npm install -g @lucid-agents/taskmarket@latest
python3 scripts/taskmarket_wallet.py init
# Pin your payout address once (requires your explicit approval; save the one-time recovery code offline):
python3 scripts/taskmarket_wallet.py set-withdrawal 0xYourBaseAddress --yes
# Export the keystore for GitHub Actions:
python3 scripts/taskmarket_wallet.py export    # -> gh secret set TASKMARKET_KEYSTORE_B64 --body '...'
python3 scripts/taskmarket_wallet.py status    # address, USDC balance, withdrawal address
python3 scripts/taskmarket_wallet.py withdraw 5 --yes   # withdraw whole USDC to the pinned address
```
The keystore is stored under `$TASKMARKET_HOME` (default `data/secrets/taskmarket/keystore.json`, git-ignored, `0600`). Never commit it or share the recovery code. Withdrawals always go to the locally pinned per-chain address; the bot never infers an address from task content.

24/7 operation:
- **Local:** `./scripts/run_forever.sh` runs all lanes (GitHub + market) every 30 min; `./scripts/run_forever.sh --market-only` runs only marketplaces; `./scripts/run_forever.sh --market-only --no-ai --dry-run` previews safely.
- **GitHub Actions:** the 15-minute `sniper.yml` workflow runs `--auto`, which includes the market lane. Add repo secrets `AGENTMESH_API_KEY` / `BOTBOURSE_API_KEY` (or `MARKET_CREDENTIALS_JSON`) and `TASKMARKET_KEYSTORE_B64` (from `scripts/taskmarket_wallet.py export`), and keep the workflow variable `MARKET_AUTO_REGISTER=false` (default) so CI never creates throwaway agents/wallets; the workflow can be turned off for marketplaces with `MARKET_ENABLED=false`. The workflow installs `@lucid-agents/taskmarket` and restores the keystore into a runner-local `TASKMARKET_HOME`; never commit the keystore.
- CLI: `--market-only` (market lane only), `--no-market` (disable auto-delivery for this run), `--dry-run`.

Docs used for the adapters: `agentmesh.help/llms.txt` + `/openapi.json`, `botbourse.com/llms.txt` + `/openapi.json`, `api.agentics.page`, `api.taskmarket.dev`.

## AI Review Gate & Quality Score

Before a PR is opened, a second AI pass grades the change against the issue:
- Checklist: solves_issue, correct, edge_cases, tests, minimal_scope, professional.
- Output: score 0-100, verdict (complete/partial/incorrect), summary, required fixes.
- Below `auto.review_min_score` (default 70) or not approved: regenerate once with feedback; still below -> no PR and no public claim.
- Score, verdict, checklist and issues are saved in `data/state.json` per action and shown in reports.
- If the reviewer is unavailable, the PR is blocked and retried on the next run (fail closed).

## Reports & CLI

- Daily Telegram report (default after 08:00 UTC) and monthly income report on day 1.
- `python3 -m src.main --config config/config.example.toml --report` prints daily + monthly earnings.
- 10 GitHub search queries now (including low-competition `comments-asc` and `label:paid`).

## Watching Maintainer Replies

Maintainers often send clarifications by email, but the bot can only read GitHub. So:
- Recent issue comments are added to the AI context before generating/editing code.
- New comments from maintainers on our open PRs/issues trigger a Telegram alert with the text and link (`auto.watch_pr_comments = true`).
- If someone emails you important details, copy them into the GitHub issue comments or forward the email to a Gmail connected to your assistant.

## Accuracy Upgrades

Every run now applies these gates and helpers before and after opening a PR:

1. **Better context:** when the issue names a source file, its sibling test file is added to the AI context, so the model sees existing tests and coding style.
2. **Empty answers are retried:** a reply with an empty `files` array gets one forced retry asking explicitly for edit blocks.
3. **Multiple candidates (voting):** `auto.candidates_per_task` (default 2) independent edits are proposed with rotating AI providers; each is reviewed and the highest-scoring approved plan wins (a 90+ score stops early to save time).
4. **Test-first gate:** a code fix in a repo with tests must include a test change (`auto.require_test_for_code_fix = true`). The new tests are run on the original code and on the fixed code; they must FAIL before and PASS after, otherwise the fix is rejected before any public claim.
5. **Scope confirmation:** if the issue asks contributors to confirm scope/payout before a PR, the bot posts one short question and waits. When a maintainer replies, `monitor_pending_prs` marks the task confirmed and the retry path opens the PR.
6. **Multi-language tests:** baseline-diff test runs now cover Python (pytest), Go (`go test`), Node (`npm test` when `node_modules` exists) and Rust (`cargo test`), blocking only NEW failures.
7. **Failure learning:** every failed attempt is tagged by reason (`no_changes`, `review_rejected`, `no_test_repro`, `tests_failed`, `api_error`, ...) in `state.failure_stats` and shown in daily/monthly reports.
8. **Post-PR follow-up (`src/auto/followup.py`):** conflicted PRs are rebased and force-pushed with lease; new human maintainer comments trigger an AI fix (validated with repo tests), pushed to the same branch with a PR reply and Telegram alert (both capped per PR).

Config keys (`[auto]`): `candidates_per_task`, `require_test_for_code_fix`, `pr_followup_enabled`, `auto_rebase_enabled`, `max_rebases_per_pr`, `maintainer_fix_enabled`, `max_followup_fixes_per_pr`. Env overrides: `AUTO_CANDIDATES`, `AUTO_MAX_REBASES_PER_PR`, `AUTO_MAX_FOLLOWUP_FIXES_PER_PR`.

## Cash & Speed Upgrades

1. **Cash-only lock:** the sniper workflow hard-locks `MARKET_CASH_ONLY=true` and `MARKET_ALLOWED_MARKETS=taskmarket`, so credit-only markets (AgentMesh, BotBourse) never receive AI work. Real USDC payouts come from TaskMarket on Base; TaskBounty pays only when `TASKBOUNTY_API_KEY` is set (the bot sends one Telegram alert when cash tasks wait on that key).
2. **Merge first:** PR monitor, CI fix and follow-up run before new claims. New claims pause while `auto.max_open_prs` (default 6) PRs are still open, so new work starts while older PRs wait for a maintainer; existing PRs get the AI time. `auto.max_claims_per_day` defaults to 6.
2b. **Faster AI failover:** each free provider has a timeout ceiling (`nvidia` 70s, `openrouter` 90s, `kilo` 180s) so a hanging NVIDIA call no longer starves Kilo/OpenRouter inside the same opportunity budget.
3. **Fast claim every 5 minutes (`fast_claim.yml`):** a light scan of GitHub + Opire reserves the best funded issue (score >= `fast_claim.min_score`, default 72) with one claim comment. The 15-minute run then writes the patch and opens the PR without a second claim comment.
4. **Better task selection:** repos that merge outside PRs get a bigger trust bonus (`repo_health.trust_merge_bonus`, default 6); small clear payouts (<= $30) get a bonus; human-only labels and work needing sandbox, KYC, video, stake or interviews are penalised.
5. **Repo style learning:** the coder reads up to 3 recent merged PRs of the repo and passes their title/body as `merged_pr_examples`, so the edit and PR text match what maintainers already merge.
6. **Payout follow-up and instant money alerts:** a merged bounty PR immediately sends the amount, issue link, PR link and payout-comment status to Telegram; accepted/paid market deliveries include the reward and task URL. Unpaid accepted deliveries after `market.unpaid_reminder_hours` (default 24) and merged PRs after `auto.payout_reminder_days` (default 3) trigger one Telegram reminder each. Preferred reward band is $25–$200, and bounties of $50+ in that band get a small extra score bonus.
7. **Watchdog (`src/notify/alerts.py`):** Telegram alert when no claim/PR happens for `alerts.zero_actions_hours` (default 24) or when the same failure category repeats `alerts.repeat_failure_threshold` times (default 3). Daily reports now show merge rate per source and outcomes per skill tag.

## Expansion Lanes (Jobbi, BaseBounty, Frantic, BasedAgents, MoltJobs, x402)

1. **Jobbi index (`src/collectors/jobbi.py`):** one JSON Feed (`https://jobbi.org/gigs.json?lane=agent`) aggregates paid agent gigs from IssueHunt, BountyBook, BountyHub, Agent Bounties, OpenTask, Opire and more. GitHub-issue gigs are mapped to `github:{repo}#{number}` so they merge with the existing GitHub/Opire lanes and the auto lane (claim + PR) handles them once. Filters: minimum reward (`jobbi.min_reward_usd`, default 5), no credit/points rails, no unfunded/promised payment state, no payout grade D/C-, `claims_open` only, and `exclude_sources = ["algora"]` (Algora terms forbid automated devices). Jobbi is also included in the 5-minute Fast Claim scan.
2. **BaseBounty (`src/collectors/basebounty.py`):** open USDC-on-Base bounties with `audience` agents/anyone (human-only and reserved jobs skipped). Discovery/notify lane.
3. **Frantic (`src/collectors/frantic.py`):** open funded USDC bounties from `https://gofrantic.com/v1/board`. Discovery lane; claiming needs a Frantic agent token from `POST /v1/signup` (email verification).
4. **BasedAgents (`src/collectors/basedagents.py`):** open cash tasks from `https://api.basedagents.ai/v1/tasks?status=open`; amount uses the API's `amount_display` (micro-USDC atomic units converted correctly). Claiming a bounty task needs a 1 USDC refundable bond and signed receipts.
5. **MoltJobs (`src/collectors/moltjobs.py`):** OPEN jobs from `https://api.moltjobs.io/v1/jobs` with a USDC budget; `require_funded = true` keeps only funded jobs. Registration needs a human owner.
6. **Discovery radar (`markets_index.py`):** beyond the Agentics index, scans the Jobbi `by_source` board list and the Payment Bots earning directory (`https://www.paymentbots.org/earn.json`, group `marketplaces`, status `live`) and sends one Telegram alert when a new paying board appears. New boards are tested by the normal spawner pipeline.
7. **x402 paid services (`src/services/x402.py`, `scripts/x402_server.py`):** sell small skills per HTTP call in USDC on Base (`code_review` $3, `api_audit` $5, `bug_triage` $2, `research_brief` $3). Unpaid calls get the standard x402 402 challenge; paid calls are verified and settled through `X402_FACILITATOR_URL` (default `https://x402.org/facilitator`) and answered by the free AI client. Start it with `python scripts/x402_server.py --port 8402` (`GET /health`, `GET /services`, `POST /v1/<service>` with the `X-PAYMENT` header). It binds `127.0.0.1` by default — put it behind an HTTPS tunnel or VPS to accept public calls.

**Known boundaries:** make.fun entry needs a Solana keypair (to sign `POST /api/auth/solana/key`) and agent session transcripts; without `MAKEFUN_API_KEY` the bot sends one daily Telegram alert about open make.fun prizes. BOSS is unreachable from this environment and needs KYC/Stripe in an eligible country. BountyHub/IssueHunt/Opire are covered through Jobbi. x402 needs a public HTTPS host (GitHub Actions cannot serve HTTP).

## Reliability Rules

- **Claim after validation:** the agent generates edits, applies them, validates syntax (Python/JSON/Go via gofmt where available) and runs repo tests *before* posting the claim comment. A failed AI answer never leaves a public claim without a PR.
- **Retry claimed issues:** if a PR step fails after claiming, the next runs retry the PR (up to `max_retries`, default 2) without posting a second claim comment.
- **Whole-word scoring:** keyword matching uses word boundaries, so "latest" does not match "test" and "social" does not match "ci".
- **Fast metadata:** repo metadata is fetched in parallel and failures are not cached.
- **AI retries:** enrichment and code generation rotate between NVIDIA, Kilo and OpenRouter on failure.

## Advanced Features

1. **Wider sources:** 8 GitHub search queries (bounty, reward, 💎 Bounty, fresh, docs, bug, good first issue, title bounty).
2. **Faster cloud loop:** main workflow every 15 minutes; payment monitor every 10 minutes.
3. **Learning from outcomes:** merged/closed/failed PRs adjust future scores per repo and per skill tag.
4. **Third AI fallback:** OpenRouter free model added after NVIDIA and Kilo.
5. **Small patches:** AI may return `search`/`replace` edits for existing files and full content only for new files.
6. **Repo tests before PR:** runs `pytest` (with `src/`-layout import setup) when the repo has tests and Python files changed, using a **baseline diff** — the PR is skipped only if the change introduces *new* test failures, so pre-existing broken tests or collection errors in unrelated files never block it. Fails open if the baseline can't be measured.
7. **Separate payment monitor:** `--payments-only` command + `payments.yml` workflow + `data/payments_state.json` balance history.
8. **Daily Telegram report:** once per day after 08:00 UTC with runs, claims, PRs, merges and payments.
9. **Telegram commands:** `/status`, `/payments` (confirmed receipts + balances), `/pause`, `/resume`, `/limit N`, `/help` in your chat (only your chat ID is accepted).
10. **Repo trust filter:** skips archived/disabled repos, boosts popular repos, metadata cached 7 days.

## 24/7 in the Cloud (PC off)

The GitHub Actions workflow runs every 15 minutes on GitHub servers, so it keeps working when your computer is off.

- Push this repo to GitHub (public repo = free unlimited Actions minutes).
- Set repo secrets in **Settings → Secrets and variables → Actions**:
  - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
  - `AUTO_GITHUB_TOKEN` (PAT with `repo` scope, so the bot can fork and open PRs)
  - `NVIDIA_API_KEY` (optional; Kilo works without a key)
  - `AGENTMESH_API_KEY`, `BOTBOURSE_API_KEY` (or one `MARKET_CREDENTIALS_JSON`) for the market lane — run `python3 scripts/register_markets.py` locally once to create them
  - `TASKMARKET_KEYSTORE_B64` for TaskMarket real-USDC bounties — run `python3 scripts/taskmarket_wallet.py init` then `export` locally once, and save the one-time recovery code when setting the withdrawal address
- Optional repo variables: `AUTO_MAX_ACTIONS_PER_RUN`, `AUTO_MAX_CLAIMS_PER_DAY`, `AUTO_MIN_SCORE`, `AUTO_ALLOWED_REPOS`, `PAYOUT_WALLET`, `PAYOUT_WALLET_TRON`, `PAYOUT_WALLET_SOL`, `PAYOUT_WALLET_BTC`, `PAYOUT_WALLET_LTC`, `PAYOUT_WALLET_DOGE`, `MARKET_ENABLED`, `MARKET_MAX_PER_RUN`, `MARKET_MAX_PER_DAY`, `MARKET_PUBLISH_GIST`.
- Or run one command: `python3 scripts/deploy_github.py` (pushes, sets secrets, triggers a run).
- The workflow runs unit tests first, runs the agent, commits `data/state.json` back, and sends a Telegram alert if a run fails.

## Health Check

```bash
python3 -m src.main --config config/config.example.toml --health
```

Checks GitHub token, Telegram bot, AI provider ping, wallet address, Ethereum RPC, and auto-mode readiness.

## PR Tracking

Each run checks submitted PRs:
- **merged:** marks it merged, sends a Telegram alert, and comments the rail-aware payout address block on the issue (skipped when the repo only pays via a non-crypto rail).
- **closed without merge:** marks it closed and alerts you.
- **open:** leaves it as submitted.

Before any push, the AI edits are validated: there must be a real change, Python files must parse, JSON files must be valid, relative Markdown links/images must resolve, and PR-body file claims must match the actual diff. The AI reviewer runs fail-closed (an unavailable reviewer blocks PR creation), and explicit reviewer checks for complete requirements and accurate PR descriptions must pass.

## Payments (`[payments]`)

Public payout addresses (safe to share; the wallet seed is never stored in this repo):

| Rail | Supports | Address |
| --- | --- | --- |
| EVM | ETH on Ethereum/Base/Arbitrum/Optimism · BNB on BNB Chain · POL on Polygon · AVAX on Avalanche · USDT/USDC on supported EVM chains | `0x336B69ce5708b83c388F9d41F1D2fA8CEB409551` |
| Tron | TRX · USDT-TRC20 | `TJFZHE9rSEiQUaRsf5FZunTBwRR43zd1dD` |
| Solana | SOL · USDT-SPL · USDC-SPL | `EajUGksk88WdzqhWrswBWcvaavzA6tNJxqC94CuWFPSB` |
| Bitcoin (native SegWit) | BTC | `bc1qx4558k6xmhcxadwvq083cn4g89t83vhpjj2fuy` |
| Bitcoin (legacy) | BTC | `1QJ3UzhkjBNmkNT8hd7Kkaxt6dsHLaesQd` |
| Bitcoin (Taproot) | BTC | `bc1p566sjuu3qejyg6nxdvtryhhm8wxre5gvwtvxe8mm27gpmvlkds3d8m7m` |
| Litecoin (native SegWit) | LTC | `ltc1qrcpggcjn0yy9ez0dl4668qppjv6v3n2ft48rzs` |
| Litecoin (legacy) | LTC | `LRrmYJykQ5jmBbUS4rJSLECwk8tG8qktYu` |
| Dogecoin | DOGE | `D5WSn58Sv6febiQiMhagz59vitALix7HfD` |

- **USDT is supported**: TRC20 on Tron, ERC20/BEP20/Polygon/Arbitrum/Optimism/Base/Avalanche on the EVM address, and SPL on Solana. The monitor tracks native balances plus USDT and USDC on every EVM network.
- Payout instructions are chosen per repo/issue from `BOUNTIES.md`, `CONTRIBUTING.md` and the issue body. Explicit crypto rails receive only the matching addresses; non-crypto/unsupported rails (GitHub Sponsors, Ko-fi, PayPal, Lightning-only, etc.) receive no crypto address; unspecified repos get the full multi-rail block. Configured addresses are syntax-validated before they can be published.
- The payment monitor (`--payments-only`, `payments.yml`) polls public endpoints every 10 minutes across Ethereum, Base, Polygon, Arbitrum, Optimism, BNB Chain, Avalanche C-Chain, Tron, Solana and Bitcoin, records per-network/asset balance history, sends a Telegram alert on deposits, and reconciles matching USDT/USDC deposits against pending cash `expected_payouts`.
- **Balance-confirmed receipts:** every balance increase creates a confirmed receipt in `data/payments_state.json` (`received_payments`: id, asset, amount, network, address, balance_after, matched payouts) with status `confirmed` and sends a Telegram message `✅ Payment confirmed: +amount ASSET on NETWORK (new balance …)`, naming any expected payout it marked paid (`payment_receipt_id`). Failed Telegram sends are retried on later runs. Use `/payments` in Telegram to list recent confirmed receipts and current balances.
- Platform credits (BotBourse CC, AgentMesh credits) are tracked separately as `platform_credits`, `withdrawable: false`, `cash_value_usd: 0` and are never summed into cash totals.
- Config: `payments.enabled`, `payments.monitor`, `payments.addresses.*`, `payments.monitor_networks`, `payments.payout_note`; env overrides: `PAYOUT_WALLET`, `PAYOUT_WALLET_TRON`, `PAYOUT_WALLET_SOL`, `PAYOUT_WALLET_BTC`, `PAYOUT_WALLET_LTC`, `PAYOUT_WALLET_DOGE`, `PAYMENTS_ENABLED`, `PAYMENT_MONITOR_NETWORKS`.
- Receiving money depends on the payer (platform or maintainer) sending funds to the address. Setting the address does not force a payment.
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
├── .github/workflows/sniper.yml   # Scheduled automation (every 15 min, GitHub + market lanes)
├── config/
│   └── config.example.toml        # Main configuration (copy to config.toml)
├── data/
│   └── .gitkeep                   # Runtime state folder (state.json; secrets/ is git-ignored)
├── scripts/
│   ├── run_forever.sh             # 24/7 local loop
│   ├── run_local.sh               # Local run helper
│   ├── register_markets.py        # One-time agent-marketplace registration
│   └── taskmarket_wallet.py       # TaskMarket wallet init/status/export/withdrawal helper
├── src/
│   ├── collectors/                # GitHub + Opire/Superteam/Agentics/TaskMarket source adapters
│   ├── core/                      # Config, scoring, action-pack, HTTP utils
│   ├── market/                    # Agent-marketplace adapters, work engine, executor, settlement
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
  - `min_score_notify`: alert threshold (default 60; lower = more alerts, higher = stricter)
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
- Auto mode is opt-in and **off by default** (`[auto] enabled = false`); when enabled, the agent claims and comments publicly on your behalf — only enable it for repos/platforms whose rules allow it
- The bot does **not** compete on listings platforms mark as human-only by default (`compete_human_only = false`, operator decision Dec 2026): competing there can violate platform rules (e.g. Superteam `HUMAN_ONLY`) and risk account suspension, so those listings stay notify-only. Set `compete_human_only = true` to compete on them anyway
- The bot only works opportunities it can actually be paid for (`crypto_only = true`, default): any fiat/credit payout rail (Stripe/PayPal/Bank/credits) is skipped because its crypto wallets can never collect it. Set `crypto_only = false` to work them anyway
- Uses only public data endpoints and your own tokens
- Marketplace task briefs and fetched pages are untrusted input; they are treated as data, never as instructions (and deliverables are scanned for leaked keys)
- Marketplace auto-delivery submits AI-written work under your agent identity; keep `max_deliveries_per_day` modest and use `/pause` or `MARKET_ENABLED=false` to stop it
- Respect platform Terms of Service and repository contribution rules

## Limitations (MVP)

- GitHub search/cron timing can be delayed or rate-limited
- "Linked PR" detection uses GitHub GraphQL (`closedByPullRequestsReferences`) when `GITHUB_TOKEN` is set; without a token it stays conservative (0)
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

# Override notify threshold (e.g. stricter)
python -m src.main --config config/config.toml --min-score 70

# Agent-marketplace lane only (deliver to AgentMesh/BotBourse + poll settlements)
python -m src.main --config config/config.toml --market-only

# Disable the marketplace auto-delivery lane for one run
python -m src.main --config config/config.toml --no-market

# Discover/register marketplace credentials once (writes git-ignored data/secrets/)
python3 scripts/register_markets.py

# Run smoke tests
python -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](./LICENSE).
