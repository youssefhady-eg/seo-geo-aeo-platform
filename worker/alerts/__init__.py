"""Phase B #6 deterministic rule-based alert engine (zero LLM calls, zero Telegram sends)."""
from __future__ import annotations

import os
from typing import Any

ALLOWED_COMPARATORS: frozenset[str] = frozenset({
    "gt", "gte", "lt", "lte", "delta_gt", "delta_lt", "pct_drop_gt", "pct_rise_gt", "count_gte",
})
DELTA_COMPARATORS: frozenset[str] = frozenset({
    "delta_gt", "delta_lt", "pct_drop_gt", "pct_rise_gt",
})
OPS_ALLOWED_COMPARATORS: frozenset[str] = frozenset({
    "gt", "gte", "lt", "lte", "count_gte",
})
ALLOWED_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "critical"})
ALLOWED_SCOPES: frozenset[str] = frozenset({"site", "tenant"})
ALLOWED_EVENT_STATUSES: frozenset[str] = frozenset({"open", "acknowledged", "resolved", "snoozed"})
ALLOWED_DELIVERY_STATUSES: frozenset[str] = frozenset({
    "pending_approval",
    "approved",
    "sent",
    "suppressed_cooldown",
    "suppressed_quiet_hours",
    "suppressed_rate_limit",
    "suppressed_opt_out",
    "dry_run",
    "failed",
})
SEVERITY_RANK: dict[str, int] = {"info": 1, "warning": 2, "critical": 3}

# Exact 8 opt-in default templates (§6.2). All default to notify_telegram=False.
DEFAULT_RULE_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "rule_code": "cwv_lab_lcp_poor",
        "name": "CWV Lab LCP Poor (> 4000ms)",
        "metric_key": "cwv.lab_lcp_ms",
        "comparator": "gt",
        "threshold": 4000.0,
        "window_days": 7,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "cwv_crux_lcp_poor",
        "name": "CWV Field CrUX LCP Poor (> 4000ms)",
        "metric_key": "cwv.crux_lcp_ms",
        "comparator": "gt",
        "threshold": 4000.0,
        "window_days": 28,
        "severity": "critical",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "rum_lcp_p75_regression",
        "name": "RUM First-Party LCP p75 Poor (> 4000ms)",
        "metric_key": "rum.lcp_p75",
        "comparator": "gt",
        "threshold": 4000.0,
        "window_days": 7,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "gsc_rank_drop",
        "name": "GSC Weighted Position Drop (> +2.0)",
        "metric_key": "visibility.gsc_weighted_position",
        "comparator": "delta_gt",
        "threshold": 2.0,
        "window_days": 14,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "backlinks_active_drop",
        "name": "Active Backlinks Drop (> 20%)",
        "metric_key": "backlinks.active_backlinks",
        "comparator": "pct_drop_gt",
        "threshold": 20.0,
        "window_days": 14,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "aeo_score_regression",
        "name": "Raw-HTML AEO Score Drop (< -10)",
        "metric_key": "audits.aeo_score",
        "comparator": "delta_lt",
        "threshold": -10.0,
        "window_days": 7,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "geo_visibility_drop",
        "name": "GEO Non-Branded Mention Rate Drop (< -15%)",
        "metric_key": "geo.non_branded_mention_rate_pct",
        "comparator": "delta_lt",
        "threshold": -15.0,
        "window_days": 14,
        "severity": "info",
        "cooldown_minutes": 1440,
        "allow_unverified": False,
        "enabled": True,
        "notify_telegram": False,
    },
    {
        "rule_code": "source_blocked_spike",
        "name": "Source Blocked / CAPTCHA Spike (>= 3 / 24h)",
        "metric_key": "ops.source_blocked_24h",
        "comparator": "count_gte",
        "threshold": 3.0,
        "window_days": 1,
        "severity": "warning",
        "cooldown_minutes": 1440,
        "allow_unverified": True,
        "enabled": True,
        "notify_telegram": False,
    },
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def alerts_config() -> dict[str, Any]:
    return {
        "telegram_live_send_enabled": _env_bool("ALERT_TELEGRAM_LIVE_SEND_ENABLED", False),
        "telegram_global_daily_cap": _env_int("ALERT_TELEGRAM_GLOBAL_DAILY_CAP", 50, 1, 5000),
        "default_cooldown_minutes": _env_int("ALERT_DEFAULT_COOLDOWN_MINUTES", 1440, 15, 43200),
        "default_quiet_start_utc": _env_int("ALERT_DEFAULT_QUIET_START_UTC", 22, 0, 23),
        "default_quiet_end_utc": _env_int("ALERT_DEFAULT_QUIET_END_UTC", 7, 0, 23),
        "event_retention_days": _env_int("ALERT_EVENT_RETENTION_DAYS", 180, 7, 730),
        "delivery_retention_days": _env_int("ALERT_DELIVERY_RETENTION_DAYS", 90, 7, 730),
    }


__all__ = [
    "ALLOWED_COMPARATORS",
    "ALLOWED_DELIVERY_STATUSES",
    "ALLOWED_EVENT_STATUSES",
    "ALLOWED_SCOPES",
    "ALLOWED_SEVERITIES",
    "DEFAULT_RULE_TEMPLATES",
    "DELTA_COMPARATORS",
    "OPS_ALLOWED_COMPARATORS",
    "SEVERITY_RANK",
    "alerts_config",
]
