#!/usr/bin/env bash
set -euo pipefail

# Local runner for Fast-Cash Bounty Sniper
# Usage:
#   ./scripts/run_local.sh
#   DRY_RUN=true ./scripts/run_local.sh
#   ./scripts/run_local.sh --verbose

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

CONFIG_PATH="${CONFIG_PATH:-config/config.example.toml}"
DRY_RUN_FLAG=""

if [[ "${DRY_RUN:-false}" == "true" ]]; then
  DRY_RUN_FLAG="--dry-run"
fi

python -m src.main --config "$CONFIG_PATH" $DRY_RUN_FLAG "$@"
