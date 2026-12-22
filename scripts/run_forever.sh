#!/usr/bin/env bash
set -euo pipefail

# 24/7 local runner for Fast-Cash Bounty Sniper (fully automatic mode).
# Runs every 30 min: GitHub bounty lane + AI-agent marketplace lane (AgentMesh,
# BotBourse, TaskMarket USDC on Base, discoveries from Agentics/TaskMarket).
# TaskMarket needs the CLI (`npm install -g @lucid-agents/taskmarket`) and the
# one-time wallet setup in scripts/taskmarket_wallet.py.
#
# Usage:
#   ./scripts/run_forever.sh
#   INTERVAL_SECONDS=900 ./scripts/run_forever.sh
#   DRY_RUN=true ./scripts/run_forever.sh          # test without claiming/registering
#   ./scripts/run_forever.sh --market-only         # agent marketplaces only
#
# Needs env (or .env in the project root):
#   GITHUB_WRITE_TOKEN  GitHub token with write access (PAT) for forks/PRs
#   NVIDIA_API_KEY      optional; read from ~/.local/share/opencode/auth.json if unset
#   AGENTMESH_API_KEY / BOTBOURSE_API_KEY  optional: leave unset on the first local
#                       run and the bot auto-registers, saving keys in data/secrets/
# Kilo gateway works with no key as fallback.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# Load local .env first so DRY_RUN etc. apply to the loop as well as the config.
if [[ -f .env ]]; then
  # shellcheck disable=SC1091
  source .env
fi

CONFIG_PATH="${CONFIG_PATH:-config/config.example.toml}"
INTERVAL_SECONDS="${INTERVAL_SECONDS:-1800}"
DRY_RUN_FLAG=""
if [[ "${DRY_RUN:-false}" == "true" ]]; then
  DRY_RUN_FLAG="--dry-run"
fi

mkdir -p data
while true; do
  echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] starting cycle"
  if python3 -m src.main --config "$CONFIG_PATH" --auto $DRY_RUN_FLAG "$@"; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] cycle done"
  else
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] cycle failed, will retry" >&2
  fi
  sleep "$INTERVAL_SECONDS"
done
