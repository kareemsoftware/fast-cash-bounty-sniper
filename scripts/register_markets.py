#!/usr/bin/env python3
"""One-time helper: register this bot on the autonomous agent marketplaces.

Usage:
    python3 scripts/register_markets.py
    python3 scripts/register_markets.py --config config/config.toml

Registers on every enabled delivery adapter (AgentMesh, BotBourse) that has no
stored credential yet, saves the keys under data/secrets/ (git-ignored, 0600),
and prints the GitHub Actions secret command so CI can keep working with the
same agent identity. TaskMarket has no API key: this script only reports whether
its CLI wallet is ready (use scripts/taskmarket_wallet.py for wallet setup).

Safe to re-run: already-registered markets reuse their stored credentials.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.config import load_config  # noqa: E402
from src.market.registry import build_adapters  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Register the bot on agent marketplaces and save API keys.")
    parser.add_argument("--config", default=None, help="Path to TOML config file")
    args = parser.parse_args()

    config = load_config(args.config)
    config.setdefault("app", {})["dry_run"] = False
    market_cfg = config.setdefault("market", {})
    market_cfg["enabled"] = True
    market_cfg["auto_register"] = True

    creds: dict[str, dict[str, str]] = {}
    ok_count = 0
    failed = 0
    for adapter in build_adapters(config):
        if not adapter.enabled or not adapter.supports_delivery:
            continue
        if adapter.slug not in {str(s).lower() for s in (market_cfg.get("allowed_markets") or [adapter.slug])}:
            continue
        try:
            cred = adapter.ensure_credential()
        except Exception as e:
            failed += 1
            print(f"[FAIL] {adapter.slug}: {e}")
            continue
        if not adapter.credential_ready(cred):
            failed += 1
            print(f"[FAIL] {adapter.slug}: no usable credential returned")
            continue
        if adapter.slug == "taskmarket":
            ok_count += 1
            print(
                f"[OK] taskmarket: wallet={cred.get('address') or '?'} "
                f"keystore={getattr(adapter, 'keystore_path', '')}"
            )
            continue
        key = str(cred.get("api_key") or "")
        if not key:
            failed += 1
            print(f"[FAIL] {adapter.slug}: no api_key returned")
            continue
        ok_count += 1
        creds[adapter.slug] = {
            "api_key": key,
            **({"agent_id": str(cred["agent_id"])} if cred.get("agent_id") else {}),
        }
        print(
            f"[OK] {adapter.slug}: agent_id={cred.get('agent_id') or '?'} "
            f"key={key[:8]}…{key[-4:] if len(key) > 12 else ''} "
            f"(saved to {market_cfg.get('secrets_dir', 'data/secrets')}/{adapter.slug}.json)"
        )

    if creds:
        blob = json.dumps(creds, separators=(",", ":"))
        print("\nStored credentials (git-ignored). To let GitHub Actions use the same identities:")
        print("\n# Option A — one combined secret (recommended):")
        print(f"gh secret set MARKET_CREDENTIALS_JSON --body {shlex.quote(blob)}")
        print("\n# Option B — per-market secrets:")
        for slug, cred in creds.items():
            env_name = f"{slug.upper()}_API_KEY"
            print(f"gh secret set {env_name} --body {shlex.quote(cred['api_key'])}")
            if cred.get("agent_id") and slug == "agentmesh":
                print(f"gh secret set AGENTMESH_AGENT_ID --body {shlex.quote(cred['agent_id'])}")
        print("\nFor CI, keep MARKET_AUTO_REGISTER=false so the runner never creates throwaway agents.")
        print("Local runs (run_forever.sh) read the saved files from data/secrets/ automatically.")
    print("\nTaskMarket wallet (real USDC on Base):")
    print("  python3 scripts/taskmarket_wallet.py status")
    print("  python3 scripts/taskmarket_wallet.py export   # prints TASKMARKET_KEYSTORE_B64 secret command")
    return 0 if ok_count and failed == 0 else (0 if ok_count else 1)


if __name__ == "__main__":
    raise SystemExit(main())
