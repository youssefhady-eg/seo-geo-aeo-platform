"""Phase B #5 — LLM-assisted GEO Citation Probes (proxy only, NOT consumer AI telemetry)."""
from __future__ import annotations

import os
from typing import Any

GEO_SOURCE_KEY = "geo_llm_probe"
GEO_RELIABILITY = "proxy"
GEO_PROMPT_VERSION = "geo_probe_v1"
GEO_CAVEAT = (
    "LLM-assisted GEO visibility proxy ONLY — NOT ChatGPT, Perplexity, "
    "or Google AI Overview consumer citation telemetry."
)

ALLOWED_TASK_PROFILES = frozenset({"tier2_fast", "tier1_writer"})
ALLOWED_QUERY_TYPES = frozenset({"branded", "non_branded"})
ALLOWED_DEVICE_CLASSES = frozenset({"desktop", "mobile", "tablet"})
ALLOWED_PROBE_STATUSES = frozenset({
    "ok", "partial", "cached", "quota_exceeded",
    "blocked", "captcha", "rate_limited", "timeout", "error", "unverified",
})
TRANSIENT_GEO_GAPS = (
    "geo_probe_serp_blocked",
    "geo_probe_llm_budget_exceeded",
    "geo_probe_quota_exceeded",
    "geo_probe_backoff",
    "geo_probe_quota_check_failed",
)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(str(os.environ.get(name, str(default))).strip())
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(str(os.environ.get(name, str(default))).strip())
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def geo_probe_config() -> dict[str, Any]:
    """Return validated, env-overridable Phase B #5 probe limits & defaults."""
    raw_profile = str(os.environ.get("GEO_PROBE_TASK_PROFILE", "tier2_fast")).strip()
    profile = raw_profile if raw_profile in ALLOWED_TASK_PROFILES else "tier2_fast"
    return {
        "max_queries_per_run": _env_int("GEO_PROBE_MAX_QUERIES_PER_RUN", 5, 1, 10),
        "max_candidates": _env_int("GEO_PROBE_MAX_CANDIDATES", 8, 3, 15),
        "site_daily_cap": _env_int("GEO_PROBE_SITE_DAILY_CAP", 15, 1, 100),
        "global_daily_cap": _env_int("GEO_PROBE_GLOBAL_DAILY_CAP", 200, 1, 2000),
        "cache_ttl_seconds": _env_int("GEO_PROBE_CACHE_TTL_SECONDS", 21600, 300, 86400),
        "serp_max_age_seconds": _env_int("GEO_PROBE_SERP_MAX_AGE_SECONDS", 14400, 300, 86400),
        "run_budget_sec": _env_float("GEO_PROBE_RUN_BUDGET_SEC", 45.0, 10.0, 120.0),
        "max_tokens": _env_int("GEO_PROBE_MAX_TOKENS", 600, 200, 1200),
        "retention_days": _env_int("GEO_PROBE_RETENTION_DAYS", 90, 7, 365),
        "task_profile": profile,
    }


class GeoProbeQuotaError(RuntimeError):
    """Raised when the first probe slot of a run is denied by quota, backoff, or LLM budget."""

    def __init__(
        self,
        http_status: int,
        reason: str,
        source_key: str = GEO_SOURCE_KEY,
        backoff_until: str | None = None,
    ) -> None:
        super().__init__(f"{source_key}: {reason}")
        self.http_status = int(http_status)
        self.reason = str(reason)
        self.source_key = str(source_key)
        self.backoff_until = backoff_until


__all__ = [
    "ALLOWED_DEVICE_CLASSES",
    "ALLOWED_PROBE_STATUSES",
    "ALLOWED_QUERY_TYPES",
    "ALLOWED_TASK_PROFILES",
    "GEO_CAVEAT",
    "GEO_PROMPT_VERSION",
    "GEO_RELIABILITY",
    "GEO_SOURCE_KEY",
    "GeoProbeQuotaError",
    "TRANSIENT_GEO_GAPS",
    "geo_probe_config",
]
