from __future__ import annotations

import logging
import re
from typing import Any

from src.core.http import HttpError, http_get_json, http_post_json
from src.core.models import utc_now_iso
from src.notify.telegram import send_telegram_message

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported networks / contracts
# ---------------------------------------------------------------------------
# Public RPC endpoints (no API key needed). Calls are tried in order and any
# failure is recorded; one dead public node never stops the other networks.
DEFAULT_RPC_URLS = [
    "https://ethereum-rpc.publicnode.com",
    "https://eth.llamarpc.com",
    "https://cloudflare-eth.com",
]

EVM_CHAINS: dict[str, dict[str, Any]] = {
    "ethereum": {
        "native": "ETH",
        "rpc_urls": DEFAULT_RPC_URLS,
        "usdc": {"address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "decimals": 6},
        "usdt": {"address": "0xdAC17F958D2ee523a2206206994597C13D831ec7", "decimals": 6},
    },
    "base": {
        "native": "ETH",
        "rpc_urls": ["https://base-rpc.publicnode.com", "https://mainnet.base.org"],
        "usdc": {"address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "decimals": 6},
        # Bridged Tether USD on Base (BaseScan-verified, 6 decimals).
        "usdt": {"address": "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2", "decimals": 6},
    },
    "polygon": {
        "native": "POL",
        "rpc_urls": ["https://polygon-bor-rpc.publicnode.com", "https://polygon-rpc.com"],
        "usdc": {"address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", "decimals": 6},
        "usdt": {"address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F", "decimals": 6},
    },
    "arbitrum": {
        "native": "ETH",
        "rpc_urls": ["https://arbitrum-one-rpc.publicnode.com", "https://arb1.arbitrum.io/rpc"],
        "usdc": {"address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "decimals": 6},
        "usdt": {"address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", "decimals": 6},
    },
    "optimism": {
        "native": "ETH",
        "rpc_urls": ["https://optimism-rpc.publicnode.com", "https://mainnet.optimism.io"],
        "usdc": {"address": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85", "decimals": 6},
        "usdt": {"address": "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58", "decimals": 6},
    },
    "bsc": {
        "native": "BNB",
        "rpc_urls": ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.binance.org"],
        "usdc": {"address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", "decimals": 18},
        "usdt": {"address": "0x55d398326f99059fF775485246999027B3197955", "decimals": 18},
    },
    "avalanche": {
        "native": "AVAX",
        "rpc_urls": ["https://avalanche-c-chain-rpc.publicnode.com", "https://api.avax.network/ext/bc/C/rpc"],
        "usdc": {"address": "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E", "decimals": 6},
        # Native Tether USD on Avalanche C-Chain (Tether-published address, 6 decimals).
        "usdt": {"address": "0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7", "decimals": 6},
    },
}

# Backward-compatible alias used by older callers/tests.
USDC_CONTRACTS: dict[str, dict[str, Any]] = {
    name: cfg["usdc"] for name, cfg in EVM_CHAINS.items() if cfg.get("usdc")
}
USDT_CONTRACTS: dict[str, dict[str, Any]] = {
    name: cfg["usdt"] for name, cfg in EVM_CHAINS.items() if cfg.get("usdt")
}

USDT_TRC20_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
USDT_SPL_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDC_SPL_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

TRON_API_URL = "https://api.trongrid.io"
SOLANA_RPC_URLS = [
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
]
# Backward-compatible alias for older callers.
SOLANA_RPC_URL = SOLANA_RPC_URLS[0]
# Solana's public RPC rejects browser-like UAs without full browser headers.
_SOLANA_HEADERS = {"User-Agent": "bounty-sniper/1.0"}
BITCOIN_API_URL = "https://mempool.space/api"

DEFAULT_MONITOR_NETWORKS = [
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
]

# Address groups shown in payout blocks. Each line is explicit about which
# networks/coins the address supports so a payer never sends to the wrong rail.
_ADDRESS_LABELS: dict[str, str] = {
    "evm": "EVM — ETH / BNB / POL / AVAX / USDT / USDC (Ethereum, BNB Chain, Polygon, Arbitrum, Optimism, Base, Avalanche)",
    "tron": "Tron — USDT-TRC20 / TRX",
    "sol": "Solana — SOL / USDT-SPL / USDC-SPL",
    "sol_extra": "Solana (additional address) — SOL / USDT-SPL / USDC-SPL",
    "btc": "Bitcoin — BTC (native SegWit)",
    "btc_legacy": "Bitcoin — BTC (legacy P2PKH)",
    "btc_taproot": "Bitcoin — BTC (Taproot)",
    "ltc": "Litecoin — LTC (native SegWit)",
    "ltc_legacy": "Litecoin — LTC (legacy P2PKH)",
    "doge": "Dogecoin — DOGE",
}
_PRIMARY_ADDRESS_KEYS = ("evm", "tron", "sol", "sol_extra", "btc", "ltc", "doge")

_RAIL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "evm": ("evm", "eth", "ethereum", "erc20", "usdt-erc20", "usdc", "bep20", "bsc", "bnb", "polygon", "arbitrum", "optimism", "base", "avax", "avalanche", "matic", "pol"),
    "tron": ("tron", "trx", "trc20", "usdt-trc20"),
    "sol": ("sol", "solana", "spl", "usdt-sol", "usdc-sol"),
    "btc": ("btc", "bitcoin"),
    "ltc": ("ltc", "litecoin"),
    "doge": ("doge", "dogecoin"),
}

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BTC_RE = re.compile(r"^(bc1[ac-hj-np-z02-9]{11,87}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})$")
_TRON_RE = re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$")
_SOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_RAIL_ADDRESS_RE: dict[str, re.Pattern[str]] = {
    "evm": _ADDRESS_RE,
    "tron": _TRON_RE,
    "sol": _SOL_RE,
    "sol_extra": _SOL_RE,
    "btc": re.compile(r"^bc1[ac-hj-np-z02-9]{11,87}$"),
    "btc_legacy": re.compile(r"^[13][a-km-zA-HJ-NP-Z1-9]{25,34}$"),
    "btc_taproot": re.compile(r"^bc1p[ac-hj-np-z02-9]{11,87}$"),
    "ltc": re.compile(r"^ltc1[ac-hj-np-z02-9]{11,87}$"),
    "ltc_legacy": re.compile(r"^[LM3][a-km-zA-HJ-NP-Z1-9]{25,34}$"),
    "doge": re.compile(r"^[DA9][a-km-zA-HJ-NP-Z1-9]{25,34}$"),
}


def is_valid_address(address: str) -> bool:
    return bool(_ADDRESS_RE.fullmatch((address or "").strip()))


def is_valid_rail_address(rail: str, address: str) -> bool:
    pattern = _RAIL_ADDRESS_RE.get(str(rail or "").strip().lower())
    return bool(pattern and pattern.fullmatch(str(address or "").strip()))


def get_wallet_address(config: dict[str, Any]) -> str:
    """Return the primary EVM payout address (backward-compatible)."""
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    address = str(payments.get("wallet_address") or "").strip()
    if not is_valid_address(address):
        addresses = payments.get("addresses") if isinstance(payments.get("addresses"), dict) else {}
        address = str(addresses.get("evm") or "").strip()
    return address if is_valid_address(address) else ""


def get_payment_addresses(config: dict[str, Any]) -> dict[str, str]:
    """Return every configured public payout address keyed by rail.

    Only syntactically valid addresses for known rails are returned, so a
    malformed value can never be pasted into a public claim/PR comment.
    """
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    out: dict[str, str] = {}
    raw = payments.get("addresses")
    if isinstance(raw, dict):
        for key, value in raw.items():
            rail = str(key).strip().lower()
            text = str(value or "").strip()
            if is_valid_rail_address(rail, text):
                out[rail] = text
    legacy = str(payments.get("wallet_address") or "").strip()
    if is_valid_address(legacy):
        out.setdefault("evm", legacy)
    return out


def get_primary_payment_address(config: dict[str, Any]) -> str:
    """Primary address used as the state key (EVM when available, else first rail)."""
    addresses = get_payment_addresses(config)
    return addresses.get("evm") or next(iter(addresses.values()), "")


def format_payout_line(config: dict[str, Any], rails: set[str] | list[str] | tuple[str, ...] | None = None) -> str:
    """Return payout address block, optionally filtered to requested rails.

    ``rails=None`` returns every configured primary rail (professional default).
    Passing an explicit rail set (e.g. ``{"btc"}`` or ``{"usdt-trc20"}``) returns
    only the matching address lines so we never append an ETH address to a repo
    that only pays via another rail. Returns '' when payments are disabled or no
    valid address is configured.
    """
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    if not payments.get("enabled", True):
        return ""
    addresses = get_payment_addresses(config)
    if not addresses:
        return ""

    selected: list[str] = []
    if rails is None:
        selected = [k for k in _PRIMARY_ADDRESS_KEYS if addresses.get(k)]
    else:
        wanted = {str(r or "").strip().lower() for r in rails if str(r or "").strip()}
        if not wanted:
            return ""
        include_tron = bool(wanted & set(_RAIL_KEYWORDS["tron"]))
        include_sol = bool(wanted & set(_RAIL_KEYWORDS["sol"]))
        include_btc = bool(wanted & set(_RAIL_KEYWORDS["btc"]))
        include_ltc = bool(wanted & set(_RAIL_KEYWORDS["ltc"]))
        include_doge = bool(wanted & set(_RAIL_KEYWORDS["doge"]))
        include_evm = bool(wanted & set(_RAIL_KEYWORDS["evm"]))
        # Bare "usdt"/"usdc" means every supported network for that stablecoin;
        # generic "crypto" means every configured primary rail.
        if "crypto" in wanted:
            include_evm = include_tron = include_sol = include_btc = include_ltc = include_doge = True
        if "usdt" in wanted:
            include_evm = include_tron = include_sol = True
        if "usdc" in wanted:
            include_evm = include_sol = True
        if include_evm and addresses.get("evm"):
            selected.append("evm")
        if include_tron and addresses.get("tron"):
            selected.append("tron")
        if include_sol and addresses.get("sol"):
            selected.append("sol")
        if include_sol and addresses.get("sol_extra"):
            selected.append("sol_extra")
        if include_btc and addresses.get("btc"):
            selected.append("btc")
        if include_ltc and addresses.get("ltc"):
            selected.append("ltc")
        if include_doge and addresses.get("doge"):
            selected.append("doge")
        # Specific BTC/LTC format requests.
        for key in ("btc_legacy", "btc_taproot", "ltc_legacy"):
            if key in wanted and addresses.get(key):
                selected.append(key)
    # Preserve configured order, de-duplicate.
    selected = list(dict.fromkeys(selected))
    if not selected:
        return ""

    lines: list[str] = []
    for key in selected:
        label = _ADDRESS_LABELS.get(key, key.upper())
        lines.append(f"Payout address ({label}): `{addresses[key]}`")
    note = str(payments.get("payout_note") or "").strip()
    if note and rails is None:
        lines.append(f"Payment methods: {note}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# EVM balance checks
# ---------------------------------------------------------------------------
def _rpc_call(rpc_url: str, method: str, params: list[Any], timeout: int = 20) -> Any:
    resp = http_post_json(
        rpc_url,
        payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=timeout,
    )
    data = resp.data or {}
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"RPC error: {data['error']}")
    return data.get("result") if isinstance(data, dict) else None


def _urls_or_default(rpc_urls: list[str] | None, chain: str) -> list[str]:
    if rpc_urls:
        return list(rpc_urls)
    cfg = EVM_CHAINS.get(chain.lower()) or {}
    return list(cfg.get("rpc_urls") or DEFAULT_RPC_URLS)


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


def _get_evm_native_balance(address: str, chain: str, rpc_urls: list[str] | None = None) -> float:
    if chain.lower() == "ethereum":
        return get_eth_balance(address, _urls_or_default(rpc_urls, chain))
    urls = _urls_or_default(rpc_urls, chain)
    errors: list[str] = []
    for url in urls:
        try:
            result = _rpc_call(url, "eth_getBalance", [address, "latest"])
            if isinstance(result, str):
                return int(result, 16) / 10**18
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RuntimeError(f"{chain} native balance failed: " + "; ".join(errors))


def _erc20_balance(address: str, token: dict[str, Any], chain: str, rpc_urls: list[str] | None = None) -> float:
    # balanceOf(address) selector = 0x70a08231 + 32-byte left-padded address
    data_hex = "0x70a08231" + address[2:].lower().rjust(64, "0")
    urls = _urls_or_default(rpc_urls, chain)
    errors: list[str] = []
    for url in urls:
        try:
            result = _rpc_call(url, "eth_call", [{"to": token["address"], "data": data_hex}, "latest"])
            if isinstance(result, str):
                if result in {"0x", "0x0"}:
                    return 0.0
                return int(result, 16) / (10 ** int(token["decimals"]))
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RuntimeError(f"{chain} token balance failed: " + "; ".join(errors))


def get_usdc_balance(
    address: str,
    chain: str = "ethereum",
    rpc_urls: list[str] | None = None,
) -> float:
    """Return USDC balance for the address on the selected EVM chain."""
    token = USDC_CONTRACTS.get(chain.lower())
    if not token:
        raise RuntimeError(f"Unsupported USDC chain: {chain}")
    return _erc20_balance(address, token, chain, rpc_urls)


def get_usdt_balance(
    address: str,
    chain: str = "ethereum",
    rpc_urls: list[str] | None = None,
) -> float:
    """Return USDT balance for the EVM address on the selected chain."""
    token = USDT_CONTRACTS.get(chain.lower())
    if not token:
        raise RuntimeError(f"Unsupported USDT chain: {chain}")
    return _erc20_balance(address, token, chain, rpc_urls)


# ---------------------------------------------------------------------------
# Tron / Solana / Bitcoin balance checks
# ---------------------------------------------------------------------------
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(text: str) -> bytes:
    num = 0
    for ch in text:
        idx = _B58.find(ch)
        if idx < 0:
            raise ValueError("invalid base58 character")
        num = num * 58 + idx
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\x00" * pad + raw


def _tron_hex41(address: str) -> str:
    raw = _b58decode(address)
    if len(raw) != 25:
        raise ValueError("invalid Tron address length")
    payload = raw[:21]
    if payload[0] != 0x41:
        raise ValueError("invalid Tron address prefix")
    return payload.hex()


def _tron_hex20(address: str) -> str:
    return _tron_hex41(address)[2:]


def get_tron_balances(address: str, api_url: str = TRON_API_URL, timeout: int = 25) -> dict[str, float]:
    """Return TRX and USDT-TRC20 balances for a Tron address."""
    owner = _tron_hex41(address)
    out: dict[str, float] = {}

    resp = http_post_json(
        f"{api_url.rstrip('/')}/wallet/getaccount",
        payload={"address": owner, "visible": False},
        timeout=timeout,
    )
    data = resp.data if isinstance(resp.data, dict) else {}
    try:
        out["TRX"] = float(int(data.get("balance") or 0)) / 1_000_000
    except (TypeError, ValueError):
        out["TRX"] = 0.0

    usdt_contract = _tron_hex41(USDT_TRC20_CONTRACT)
    param = _tron_hex20(address).rjust(64, "0")
    resp2 = http_post_json(
        f"{api_url.rstrip('/')}/wallet/triggerconstantcontract",
        payload={
            "owner_address": owner,
            "contract_address": usdt_contract,
            "function_selector": "balanceOf(address)",
            "parameter": param,
            "visible": False,
        },
        timeout=timeout,
    )
    data2 = resp2.data if isinstance(resp2.data, dict) else {}
    results = data2.get("constant_result") or []
    if results:
        try:
            out["USDT"] = int(str(results[0]), 16) / 1_000_000
        except (TypeError, ValueError):
            out["USDT"] = 0.0
    else:
        out["USDT"] = 0.0
    return out


def _sol_rpc(url: str, method: str, params: list[Any], timeout: int = 25) -> Any:
    resp = http_post_json(
        url,
        payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=_SOLANA_HEADERS,
        timeout=timeout,
    )
    data = resp.data if isinstance(resp.data, dict) else {}
    if data.get("error"):
        raise RuntimeError(f"Solana RPC error: {data['error']}")
    return data.get("result")


def _sol_token_balance(address: str, mint: str, rpc_url: str, timeout: int = 25) -> float:
    result = _sol_rpc(
        rpc_url,
        "getTokenAccountsByOwner",
        [address, {"mint": mint}, {"encoding": "jsonParsed"}],
        timeout=timeout,
    )
    total = 0.0
    for item in (result or {}).get("value") or []:
        try:
            amount = item["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(amount.get("uiAmount") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
    return total


def get_solana_balances(
    address: str, rpc_url: str | None = None, timeout: int = 25
) -> dict[str, float]:
    """Return SOL, USDT-SPL and USDC-SPL balances for a Solana address."""
    urls = [rpc_url] if rpc_url else list(SOLANA_RPC_URLS)
    errors: list[str] = []
    for url in urls:
        try:
            result = _sol_rpc(url, "getBalance", [address], timeout=timeout)
            lamports = (
                int((result or {}).get("value") or 0)
                if isinstance(result, dict)
                else int(result or 0)
            )
            return {
                "SOL": lamports / 1_000_000_000,
                "USDT": _sol_token_balance(address, USDT_SPL_MINT, url, timeout=timeout),
                "USDC": _sol_token_balance(address, USDC_SPL_MINT, url, timeout=timeout),
            }
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RuntimeError("Solana balance failed: " + "; ".join(errors))


def get_bitcoin_balance(address: str, api_url: str = BITCOIN_API_URL, timeout: int = 25) -> float:
    """Return confirmed + mempool BTC balance via mempool.space-compatible API."""
    resp = http_get_json(f"{api_url.rstrip('/')}/address/{address}", timeout=timeout)
    data = resp.data if isinstance(resp.data, dict) else {}
    sats = 0
    for key in ("chain_stats", "mempool_stats"):
        stats = data.get(key) or {}
        try:
            sats += int(stats.get("funded_txo_sum") or 0) - int(stats.get("spent_txo_sum") or 0)
        except (TypeError, ValueError):
            continue
    return sats / 100_000_000


# ---------------------------------------------------------------------------
# Payment polling + reconciliation
# ---------------------------------------------------------------------------
EVM_NETWORKS = set(EVM_CHAINS)


def _fetch_network_balances(
    network: str,
    addresses: dict[str, str],
    rpc_urls: list[str] | None,
) -> dict[str, float]:
    """Fetch all tracked asset balances for one network. Raises on failure."""
    network = network.lower()
    if network == "ethereum":
        address = addresses.get("evm") or ""
        if not is_valid_address(address):
            return {}
        urls = rpc_urls or DEFAULT_RPC_URLS
        balances: dict[str, float] = {}
        errors: list[str] = []
        for asset, fn in (
            ("ETH", lambda: get_eth_balance(address, urls)),
            ("USDC", lambda: get_usdc_balance(address, "ethereum", urls)),
            ("USDT", lambda: get_usdt_balance(address, "ethereum", urls)),
        ):
            try:
                balances[asset] = fn()
            except Exception as e:
                errors.append(f"{asset}: {e}")
        if not balances:
            raise RuntimeError("; ".join(errors) or "all Ethereum checks failed")
        if errors:
            log.warning("Partial Ethereum balance check: %s", "; ".join(errors))
        return balances
    if network in EVM_NETWORKS:
        address = addresses.get("evm") or ""
        if not is_valid_address(address):
            return {}
        cfg = EVM_CHAINS[network]
        urls = _urls_or_default(rpc_urls, network)
        balances = {}
        errors = []
        checks: list[tuple[str, Any]] = [
            (cfg["native"], lambda: _get_evm_native_balance(address, network, urls)),
        ]
        if cfg.get("usdc"):
            checks.append(("USDC", lambda: _erc20_balance(address, cfg["usdc"], network, urls)))
        if cfg.get("usdt"):
            checks.append(("USDT", lambda: _erc20_balance(address, cfg["usdt"], network, urls)))
        for asset, fn in checks:
            try:
                balances[asset] = fn()
            except Exception as e:
                errors.append(f"{asset}: {e}")
        if not balances:
            raise RuntimeError("; ".join(errors) or f"all {network} checks failed")
        if errors:
            log.warning("Partial %s balance check: %s", network, "; ".join(errors))
        return balances
    if network == "tron":
        address = addresses.get("tron") or ""
        if not _TRON_RE.fullmatch(address):
            return {}
        return get_tron_balances(address)
    if network == "solana":
        address = addresses.get("sol") or ""
        if not _SOL_RE.fullmatch(address):
            return {}
        return get_solana_balances(address)
    if network == "bitcoin":
        address = addresses.get("btc") or ""
        if not _BTC_RE.fullmatch(address):
            return {}
        return {"BTC": get_bitcoin_balance(address)}
    return {}


def _notify(config: dict[str, Any], text: str) -> bool:
    """Send a payment Telegram alert. Returns False only when a configured
    Telegram delivery actually failed (so confirmations can be retried)."""
    tg = config.get("telegram", {})
    token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not tg.get("enabled", True) or not token or not chat_id:
        return True
    try:
        send_telegram_message(token=token, chat_id=chat_id, text=text)
        return True
    except Exception as e:
        log.warning("Payment Telegram notify failed: %s", e)
        return False


def _next_receipt_id(receipts: list[dict[str, Any]]) -> str:
    used = {str(r.get("id")) for r in receipts if isinstance(r, dict)}
    n = len(receipts) + 1
    while f"rcv_{n:06d}" in used:
        n += 1
    return f"rcv_{n:06d}"


def _reconcile_payouts(
    state: Any, asset: str, amount: float, network: str, receipt_id: str = ""
) -> list[str]:
    """Mark pending cash expected payouts as paid when a stablecoin deposit matches.

    Credits entries (``currency == 'credits'`` / no ``amount_usd``) are never
    touched: platform credits are not withdrawable cash.
    """
    if asset.upper() not in {"USDT", "USDC"} or amount <= 0:
        return []
    payouts = state.data.get("expected_payouts") or []
    if not isinstance(payouts, list):
        return []
    budget = float(amount)
    matched: list[str] = []
    for payout in payouts:
        if not isinstance(payout, dict) or payout.get("paid_confirmed"):
            continue
        currency = str(payout.get("currency") or "USD").upper()
        if currency in {"CREDITS", "CC"}:
            continue
        try:
            usd = float(payout.get("amount_usd") or 0)
        except (TypeError, ValueError):
            continue
        if usd <= 0 or usd > budget + 0.01:
            continue
        payout["paid_confirmed"] = True
        payout["paid_at"] = utc_now_iso()
        payout["paid_via"] = "onchain"
        payout["payment_asset"] = asset.upper()
        payout["payment_network"] = network
        payout["payment_amount"] = round(usd, 2)
        if receipt_id:
            payout["payment_receipt_id"] = receipt_id
        budget -= usd
        matched.append(str(payout.get("id") or ""))
        if budget <= 0.009:
            break
    return matched


def check_payments(config: dict[str, Any], state: Any) -> dict[str, Any]:
    """Check primary payout addresses and any extra Solana payout address."""
    result = _check_payments_for_primary(config, state)
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    if not payments.get("enabled", True) or not payments.get("monitor", True):
        return result
    addresses = get_payment_addresses(config)
    extra_sol = addresses.get("sol_extra") or ""
    if not extra_sol or extra_sol == addresses.get("sol"):
        return result
    raw_networks = payments.get("monitor_networks") or DEFAULT_MONITOR_NETWORKS
    if isinstance(raw_networks, str):
        raw_networks = [n.strip() for n in raw_networks.split(",") if n.strip()]
    networks = [str(n).strip().lower() for n in raw_networks if str(n).strip()]
    if "solana" not in networks:
        return result
    # Reuse the full receipt/reconciliation flow with the extra address as primary.
    extra_cfg = dict(config)
    extra_payments = dict(payments)
    extra_payments["addresses"] = {"sol": extra_sol}
    extra_payments["wallet_address"] = ""
    extra_payments["monitor_networks"] = ["solana"]
    extra_cfg["payments"] = extra_payments
    extra_result = _check_payments_for_primary(extra_cfg, state)
    result["enabled"] = result.get("enabled") or extra_result.get("enabled")
    result["checked"] = result.get("checked") or extra_result.get("checked")
    for key in ("new_payments", "confirmed_payments", "reconciled", "errors"):
        result.setdefault(key, []).extend(extra_result.get(key) or [])
    return result


def _check_payments_for_primary(config: dict[str, Any], state: Any) -> dict[str, Any]:
    """Check all configured payout addresses for new deposits and confirm receipts.

    Every balance increase creates a balance-confirmed receipt in
    ``state.data['received_payments']`` and sends a Telegram confirmation
    (failed confirmations are retried on later runs). Stablecoin receipts are
    reconciled against pending cash ``expected_payouts`` and linked via
    ``payment_receipt_id``. State stores the last seen per-network balances in
    ``state.data['payments']`` keyed by wallet address (EVM primary, or first
    configured address). Legacy top-level ``eth``/``usdc`` fields are still
    written for compatibility. Never raises.
    """
    payments = config.get("payments", {}) if isinstance(config.get("payments"), dict) else {}
    result: dict[str, Any] = {
        "enabled": False,
        "checked": False,
        "new_payments": [],
        "confirmed_payments": [],
        "reconciled": [],
        "errors": [],
    }
    if not payments.get("enabled", True) or not payments.get("monitor", True):
        return result

    addresses = get_payment_addresses(config)
    if not addresses:
        result["errors"].append("No valid payout addresses configured in [payments].")
        return result
    primary_key = addresses.get("evm") or next(iter(addresses.values()))
    result["enabled"] = True

    raw_networks = payments.get("monitor_networks") or DEFAULT_MONITOR_NETWORKS
    if isinstance(raw_networks, str):
        raw_networks = [n.strip() for n in raw_networks.split(",") if n.strip()]
    networks = [str(n).strip().lower() for n in raw_networks if str(n).strip()]
    rpc_urls = payments.get("rpc_urls") or []
    if isinstance(rpc_urls, str):
        rpc_urls = [rpc_urls]
    rpc_urls = list(rpc_urls)

    stored = state.data.setdefault("payments", {})
    receipts = state.data.setdefault("received_payments", [])
    if not isinstance(receipts, list):
        receipts = []
        state.data["received_payments"] = receipts
    prev = stored.get(primary_key) or {}
    prev_networks = prev.get("networks") if isinstance(prev.get("networks"), dict) else {}
    prev_eth = float(prev.get("eth") or 0.0)
    prev_usdc = float(prev.get("usdc") or 0.0)
    history = list(prev.get("history") or []) if isinstance(prev.get("history"), list) else []

    current_networks: dict[str, dict[str, float]] = {}
    checked_any = False
    for network in networks:
        try:
            balances = _fetch_network_balances(network, addresses, rpc_urls or None)
        except Exception as e:
            result["errors"].append(f"{network}: {e}")
            # Preserve last known balances so a temporary RPC outage never
            # looks like a balance drop and re-triggers an alert later.
            if network in prev_networks:
                current_networks[network] = dict(prev_networks[network])
            continue
        if not balances:
            continue
        checked_any = True
        prev_balances = prev_networks.get(network)
        if not isinstance(prev_balances, dict):
            if network == "ethereum":
                prev_balances = {"ETH": prev_eth, "USDC": prev_usdc, "USDT": 0.0}
            else:
                prev_balances = {}
        # Keep last-known values for assets we could not read this round (partial RPC failure).
        for prev_asset, prev_value in prev_balances.items():
            try:
                balances.setdefault(prev_asset, float(prev_value or 0))
            except (TypeError, ValueError):
                continue
        current_networks[network] = balances
        for asset, balance in balances.items():
            try:
                before = float(prev_balances.get(asset) or 0.0)
            except (TypeError, ValueError):
                before = 0.0
            if balance <= before + (1e-9 if asset in {"USDT", "USDC", "BTC"} else 1e-12):
                continue
            delta = balance - before
            unit = 2 if asset in {"USDT", "USDC"} else 6
            addr_key = (
                "evm"
                if network in EVM_NETWORKS
                else {"solana": "sol", "bitcoin": "btc"}.get(network, network)
            )
            receipt_id = _next_receipt_id(receipts)
            addr = addresses.get(addr_key) or primary_key
            matched = _reconcile_payouts(state, asset, delta, network, receipt_id=receipt_id)
            msg = (
                f"✅ Payment confirmed: +{delta:.{unit}f} {asset} on {network} "
                f"(new balance {balance:.{unit}f} {asset})"
            )
            if matched:
                msg += " | Confirmed payout(s): " + ", ".join(matched)
            else:
                msg += " | No pending expected payout matched"
            receipt = {
                "id": receipt_id,
                "status": "confirmed",
                "confirmed": True,
                "confirmation_method": "balance_increase",
                "received_at": utc_now_iso(),
                "asset": asset,
                "amount": round(delta, 8),
                "previous_balance": round(before, 8),
                "balance_after": round(balance, 8),
                "network": network,
                "address": addr,
                "matched_payouts": list(matched),
                "notified": False,
                "message": msg,
            }
            receipts.append(receipt)
            if len(receipts) > 500:
                del receipts[:-500]
            history.append(
                {
                    "at": receipt["received_at"],
                    "asset": asset,
                    "amount": round(delta, 8),
                    "network": network,
                    "address": addr,
                    "receipt_id": receipt_id,
                    "confirmed": True,
                    "matched_payouts": list(matched),
                }
            )
            result["new_payments"].append(msg)
            result["confirmed_payments"].append(receipt)
            result["reconciled"].extend(matched)
            delivered = _notify(config, "Bounty Sniper: " + msg)
            receipt["notified"] = delivered is not False
            if receipt["notified"]:
                receipt["notified_at"] = utc_now_iso()

    # Retry confirmation alerts whose Telegram delivery failed on an earlier run.
    current_ids = {str(r.get("id")) for r in result["confirmed_payments"]}
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        if receipt.get("notified") is not False or str(receipt.get("id")) in current_ids:
            continue
        if _notify(config, "Bounty Sniper: " + str(receipt.get("message") or "Payment confirmed")) is not False:
            receipt["notified"] = True
            receipt["notified_at"] = utc_now_iso()
            result["retried_notifications"] = int(result.get("retried_notifications", 0)) + 1

    if checked_any:
        eth_val = current_networks.get("ethereum", {}).get("ETH")
        usdc_val = current_networks.get("ethereum", {}).get("USDC")
        stored[primary_key] = {
            "eth": eth_val if eth_val is not None else prev_eth,
            "usdc": usdc_val if usdc_val is not None else prev_usdc,
            "networks": current_networks,
            "history": history[-500:],
            "last_checked_at": utc_now_iso(),
        }
        result["checked"] = True
        result["balances"] = {
            "eth": eth_val,
            "usdc": usdc_val,
            "networks": current_networks,
        }
    return result
