"""Test-first gate: a code fix must come with a test that reproduces the bug.

Deterministic accuracy check (no AI): when the AI changes source code in a repo
that has tests, the plan must include a test change. The changed tests are run
with the fix applied and again on the original code (reverted, with the new
tests kept in place):

- pass without the fix  -> the test does not reproduce the issue (reject)
- fail with the fix     -> the fix is broken or introduces a regression (reject)
- fail before, pass after -> the fix is proven by its own test (accept)

Fails open when the toolchain is missing or the run cannot be measured.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

CODE_EXTENSIONS = {
    ".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".rs", ".rb", ".java", ".c", ".h",
    ".cpp", ".cs", ".php", ".sh",
}
JS_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx"}


def is_test_file(path: str) -> bool:
    p = str(path).replace("\\", "/")
    low = p.lower()
    name = Path(low).name
    if low.endswith(".py"):
        return name.startswith("test_") or name.endswith("_test.py")
    if low.endswith(".go"):
        return name.endswith("_test.go")
    if Path(low).suffix in JS_EXTENSIONS:
        return ".test." in name or ".spec." in name
    if low.endswith(".rs"):
        return "/tests/" in "/" + low or name.startswith("test_")
    return False


def is_code_file(path: str) -> bool:
    p = str(path).replace("\\", "/")
    if is_test_file(p):
        return False
    return Path(p).suffix.lower() in CODE_EXTENSIONS


def _local_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _repo_has_tests(repo_dir: Path, exts: set[str]) -> bool:
    try:
        if ".py" in exts:
            if any((repo_dir / d).is_dir() for d in ("tests", "test")):
                return True
            if any(repo_dir.glob("test_*.py")) or any(repo_dir.glob("*_test.py")):
                return True
        if ".go" in exts and any(repo_dir.rglob("*_test.go")):
            return True
        if exts & JS_EXTENSIONS:
            pkg = repo_dir / "package.json"
            if pkg.is_file():
                try:
                    scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
                    if isinstance(scripts, dict) and scripts.get("test"):
                        return True
                except Exception:
                    pass
        if ".rs" in exts and (repo_dir / "Cargo.toml").is_file():
            if (repo_dir / "tests").is_dir():
                return True
    except Exception:
        return False
    return False


def _baseline_run(
    repo_dir: Path,
    written: list[str],
    keep_files: list[str],
    run_fn: Callable[[Path], Any],
) -> Any:
    """Run `run_fn` on the original code with only `keep_files` re-applied.

    All edits are backed up, the working tree is reset to HEAD, the kept files
    (the new/changed tests) are copied back, then the original edits are
    restored in a finally block. Returns None on any problem (fail open).
    """
    backup = Path(tempfile.mkdtemp(prefix="sniper-baseline-"))
    try:
        for rel in written:
            src = repo_dir / rel
            if src.is_file():
                dst = backup / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        _local_git(["checkout", "--", "."], repo_dir)
        _local_git(["clean", "-fdq"], repo_dir)
        for rel in keep_files:
            saved = backup / rel
            if saved.is_file():
                dst = repo_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, dst)
        return run_fn(repo_dir)
    except Exception:
        log.warning("Could not capture the pre-fix test baseline", exc_info=True)
        return None
    finally:
        for rel in written:
            saved = backup / rel
            if saved.is_file():
                dst = repo_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(saved, dst)
        shutil.rmtree(backup, ignore_errors=True)


def _selected_pytest_outcomes(repo_dir: Path, test_files: list[str], timeout: int) -> set[str] | None:
    try:
        import pytest  # noqa: F401
    except ImportError:
        return None
    if not shutil.which(sys.executable) and not sys.executable:
        return None
    import xml.etree.ElementTree as ET

    existing = [rel for rel in test_files if (repo_dir / rel).is_file()]
    if not existing:
        return None
    xml_dir = Path(tempfile.mkdtemp(prefix="sniper-pytest-"))
    xml_path = xml_dir / "results.xml"
    env = dict(__import__("os").environ)
    search = [str(repo_dir)]
    src_dir = repo_dir / "src"
    if src_dir.is_dir():
        search.append(str(src_dir))
    prev = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = __import__("os").pathsep.join(search + ([prev] if prev else []))
    cmd = [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--tb=no", "-q",
        f"--junitxml={xml_path}", *existing,
    ]
    try:
        subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout, env=env)
    except Exception:
        shutil.rmtree(xml_dir, ignore_errors=True)
        return None
    failures: set[str] = set()
    try:
        root = ET.parse(xml_path)
    except Exception:
        return None
    finally:
        shutil.rmtree(xml_dir, ignore_errors=True)
    for tc in root.iter("testcase"):
        if tc.find("failure") is not None or tc.find("error") is not None:
            failures.add("%s::%s" % (tc.get("classname") or "", tc.get("name") or ""))
    return failures


def _selected_go_outcomes(repo_dir: Path, test_files: list[str], timeout: int) -> set[str] | None:
    if not shutil.which("go"):
        return None
    packages = sorted({str(Path(p).parent).replace("\\", "/") for p in test_files})
    failures: set[str] = set()
    for pkg in packages:
        target = "./" if pkg in ("", ".") else f"./{pkg.strip('/')}/"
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
                failures.add(f"{pkg}::{m.group(1)}")
                found = True
        if proc.returncode != 0 and not found:
            # Build failure (e.g. a new test references a helper that does not exist yet).
            failures.add(f"{pkg}::build-or-test")
    return failures


def _check_after_and_before(
    label: str,
    written: list[str],
    keep_files: list[str],
    repo_dir: Path,
    run_fn: Callable[[Path], set[str] | None],
) -> dict[str, Any]:
    after = run_fn(repo_dir)
    if after is None:
        log.info("%s tests could not run; skipping the reproduction check", label)
        return {"checked": False, "reason": f"{label} toolchain unavailable"}
    before = _baseline_run(repo_dir, written, keep_files, run_fn)
    if before is None:
        log.info("%s pre-fix baseline unavailable; skipping the reproduction check", label)
        return {"checked": False, "reason": f"{label} baseline unavailable"}
    new_failures = after - before
    if new_failures:
        sample = ", ".join(sorted(new_failures)[:6])
        raise ValueError(f"new {label} tests fail with the change: {sample}")
    fixed = before - after
    if not fixed:
        raise ValueError(
            f"{label} tests pass without the fix -- they do not reproduce the issue; "
            "add a test that fails before the fix and passes after it"
        )
    log.info("%s reproduction test verified: %d test(s) fail before the fix and pass after", label, len(fixed))
    return {"checked": True, "framework": label, "reproduced": len(fixed)}


def verify_reproduction_tests(repo_dir: Path, written: list[str], config: dict[str, Any]) -> dict[str, Any]:
    """Require a failing-before / passing-after test for code changes."""
    auto_cfg = config.get("auto", {}) if isinstance(config.get("auto"), dict) else {}
    if not auto_cfg.get("test_before_pr", True):
        return {"checked": False, "reason": "tests disabled"}
    code_files = [p for p in written if is_code_file(p)]
    test_files = [p for p in written if is_test_file(p)]
    if not code_files:
        return {"checked": False, "reason": "no code change"}
    exts = {Path(p).suffix.lower() for p in code_files}
    if not _repo_has_tests(repo_dir, exts):
        return {"checked": False, "reason": "repo has no test setup"}
    if not test_files and bool(auto_cfg.get("require_test_for_code_fix", True)):
        raise ValueError(
            "code fix has no test reproducing the issue -- add or update a test that fails without the fix"
        )
    if not test_files:
        return {"checked": False, "reason": "no test change"}
    try:
        timeout = int(auto_cfg.get("test_timeout_seconds", 240))
    except (TypeError, ValueError):
        timeout = 240
    per_run = max(45, min(timeout // 2, 90))
    result: dict[str, Any] = {"checked": False}
    py_tests = [p for p in test_files if p.lower().endswith(".py")]
    if py_tests:
        result = _check_after_and_before(
            "Python",
            written,
            py_tests,
            repo_dir,
            lambda root: _selected_pytest_outcomes(root, py_tests, per_run),
        )
        if result.get("checked"):
            return result
    go_tests = [p for p in test_files if p.lower().endswith("_test.go")]
    if go_tests:
        result = _check_after_and_before(
            "Go",
            written,
            go_tests,
            repo_dir,
            lambda root: _selected_go_outcomes(root, go_tests, min(per_run, 120)),
        )
    return result
