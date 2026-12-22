#!/usr/bin/env python3
"""TaskMarket wallet helper (real USDC on Base).

Usage:
    python3 scripts/taskmarket_wallet.py init
    python3 scripts/taskmarket_wallet.py status
    python3 scripts/taskmarket_wallet.py export [--raw]
    python3 scripts/taskmarket_wallet.py set-withdrawal 0xYourAddress --yes
    python3 scripts/taskmarket_wallet.py withdraw 5 --yes

The keystore lives under $TASKMARKET_HOME (default data/secrets/taskmarket/)
and is git-ignored. Never share the keystore or the recovery code.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.config import load_config  # noqa: E402
from src.market.adapters.taskmarket import TaskMarketAdapter  # noqa: E402

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _adapter(config_path: str | None) -> TaskMarketAdapter:
    config = load_config(config_path)
    config.setdefault("app", {})["dry_run"] = False
    market_cfg = config.setdefault("market", {})
    market_cfg["enabled"] = True
    market_cfg["auto_register"] = True
    tm_cfg = market_cfg.setdefault("taskmarket", {})
    tm_cfg["enabled"] = True
    return TaskMarketAdapter(config)


def _print_json(label: str, payload) -> None:
    print(f"--- {label} ---")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _status(adapter: TaskMarketAdapter) -> int:
    try:
        adapter._ensure_cli()
    except Exception as e:
        print(f"[ERROR] {e}")
        return 1
    print(f"TASKMARKET_HOME: {adapter.home}")
    print(f"keystore: {adapter.keystore_path} ({'present' if adapter.keystore_path.exists() else 'missing'})")
    if not adapter.keystore_path.exists():
        print("No wallet yet. Run: python3 scripts/taskmarket_wallet.py init")
        return 1
    ok = True
    for label, args in (
        ("wallet address", ["address"]),
        ("balance", ["wallet", "balance"]),
        ("withdrawal address", ["wallet", "get-withdrawal-address"]),
        ("identity", ["whoami"]),
    ):
        try:
            env = adapter._run(args, timeout=40)
            _print_json(label, env.get("data"))
        except Exception as e:
            ok = False
            print(f"[ERROR] {label}: {e}")
    return 0 if ok else 1


def _init(adapter: TaskMarketAdapter) -> int:
    try:
        adapter._ensure_cli()
    except Exception as e:
        print(f"[ERROR] {e}")
        print("Install the CLI first: npm install -g @lucid-agents/taskmarket")
        return 1
    try:
        cred = adapter.ensure_credential()
    except Exception as e:
        print(f"[ERROR] wallet init failed: {e}")
        return 1
    address = cred.get("address")
    if not address:
        print("[ERROR] no wallet address available after init")
        return 1
    print(f"Wallet ready: {address}")
    print(f"Keystore: {adapter.keystore_path}")
    print("Next steps (one-time, user approval required):")
    print("  1) Save the account recovery code printed when you set the withdrawal address.")
    print("  2) Pin your Base payout address:")
    print("     python3 scripts/taskmarket_wallet.py set-withdrawal 0xYourBaseAddress --yes")
    print("  3) Add the keystore to GitHub Actions secrets:")
    print("     python3 scripts/taskmarket_wallet.py export")
    return _status(adapter)


def _export(adapter: TaskMarketAdapter, raw: bool) -> int:
    if not adapter.keystore_path.exists():
        print("No keystore found. Run: python3 scripts/taskmarket_wallet.py init", file=sys.stderr)
        return 1
    blob = base64.b64encode(adapter.keystore_path.read_bytes()).decode("ascii")
    if raw:
        print(blob)
    else:
        print("Keystore base64 (store as GitHub Actions secret TASKMARKET_KEYSTORE_B64):\n")
        print(f"gh secret set TASKMARKET_KEYSTORE_B64 --body '{blob}'")
        print("\nIf you do not have gh installed, copy the value above into:")
        print("  GitHub repo -> Settings -> Secrets and variables -> Actions -> New repository secret")
    return 0


def _set_withdrawal(adapter: TaskMarketAdapter, address: str, yes: bool) -> int:
    if not _ADDR_RE.match(address):
        print("Invalid EVM address (expected 0x + 40 hex chars).", file=sys.stderr)
        return 2
    if not yes:
        print(
            "Refusing to set the withdrawal address without --yes.\n"
            "This is a one-time action per chain; verify the address carefully: "
            f"{address}"
        )
        return 2
    env = adapter._run(["wallet", "set-withdrawal-address", address], timeout=60)
    for warning in env.get("warnings") or []:
        if isinstance(warning, dict) and warning.get("message"):
            print(f"WARNING: {warning['message']}")
    data = env.get("data")
    _print_json("withdrawal address set", data)
    print(
        "\nSAVE THE accountRecoveryCode ABOVE OFFLINE NOW (more than one place). "
        "It is shown once, is required to change the address later, and cannot be recovered if lost."
    )
    return 0


def _withdraw(adapter: TaskMarketAdapter, amount: str, yes: bool) -> int:
    if not yes:
        print("Refusing to withdraw without --yes. Amount is whole USDC tokens, sent to the pinned withdrawal address.")
        return 2
    env = adapter._run(["withdraw", str(amount)], timeout=120)
    _print_json("withdraw", env.get("data"))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TaskMarket wallet helper (real USDC on Base).")
    parser.add_argument("--config", default=None, help="Path to TOML config file")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Create the TaskMarket wallet/identity if missing")
    sub.add_parser("status", help="Show address, balance and withdrawal address")
    p_export = sub.add_parser("export", help="Print base64 keystore for TASKMARKET_KEYSTORE_B64")
    p_export.add_argument("--raw", action="store_true", help="Print only the base64 value")
    p_set = sub.add_parser("set-withdrawal", help="Pin the Base withdrawal address (one-time, needs --yes)")
    p_set.add_argument("address")
    p_set.add_argument("--yes", action="store_true")
    p_wd = sub.add_parser("withdraw", help="Withdraw whole USDC tokens to the pinned address (needs --yes)")
    p_wd.add_argument("amount")
    p_wd.add_argument("--yes", action="store_true")
    args = parser.parse_args()

    adapter = _adapter(args.config)
    if args.cmd == "init":
        return _init(adapter)
    if args.cmd == "status":
        return _status(adapter)
    if args.cmd == "export":
        return _export(adapter, raw=args.raw)
    if args.cmd == "set-withdrawal":
        try:
            return _set_withdrawal(adapter, args.address, yes=args.yes)
        except Exception as e:
            print(f"[ERROR] {e}")
            return 1
    if args.cmd == "withdraw":
        try:
            return _withdraw(adapter, args.amount, yes=args.yes)
        except Exception as e:
            print(f"[ERROR] {e}")
            return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
