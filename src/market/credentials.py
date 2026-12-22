"""Per-market credential storage.

Order of precedence:
1. environment variable (e.g. ``AGENTMESH_API_KEY``) — used by GitHub Actions
2. ``<secrets_dir>/<slug>.json`` written after auto-registration (0600)

The secrets dir must stay git-ignored (``data/secrets/`` is in .gitignore).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ENV_KEYS: dict[str, str] = {
    "agentmesh": "AGENTMESH_API_KEY",
    "botbourse": "BOTBOURSE_API_KEY",
    "taskmarket": "TASKMARKET_API_KEY",
}


def secrets_dir(config: dict[str, Any]) -> Path:
    market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
    raw = str(market_cfg.get("secrets_dir") or "data/secrets")
    return Path(raw)


def load_credential(slug: str, config: dict[str, Any]) -> dict[str, Any]:
    cred: dict[str, Any] = {}
    env_name = ENV_KEYS.get(slug, "")
    if env_name:
        value = os.getenv(env_name, "").strip()
        if value:
            cred["api_key"] = value
            agent_id = os.getenv(f"{env_name.removesuffix('_API_KEY')}_AGENT_ID", "").strip()
            if agent_id:
                cred["agent_id"] = agent_id
    path = secrets_dir(config) / f"{slug}.json"
    if path.exists():
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for k, v in stored.items():
                    if v and not cred.get(k):
                        cred[k] = v
        except Exception as e:  # corrupt credential file must not crash the run
            log.warning("Could not read credential file %s: %s", path, e)
    return cred


def save_credential(slug: str, config: dict[str, Any], cred: dict[str, Any]) -> None:
    directory = secrets_dir(config)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{slug}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cred, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    log.info("Saved %s credentials to %s", slug, path)
