#!/usr/bin/env python3
"""Publish this project to GitHub Actions so it runs 24/7 with the PC off.

What it does:
1. Pushes the current branch (main) to the GitHub repo.
2. Sets Actions secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, AUTO_GITHUB_TOKEN,
   NVIDIA_API_KEY, using values from .env and ~/.local/share/opencode/auth.json.
3. Triggers one workflow run and prints the link.

Usage:
    python3 scripts/deploy_github.py
    python3 scripts/deploy_github.py --repo owner/name
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO = "kareemsoftware/fast-cash-bounty-sniper"


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*(?:export\s+)?([A-Z0-9_]+)=(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        values[key] = val
    return values


def nvidia_key_from_opencode() -> str:
    auth = Path("~/.local/share/opencode/auth.json").expanduser()
    try:
        data = json.loads(auth.read_text(encoding="utf-8"))
        return str((data.get("nvidia") or {}).get("key") or "").strip()
    except Exception:
        return ""


def api(method: str, url: str, token: str, payload: dict | None = None) -> tuple[int, object]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "bounty-sniper-deploy")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", errors="replace")
            return r.status, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return e.code, raw


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repo owner/name")
    parser.add_argument("--skip-push", action="store_true")
    parser.add_argument("--skip-secrets", action="store_true")
    parser.add_argument("--skip-trigger", action="store_true")
    args = parser.parse_args()

    env = load_env_file(ROOT / ".env")
    token = env.get("GITHUB_WRITE_TOKEN") or env.get("GITHUB_TOKEN") or os.getenv("GITHUB_WRITE_TOKEN", "")
    if not token:
        print("ERROR: GitHub token not found in .env (GITHUB_WRITE_TOKEN / GITHUB_TOKEN).")
        return 1

    repo = args.repo
    status, info = api("GET", f"https://api.github.com/repos/{repo}", token)
    if status != 200:
        print(f"ERROR: cannot read repo {repo}: HTTP {status} {info}")
        return 1
    print(f"Repo: {info.get('full_name')} (private={info.get('private')}, branch={info.get('default_branch')})")

    if not args.skip_push:
        branch = info.get("default_branch") or "main"
        push_url = f"https://x-access-token:{token}@github.com/{repo}.git"
        proc = subprocess.run(
            ["git", "push", push_url, f"HEAD:refs/heads/{branch}"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print("ERROR: git push failed:", proc.stderr.strip().replace(token, "***")[:500])
            return 1
        print(f"Pushed to {branch}.")

    if not args.skip_secrets:
        try:
            from nacl import encoding, public
        except ImportError:
            print("ERROR: PyNaCl is needed to set secrets. Install with: pip install pynacl")
            return 1

        secrets = {
            "TELEGRAM_BOT_TOKEN": env.get("TELEGRAM_BOT_TOKEN", ""),
            "TELEGRAM_CHAT_ID": env.get("TELEGRAM_CHAT_ID", ""),
            "AUTO_GITHUB_TOKEN": token,
            "NVIDIA_API_KEY": env.get("NVIDIA_API_KEY") or nvidia_key_from_opencode(),
        }
        status, key_data = api("GET", f"https://api.github.com/repos/{repo}/actions/secrets/public-key", token)
        if status != 200 or not isinstance(key_data, dict):
            print(f"ERROR: cannot read Actions public key: HTTP {status} {key_data}")
            return 1
        pub_key = public.PublicKey(key_data["key"].encode(), encoding.Base64Encoder())
        sealed_box = public.SealedBox(pub_key)
        for name, value in secrets.items():
            if not value:
                print(f"Skipping secret {name} (no value).")
                continue
            encrypted = base64.b64encode(sealed_box.encrypt(value.encode())).decode()
            st, res = api(
                "PUT",
                f"https://api.github.com/repos/{repo}/actions/secrets/{name}",
                token,
                {"encrypted_value": encrypted, "key_id": key_data["key_id"]},
            )
            if st in (201, 204):
                print(f"Secret set: {name}")
            else:
                print(f"ERROR setting {name}: HTTP {st} {res}")
                return 1

    if not args.skip_trigger:
        status, res = api(
            "POST",
            f"https://api.github.com/repos/{repo}/actions/workflows/sniper.yml/dispatches",
            token,
            {"ref": info.get("default_branch") or "main"},
        )
        if status in (204, 201):
            print(f"Workflow triggered: https://github.com/{repo}/actions/workflows/sniper.yml")
        else:
            print(f"WARNING: trigger failed: HTTP {status} {res}")

    print("Done. The workflow runs every 30 minutes on GitHub even when your PC is off.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
