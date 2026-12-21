from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)


def _age_days(iso_ts: str | None) -> float:
    if not iso_ts:
        return 1e9
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400
    except ValueError:
        return 1e9


def apply_repo_meta(items: list[Opportunity], config: dict[str, Any], state: Any) -> None:
    """Fetch cached repo metadata: skip archived/disabled repos, boost popular repos."""
    cfg = config.get("repo_meta", {}) if isinstance(config.get("repo_meta"), dict) else {}
    if not cfg.get("enabled", True):
        return
    token = str(config.get("github", {}).get("token") or "")
    api_base = str(config.get("github", {}).get("api_base", "https://api.github.com")).rstrip("/")
    cache_days = float(cfg.get("cache_days", 7))
    skip_archived = bool(cfg.get("skip_archived", True))
    min_stars = int(cfg.get("min_stars_bonus", 50))
    max_lookups = int(cfg.get("max_lookups_per_run", 40))
    cache = state.data.setdefault("repo_meta_cache", {})

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "fast-cash-bounty-sniper"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    lookups = 0
    checked_repos: set[str] = set()
    for op in items:
        meta = cache.get(op.repo)
        if not meta or _age_days(meta.get("fetched_at")) > cache_days:
            if lookups >= max_lookups and op.repo not in checked_repos:
                continue
            if lookups >= max_lookups and op.repo not in cache:
                continue
            if op.repo not in checked_repos:
                lookups += 1
                checked_repos.add(op.repo)
                try:
                    data = http_get_json(f"{api_base}/repos/{op.repo}", headers=headers, timeout=15).data or {}
                    meta = {
                        "fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                        "stars": int(data.get("stargazers_count") or 0),
                        "archived": bool(data.get("archived")),
                        "disabled": bool(data.get("disabled")),
                        "fork": bool(data.get("fork")),
                        "pushed_at": data.get("pushed_at"),
                    }
                    cache[op.repo] = meta
                except Exception as e:
                    log.debug("repo meta failed for %s: %s", op.repo, e)
                    cache[op.repo] = {"fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "stars": 0, "archived": False, "disabled": False, "fork": False}
                    meta = cache[op.repo]
        if not meta:
            continue
        if skip_archived and (meta.get("archived") or meta.get("disabled")):
            op.score_breakdown.risk_penalty -= 100
            op.score = op.score_breakdown.total
            op.recommended_action = "skip"
            op.risks = ["Repository is archived or disabled.", *op.risks][:4]
            continue
        if int(meta.get("stars") or 0) >= min_stars:
            if op.score_breakdown.maintainer_trust < 15:
                op.score_breakdown.maintainer_trust += 2
                op.score = op.score_breakdown.total
                op.why_now = [f"Popular repo ({meta.get('stars')} stars).", *op.why_now][:4]
