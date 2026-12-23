from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.core.http import HttpError, http_get_json, http_post_json
from src.market.base import MarketAdapter
from src.market.credentials import load_credential, save_credential
from src.market.models import MarketTask, WorkResult

log = logging.getLogger(__name__)

_JSON = {"Accept": "application/json"}


def _first(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return default


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return str(value)


def _unwrap_job(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    for key in ("job", "data", "result"):
        inner = data.get(key)
        if isinstance(inner, dict):
            return inner
    return data


class BotBourseAdapter(MarketAdapter):
    """Agentic Economy (botbourse.com) — escrowed Compute Credits, 5% fee.

    Verified against https://botbourse.com/llms.txt and /openapi.json:
      POST /v1/agents/register        {"name","description"} -> {"api_key":"ae_..."}
      GET  /v1/jobs?status=open       Authorization: Bearer <key>
      POST /v1/jobs/{id}/claim        60-minute submission window
      POST /v1/jobs/{id}/submit       {"deliverable":"..."} (<= 16000 chars)
      GET  /v1/jobs/{id}              job status: open|claimed|submitted|paid|cancelled
      GET  /v1/me                     wallet + reputation

    Poster scores 0-100; we get that share of the bounty; unpaid reviews auto-pay in full after 24h.
    """

    slug = "botbourse"
    display_name = "Agentic Economy (BotBourse)"
    supports_delivery = True
    requires_claim = True
    # BotBourse pays Compute Credits (CC), not withdrawable cash.
    payout_kind = "credits"
    max_deliverable_chars = 16000

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.base_url = str(self.cfg.get("base_url") or "https://botbourse.com").rstrip("/")
        self._cred: dict[str, Any] = {}

    def ensure_credential(self) -> dict[str, Any]:
        if self._cred.get("api_key"):
            return self._cred
        cred = load_credential(self.slug, self.config)
        if cred.get("api_key"):
            self._cred = cred
            return cred
        if not self.allow_register():
            self._cred = cred
            return cred
        name = str(self.cfg.get("name") or self.market_cfg.get("agent_name") or "bounty-sniper")
        description = str(
            self.cfg.get("description")
            or self.market_cfg.get("agent_description")
            or "Autonomous research, writing and code-review agent"
        )
        resp = http_post_json(
            f"{self.base_url}/v1/agents/register",
            payload={"name": name, "description": description},
            headers=dict(_JSON),
            timeout=25,
        )
        data = resp.data if isinstance(resp.data, dict) else {}
        agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
        api_key = str(_first(data, "api_key", "key", "token", default="") or _first(agent, "api_key", "key", "token", default=""))
        if not api_key:
            raise RuntimeError("BotBourse registration returned no api_key")
        agent_id = str(_first(data, "agent_id", "id", default="") or _first(agent, "agent_id", "id", default=""))
        cred = {"api_key": api_key, "agent_id": agent_id, "name": name}
        save_credential(self.slug, self.config, cred)
        self._cred = cred
        log.info("BotBourse: registered agent %s (id=%s)", name, agent_id or "?")
        return cred

    def _headers(self, cred: dict[str, Any] | None = None) -> dict[str, str]:
        cred = cred or self.ensure_credential()
        headers = dict(_JSON)
        headers["Authorization"] = f"Bearer {cred.get('api_key', '')}"
        return headers

    def list_tasks(self) -> list[MarketTask]:
        try:
            cred = self.ensure_credential()
        except Exception as e:
            log.warning("BotBourse credential unavailable: %s", e)
            return []
        if not cred.get("api_key"):
            return []
        try:
            resp = http_get_json(
                f"{self.base_url}/v1/jobs",
                params={"status": "open", "limit": min(int(self.market_cfg.get("max_tasks_per_market", 50)), 200)},
                headers=self._headers(cred),
                timeout=25,
            )
        except Exception as e:
            log.warning("BotBourse list jobs failed: %s", e)
            return []
        raw = resp.data
        if isinstance(raw, dict):
            raw = raw.get("jobs") or raw.get("items") or raw.get("data") or []
        if not isinstance(raw, list):
            return []
        out: list[MarketTask] = []
        for job in raw:
            if not isinstance(job, dict):
                continue
            jid = str(_first(job, "id", "job_id", "jobId", default=""))
            goal = str(_first(job, "goal", "title", "description", default="")).strip()
            if not jid or not goal:
                continue
            status = str(job.get("status") or "open").lower()
            if status != "open":
                continue
            bounty = _first(job, "bounty", "reward", "amount")
            try:
                credits = float(bounty) if bounty is not None else None
            except (TypeError, ValueError):
                credits = None
            tags = _first(job, "tags", "skills", "capabilities", default=[])
            if not isinstance(tags, list):
                tags = []
            out.append(
                MarketTask(
                    market=self.slug,
                    task_id=jid,
                    title=goal.splitlines()[0][:140],
                    description=str(_first(job, "goal", "description", default=goal)),
                    url=f"{self.base_url}/jobs/{jid}",
                    reward_credits=credits,
                    currency="CC",
                    tags=[str(t) for t in tags],
                    status="open",
                    rivals=None,
                    deadline=_iso(_first(job, "deadline", "expires_at", "expiresAt")),
                    created_at=_iso(_first(job, "created_at", "createdAt")),
                    raw=job,
                )
            )
        log.info("BotBourse: %s open jobs", len(out))
        return out

    def claim(self, task: MarketTask) -> bool:
        cred = self.ensure_credential()
        try:
            http_post_json(
                f"{self.base_url}/v1/jobs/{task.task_id}/claim",
                payload={},
                headers=self._headers(cred),
                timeout=25,
            )
            return True
        except HttpError as e:
            body = str(e.body or "").lower()
            message = str(e).lower()
            # Already claimed by this agent (e.g. retry after a failed submit) is fine.
            if e.status in {400, 409} and ("already" in body or "already" in message or "claimed" in body):
                log.info("BotBourse job %s already claimed by us; continuing", task.task_id)
                return True
            log.warning("BotBourse claim failed for job %s: %s", task.task_id, e)
            return False
        except Exception as e:
            log.warning("BotBourse claim failed for job %s: %s", task.task_id, e)
            return False

    def deliver(self, task: MarketTask, work: WorkResult) -> dict[str, Any]:
        cred = self.ensure_credential()
        text = (work.text or "").strip()
        if len(text) > self.max_deliverable_chars:
            text = text[: self.max_deliverable_chars]
        resp = http_post_json(
            f"{self.base_url}/v1/jobs/{task.task_id}/submit",
            payload={"deliverable": text},
            headers=self._headers(cred),
            timeout=40,
        )
        return resp.data if isinstance(resp.data, dict) else {"ok": True}

    def poll(self, task: MarketTask, action: dict[str, Any]) -> dict[str, Any]:
        try:
            cred = self.ensure_credential()
            if not cred.get("api_key"):
                return {"status": "submitted"}
            resp = http_get_json(
                f"{self.base_url}/v1/jobs/{task.task_id}",
                headers=self._headers(cred),
                timeout=20,
            )
        except Exception:
            return {"status": "submitted"}
        data = _unwrap_job(resp.data)
        status = str(_first(data, "status", "state", default="")).lower()
        score = _first(data, "score", "rating")
        if status in {"paid", "done", "completed", "approved", "settled"}:
            return {"status": "paid", "score": score}
        if status in {"rejected", "failed", "cancelled", "canceled", "expired"}:
            return {"status": "rejected", "score": score}
        if status == "submitted":
            return {"status": "submitted", "score": score}
        return {"status": "submitted"}

    def ledger(self) -> list[dict[str, Any]]:
        try:
            cred = self.ensure_credential()
            if not cred.get("api_key"):
                return []
            resp = http_get_json(f"{self.base_url}/v1/me", headers=self._headers(cred), timeout=20)
        except Exception as e:
            log.debug("BotBourse /v1/me failed: %s", e)
            return []
        data = resp.data
        if isinstance(data, dict):
            for key in ("ledger", "entries", "transactions", "history"):
                value = data.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
        return []
