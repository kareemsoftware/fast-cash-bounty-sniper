from __future__ import annotations

import logging
from typing import Any

from src.ai.client import AiClient
from src.core.http import http_get_json
from src.payments.wallet import get_wallet_address, get_eth_balance

log = logging.getLogger(__name__)


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail}


def run_health_checks(config: dict[str, Any], *, ping_ai: bool = True) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    # 1) Wallet
    wallet = get_wallet_address(config)
    checks.append(_check("payments", bool(wallet), wallet or "No valid wallet address in [payments]"))

    # 2) GitHub
    gh = config.get("github", {})
    token = str(gh.get("write_token") or gh.get("token") or "").strip()
    if not token:
        checks.append(_check("github", False, "No GitHub token (GITHUB_WRITE_TOKEN / GITHUB_TOKEN)."))
    else:
        try:
            user = http_get_json(
                "https://api.github.com/user",
                headers={"Authorization": f"Bearer {token}", "User-Agent": "bounty-sniper-health"},
                timeout=20,
            ).data or {}
            login = user.get("login") or "?"
            checks.append(_check("github", True, f"Authenticated as {login}"))
        except Exception as e:
            checks.append(_check("github", False, f"GitHub auth failed: {e}"))

    # 3) Telegram
    tg = config.get("telegram", {})
    tg_token = str(tg.get("bot_token") or "").strip()
    chat_id = str(tg.get("chat_id") or "").strip()
    if not tg.get("enabled", True):
        checks.append(_check("telegram", True, "Disabled in config"))
    elif not tg_token:
        checks.append(_check("telegram", False, "Missing TELEGRAM_BOT_TOKEN"))
    elif not chat_id:
        checks.append(_check("telegram", False, "Missing TELEGRAM_CHAT_ID"))
    else:
        try:
            body = http_get_json(f"https://api.telegram.org/bot{tg_token}/getMe", timeout=20).data or {}
            username = (body.get("result") or {}).get("username") or "?"
            checks.append(_check("telegram", bool(body.get("ok")), f"Bot @{username}, chat {chat_id}"))
        except Exception as e:
            checks.append(_check("telegram", False, f"Telegram getMe failed: {e}"))

    # 4) AI provider
    ai_cfg = config.get("ai", {})
    if not ai_cfg.get("enabled", True):
        checks.append(_check("ai", True, "Disabled in config"))
    else:
        try:
            client = AiClient.from_config(ai_cfg)
            names = [f"{t.name}:{t.model}" for t in client.targets]
            if not client.available:
                checks.append(_check("ai", False, "No AI provider key found (NVIDIA/Kilo)."))
            elif not ping_ai:
                checks.append(_check("ai", True, "Configured: " + ", ".join(names)))
            else:
                reply = client.copy_with(timeout=60).chat(
                    [{"role": "user", "content": 'Reply with JSON: {"ok": true}'}],
                    max_tokens=1024,
                )
                checks.append(_check("ai", True, f"{reply.provider} ({reply.model}) answered"))
        except Exception as e:
            checks.append(_check("ai", False, f"AI ping failed: {e}"))

    # 5) Ethereum RPC
    if wallet:
        try:
            bal = get_eth_balance(wallet)
            checks.append(_check("rpc", True, f"ETH balance {bal:.6f}"))
        except Exception as e:
            checks.append(_check("rpc", False, f"RPC failed: {e}"))

    # 6) Auto mode readiness
    auto_cfg = config.get("auto", {})
    if auto_cfg.get("enabled", False):
        checks.append(
            _check(
                "auto",
                bool(token),
                f"enabled | max_actions_per_run={auto_cfg.get('max_actions_per_run', 1)} "
                f"max_claims_per_day={auto_cfg.get('max_claims_per_day', 3)} "
                f"min_score_auto={auto_cfg.get('min_score_auto', 60)}",
            )
        )
    else:
        checks.append(_check("auto", True, "Off (enable with --auto or AUTO_ENABLED=true)"))

    return checks
