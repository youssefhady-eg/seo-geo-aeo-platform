"""Phase B #2 — Focused first-party backlink index package."""
from __future__ import annotations

import os
from typing import Any

AUTHORITY_LABEL = "Boost&Rank Authority (first-party vertical graph)"
AUTHORITY_SHORT_LABEL = "Boost&Rank Authority"
RELIABILITY_LABEL = "proxy"
BOT_USER_AGENT = (
    os.environ.get("BACKLINK_BOT_USER_AGENT", "SEOBacklinkBot/1.0").strip()
    or "SEOBacklinkBot/1.0"
)


def _env_int(name: str, default: int, *, min_val: int = 1, max_val: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < min_val:
        return default
    if max_val is not None and val > max_val:
        return max_val
    return val


def _env_float(name: str, default: float, *, min_val: float = 0.0, max_val: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < min_val:
        return default
    if max_val is not None and val > max_val:
        return max_val
    return val


def backlink_config() -> dict[str, Any]:
    return {
        "data_dir": (os.environ.get("BACKLINK_DATA_DIR") or "/data/backlinks").strip() or "/data/backlinks",
        "host_delay_sec": _env_float("BACKLINK_HOST_DELAY_SEC", 2.0, min_val=0.0, max_val=30.0),
        "host_daily_cap": _env_int("BACKLINK_HOST_DAILY_CAP", 20, min_val=1, max_val=500),
        "site_run_cap": _env_int("BACKLINK_SITE_RUN_CAP", 100, min_val=1, max_val=500),
        "max_depth": _env_int("BACKLINK_MAX_DEPTH", 2, min_val=0, max_val=3),
        "js_render_cap": _env_int("BACKLINK_JS_RENDER_CAP", 10, min_val=0, max_val=50),
        "verify_batch_limit": _env_int("BACKLINK_VERIFY_BATCH_LIMIT", 50, min_val=1, max_val=100),
        "run_budget_sec": _env_float("BACKLINK_RUN_BUDGET_SEC", 45.0, min_val=1.0, max_val=120.0),
        "cc_max_referring_hosts": _env_int("CC_MAX_REFERRING_HOSTS_PER_SITE", 5000, min_val=1),
        "cc_max_subgraph_edges": _env_int("CC_MAX_SUBGRAPH_EDGES", 100_000, min_val=1),
    }


__all__ = [
    "AUTHORITY_LABEL",
    "AUTHORITY_SHORT_LABEL",
    "BOT_USER_AGENT",
    "RELIABILITY_LABEL",
    "backlink_config",
]
