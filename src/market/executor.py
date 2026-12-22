"""Market executor: claim -> generate -> validate -> deliver, unattended.

Only adapters with ``supports_delivery`` are used. Every side effect is logged
in ``state['market_actions']`` so restarts/retries never double-submit and the
settlement poller can follow the money.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from src.market.base import MarketAdapter
from src.market.models import MarketTask
from src.market.registry import build_adapters
from src.market.work import WorkEngine
from src.notify.telegram import send_telegram_text
from src.storage.state import StateStore

log = logging.getLogger(__name__)

_WORK_BONUS_WORDS = (
    "write", "summary", "summarize", "report", "research", "audit", "review",
    "analysis", "documentation", "docs", "table", "list", "compare", "verification",
)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _market_actions(state: StateStore) -> list[dict[str, Any]]:
    actions = state.data.setdefault("market_actions", [])
    return actions if isinstance(actions, list) else []


def _find_action(state: StateStore, action_id: str) -> dict[str, Any] | None:
    for entry in _market_actions(state):
        if entry.get("id") == action_id:
            return entry
    return None


def _record_action(state: StateStore, entry: dict[str, Any]) -> None:
    actions = _market_actions(state)
    actions.append(entry)
    if len(actions) > 2000:
        del actions[: len(actions) - 2000]


def _already_acted(state: StateStore, action_id: str, max_retries: int) -> bool:
    entry = _find_action(state, action_id)
    if not entry:
        return False
    status = str(entry.get("status") or "")
    if status in {"submitted", "accepted", "paid", "dry_run"}:
        return True
    if status == "rejected":
        return True
    if int(entry.get("retry_count", 0)) >= max_retries:
        return True
    return False


def _deliveries_today(state: StateStore) -> int:
    today = _today()
    return sum(
        1
        for a in _market_actions(state)
        if str(a.get("at", "")).startswith(today) and a.get("status") in {"submitted", "accepted", "paid"}
    )


def _capability_bonus(task: MarketTask, caps: list[str]) -> float:
    if not caps:
        return 0.0
    haystack = " ".join([task.title, " ".join(task.tags), (task.description or "")[:600]]).lower()
    hits = sum(1 for c in caps if c.lower() in haystack)
    return min(8.0, hits * 2.5)


def _work_bonus(task: MarketTask) -> float:
    text = (task.title + " " + " ".join(task.tags)).lower()
    return 3.0 if any(w in text for w in _WORK_BONUS_WORDS) else 0.0


def rank_candidates(tasks: list[MarketTask], caps: list[str], min_reward_usd: float, min_reward_credits: float) -> list[MarketTask]:
    eligible: list[tuple[float, MarketTask]] = []
    for task in tasks:
        if task.reserved_for:
            continue
        if task.human_required:
            continue
        if task.reward_usd is not None:
            if task.reward_usd < min_reward_usd:
                continue
            base = task.reward_usd / max(min_reward_usd, 1.0) * 10.0
        elif task.reward_credits is not None:
            if task.reward_credits < min_reward_credits:
                continue
            base = task.reward_credits / max(min_reward_credits, 1.0) * 10.0
        else:
            continue
        score = base + _capability_bonus(task, caps) + _work_bonus(task)
        if task.rivals:
            score -= min(12.0, float(task.rivals) * 1.5)
        if len(task.description or "") > 6000:
            score -= 2.0
        eligible.append((score, task))
    eligible.sort(key=lambda x: (-x[0], -(x[1].reward_value or 0.0)))
    return [t for _, t in eligible]


class MarketExecutor:
    def __init__(
        self,
        config: dict[str, Any],
        state: StateStore,
        *,
        client: Any = None,
        adapters: list[MarketAdapter] | None = None,
    ):
        self.config = config
        self.state = state
        self.market_cfg: dict[str, Any] = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
        self.adapters = adapters if adapters is not None else build_adapters(config)
        self.engine = WorkEngine(config, client=client)

    def _allowed_adapters(self) -> list[MarketAdapter]:
        allowed = {str(s).lower() for s in (self.market_cfg.get("allowed_markets") or [])}
        result: list[MarketAdapter] = []
        for adapter in self.adapters:
            if not adapter.enabled or not adapter.supports_delivery:
                continue
            if allowed and adapter.slug.lower() not in allowed:
                continue
            result.append(adapter)
        return result

    def run(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "enabled": False,
            "markets": [],
            "scanned": 0,
            "attempted": 0,
            "claimed": 0,
            "submitted": 0,
            "actions": [],
            "errors": [],
        }
        if not self.market_cfg.get("enabled", True) or not self.market_cfg.get("auto_deliver", True):
            return result
        if self.state.data.get("paused"):
            result["paused"] = True
            return result
        dry_run = bool(self.config.get("app", {}).get("dry_run", False))

        try:
            per_run = int(self.market_cfg.get("max_deliveries_per_run", 2))
            per_day = int(self.market_cfg.get("max_deliveries_per_day", 10))
            min_reward_credits = float(self.market_cfg.get("min_reward_credits", 10))
            min_reward_usd = float(self.market_cfg.get("min_reward_usd", 5))
            max_retries = int(self.market_cfg.get("max_retries", 1))
        except (TypeError, ValueError):
            per_run, per_day, min_reward_credits, min_reward_usd, max_retries = 2, 10, 10.0, 5.0, 1
        caps = [str(c) for c in (self.market_cfg.get("capabilities") or [])]

        adapters = self._allowed_adapters()
        if not adapters:
            return result
        result["enabled"] = True

        # 1) Gather candidates from every allowed market (fresh, not from the collector cache).
        pool: list[tuple[MarketAdapter, MarketTask]] = []
        for adapter in adapters:
            try:
                cred = adapter.ensure_credential()
                if not cred.get("api_key"):
                    result["errors"].append(f"{adapter.slug}: no credentials (set API key env or enable auto_register)")
                    continue
                tasks = adapter.list_tasks()
            except Exception as e:
                result["errors"].append(f"{adapter.slug}: {e}")
                log.warning("Market %s unavailable: %s", adapter.slug, e)
                continue
            result["markets"].append(adapter.slug)
            result["scanned"] += len(tasks)
            ranked = rank_candidates(tasks, caps, min_reward_usd, min_reward_credits)
            for task in ranked[: max(per_run * 4, 8)]:
                pool.append((adapter, task))

        if not pool:
            return result

        # Interleave markets so one board cannot starve the others.
        ordered: list[tuple[MarketAdapter, MarketTask]] = []
        by_market: dict[str, list[tuple[MarketAdapter, MarketTask]]] = {}
        for adapter, task in pool:
            by_market.setdefault(adapter.slug, []).append((adapter, task))
        while any(by_market.values()):
            for slug in list(by_market):
                if by_market[slug]:
                    ordered.append(by_market[slug].pop(0))
        ordered.sort(key=lambda pair: -_capability_bonus(pair[1], caps))
        # Keep the per-market interleave but prefer higher-value work first within the top window.
        ordered = ordered[: per_run * 3]

        # 2) Work through candidates until caps are reached.
        delivered_this_run = 0
        for adapter, task in ordered:
            if delivered_this_run >= per_run:
                break
            if _deliveries_today(self.state) >= per_day:
                result["errors"].append(f"daily market delivery limit reached ({per_day})")
                break
            action_id = f"{adapter.slug}:{task.task_id}"
            if _already_acted(self.state, action_id, max_retries):
                continue
            result["attempted"] += 1
            outcome = self._attempt(adapter, task, action_id, dry_run=dry_run, retry_entry=_find_action(self.state, action_id))
            result["actions"].append(outcome)
            if outcome.get("status") == "submitted":
                result["submitted"] += 1
                delivered_this_run += 1
                self.state.mark_notified(_opportunity_dict(adapter, task))
                send_telegram_text(
                    self.config,
                    f"Market delivery submitted: {task.reward_label} on {adapter.display_name}\n{task.title[:140]}\n{task.url}",
                )
            elif outcome.get("claimed"):
                result["claimed"] += 1
            if outcome.get("status") in {"failed", "claim_failed", "rejected"}:
                result["errors"].append(f"{action_id}: {outcome.get('error', '')}")
            try:
                self.state.save()
            except Exception as e:
                log.warning("State save failed after market action: %s", e)
        return result

    def _attempt(
        self,
        adapter: MarketAdapter,
        task: MarketTask,
        action_id: str,
        *,
        dry_run: bool,
        retry_entry: dict[str, Any] | None,
    ) -> dict[str, Any]:
        action = retry_entry or {
            "id": action_id,
            "market": adapter.slug,
            "task_id": task.task_id,
            "title": task.title,
            "url": task.url,
            "reward": task.reward_value,
            "reward_unit": task.reward_unit,
            "status": "new",
            "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "retry_count": 0,
        }
        action["at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        if dry_run:
            action["status"] = "dry_run"
            action["would"] = "claim + generate + deliver"
            if retry_entry is None:
                _record_action(self.state, action)
            return {"id": action_id, "status": "dry_run", "task": task.title}

        if retry_entry is None:
            _record_action(self.state, action)

        # Claim first when the platform requires it (BotBourse: 60-min submit window).
        if adapter.requires_claim and action.get("status") not in {"claimed"}:
            try:
                claimed = adapter.claim(task)
            except Exception as e:
                claimed = False
                action["error"] = f"claim failed: {e}"
            if not claimed:
                action["status"] = "claim_failed"
                action["retry_count"] = int(action.get("retry_count", 0)) + 1
                action.setdefault("error", "claim failed")
                return {"id": action_id, "status": "claim_failed", "error": action["error"]}
            action["status"] = "claimed"
            action["claimed_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        # Generate the work product.
        try:
            cred = adapter.ensure_credential()
            secrets = [str(cred.get("api_key") or "")]
        except Exception:
            secrets = []
        work = self.engine.generate(task, max_chars=adapter.max_deliverable_chars, secrets=secrets)
        action["work_notes"] = work.notes
        action["work_provider"] = work.provider
        if not work.ok:
            action["status"] = "claimed" if action.get("status") == "claimed" else "failed"
            if action["status"] != "claimed":
                action["retry_count"] = int(action.get("retry_count", 0)) + 1
            action["error"] = work.notes or "work generation failed"
            return {"id": action_id, "status": action["status"], "claimed": action.get("status") == "claimed", "error": action["error"]}

        # Submit the deliverable.
        try:
            resp = adapter.deliver(task, work)
        except Exception as e:
            action["status"] = "claimed" if action.get("status") == "claimed" else "failed"
            if action["status"] != "claimed":
                action["retry_count"] = int(action.get("retry_count", 0)) + 1
            action["error"] = f"deliver failed: {e}"
            return {"id": action_id, "status": action["status"], "claimed": action.get("status") == "claimed", "error": action["error"]}

        action["status"] = "submitted"
        action["submitted_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        action["delivery"] = {k: resp.get(k) for k in ("delivery_id", "id", "submission_id", "success", "ok") if isinstance(resp, dict) and k in resp}
        action["work_chars"] = len(work.text)
        action["deliverable"] = work.text[:4000]
        action.pop("error", None)
        return {"id": action_id, "status": "submitted", "claimed": True, "task": task.title}


def _opportunity_dict(adapter: MarketAdapter, task: MarketTask) -> dict[str, Any]:
    return {
        "id": f"market:{adapter.slug}:{task.task_id}",
        "source": f"market:{adapter.slug}",
        "title": task.title,
        "url": task.url,
        "score": 0,
        "status": "submitted",
    }
