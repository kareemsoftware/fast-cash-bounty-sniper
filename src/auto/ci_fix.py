"""CI fix loop: watch the checks on our open PRs and auto-fix failing CI.

After a PR is submitted, the target repo's CI (GitHub Actions, etc.) runs on
the head branch. A PR with red checks looks broken and maintainers will not
merge it. This module checks each submitted PR's head commit; when checks
fail, it asks the AI for a targeted fix (with the failure details as
context), validates it locally (syntax + baseline-diff repo tests), and pushes
a fix commit to the same branch. Capped per PR so a hopeless CI never loops.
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

# Conclusions that mean "this check failed".
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure", "action_required"}
# Check-run statuses that mean work is still in flight.
ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}

FIX_SYSTEM_PROMPT = (
    "You are an expert open-source contributor fixing a CI failure on a pull request you opened. "
    "You are given the CI failure details and the current repository state. Produce the MINIMAL change "
    "that makes CI green without altering unrelated behavior. Return ONLY valid JSON with keys: "
    '"pr_title" (string, keep the original title), "pr_body" (string, keep it short), '
    '"summary" (string, one sentence describing the CI fix), '
    '"files" (array of edit objects). Each edit object has "path" plus ONE of: '
    '{"search": string, "replace": string} to patch an existing file (preferred: small, exact match), '
    'or {"content": string} with the COMPLETE new file text (use for new files or big rewrites). '
    "Only change files needed to fix the CI failure. Keep existing code style. "
    "If the failure cannot be fixed from the provided context, return files as an empty array "
    "and explain in summary."
)


def _collect_failures(
    check_runs: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
    annotations_by_id: dict[int, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Normalize failed check runs + legacy statuses into one failure list."""
    failures: list[dict[str, Any]] = []
    for cr in check_runs:
        if not isinstance(cr, dict):
            continue
        if str(cr.get("status") or "") != "completed":
            continue  # still running; the caller skips while checks are active
        conclusion = str(cr.get("conclusion") or "")
        if conclusion not in FAILED_CONCLUSIONS:
            continue
        try:
            cr_id = int(cr.get("id") or 0)
        except (TypeError, ValueError):
            cr_id = 0
        out = cr.get("output") if isinstance(cr.get("output"), dict) else {}
        anns = []
        for a in annotations_by_id.get(cr_id, [])[:6]:
            if not isinstance(a, dict):
                continue
            anns.append(
                {
                    "path": str(a.get("path") or ""),
                    "start_line": a.get("start_line"),
                    "message": " ".join(str(a.get("message") or "").split())[:400],
                }
            )
        failures.append(
            {
                "name": str(cr.get("name") or "check"),
                "conclusion": conclusion,
                "title": " ".join(str(out.get("title") or "").split())[:200],
                "summary": " ".join(str(out.get("summary") or "").split())[:1200],
                "text": " ".join(str(out.get("text") or "").split())[:2500],
                "annotations": anns,
            }
        )
    for st in statuses:
        if not isinstance(st, dict):
            continue
        state = str(st.get("state") or "")
        if state in ("failure", "error"):
            failures.append(
                {
                    "name": str(st.get("context") or "status"),
                    "conclusion": state,
                    "title": "",
                    "summary": " ".join(str(st.get("description") or "").split())[:500],
                    "text": "",
                    "annotations": [],
                }
            )
    return failures


def _checks_still_running(check_runs: list[dict[str, Any]], statuses: list[dict[str, Any]]) -> bool:
    for cr in check_runs:
        if isinstance(cr, dict) and str(cr.get("status") or "") in ACTIVE_STATUSES:
            return True
    for st in statuses:
        if isinstance(st, dict) and str(st.get("state") or "") == "pending":
            return True
    return False


def generate_ci_fix_plan(
    client: AiClient,
    token: str,
    repo: str,
    ref: str,
    op: Opportunity,
    failures: list[dict[str, Any]],
    *,
    api_base: str = "https://api.github.com",
    deadline: float | None = None,
) -> EditPlan:
    """Ask the AI for a minimal fix for the given CI failures on branch `ref`."""
    issue_body = ""
    try:
        issue_body = str((gh.get_issue(token, repo, int(op.issue_number or 0), api_base) or {}).get("body") or "")
    except Exception:
        pass
    tree_paths, context = select_context_files(token, repo, ref, op, api_base, issue_body)
    user_payload = {
        "issue": {
            "repo": op.repo,
            "number": op.issue_number,
            "title": op.title,
            "body": issue_body[:4000],
        },
        "branch": ref,
        "ci_failures": failures[:4],
        "repository_files": tree_paths[:200],
        "file_contents": context,
        "instructions": "Fix the CI failure with the smallest possible change. Return JSON only.",
    }
    messages = [
        {"role": "system", "content": FIX_SYSTEM_PROMPT},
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
            last_error = RuntimeError(f"CI fix deadline exceeded ({op.id})")
            log.warning("CI fix deadline hit for %s; moving on", op.id)
            break
        try:
            timeout = max(client.timeout, 240)
            if call_deadline is not None:
                timeout = max(15, min(timeout, int(call_deadline - now)))
            attempt_client = client.copy_with(timeout=timeout, rotate=attempt)
            reply = attempt_client.chat(messages, max_tokens=token_budget, deadline=call_deadline)
            data = _extract_json(reply.text)
            break
        except Exception as e:  # AiError, ValueError, JSONDecodeError, ...
            last_error = e
            log.warning("CI fix AI reply attempt %d failed for %s: %s", attempt + 1, op.id, e)
            if attempt == 0:
                messages = [
                    *messages,
                    {"role": "user", "content": "Return ONLY one valid JSON object. No prose, no markdown."},
                ]
    if data is None:
        raise ValueError(f"CI fix AI did not return valid JSON: {last_error}")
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


def _fix_one(
    entry: dict[str, Any],
    config: dict[str, Any],
    client: AiClient,
    token: str,
    api_base: str,
    dry_run: bool,
) -> str:
    """Inspect one submitted PR's CI; push a fix commit when checks fail.

    Returns a short status: green / waiting / fixed / capped / failed / ..."""
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", str(entry.get("pr_url") or ""))
    if not m:
        return "skipped"
    repo, pr_number = m.group(1), int(m.group(2))
    pr = gh.get_pull(token, repo, pr_number, api_base)
    if pr.get("merged") or str(pr.get("state") or "").lower() == "closed":
        return "skipped"
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    head_sha = str(head.get("sha") or "")
    head_repo = str((head.get("repo") or {}).get("full_name") or repo)
    branch = str(head.get("ref") or entry.get("branch") or "")
    if not head_sha or not branch:
        return "skipped"

    # Checks may live on the base repo (pull_request workflows) or the head
    # repo (workflows inside the fork). Query both, dedup by id.
    check_runs: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for r in dict.fromkeys([repo, head_repo]):
        try:
            for cr in gh.get_commit_check_runs(token, r, head_sha, api_base):
                cr_id = int(cr.get("id") or 0)
                if cr_id and cr_id in seen_ids:
                    continue
                seen_ids.add(cr_id)
                check_runs.append(cr)
        except Exception as e:
            log.debug("Check runs for %s@%s unreadable: %s", r, head_sha[:8], e)
    statuses: list[dict[str, Any]] = []
    try:
        statuses = gh.get_commit_statuses(token, repo, head_sha, api_base)
    except Exception:
        pass

    if _checks_still_running(check_runs, statuses):
        return "waiting"
    # Fetch annotations for failed check runs FIRST (bounded extra calls), so the
    # concrete failure messages reach the AI fix prompt.
    annotations_by_id: dict[int, list[dict[str, Any]]] = {}
    for cr in check_runs:
        if str(cr.get("status") or "") != "completed":
            continue
        if str(cr.get("conclusion") or "") in FAILED_CONCLUSIONS:
            try:
                cr_id = int(cr.get("id") or 0)
            except (TypeError, ValueError):
                cr_id = 0
            if cr_id:
                try:
                    annotations_by_id[cr_id] = gh.get_check_annotations(token, repo, cr_id, api_base)
                except Exception:
                    pass
    failures = _collect_failures(check_runs, statuses, annotations_by_id)
    if not failures:
        return "green"
    # Same sha already attempted? (push silently failed or fix did not change the sha)
    if entry.get("ci_fix_sha") == head_sha:
        return "already-attempted"

    op = Opportunity(
        id=str(entry.get("id") or ""),
        source="ci_fix",
        title=str(entry.get("title") or f"PR #{pr_number}"),
        url=str(entry.get("url") or f"https://github.com/{repo}/pull/{pr_number}"),
        repo=repo,
        issue_number=int(entry.get("number") or 0),
        skill_tags=list(entry.get("skill_tags") or []),
        score=0,
    )
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto", {}), dict) else {}
    try:
        budget = int(auto_cfg.get("opportunity_time_budget", 600))
    except (TypeError, ValueError):
        budget = 600
    deadline = time.monotonic() + max(120, min(budget, 420))

    repo_dir = Path(tempfile.mkdtemp(prefix="sniper-cifix-"))
    try:
        clone_url = f"https://github.com/{head_repo}.git"
        owner_login = str((head.get("repo") or {}).get("owner", {}).get("login") or "")
        github_cfg = config.get("github", {}) if isinstance(config.get("github", {}), dict) else {}
        set_git_identity(owner_login, str(github_cfg.get("commit_email") or ""))
        _git(["clone", "--depth", "1", "--branch", branch, clone_url, str(repo_dir)], cwd=repo_dir.parent, token=token)
        plan = generate_ci_fix_plan(client, token, head_repo, branch, op, failures, api_base=api_base, deadline=deadline)
        if not (plan.files or plan.patches):
            return "no-change"
        written = write_edits(repo_dir, plan.files, plan.patches)
        if not written:
            return "no-change"
        _validate_edits(repo_dir, written)
        # Baseline-diff gate against the CURRENT branch state: the fix must not
        # introduce new local test failures on top of whatever CI is complaining about.
        _run_repo_tests(repo_dir, written, config)
        if dry_run:
            log.info("CI fix dry-run for %s: would push %d file(s): %s", entry.get("pr_url"), len(written), written)
            return "dry-run"
        _git(["add", "-A"], cwd=repo_dir)
        fix_msg = f"CI fix: {' '.join((plan.summary or plan.pr_title).split())[:160]}"
        _git(["commit", "-m", fix_msg], cwd=repo_dir)
        _git(["push", clone_url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, token=token)
        entry["ci_fixes"] = int(entry.get("ci_fixes", 0)) + 1
        entry["ci_fix_sha"] = head_sha
        entry["ci_fix_at"] = utc_now_iso()
        entry["ci_fix_failures"] = [str(f.get("name")) for f in failures][:5]
        log.info(
            "Pushed CI fix %d for %s (failures: %s)",
            entry["ci_fixes"],
            entry.get("pr_url"),
            ", ".join(entry["ci_fix_failures"]),
        )
        send_telegram_text(
            config,
            f"CI fix pushed for {entry.get('pr_url')} "
            f"(attempt {entry['ci_fixes']}; failures: {', '.join(entry['ci_fix_failures'])})",
        )
        return "fixed"
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def run_ci_fix_loop(config: dict[str, Any], state: StateStore) -> dict[str, Any]:
    """Check CI on every submitted PR; auto-fix failures (capped per PR).

    Never raises. Respects [auto].ci_fix_enabled, max_ci_fixes_per_pr,
    paused state and dry-run mode."""
    result: dict[str, Any] = {"checked": 0, "fixed": 0, "waiting": 0, "green": 0, "skipped": 0, "errors": []}
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto", {}), dict) else {}
    if not auto_cfg.get("ci_fix_enabled", True):
        return result
    github_cfg = config.get("github", {}) if isinstance(config.get("github", {}), dict) else {}
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token:
        return result
    api_base = str(github_cfg.get("api_base", "https://api.github.com")).rstrip("/")
    if state.data.get("paused"):
        log.info("Auto mode paused; skipping CI fix loop")
        return result
    dry_run = bool(config.get("app", {}).get("dry_run", False))
    try:
        max_fixes = int(auto_cfg.get("max_ci_fixes_per_pr", 2))
    except (TypeError, ValueError):
        max_fixes = 2

    client: AiClient | None = None
    entries = [
        a
        for a in (state.data.get("auto_actions") or [])
        if a.get("status") == "submitted" and a.get("pr_url")
    ]
    if not entries:
        return result

    for entry in entries:
        if int(entry.get("ci_fixes", 0)) >= max_fixes:
            result["skipped"] += 1
            continue
        try:
            if client is None:
                try:
                    client = AiClient.from_config(config.get("ai", {}))
                except Exception as e:
                    result["errors"].append(f"AI client init failed: {e}")
                    return result
                if not client.available:
                    result["errors"].append("AI provider unavailable; cannot fix CI automatically")
                    return result
            status = _fix_one(entry, config, client, token, api_base, dry_run)
            result["checked"] += 1
            if status == "fixed":
                result["fixed"] += 1
            elif status == "waiting":
                result["waiting"] += 1
            elif status == "green":
                result["green"] += 1
            else:
                result["skipped"] += 1
                log.info("CI fix loop: %s -> %s", entry.get("pr_url"), status)
        except Exception as e:
            result["errors"].append(f"{entry.get('pr_url')}: {e}")
            log.warning("CI fix failed for %s: %s", entry.get("pr_url"), e)
    return result