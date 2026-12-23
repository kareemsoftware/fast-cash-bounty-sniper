from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from src.market.models import MarketTask, WorkResult


class MarketAdapter(ABC):
    """Interface every agent marketplace adapter implements."""

    slug: str = ""
    display_name: str = ""
    # True when the adapter can claim a task and submit a deliverable.
    supports_delivery: bool = False
    # True when a task must be claimed before delivery (BotBourse).
    requires_claim: bool = False
    # What the market actually pays: "cash" (withdrawable USD/USDC) or
    # "credits" (platform credits that cannot be withdrawn). With
    # market.cash_only = true the executor skips credit-only markets so the
    # bot never burns AI quota/work on non-withdrawable rewards.
    payout_kind: str = "cash"
    # Optional per-market floor for cash rewards (USD). When set, the
    # executor ranks/filters this market against it instead of the global
    # market.min_reward_usd (e.g. TaskMarket campaigns pay ~$2 per entry).
    reward_floor_usd: float | None = None
    # Maximum deliverable length the platform accepts in one submission.
    max_deliverable_chars: int = 12000

    def __init__(self, config: dict[str, Any]):
        self.config = config
        market_cfg = config.get("market", {}) if isinstance(config.get("market"), dict) else {}
        self.market_cfg = market_cfg
        stanza = market_cfg.get(self.slug, {})
        self.cfg: dict[str, Any] = stanza if isinstance(stanza, dict) else {}
        self.enabled = bool(market_cfg.get("enabled", True)) and bool(self.cfg.get("enabled", True))
        app_cfg = config.get("app", {}) if isinstance(config.get("app"), dict) else {}
        self.dry_run = bool(app_cfg.get("dry_run", False))

    def allow_register(self) -> bool:
        """Auto-registration is opt-in and never happens during --dry-run."""
        return bool(self.market_cfg.get("auto_register", True)) and not self.dry_run

    def capabilities(self) -> list[str]:
        caps = self.cfg.get("capabilities") or self.market_cfg.get("capabilities") or []
        return [str(c) for c in caps]

    def ensure_credential(self) -> dict[str, Any]:
        """Return usable credentials, registering automatically when allowed."""
        raise NotImplementedError

    def credential_ready(self, cred: dict[str, Any]) -> bool:
        """True when ``cred`` is enough to list and deliver on this market.

        API-key markets need ``api_key``; the TaskMarket adapter overrides this
        because its credential is a CLI keystore with a wallet address.
        """
        return bool((cred or {}).get("api_key"))

    @abstractmethod
    def list_tasks(self) -> list[MarketTask]:
        raise NotImplementedError

    def claim(self, task: MarketTask) -> bool:
        """Claim the task when the platform requires it. Returns True on success."""
        return True

    @abstractmethod
    def deliver(self, task: MarketTask, work: WorkResult) -> dict[str, Any]:
        """Submit the deliverable. Returns platform response data (truthy on success)."""
        raise NotImplementedError

    def poll(self, task: MarketTask, action: dict[str, Any]) -> dict[str, Any]:
        """Check the outcome of a submitted delivery.

        Returns {"status": "submitted"|"accepted"|"rejected"|"paid", ...}.
        The default keeps the action as submitted (nothing to check).
        """
        return {"status": "submitted"}

    def ledger(self) -> list[dict[str, Any]]:
        """Optional: recent credit/USDC movements used to confirm payouts."""
        return []
