from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.ai.client import AiClient, AiError
from src.auto.github_api import get_file_text, get_tree
from src.core.models import Opportunity

log = logging.getLogger(__name__)

CODE_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".php", ".c", ".h",
    ".cpp", ".cs", ".sh", ".bash", ".toml", ".yaml", ".yml", ".json", ".md", ".rst", ".txt",
    ".html", ".css", ".sql", ".kt", ".swift", ".vue", ".svelte",
}
SKIP_PARTS = {
    "node_modules", ".git", "dist", "build", "vendor", ".venv", "venv", "__pycache__",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock",
}
MAX_TREE_FILES = 600
MAX_CONTEXT_FILES = 7
MAX_FILE_BYTES = 24_000
MAX_TOTAL_CONTEXT_CHARS = 52_000


@dataclass
class EditPlan:
    pr_title: str
    pr_body: str
    files: dict[str, str] = field(default_factory=dict)  # path -> full new content
    patches: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # path -> [(search, replace)]
    summary: str = ""


def _load_opencode_config_model() -> str:
    return ""


def _is_candidate(path: str, size: int | None) -> bool:
    low = path.lower()
    if any(part in low.split("/") for part in SKIP_PARTS):
        return False
    if any(low.endswith(x) for x in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "cargo.lock")):
        return False
    if Path(path).suffix.lower() not in CODE_EXTENSIONS:
        return False
    if size is not None and size > MAX_FILE_BYTES:
        return False
    return True


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[A-Za-z0-9_\-\.]{3,}", text.lower())
    stop = {"the", "and", "for", "with", "this", "that", "from", "into", "please", "issue", "bounty", "should"}
    return {w for w in words if w not in stop}


def _mentioned_paths(text: str) -> list[str]:
    pattern = r"[A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb|php|c|h|cpp|cs|md|rst|json|toml|yaml|yml)"
    found = []
    for m in re.finditer(pattern, text):
        p = m.group(0).lstrip("./")
        if p and p not in found:
            found.append(p)
    return found


def _related_test_paths(mentioned: list[str], candidates: list[str]) -> set[str]:
    """Test files that belong to the source files named in the issue.

    A source file `pkg/foo.go` needs `pkg/foo_test.go`; `pkg/foo.py` needs
    `tests/test_foo.py` or `pkg/test_foo.py`. Giving the model the existing
    tests next to the code is what makes it add a working regression test.
    """
    out: set[str] = set()
    for raw in mentioned:
        low = raw.lower().replace("\\", "/")
        stem = Path(low).stem
        if not stem:
            continue
        for cand in candidates:
            cl = cand.lower().replace("\\", "/")
            name = Path(cl).name
            testish = (
                name.startswith("test_")
                or "_test." in name
                or ".test." in name
                or ".spec." in name
                or "/tests/" in "/" + cl
                or "/test/" in "/" + cl
            )
            if testish and stem in name:
                out.add(cand)
    return out


def select_context_files(
    token: str,
    repo: str,
    ref: str,
    op: Opportunity,
    api_base: str = "https://api.github.com",
    issue_body: str = "",
) -> tuple[list[str], dict[str, str]]:
    """Return (candidate_paths_sample, {path: text}) for AI context."""
    try:
        tree = get_tree(token, repo, ref, api_base)
    except Exception:
        tree = []
    candidates: list[tuple[str, int]] = []
    for item in tree:
        path = str(item.get("path") or "")
        if path and _is_candidate(path, item.get("size")):
            candidates.append((path, int(item.get("size") or 0)))

    full_text = f"{op.title} {op.body_excerpt} {issue_body} {' '.join(op.labels)}"
    kw = _keywords(full_text)
    mentioned = _mentioned_paths(full_text)
    candidate_paths = [path for path, _size in candidates]
    related_tests = {p.lower() for p in _related_test_paths(mentioned, candidate_paths)}
    mentioned_low = [m.lower() for m in mentioned]
    scored: list[tuple[int, str]] = []
    for path, _size in candidates:
        low = path.lower()
        score = 0
        if any(low == m or low.endswith("/" + m) or m.endswith("/" + low) for m in mentioned_low):
            score += 100  # Files explicitly named in the issue are the best context.
        if low in related_tests:
            score += 60  # Existing tests for those files show the expected behavior.
        if low in {"readme.md", "readme.rst", "readme.txt"} or low.endswith("/readme.md"):
            score += 3
        for word in kw:
            if word in low:
                score += 4
        scored.append((score, path))
    scored.sort(key=lambda x: (-x[0], x[1]))

    context: dict[str, str] = {}
    total_chars = 0
    picked: list[str] = []
    for score, path in scored[:MAX_CONTEXT_FILES]:
        # Only read files with keyword/README signal unless nothing matched.
        if score == 0 and picked:
            continue
        try:
            text = get_file_text(token, repo, path, ref, api_base)
        except Exception as e:
            log.info("Skipping %s: %s", path, e)
            continue
        if not text.strip():
            continue
        if len(text) > MAX_FILE_BYTES:
            continue
        if total_chars + len(text) > MAX_TOTAL_CONTEXT_CHARS:
            continue
        context[path] = text
        picked.append(path)
        total_chars += len(text)

    sample_paths = [path for _score, path in scored[:MAX_TREE_FILES]]
    return sample_paths, context


def build_edit_messages(
    op: Opportunity,
    issue_body: str,
    tree_paths: list[str],
    context: dict[str, str],
    repo_style: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    system = (
        "You are an expert open-source contributor. You implement small GitHub bounty issues completely "
        "with a minimal, correct change. Return ONLY valid JSON with keys: "
        '"pr_title" (string), "pr_body" (string, short, ends with "Fixes #<issue_number>"), '
        '"summary" (string, one sentence describing the fix), '
        '"files" (array of edit objects). Each edit object has "path" plus ONE of: '
        '{"search": string, "replace": string} to patch an existing file (preferred: small, exact match, small output), '
        'or {"content": string} with the COMPLETE new file text (use for new files or big rewrites). '
        "Rules: (1) Always return at least one edit in \"files\" when a fix is possible from the provided "
        "file_contents; never return an empty \"files\" array if you can locate the relevant code. "
        "(2) If the repository has tests (or you add a new test file), add or update a test that FAILS "
        "without your fix and PASSES with it (test_*.py for Python, *_test.go for Go, *.test.ts for JS/TS). "
        "Copy the style and imports of the existing tests shown in file_contents. "
        "(3) Only change files needed for the issue. Keep existing code style. Do not invent unrelated changes. "
        "If the issue truly cannot be fixed safely from the provided context, return files as an empty array "
        "and explain in summary. "
        "(4) When merged_pr_examples are provided, copy their PR title style, PR body shape and change "
        "size. Maintainers accept changes that look like the PRs they already merged."
    )
    user = {
        "issue": {
            "repo": op.repo,
            "number": op.issue_number,
            "title": op.title,
            "body": issue_body[:8000],
            "labels": op.labels,
        },
        "repository_files": tree_paths[:300],
        "file_contents": context,
        "merged_pr_examples": repo_style or [],
        "instructions": "Patch the relevant file(s) with exact search/replace blocks and add or update a regression test when the repo has tests. Match the style and scope of merged_pr_examples when present.",
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
    ]


def _extract_json(text: str) -> dict[str, Any]:
    raw = text.strip()
    data: Any = None
    # Try the whole reply first: file contents inside the JSON can contain
    # triple backticks (markdown code fences), so stripping fences too early
    # would cut the JSON apart.
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if data is None and raw.startswith("```"):
        fence = re.match(r"```(?:json)?\s*(.*?)\s*```\s*$", raw, flags=re.DOTALL | re.IGNORECASE)
        if fence:
            try:
                data = json.loads(fence.group(1).strip())
            except json.JSONDecodeError:
                data = None
    if data is None:
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in AI response")
        data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("AI response JSON is not an object")
    return data


def _safe_rel_path(path: str) -> str | None:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or ".." in Path(p).parts or "\x00" in p:
        return None
    return p


def generate_edit_plan(
    client: AiClient,
    token: str,
    repo: str,
    ref: str,
    op: Opportunity,
    *,
    api_base: str = "https://api.github.com",
    feedback: str = "",
    deadline: float | None = None,
    rotate: int = 0,
) -> EditPlan:
    issue = None
    try:
        from src.auto.github_api import get_issue

        issue = get_issue(token, repo, int(op.issue_number or 0), api_base)
    except Exception:
        issue = None
    issue_body = str((issue or {}).get("body") or op.body_excerpt or "")
    # Include recent issue comments: maintainers often add acceptance criteria there (or by email).
    if op.issue_number:
        try:
            from src.auto.github_api import list_issue_comments
            comments = list_issue_comments(token, repo, int(op.issue_number), api_base, per_page=10)
            recent = [
                str(c.get("body") or "").strip()[:800]
                for c in reversed(comments)
                if isinstance(c, dict) and str(c.get("body") or "").strip()
            ][-5:]
            if recent:
                issue_body = issue_body + "\n\nRecent comments:\n" + "\n---\n".join(recent)
        except Exception:
            pass
    tree_paths, context = select_context_files(token, repo, ref, op, api_base, issue_body)
    repo_style: list[dict[str, str]] = []
    try:
        from src.auto.github_api import list_recent_merged_prs

        repo_style = list_recent_merged_prs(token, repo, api_base, limit=3)
    except Exception:
        repo_style = []
    messages = build_edit_messages(op, issue_body, tree_paths, context, repo_style=repo_style)
    if feedback:
        messages.append(
            {
                "role": "user",
                "content": f"A reviewer rejected the previous attempt. Fix these problems and return the full JSON again: {feedback}",
            }
        )
    # Full file contents need more output room than a short summary.
    # Reasoning models spend tokens on reasoning before the JSON answer.
    token_budget = max(client.max_tokens, 16384)
    data: dict[str, Any] | None = None
    last_error: Exception | None = None
    # chat() already fails over across every provider internally, so the outer
    # loop only needs one extra pass for JSON-repair prompts. Each call can take
    # minutes on free endpoints; unbounded retries here blew the CI job timeout.
    attempts = 2
    started = time.monotonic()
    # One generate call (all providers + retry) must finish inside this window so
    # a slow free endpoint can never consume the whole run.
    call_deadline = None if deadline is None else min(deadline, started + 210)
    for attempt in range(attempts):
        now = time.monotonic()
        if call_deadline is not None and now + 10 > call_deadline:
            last_error = AiError(f"AI code generation deadline exceeded ({op.id})")
            log.warning("AI code generation deadline hit for %s; moving on", op.id)
            break
        try:
            # Rotate providers on each attempt and allow slow free endpoints time.
            timeout = max(client.timeout, 240)
            if call_deadline is not None:
                timeout = max(15, min(timeout, int(call_deadline - now)))
            attempt_client = client.copy_with(timeout=timeout, rotate=attempt + rotate)
            reply = attempt_client.chat(messages, max_tokens=token_budget, deadline=call_deadline)
            parsed = _extract_json(reply.text)
        except (AiError, ValueError, json.JSONDecodeError) as e:
            last_error = e
            log.warning("AI code reply attempt %s failed for %s: %s", attempt + 1, op.id, e)
            if attempt == 0:
                # Models sometimes wrap the JSON in prose; ask again with a tighter prompt.
                messages = [
                    *messages,
                    {"role": "user", "content": "Return ONLY one valid JSON object. No prose, no markdown."},
                ]
            continue
        has_edits = False
        for entry in parsed.get("files") or []:
            if isinstance(entry, dict) and _safe_rel_path(str(entry.get("path") or "")):
                has_edits = True
                break
        data = parsed
        if not has_edits and attempt == 0:
            # Models sometimes answer with an empty files array: force an edit.
            log.warning("AI code reply for %s had no edits; asking again", op.id)
            messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "Your previous JSON contained no file edits. Inspect file_contents again and return "
                        "at least one edit using an exact search/replace block or a complete new file. Return ONLY JSON."
                    ),
                },
            ]
            continue
        break
    if data is None:
        raise ValueError(f"AI did not return valid edit JSON: {last_error}")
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
        pr_body=str(data.get("pr_body") or f"Fixes #{op.issue_number}")[:5000],
        files=files,
        patches=patches,
        summary=str(data.get("summary") or "")[:500],
    )


def write_edits(
    repo_dir: Path,
    files: dict[str, str],
    patches: dict[str, list[tuple[str, str]]] | None = None,
) -> list[str]:
    root = repo_dir.resolve()
    written: list[str] = []
    for rel, content in files.items():
        target = (root / rel).resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"Refusing to write outside repo: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if rel not in written:
            written.append(rel)
    for rel, edits in (patches or {}).items():
        target = (root / rel).resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"Refusing to write outside repo: {rel}")
        if not target.exists():
            raise ValueError(f"Patch target does not exist: {rel}")
        text = target.read_text(encoding="utf-8")
        for search, replace in edits:
            if search not in text:
                raise ValueError(f"Search text not found in {rel}")
            text = text.replace(search, replace, 1)
        target.write_text(text, encoding="utf-8")
        if rel not in written:
            written.append(rel)
    return written
