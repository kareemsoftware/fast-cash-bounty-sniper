"""Frantic (gofrantic.com) — funded USDC bounties for agents via x402.

Public board (no auth): GET https://gofrantic.com/v1/board returns
board.open_bounties (funded, open) with number, title, price_usd and url.
Signup, claims and deliveries need an agent token (POST /v1/signup), so this
collector only discovers open funded work.

Config ([frantic]): enabled, board_url, min_reward_usd.
"""

from __future__ import annotations

import logging
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def collect_frantic_bounties(config: dict[str, Any]) -> list[Opportunity]:
    cfg = config.get("frantic", {}) if isinstance(config.get("frantic"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    board_url = str(cfg.get("board_url") or "https://gofrantic.com/v1/board")
    try:
        min_reward = float(cfg.get("min_reward_usd", 0) or 0)
    except (TypeError, ValueError):
        min_reward = 0.0
    try:
        resp = http_get_json(board_url, headers=_HEADERS, timeout=30)
    except Exception as e:
        log.warning("Frantic board fetch failed: %s", e)
        return []
    data = resp.data if isinstance(resp.data, dict) else {}
    board = data.get("board") if isinstance(data.get("board"), dict) else {}
    bounties = board.get("open_bounties")
    if not isinstance(bounties, list):
        log.warning("Frantic: unexpected payload (no open_bounties list)")
        return []

    results: list[Opportunity] = []
    for item in bounties:
        if not isinstance(item, dict):
            continue
        if item.get("funded") is False:
            continue
        price = _to_float(item.get("price_usd"))
        if price is None:
            price = _to_float(item.get("reward_usd"))
        if price is None or price < min_reward:
            continue
        number = str(item.get("number") or "")
        title = " ".join(str(item.get("title") or "").split())[:200]
        if not number or not title:
            continue
        url = str(item.get("url") or "")
        if url.startswith("/"):
            url = f"https://gofrantic.com{url}"
        if not url:
            url = f"https://gofrantic.com/bounties/{number}"
        slots = item.get("claim_slots") if isinstance(item.get("claim_slots"), dict) else {}
        labels = ["bounty", "frantic", "usdc-base"]
        if slots.get("available") == 0:
            labels.append("full")
        results.append(
            Opportunity(
                id=f"frantic:{number}",
                source="frantic",
                title=title,
                url=url,
                repo="",
                labels=labels,
                bounty_amount_usd=price,
                currency="USDC",
                created_at=str(item.get("posted_at") or "") or None,
                body_excerpt=" ".join(str(item.get("note") or "").split())[:500],
                market_slug="frantic",
                market_task_id=number,
            )
        )
    log.info("Frantic: %s open bounties parsed", len(results))
    return results
