#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "=== Telegram Setup Wizard ==="
echo "1) Open Telegram Desktop and talk to @BotFather -> /newbot -> copy the bot token."
read -r -p "Paste TELEGRAM_BOT_TOKEN: " BOT_TOKEN
echo "2) Talk to @userinfobot -> /start -> copy your Id."
read -r -p "Paste TELEGRAM_CHAT_ID: " CHAT_ID

# Update .env (create if missing)
if [ ! -f .env ]; then
  cp .env.example .env 2>/dev/null || touch .env
fi
# Remove existing lines
grep -v '^export TELEGRAM_BOT_TOKEN=' .env | grep -v '^export TELEGRAM_CHAT_ID=' | grep -v '^export DRY_RUN=' > .env.tmp || true
mv .env.tmp .env

{
  echo "export TELEGRAM_BOT_TOKEN=\"$BOT_TOKEN\""
  echo "export TELEGRAM_CHAT_ID=\"$CHAT_ID\""
  echo "export DRY_RUN=\"false\""
} >> .env

echo ""
echo "Saved to .env. Testing Telegram send..."
source .env
python3 - <<'PY'
import os, sys
sys.path.insert(0, ".")
from src.core.http import http_post_json
token = os.environ["TELEGRAM_BOT_TOKEN"]
chat_id = os.environ["TELEGRAM_CHAT_ID"]
url = f"https://api.telegram.org/bot{token}/sendMessage"
try:
    http_post_json(url, payload={"chat_id": chat_id, "text": "✅ Fast-Cash Bounty Sniper connected successfully!"}, timeout=20)
    print("SUCCESS: test message sent to Telegram!")
except Exception as e:
    print("FAILED:", e)
    raise SystemExit(1)
PY
