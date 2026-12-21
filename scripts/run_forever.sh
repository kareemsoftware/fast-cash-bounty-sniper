#!/usr/bin/env bash
set -euo pipefail

# 24/7 local runner for Fast-Cash Bounty Sniper (fully automatic mode).
# Usage:
#   ./scripts/run_forever.sh
#   INTERVAL_SECONDS=900 ./scripts/run_forever.sh
#   DRY_RUN=true ./scripts/run_forever.sh   # test without claiming/pushing
#
# Needs env:
#   GITHUB_WRITE_TOKEN  GitHub token with write access (PAT) for forks/PRs
#   NVIDIA_API_KEY      optional; read from ~/.local/share/opencode/auth.json if unset
# Kilo gateway works with no key as fallback.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CONFIG_PATH="${CONFIG_PATH:-config/config.example.toml}"
INTERVAL_SECONDS="${INTERVAL_SECONDS:-1800}"
DRY_RUN_FLAG=""
if [[ "${DRY_RUN:-false}" == "true" ]]; then
  DRY_RUN_FLAG="--dry-run"
fi

# Load local .env if present (uses the project's existing env file).
if [[ -f .env ]]; then
  # shellcheck disable=SC1091
  source .env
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
