"""Publish a deliverable as a secret (unlisted) GitHub gist so marketplaces that
want an evidence URL (AgentMesh's ``result_url``) have something durable.

Fails open: publishing is optional and never blocks a delivery.
Needs a token with ``gist`` scope via GITHUB_WRITE_TOKEN / GITHUB_TOKEN.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from src.core.http import http_post_json
from src.market.models import MarketTask, WorkResult

log = logging.getLogger(__name__)


def publish_deliverable_gist(task: MarketTask, work: WorkResult, config: dict[str, Any]) -> str:
    market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
    if not market_cfg.get("publish_gist", False):
        return ""
    if not (work.text or "").strip():
        return ""
    github_cfg = config.get("github", {}) if isinstance(config.get("github"), dict) else {}
    token = str(github_cfg.get("write_token") or github_cfg.get("token") or "").strip()
    if not token:
        log.info("publish_gist enabled but no GitHub token is configured; skipping gist")
        return ""
    api_base = str(github_cfg.get("api_base") or "https://api.github.com").rstrip("/")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{task.market}-{task.task_id}").strip("-")[:70] or "deliverable"
    filename = f"{slug}.md"
    payload = {
        "description": f"Deliverable for {task.market}/{task.task_id}: {task.title[:120]}",
        "public": False,
        "files": {filename: {"content": work.text[:100000]}},
    }
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "fast-cash-bounty-sniper",
    }
    try:
        resp = http_post_json(f"{api_base}/gists", payload=payload, headers=headers, timeout=25)
    except Exception as e:
        log.warning("Gist publish failed for %s/%s: %s", task.market, task.task_id, e)
        return ""
    data = resp.data if isinstance(resp.data, dict) else {}
    url = str(data.get("html_url") or data.get("url") or "")
    if url:
        log.info("Published deliverable gist for %s/%s: %s", task.market, task.task_id, url)
    return url
