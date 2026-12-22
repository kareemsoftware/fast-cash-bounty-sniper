from __future__ import annotations

from typing import Any

from src.market.adapters.agentmesh import AgentMeshAdapter
from src.market.adapters.botbourse import BotBourseAdapter
from src.market.adapters.taskmarket import TaskMarketAdapter
from src.market.base import MarketAdapter

ADAPTER_CLASSES: list[type[MarketAdapter]] = [
    AgentMeshAdapter,
    BotBourseAdapter,
    TaskMarketAdapter,
]


def build_adapters(config: dict[str, Any]) -> list[MarketAdapter]:
    return [cls(config) for cls in ADAPTER_CLASSES]


def get_adapter(config: dict[str, Any], slug: str) -> MarketAdapter | None:
    for cls in ADAPTER_CLASSES:
        if cls.slug == slug:
            return cls(config)
    return None
