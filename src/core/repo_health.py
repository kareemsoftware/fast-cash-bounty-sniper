"""Trap radar: measure whether a repo actually merges outside contributions.

December 2026 research found ~73% of Algora-style bounty issues live in
"honeypot" repos: dozens of open PRs, zero ever merged, maintainers who never
respond. Working those issues burns AI tokens for $0.

For each candidate GitHub repo (cached, bounded per run) this module fetches
two search counts:

  * merged PRs ever   — ``is:pr is:merged``
  * open PRs right now — ``is:pr is:open``

and applies conservative heuristics:

  * open PRs >= honeypot_open_prs AND merged == 0  → strong trap signal (-30)
  * open PRs >= no_merge_open_prs AND merged == 0  → weak trap signal  (-12)
  * merged >= 3                                     → trust bonus (+3)

Runs after ``apply_repo_meta`` (post-scoring) and mutates score/risks the same
way. Failures are never cached, so a rate-limited run retries next cycle.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from src.core.http import http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)


def _age_days(iso_ts: str | None) -> float:
    if not iso_ts:
        return 1e9
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400
    except ValueError:
        return 1e9


def _search_pr_count(repo: str, qualifier: str, api_base: str, headers: dict[str, str]) -> int | None:
    """Return total_count for a PR search, or None on any failure."""
    url = f"{api_base}/search/issues"
    params = {"q": f"repo:{repo} {qualifier}", "per_page": 1}
    try:
        resp = http_get_json(url, params=params, headers=headers, timeout=15, retries=1)
        data = resp.data if isinstance(resp.data, dict) else {}
        return int(data.get("total_count") or 0)
    except Exception as e:
        log.debug("repo health search failed for %s (%s): %s", repo, qualifier, e)
        return None


def _fetch_repo_health(repo: str, api_base: str, headers: dict[str, str]) -> dict[str, Any] | None:
    merged = _search_pr_count(repo, "is:pr is:merged", api_base, headers)
    if merged is None:
        return None  # Rate limit / error: don't cache, retry next run.
    open_prs = _search_pr_count(repo, "is:pr is:open", api_base, headers)
    return {
        "fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "merged_prs": merged,
        "open_prs": open_prs if open_prs is not None else 0,
    }


def apply_repo_health(items: list[Opportunity], config: dict[str, Any], state: Any) -> dict[str, int]:
    """Flag honeypot-pattern repos and reward repos with real merge history."""
    cfg = config.get("repo_health", {}) if isinstance(config.get("repo_health"), dict) else {}
    result = {"checked": 0, "flagged": 0, "trusted": 0}
    if not cfg.get("enabled", True):
        return result

    token = str(config.get("github", {}).get("token") or "")
    api_base = str(config.get("github", {}).get("api_base", "https://api.github.com")).rstrip("/")
    cache_days = float(cfg.get("cache_days", 7))
    max_lookups = int(cfg.get("max_lookups_per_run", 8))
    honeypot_open = int(cfg.get("honeypot_open_prs", 20))
    no_merge_open = int(cfg.get("no_merge_open_prs", 5))
    trust_min = int(cfg.get("trust_merge_min", 3))
    trust_bonus = int(cfg.get("trust_merge_bonus", 6))
    cache = state.data.setdefault("repo_health_cache", {})

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "fast-cash-bounty-sniper"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    # Bounded fresh lookups per run (search API is rate-limited).
    to_fetch: list[str] = []
    seen: set[str] = set()
    for op in items:
        repo = op.repo or ""
        if not repo or "/" not in repo or repo in seen:
            continue
        seen.add(repo)
        meta = cache.get(repo)
        if meta and _age_days(meta.get("fetched_at")) <= cache_days:
            continue
        if len(to_fetch) >= max_lookups:
            break
        to_fetch.append(repo)

    if to_fetch:
        with ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as pool:
            results = list(pool.map(lambda r: (r, _fetch_repo_health(r, api_base, headers)), to_fetch))
        for repo, meta in results:
            if meta is not None:
                cache[repo] = meta

    for op in items:
        meta = cache.get(op.repo or "")
        if not meta:
            continue
        result["checked"] += 1
        merged = int(meta.get("merged_prs") or 0)
        open_prs = int(meta.get("open_prs") or 0)

        if merged == 0 and open_prs >= honeypot_open:
            op.score_breakdown.risk_penalty -= 30
            op.score = op.score_breakdown.total
            op.risks.insert(
                0,
                f"Honeypot pattern: {open_prs} open PRs, none ever merged — payout unlikely.",
            )
            op.risks = op.risks[:4]
            if op.score < 40:
                op.recommended_action = "skip"
            result["flagged"] += 1
        elif merged == 0 and open_prs >= no_merge_open:
            op.score_breakdown.risk_penalty -= 12
            op.score = op.score_breakdown.total
            op.risks.insert(0, f"No merged PRs ever; {open_prs} open PRs waiting on the maintainer.")
            op.risks = op.risks[:4]
            result["flagged"] += 1
        elif merged >= trust_min:
            # A repo that merges outside PRs is the strongest signal that a PR
            # can actually be accepted (and paid). Weight it above a fresh repo.
            op.score_breakdown.maintainer_trust += trust_bonus
            op.score = op.score_breakdown.total
            op.why_now.insert(0, f"Repo has merged {merged} outside PRs before — contributions land here.")
            op.why_now = op.why_now[:4]
            result["trusted"] += 1

    return result
