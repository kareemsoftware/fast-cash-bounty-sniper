from __future__ import annotations

import ast
import base64
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.ai.client import AiClient, AiError
from src.auto import github_api as gh
from src.auto.coder import generate_edit_plan, write_edits
from src.core.learning import record_outcome
from src.core.models import Opportunity, utc_now_iso
from src.notify.telegram import send_telegram_text
from src.payments.wallet import format_payout_line
from src.storage.state import StateStore

log = logging.getLogger(__name__)


def _today_prefix() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _claims_today(state: StateStore) -> int:
    today = _today_prefix()
    actions = state.data.get("auto_actions") or []
    return sum(1 for a in actions if str(a.get("at", "")).startswith(today) and a.get("claim"))


def _already_acted(state: StateStore, op_id: str) -> bool:
    actions = state.data.get("auto_actions") or []
    for a in actions:
        if a.get("id") == op_id and a.get("status") in {"claimed", "submitted"}:
            return True
    return False


def _git(args: list[str], cwd: Path, token: str = "") -> str:
    cmd = ["git"]
    if token:
        # GitHub Git over HTTPS expects Basic auth: x-access-token:<token>.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    cmd += ["-c", "user.name=bounty-sniper-bot", "-c", "user.email=bounty-sniper-bot@users.noreply.github.com"]
    cmd += args
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        # Never include the auth header in the message.
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:400]}")
    return proc.stdout


def _current_sha() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def _validate_edits(repo_dir: Path, written: list[str]) -> None:
    """Fail before commit if the AI produced no change or broken code."""
    status = _git(["status", "--porcelain"], cwd=repo_dir)
    if not status.strip():
        raise ValueError("AI edits made no changes to the repo")
    for rel in written:
        target = repo_dir / rel
        low = rel.lower()
        try:
            text = target.read_text(encoding="utf-8")
        except Exception as e:
            raise ValueError(f"cannot read edited file {rel}: {e}")
        if low.endswith(".py"):
            try:
                ast.parse(text, filename=rel)
            except SyntaxError as e:
                raise ValueError(f"Python syntax error in {rel}: {e}")
        elif low.endswith(".json"):
            try:
                json.loads(text)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON in {rel}: {e}")


def _run_repo_tests(repo_dir: Path, written: list[str], config: dict[str, Any]) -> None:
    """Run the repo's Python tests before pushing, when configured and safe."""
    auto_cfg = config.get("auto", {})
    if not auto_cfg.get("test_before_pr", True):
        return
    if not any(p.lower().endswith(".py") for p in written):
        return
    has_tests = any((repo_dir / d).is_dir() for d in ("tests", "test")) or any(repo_dir.glob("test_*.py"))
    if not has_tests:
        return
    try:
        import pytest  # noqa: F401
    except ImportError:
        log.info("pytest not installed; skipping repo tests")
        return
    timeout = int(auto_cfg.get("test_timeout_seconds", 240))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "--disable-warnings"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"repo tests timed out after {timeout}s")
    if proc.returncode != 0:
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-500:]
        raise ValueError(f"repo tests failed (pytest exit {proc.returncode}): {out}")
    log.info("Repo tests passed for changed Python files")


def monitor_pending_prs(config: dict[str, Any], state: StateStore) -> dict[str, Any]:
    """Track submitted PRs: mark merged/closed, alert, and request payout after merge."""
    result: dict[str, Any] = {"checked": 0, "merged": 0, "closed": 0, "errors": []}
    github_cfg = config.get("github", {})
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token:
        return result
    api_base = str(github_cfg.get("api_base", "https://api.github.com")).rstrip("/")
    actions = state.data.get("auto_actions") or []
    for entry in actions:
        if entry.get("status") != "submitted":
            continue
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", str(entry.get("pr_url") or ""))
        if not m:
            continue
        repo, pr_number = m.group(1), int(m.group(2))
        try:
            pr = gh.get_pull(token, repo, pr_number, api_base)
        except Exception as e:
            result["errors"].append(f"{repo}#{pr_number}: {e}")
            continue
        result["checked"] += 1
        if pr.get("merged") or pr.get("merged_at"):
            entry["status"] = "merged"
            entry["merged_at"] = pr.get("merged_at") or utc_now_iso()
            result["merged"] += 1
            record_outcome(state, repo, entry.get("skill_tags") or [], "merged")
            send_telegram_text(config, f"Bounty PR merged: {entry.get('pr_url')}")
            payout_line = format_payout_line(config)
            issue_number = entry.get("number")
            if payout_line and issue_number and not entry.get("payout_requested"):
                try:
                    gh.comment_on_issue(
                        token,
                        repo,
                        int(issue_number),
                        f"Thanks for merging! {payout_line}",
                        api_base,
                    )
                    entry["payout_requested"] = True
                except Exception as e:
                    result["errors"].append(f"payout comment {repo}#{issue_number}: {e}")
        elif str(pr.get("state") or "").lower() == "closed":
            entry["status"] = "closed"
            entry["closed_at"] = utc_now_iso()
            result["closed"] += 1
            record_outcome(state, repo, entry.get("skill_tags") or [], "closed")
            send_telegram_text(config, f"Bounty PR closed without merge: {entry.get('pr_url')}")
    return result


def _record_action(state: StateStore, entry: dict[str, Any]) -> None:
    actions = state.data.setdefault("auto_actions", [])
    actions.append(entry)
    if len(actions) > 1000:
        del actions[: len(actions) - 1000]


def _execute_one(
    op: Opportunity,
    config: dict[str, Any],
    state: StateStore,
    client: AiClient,
    token: str,
) -> dict[str, Any]:
    auto_cfg = config.get("auto", {})
    api_base = str(config.get("github", {}).get("api_base", "https://api.github.com")).rstrip("/")
    repo = op.repo
    number = int(op.issue_number or 0)
    if not number or "/" not in repo:
        return {"id": op.id, "status": "skipped", "error": "missing repo or issue number"}

    # Fresh safety checks via the API: issue still open, unassigned, no open PR.
    issue = gh.get_issue(token, repo, number, api_base)
    if str(issue.get("state") or "").lower() != "open":
        return {"id": op.id, "status": "skipped", "error": "issue is not open"}
    if issue.get("assignees") or issue.get("assignee"):
        return {"id": op.id, "status": "skipped", "error": "issue is already assigned"}
    existing_pr = gh.find_open_pr_for_issue(token, repo, number, api_base)
    if existing_pr:
        return {"id": op.id, "status": "skipped", "error": f"open PR already exists: {existing_pr}"}

    # 1) Claim the issue with a short comment.
    claim_text = op.claim_draft or (
        f"Hi! I'd like to take this issue. I can deliver a small scoped fix now and open a PR shortly."
    )
    payout_line = format_payout_line(config)
    if payout_line and payout_line not in claim_text:
        claim_text = f"{claim_text}\n\n{payout_line}"
    claim_url = ""
    try:
        comment = gh.comment_on_issue(token, repo, number, claim_text, api_base)
        claim_url = str(comment.get("html_url") or "")
    except Exception as e:
        return {"id": op.id, "status": "failed", "error": f"claim comment failed: {e}"}
    op.status = "claimed"
    _record_action(
        state,
        {"id": op.id, "repo": repo, "number": number, "claim": True, "at": utc_now_iso(), "claim_url": claim_url, "status": "claimed"},
    )
    log.info("Claimed %s (%s)", op.id, claim_url or "no comment url")

    # 2) Prepare a writable target (upstream if push allowed, otherwise a fork).
    target = gh.ensure_writable_target(token, repo, api_base)
    repo_info = gh.get_repo(token, repo, api_base)
    base_branch = str(repo_info.get("default_branch") or "main")
    branch = f"bounty/issue-{number}-{_current_sha()}"

    # 3) Generate the code change with the AI model.
    try:
        plan = generate_edit_plan(client, token, repo, base_branch, op, api_base=api_base)
    except (AiError, ValueError, Exception) as e:
        return {"id": op.id, "status": "failed", "claimed": True, "error": f"AI code generation failed: {e}"}
    if not plan.files:
        return {"id": op.id, "status": "failed", "claimed": True, "error": "AI returned no file changes"}

    # 4) Clone, apply edits, commit, push, open PR.
    repo_dir = Path(tempfile.mkdtemp(prefix="bounty-sniper-"))
    try:
        clone_url = f"https://github.com/{target['base_repo']}.git"
        _git(
            ["clone", "--depth", "1", "--branch", base_branch, clone_url, str(repo_dir)],
            cwd=repo_dir.parent,
            token=token,
        )
        _git(["checkout", "-b", branch], cwd=repo_dir)
        written = write_edits(repo_dir, plan.files, plan.patches)
        if not written:
            return {"id": op.id, "status": "failed", "claimed": True, "error": "no files written"}
        _validate_edits(repo_dir, written)
        _run_repo_tests(repo_dir, written, config)
        _git(["add", "-A"], cwd=repo_dir)
        commit_msg = f"{plan.pr_title}\n\nFixes #{number}"
        _git(["commit", "-m", commit_msg], cwd=repo_dir)
        push_url = f"https://github.com/{target['push_repo']}.git"
        _git(["push", push_url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, token=token)

        pr_body = plan.pr_body
        if f"#{number}" not in pr_body:
            pr_body = f"{pr_body}\n\nFixes #{number}"
        if payout_line and payout_line not in pr_body:
            pr_body = f"{pr_body}\n\n{payout_line}"
        head = f"{target['owner']}:{branch}" if target["is_fork"] else branch
        pr = gh.create_pr(
            token,
            repo,
            head=head,
            base=base_branch,
            title=plan.pr_title,
            body=pr_body,
            api_base=api_base,
        )
        pr_url = str(pr.get("html_url") or "")
        op.status = "submitted"
        _record_action(
            state,
            {
                "id": op.id,
                "repo": repo,
                "number": number,
                "claim": False,
                "at": utc_now_iso(),
                "pr_url": pr_url,
                "branch": branch,
                "files": written,
                "skill_tags": list(op.skill_tags),
                "status": "submitted",
            },
        )
        if pr_url:
            try:
                gh.comment_on_issue(
                    token,
                    repo,
                    number,
                    f"Opened a PR for this: {pr_url}",
                    api_base,
                )
            except Exception as e:
                log.warning("PR link comment failed for %s: %s", op.id, e)
        log.info("Opened PR for %s: %s", op.id, pr_url)
        return {"id": op.id, "status": "submitted", "pr_url": pr_url, "files": written}
    except Exception as e:
        return {"id": op.id, "status": "failed", "claimed": True, "error": str(e)}
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def run_automation(
    opportunities: list[Opportunity],
    config: dict[str, Any],
    state: StateStore,
    *,
    client: AiClient | None = None,
) -> dict[str, Any]:
    """Fully automatic mode: claim, implement, and open PRs for top opportunities.

    Never raises. Respects max_actions_per_run and max_claims_per_day.
    """
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    result: dict[str, Any] = {"enabled": False, "attempted": 0, "claimed": 0, "submitted": 0, "actions": [], "errors": []}
    if not auto_cfg.get("enabled", False):
        return result

    dry_run = bool(config.get("app", {}).get("dry_run", False))
    github_cfg = config.get("github", {})
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token and not dry_run:
        msg = "Auto mode needs a GitHub token with write access (env GITHUB_WRITE_TOKEN or GITHUB_TOKEN)."
        log.warning(msg)
        result["errors"].append(msg)
        return result

    if client is None:
        try:
            client = AiClient.from_config(config.get("ai", {}))
        except Exception as e:
            result["errors"].append(f"AI client init failed: {e}")
            return result
    if not client.available:
        result["errors"].append("AI provider unavailable; cannot implement changes automatically.")
        return result

    result["enabled"] = True
    if state.data.get("paused"):
        result["paused"] = True
        log.info("Auto mode paused by Telegram command; skipping actions")
        return result
    max_actions = int(state.data.get("auto_limit_override") or auto_cfg.get("max_actions_per_run", 1))
    max_per_day = int(auto_cfg.get("max_claims_per_day", 3))
    min_score = int(auto_cfg.get("min_score_auto", 80))
    allowed_repos = {str(r).lower() for r in (auto_cfg.get("allowed_repos") or [])}

    candidates = [
        op
        for op in opportunities
        if op.recommended_action == "claim_now"
        and op.score >= min_score
        and op.issue_number
        and (not allowed_repos or op.repo.lower() in allowed_repos)
        and not _already_acted(state, op.id)
    ]

    # Small docs/typo issues are the safest first automation targets.
    risky = set(auto_cfg.get("avoid_skill_tags", ["devops"]))
    candidates = [op for op in candidates if not risky.intersection(op.skill_tags)]

    for op in candidates:
        if result["attempted"] >= max_actions:
            break
        if _claims_today(state) >= max_per_day:
            result["errors"].append(f"Daily claim limit reached ({max_per_day}).")
            break
        result["attempted"] += 1
        if dry_run:
            result["actions"].append({"id": op.id, "status": "dry_run", "would": "claim + implement + open PR"})
            continue
        try:
            outcome = _execute_one(op, config, state, client, token)
        except Exception as e:
            outcome = {"id": op.id, "status": "failed", "error": str(e)}
        result["actions"].append(outcome)
        if outcome.get("status") == "submitted":
            result["submitted"] += 1
            result["claimed"] += 1
            state.mark_notified(op.to_dict())
        elif outcome.get("claimed"):
            result["claimed"] += 1
            state.mark_notified(op.to_dict())
        if outcome.get("status") == "failed":
            result["errors"].append(f"{op.id}: {outcome.get('error')}")
            record_outcome(state, op.repo, op.skill_tags, "failed")
        try:
            state.save()
        except Exception as e:
            log.warning("State save failed: %s", e)
    return result
