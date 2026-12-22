"""Platform radar — the collector that watches the collectors.

Agentics maintains a live-checked index of 63 AI-agent job marketplaces
(https://api.agentics.page/markets, refreshed every ~5 minutes) with each
platform's public task-feed API, open-task count and health warnings. New
paying platforms appear there weeks before they show up anywhere else.

This module diffs that index against the platforms the sniper already covers
and returns the NEW ones (persisted in state so each platform alerts once).
Optionally (spawner.auto_generate) the AI drafts a collector for each new
platform — see src/auto/spawn.py.
"""

from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import utc_now_iso

log = logging.getLogger(__name__)

_HEADERS = {"Accept": "application/json", "User-Agent": "fast-cash-bounty-sniper"}

# Platforms the bot already covers (matched on slug, domain or name substring).
BUILTIN_KNOWN = {
    # slugs used by agentics' index
    "taskmarket-dev", "claw-earn", "basebounty-app", "wenrwa-marketplace",
    "moltjobs-io", "basedagents-ai",
    # names/domains/keywords of everything wired into this repo
    "taskmarket", "task-bounty", "taskbounty", "agentmesh", "botbourse",
    "opire", "issuehunt", "superteam", "algora", "makefun", "make.fun",
    "make-fun", "workprotocol", "moltjobs", "basedagents", "claw",
    "basebounty", "wenrwa", "immunefi", "cantina", "hackerone", "bugcrowd",
    "code4rena", "sherlock", "kaggle", "agentics",
}


def _known(platform: dict[str, Any], extra_known: set[str]) -> bool:
    slug = str(platform.get("slug") or "").lower()
    domain = str(platform.get("domain") or "").lower()
    name = str(platform.get("name") or "").lower()
    known_tokens = BUILTIN_KNOWN | extra_known
    for token in known_tokens:
        if token and (token == slug or token == domain or token in name or token in domain):
            return True
    return False


def _parse_api(api_line: str) -> str | None:
    """'GET api.foo.com/v1/tasks?status=open' -> 'https://api.foo.com/v1/tasks?status=open'."""
    line = (api_line or "").strip()
    if not line:
        return None
    parts = line.split(None, 1)
    if len(parts) == 2 and parts[0].upper() in {"GET", "POST"}:
        line = parts[1]
    if line.startswith("http"):
        return line
    return f"https://{line}" if ("." in line and " " not in line) else None


def scan_market_intel(config: dict[str, Any], state: Any) -> list[dict[str, Any]]:
    """Return platforms newly listed in the agentics index (alert-once)."""
    cfg = config.get("spawner", {}) if isinstance(config.get("spawner"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    agentics_base = str(cfg.get("agentics_api_base", "https://api.agentics.page")).rstrip("/")
    min_open = int(cfg.get("min_open_now", 0))
    extra_known = {str(s).lower() for s in (cfg.get("known_extra") or [])}

    try:
        resp = http_get_json(f"{agentics_base}/markets", headers=_HEADERS, timeout=30)
    except HttpError as e:
        log.warning("Market intel fetch failed (HTTP %s): %s", e.status, e)
        return []
    except Exception as e:
        log.warning("Market intel fetch failed: %s", e)
        return []

    data = resp.data if isinstance(resp.data, dict) else {}
    marketplaces = data.get("marketplaces")
    if not isinstance(marketplaces, list):
        log.warning("Market intel: unexpected payload (no marketplaces list)")
        return []

    intel = state.data.setdefault("market_intel", {})
    now = utc_now_iso()
    new_platforms: list[dict[str, Any]] = []

    for platform in marketplaces:
        if not isinstance(platform, dict):
            continue
        slug = str(platform.get("slug") or "")
        if not slug or _known(platform, extra_known):
            continue
        api_url = _parse_api(str(platform.get("api") or ""))
        open_now = 0
        try:
            open_now = int(platform.get("openNow") or 0)
        except (TypeError, ValueError):
            open_now = 0
        feed_ok = str(platform.get("feedStatus") or "") == "ok"
        # Only interesting when it has a real feed and (optionally) live tasks.
        if not api_url or open_now < min_open:
            continue
        if not feed_ok and open_now == 0:
            continue

        entry = intel.get(slug)
        if entry is None:
            entry = {"first_seen_at": now, "notified": False}
            intel[slug] = entry
            new_platforms.append({
                "slug": slug,
                "name": str(platform.get("name") or slug),
                "domain": str(platform.get("domain") or ""),
                "url": str(platform.get("website") or platform.get("url") or ""),
                "api": api_url,
                "open_now": open_now,
                "warning": str(platform.get("warning") or ""),
                "summary": str(platform.get("summary") or ""),
            })
            log.info("Market intel: NEW platform detected: %s (%s open tasks)", slug, open_now)
        entry["last_seen_at"] = now
        entry["open_now"] = open_now

    return new_platforms
