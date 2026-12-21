from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.core.http import HttpError, http_post_json
from src.core.models import utc_now_iso
from src.notify.telegram import send_telegram_message

log = logging.getLogger(__name__)

# Common public Ethereum RPC endpoints (no API key needed).
DEFAULT_RPC_URLS = [
    "https://ethereum-rpc.publicnode.com",
    "https://eth.llamarpc.com",
    "https://cloudflare-eth.com",
]

USDC_CONTRACTS: dict[str, dict[str, Any]] = {
    "ethereum": {
        "address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        "decimals": 6,
    },
    "base": {
        "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "decimals": 6,
    },
    "polygon": {
        "address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
        "decimals": 6,
    },
}

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def is_valid_address(address: str) -> bool:
    return bool(_ADDRESS_RE.fullmatch((address or "").strip()))


def get_wallet_address(config: dict[str, Any]) -> str:
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    address = str(payments.get("wallet_address") or "").strip()
    return address if is_valid_address(address) else ""


def format_payout_line(config: dict[str, Any]) -> str:
    """Return a ready-to-paste payout line, or '' when payments are disabled/invalid."""
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    if not payments.get("enabled", True):
        return ""
    address = get_wallet_address(config)
    if not address:
        return ""
    note = str(payments.get("payout_note") or "").strip()
    line = f"Payout address (Ethereum / EVM): `{address}`"
    if note:
        line += f" ({note})"
    return line


def _rpc_call(rpc_url: str, method: str, params: list[Any], timeout: int = 20) -> Any:
    resp = http_post_json(
        rpc_url,
        payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=timeout,
    )
    data = resp.data or {}
    if data.get("error"):
        raise RuntimeError(f"RPC error: {data['error']}")
    return data.get("result")


def get_eth_balance(address: str, rpc_urls: list[str] | None = None) -> float:
    """Return native balance in ETH (float). Raises RuntimeError when all RPCs fail."""
    urls = rpc_urls or DEFAULT_RPC_URLS
    errors: list[str] = []
    for url in urls:
        try:
            result = _rpc_call(url, "eth_getBalance", [address, "latest"])
            if isinstance(result, str):
                return int(result, 16) / 10**18
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RuntimeError("ETH balance failed: " + "; ".join(errors))


def get_usdc_balance(
    address: str,
    chain: str = "ethereum",
    rpc_urls: list[str] | None = None,
) -> float:
    """Return USDC balance for the address on the selected chain."""
    token = USDC_CONTRACTS.get(chain.lower())
    if not token:
        raise RuntimeError(f"Unsupported chain: {chain}")
    # balanceOf(address) selector = 0x70a08231 + 32-byte left-padded address
    data_hex = "0x70a08231" + address[2:].lower().rjust(64, "0")
    urls = rpc_urls or DEFAULT_RPC_URLS
    errors: list[str] = []
    for url in urls:
        try:
            result = _rpc_call(url, "eth_call", [{"to": token["address"], "data": data_hex}, "latest"])
            if isinstance(result, str) and result not in {"0x", "0x0"}:
                return int(result, 16) / (10 ** int(token["decimals"]))
            if result in {"0x", "0x0"}:
                return 0.0
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RuntimeError("USDC balance failed: " + "; ".join(errors))


def _notify(config: dict[str, Any], text: str) -> None:
    tg = config.get("telegram", {})
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not tg.get("enabled", True) or not token or not chat_id:
        return
    try:
        send_telegram_message(token=token, chat_id=chat_id, text=text)
    except Exception as e:
        log.warning("Payment Telegram notify failed: %s", e)


def check_payments(config: dict[str, Any], state: Any) -> dict[str, Any]:
    """Check the wallet for new ETH/USDC deposits and alert via Telegram on increases.

    State stores the last seen balances in state.data['payments'].
    Never raises.
    """
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    result: dict[str, Any] = {"enabled": False, "checked": False, "new_payments": [], "errors": []}
    if not payments.get("enabled", True) or not payments.get("monitor", True):
        return result
    address = get_wallet_address(config)
    if not address:
        result["errors"].append("No valid wallet address configured in [payments].")
        return result

    result["enabled"] = True
    chain = str(payments.get("chain") or "ethereum").lower()
    rpc_urls = payments.get("rpc_urls") or DEFAULT_RPC_URLS
    if isinstance(rpc_urls, str):
        rpc_urls = [rpc_urls]

    eth: float | None = None
    usdc: float | None = None
    try:
        eth = get_eth_balance(address, list(rpc_urls))
    except Exception as e:
        result["errors"].append(f"ETH: {e}")
    try:
        usdc = get_usdc_balance(address, chain, list(rpc_urls))
    except Exception as e:
        result["errors"].append(f"USDC: {e}")
    if eth is None and usdc is None:
        return result

    stored = state.data.setdefault("payments", {})
    prev = stored.get(address) or {}
    prev_eth = float(prev.get("eth") or 0.0)
    prev_usdc = float(prev.get("usdc") or 0.0)

    history = list(prev.get("history") or []) if isinstance(prev.get("history"), list) else []
    if eth is not None and eth > prev_eth + 1e-12:
        delta = eth - prev_eth
        msg = f"Payment received: +{delta:.6f} ETH to {address} (balance {eth:.6f} ETH)"
        result["new_payments"].append(msg)
        history.append({"at": utc_now_iso(), "asset": "ETH", "amount": round(delta, 8), "address": address})
        _notify(config, "Bounty Sniper: " + msg)
    if usdc is not None and usdc > prev_usdc + 1e-9:
        delta = usdc - prev_usdc
        msg = f"Payment received: +{delta:.2f} USDC on {chain} to {address} (balance {usdc:.2f} USDC)"
        result["new_payments"].append(msg)
        history.append({"at": utc_now_iso(), "asset": "USDC", "amount": round(delta, 2), "address": address})
        _notify(config, "Bounty Sniper: " + msg)

    stored[address] = {
        "eth": eth if eth is not None else prev_eth,
        "usdc": usdc if usdc is not None else prev_usdc,
        "chain": chain,
        "history": history[-200:],
        "last_checked_at": utc_now_iso(),
    }
    result["checked"] = True
    result["balances"] = {"eth": eth, "usdc": usdc}
    return result
