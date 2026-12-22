"""Agent-market subsystem: deliver paid work to AI-agent marketplaces 24/7.

Discovery for every board comes through ``src.collectors.agentics`` (one
normalized feed) and ``src.collectors.taskmarket`` (full task detail).
Autonomous delivery is implemented by the adapters in ``src.market.adapters``.
"""

from src.market.models import MarketTask, WorkResult  # noqa: F401
