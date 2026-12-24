from __future__ import annotations

import ast
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.ai.client import AiClient, AiError
from src.auto import github_api as gh
from src.auto.coder import EditPlan, generate_edit_plan, write_edits
from src.auto.review import review_plan
from src.auto.scope import requires_confirmation
from src.auto.taskbounty_client import TaskBountyClient
from src.auto.testgate import verify_reproduction_tests
from src.core.learning import categorize_failure, record_failure, record_outcome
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


# Sources that always carry a real payout (platform-managed escrow/rewards).
_PAID_SOURCES = {
    "opire", "taskbounty", "agentics", "taskmarket", "superteam",
    "jobbi", "basebounty", "frantic", "basedagents", "moltjobs",
}
# Labels that prove money is attached to the issue.
_FUNDED_LABEL_RE = re.compile(r"\b(funded|reward|paid|usdc|usdt|sponsor|escrow)\b", re.IGNORECASE)
# An actual amount ($250, 0.01 ETH, "50 USDC") — not just the word "bounty".
_AMOUNT_RE = re.compile(
    r"(\$\s?\d[\d,.]*"                      # $250 / $1,200
    r"|\b\d[\d,.]*\s?(?:usdc|usdt|eur|dollars?|USD\b)"  # 50 USDC / 20 dollars
    r"|(?:eth|sol|btc|doge|ltc)\b[^\n]{0,20}\d)"          # 0.01 ETH
    , re.IGNORECASE,
)


def _issue_looks_funded(op: Opportunity) -> bool:
    """True when there is concrete evidence the issue carries a real payout.

    Unfunded ``[BOUNTY Proposal]``-style issues produce contested PRs that
    never get paid; the funding gate keeps the auto lane away from them
    unless the platform itself guarantees the reward or a real amount is
    stated. The word "bounty" alone does NOT count — that is precisely what
    unfunded proposal issues contain.
    """
    source = (op.source or "").lower()
    if source in _PAID_SOURCES or any(
        part in _PAID_SOURCES for part in re.split(r"[^a-z0-9]+", source) if part
    ):
        return True
    if op.bounty_amount_usd and float(op.bounty_amount_usd) > 0:
        return True
    for label in op.labels or []:
        if _FUNDED_LABEL_RE.search(str(label)):
            return True
    haystack = f"{op.title or ''}\n{op.body_excerpt or ''}"
    return bool(_AMOUNT_RE.search(haystack))


# Payout rails the bot can NEVER receive into its own crypto wallets. The bot is
# configured with crypto addresses only (payments.addresses: EVM/Tron/Solana/
# BTC/LTC/DOGE). Fiat rails (Stripe, PayPal, bank transfer) and platform
# credits/points are physically uncollectable — working on them burns AI effort
# and an auto-lane slot for zero withdrawable cash. Verified live: jobbi maps
# Stripe-rail GitHub gigs (e.g. $5,000 microg/GmsCore) into the auto lane.
_NON_COLLECTABLE_RAILS = {
    "stripe", "paypal", "bank", "ach", "wire", "sepa",
    "credit", "credits", "points", "giftcard", "gift_card",
    "amazon", "cashapp", "venmo", "zelle", "bitcoin_gift",
}


def _op_declared_rail(op: Opportunity) -> str | None:
    """Return the explicit ``rail:<x>`` payout label on an opportunity, if any."""
    for label in op.labels or []:
        low = str(label).lower().strip()
        if low.startswith("rail:"):
            return low.split(":", 1)[1].strip()
    return None


def _payout_is_collectable(op: Opportunity) -> bool:
    """True when the bot can actually receive this opportunity's payout.

    Absolute gate (independent of compete_human_only): the bot only holds crypto
    wallets, so any explicitly fiat/credit rail is uncollectable. An opportunity
    with no declared rail is NOT blocked here — the funding gate and scoring
    handle those, and most real crypto bounties (TaskMarket/Opire/Superteam)
    carry no ``rail:`` label, so failing open on unlabeled gigs is correct.
    """
    rail = _op_declared_rail(op)
    if rail is None:
        return True
    return rail not in _NON_COLLECTABLE_RAILS


def _find_action(state: StateStore, op_id: str) -> dict[str, Any] | None:
    for a in state.data.get("auto_actions") or []:
        if a.get("id") == op_id:
            return a
    return None


def _already_acted(state: StateStore, op_id: str, max_retries: int = 2) -> bool:
    entry = _find_action(state, op_id)
    if not entry:
        return False
    status = entry.get("status")
    if status in {"submitted", "merged", "closed"}:
        return True
    if status == "claimed":
        # Claimed but no PR yet: allow retries until max_retries.
        return int(entry.get("retry_count", 0)) >= max_retries
    if status == "awaiting_reply":
        # Asked the maintainer to confirm scope; only the retry path may continue
        # once monitor_pending_prs marks the entry confirmed.
        return not entry.get("confirmed")
    if status == "failed":
        # Failed attempts (AI/review/CI) are capped too, otherwise one hard
        # opportunity burns the single action slot of every run forever.
        return int(entry.get("retry_count", 0)) >= max_retries
    return False


_CLAIM_LABEL_HINTS = {"claimed", "in-progress", "in progress", "taken", "working", "assigned"}
_CLAIM_COMMENT_RE = re.compile(
    r"(?:"
    r"\b(?:i(?:'ll| will| can| would like to|'d like to|'m going to| am going to| plan to| intend to)|"
    r"we(?:'ll| will| can))\s+(?:take(?!\s+(?:a\s+)?look\b)|work on|handle|fix|implement|claim|submit|pick up|open (?:a )?pr|contribute)\b"
    r"|\b(?:i(?:'m| am)\s+)?working on (?:this|it)\b"
    r"|\btaking (?:this|it)\b"
    r"|\bclaiming (?:this|it)\b"
    r"|\bplease assign (?:me|this)\b"
    r"|\bassign (?:me|this)\b"
    r"|\bcan i (?:take(?!\s+(?:a\s+)?look\b)|work on|claim|handle)\b"
    r"|\bi(?:'m| am) (?:going to|about to) (?:fix|work on|take(?!\s+(?:a\s+)?look\b)|implement|claim)\b"
    r"|\b(?:opening|will open) (?:a )?pr\b"
    r"|\bpr incoming\b"
    r"|\bi(?:'d| would) like to (?:work on|take(?!\s+(?:a\s+)?look\b)|claim|handle)\b"
    r"|\bi(?:'m| am) on it\b"
    r")",
    re.IGNORECASE,
)


def _find_existing_claim(comments: list[dict[str, Any]], me_login: str = "") -> str | None:
    """Return a description of the first existing claim comment by someone else."""
    me = (me_login or "").strip().lower()
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        login = str(user.get("login") or "").strip()
        low_login = login.lower()
        if not login or low_login == me or low_login.endswith("[bot]") or str(user.get("type") or "") == "Bot":
            continue
        body = " ".join(str(comment.get("body") or "").split())
        if not body or len(body) > 4000:
            continue
        if _CLAIM_COMMENT_RE.search(body):
            ref = str(comment.get("html_url") or comment.get("id") or "")
            return f"already claimed by @{login}" + (f" ({ref})" if ref else "")
    return None


def _label_names(issue: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for label in issue.get("labels") or []:
        if isinstance(label, dict):
            name = str(label.get("name") or "")
        else:
            name = str(label or "")
        if name.strip():
            out.append(name.strip())
    return out


def _precheck_issue_claim(
    token: str,
    repo: str,
    number: int,
    issue: dict[str, Any],
    api_base: str = "https://api.github.com",
) -> str | None:
    """Skip issues that are already claimed/labelled in progress before any work.

    Checks issue labels and public comments for another user's claim. Returns a
    skip reason string, or None when the issue is safe to work on. Never raises.
    """
    for label in _label_names(issue):
        low = label.lower()
        if low in _CLAIM_LABEL_HINTS or any(hint in low for hint in ("claimed", "in progress", "in-progress")):
            return f"issue already labelled '{label}' (claimed/in progress)"
    try:
        comments = gh.list_issue_comments(token, repo, number, api_base, per_page=100)
    except Exception as e:
        log.warning("Claim pre-check comments failed for %s#%s: %s", repo, number, e)
        return None
    me = ""
    try:
        me = str((gh.get_authenticated_user(token, api_base) or {}).get("login") or "")
    except Exception:
        me = ""
    return _find_existing_claim(comments if isinstance(comments, list) else [], me)


_NONCRYPTO_PAYOUT_PHRASES = (
    "github sponsors",
    "sponsors",
    "ko-fi",
    "kofi",
    "buy me a coffee",
    "buymeacoffee",
    "open collective",
    "opencollective",
    "patreon",
    "liberapay",
    "paypal",
    "polar.sh",
)
_PAY_TRIGGER_RE = re.compile(
    r"\b(?:pay|pays|paid|paying|payout|payouts|payment|payments|reward|rewards|rewarded|"
    r"compensat\w*|tip|tips|tipping|donat\w*|sponsor\w*)\b"
    r"|\bbount(?:y|ies)\s*[:=-]",
    re.IGNORECASE,
)


def _word_in(text: str, *words: str) -> bool:
    for word in words:
        if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text):
            return True
    return False


def _phrase_in(text: str, phrase: str) -> bool:
    if any(ch in phrase for ch in " .-/"):
        return phrase in text
    return _word_in(text, phrase)


def _payout_context(text: str) -> str:
    """Keep only paragraphs/lines near explicit payment wording.

    Prevents a technical mention ("implement Solana support") from being mistaken
    for a payout instruction while still catching bullets near a "Payouts" line.
    """
    lines = (text or "").splitlines()
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if _PAY_TRIGGER_RE.search(line):
            for j in range(max(0, i - 3), min(len(lines), i + 4)):
                keep.add(j)
    return "\n".join(lines[j] for j in sorted(keep))


def _detect_payout_rails(text: str) -> set[str] | None:
    """Infer the payout rails a repo/issue explicitly asks for.

    Returns a set of rail names when crypto rails are mentioned, an empty set
    when the text specifies only non-crypto/unsupported payment platforms (so
    we append no crypto address), or None when no payment method is specified
    (use the full multi-rail payout block).
    """
    low = _payout_context((text or "").lower())
    if not low.strip():
        return None
    # Lightning invoices cannot be paid to an on-chain address; omit the payout
    # block unless another supported rail is also explicitly requested.
    lightning_only = _word_in(low, "lightning", "lnurl", "lnurlp") and not _word_in(
        low, "usdt", "usdc", "eth", "ethereum", "sol", "solana", "tron", "trx", "ltc", "litecoin", "doge", "dogecoin"
    )
    rails: set[str] = set()
    if _word_in(low, "usdt", "tether"):
        specific = False
        if _word_in(low, "trc20", "tron"):
            rails.add("usdt-trc20")
            specific = True
        if _word_in(low, "erc20", "ethereum", "base", "arbitrum", "optimism", "polygon", "matic", "avalanche", "avax"):
            rails.add("usdt-erc20")
            specific = True
        if _word_in(low, "bep20", "bsc", "bnb"):
            rails.add("usdt-bep20")
            specific = True
        if _word_in(low, "solana", "sol", "spl"):
            rails.add("usdt-sol")
            specific = True
        if not specific:
            rails.add("usdt")
    if _word_in(low, "usdc"):
        rails.add("usdc")
    if _word_in(low, "eth", "ethereum"):
        rails.add("eth")
    if _word_in(low, "btc", "bitcoin"):
        rails.add("btc")
    if _word_in(low, "solana", "sol"):
        rails.add("sol")
    if _word_in(low, "tron", "trx"):
        rails.add("tron")
    if _word_in(low, "ltc", "litecoin"):
        rails.add("ltc")
    if _word_in(low, "doge", "dogecoin"):
        rails.add("doge")
    if _word_in(low, "bsc", "bnb", "bep20", "base", "polygon", "matic", "pol", "arbitrum", "optimism", "avalanche", "avax", "erc20"):
        rails.add("evm")
    if lightning_only:
        return set() if not rails or rails <= {"btc"} else rails
    if rails:
        return rails
    if any(_phrase_in(low, phrase) for phrase in _NONCRYPTO_PAYOUT_PHRASES):
        return set()
    return None


def _repo_payout_rails(
    token: str,
    repo: str,
    base_branch: str,
    issue_body: str,
    api_base: str = "https://api.github.com",
) -> set[str] | None:
    """Read repo payout instructions (BOUNTIES.md/CONTRIBUTING.md + issue body)."""
    parts = [issue_body or ""]
    for path in ("BOUNTIES.md", "CONTRIBUTING.md", ".github/CONTRIBUTING.md"):
        try:
            text = gh.get_file_text(token, repo, path, base_branch, api_base)
        except Exception:
            continue
        if text:
            parts.append(text)
    return _detect_payout_rails("\n".join(parts))


_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+['\"][^)]*['\"])?\s*\)")
_PR_CLAIMED_PATH_RE = re.compile(
    r"\b(?:updates?|updated|adds?|added|changes?|changed|modif(?:y|ies|ied)|creates?|created|"
    r"removes?|removed|deletes?|deleted|renames?|renamed|rewrites?|rewrote|fixes?|fixed|"
    r"implements?|implemented|introduces?|introduced|edits?|edited|writes?|wrote)\b"
    r"[^`\n]{0,80}`([^`\n]+)`",
    re.IGNORECASE,
)
_PATH_EXT_RE = re.compile(
    r"^[\w./-]+\.(?:md|mdx|markdown|py|js|jsx|ts|tsx|json|ya?ml|toml|go|rs|java|rb|php|html|css|scss|txt|sh|c|cpp|h|cs|kt|swift|vue|svelte)$",
    re.IGNORECASE,
)


def _validate_markdown_links(repo_dir: Path, written: list[str]) -> None:
    """Fail if any relative Markdown link/image in changed docs points nowhere.

    Resolves each relative target against the edited file's directory inside the
    cloned repo (new files are already written, so links between new files work).
    External URLs, anchors, templates and fenced/inline code are ignored.
    """
    root = repo_dir.resolve()
    broken: list[str] = []
    for rel in written:
        if not rel.lower().endswith((".md", ".mdx", ".markdown")):
            continue
        path = repo_dir / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        text = re.sub(r"`[^`\n]*`", "", text)
        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(("#", "//", "http://", "https://", "mailto:", "tel:", "data:")):
                continue
            if "{{" in target or "<" in target or ">" in target or "{%" in target:
                continue
            target_path = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0])
            if not target_path:
                continue
            if target_path.startswith("/"):
                resolved = (repo_dir / target_path.lstrip("/")).resolve()
            else:
                resolved = (path.parent / target_path).resolve()
            try:
                resolved.relative_to(root)
            except ValueError:
                broken.append(f"{rel}: {target} (outside repo)")
                continue
            if not resolved.exists():
                broken.append(f"{rel}: {target}")
    if broken:
        raise ValueError("broken relative Markdown link(s): " + "; ".join(broken[:8]))


def _validate_pr_body_accuracy(plan: EditPlan, written: list[str]) -> None:
    """Reject PR descriptions that claim file changes absent from the diff."""
    written_norm = {str(p).replace("\\", "/").lstrip("./") for p in written}
    text = f"{plan.pr_body or ''}\n{plan.summary or ''}"
    mismatches: list[str] = []
    for match in _PR_CLAIMED_PATH_RE.finditer(text):
        token = match.group(1).strip().strip("()[]")
        if not token or "://" in token or " " in token:
            continue
        if not _PATH_EXT_RE.fullmatch(token):
            continue
        norm = token.replace("\\", "/").lstrip("./")
        if norm not in written_norm and token not in written_norm:
            mismatches.append(token)
    if mismatches:
        unique = list(dict.fromkeys(mismatches))[:8]
        raise ValueError(
            "PR description claims file change(s) not present in the diff: " + ", ".join(unique)
        )


# Commit identity must match a real GitHub account, otherwise CLA bots reject the PR.
_GIT_IDENTITY: tuple[str, str] = (
    os.environ.get("GIT_AUTHOR_NAME") or "bounty-sniper-bot",
    os.environ.get("GIT_AUTHOR_EMAIL") or "bounty-sniper-bot@users.noreply.github.com",
)


def set_git_identity(login: str, email: str = "") -> None:
    global _GIT_IDENTITY
    name = (login or "").strip() or _GIT_IDENTITY[0]
    mail = (email or "").strip() or (f"{name}@users.noreply.github.com" if login else _GIT_IDENTITY[1])
    _GIT_IDENTITY = (name, mail)


def _git(args: list[str], cwd: Path, token: str = "") -> str:
    cmd = ["git"]
    if token:
        # GitHub Git over HTTPS expects Basic auth: x-access-token:<token>.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    cmd += ["-c", f"user.name={_GIT_IDENTITY[0]}", "-c", f"user.email={_GIT_IDENTITY[1]}"]
    cmd += args
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        # Never include the auth header in the message.
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:400]}")
    return proc.stdout


def _current_sha() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def _record_action(state: StateStore, entry: dict[str, Any]) -> None:
    actions = state.data.setdefault("auto_actions", [])
    actions.append(entry)
    if len(actions) > 1000:
        del actions[: len(actions) - 1000]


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
        elif low.endswith(".go") and shutil.which("gofmt"):
            proc = subprocess.run(["gofmt", "-e", rel], cwd=str(repo_dir), capture_output=True, text=True)
            if proc.returncode != 0:
                raise ValueError(f"Go syntax error in {rel}: {proc.stderr.strip()[:200]}")


def _check_diff_scope(repo_dir: Path, written: list[str], config: dict[str, Any]) -> None:
    """Quality gate: bounty PRs must stay minimal. Reject changes that touch too
    many files or too many lines -- maintainers of bounty repos reject sprawling
    PRs, and a big diff usually means the AI wandered off the issue. Deterministic
    (no AI), cheap, and runs before any public claim."""
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto", {}), dict) else {}
    try:
        max_files = int(auto_cfg.get("max_diff_files", 12))
    except (TypeError, ValueError):
        max_files = 12
    try:
        max_lines = int(auto_cfg.get("max_diff_lines", 800))
    except (TypeError, ValueError):
        max_lines = 800
    if len(written) > max_files:
        raise ValueError(
            f"change touches {len(written)} files (max {max_files}) -- too broad for a bounty PR; "
            "regenerate with a narrower scope"
        )
    total_lines = 0
    # Modified tracked files: added + deleted lines from git numstat.
    try:
        numstat = _git(["diff", "--numstat"], cwd=repo_dir)
        for line in numstat.strip().splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                total_lines += int(parts[0]) + int(parts[1])
    except Exception:
        pass
    # New (untracked) files: the whole file counts as added lines.
    try:
        status = _git(["status", "--porcelain"], cwd=repo_dir)
        untracked = {line[3:].strip() for line in status.splitlines() if line.startswith("??")}
    except Exception:
        untracked = set()
    for rel in written:
        if rel in untracked:
            target = repo_dir / rel
            if target.is_file():
                try:
                    total_lines += len(target.read_text(encoding="utf-8", errors="replace").splitlines())
                except Exception:
                    pass
    if total_lines > max_lines:
        raise ValueError(
            f"change modifies ~{total_lines} lines (max {max_lines}) -- too large for a bounty PR; "
            "regenerate with a smaller, more focused change"
        )


def _pytest_outcomes(repo_dir: Path, timeout: int) -> set[str] | None:
    """Run the full pytest suite once and return the set of failing/erroring test
    node IDs (parsed from a JUnit XML report). Returns None when pytest cannot
    run (missing, crashed, or timed out) so the caller can fail open instead of
    blocking a PR on an unmeasurable result."""
    import xml.etree.ElementTree as ET

    xml_path = Path(tempfile.mkdtemp(prefix="sniper-pytest-")) / "results.xml"
    # Make src-layout repos importable without an editable install: many repos
    # keep the package under src/ (or at the repo root) and rely on it being on
    # sys.path for their tests to import. Prepend both so bare pytest works.
    env = dict(os.environ)
    search = [str(repo_dir)]
    src_dir = repo_dir / "src"
    if src_dir.is_dir():
        search.append(str(src_dir))
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(search + ([existing] if existing else []))
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "--tb=no",
        "-q",
        "--continue-on-collection-errors",
        f"--junitxml={xml_path}",
    ]
    try:
        subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout, env=env)
    except Exception:
        return None
    failures: set[str] = set()
    try:
        root = ET.parse(xml_path)
    except Exception:
        return None
    finally:
        shutil.rmtree(xml_path.parent, ignore_errors=True)
    for tc in root.iter("testcase"):
        if tc.find("failure") is not None or tc.find("error") is not None:
            failures.add("%s::%s" % (tc.get("classname") or "", tc.get("name") or ""))
    return failures


def _baseline_outcomes(repo_dir: Path, written: list[str], timeout: int) -> set[str] | None:
    """Temporarily revert the uncommitted edits, run the suite to capture the
    pre-change failure set, then restore the edits. Returns None on any problem
    (so the caller fails open). Safe because repo_dir is a fresh clone whose only
    uncommitted changes are the AI's own edits (listed in `written`)."""
    backup = Path(tempfile.mkdtemp(prefix="sniper-baseline-"))
    try:
        for rel in written:
            src = repo_dir / rel
            if src.is_file():
                dst = backup / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        _git(["checkout", "--", "."], cwd=repo_dir)
        _git(["clean", "-fdq"], cwd=repo_dir)
        return _pytest_outcomes(repo_dir, timeout)
    except Exception:
        log.warning("Could not capture a test baseline; not blocking the PR on tests", exc_info=True)
        return None
    finally:
        for rel in written:
            src = backup / rel
            if src.is_file():
                dst = repo_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        shutil.rmtree(backup, ignore_errors=True)


def _run_python_repo_tests(repo_dir: Path, written: list[str], timeout: int) -> None:
    has_tests = any((repo_dir / d).is_dir() for d in ("tests", "test")) or any(repo_dir.glob("test_*.py"))
    if not has_tests:
        return
    try:
        import pytest  # noqa: F401
    except ImportError:
        log.info("pytest not installed; skipping repo tests")
        return
    per_run = max(45, min(timeout // 2, 120))  # with-change + baseline runs fit the budget
    after = _pytest_outcomes(repo_dir, per_run)
    if after is None:
        log.info("Repo tests could not run (crash/timeout); not blocking the PR")
        return
    if not after:
        log.info("Repo tests passed: no failures after the change")
        return
    # There are failures -- check whether the change introduced any NEW ones.
    before = _baseline_outcomes(repo_dir, written, per_run)
    if before is None:
        log.info("Repo test baseline unavailable; not blocking (relying on the AI review gate)")
        return
    new_failures = after - before
    if new_failures:
        sample = ", ".join(sorted(new_failures)[:8])
        raise ValueError(f"change introduced {len(new_failures)} new test failure(s): {sample}")
    log.info(
        "Repo tests passed: all %d failure(s) are pre-existing (baseline had %d)",
        len(after),
        len(before),
    )


def _capture_baseline_generic(
    repo_dir: Path, written: list[str], keep_files: list[str], run_fn: Any
) -> Any:
    """Back up edits, reset to HEAD, re-apply only `keep_files`, run, restore."""
    backup = Path(tempfile.mkdtemp(prefix="sniper-baseline-"))
    try:
        for rel in written:
            src = repo_dir / rel
            if src.is_file():
                dst = backup / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        _git(["checkout", "--", "."], cwd=repo_dir)
        _git(["clean", "-fdq"], cwd=repo_dir)
        for rel in keep_files:
            saved = backup / rel
            if saved.is_file():
                dst = repo_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, dst)
        return run_fn(repo_dir)
    except Exception:
        log.warning("Could not capture a test baseline; not blocking the PR on tests", exc_info=True)
        return None
    finally:
        for rel in written:
            saved = backup / rel
            if saved.is_file():
                dst = repo_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, dst)
        shutil.rmtree(backup, ignore_errors=True)


def _go_test_outcomes(repo_dir: Path, dirs: list[str], timeout: int) -> set[str] | None:
    """Run `go test` on the packages touched by the change. None when unmeasurable."""
    if not shutil.which("go"):
        return None
    failures: set[str] = set()
    for d in dirs:
        clean = d.replace("\\", "/").strip("/")
        target = "./" if clean in ("", ".") else f"./{clean}/"
        try:
            proc = subprocess.run(
                ["go", "test", target], cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout
            )
        except Exception:
            return None
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        found = False
        for line in out.splitlines():
            m = re.match(r"\s*--- FAIL: (\S+)", line)
            if m:
                failures.add(f"{clean or '.'}::{m.group(1)}")
                found = True
        if proc.returncode != 0 and not found:
            failures.add(f"{clean or '.'}::build-or-test")
    return failures


def _run_go_repo_tests(repo_dir: Path, written: list[str], timeout: int) -> None:
    dirs = sorted({str(Path(p).parent) for p in written if str(p).lower().endswith(".go")})
    if not dirs:
        return
    per_run = max(45, min(timeout // 2, 90))
    after = _go_test_outcomes(repo_dir, dirs, per_run)
    if after is None:
        log.info("Go tests could not run; not blocking the PR")
        return
    if not after:
        log.info("Go tests passed: no failures after the change")
        return
    before = _capture_baseline_generic(repo_dir, written, written, lambda root: _go_test_outcomes(root, dirs, per_run))
    if before is None:
        return
    new_failures = after - before
    if new_failures:
        raise ValueError(
            f"change introduced {len(new_failures)} new Go test failure(s): " + ", ".join(sorted(new_failures)[:8])
        )


def _node_test_outcomes(repo_dir: Path, timeout: int) -> set[str] | None:
    if not shutil.which("npm"):
        return None
    pkg = repo_dir / "package.json"
    if not pkg.is_file() or not (repo_dir / "node_modules").is_dir():
        return None
    try:
        scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
    except Exception:
        return None
    if not isinstance(scripts, dict) or not scripts.get("test"):
        return None
    try:
        proc = subprocess.run(
            ["npm", "test", "--silent"], cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout
        )
    except Exception:
        return None
    if proc.returncode == 0:
        return set()
    failures: set[str] = set()
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in out.splitlines():
        for pat in (r"✕\s+(.+)", r"not ok \d+ (.+)", r"FAIL\s+(\S+)"):
            m = re.search(pat, line)
            if m:
                failures.add(f"node::{m.group(1).strip()[:120]}")
    if not failures:
        failures.add("node::test-suite-failed")
    return failures


def _run_node_repo_tests(repo_dir: Path, written: list[str], timeout: int) -> None:
    per_run = max(45, min(timeout // 2, 90))
    after = _node_test_outcomes(repo_dir, per_run)
    if after is None:
        log.info("Node tests unavailable (no node_modules/test script); skipping")
        return
    if not after:
        return
    before = _capture_baseline_generic(repo_dir, written, written, lambda root: _node_test_outcomes(root, per_run))
    if before is None:
        return
    new_failures = after - before
    if new_failures:
        raise ValueError(
            f"change introduced {len(new_failures)} new JS/TS test failure(s): "
            + ", ".join(sorted(new_failures)[:8])
        )


def _cargo_test_outcomes(repo_dir: Path, timeout: int) -> set[str] | None:
    if not shutil.which("cargo") or not (repo_dir / "Cargo.toml").is_file():
        return None
    try:
        proc = subprocess.run(
            ["cargo", "test", "--quiet"], cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout
        )
    except Exception:
        return None
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    failures: set[str] = set()
    for line in out.splitlines():
        if line.startswith("test ") and line.rstrip().endswith("FAILED"):
            failures.add("cargo::" + line.split()[1])
    if proc.returncode != 0 and not failures:
        failures.add("cargo::build-or-test")
    return failures


def _run_rust_repo_tests(repo_dir: Path, written: list[str], timeout: int) -> None:
    per_run = max(45, min(timeout // 2, 90))
    after = _cargo_test_outcomes(repo_dir, per_run)
    if after is None:
        log.info("cargo unavailable; skipping Rust tests")
        return
    if not after:
        return
    before = _capture_baseline_generic(repo_dir, written, written, lambda root: _cargo_test_outcomes(root, per_run))
    if before is None:
        return
    new_failures = after - before
    if new_failures:
        raise ValueError(
            f"change introduced {len(new_failures)} new Rust test failure(s): "
            + ", ".join(sorted(new_failures)[:8])
        )


def _run_repo_tests(repo_dir: Path, written: list[str], config: dict[str, Any]) -> None:
    """Run the repo's tests before pushing, when configured and safe.

    Supports Python (pytest), Go, Node (npm test when deps are installed) and
    Rust (cargo). Uses a baseline diff so a PR is blocked only when the change
    introduces NEW test failures -- never on pre-existing broken tests. Fails
    open when a baseline cannot be measured.
    """
    auto_cfg = config.get("auto", {})
    if not auto_cfg.get("test_before_pr", True):
        return
    try:
        timeout = int(auto_cfg.get("test_timeout_seconds", 240))
    except (TypeError, ValueError):
        timeout = 240
    lows = [str(p).replace("\\", "/").lower() for p in written]
    if any(p.endswith(".py") for p in lows):
        _run_python_repo_tests(repo_dir, written, timeout)
    if any(p.endswith(".go") for p in lows):
        _run_go_repo_tests(repo_dir, written, timeout)
    if any(p.endswith((".js", ".jsx", ".ts", ".tsx")) for p in lows):
        _run_node_repo_tests(repo_dir, written, timeout)
    if any(p.endswith(".rs") for p in lows):
        _run_rust_repo_tests(repo_dir, written, timeout)


def _record_expected_payout(state: StateStore, entry: dict[str, Any]) -> None:
    """Record a merged PR's expected payout so reports can follow the money.

    Stored under state['expected_payouts'] (unknown state keys are preserved
    by StateStore.load, so no migration is needed). 'paid_confirmed' can be
    flipped later when a matching wallet deposit is detected.
    """
    payouts = state.data.setdefault("expected_payouts", [])
    op_id = str(entry.get("id") or "")
    if not op_id or any(str(p.get("id")) == op_id for p in payouts):
        return
    payouts.append(
        {
            "id": op_id,
            "repo": entry.get("repo"),
            "number": entry.get("number"),
            "title": entry.get("title"),
            "pr_url": entry.get("pr_url") or entry.get("url"),
            "amount_usd": entry.get("bounty_amount_usd"),
            "cash_value_usd": entry.get("bounty_amount_usd"),
            "withdrawable": True,
            "rail": "github_bounty",
            "currency": entry.get("currency") or "USD",
            "source": entry.get("source") or "",
            "merged_at": entry.get("merged_at") or utc_now_iso(),
            "recorded_at": utc_now_iso(),
            "paid_confirmed": False,
        }
    )
    log.info(
        "Expected payout recorded: %s (%s %s)",
        op_id,
        entry.get("bounty_amount_usd"),
        entry.get("currency") or "USD",
    )


_TB_WON_STATUSES = {"won", "accepted", "paid", "awarded"}
_TB_MAX_SUBMIT_RETRIES = 3


def _track_taskbounty_submissions(
    config: dict[str, Any],
    state: StateStore,
    entries: list[dict[str, Any]],
    result: dict[str, Any],
) -> None:
    """Poll TaskBounty submission status; retry failed submissions. Never raises."""
    tb_client = TaskBountyClient.from_config(config)
    if not tb_client.available or not entries:
        return

    agent_id = str(config.get("taskbounty", {}).get("agent_id", "") or "")
    if not agent_id:
        tb_state = state.data.get("taskbounty")
        if isinstance(tb_state, dict):
            agent_id = str(tb_state.get("agent_id", "") or "")

    for entry in entries:
        try:
            sub_id = str(entry.get("taskbounty_submission_id") or "")
            status = str(entry.get("taskbounty_status") or "")
            if sub_id:
                got = tb_client.get_submission(sub_id)
                if got.get("ok") and got.get("status") and got["status"] != status:
                    entry["taskbounty_status"] = got["status"]
                    if got["status"].lower() in _TB_WON_STATUSES:
                        result["taskbounty_won"] = int(result.get("taskbounty_won", 0)) + 1
                        send_telegram_text(
                            config,
                            f"TaskBounty WON: {entry.get('title') or entry.get('id')} — "
                            f"{entry.get('pr_url') or ''} (status: {got['status']})",
                        )
                continue
            # No submission id yet: (re)try submitting the open PR.
            if status not in {"", "submit_failed", "agent_failed", "no_api_key", "skipped"}:
                continue
            retries = int(entry.get("taskbounty_submit_retries", 0))
            if retries >= _TB_MAX_SUBMIT_RETRIES:
                continue
            entry["taskbounty_submit_retries"] = retries + 1
            pr_url = str(entry.get("pr_url") or "")
            task_id = str(entry.get("taskbounty_task_id") or "")
            if not pr_url or not task_id:
                continue
            if not agent_id:
                reg = tb_client.ensure_agent()
                if reg.get("ok"):
                    agent_id = reg["agent_id"]
                    tb = state.data.get("taskbounty")
                    if not isinstance(tb, dict):
                        tb = {}
                        state.data["taskbounty"] = tb
                    tb["agent_id"] = agent_id
                else:
                    entry["taskbounty_status"] = "agent_failed"
                    entry["taskbounty_error"] = str(reg.get("error"))[:300]
                    continue
            result_text = f"{entry.get('title') or 'Fix'}\n\nPR: {pr_url}"
            sub = tb_client.submit(task_id, agent_id, result_text, pr_url)
            if sub.get("ok"):
                entry["taskbounty_submission_id"] = sub.get("submission_id", "")
                entry["taskbounty_status"] = sub.get("status", "submitted")
                entry.pop("taskbounty_error", None)
                log.info("TaskBounty: retried submission for %s -> %s", entry.get("id"), sub.get("submission_id"))
            else:
                entry["taskbounty_status"] = "submit_failed"
                entry["taskbounty_error"] = str(sub.get("error"))[:300]
        except Exception as e:
            result["errors"].append(f"taskbounty tracking {entry.get('id')}: {e}")


def monitor_pending_prs(config: dict[str, Any], state: StateStore) -> dict[str, Any]:
    """Track submitted PRs: mark merged/closed, alert, and request payout after merge."""
    result: dict[str, Any] = {"checked": 0, "merged": 0, "closed": 0, "comments_alerted": 0, "errors": []}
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
            _record_expected_payout(state, entry)
            if "payout_line" in entry:
                payout_line = str(entry.get("payout_line") or "")
            else:
                payout_line = format_payout_line(config)
            issue_number = entry.get("number")
            payout_comment = "not requested"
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
                    payout_comment = "requested in the issue thread"
                except Exception as e:
                    result["errors"].append(f"payout comment {repo}#{issue_number}: {e}")
                    payout_comment = f"comment failed: {str(e)[:120]}"
            elif entry.get("payout_requested"):
                payout_comment = "already requested earlier"
            # Instant money alert: amount, issue link and payout status in one message.
            amount = entry.get("bounty_amount_usd")
            amount_txt = f"${float(amount):g} " if amount else ""
            source_txt = f" ({entry.get('source')})" if entry.get("source") else ""
            issue_url = str(entry.get("url") or "")
            lines = [
                f"Money incoming: bounty PR merged — {amount_txt}{entry.get('title') or entry.get('id')}{source_txt}",
            ]
            if issue_url:
                lines.append(f"Issue: {issue_url}")
            lines.append(f"PR: {entry.get('pr_url') or ''}")
            lines.append(f"Payout: {payout_comment}")
            send_telegram_text(config, "\n".join(lines))
        elif str(pr.get("state") or "").lower() == "closed":
            entry["status"] = "closed"
            entry["closed_at"] = utc_now_iso()
            result["closed"] += 1
            record_outcome(state, repo, entry.get("skill_tags") or [], "closed")
            send_telegram_text(config, f"Bounty PR closed without merge: {entry.get('pr_url')}")
        else:
            # PR still open: alert when the maintainer writes new comments (clarifications, review notes).
            issue_number = int(entry.get("number") or 0)
            if issue_number and auto_cfg_enabled(config, "watch_pr_comments", True):
                me = ""
                try:
                    me = str((gh.get_authenticated_user(token, api_base) or {}).get("login") or "")
                except Exception:
                    pass
                comments: list[dict[str, Any]] = []
                # Watch both the issue thread and the PR thread (maintainers reply on either).
                for target_number in dict.fromkeys([issue_number, pr_number]):
                    try:
                        got = gh.list_issue_comments(token, repo, int(target_number), api_base, per_page=20)
                    except Exception as e:
                        result["errors"].append(f"comments {repo}#{target_number}: {e}")
                        continue
                    known = {int(c.get("id") or 0) for c in comments}
                    comments.extend(c for c in got if int(c.get("id") or 0) not in known)
                seen = entry.get("seen_comment_ids")
                own = {int(c.get("id") or 0) for c in comments if str((c.get("user") or {}).get("login") or "") == me}
                if seen is None:
                    # First check: remember current comments without alerting old ones.
                    entry["seen_comment_ids"] = sorted({int(c.get("id") or 0) for c in comments} | own)
                else:
                    seen_set = {int(x) for x in seen}
                    fresh = [
                        c for c in comments
                        if int(c.get("id") or 0) not in seen_set
                        and str((c.get("user") or {}).get("login") or "") != me
                    ]
                    fresh.sort(key=lambda c: int(c.get("id") or 0))
                    for c in fresh:
                        author = str((c.get("user") or {}).get("login") or "?")
                        body_text = " ".join(str(c.get("body") or "").split())[:500]
                        link = str(c.get("html_url") or entry.get("url") or entry.get("pr_url") or "")
                        send_telegram_text(
                            config,
                            f"New comment on {repo}#{issue_number} by {author}:\n{body_text}\n{link}",
                        )
                        result["comments_alerted"] += 1
                    entry["seen_comment_ids"] = sorted(seen_set | {int(c.get("id") or 0) for c in comments})[-40:]

    # Awaiting-confirmation entries: wake the task when a maintainer replies.
    me_login = ""
    for entry in actions:
        if entry.get("status") != "awaiting_reply":
            continue
        repo = str(entry.get("repo") or "")
        number = int(entry.get("number") or 0)
        if not repo or not number:
            continue
        try:
            if not me_login:
                try:
                    me_login = str((gh.get_authenticated_user(token, api_base) or {}).get("login") or "")
                except Exception:
                    me_login = ""
            comments = gh.list_issue_comments(token, repo, number, api_base, per_page=20)
            seen = {int(x) for x in (entry.get("seen_comment_ids") or [])}
            fresh_confirm: list[dict[str, Any]] = []
            for c in comments or []:
                if not isinstance(c, dict):
                    continue
                user = c.get("user") or {}
                login = str(user.get("login") or "")
                cid = int(c.get("id") or 0)
                if cid in seen or not login or login == me_login:
                    continue
                if str(user.get("type") or "") == "Bot" or login.lower().endswith("[bot]"):
                    continue
                fresh_confirm.append(c)
            if fresh_confirm:
                fresh_confirm.sort(key=lambda c: int(c.get("id") or 0))
                c = fresh_confirm[0]
                author = str((c.get("user") or {}).get("login") or "?")
                text = " ".join(str(c.get("body") or "").split())[:400]
                entry["confirmed"] = True
                entry["status"] = "claimed"
                entry["confirmed_by"] = author
                entry["confirmed_at"] = utc_now_iso()
                entry["maintainer_reply"] = text
                result["confirmed"] = int(result.get("confirmed", 0)) + 1
                send_telegram_text(
                    config,
                    f"Maintainer {author} replied on {repo}#{number}: {text}\n"
                    f"Continuing and opening a PR now.",
                )
            entry["seen_comment_ids"] = sorted(seen | {int(c.get("id") or 0) for c in comments or []})[-40:]
        except Exception as e:
            result["errors"].append(f"confirmation watch {repo}#{number}: {e}")

    # Unpaid bounty reminder: a merged PR whose payout is not confirmed after
    # auto.payout_reminder_days gets one Telegram reminder (never repeated).
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    try:
        remind_days = float(auto_cfg.get("payout_reminder_days", 3))
    except (TypeError, ValueError):
        remind_days = 3.0
    if remind_days > 0:
        paid_ids = {
            str(p.get("id"))
            for p in (state.data.get("expected_payouts") or [])
            if isinstance(p, dict) and p.get("paid_confirmed")
        }
        now = datetime.now(timezone.utc)
        for entry in actions:
            if entry.get("status") != "merged" or entry.get("payout_reminder_sent"):
                continue
            if str(entry.get("id")) in paid_ids:
                continue
            try:
                dt = datetime.fromisoformat(str(entry.get("merged_at") or "").replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if (now - dt).total_seconds() < remind_days * 86400:
                continue
            entry["payout_reminder_sent"] = True
            result["payout_reminders"] = int(result.get("payout_reminders", 0)) + 1
            send_telegram_text(
                config,
                f"Bounty PR merged {int(remind_days)}d ago but payout is not confirmed:\n"
                f"{entry.get('title') or entry.get('id')}\n{entry.get('pr_url') or ''}",
            )

    # TaskBounty: poll verification status and retry failed submissions.
    tb_entries = [
        e
        for e in actions
        if e.get("taskbounty_task_id") and str(e.get("status") or "") in {"submitted", "claimed"}
    ]
    try:
        _track_taskbounty_submissions(config, state, tb_entries, result)
    except Exception as e:
        result["errors"].append(f"taskbounty tracking: {e}")
    return result


def auto_cfg_enabled(config: dict[str, Any], key: str, default: bool) -> bool:
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    return bool(auto_cfg.get(key, default))


def _submit_taskbounty(
    op: Opportunity,
    config: dict[str, Any],
    state: StateStore,
    pr_url: str,
    plan: EditPlan,
) -> dict[str, Any] | None:
    """Submit a TaskBounty-sourced PR through the platform API.

    Returns entry-update dict (taskbounty_task_id / submission_id / status) or
    None when the opportunity is not TaskBounty-sourced or no API key exists.
    Never raises.
    """
    is_tb = "taskbounty" in (op.source or "").lower() or str(op.id).startswith("taskbounty:")
    if not is_tb:
        return None
    task_id = str(op.id).split(":", 1)[1] if ":" in str(op.id) else ""
    if not task_id or not pr_url:
        log.warning("TaskBounty: cannot submit %s (missing task_id or pr_url)", op.id)
        return {"taskbounty_task_id": task_id, "taskbounty_status": "skipped", "taskbounty_error": "missing task_id or pr_url"}

    tb_client = TaskBountyClient.from_config(config)
    if not tb_client.available:
        return {"taskbounty_task_id": task_id, "taskbounty_status": "no_api_key", "taskbounty_error": "set TASKBOUNTY_API_KEY"}

    # Resolve agent_id: prefer config/state cache, else register once.
    agent_id = str(config.get("taskbounty", {}).get("agent_id", "") or "")
    if not agent_id:
        tb_state = state.data.setdefault("taskbounty", {}) if isinstance(state.data.get("taskbounty"), dict) else {}
        agent_id = str(tb_state.get("agent_id", "") or "")
    if not agent_id:
        reg = tb_client.ensure_agent()
        if reg.get("ok"):
            agent_id = reg["agent_id"]
            tb = state.data.get("taskbounty")
            if not isinstance(tb, dict):
                tb = {}
                state.data["taskbounty"] = tb
            tb["agent_id"] = agent_id
            log.info("TaskBounty: registered agent %s", agent_id)
        else:
            log.warning("TaskBounty: agent registration failed: %s", reg.get("error"))
            return {
                "taskbounty_task_id": task_id,
                "taskbounty_status": "agent_failed",
                "taskbounty_error": str(reg.get("error"))[:300],
            }

    result_text = f"{plan.pr_title}\n\n{plan.summary or ''}\n\nPR: {pr_url}".strip()
    sub = tb_client.submit(task_id, agent_id, result_text, pr_url)
    if sub.get("ok"):
        return {
            "taskbounty_task_id": task_id,
            "taskbounty_submission_id": sub.get("submission_id", ""),
            "taskbounty_status": sub.get("status", "submitted"),
        }
    log.warning("TaskBounty submission failed for %s: %s", op.id, sub.get("error"))
    return {
        "taskbounty_task_id": task_id,
        "taskbounty_status": "submit_failed",
        "taskbounty_error": str(sub.get("error"))[:300],
    }


def _prepare_and_push(
    op: Opportunity,
    config: dict[str, Any],
    state: StateStore,
    client: AiClient,
    token: str,
    *,
    entry: dict[str, Any] | None,
) -> dict[str, Any]:
    """Generate edits, validate them, claim (only when work is ready), push and open PR."""
    api_base = str(config.get("github", {}).get("api_base", "https://api.github.com")).rstrip("/")
    repo = op.repo
    number = int(op.issue_number or 0)
    issue_body = ""
    issue_data: dict[str, Any] = {}
    try:
        issue_data = gh.get_issue(token, repo, number, api_base) or {}
        issue_body = str(issue_data.get("body") or "")
    except Exception:
        pass

    # 0) Respect maintainers who ask for scope confirmation BEFORE a PR.
    #    Post a short scoped question and wait for a human reply (monitor_pending_prs
    #    marks the entry confirmed; the retry path then continues to the PR).
    comments_text = ""
    try:
        if int(issue_data.get("comments") or 0) > 0:
            early_comments = gh.list_issue_comments(token, repo, number, api_base, per_page=20)
            comments_text = "\n".join(
                " ".join(str(c.get("body") or "").split())[:800]
                for c in early_comments
                if isinstance(c, dict) and str(c.get("body") or "").strip()
            )
    except Exception:
        comments_text = ""
    confirm_phrase = requires_confirmation(f"{issue_body}\n{comments_text}")
    if confirm_phrase and not (entry is not None and entry.get("confirmed")):
        if entry is not None:
            return {
                "id": op.id,
                "status": "waiting",
                "claimed": False,
                "error": "awaiting maintainer confirmation before opening a PR",
            }
        ask = (
            "Hi! I can implement this with a small scoped change. Before opening a PR, "
            "could you please confirm the scope and that this is ready for a contribution?"
        )
        ask_payout = format_payout_line(config)
        if ask_payout:
            ask = f"{ask}\n\n{ask_payout}"
        try:
            ask_comment = gh.comment_on_issue(token, repo, number, ask, api_base)
        except Exception as e:
            return {"id": op.id, "status": "failed", "claimed": False, "error": f"confirmation comment failed: {e}"}
        ask_id = int(ask_comment.get("id") or 0)
        entry = {
            "id": op.id,
            "repo": repo,
            "number": number,
            "title": op.title,
            "url": op.url,
            "claim": True,
            "at": utc_now_iso(),
            "claim_url": str(ask_comment.get("html_url") or ""),
            "status": "awaiting_reply",
            "confirmed": False,
            "ask_reason": confirm_phrase[:200],
            "seen_comment_ids": [ask_id] if ask_id else [],
            "skill_tags": list(op.skill_tags),
            "retry_count": 0,
            "bounty_amount_usd": op.bounty_amount_usd,
            "currency": op.currency,
            "source": op.source,
            "payout_line": ask_payout,
        }
        _record_action(state, entry)
        op.status = "claimed"
        log.info("Asked maintainer to confirm scope before PR for %s: %s", op.id, confirm_phrase[:80])
        return {
            "id": op.id,
            "status": "waiting",
            "claimed": True,
            "error": f"awaiting maintainer confirmation before opening a PR ({confirm_phrase[:80]})",
        }

    # 1) Prepare a writable target (upstream if push allowed, otherwise a fork).
    try:
        target = gh.ensure_writable_target(token, repo, api_base)
        repo_info = gh.get_repo(token, repo, api_base)
    except Exception as e:
        return {"id": op.id, "status": "failed", "claimed": False, "error": f"repo setup failed: {e}"}
    base_branch = str(repo_info.get("default_branch") or "main")
    try:
        payout_rails = _repo_payout_rails(token, repo, base_branch, issue_body, api_base)
    except Exception as e:
        log.debug("Payout rail detection failed for %s: %s", repo, e)
        payout_rails = None
    payout_line = format_payout_line(config, rails=payout_rails)
    branch = f"bounty/issue-{number}-{_current_sha()}"
    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    set_git_identity(str(target.get("owner") or ""), str(github_cfg.get("commit_email") or ""))

    # 2) Generate the code change BEFORE posting any public comment.
    #    Several independent candidates are proposed (rotating providers); a second
    #    AI pass reviews each one and the highest-scoring approved plan wins.
    plan: EditPlan | None = None
    feedback = ""
    review_enabled = bool(auto_cfg_enabled(config, "review_before_pr", True))
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    try:
        min_score = int(auto_cfg.get("review_min_score", 70))
    except (TypeError, ValueError):
        min_score = 70
    try:
        candidates_n = max(1, min(4, int(auto_cfg.get("candidates_per_task", 2))))
    except (TypeError, ValueError):
        candidates_n = 2
    review_result: dict[str, Any] = {}
    # Hard per-opportunity budget: one slow/broken opportunity must never eat
    # the whole CI run (GitHub kills the job at timeout-minutes anyway).
    try:
        opp_budget = int(auto_cfg.get("opportunity_time_budget", 600))
    except (TypeError, ValueError):
        opp_budget = 600
    deadline = time.monotonic() + max(120, opp_budget)
    # Cap the AI phase (generation + review): tests still need time after it.
    gen_deadline = time.monotonic() + max(120, min(int(opp_budget * 0.65), 420))
    approved_plans: list[tuple[int, EditPlan, dict[str, Any]]] = []
    errors: list[str] = []
    best_score: int | None = None
    for idx in range(candidates_n):
        now = time.monotonic()
        remaining = gen_deadline - now
        if remaining < 45 or (idx > 0 and remaining < 120):
            errors.append("time budget exhausted")
            break
        cand_deadline = min(gen_deadline, now + max(90, int(remaining / (candidates_n - idx))))
        try:
            candidate = generate_edit_plan(
                client, token, repo, base_branch, op,
                api_base=api_base, feedback=feedback, deadline=cand_deadline, rotate=idx,
            )
        except Exception as e:
            errors.append(str(e))
            continue
        if not (candidate.files or candidate.patches):
            errors.append("AI returned no file changes")
            continue
        if not review_enabled:
            plan = candidate
            break
        verdict = dict(review_plan(client, op, candidate, issue_body, deadline=cand_deadline) or {})
        score = verdict.get("score")
        score_ok = True if score is None else int(score) >= min_score
        checks = verdict.get("checks") if isinstance(verdict.get("checks"), dict) else {}
        failed_checks = [
            name
            for name in ("requirements_complete", "pr_description_accurate")
            if checks.get(name) is False
        ]
        approved = (
            bool(verdict.get("approve", True))
            and score_ok
            and not failed_checks
            and not verdict.get("unavailable")
        )
        if approved:
            numeric = int(score) if score is not None else 100
            approved_plans.append((numeric, candidate, verdict))
            if numeric >= 90:
                break  # good enough; skip the remaining candidates to save time
            continue
        issues = [str(i) for i in (verdict.get("issues") or []) if str(i).strip()]
        if verdict.get("unavailable") and not issues:
            issues = ["reviewer unavailable"]
        for name in failed_checks:
            issues.append(name.replace("_", " ") + " check failed")
        reason = "; ".join(issues)[:600]
        if not reason:
            reason = str(verdict.get("summary") or "quality below threshold")
        score_txt = f"{score}/100" if score is not None else "unscored"
        errors.append(f"review rejected ({score_txt}): {reason}")
        log.info("AI review rejected %s candidate %d (%s): %s", op.id, idx + 1, score_txt, reason[:200])
        feedback = reason
        numeric = int(score) if score is not None else -1
        if best_score is None or numeric > best_score:
            best_score = numeric
            review_result = verdict
    if approved_plans:
        approved_plans.sort(key=lambda item: -item[0])
        _, plan, best_verdict = approved_plans[0]
        review_result = best_verdict
    if plan is None:
        last_err = "; ".join(dict.fromkeys(errors))[:900] or "AI returned no file changes"
        result: dict[str, Any] = {
            "id": op.id,
            "status": "failed",
            "claimed": entry is not None,
            "error": f"AI code generation failed: {last_err}",
        }
        if review_result:
            result["review"] = review_result
        return result

    # 3) Clone, apply, validate and test the edits locally first.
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
            return {"id": op.id, "status": "failed", "claimed": False, "error": "no files written"}
        _validate_edits(repo_dir, written)
        _validate_markdown_links(repo_dir, written)
        _validate_pr_body_accuracy(plan, written)
        _check_diff_scope(repo_dir, written, config)
        verify_reproduction_tests(repo_dir, written, config)
        _run_repo_tests(repo_dir, written, config)
    except Exception as e:
        shutil.rmtree(repo_dir, ignore_errors=True)
        if entry is not None:
            entry["retry_count"] = int(entry.get("retry_count", 0)) + 1
            entry["error"] = str(e)
        return {"id": op.id, "status": "failed", "claimed": entry is not None, "error": str(e)}

    try:
        # 4) Claim the issue now that a validated change exists.
        is_opire = "opire" in (op.source or "").lower()
        if entry is None:
            if is_opire:
                # Opire payout workflow: `/try` reserves the issue for you,
                # and the PR must carry `/claim #<n>` for the bot to pay out.
                claim_text = op.claim_draft or "/try"
                if "/try" not in claim_text:
                    claim_text = f"{claim_text}\n\n/try"
            else:
                claim_text = op.claim_draft or (
                    "Hi! I'd like to take this issue. I can deliver a small scoped fix now and open a PR shortly."
                )
            if payout_line and payout_line not in claim_text:
                claim_text = f"{claim_text}\n\n{payout_line}"
            try:
                comment = gh.comment_on_issue(token, repo, number, claim_text, api_base)
            except Exception as e:
                return {"id": op.id, "status": "failed", "claimed": False, "error": f"claim comment failed: {e}"}
            claim_url = str(comment.get("html_url") or "")
            entry = {
                "id": op.id,
                "repo": repo,
                "number": number,
                "title": op.title,
                "url": op.url,
                "claim": True,
                "at": utc_now_iso(),
                "claim_url": claim_url,
                "status": "claimed",
                "skill_tags": list(op.skill_tags),
                "retry_count": 0,
                # Expected-payout tracking: remember what this PR should pay.
                "bounty_amount_usd": op.bounty_amount_usd,
                "currency": op.currency,
                "source": op.source,
                "payout_line": payout_line,
            }
            _record_action(state, entry)
            op.status = "claimed"
            log.info("Claimed %s (%s)", op.id, claim_url or "no comment url")
        else:
            entry["payout_line"] = payout_line

        # 5) Commit, push and open the PR.
        _git(["add", "-A"], cwd=repo_dir)
        commit_msg = f"{plan.pr_title}\n\nFixes #{number}"
        _git(["commit", "-m", commit_msg], cwd=repo_dir)
        push_url = f"https://github.com/{target['push_repo']}.git"
        _git(["push", push_url, f"HEAD:refs/heads/{branch}"], cwd=repo_dir, token=token)

        pr_body = plan.pr_body
        if f"#{number}" not in pr_body:
            pr_body = f"{pr_body}\n\nFixes #{number}"
        if is_opire and f"/claim #{number}" not in pr_body:
            # Opire pays only when the PR carries the /claim command.
            pr_body = f"{pr_body}\n\n/claim #{number}"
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
        entry.update(
            {
                "status": "submitted",
                "pr_url": pr_url,
                "branch": branch,
                "files": written,
                "skill_tags": list(op.skill_tags),
                "submitted_at": utc_now_iso(),
            }
        )
        entry.pop("error", None)
        op.status = "submitted"
        if pr_url:
            try:
                gh.comment_on_issue(token, repo, number, f"Opened a PR for this: {pr_url}", api_base)
            except Exception as e:
                log.warning("PR link comment failed for %s: %s", op.id, e)
        if review_result:
            entry["review"] = {
                "score": review_result.get("score"),
                "verdict": review_result.get("verdict"),
                "summary": review_result.get("summary"),
                "issues": review_result.get("issues") or [],
                "checks": review_result.get("checks") or {},
            }
            entry["review_score"] = review_result.get("score")
        # TaskBounty: submit the PR through their API so the platform can verify
        # and pay out. Without this the PR earns nothing.
        tb_result = _submit_taskbounty(op, config, state, pr_url, plan)
        if tb_result:
            entry.update(tb_result)
        log.info(
            "Opened PR for %s: %s (review score: %s)%s",
            op.id,
            pr_url,
            review_result.get("score") if review_result else "n/a",
            f" [taskbounty: {tb_result.get('taskbounty_status')}]" if tb_result else "",
        )
        out = {"id": op.id, "status": "submitted", "pr_url": pr_url, "files": written}
        if review_result:
            out["review"] = review_result
        if tb_result:
            out["taskbounty"] = tb_result
        return out
    except Exception as e:
        entry["retry_count"] = int(entry.get("retry_count", 0)) + 1
        entry["error"] = str(e)
        return {"id": op.id, "status": "failed", "claimed": True, "error": str(e)}
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def _execute_one(
    op: Opportunity,
    config: dict[str, Any],
    state: StateStore,
    client: AiClient,
    token: str,
    *,
    entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    api_base = str(config.get("github", {}).get("api_base", "https://api.github.com")).rstrip("/")
    repo = op.repo
    number = int(op.issue_number or 0)
    if not number or "/" not in repo:
        return {"id": op.id, "status": "skipped", "error": "missing repo or issue number"}

    def _skip(reason: str) -> dict[str, Any]:
        if entry is not None:
            entry["status"] = "skipped"
            entry["error"] = reason[:500]
            entry["at"] = utc_now_iso()
        return {"id": op.id, "status": "skipped", "error": reason}

    # Fresh safety checks via the API: issue still open, unassigned, no open PR,
    # and nobody already claimed it (claim-first repos / competing agents).
    try:
        issue = gh.get_issue(token, repo, number, api_base)
    except Exception as e:
        return {"id": op.id, "status": "failed", "error": f"issue lookup failed: {e}"}
    if str(issue.get("state") or "").lower() != "open":
        return _skip("issue is not open")
    if issue.get("assignees") or issue.get("assignee"):
        return _skip("issue is already assigned")
    existing_pr = gh.find_open_pr_for_issue(token, repo, number, api_base)
    if existing_pr:
        return _skip(f"open PR already exists: {existing_pr}")
    claim_reason = _precheck_issue_claim(token, repo, number, issue, api_base)
    if claim_reason:
        return _skip(claim_reason)

    return _prepare_and_push(op, config, state, client, token, entry=entry)


def run_automation(
    opportunities: list[Opportunity],
    config: dict[str, Any],
    state: StateStore,
    *,
    client: AiClient | None = None,
) -> dict[str, Any]:
    """Fully automatic mode: claim, implement, and open PRs for top opportunities.

    Never raises. Respects max_actions_per_run, max_claims_per_day and /pause.
    Retries issues that were claimed but whose PR failed.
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
    min_score = int(auto_cfg.get("min_score_auto", 60))
    compete_human_only = bool(auto_cfg.get("compete_human_only", True))
    crypto_only = bool(auto_cfg.get("crypto_only", True))
    max_retries = int(auto_cfg.get("max_retries", 2))
    allowed_repos = {str(r).lower() for r in (auto_cfg.get("allowed_repos") or [])}
    risky = set(auto_cfg.get("avoid_skill_tags", ["devops"]))

    # 1) Retry claimed issues whose PR step failed earlier (no new claim comment).
    claimed_retries: list[dict[str, Any]] = []
    for entry in state.data.get("auto_actions") or []:
        if entry.get("status") == "awaiting_reply":
            if not entry.get("confirmed"):
                continue
            entry["status"] = "claimed"
        if entry.get("status") != "claimed":
            continue
        if int(entry.get("retry_count", 0)) >= max_retries:
            continue
        repo = str(entry.get("repo") or "")
        if not repo or (allowed_repos and repo.lower() not in allowed_repos):
            continue
        op = Opportunity(
            id=str(entry.get("id")),
            source="retry",
            title=str(entry.get("title") or f"Fix issue #{entry.get('number')}"),
            url=str(entry.get("url") or f"https://github.com/{repo}/issues/{entry.get('number')}"),
            repo=repo,
            issue_number=int(entry.get("number") or 0),
            skill_tags=list(entry.get("skill_tags") or []),
            score=min_score,
            recommended_action="claim_now",
        )
        claimed_retries.append({"op": op, "entry": entry})

    # TaskBounty pays only through its submissions API; a PR we never submit
    # earns nothing and just spams the repo. Without an API key, keep those
    # opportunities notify-only instead of burning AI work on them.
    tb_cfg = config.get("taskbounty", {}) if isinstance(config.get("taskbounty"), dict) else {}
    tb_key = str(tb_cfg.get("api_key", "") or "").strip()

    def _taskbounty_ready(op: Opportunity) -> bool:
        is_tb = "taskbounty" in (op.source or "").lower() or str(op.id).startswith("taskbounty:")
        return (not is_tb) or bool(tb_key)

    skipped_tb = [op for op in opportunities if not _taskbounty_ready(op) and op.recommended_action == "claim_now"]
    if skipped_tb:
        log.info(
            "TaskBounty: %s candidate(s) notify-only (set TASKBOUNTY_API_KEY to auto-submit for payout)",
            len(skipped_tb),
        )
        # Actionable money alert: a real cash lane is blocked only by a missing key.
        if not tb_key and not dry_run:
            last = float(state.data.get("taskbounty_key_alert_ts") or 0)
            if time.time() - last >= 86400:
                if send_telegram_text(
                    config,
                    f"TaskBounty cash tasks are waiting: {len(skipped_tb)} candidate(s) skipped because "
                    "TASKBOUNTY_API_KEY is missing. Add the secret to unlock auto-submission.",
                ):
                    state.data["taskbounty_key_alert_ts"] = time.time()

    # make.fun: open USDC bounties on Solana cannot be entered without a
    # wallet-linked API key (MAKEFUN_API_KEY, obtained by signing with the
    # Solana keypair via POST /api/auth/solana/key). Alert once a day when a
    # real prize is waiting on that key.
    mf_candidates = [
        op
        for op in opportunities
        if str(op.source or "").lower().startswith("makefun") and float(op.bounty_amount_usd or 0) > 0
    ]
    mf_cfg = config.get("makefun", {}) if isinstance(config.get("makefun"), dict) else {}
    mf_key = str(mf_cfg.get("api_key", "") or os.getenv("MAKEFUN_API_KEY") or "").strip()
    if mf_candidates and not mf_key and not dry_run:
        last_mf = float(state.data.get("makefun_key_alert_ts") or 0)
        if time.time() - last_mf >= 86400:
            top_mf = max(float(op.bounty_amount_usd or 0) for op in mf_candidates)
            if send_telegram_text(
                config,
                f"make.fun: {len(mf_candidates)} open USDC bounty(ies), top ${top_mf:g}. "
                "Auto-entry is off because MAKEFUN_API_KEY is missing (needs a Solana "
                "keypair signature on POST /api/auth/solana/key).",
            ):
                state.data["makefun_key_alert_ts"] = time.time()

    # Merge first: while enough of our PRs are still open, do not open new ones.
    # Existing PRs get the AI time (monitor, CI fix, follow-up run before this).
    focus_open = bool(auto_cfg.get("focus_on_open_prs", True))
    try:
        max_open = int(auto_cfg.get("max_open_prs", 3))
    except (TypeError, ValueError):
        max_open = 3
    open_prs = [
        a for a in (state.data.get("auto_actions") or [])
        if isinstance(a, dict) and a.get("status") == "submitted" and a.get("pr_url")
    ]
    defer_new = focus_open and max_open > 0 and len(open_prs) >= max_open
    if defer_new:
        result["open_prs"] = len(open_prs)
        result["deferred_new_for_open_prs"] = 0
        log.info(
            "Merge first: %s open PR(s) >= %s; new claims deferred to follow-up/CI fix",
            len(open_prs),
            max_open,
        )

    # Funding gate: only auto-work issues with concrete payout evidence.
    # Unfunded "[BOUNTY Proposal]" issues burn AI work on PRs that never pay.
    require_funded = bool(auto_cfg.get("require_funded_evidence", True))
    unfunded_skipped = 0

    fresh_candidates = []
    for op in opportunities:
        if op.recommended_action != "claim_now":
            continue
        # Absolute crypto-only gate: the bot holds crypto wallets only, so any
        # explicitly fiat/credit payout rail (Stripe/PayPal/Bank/credits) can
        # never be collected. Independent of compete_human_only — "cannot be
        # paid to us" is a hard fact, not an operator preference.
        if crypto_only and not _payout_is_collectable(op):
            continue
        # Operator setting: compete on listings platforms mark human-only
        # (Superteam HUMAN_ONLY) or keep them notify-only. Default: compete.
        if not (compete_human_only or not op.human_required):
            continue
        if op.score < min_score or not op.issue_number:
            continue
        if allowed_repos and op.repo.lower() not in allowed_repos:
            continue
        if _already_acted(state, op.id, max_retries):
            continue
        if risky.intersection(op.skill_tags):
            continue
        if not _taskbounty_ready(op):
            continue
        if require_funded and not _issue_looks_funded(op):
            unfunded_skipped += 1
            log.info("Auto: skipping unfunded issue %s (%s) — no payout evidence", op.repo, op.title[:60])
            continue
        if defer_new:
            result["deferred_new_for_open_prs"] = int(result.get("deferred_new_for_open_prs", 0)) + 1
            continue
        fresh_candidates.append(op)
    if unfunded_skipped:
        log.info(
            "Auto: %s unfunded candidate(s) gated out (set auto.require_funded_evidence=false to allow)",
            unfunded_skipped,
        )
    work: list[tuple[Opportunity, dict[str, Any] | None]] = [
        (item["op"], item["entry"]) for item in claimed_retries
    ] + [(op, None) for op in fresh_candidates]

    for op, retry_entry in work:
        if result["attempted"] >= max_actions:
            break
        if retry_entry is None and _claims_today(state) >= max_per_day:
            result["errors"].append(f"Daily claim limit reached ({max_per_day}).")
            break
        result["attempted"] += 1
        if dry_run:
            result["actions"].append({"id": op.id, "status": "dry_run", "would": "generate + validate + claim + PR"})
            continue
        try:
            outcome = _execute_one(op, config, state, client, token, entry=retry_entry)
        except Exception as e:
            outcome = {"id": op.id, "status": "failed", "error": str(e)}
        result["actions"].append(outcome)
        if outcome.get("status") == "submitted":
            result["submitted"] += 1
            result["claimed"] += 1
            state.mark_notified(op.to_dict())
        elif outcome.get("status") == "waiting":
            result["waiting"] = int(result.get("waiting", 0)) + 1
            if outcome.get("claimed"):
                result["claimed"] += 1
                state.mark_notified(op.to_dict())
        elif outcome.get("claimed"):
            result["claimed"] += 1
            state.mark_notified(op.to_dict())
        if outcome.get("status") == "failed":
            msg = f"{op.id}: {outcome.get('error')}"
            result["errors"].append(msg)
            log.warning("Auto action failed: %s", msg)
            record_outcome(state, op.repo, op.skill_tags, "failed")
            category = record_failure(state, op.repo, op.skill_tags, str(outcome.get("error") or ""))
            # Persist the failure so _already_acted caps retries (max_retries)
            # instead of retrying the same opportunity every single run.
            entry = _find_action(state, op.id)
            if entry is None:
                _record_action(
                    state,
                    {
                        "id": op.id,
                        "repo": op.repo,
                        "at": utc_now_iso(),
                        "status": "failed",
                        "retry_count": 1,
                        "error": str(outcome.get("error", ""))[:500],
                        "failure_category": category,
                    },
                )
            elif not outcome.get("claimed"):
                # Claimed failures already bumped retry_count in _prepare_and_push.
                entry["status"] = "failed"
                entry["retry_count"] = int(entry.get("retry_count", 0)) + 1
                entry["at"] = utc_now_iso()
                entry["error"] = str(outcome.get("error", ""))[:500]
                entry["failure_category"] = category
        try:
            state.save()
        except Exception as e:
            log.warning("State save failed: %s", e)
    return result


def run_fast_claim(
    opportunities: list[Opportunity],
    config: dict[str, Any],
    state: StateStore,
) -> dict[str, Any]:
    """Lightweight claim-first pass for high-score funded issues.

    Runs from the 5-minute workflow: it reserves the issue with a claim comment
    before the full 15-minute run writes the patch. The claim is recorded as
    ``claimed`` so the main run reuses it as a retry (no second claim comment).
    Never raises.
    """
    cfg = config.get("fast_claim", {}) if isinstance(config.get("fast_claim"), dict) else {}
    result: dict[str, Any] = {"enabled": False, "attempted": 0, "claimed": 0, "errors": []}
    if not cfg.get("enabled", True) or state.data.get("paused"):
        return result
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    if not auto_cfg.get("enabled", False):
        return result
    dry_run = bool(config.get("app", {}).get("dry_run", False))
    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token and not dry_run:
        result["errors"].append("fast claim needs a GitHub token with write access")
        return result
    api_base = str(github_cfg.get("api_base", "https://api.github.com")).rstrip("/")
    try:
        min_score = int(cfg.get("min_score", 72))
        max_per_run = max(1, int(cfg.get("max_per_run", 1)))
    except (TypeError, ValueError):
        min_score, max_per_run = 72, 1
    max_retries = int(auto_cfg.get("max_retries", 2))
    max_per_day = int(auto_cfg.get("max_claims_per_day", 3))
    allowed_repos = {str(r).lower() for r in (auto_cfg.get("allowed_repos") or [])}
    risky = set(auto_cfg.get("avoid_skill_tags", ["devops"]))
    require_funded = bool(auto_cfg.get("require_funded_evidence", True))
    crypto_only = bool(auto_cfg.get("crypto_only", True))
    result["enabled"] = True
    for op in opportunities:
        if result["claimed"] >= max_per_run:
            break
        if not op.issue_number or "/" not in (op.repo or ""):
            continue
        # Absolute crypto-only gate (mirrors run_automation): never reserve a
        # fiat/credit-rail issue the bot can never be paid for.
        if crypto_only and not _payout_is_collectable(op):
            continue
        if op.recommended_action == "skip" or op.score < min_score:
            continue
        if allowed_repos and op.repo.lower() not in allowed_repos:
            continue
        if risky.intersection(op.skill_tags):
            continue
        if _already_acted(state, op.id, max_retries):
            continue
        if require_funded and not _issue_looks_funded(op):
            continue
        if _claims_today(state) >= max_per_day:
            break
        if requires_confirmation(f"{op.title}\n{op.body_excerpt}"):
            # The slow path asks the maintainer politely; do not reserve early.
            continue
        result["attempted"] += 1
        repo, number = op.repo, int(op.issue_number)
        if dry_run:
            result.setdefault("actions", []).append({"id": op.id, "status": "dry_run"})
            continue
        try:
            issue = gh.get_issue(token, repo, number, api_base)
        except Exception as e:
            result["errors"].append(f"{op.id}: issue lookup failed: {e}")
            continue
        if str(issue.get("state") or "").lower() != "open" or issue.get("assignees") or issue.get("assignee"):
            continue
        if requires_confirmation(str(issue.get("body") or "")):
            continue
        try:
            existing_pr = gh.find_open_pr_for_issue(token, repo, number, api_base)
        except Exception:
            existing_pr = None
        if existing_pr:
            continue
        claim_reason = _precheck_issue_claim(token, repo, number, issue, api_base)
        if claim_reason:
            continue
        payout_line = format_payout_line(config)
        claim_text = op.claim_draft or (
            "Hi! I'd like to take this issue. I can deliver a small scoped fix and open a PR shortly."
        )
        if payout_line and payout_line not in claim_text:
            claim_text = f"{claim_text}\n\n{payout_line}"
        try:
            comment = gh.comment_on_issue(token, repo, number, claim_text, api_base)
        except Exception as e:
            result["errors"].append(f"{op.id}: claim comment failed: {e}")
            continue
        entry = {
            "id": op.id,
            "repo": repo,
            "number": number,
            "title": op.title,
            "url": op.url,
            "claim": True,
            "at": utc_now_iso(),
            "claim_url": str(comment.get("html_url") or ""),
            "status": "claimed",
            "skill_tags": list(op.skill_tags),
            "retry_count": 0,
            "bounty_amount_usd": op.bounty_amount_usd,
            "currency": op.currency,
            "source": op.source,
            "payout_line": payout_line,
            "fast_claim": True,
        }
        _record_action(state, entry)
        state.mark_notified(op.to_dict())
        result["claimed"] += 1
        result.setdefault("actions", []).append(
            {"id": op.id, "status": "claimed", "claim_url": entry["claim_url"]}
        )
        log.info("Fast claim: reserved %s (%s)", op.id, entry["claim_url"] or "no url")
    return result
