#!/usr/bin/env python3
"""Resolve git rebase conflicts in data/*.json by structurally merging JSON.

Runs inside a rebase after `git pull --rebase` failed. For every conflicted
file under data/ it reads the upstream stage (:2:) and the local commit stage
(:3:), merges them (dicts recursively, lists as a union, counters as max,
scalars prefer the newer local value), writes the result, and stages it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def _merge(a: Any, b: Any) -> Any:
    if isinstance(a, dict) and isinstance(b, dict):
        out: dict[str, Any] = {}
        for key in list(dict.fromkeys([*a.keys(), *b.keys()])):
            if key in a and key in b:
                out[key] = _merge(a[key], b[key])
            elif key in b:
                out[key] = b[key]
            else:
                out[key] = a[key]
        return out
    if isinstance(a, list) and isinstance(b, list):
        if a and b and all(isinstance(x, dict) and "id" in x for x in [*a, *b]):
            by_id: dict[Any, Any] = {}
            for item in [*a, *b]:
                by_id[item["id"]] = item
            return list(by_id.values())
        out_list = list(a)
        seen = {json.dumps(x, sort_keys=True) for x in a}
        for item in b:
            key = json.dumps(item, sort_keys=True)
            if key not in seen:
                out_list.append(item)
                seen.add(key)
        return out_list
    if (
        isinstance(a, (int, float))
        and isinstance(b, (int, float))
        and not isinstance(a, bool)
        and not isinstance(b, bool)
    ):
        return max(a, b)
    if a is None:
        return b
    if b is None:
        return a
    return b


def _git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""


def _stage(path: str, stage: int) -> Any:
    raw = _git("show", f":{stage}:{path}")
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def main() -> int:
    conflicted = [p for p in _git("diff", "--name-only", "--diff-filter=U").splitlines() if p.strip()]
    targets = [p for p in conflicted if p.startswith("data/") and p.endswith(".json")]
    if not targets:
        return 0
    for path in targets:
        upstream = _stage(path, 2)
        local = _stage(path, 3)
        if upstream is None and local is None:
            continue
        merged = _merge(upstream, local)
        Path(path).write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        subprocess.run(["git", "add", path], check=False)
        print(f"merged conflicted state: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
