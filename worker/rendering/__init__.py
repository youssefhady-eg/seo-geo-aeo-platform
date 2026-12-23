"""Phase B #4: JS rendering scale queue, lazy-load runner & automated axe-core accessibility."""
from __future__ import annotations

import hashlib
import os
from typing import Any


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def rendering_config() -> dict[str, Any]:
    """Return validated, env-overridable Phase B #4 rendering & accessibility limits."""
    return {
        "max_concurrency": _env_int("RENDER_MAX_CONCURRENCY", 2, 1, 2),
        "batch_limit": _env_int("RENDER_BATCH_LIMIT", 10, 1, 25),
        "max_depth": _env_int("RENDER_MAX_DEPTH", 2, 0, 2),
        "max_discovered_per_run": _env_int("RENDER_MAX_DISCOVERED_PER_RUN", 50, 0, 200),
        "seed_max_urls": _env_int("RENDER_SEED_MAX_URLS", 200, 10, 500),
        "host_delay_sec": _env_float("RENDER_HOST_DELAY_SEC", 1.0, 0.2, 10.0),
        "site_daily_cap": _env_int("RENDER_SITE_DAILY_CAP", 50, 1, 500),
        "global_daily_cap": _env_int("RENDER_GLOBAL_DAILY_CAP", 500, 1, 5000),
        "run_budget_sec": _env_float("RENDER_RUN_BUDGET_SEC", 45.0, 10.0, 120.0),
        "axe_site_daily_cap": _env_int("AXE_SITE_DAILY_CAP", 20, 1, 200),
        "axe_global_daily_cap": _env_int("AXE_GLOBAL_DAILY_CAP", 200, 1, 2000),
    }


def compute_url_hash(url: str) -> str:
    """Return lowercase SHA-256 hex digest of a canonicalized URL."""
    return hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()


class RenderingQuotaError(RuntimeError):
    """Raised when a Crawl4AI render or axe-core quota/backoff gate denies execution."""

    def __init__(
        self,
        http_status: int,
        reason: str,
        source_key: str,
        backoff_until: str | None = None,
    ) -> None:
        super().__init__(f"{source_key}: {reason}")
        self.http_status = int(http_status)
        self.reason = str(reason)
        self.source_key = str(source_key)
        self.backoff_until = backoff_until


__all__ = [
    "RenderingQuotaError",
    "compute_url_hash",
    "rendering_config",
]
