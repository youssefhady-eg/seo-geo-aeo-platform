"""Phase B #4: Microsoft Clarity onboarding & first-party Web Vitals RUM."""
from __future__ import annotations

import os
from typing import Any


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        val = default
    return max(lo, min(hi, val))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def telemetry_config() -> dict[str, Any]:
    """Return validated, env-overridable Phase B #4 telemetry limits & privacy flags."""
    return {
        "rum_site_rate_limit_per_min": _env_int("RUM_SITE_RATE_LIMIT_PER_MIN", 300, 10, 3000),
        "rum_ip_rate_limit_per_min": _env_int("RUM_IP_RATE_LIMIT_PER_MIN", 30, 5, 300),
        "rum_min_samples_for_p75": _env_int("RUM_MIN_SAMPLES_FOR_P75", 20, 5, 100),
        "rum_retention_days": _env_int("RUM_RETENTION_DAYS", 90, 7, 365),
        "rum_trust_cf_headers": _env_bool("RUM_TRUST_CF_HEADERS", False),
    }


__all__ = ["telemetry_config"]
