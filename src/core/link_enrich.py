from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_post_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)

# closedByPullRequestsReferences = pull requests linked to this issue as closing
# references (open ones by default). A non-zero count means competitors exist.
_QUERY = """
query IssueLinkedPRs($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences {
        totalCount
      }
    }
  }
}
"""


def _is_github_repo(repo: str) -> bool:
    parts = (repo or "").split("/")
    return len(parts) == 2 and bool(parts[0]) and bool(parts[1])


def enrich_linked_prs(items: list[Opportunity], config: dict[str, Any]) -> int:
    """Fill linked_pr_count for GitHub opportunities via the GraphQL API.

    Requires a GitHub token (env GITHUB_TOKEN). Token-gated and bounded by
    [link_enrich] max_lookups_per_run. Never raises; stops on auth/rate-limit.
    Returns the number of opportunities updated.
    """
    cfg = config.get("link_enrich", {}) if isinstance(config.get("link_enrich"), dict) else {}
    if not cfg.get("enabled", True):
        return 0
    gh_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    token = str(gh_cfg.get("token") or "").strip()
    if not token:
        return 0
    max_lookups = int(cfg.get("max_lookups_per_run", 10))
    api_base = str(gh_cfg.get("api_base", "https://api.github.com")).rstrip("/") + "/graphql"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "fast-cash-bounty-sniper",
    }

    candidates = [
        op
        for op in items
        if op.issue_number and _is_github_repo(op.repo) and "superteam" not in op.source
    ][:max_lookups]
    if not candidates:
        return 0

    updated = 0
    for op in candidates:
        owner, name = op.repo.split("/", 1)
        try:
            resp = http_post_json(
                api_base,
                payload={
                    "query": _QUERY,
                    "variables": {"owner": owner, "name": name, "number": int(op.issue_number)},
                },
                headers=headers,
                timeout=20,
            )
        except HttpError as e:
            if e.status in {401, 403, 429}:
                log.warning("Link enrichment stopped (HTTP %s): %s", e.status, e)
                break
            log.debug("Link enrichment failed for %s: %s", op.id, e)
            continue
        except Exception as e:
            log.debug("Link enrichment failed for %s: %s", op.id, e)
            continue

        payload = resp.data if isinstance(resp.data, dict) else {}
        if payload.get("errors"):
            log.debug("Link enrichment GraphQL errors for %s: %s", op.id, payload["errors"])
            continue
        try:
            repo_node = ((payload.get("data") or {}).get("repository")) or {}
            issue_node = repo_node.get("issue") or {}
            count = int(((issue_node.get("closedByPullRequestsReferences")) or {}).get("totalCount") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if count > op.linked_pr_count:
            op.linked_pr_count = count
            updated += 1

    log.info("Link enrichment: updated %s/%s opportunities", updated, len(candidates))
    return updated