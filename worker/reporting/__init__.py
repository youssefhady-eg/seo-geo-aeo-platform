"""Phase B #6 unified read-only reporting layer (zero LLM calls, zero secret reads)."""
from __future__ import annotations

import os
from typing import Any

REPORT_VERSION = "report_v1"
TREND_WINDOW_DAYS = 28
SECTION_ORDER: tuple[str, ...] = (
    "site_brain",
    "audits",
    "cwv",
    "backlinks",
    "visibility",
    "rendering_accessibility",
    "rum",
    "geo_probes",
)

ALLOWED_SNAPSHOT_KINDS = frozenset({"daily", "weekly", "manual"})
ALLOWED_LANGUAGES = frozenset({"en", "ar"})

# Exact 27 verified trend metrics (authoritative or proxy ONLY; never unverified).
VERIFIED_METRIC_CATALOG: dict[str, dict[str, str]] = {
    "health.unified_score": {"source_key": "raw_html_probe", "reliability_label": "authoritative", "direction": "higher"},
    "audits.aeo_score": {"source_key": "raw_html_probe", "reliability_label": "authoritative", "direction": "higher"},
    "audits.p0_count": {"source_key": "raw_html_probe", "reliability_label": "authoritative", "direction": "lower"},
    "audits.p1_count": {"source_key": "raw_html_probe", "reliability_label": "authoritative", "direction": "lower"},
    "audits.p2_count": {"source_key": "raw_html_probe", "reliability_label": "authoritative", "direction": "lower"},
    "audits.cro_overall_score": {"source_key": "crawl4ai_render", "reliability_label": "proxy", "direction": "higher"},
    "cwv.lab_lcp_ms": {"source_key": "psi_lighthouse", "reliability_label": "authoritative", "direction": "lower"},
    "cwv.lab_cls": {"source_key": "psi_lighthouse", "reliability_label": "authoritative", "direction": "lower"},
    "cwv.lab_perf": {"source_key": "psi_lighthouse", "reliability_label": "authoritative", "direction": "higher"},
    "cwv.crux_lcp_ms": {"source_key": "crux_field", "reliability_label": "authoritative", "direction": "lower"},
    "cwv.crux_inp_ms": {"source_key": "crux_field", "reliability_label": "authoritative", "direction": "lower"},
    "cwv.crux_cls": {"source_key": "crux_field", "reliability_label": "authoritative", "direction": "lower"},
    "backlinks.boostrank_authority": {"source_key": "first_party_backlinks", "reliability_label": "proxy", "direction": "higher"},
    "backlinks.referring_domains": {"source_key": "first_party_backlinks", "reliability_label": "proxy", "direction": "higher"},
    "backlinks.active_backlinks": {"source_key": "first_party_backlinks", "reliability_label": "proxy", "direction": "higher"},
    "backlinks.lost_backlinks": {"source_key": "first_party_backlinks", "reliability_label": "proxy", "direction": "lower"},
    "visibility.gsc_clicks": {"source_key": "gsc_query_analytics", "reliability_label": "authoritative", "direction": "higher"},
    "visibility.gsc_impressions": {"source_key": "gsc_query_analytics", "reliability_label": "authoritative", "direction": "higher"},
    "visibility.gsc_weighted_position": {"source_key": "gsc_query_analytics", "reliability_label": "authoritative", "direction": "lower"},
    "visibility.searxng_visibility_pct": {"source_key": "searxng_visibility", "reliability_label": "proxy", "direction": "higher"},
    "a11y.critical_total": {"source_key": "axe_accessibility", "reliability_label": "proxy", "direction": "lower"},
    "a11y.serious_total": {"source_key": "axe_accessibility", "reliability_label": "proxy", "direction": "lower"},
    "rum.lcp_p75": {"source_key": "first_party_rum", "reliability_label": "authoritative", "direction": "lower"},
    "rum.inp_p75": {"source_key": "first_party_rum", "reliability_label": "authoritative", "direction": "lower"},
    "rum.cls_p75": {"source_key": "first_party_rum", "reliability_label": "authoritative", "direction": "lower"},
    "geo.non_branded_mention_rate_pct": {"source_key": "geo_llm_probe", "reliability_label": "proxy", "direction": "higher"},
    "geo.non_branded_citation_rate_pct": {"source_key": "geo_llm_probe", "reliability_label": "proxy", "direction": "higher"},
}

# Only operational metrics allow alert_rules.allow_unverified = TRUE (never stored as trend points).
OPS_ALERT_METRICS: frozenset[str] = frozenset({
    "ops.open_gaps_critical",
    "ops.source_blocked_24h",
    "ops.source_quota_exceeded_24h",
})

ALL_ALERT_METRICS: frozenset[str] = frozenset(VERIFIED_METRIC_CATALOG.keys()) | OPS_ALERT_METRICS


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def reporting_config() -> dict[str, Any]:
    return {
        "snapshot_retention_days": _env_int("REPORT_SNAPSHOT_RETENTION_DAYS", 365, 7, 730),
        "trend_retention_days": _env_int("REPORT_TREND_RETENTION_DAYS", 365, 7, 730),
        "max_payload_bytes": _env_int("REPORT_MAX_PAYLOAD_BYTES", 262144, 16384, 1048576),
    }


__all__ = [
    "ALL_ALERT_METRICS",
    "ALLOWED_LANGUAGES",
    "ALLOWED_SNAPSHOT_KINDS",
    "OPS_ALERT_METRICS",
    "REPORT_VERSION",
    "SECTION_ORDER",
    "TREND_WINDOW_DAYS",
    "VERIFIED_METRIC_CATALOG",
    "reporting_config",
]
