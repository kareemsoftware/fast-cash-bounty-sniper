from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


DEFAULT_CONFIG: dict[str, Any] = {
    "app": {
        "name": "Fast-Cash Bounty Sniper",
        "timezone": "UTC",
        "max_notifications_per_run": 3,
        "min_score_notify": 75,
        "min_score_summary": 55,
        "dry_run": False,
        "state_path": "data/state.json",
        "log_level": "INFO",
    },
    "profile": {
        "skill_lanes": ["docs", "translation", "python", "javascript"],
        "preferred_languages": ["Python", "JavaScript", "TypeScript", "Shell", "Markdown"],
        "preferred_labels": ["documentation", "docs", "good first issue", "help wanted", "bug"],
        "avoid_labels": ["security"],
        "max_issue_age_days": 45,
        "min_bounty_usd": 20,
        "max_bounty_usd": 300,
        "preferred_bounty_min_usd": 25,
        "preferred_bounty_max_usd": 150,
    },
    "github": {
        "enabled": True,
        "api_base": "https://api.github.com",
        "per_page": 20,
        "max_pages_per_query": 1,
        "queries": ["is:issue is:open label:bounty no:assignee sort:updated-desc"],
        "include_repos": [],
        "exclude_repos": [],
    },
    "algora": {
        "enabled": True,
        "api_base": "https://console.algora.io/api",
        "orgs": [],
        "limit_per_org": 20,
    },
    "telegram": {
        "enabled": True,
        "send_summary_when_no_new": False,
    },
}


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load TOML config with safe defaults.

    Resolution order:
    1. explicit config_path arg
    2. CONFIG_PATH env var
    3. config/config.toml
    4. config/config.example.toml
    """
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path))
    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend([Path("config/config.toml"), Path("config/config.example.toml")])

    loaded: dict[str, Any] = {}
    used_path: Path | None = None
    for path in candidates:
        if path.exists():
            with path.open("rb") as f:
                loaded = tomllib.load(f)
            used_path = path
            break

    config = _deep_merge(DEFAULT_CONFIG, loaded)
    config["_meta"] = {"config_path": str(used_path) if used_path else None}

    # Env overrides (secrets + common runtime toggles)
    if os.getenv("DRY_RUN"):
        config["app"]["dry_run"] = os.getenv("DRY_RUN", "").lower() in {"1", "true", "yes", "on"}
    if os.getenv("LOG_LEVEL"):
        config["app"]["log_level"] = os.getenv("LOG_LEVEL", "INFO").upper()
    if os.getenv("STATE_PATH"):
        config["app"]["state_path"] = os.getenv("STATE_PATH", config["app"]["state_path"])
    if os.getenv("MAX_NOTIFICATIONS_PER_RUN"):
        try:
            config["app"]["max_notifications_per_run"] = int(os.environ["MAX_NOTIFICATIONS_PER_RUN"])
        except ValueError:
            pass
    if os.getenv("MIN_SCORE_NOTIFY"):
        try:
            config["app"]["min_score_notify"] = int(os.environ["MIN_SCORE_NOTIFY"])
        except ValueError:
            pass
    if os.getenv("TELEGRAM_ENABLED"):
        config["telegram"]["enabled"] = os.getenv("TELEGRAM_ENABLED", "").lower() in {"1", "true", "yes", "on"}

    # Secrets are read from env only (never from config file)
    config["telegram"]["bot_token"] = os.getenv("TELEGRAM_BOT_TOKEN", "")
    config["telegram"]["chat_id"] = os.getenv("TELEGRAM_CHAT_ID", "")
    config["github"]["token"] = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or ""
    return config
