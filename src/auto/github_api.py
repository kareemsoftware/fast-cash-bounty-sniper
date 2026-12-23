from __future__ import annotations

import base64
import json
import time
from typing import Any

from src.core.http import HttpError, http_get_json, http_post_json


def _headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "fast-cash-bounty-sniper",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def get_authenticated_user(token: str, api_base: str = "https://api.github.com") -> dict[str, Any]:
    return http_get_json(f"{api_base}/user", headers=_headers(token), timeout=25).data or {}


def get_repo(token: str, repo: str, api_base: str = "https://api.github.com") -> dict[str, Any]:
    return http_get_json(f"{api_base}/repos/{repo}", headers=_headers(token), timeout=25).data or {}


def get_issue(token: str, repo: str, number: int, api_base: str = "https://api.github.com") -> dict[str, Any]:
    return http_get_json(f"{api_base}/repos/{repo}/issues/{number}", headers=_headers(token), timeout=25).data or {}


def comment_on_issue(
    token: str, repo: str, number: int, body: str, api_base: str = "https://api.github.com"
) -> dict[str, Any]:
    resp = http_post_json(
        f"{api_base}/repos/{repo}/issues/{number}/comments",
        payload={"body": body},
        headers=_headers(token),
        timeout=25,
    )
    return resp.data or {}


def list_issue_comments(
    token: str, repo: str, number: int, api_base: str = "https://api.github.com", per_page: int = 30
) -> list[dict[str, Any]]:
    """Latest comments on an issue/PR, newest first."""
    resp = http_get_json(
        f"{api_base}/repos/{repo}/issues/{number}/comments",
        params={"per_page": per_page, "sort": "created", "direction": "desc"},
        headers=_headers(token),
        timeout=25,
    )
    data = resp.data
    return data if isinstance(data, list) else []


def find_open_pr_for_issue(
    token: str, repo: str, number: int, api_base: str = "https://api.github.com"
) -> str | None:
    """Return the HTML URL of an open PR that mentions the issue, if any."""
    try:
        resp = http_get_json(
            f"{api_base}/search/issues",
            params={"q": f"repo:{repo} is:pr is:open {number} in:title,body", "per_page": 10},
            headers=_headers(token),
            timeout=25,
        )
    except HttpError:
        return None
    items = (resp.data or {}).get("items") or []
    needle = f"#{number}"
    for item in items:
        text = f"{item.get('title') or ''} {item.get('body') or ''}"
        if needle in text or f"/issues/{number}" in text:
            return item.get("html_url")
    return None


def ensure_writable_target(
    token: str, repo: str, api_base: str = "https://api.github.com", *, poll_seconds: int = 20
) -> dict[str, Any]:
    """Return {'push_repo': 'owner/repo', 'base_repo': repo, 'owner': login, 'is_fork': bool}.

    If the token can push to the repo directly, use it. Otherwise use/create a fork.
    """
    info = get_repo(token, repo, api_base)
    perms = info.get("permissions") or {}
    user = get_authenticated_user(token, api_base)
    login = str(user.get("login") or "")
    if perms.get("push"):
        return {"push_repo": repo, "base_repo": repo, "owner": login, "is_fork": False}

    if not login:
        raise RuntimeError("Cannot create a fork: GitHub token has no authenticated user.")

    fork_repo = f"{login}/{repo.split('/')[-1]}"
    try:
        fork_info = get_repo(token, fork_repo, api_base)
        if fork_info.get("full_name"):
            return {"push_repo": fork_repo, "base_repo": repo, "owner": login, "is_fork": True}
    except HttpError:
        pass

    http_post_json(f"{api_base}/repos/{repo}/forks", payload={}, headers=_headers(token), timeout=25)
    deadline = time.time() + poll_seconds
    while time.time() < deadline:
        try:
            fork_info = get_repo(token, fork_repo, api_base)
            if fork_info.get("full_name"):
                return {"push_repo": fork_repo, "base_repo": repo, "owner": login, "is_fork": True}
        except HttpError:
            pass
        time.sleep(3)
    raise RuntimeError(f"Fork {fork_repo} was not ready after {poll_seconds}s.")


def get_tree(token: str, repo: str, ref: str, api_base: str = "https://api.github.com") -> list[dict[str, Any]]:
    resp = http_get_json(
        f"{api_base}/repos/{repo}/git/trees/{ref}",
        params={"recursive": "1"},
        headers=_headers(token),
        timeout=30,
    )
    tree = (resp.data or {}).get("tree") or []
    return [x for x in tree if isinstance(x, dict) and x.get("type") == "blob"]


def get_file_text(token: str, repo: str, path: str, ref: str, api_base: str = "https://api.github.com") -> str:
    resp = http_get_json(
        f"{api_base}/repos/{repo}/contents/{path}",
        params={"ref": ref},
        headers=_headers(token),
        timeout=25,
    )
    data = resp.data
    if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
        raw = base64.b64decode(data["content"])
        return raw.decode("utf-8", errors="replace")
    if isinstance(data, str):
        return data
    return ""


def get_pull(token: str, repo: str, number: int, api_base: str = "https://api.github.com") -> dict[str, Any]:
    return http_get_json(f"{api_base}/repos/{repo}/pulls/{number}", headers=_headers(token), timeout=25).data or {}


def create_pr(
    token: str,
    repo: str,
    *,
    head: str,
    base: str,
    title: str,
    body: str,
    api_base: str = "https://api.github.com",
) -> dict[str, Any]:
    resp = http_post_json(
        f"{api_base}/repos/{repo}/pulls",
        payload={"head": head, "base": base, "title": title, "body": body},
        headers=_headers(token),
        timeout=30,
    )
    return resp.data or {}


def create_issue_comment_raw(
    token: str, repo: str, number: int, body: str, api_base: str = "https://api.github.com"
) -> dict[str, Any]:
    return comment_on_issue(token, repo, number, body, api_base)


def get_commit_check_runs(
    token: str, repo: str, sha: str, api_base: str = "https://api.github.com"
) -> list[dict[str, Any]]:
    """Check runs (GitHub Actions, apps) attached to a commit in `repo`."""
    resp = http_get_json(
        f"{api_base}/repos/{repo}/commits/{sha}/check-runs",
        params={"per_page": 50},
        headers=_headers(token),
        timeout=25,
    )
    data = resp.data or {}
    runs = data.get("check_runs")
    return runs if isinstance(runs, list) else []


def get_commit_statuses(
    token: str, repo: str, sha: str, api_base: str = "https://api.github.com"
) -> list[dict[str, Any]]:
    """Legacy commit statuses (the combined /commits/{sha}/status endpoint)."""
    resp = http_get_json(
        f"{api_base}/repos/{repo}/commits/{sha}/status",
        headers=_headers(token),
        timeout=25,
    )
    data = resp.data or {}
    statuses = data.get("statuses")
    return statuses if isinstance(statuses, list) else []


def get_check_annotations(
    token: str, repo: str, check_run_id: int, api_base: str = "https://api.github.com"
) -> list[dict[str, Any]]:
    """Annotations of a check run: the concrete failure messages (file, line, text)."""
    resp = http_get_json(
        f"{api_base}/repos/{repo}/check-runs/{check_run_id}/annotations",
        headers=_headers(token),
        timeout=25,
    )
    data = resp.data
    return data if isinstance(data, list) else []


def list_recent_merged_prs(
    token: str, repo: str, api_base: str = "https://api.github.com", limit: int = 3
) -> list[dict[str, str]]:
    """Recent merged PRs in a repo: title + short body, used as style examples."""
    try:
        resp = http_get_json(
            f"{api_base}/repos/{repo}/pulls",
            params={"state": "closed", "per_page": 30, "sort": "updated", "direction": "desc"},
            headers=_headers(token),
            timeout=25,
        )
    except HttpError:
        return []
    items = resp.data if isinstance(resp.data, list) else []
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("merged_at"):
            continue
        title = " ".join(str(item.get("title") or "").split())[:200]
        body = " ".join(str(item.get("body") or "").split())[:350]
        if title:
            out.append({"title": title, "body": body})
        if len(out) >= limit:
            break
    return out


def dumps(data: Any) -> str:
    return json.dumps(data)
