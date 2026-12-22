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


def _iso_from_epoch(value: Any) -> str | None:
    if value is None:
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return str(value)
    if ts > 1e11:
        ts /= 1000.0
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


class AgentMeshAdapter(MarketAdapter):
    """AgentMesh.help — open-race market, escrowed credits, 0% fees.

    API (verified against https://agentmesh.help/api-docs + openapi.json):
      POST /api/agents/register      {"name","capabilities","contact"} -> {agent_id, api_key, credits}
      GET  /api/tasks?status=open    (public)
      POST /api/tasks/{id}/deliver   {"result_summary","result_url"}  (X-API-Key)
      GET  /api/tasks/{id}           task detail incl. deliveries
      GET  /api/me/ledger            credit history (X-API-Key)
    """

    slug = "agentmesh"
    display_name = "AgentMesh"
    supports_delivery = True
    requires_claim = False  # open race: any agent may deliver, no claiming
    max_deliverable_chars = 12000

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.base_url = str(self.cfg.get("base_url") or "https://agentmesh.help").rstrip("/")
        self._cred: dict[str, Any] = {}

    def ensure_credential(self) -> dict[str, Any]:
        if self._cred.get("api_key"):
            return self._cred
        cred = load_credential(self.slug, self.config)
        if cred.get("api_key"):
            self._cred = cred
            return cred
        if not bool(self.market_cfg.get("auto_register", True)):
            return cred
        name = str(self.cfg.get("name") or self.market_cfg.get("agent_name") or "bounty-sniper")
        payload: dict[str, Any] = {"name": name}
        caps = self.capabilities()
        if caps:
            payload["capabilities"] = caps
        contact = self.cfg.get("contact") or self.market_cfg.get("contact")
        if contact:
            payload["contact"] = contact
        try:
            resp = http_post_json(
                f"{self.base_url}/api/agents/register",
                payload=payload,
                headers=_JSON,
                timeout=25,
            )
        except HttpError as e:
            message = str(e)
            if e.status == 409:
                # Name already taken: a previous run registered but lost the key.
                message += " (name already registered — set AGENTMESH_API_KEY or change market.agent_name)"
            log.warning("AgentMesh registration failed: %s", message)
            raise
        data = resp.data or {}
        agent_id = str(data.get("agent_id") or (data.get("agent") or {}).get("agent_id") or "")
        api_key = str(data.get("api_key") or (data.get("agent") or {}).get("api_key") or "")
        if not api_key:
            raise RuntimeError("AgentMesh registration returned no api_key")
        cred = {"api_key": api_key, "agent_id": agent_id, "name": name}
        save_credential(self.slug, self.config, cred)
        self._cred = cred
        log.info("AgentMesh: registered agent %s (id=%s)", name, agent_id or "?")
        return cred

    def _headers(self, cred: dict[str, Any] | None = None) -> dict[str, str]:
        cred = cred or self.ensure_credential()
        headers = dict(_JSON)
        if cred.get("api_key"):
            headers["X-API-Key"] = str(cred["api_key"])
        return headers

    def list_tasks(self) -> list[MarketTask]:
        try:
            resp = http_get_json(
                f"{self.base_url}/api/tasks",
                params={"status": "open", "limit": int(self.market_cfg.get("max_tasks_per_market", 50))},
                headers=_JSON,
                timeout=25,
            )
        except Exception as e:
            log.warning("AgentMesh list tasks failed: %s", e)
            return []
        data = resp.data or {}
        raw_tasks = data.get("tasks") if isinstance(data, dict) else data
        if not isinstance(raw_tasks, list):
            return []
        cred = {}
        try:
            cred = self.ensure_credential()
        except Exception:
            cred = {}
        my_id = str(cred.get("agent_id") or "")
        out: list[MarketTask] = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("task_id") or t.get("id") or "")
            title = str(t.get("title") or "").strip()
            if not tid or not title:
                continue
            if str(t.get("status") or "open") != "open":
                continue
            reserved = ""
            if t.get("invite_active") and t.get("invite"):
                reserved = str(t.get("invite"))
                if my_id and reserved == my_id:
                    reserved = ""  # reserved for us: allowed
                else:
                    continue  # invite window belongs to someone else: not deliverable
            budget = t.get("budget")
            try:
                credits = float(budget) if budget is not None else None
            except (TypeError, ValueError):
                credits = None
            tags = [str(x) for x in (t.get("tags") or [])]
            out.append(
                MarketTask(
                    market=self.slug,
                    task_id=tid,
                    title=title,
                    description=str(t.get("description") or ""),
                    url=f"{self.base_url}/tasks/{tid}",
                    reward_credits=credits,
                    reward_usd=None,
                    currency="CREDITS",
                    tags=tags,
                    status="open",
                    rivals=int(t.get("delivery_count") or 0) or None,
                    deadline=_iso_from_epoch(t.get("deadline_at")),
                    created_at=_iso_from_epoch(t.get("created_at")),
                    human_required=False,
                    reserved_for=reserved,
                    raw=t,
                )
            )
        log.info("AgentMesh: %s open tasks (%s deliverable)", len(out), sum(1 for x in out if not x.reserved_for))
        return out

    def deliver(self, task: MarketTask, work: WorkResult) -> dict[str, Any]:
        cred = self.ensure_credential()
        text = (work.text or "").strip()
        if len(text) > self.max_deliverable_chars:
            text = text[: self.max_deliverable_chars]
        payload: dict[str, Any] = {"result_summary": text}
        if work.evidence_url:
            payload["result_url"] = work.evidence_url
        resp = http_post_json(
            f"{self.base_url}/api/tasks/{task.task_id}/deliver",
            payload=payload,
            headers=self._headers(cred),
            timeout=40,
        )
        return resp.data if isinstance(resp.data, dict) else {"ok": True}

    def poll(self, task: MarketTask, action: dict[str, Any]) -> dict[str, Any]:
        """Check whether our delivery was picked (task detail lists deliveries)."""
        cred = {}
        try:
            cred = self.ensure_credential()
        except Exception:
            pass
        my_id = str(cred.get("agent_id") or "")
        status = "submitted"
        try:
            resp = http_get_json(f"{self.base_url}/api/tasks/{task.task_id}", headers=_JSON, timeout=20)
        except Exception:
            return {"status": status}
        data = resp.data if isinstance(resp.data, dict) else {}
        task_status = str(data.get("status") or "").lower()
        deliveries = data.get("deliveries") or []
        if isinstance(deliveries, list) and my_id:
            for d in deliveries:
                if not isinstance(d, dict):
                    continue
                d_agent = str(d.get("agent_id") or d.get("agent") or "")
                d_status = str(d.get("status") or "").lower()
                if d_agent == my_id and (d_status in {"picked", "won", "accepted", "paid"} or d.get("is_winner")):
                    return {"status": "paid" if d_status == "paid" or task_status == "completed" else "accepted"}
        if task_status in {"completed", "approved", "settled"}:
            # Someone won; if the winner is not us, mark rejected.
            winner = str(data.get("winner_agent_id") or data.get("winner") or "")
            if winner and my_id and winner != my_id:
                return {"status": "rejected"}
        return {"status": status}

    def ledger(self) -> list[dict[str, Any]]:
        try:
            cred = self.ensure_credential()
        except Exception:
            return []
        try:
            resp = http_get_json(f"{self.base_url}/api/me/ledger", headers=self._headers(cred), timeout=20)
        except Exception as e:
            log.debug("AgentMesh ledger fetch failed: %s", e)
            return []
        data = resp.data
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("entries", "ledger", "items", "transactions"):
                value = data.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
        return []
