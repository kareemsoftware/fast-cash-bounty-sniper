"""Post-PR follow-up: keep our submitted PRs healthy and responsive.

Two jobs run on every submitted PR after it is opened:

1. Rebase conflicted PRs (``mergeable: false`` / ``mergeable_state: dirty``)
   onto the base branch and force-push with lease, so a PR never rots while it
   waits for review.
2. Apply maintainer change requests: when a human writes a new comment on our
   PR/issue, ask the AI for a minimal fix, validate it (syntax + repo tests),
   push it to the same branch, reply on the PR and alert Telegram.

Both are capped per PR so a hopeless case never loops. Never raises.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from src.ai.client import AiClient
from src.auto import github_api as gh
from src.auto.coder import EditPlan, _extract_json, _safe_rel_path, select_context_files, write_edits
from src.auto.runner import _git, _run_repo_tests, _validate_edits, set_git_identity
from src.core.models import Opportunity, utc_now_iso
from src.notify.telegram import send_telegram_text
from src.storage.state import StateStore

log = logging.getLogger(__name__)

FOLLOWUP_SYSTEM_PROMPT = (
    "You are an expert open-source contributor who opened a pull request. "
    "A maintainer left a comment asking for a change. Produce the MINIMAL edit that "
    "addresses the request without breaking existing behavior. Return ONLY valid JSON with keys: "
    '"pr_title" (string, keep the original title), "pr_body" (string, short), '
    '"summary" (string, one sentence describing what changed), '
    '"files" (array of edit objects). Each edit object has "path" plus ONE of: '
    '{"search": string, "replace": string} to patch an existing file (preferred), '
    'or {"content": string} with the COMPLETE new file text. '
    "Keep existing code style. If no code change is needed, return files as an empty array."
)


def _is_bot(login: str, user_type: str = "") -> bool:
    low = (login or "").strip().lower()
    return user_type == "Bot" or low.endswith("[bot]") or low.endswith("-bot")


def _pr_ref(entry: dict[str, Any]) -> tuple[str, int] | None:
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", str(entry.get("pr_url") or ""))
    if not m:
        return None
    return m.group(1), int(m.group(2))


def _plan_from_data(data: dict[str, Any], op: Opportunity) -> EditPlan:
    files: dict[str, str] = {}
    patches: dict[str, list[tuple[str, str]]] = {}
    for entry in data.get("files") or []:
        if not isinstance(entry, dict):
            continue
        path = _safe_rel_path(str(entry.get("path") or ""))
        if not path:
            continue
        search = entry.get("search")
        replace = entry.get("replace")
        if isinstance(search, str) and isinstance(replace, str) and search and search != replace:
            if len(search) > 50_000 or len(replace) > 50_000:
                continue
            patches.setdefault(path, []).append((search, replace))
            continue
        content = entry.get("content")
        if isinstance(content, str) and len(content) <= 200_000:
            files[path] = content
    return EditPlan(
        pr_title=str(data.get("pr_title") or f"Fix #{op.issue_number}: {op.title}")[:200],
        pr_body=str(data.get("pr_body") or "")[:5000],
        files=files,
        patches=patches,
        summary=str(data.get("summary") or "")[:500],
    )


def _generate_followup_plan(
    client: AiClient,
    token: str,
    repo: str,
    ref: str,
    op: Opportunity,
    comment: dict[str, Any],
    *,
    api_base: str = "https://api.github.com",
    deadline: float | None = None,
) -> EditPlan:
    issue_body = ""
    try:
        issue_body = str((gh.get_issue(token, repo, int(op.issue_number or 0), api_base) or {}).get("body") or "")
    except Exception:
        pass
    tree_paths, context = select_context_files(token, repo, ref, op, api_base, issue_body or op.title)
    user_payload = {
        "issue": {
            "repo": op.repo,
            "number": op.issue_number,
            "title": op.title,
            "body": issue_body[:3000],
        },
        "branch": ref,
        "maintainer_comment": {
            "author": str((comment.get("user") or {}).get("login") or ""),
            "body": " ".join(str(comment.get("body") or "").split())[:2000],
        },
        "repository_files": tree_paths[:200],
        "file_contents": context,
        "instructions": "Address the maintainer comment with the smallest possible change. Return JSON only.",
    }
    messages = [
        {"role": "system", "content": FOLLOWUP_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]
    token_budget = max(client.max_tokens, 16384)
    data: dict[str, Any] | None = None
    last_error: Exception | None = None
    started = time.monotonic()
    call_deadline = None if deadline is None else min(deadline, started + 210)
    for attempt in range(2):
        now = time.monotonic()
        if call_deadline is not None and now + 10 > call_deadline:
            last_error = RuntimeError(f"follow-up deadline exceeded ({op.id})")
            break
        try:
            timeout = max(client.timeout, 240)
            if call_deadline is not None:
                timeout = max(15, min(timeout, int(call_deadline - now)))
            attempt_client = client.copy_with(timeout=timeout, rotate=attempt)
            reply = attempt_client.chat(messages, max_tokens=token_budget, deadline=call_deadline)
            data = _extract_json(reply.text)
            break
        except Exception as e:
            last_error = e
            log.warning("Follow-up AI reply attempt %d failed for %s: %s", attempt + 1, op.id, e)
            if attempt == 0:
                messages = [
                    *messages,
                    {"role": "user", "content": "Return ONLY one valid JSON object. No prose, no markdown."},
                ]
    if data is None:
        raise ValueError(f"follow-up AI did not return valid JSON: {last_error}")
    return _plan_from_data(data, op)


def _rebase_one(entry: dict[str, Any], config: dict[str, Any], token: str, api_base: str, dry_run: bool) -> str:
    """Rebase a conflicted PR branch onto its base branch. Returns a status."""
    ref = _pr_ref(entry)
    if not ref:
        return "skipped"
    repo, pr_number = ref
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    try:
        max_rebases = int(auto_cfg.get("max_rebases_per_pr", 2))
    except (TypeError, ValueError):
        max_rebases = 2
    if int(entry.get("rebase_count", 0)) >= max_rebases:
        return "capped"
    pr = gh.get_pull(token, repo, pr_number, api_base)
    if pr.get("merged") or str(pr.get("state") or "").lower() == "closed":
        return "skipped"
    state_name = str(pr.get("mergeable_state") or "").lower()
    if pr.get("mergeable") is not False or state_name not in {"dirty", "conflict"}:
        return "clean"
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    head_repo = str((head.get("repo") or {}).get("full_name") or repo)
    branch = str(head.get("ref") or entry.get("branch") or "")
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    base_branch = str(base.get("ref") or "main")
    if not branch:
        return "skipped"
    if dry_run:
        log.info("PR follow-up dry-run: would rebase %s onto %s", entry.get("pr_url"), base_branch)
        return "dry-run"

    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    owner_login = str((head.get("repo") or {}).get("owner", {}).get("login") or "")
    repo_dir = Path(tempfile.mkdtemp(prefix="sniper-rebase-"))
    try:
        set_git_identity(owner_login, str(github_cfg.get("commit_email") or ""))
        clone_url = f"https://github.com/{head_repo}.git"
        _git(["clone", "--depth", "50", "--branch", branch, clone_url, str(repo_dir)], cwd=repo_dir.parent, token=token)
        base_url = f"https://github.com/{repo}.git"
        _git(
            ["fetch", "--depth", "50", base_url, f"refs/heads/{base_branch}:refs/remotes/base/{base_branch}"],
            cwd=repo_dir,
            token=token,
        )
        _git(["rebase", f"refs/remotes/base/{base_branch}"], cwd=repo_dir)
        _git(["push", clone_url, f"HEAD:refs/heads/{branch}", "--force-with-lease"], cwd=repo_dir, token=token)
        entry["rebase_count"] = int(entry.get("rebase_count", 0)) + 1
        entry["rebase_at"] = utc_now_iso()
        entry.pop("rebase_error", None)
        log.info("Rebased %s onto %s (attempt %d)", entry.get("pr_url"), base_branch, entry["rebase_count"])
        send_telegram_text(
            config,
            f"Rebased conflicted PR onto {base_branch}: {entry.get('pr_url')} "
            f"(attempt {entry['rebase_count']})",
        )
        return "rebased"
    except Exception as e:
        try:
            _git(["rebase", "--abort"], cwd=repo_dir)
        except Exception:
            pass
        entry["rebase_error"] = str(e)[:300]
        log.warning("Rebase failed for %s: %s", entry.get("pr_url"), e)
        send_telegram_text(
            config,
            f"Could not rebase {entry.get('pr_url')} automatically (manual conflict). "
            f"Error: {str(e)[:200]}",
        )
        return "conflict"
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def _followup_one(
    entry: dict[str, Any],
    comment: dict[str, Any],
    config: dict[str, Any],
    client: AiClient,
    token: str,
    api_base: str,
    dry_run: bool,
) -> str:
    """Apply one maintainer comment as a code change on the PR branch."""
    ref = _pr_ref(entry)
    if not ref:
        return "skipped"
    repo, pr_number = ref
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    try:
        max_fixes = int(auto_cfg.get("max_followup_fixes_per_pr", 2))
    except (TypeError, ValueError):
        max_fixes = 2
    if int(entry.get("followup_fixes", 0)) >= max_fixes:
        return "capped"
    pr = gh.get_pull(token, repo, pr_number, api_base)
    if pr.get("merged") or str(pr.get("state") or "").lower() == "closed":
        return "skipped"
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    head_repo = str((head.get("repo") or {}).get("full_name") or repo)
    branch = str(head.get("ref") or entry.get("branch") or "")
    if not branch:
        return "skipped"
    body = " ".join(str(comment.get("body") or "").split())
    author = str((comment.get("user") or {}).get("login") or "maintainer")
    if not body:
        return "empty-comment"
    if dry_run:
        log.info("PR follow-up dry-run: would address comment by %s on %s", author, entry.get("pr_url"))
        return "dry-run"

    op = Opportunity(
        id=str(entry.get("id") or ""),
        source="pr_followup",
        title=str(entry.get("title") or f"PR #{pr_number}"),
        url=str(entry.get("url") or f"https://github.com/{repo}/pull/{pr_number}"),
        repo=repo,
        issue_number=int(entry.get("number") or 0),
        skill_tags=list(entry.get("skill_tags") or []),
        score=0,
        body_excerpt=f"Maintainer @{author} requested: {body[:1500]}",
    )
    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    try:
        budget = int(auto_cfg.get("opportunity_time_budget", 600))
    except (TypeError, ValueError):
        budget = 600
    deadline = time.monotonic() + max(120, min(budget, 420))
    repo_dir = Path(tempfile.mkdtemp(prefix="sniper-followup-"))
    try:
        set_git_identity(
            str((head.get("repo") or {}).get("owner", {}).get("login") or ""),
            str(github_cfg.get("commit_email") or ""),
        )
        clone_url = f"https://github.com/{head_repo}.git"
        _git(["clone", "--depth", "1", "--branch", branch, clone_url, str(repo_dir)], cwd=repo_dir.parent, token=token)
        plan = _generate_followup_plan(
            client, token, head_repo, branch, op, comment, api_base=api_base, deadline=deadline
        )
        if not (plan.files or plan.patches):
            return "no-change"
        written = write_edits(repo_dir, plan.files, plan.patches)
        if not written:
            return "no-change"
        _validate_edits(repo_dir, written)
        _run_repo_tests(repo_dir, written, config)
        _git(["add", "-A"], cwd=repo_dir)
        summary = " ".join((plan.summary or "address review feedback").split())[:160]
        _git(["commit", "-m", f"Address review feedback: {summary}"], cwd=repo_dir)
        _git(["push", clone_url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, token=token)
        entry["followup_fixes"] = int(entry.get("followup_fixes", 0)) + 1
        entry["followup_fix_at"] = utc_now_iso()
        log.info("Pushed follow-up fix %d for %s", entry["followup_fixes"], entry.get("pr_url"))
        try:
            gh.comment_on_issue(
                token,
                repo,
                pr_number,
                f"Done in the latest commit: {summary}. Thanks for the review!",
                api_base,
            )
        except Exception as e:
            log.warning("Follow-up reply comment failed for %s: %s", entry.get("pr_url"), e)
        send_telegram_text(
            config,
            f"Answered @{author} with a pushed fix on {entry.get('pr_url')} "
            f"(attempt {entry['followup_fixes']}): {summary}",
        )
        return "fixed"
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def _fresh_maintainer_comments(
    entry: dict[str, Any],
    repo: str,
    pr_number: int,
    token: str,
    api_base: str,
    me: str,
) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    issue_number = int(entry.get("number") or 0)
    for target_number in dict.fromkeys([n for n in (issue_number, pr_number) if n]):
        try:
            got = gh.list_issue_comments(token, repo, int(target_number), api_base, per_page=30)
        except Exception as e:
            log.debug("Follow-up comments %s#%s unreadable: %s", repo, target_number, e)
            continue
        known = {int(c.get("id") or 0) for c in comments}
        comments.extend(c for c in got if int(c.get("id") or 0) not in known)
    # Baseline: when the PR-monitor already tracked comments, skip all of them;
    # otherwise an old comment from before the PR would trigger a stale fix.
    baseline_ids = entry.get("followup_seen_ids")
    if baseline_ids is None:
        baseline_ids = entry.get("seen_comment_ids") or []
    seen = {int(x) for x in baseline_ids}
    submitted_at = str(entry.get("submitted_at") or entry.get("at") or "")
    fresh: list[dict[str, Any]] = []
    for c in comments:
        if not isinstance(c, dict):
            continue
        cid = int(c.get("id") or 0)
        user = c.get("user") or {}
        login = str(user.get("login") or "")
        if cid in seen or not login or login == me or _is_bot(login, str(user.get("type") or "")):
            continue
        created = str(c.get("created_at") or "")
        if submitted_at and created and created <= submitted_at:
            continue
        if not " ".join(str(c.get("body") or "").split()):
            continue
        fresh.append(c)
    fresh.sort(key=lambda c: int(c.get("id") or 0))
    return fresh


def run_pr_followup(config: dict[str, Any], state: StateStore, *, client: AiClient | None = None) -> dict[str, Any]:
    """Rebase conflicted PRs and apply maintainer change requests. Never raises."""
    result: dict[str, Any] = {"checked": 0, "rebased": 0, "fixes_pushed": 0, "skipped": 0, "errors": []}
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    if not auto_cfg.get("pr_followup_enabled", True):
        return result
    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token:
        return result
    api_base = str(github_cfg.get("api_base", "https://api.github.com")).rstrip("/")
    if state.data.get("paused"):
        return result
    dry_run = bool(config.get("app", {}).get("dry_run", False))
    entries = [
        a for a in (state.data.get("auto_actions") or [])
        if a.get("status") == "submitted" and a.get("pr_url")
    ]
    if not entries:
        return result

    me = ""
    try:
        me = str((gh.get_authenticated_user(token, api_base) or {}).get("login") or "")
    except Exception:
        me = ""

    rebase_enabled = bool(auto_cfg.get("auto_rebase_enabled", True))
    for entry in entries:
        if rebase_enabled:
            try:
                status = _rebase_one(entry, config, token, api_base, dry_run)
                result["checked"] += 1
                if status == "rebased":
                    result["rebased"] += 1
                else:
                    result["skipped"] += 1
            except Exception as e:
                result["errors"].append(f"rebase {entry.get('pr_url')}: {e}")
                log.warning("Rebase check failed for %s: %s", entry.get("pr_url"), e)

    if not auto_cfg.get("maintainer_fix_enabled", True):
        return result
    for entry in entries:
        ref = _pr_ref(entry)
        if not ref:
            continue
        repo, pr_number = ref
        try:
            if client is None:
                client = AiClient.from_config(config.get("ai", {}))
            if not client.available:
                result["errors"].append("AI provider unavailable; cannot apply maintainer requests")
                return result
            fresh = _fresh_maintainer_comments(entry, repo, pr_number, token, api_base, me)
            if not fresh:
                continue
            comment = fresh[0]
            cid = int(comment.get("id") or 0)
            try:
                status = _followup_one(entry, comment, config, client, token, api_base, dry_run)
            except Exception as e:
                result["errors"].append(f"followup {entry.get('pr_url')}: {e}")
                log.warning("Follow-up fix failed for %s: %s", entry.get("pr_url"), e)
                status = "failed"
            baseline = entry.get("followup_seen_ids")
            if baseline is None:
                baseline = entry.get("seen_comment_ids") or []
            seen = {int(x) for x in baseline}
            entry["followup_seen_ids"] = sorted(seen | {cid})[-60:]
            if status == "fixed":
                result["fixes_pushed"] += 1
            else:
                result["skipped"] += 1
                log.info("PR follow-up: %s comment %s -> %s", entry.get("pr_url"), cid, status)
        except Exception as e:
            result["errors"].append(f"followup {entry.get('pr_url')}: {e}")
            log.warning("PR follow-up error for %s: %s", entry.get("pr_url"), e)
    return result
