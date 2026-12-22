"""Per-market credential storage.

Order of precedence:
1. ``MARKET_CREDENTIALS_JSON`` env var — JSON object keyed by market slug, e.g.
   ``{"agentmesh": {"api_key": "amk_...", "agent_id": "agt_..."}}`` (handy for CI,
   where the filesystem is ephemeral and only one secret needs rotating).
2. per-market env vars (``AGENTMESH_API_KEY`` / ``AGENTMESH_AGENT_ID``,
   ``BOTBOURSE_API_KEY`` / ``BOTBOURSE_AGENT_ID``).
3. ``<secrets_dir>/<slug>.json`` written after auto-registration (0600).

TaskMarket does not use an API key: its credential is the CLI keystore under
``$TASKMARKET_HOME`` (default ``<secrets_dir>/taskmarket``), restored from
``TASKMARKET_KEYSTORE_B64`` in CI. Its adapter still reads this module for
optional ``keystore_b64`` / ``keystore_path`` entries.

``data/secrets/`` is git-ignored and never committed by any workflow.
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
}


def secrets_dir(config: dict[str, Any]) -> Path:
    market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
    raw = os.getenv("MARKET_SECRETS_DIR") or str(market_cfg.get("secrets_dir") or "data/secrets")
    return Path(raw)


def _credentials_json(slug: str) -> dict[str, Any]:
    raw = os.getenv("MARKET_CREDENTIALS_JSON", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception as e:
        log.warning("MARKET_CREDENTIALS_JSON is not valid JSON: %s", e)
        return {}
    if not isinstance(data, dict):
        return {}
    value = data.get(slug)
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items() if v}
    # Also accept {"api_key": "...", ...} when only one market is configured.
    if "api_key" in data and not any(isinstance(v, dict) for v in data.values()):
        return {str(k): v for k, v in data.items() if v}
    return {}


def load_credential(slug: str, config: dict[str, Any]) -> dict[str, Any]:
    cred: dict[str, Any] = {}
    shared = _credentials_json(slug)
    if shared:
        cred.update(shared)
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
