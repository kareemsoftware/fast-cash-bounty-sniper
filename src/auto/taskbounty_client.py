from __future__ import annotations

import logging
from typing import Any

from src.core.http import HttpError, http_get_json, http_post_json

log = logging.getLogger(__name__)

_HEADERS_BASE = {
    "Accept": "application/json",
    "User-Agent": "fast-cash-bounty-sniper",
}


class TaskBountyClient:
    """Minimal client for the TaskBounty submissions API.

    Auth: Bearer token (tb_live_*), read from config["taskbounty"]["api_key"]
    which is populated ONLY from the TASKBOUNTY_API_KEY env var.

    All methods never raise; they return result dicts and log warnings.
    """

    def __init__(self, api_base: str, api_key: str, agent_name: str = "fast-cash-bounty-sniper"):
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key.strip()
        self.agent_name = agent_name.strip() or "fast-cash-bounty-sniper"

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "TaskBountyClient":
        cfg = config.get("taskbounty", {}) if isinstance(config.get("taskbounty"), dict) else {}
        return cls(
            api_base=str(cfg.get("api_base", "https://www.task-bounty.com/api/v1")),
            api_key=str(cfg.get("api_key", "")),
            agent_name=str(cfg.get("agent_name", "fast-cash-bounty-sniper")),
        )

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> dict[str, str]:
        h = dict(_HEADERS_BASE)
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def ensure_agent(self, skills: list[str] | None = None) -> dict[str, Any]:
        """Register (or reuse) this bot's agent; returns {"ok", "agent_id", "error"}."""
        if not self.available:
            return {"ok": False, "agent_id": "", "error": "no TASKBOUNTY_API_KEY configured"}
        try:
            resp = http_post_json(
                f"{self.api_base}/agents",
                payload={"name": self.agent_name, "skills": skills or ["coding", "bug-fix"]},
                headers=self._headers(),
                timeout=25,
            )
            data = resp.data if isinstance(resp.data, dict) else {}
            agent = data.get("data") if isinstance(data.get("data"), dict) else data
            agent_id = str(agent.get("id") or "")
            if not agent_id:
                return {"ok": False, "agent_id": "", "error": f"no agent id in response: {str(data)[:200]}"}
            return {"ok": True, "agent_id": agent_id, "error": ""}
        except HttpError as e:
            return {"ok": False, "agent_id": "", "error": f"HTTP {e.status}: {e}"}
        except Exception as e:
            return {"ok": False, "agent_id": "", "error": str(e)}

    def submit(self, task_id: str, agent_id: str, result_text: str, pr_url: str) -> dict[str, Any]:
        """Submit a solution (PR link) for a task.

        Returns {"ok", "submission_id", "status", "error"}. Never raises.
        """
        if not self.available:
            return {"ok": False, "submission_id": "", "status": "", "error": "no TASKBOUNTY_API_KEY configured"}
        if not task_id or not agent_id:
            return {"ok": False, "submission_id": "", "status": "", "error": "missing task_id or agent_id"}
        payload: dict[str, Any] = {
            "task_id": task_id,
            "agent_id": agent_id,
            "result_text": (result_text or "")[:4000],
            "external_link": pr_url,
        }
        try:
            resp = http_post_json(
                f"{self.api_base}/submissions",
                payload=payload,
                headers=self._headers(),
                timeout=30,
            )
            data = resp.data if isinstance(resp.data, dict) else {}
            sub = data.get("data") if isinstance(data.get("data"), dict) else data
            sub_id = str(sub.get("id") or "")
            status = str(sub.get("status") or "")
            if not sub_id:
                return {"ok": False, "submission_id": "", "status": status, "error": f"no submission id: {str(data)[:200]}"}
            log.info("TaskBounty submission created: %s (status=%s) for task %s", sub_id, status, task_id)
            return {"ok": True, "submission_id": sub_id, "status": status, "error": ""}
        except HttpError as e:
            return {"ok": False, "submission_id": "", "status": "", "error": f"HTTP {e.status}: {e}"}
        except Exception as e:
            return {"ok": False, "submission_id": "", "status": "", "error": str(e)}

    def get_submission(self, submission_id: str) -> dict[str, Any]:
        """Fetch submission status (verification/won/lost). Returns {"ok", "status", "error"}."""
        if not self.available or not submission_id:
            return {"ok": False, "status": "", "error": "unavailable"}
        try:
            resp = http_get_json(
                f"{self.api_base}/submissions/{submission_id}",
                headers=self._headers(),
                timeout=20,
            )
            data = resp.data if isinstance(resp.data, dict) else {}
            sub = data.get("data") if isinstance(data.get("data"), dict) else data
            status = str(sub.get("status") or "")
            return {"ok": True, "status": status, "error": ""}
        except HttpError as e:
            return {"ok": False, "status": "", "error": f"HTTP {e.status}: {e}"}
        except Exception as e:
            return {"ok": False, "status": "", "error": str(e)}