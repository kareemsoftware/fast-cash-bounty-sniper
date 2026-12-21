from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json
from src.core.models import Opportunity

log = logging.getLogger(__name__)


def _headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "fast-cash-bounty-sniper",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _repo_full_name_from_repository_url(repository_url: str) -> str:
    # https://api.github.com/repos/owner/repo
    parts = repository_url.rstrip("/").split("/")
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return repository_url


def _parse_issue_number(url: str) -> int | None:
    try:
        return int(url.rstrip("/").split("/")[-1])
    except Exception:
        return None


def _extract_labels(item: dict[str, Any]) -> list[str]:
    labels = []
    for label in item.get("labels", []) or []:
        name = label.get("name") if isinstance(label, dict) else str(label)
        if name:
            labels.append(name)
    return labels


def _is_excluded_repo(repo: str, include_repos: list[str], exclude_repos: list[str]) -> bool:
    repo_l = repo.lower()
    include = {r.lower() for r in include_repos}
    exclude = {r.lower() for r in exclude_repos}
    if include and repo_l not in include:
        return True
    if repo_l in exclude:
        return True
    return False


def search_github_issues(config: dict[str, Any]) -> list[Opportunity]:
    gh = config.get("github", {})
    if not gh.get("enabled", True):
        return []

    token = gh.get("token", "")
    api_base = gh.get("api_base", "https://api.github.com").rstrip("/")
    per_page = int(gh.get("per_page", 20))
    max_pages = int(gh.get("max_pages_per_query", 1))
    queries = gh.get("queries", []) or []
    include_repos = gh.get("include_repos", []) or []
    exclude_repos = gh.get("exclude_repos", []) or []

    results: list[Opportunity] = []
    seen_urls: set[str] = set()
    rate_limited = False

    for query in queries:
        if rate_limited:
            break
        for page in range(1, max_pages + 1):
            try:
                resp = http_get_json(
                    f"{api_base}/search/issues",
                    params={
                        "q": query,
                        "per_page": per_page,
                        "page": page,
                        "sort": "updated",
                        "order": "desc",
                    },
                    headers=_headers(token),
                    timeout=25,
                )
            except HttpError as e:
                log.warning("GitHub search failed (query=%r page=%s): %s", query, page, e)
                # Stop the whole collector on auth/rate-limit failures to avoid burning requests.
                if e.status in {401, 403, 429}:
                    rate_limited = True
                break

            payload = resp.data or {}
            items = payload.get("items", []) or []
            log.info("GitHub query returned %s items (query=%r page=%s)", len(items), query, page)

            for item in items:
                if "pull_request" in item:
                    continue  # skip PRs
                html_url = item.get("html_url")
                if not html_url or html_url in seen_urls:
                    continue
                seen_urls.add(html_url)

                repo = _repo_full_name_from_repository_url(item.get("repository_url", ""))
                if _is_excluded_repo(repo, include_repos, exclude_repos):
                    continue

                assignees = item.get("assignees") or []
                labels = _extract_labels(item)
                body = (item.get("body") or "").strip()
                body_excerpt = " ".join(body.split())[:500]

                op = Opportunity(
                    id=f"github:{repo}#{item.get('number')}",
                    source="github_search",
                    title=(item.get("title") or "").strip(),
                    url=html_url,
                    repo=repo,
                    issue_number=item.get("number") or _parse_issue_number(html_url),
                    labels=labels,
                    bounty_amount_usd=None,
                    created_at=item.get("created_at"),
                    updated_at=item.get("updated_at"),
                    has_assignee=bool(assignees) or bool(item.get("assignee")),
                    linked_pr_count=0,  # unknown without extra call; treated conservatively
                    comments_count=int(item.get("comments") or 0),
                    author=(item.get("user") or {}).get("login"),
                    body_excerpt=body_excerpt,
                )
                results.append(op)

            if len(items) < per_page:
                break

    return results
