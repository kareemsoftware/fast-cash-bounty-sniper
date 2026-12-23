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
from src.market.models import MarketTask, WorkResult
from src.market.publish import publish_deliverable_gist
from src.market.registry import build_adapters
from src.market.work import WorkEngine
from src.notify.telegram import send_telegram_text
from src.storage.state import StateStore

log = logging.getLogger(__name__)

_WORK_BONUS_WORDS = (
    "write", "summary", "summarize", "report", "research", "audit", "review",
    "analysis", "documentation", "docs", "table", "list", "compare", "verification",
)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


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
    # "dry_run" is NOT terminal: tasks skipped while DRY_RUN=true must be
    # pickable on the next live run instead of being blocked forever.
    if status in {"submitted", "accepted", "paid", "rejected", "skipped"}:
        return True
    if int(entry.get("retry_count", 0)) > max_retries:
        return True
    return False


def _deliveries_today(state: StateStore) -> int:
    today = _today()
    return sum(
        1
        for a in _market_actions(state)
        if str(a.get("at", "")).startswith(today)
        and str(a.get("submitted_at", "")).startswith(today)
        and a.get("status") in {"submitted", "accepted", "paid"}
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


def rank_candidates(
    tasks: list[MarketTask],
    caps: list[str],
    min_reward_usd: float,
    min_reward_credits: float,
) -> list[MarketTask]:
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
        # cash_only (default True): never deliver into markets that pay platform
        # credits instead of withdrawable cash — that work cannot become money.
        cash_only = bool(self.market_cfg.get("cash_only", True))
        result: list[MarketAdapter] = []
        for adapter in self.adapters:
            if not adapter.enabled or not adapter.supports_delivery:
                continue
            if allowed and adapter.slug.lower() not in allowed:
                continue
            if cash_only and str(getattr(adapter, "payout_kind", "cash")).lower() != "cash":
                log.info(
                    "Market %s skipped: pays %s, not cash (market.cash_only=true)",
                    adapter.slug,
                    getattr(adapter, "payout_kind", "cash"),
                )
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
            claim_ttl = int(self.market_cfg.get("claim_ttl_seconds", 2700))
        except (TypeError, ValueError):
            per_run, per_day, min_reward_credits, min_reward_usd, max_retries, claim_ttl = 2, 10, 10.0, 5.0, 1, 2700
        caps = [str(c) for c in (self.market_cfg.get("capabilities") or [])]

        adapters = self._allowed_adapters()
        if not adapters:
            return result
        result["enabled"] = True

        # 1) Gather candidates from every allowed market (fresh, not from the collector cache).
        ranked_by_market: dict[str, list[tuple[MarketAdapter, MarketTask]]] = {}
        for adapter in adapters:
            try:
                cred = adapter.ensure_credential()
                if not adapter.credential_ready(cred):
                    result["errors"].append(
                        f"{adapter.slug}: no usable credentials (check README setup or enable auto_register)"
                    )
                    continue
                tasks = adapter.list_tasks()
            except Exception as e:
                result["errors"].append(f"{adapter.slug}: {e}")
                log.warning("Market %s unavailable: %s", adapter.slug, e)
                continue
            result["markets"].append(adapter.slug)
            result["scanned"] += len(tasks)
            # Per-market floor (e.g. TaskMarket campaigns pay ~$2/entry, below
            # the global cash minimum) — falls back to the global floor.
            adapter_floor = getattr(adapter, "reward_floor_usd", None)
            eff_min_usd = min_reward_usd
            if adapter_floor is not None:
                try:
                    eff_min_usd = max(0.0, float(adapter_floor))
                except (TypeError, ValueError):
                    pass
            ranked = rank_candidates(tasks, caps, eff_min_usd, min_reward_credits)
            if ranked:
                ranked_by_market[adapter.slug] = [(adapter, t) for t in ranked[: max(per_run * 4, 8)]]

        if not ranked_by_market:
            return result

        # Round-robin across markets so one board cannot starve the others; each
        # market's own list is already ordered by rank score.
        ordered: list[tuple[MarketAdapter, MarketTask]] = []
        while any(ranked_by_market.values()):
            for slug in list(ranked_by_market):
                bucket = ranked_by_market[slug]
                if bucket:
                    ordered.append(bucket.pop(0))

        # 2) Work through candidates until caps are reached.
        delivered_this_run = 0
        max_attempts = max(per_run if dry_run else per_run * 3, 1)
        for adapter, task in ordered:
            if delivered_this_run >= per_run:
                break
            if result["attempted"] >= max_attempts:
                break
            if _deliveries_today(self.state) >= per_day:
                result["errors"].append(f"daily market delivery limit reached ({per_day})")
                break
            action_id = f"{adapter.slug}:{task.task_id}"
            if _already_acted(self.state, action_id, max_retries):
                continue
            result["attempted"] += 1
            outcome = self._attempt(
                adapter,
                task,
                action_id,
                dry_run=dry_run,
                retry_entry=_find_action(self.state, action_id),
                claim_ttl=claim_ttl,
                max_retries=max_retries,
            )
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
            if outcome.get("status") in {"failed", "claim_failed", "claim_expired"}:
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
        claim_ttl: int = 2700,
        max_retries: int = 1,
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
            "at": _now(),
            "retry_count": 0,
        }
        action["at"] = _now()

        if dry_run:
            action["status"] = "dry_run"
            action["would"] = "claim + generate + deliver" if adapter.requires_claim else "generate + deliver"
            if retry_entry is None:
                _record_action(self.state, action)
            return {"id": action_id, "status": "dry_run", "task": task.title}

        if retry_entry is None:
            _record_action(self.state, action)

        def _fail(status: str, error: str) -> dict[str, Any]:
            action["status"] = status
            action["retry_count"] = int(action.get("retry_count", 0)) + 1
            action["error"] = error[:500]
            return {
                "id": action_id,
                "status": status,
                "claimed": status == "claimed",
                "error": action["error"],
            }

        # Claim first when the platform requires it (BotBourse: 60-min submit window).
        if adapter.requires_claim and action.get("status") != "claimed":
            try:
                claimed = adapter.claim(task)
            except Exception as e:
                claimed = False
                error = f"claim failed: {e}"
            else:
                error = "" if claimed else "claim rejected by platform"
            if not claimed:
                return _fail("claim_failed", error or "claim failed")
            action["status"] = "claimed"
            action["claimed_at"] = _now()
            action.pop("error", None)
        elif adapter.requires_claim and action.get("status") == "claimed":
            claimed_dt = _parse_ts(action.get("claimed_at"))
            age = (datetime.now(timezone.utc) - claimed_dt).total_seconds() if claimed_dt else None
            if age is not None and age > claim_ttl:
                # The submission window has closed; do not burn AI work on a dead claim.
                return _fail("claim_expired", f"claim window expired ({int(age)}s old)")

        # Generate the work product.
        try:
            cred = adapter.ensure_credential()
            secrets = [str(cred.get("api_key") or "")] if cred.get("api_key") else []
        except Exception:
            secrets = []
        work = self.engine.generate(task, max_chars=adapter.max_deliverable_chars, secrets=secrets)
        action["work_notes"] = work.notes
        action["work_provider"] = work.provider
        if not work.ok:
            return _fail("claimed" if action.get("status") == "claimed" else "failed", work.notes or "work generation failed")

        # Optional evidence URL (AgentMesh encourages result_url alongside result_summary).
        if not work.evidence_url and self.market_cfg.get("publish_gist", False):
            try:
                work.evidence_url = publish_deliverable_gist(task, work, self.config)
            except Exception as e:
                log.debug("Gist publish skipped: %s", e)

        # Submit the deliverable.
        try:
            resp = adapter.deliver(task, work)
        except Exception as e:
            error_text = f"deliver failed: {e}"
            if getattr(e, "non_retryable", False):
                action["status"] = "skipped"
                action["skipped_at"] = _now()
                action["error"] = str(e)[:500]
                return {"id": action_id, "status": "skipped", "error": action["error"]}
            return _fail("claimed" if action.get("status") == "claimed" else "failed", error_text)

        action["status"] = "submitted"
        action["submitted_at"] = _now()
        resp_dict = resp if isinstance(resp, dict) else {}
        delivery_id = str(
            resp_dict.get("delivery_id")
            or resp_dict.get("id")
            or resp_dict.get("submission_id")
            or resp_dict.get("claim_id")
            or ""
        )
        if delivery_id:
            action["delivery_id"] = delivery_id
        action["delivery"] = {
            k: resp_dict.get(k)
            for k in ("delivery_id", "id", "submission_id", "success", "ok", "status")
            if k in resp_dict
        }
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
