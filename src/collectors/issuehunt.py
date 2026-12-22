from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "fast-cash-bounty-sniper",
}


def _parse_owner_repo(entry: str) -> tuple[str, str] | None:
    """'owner/repo' -> ('owner', 'repo'). Rejects anything else."""
    text = (entry or "").strip().strip("/")
    parts = text.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


def collect_issuehunt_bounties(config: dict[str, Any]) -> list[Opportunity]:
    """IssueHunt funded GitHub issues (per-repo; IssueHunt has no global endpoint).

    Endpoint: GET {api_base}/apis/pages/repos/show?repositoryOwnerName=X&repositoryName=Y
    Only repos listed in [issuehunt] repos are checked. depositAmount is in cents.
    Ids use the github:owner/repo#number scheme so duplicates with GitHub
    search results merge into one opportunity.
    """
    cfg = config.get("issuehunt", {}) if isinstance(config.get("issuehunt"), dict) else {}
    if not cfg.get("enabled", True):
        return []
    repos = [r for r in (cfg.get("repos") or []) if _parse_owner_repo(str(r))]
    if not repos:
        log.debug("IssueHunt: no repos configured; skipping")
        return []

    api_base = str(cfg.get("api_base", "https://oss.issuehunt.io")).rstrip("/")
    max_repos = int(cfg.get("max_repos_per_run", 10))

    results: list[Opportunity] = []
    rate_limited = False
    for entry in repos[:max_repos]:
        if rate_limited:
            break
        owner, name = _parse_owner_repo(str(entry))  # type: ignore[misc]
        try:
            resp = http_get_json(
                f"{api_base}/apis/pages/repos/show",
                params={"repositoryOwnerName": owner, "repositoryName": name},
                headers=_HEADERS,
                timeout=20,
            )
        except HttpError as e:
            if e.status in {401, 403, 429}:
                log.warning("IssueHunt rate-limited/blocked (HTTP %s) on %s; stopping", e.status, entry)
                rate_limited = True
            else:
                log.warning("IssueHunt fetch failed for %s: %s", entry, e)
            continue
        except Exception as e:
            log.warning("IssueHunt fetch failed for %s: %s", entry, e)
            continue

        data = resp.data if isinstance(resp.data, dict) else {}
        issues = data.get("issues") or []
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            if issue.get("isPullRequest"):
                continue
            if str(issue.get("githubState") or "").lower() != "open":
                continue
            try:
                amount_cents = float(issue.get("depositAmount") or 0)
            except (TypeError, ValueError):
                continue
            if amount_cents <= 0:
                continue  # unfunded issue: no money to chase
            number = issue.get("number")
            if not number:
                continue
            repo = f"{owner}/{name}"
            body = " ".join(str(issue.get("body") or "").split())[:500]
            results.append(
                Opportunity(
                    id=f"github:{repo}#{number}",
                    source="issuehunt",
                    title=str(issue.get("title") or "").strip(),
                    url=f"https://github.com/{repo}/issues/{number}",
                    repo=repo,
                    issue_number=int(number),
                    labels=["bounty", "issuehunt"],
                    bounty_amount_usd=amount_cents / 100.0,
                    currency="USD",
                    created_at=None,
                    updated_at=issue.get("updatedAt"),
                    has_assignee=False,
                    author=issue.get("userName"),
                    body_excerpt=body,
                )
            )

    log.info("IssueHunt: %s funded issues across %s repos", len(results), min(len(repos), max_repos))
    return results