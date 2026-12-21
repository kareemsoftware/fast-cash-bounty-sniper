from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.core.models import utc_now_iso


DEFAULT_STATE: dict[str, Any] = {
    "version": 1,
    "created_at": None,
    "updated_at": None,
    "last_run_at": None,
    "seen": {},  # id -> {first_seen_at, last_seen_at, status, score, url}
    "notified": {},  # id -> {notified_at, score}
    "runs": [],  # recent run summaries (bounded)
    "auto_actions": [],  # autonomous claims/PRs log
}


@dataclass
class StateStore:
    path: Path
    data: dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_STATE)))

    @classmethod
    def load(cls, path: str | Path) -> "StateStore":
        p = Path(path)
        if not p.exists():
            store = cls(path=p)
            store.data["created_at"] = utc_now_iso()
            return store
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("state is not a JSON object")
        except Exception:
            # Corrupt state should not crash the bot; start fresh but keep backup.
            backup = p.with_suffix(".corrupt.json")
            try:
                backup.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
            except Exception:
                pass
            raw = json.loads(json.dumps(DEFAULT_STATE))
            raw["created_at"] = utc_now_iso()
            raw["recovered_from_corrupt"] = True
        merged = json.loads(json.dumps(DEFAULT_STATE))
        merged.update({k: v for k, v in raw.items() if k in DEFAULT_STATE or k in {"recovered_from_corrupt"}})
        # preserve unknown-but-safe keys
        for k, v in raw.items():
            if k not in merged:
                merged[k] = v
        return cls(path=p, data=merged)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["updated_at"] = utc_now_iso()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def is_seen(self, opportunity_id: str) -> bool:
        return opportunity_id in self.data.get("seen", {})

    def is_notified(self, opportunity_id: str) -> bool:
        return opportunity_id in self.data.get("notified", {})

    def mark_seen(self, opportunity: dict[str, Any]) -> bool:
        """Return True if newly seen."""
        seen = self.data.setdefault("seen", {})
        oid = opportunity["id"]
        now = utc_now_iso()
        if oid in seen:
            seen[oid]["last_seen_at"] = now
            seen[oid]["score"] = opportunity.get("score", seen[oid].get("score"))
            seen[oid]["status"] = opportunity.get("status", seen[oid].get("status"))
            return False
        seen[oid] = {
            "first_seen_at": now,
            "last_seen_at": now,
            "status": opportunity.get("status", "new"),
            "score": opportunity.get("score"),
            "url": opportunity.get("url"),
            "title": opportunity.get("title"),
            "source": opportunity.get("source"),
        }
        return True

    def mark_notified(self, opportunity: dict[str, Any]) -> None:
        notified = self.data.setdefault("notified", {})
        notified[opportunity["id"]] = {
            "notified_at": utc_now_iso(),
            "score": opportunity.get("score"),
            "url": opportunity.get("url"),
        }

    def record_run(self, summary: dict[str, Any], max_runs: int = 100) -> None:
        runs = self.data.setdefault("runs", [])
        runs.append(summary)
        if len(runs) > max_runs:
            del runs[: len(runs) - max_runs]
        self.data["last_run_at"] = summary.get("finished_at")

    def prune_seen(self, max_items: int = 5000) -> None:
        seen = self.data.get("seen", {})
        if len(seen) <= max_items:
            return
        # Keep most recently seen items.
        items = sorted(seen.items(), key=lambda kv: kv[1].get("last_seen_at", ""), reverse=True)
        self.data["seen"] = dict(items[:max_items])
