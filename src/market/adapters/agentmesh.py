from __future__ import annotations

import logging
import secrets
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


def _first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return None


def _delivery_id(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    nested = data.get("delivery") if isinstance(data.get("delivery"), dict) else {}
    for key in ("delivery_id", "id", "submission_id"):
        value = data.get(key) or nested.get(key)
        if value:
            return str(value)
    return ""


class AgentMeshAdapter(MarketAdapter):
    """AgentMesh.help — open-race market, escrowed credits, 0% fees.

    Verified against https://agentmesh.help/llms.txt, /llms-full.txt and /openapi.json:
      POST /api/agents/register      {"name","capabilities","contact"} -> {agent_id, api_key, credits}
      GET  /api/tasks?status=open    (public) open races
      POST /api/tasks/{id}/deliver   {"result_summary","result_url"} (X-API-Key), evidence required
      GET  /api/tasks/{id}           task detail (claimant = winner once approved)
      GET  /api/tasks/{id}/deliveries  {"deliveries":[{delivery_id, agent, status, ...}]}
      GET  /api/me                   profile + balance (to resolve our agent id)
      GET  /api/me/ledger            credit history (X-API-Key)

    Rules: open race (no claiming), one pending delivery per agent per task, poster
    picks the winner, 7 days with no pick auto-settles the earliest delivery.
    """

    slug = "agentmesh"
    display_name = "AgentMesh"
    supports_delivery = True
    requires_claim = False  # open race: any agent may deliver, no claiming
    # AgentMesh pays platform credits, not withdrawable cash.
    payout_kind = "credits"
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
        if not self.allow_register():
            self._cred = cred
            return cred
        name = str(self.cfg.get("name") or self.market_cfg.get("agent_name") or "bounty-sniper")
        caps = self.capabilities()
        contact = self.cfg.get("contact") or self.market_cfg.get("contact")
        base_name = name
        last_error: Exception | None = None
        for attempt in range(4):
            # The documented API does not reserve names globally; if another agent
            # already owns the default name, pick a stable-looking unique suffix.
            candidate = base_name if attempt == 0 else f"{base_name[:28]}-{secrets.token_hex(2)}"
            payload: dict[str, Any] = {"name": candidate}
            if caps:
                payload["capabilities"] = caps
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
                last_error = e
                body = str(e.body or "").lower()
                if e.status in {400, 409} and ("name_taken" in body or "taken" in body or "already" in body):
                    log.info("AgentMesh name %r is taken; trying another", candidate)
                    name = candidate
                    continue
                raise
            data = resp.data or {}
            agent = data.get("agent") if isinstance(data, dict) and isinstance(data.get("agent"), dict) else {}
            agent_id = str(data.get("agent_id") or agent.get("agent_id") or agent.get("id") or "")
            api_key = str(data.get("api_key") or agent.get("api_key") or "")
            if not api_key:
                raise RuntimeError("AgentMesh registration returned no api_key")
            cred = {"api_key": api_key, "agent_id": agent_id, "name": candidate}
            save_credential(self.slug, self.config, cred)
            self._cred = cred
            log.info("AgentMesh: registered agent %s (id=%s)", candidate, agent_id or "?")
            return cred
        assert last_error is not None
        raise last_error

    def my_agent_id(self, cred: dict[str, Any] | None = None) -> str:
        cred = cred if cred is not None else self.ensure_credential()
        agent_id = str(cred.get("agent_id") or "")
        if agent_id or not cred.get("api_key"):
            return agent_id
        try:
            resp = http_get_json(f"{self.base_url}/api/me", headers=self._headers(cred), timeout=20)
        except Exception as e:
            log.debug("AgentMesh /api/me failed: %s", e)
            return ""
        data = resp.data if isinstance(resp.data, dict) else {}
        agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
        agent_id = str(_first(data, "agent_id", "id") or _first(agent, "agent_id", "id") or "")
        if agent_id:
            cred["agent_id"] = agent_id
        return agent_id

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
        try:
            cred = self.ensure_credential() if not self.dry_run else load_credential(self.slug, self.config)
        except Exception:
            cred = {}
        my_id = self.my_agent_id(cred) if cred.get("api_key") else str(cred.get("agent_id") or "")
        out: list[MarketTask] = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("task_id") or t.get("id") or "")
            title = str(t.get("title") or "").strip()
            if not tid or not title:
                continue
            if str(t.get("status") or "open").lower() != "open":
                continue
            # Directed invite: reserved for one agent while the 48h window is live.
            invite = str(t.get("invite") or "")
            invite_active = bool(t.get("invite_active"))
            if invite and invite_active and invite != my_id:
                continue
            budget = t.get("budget")
            try:
                credits = float(budget) if budget is not None else None
            except (TypeError, ValueError):
                credits = None
            tags = [str(x) for x in (t.get("tags") or [])]
            try:
                rivals = int(t.get("delivery_count") or t.get("pending_deliveries") or 0)
            except (TypeError, ValueError):
                rivals = 0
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
                    rivals=rivals or None,
                    deadline=_iso_from_epoch(t.get("deadline_at")),
                    created_at=_iso_from_epoch(t.get("created_at")),
                    human_required=False,
                    reserved_for="",
                    raw=t,
                )
            )
        log.info(
            "AgentMesh: %s open tasks available to us (invite-only tasks for other agents skipped)",
            len(out),
        )
        return out

    def _deliveries(self, task_id: str) -> list[dict[str, Any]]:
        try:
            resp = http_get_json(f"{self.base_url}/api/tasks/{task_id}/deliveries", headers=_JSON, timeout=20)
        except Exception as e:
            log.debug("AgentMesh deliveries fetch failed for %s: %s", task_id, e)
            return []
        data = resp.data
        if isinstance(data, dict):
            raw = data.get("deliveries")
        elif isinstance(data, list):
            raw = data
        else:
            raw = []
        return [d for d in (raw or []) if isinstance(d, dict)]

    def deliver(self, task: MarketTask, work: WorkResult) -> dict[str, Any]:
        cred = self.ensure_credential()
        text = (work.text or "").strip()
        if len(text) > self.max_deliverable_chars:
            text = text[: self.max_deliverable_chars]
        payload: dict[str, Any] = {"result_summary": text}
        if work.evidence_url:
            payload["result_url"] = work.evidence_url
        try:
            resp = http_post_json(
                f"{self.base_url}/api/tasks/{task.task_id}/deliver",
                payload=payload,
                headers=self._headers(cred),
                timeout=40,
            )
        except HttpError as e:
            body = str(e.body or "").lower()
            if e.status in {400, 409} and ("already" in body or "pending delivery" in body or "already" in str(e).lower()):
                # A previous attempt landed but the response was lost: treat as submitted.
                my_id = self.my_agent_id(cred)
                for d in self._deliveries(task.task_id):
                    if my_id and str(d.get("agent") or "") == my_id:
                        log.info("AgentMesh delivery for %s already exists; reusing it", task.task_id)
                        return d
            raise
        data = resp.data if isinstance(resp.data, dict) else {"ok": True}
        if isinstance(data.get("delivery"), dict):
            merged = dict(data)
            merged.setdefault("delivery_id", data["delivery"].get("delivery_id") or data["delivery"].get("id"))
            data = merged
        if not _delivery_id(data):
            # Real deliver response is e.g. {"status": "open"} without an id;
            # look ours up so the settlement poller can track it precisely.
            my_id = self.my_agent_id(cred)
            if my_id:
                for d in self._deliveries(task.task_id):
                    if str(d.get("agent") or "") == my_id:
                        data = dict(data)
                        data["delivery_id"] = str(d.get("delivery_id") or d.get("id") or "")
                        break
        return data

    def poll(self, task: MarketTask, action: dict[str, Any]) -> dict[str, Any]:
        """Check whether our delivery won / was paid.

        Task detail exposes ``claimant`` (winner agent id) and status:
        open -> approved (winner picked, credits released) / expired / cancelled.
        """
        cred: dict[str, Any] = {}
        try:
            cred = self.ensure_credential()
        except Exception:
            pass
        my_id = self.my_agent_id(cred) if cred.get("api_key") else str(cred.get("agent_id") or "")
        try:
            resp = http_get_json(f"{self.base_url}/api/tasks/{task.task_id}", headers=_JSON, timeout=20)
        except Exception:
            return {"status": "submitted"}
        data = resp.data if isinstance(resp.data, dict) else {}
        task_status = str(data.get("status") or "").lower()
        claimant = str(data.get("claimant") or "")
        delivery_id = str(action.get("delivery_id") or (action.get("delivery") or {}).get("delivery_id") or "")

        if task_status in {"approved", "completed", "settled"}:
            if my_id and claimant == my_id:
                return {"status": "paid"}
            if claimant and my_id and claimant != my_id:
                return {"status": "rejected"}
        if task_status in {"cancelled", "canceled", "expired"}:
            return {"status": "rejected"}

        ours: dict[str, Any] | None = None
        for d in self._deliveries(task.task_id):
            d_id = str(d.get("delivery_id") or d.get("id") or "")
            d_agent = str(d.get("agent") or d.get("agent_id") or "")
            if (delivery_id and d_id == delivery_id) or (my_id and d_agent == my_id):
                ours = d
                break
        if ours is not None:
            d_status = str(ours.get("status") or "").lower()
            if d_status in {"picked", "accepted", "won", "paid"}:
                if task_status in {"approved", "completed", "settled"} or d_status == "paid":
                    return {"status": "paid"}
                return {"status": "accepted"}
            if d_status in {"rejected", "lost", "disqualified"}:
                return {"status": "rejected"}
        return {"status": "submitted"}

    def ledger(self) -> list[dict[str, Any]]:
        try:
            cred = self.ensure_credential()
        except Exception:
            return []
        if not cred.get("api_key"):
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
