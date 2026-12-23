"""Batch 7 cross-signal correlation layer.

Rules implemented here (read-only over seo_brain + append-only snapshot writes):
  Rule 1  unified site health score (crawl/AEO, speed/CWV, schema, GEO discovery)
  Rule 2  GEO discovery <-> readiness join (v_site_geo_readiness)
  Rule 3/4  GSC / GA4 (and Bing) readiness stubs -> skipped/unverified when OAuth or rows absent
  Rule 5  keyword -> existing page mapping (refresh vs new_page) via search_text_norm trigram index
  Split-state: /audit snapshots are appended to site_audit_snapshots; technical_seo_plans untouched.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from worker import store
from worker.search_connectors import allow_global_google_fallback, resolve_google_credentials
from worker.urls import normalize_domain

WEIGHTS: dict[str, int] = {"crawl_aeo": 25, "speed_cwv": 30, "schema": 20, "geo_discovery": 25}
SCHEMA_KEY_TYPES: tuple[str, ...] = (
    "organization", "website", "localbusiness", "product", "faqpage", "article", "softwareapplication",
)
SNAPSHOT_SOURCES = ("live_openaeo", "live_aeo", "weekly_plan")
_GOOGLE_SITE_KEYS = ("google_client_id", "google_client_secret", "google_refresh_token")

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    return obj


def _load_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _str_list(value: Any) -> list[str]:
    value = _load_json(value, [])
    if not isinstance(value, list):
        return []
    return [str(x).strip() for x in value if str(x or "").strip()]


def _is_set(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.upper().startswith("CHANGE_ME")


def _grade(score: float | None) -> str:
    if score is None:
        return "unverified"
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


# ---------------------------------------------------------------------------
# Rule 1 — pure scoring
# ---------------------------------------------------------------------------

def score_health(signals: dict[str, Any]) -> dict[str, Any]:
    """Pure scoring helper. `signals` uses v_site_health_signals column names."""
    s = signals or {}
    evidence = _load_json(s.get("plan_evidence"), {})
    if not isinstance(evidence, dict):
        evidence = {}
    p0 = int(s.get("p0_count") or 0)
    p1 = int(s.get("p1_count") or 0)
    p2 = int(s.get("p2_count") or 0)
    aeo_failed = bool(s.get("aeo_probe_failed"))
    blockers: list[str] = []

    plan_at = _dt(s.get("plan_created_at"))
    weekly_at = _dt(s.get("weekly_audited_at"))
    live_at_candidates = [_dt(s.get("live_openaeo_at")), _dt(s.get("live_aeo_at"))]
    live_at_candidates = [d for d in live_at_candidates if d is not None]
    live_audit_at = max(live_at_candidates) if live_at_candidates else None

    # ---- crawl_aeo (weight 25) ----
    crawl: float | None = None
    crawl_source = "unverified"
    weekly_score = _num(s.get("weekly_aeo_score"))
    if aeo_failed:
        weekly_score = None
    live_scores: list[tuple[datetime, float]] = []
    for at_key, sum_key in (("live_openaeo_at", "live_openaeo_summary"), ("live_aeo_at", "live_aeo_summary")):
        at = _dt(s.get(at_key))
        summary = _load_json(s.get(sum_key), {})
        if not at or not isinstance(summary, dict):
            continue
        val = _num(summary.get("aeo_score"))
        if val is None:
            val = _num(summary.get("aeo_surface_score"))
        if val is not None:
            live_scores.append((at, val))
    live_scores.sort(key=lambda x: x[0], reverse=True)
    fresher_live = [
        (at, val) for at, val in live_scores
        if weekly_at is None or weekly_score is None or at > weekly_at
    ]
    if fresher_live:
        crawl = max(0.0, min(100.0, fresher_live[0][1]))
        crawl_source = "live_snapshot"
    elif weekly_score is not None:
        crawl = max(0.0, min(100.0, weekly_score))
        crawl_source = "weekly_audit_reports"
    else:
        crawl_source = "unverified"
        if aeo_failed:
            blockers.append("aeo_probe_unverified: AEO probe failed (aeo_probe_failed) and no valid live snapshot")

    # ---- speed_cwv (weight 30) ----
    speed: float | None = None
    psi_status = str(evidence.get("psi_status") or "").strip().lower()
    if evidence and (not psi_status or psi_status == "ok"):
        deductions = 0.0
        lab_lcp = _num(evidence.get("lab_lcp_ms"))
        crux_lcp = _num(evidence.get("crux_lcp_ms"))
        lcp_sources = [(v, src) for v, src in ((lab_lcp, "lab"), (crux_lcp, "CrUX")) if v is not None]
        if lcp_sources:
            worst_lcp = max(v for v, _ in lcp_sources)
            if worst_lcp > 4000:
                deductions += 45
                for v, src in lcp_sources:
                    if v > 4000:
                        blockers.append(f"LCP {_fmt_num(v)} ms > 4000 ms ({src}, Poor)")
                    elif v >= 2500:
                        blockers.append(f"LCP {_fmt_num(v)} ms (Needs Improvement 2500-4000 ms, {src})")
            elif worst_lcp >= 2500:
                deductions += 20
                for v, src in lcp_sources:
                    if v >= 2500:
                        blockers.append(f"LCP {_fmt_num(v)} ms (Needs Improvement 2500-4000 ms, {src})")
        crux_inp_status = str(evidence.get("crux_inp_status") or "").lower()
        crux_inp = None if crux_inp_status == "crux_no_data" else _num(evidence.get("crux_inp_ms"))
        if crux_inp is not None:
            if crux_inp > 500:
                deductions += 35
                blockers.append(f"INP {_fmt_num(crux_inp)} ms > 500 ms (CrUX, Poor)")
            elif crux_inp >= 200:
                deductions += 15
                blockers.append(f"INP {_fmt_num(crux_inp)} ms (CrUX, Needs Improvement)")
        lab_cls = _num(evidence.get("lab_cls"))
        crux_cls = _num(evidence.get("crux_cls"))
        cls_sources = [(v, src) for v, src in ((lab_cls, "lab"), (crux_cls, "CrUX")) if v is not None]
        if cls_sources:
            worst_cls = max(v for v, _ in cls_sources)
            if worst_cls > 0.25:
                deductions += 20
                for v, src in cls_sources:
                    if v > 0.25:
                        blockers.append(f"CLS {_fmt_num(v)} > 0.25 ({src}, Poor)")
                    elif v >= 0.10:
                        blockers.append(f"CLS {_fmt_num(v)} (Needs Improvement 0.1-0.25, {src})")
            elif worst_cls >= 0.10:
                deductions += 8
                for v, src in cls_sources:
                    if v >= 0.10:
                        blockers.append(f"CLS {_fmt_num(v)} (Needs Improvement 0.1-0.25, {src})")
        ttfb = _num(evidence.get("ttfb_ms"))
        if ttfb is not None and ttfb > 800:
            deductions += 10
            blockers.append(f"TTFB {_fmt_num(ttfb)} ms > 800 ms (lab)")
        speed = max(0.0, 100.0 - deductions)
    else:
        speed_source = psi_status or "missing"
        blockers.append(f"speed_cwv unverified: PSI evidence unavailable ({speed_source})")

    # ---- schema (weight 20) ----
    brain_total = int(s.get("brain_total_items") or 0)
    brain_ld = int(s.get("brain_json_ld_count") or 0)
    brain_types = [t.lower() for t in _str_list(s.get("brain_schema_types"))]
    live_types_raw = s.get("live_schema_types")
    live_types = [t.lower() for t in _str_list(live_types_raw)]
    schema_mismatch = brain_ld > 0 and (aeo_failed or len(live_types) == 0)
    schema: float | None = None
    if brain_total > 0 or live_types:
        coverage = (brain_ld / brain_total) if brain_total > 0 else (1.0 if live_types else 0.0)
        all_types = set(brain_types) | set(live_types)
        key_hits = sum(1 for k in SCHEMA_KEY_TYPES if k in all_types)
        schema = round(100.0 * (0.6 * coverage + 0.4 * (key_hits / len(SCHEMA_KEY_TYPES))), 1)
        if schema_mismatch:
            schema = min(schema, 75.0)
            blockers.append(
                f"schema_live_vs_brain_mismatch: brain_json_ld={brain_ld}/{brain_total}, "
                f"live_schema_types={len(live_types)}{', aeo_probe_failed' if aeo_failed else ''} — "
                "do not claim the site lacks JSON-LD"
            )
    elif aeo_failed:
        blockers.append("schema unverified: AEO probe failed and no Site Brain JSON-LD rows")

    # ---- geo_discovery (weight 25): purely deduped category mention rate ----
    cat_checks = int(s.get("geo_category_checks_30d") or 0)
    cat_mentions = int(s.get("geo_category_mentions_30d") or 0)
    geo: float | None = round(100.0 * cat_mentions / cat_checks, 2) if cat_checks > 0 else None
    if geo is None:
        blockers.append("geo_discovery unverified: no verified category probes in the last 30 days")
    owned = int(s.get("geo_category_owned_citations_30d") or 0)
    if cat_checks > 0 and owned == 0:
        blockers.append(f"no_owned_url_cited: category_checks={cat_checks}, owned_url_citations=0")
    hp = int(s.get("hub_pricing_urls") or 0)
    hc = int(s.get("hub_comparison_urls") or 0)
    hf = int(s.get("hub_faq_urls") or 0)
    hb = int(s.get("hub_blog_urls") or 0)
    if hp == 0 and hc == 0 and hf == 0:
        blockers.append(f"hub_urls_missing: pricing={hp}, comparison={hc}, faq={hf}, blog={hb}")

    # ---- combine with weight re-normalisation ----
    subs = {"crawl_aeo": crawl, "speed_cwv": speed, "schema": schema, "geo_discovery": geo}
    available = {k: v for k, v in subs.items() if v is not None}
    total_weight = sum(WEIGHTS[k] for k in available)
    coverage_pct = round(100.0 * total_weight / sum(WEIGHTS.values()), 1)
    cap_applied = None
    if total_weight == 0:
        overall = None
        grade = "unverified"
    else:
        overall = sum(available[k] * WEIGHTS[k] for k in available) / total_weight
        if p0 > 0:
            overall = min(overall, 59.0)
            cap_applied = "p0_count>0 (cap 59)"
        elif p1 > 0:
            overall = min(overall, 79.0)
            cap_applied = "p1_count>0 (cap 79)"
        elif p2 > 0:
            overall = min(overall, 89.0)
            cap_applied = "p2_count>0 (cap 89)"
        overall = round(overall, 1)
        grade = _grade(overall)

    # de-duplicate blockers preserving order
    seen: set[str] = set()
    unique_blockers = [b for b in blockers if not (b in seen or seen.add(b))]

    return {
        "unified_score": overall,
        "unified_grade": grade,
        "subscores": {k: (round(v, 1) if isinstance(v, (int, float)) else v) for k, v in subs.items()},
        "weights": dict(WEIGHTS),
        "coverage_pct": coverage_pct,
        "verified_components": sorted(available.keys()),
        "plan_counts": {"p0": p0, "p1": p1, "p2": p2},
        "cap_applied": cap_applied,
        "blockers": unique_blockers,
        "crawl_aeo_source": crawl_source,
        "plan_created_at": _iso(s.get("plan_created_at")),
        "live_audit_at": _iso(live_audit_at),
        "plan_stale": bool(live_audit_at and plan_at and live_audit_at > plan_at),
        "aeo_probe_failed": aeo_failed,
        "schema_live_vs_brain_mismatch": schema_mismatch,
    }


# ---------------------------------------------------------------------------
# Rule 2 — GEO readiness (pure code twin of v_site_geo_readiness.blockers)
# ---------------------------------------------------------------------------

def geo_blockers(row: dict[str, Any]) -> list[str]:
    """Deterministic blocker codes identical to the SQL view logic."""
    hub = row.get("hub_urls") or {}
    if isinstance(hub, str):
        hub = _load_json(hub, {})
    hp = int(hub.get("pricing", row.get("hub_pricing_urls", 0)) or 0)
    hc = int(hub.get("comparison", row.get("hub_comparison_urls", 0)) or 0)
    hf = int(hub.get("faq", row.get("hub_faq_urls", 0)) or 0)
    checks = int(row.get("category_checks", row.get("geo_category_checks_30d", 0)) or 0)
    owned = int(row.get("owned_url_citations", row.get("geo_category_owned_citations_30d", 0)) or 0)
    brain_ld = int(row.get("brain_json_ld_count", 0) or 0)
    live_types = _str_list(row.get("live_schema_types"))
    failed = bool(row.get("aeo_probe_failed"))
    out: list[str] = []
    if hp == 0 and hc == 0 and hf == 0:
        out.append("hub_urls_missing")
    if checks > 0 and owned == 0:
        out.append("no_owned_url_cited")
    if failed:
        out.append("aeo_probe_unverified")
    if brain_ld > 0 and (failed or len(live_types) == 0):
        out.append("schema_live_vs_brain_mismatch")
    return out


# ---------------------------------------------------------------------------
# Rules 3 & 4 — search readiness
# ---------------------------------------------------------------------------

def build_search_readiness(site: dict[str, Any], view_row: dict[str, Any] | None) -> dict[str, Any]:
    row = view_row or {}
    creds: dict[str, Any] = {}
    try:
        loaded = store.load_site(str(site["site_id"])) or {}
        creds = loaded.get("credentials") or {}
    except Exception:
        creds = {}
    has_site_google_creds = all(_is_set(creds.get(k)) for k in _GOOGLE_SITE_KEYS)
    resolved, cred_source, cred_err = resolve_google_credentials(
        creds, site.get("canonical_host") or site.get("domain") or ""
    )
    has_google = resolved is not None
    gsc_property_set = bool(row.get("gsc_property_set"))
    ga4_property_set = bool(row.get("ga4_property_set"))
    gsc_ready = has_google and gsc_property_set
    ga4_ready = has_google and ga4_property_set
    bing_key = os.environ.get("BING_WEBMASTER_API_KEY")
    bing_ready = _is_set(bing_key)
    google_reason = cred_err or (None if has_google else "google_oauth_unset")
    return {
        "has_site_credentials": bool(row.get("has_site_credentials")) or bool(creds),
        "has_site_google_creds": has_site_google_creds,
        "google_credential_source": cred_source,
        "google_unavailable_reason": google_reason,
        "global_google_fallback_enabled": allow_global_google_fallback(),
        "gsc_property_set": gsc_property_set,
        "ga4_property_set": ga4_property_set,
        "gsc_ready": gsc_ready,
        "ga4_ready": ga4_ready,
        "bing_ready": bing_ready,
        "gsc_daily_rows_30d": int(row.get("gsc_daily_rows_30d") or 0),
        "ga4_daily_rows_30d": int(row.get("ga4_daily_rows_30d") or 0),
        "bing_daily_rows_30d": int(row.get("bing_daily_rows_30d") or 0),
        "latest_gsc_sync": row.get("latest_gsc_sync"),
    }


def build_rules_status(readiness: dict[str, Any]) -> dict[str, Any]:
    """Rules 3/4 readiness stubs — never fake 0 clicks or indexation defects."""
    google_reason = readiness.get("google_unavailable_reason") or "google_oauth_unset"

    def _rule(ready: bool, unready_reason: str, rows_key: str) -> dict[str, Any]:
        if not ready:
            return {"status": "skipped", "reason": unready_reason}
        rows = int(readiness.get(rows_key) or 0)
        if rows > 0:
            return {"status": "ready", "rows_30d": rows}
        return {"status": "unverified", "reason": "no_daily_rows_30d"}

    gsc_reason = google_reason if not readiness.get("google_credential_source") or readiness.get("google_credential_source") == "none" else "gsc_property_unset"
    if readiness.get("google_credential_source") in ("site", "global"):
        gsc_reason = "gsc_property_unset" if not readiness.get("gsc_property_set") else google_reason
        ga4_reason = "ga4_property_unset" if not readiness.get("ga4_property_set") else google_reason
    else:
        gsc_reason = google_reason
        ga4_reason = google_reason
    return {
        "rule3_gsc": _rule(bool(readiness.get("gsc_ready")), gsc_reason, "gsc_daily_rows_30d"),
        "rule4_ga4": _rule(bool(readiness.get("ga4_ready")), ga4_reason, "ga4_daily_rows_30d"),
        "bing": _rule(bool(readiness.get("bing_ready")), "bing_api_key_unset", "bing_daily_rows_30d"),
    }


# ---------------------------------------------------------------------------
# OpenAEO surface scoring + compact summaries (snapshot payloads)
# ---------------------------------------------------------------------------

def _openaeo_surface_probe_ok(report: dict[str, Any] | None) -> bool:
    r = report if isinstance(report, dict) else {}
    if r.get("error") or r.get("detail") or r.get("timed_out") or r.get("timeout"):
        return False
    home = r.get("homepage") or {}
    status = home.get("status")
    if not isinstance(status, int) or isinstance(status, bool) or status <= 0 or not (200 <= status < 300):
        return False
    raw_chars = home.get("raw_html_text_chars")
    if raw_chars is None:
        raw_chars = home.get("raw_chars")
    crawlers = r.get("crawler_fetch") or r.get("crawlerfetch") or {}
    crawlers_total = len(crawlers) if hasattr(crawlers, "__len__") else 0
    try:
        raw_chars_n = int(raw_chars or 0)
    except (TypeError, ValueError):
        raw_chars_n = 0
    if raw_chars_n == 0 and crawlers_total == 0:
        return False
    return True


def _openaeo_component(items: list[Any], per_item: int, cap: int) -> dict[str, Any]:
    raw_deduction = per_item * len(items)
    return {
        "count": len(items),
        "per_item": per_item,
        "cap": cap,
        "raw_deduction": raw_deduction,
        "deduction": min(cap, raw_deduction),
        "items": [
            {"index": idx, "item": _jsonable(item), "deduction": per_item}
            for idx, item in enumerate(items)
        ],
    }


def _openaeo_llms_signal(report: dict[str, Any], key: str) -> dict[str, Any]:
    data = report.get(key) if isinstance(report, dict) else None
    d = data if isinstance(data, dict) else {}
    if "present" in d:
        present = bool(d.get("present"))
    else:
        status = d.get("status")
        present = isinstance(status, int) and not isinstance(status, bool) and 200 <= status < 300
    return {
        "present": present,
        "status": d.get("status"),
        "unverified": bool(d.get("unverified")),
        "penalty_applied": 0,
    }


_SURFACE_CATEGORY_WEIGHTS: dict[str, float] = {
    "content_availability": 25.0,
    "structured_data": 20.0,
    "canonical_indexability": 15.0,
    "geo_discovery": 15.0,
    "rendering_fallback": 15.0,
    "measurement_reliability": 10.0,
}
_SURFACE_SEVERITY_FRACTIONS: dict[str, float] = {
    "critical": 1.0,
    "high": 0.7,
    "medium": 0.4,
    "low": 0.2,
}


def _surface_problem_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("message") or item.get("title") or item.get("error") or item)
    return str(item or "")


def _classify_surface_problem(text: str) -> tuple[str, str, str]:
    low = str(text or "").lower()
    if any(k in low for k in ("schema", "json-ld", "structured data")):
        return "structured_data", "high", "problem_schema"
    if "llms-full" in low or "llms full" in low:
        return "geo_discovery", "low", "problem_llms_full"
    if "llms" in low:
        return "geo_discovery", "medium", "problem_llms_txt"
    if any(k in low for k in ("raw html", "characters of text", "almost empty", "javascript shell", "js shell", "spa")):
        return "content_availability", "critical", "problem_raw_content"
    if any(k in low for k in ("crawler", "gptbot", "cdn", "firewall", "challenge", "block")):
        critical = any(k in low for k in ("block", "challenge", "403", "401", "406"))
        return "geo_discovery", ("critical" if critical else "high"), "problem_crawler"
    if "canonical" in low:
        return "canonical_indexability", "medium", "problem_canonical"
    if "sitemap" in low:
        return "canonical_indexability", "medium", "problem_sitemap"
    if any(k in low for k in ("robots", "noindex", "redirect")):
        return "canonical_indexability", "high", "problem_indexability"
    if any(k in low for k in ("prices", "pricing")):
        return "content_availability", "medium", "problem_pricing_content"
    if any(k in low for k in ("h1", "title", "meta description", "thin content")):
        return "content_availability", "medium", "problem_content_meta"
    if any(k in low for k in ("unreachable", "timeout", "could not fetch")):
        return "measurement_reliability", "high", "problem_fetch"
    return "content_availability", "medium", "problem_generic"


def openaeo_surface_breakdown(report: dict[str, Any] | None) -> dict[str, Any]:
    """Weighted, category-based AEO surface score (v2).

    Six categories own 100 points. Each measured finding deducts a fraction of
    its category budget by severity (critical=1.0, high=0.7, medium=0.4,
    low=0.2); deductions never push a category below zero. Unverified probes
    and could-not-fetch events are reported explicitly as measurement
    reliability findings instead of being silently treated as site defects.
    """
    r = report if isinstance(report, dict) else {}
    problems = list(r.get("problems") or [])
    unverified_probes = list(r.get("unverified_probes") or [])
    could_not_fetch = list(r.get("could_not_fetch") or [])

    findings: list[dict[str, Any]] = []

    def add_finding(category: str, severity: str, code: str, message: Any, status: str = "measured") -> None:
        findings.append({
            "category": category,
            "severity": severity,
            "fraction": _SURFACE_SEVERITY_FRACTIONS[severity],
            "code": code,
            "status": status,
            "message": _surface_problem_text(message),
        })

    for item in problems:
        text = _surface_problem_text(item)
        if not text.strip():
            continue
        category, severity, code = _classify_surface_problem(text)
        add_finding(category, severity, code, text)

    homepage = r.get("homepage") if isinstance(r.get("homepage"), dict) else {}
    if "raw_html_text_chars" in homepage and not any(
        f["category"] == "content_availability" and f["code"] in ("problem_raw_content", "raw_html_thin")
        for f in findings
    ):
        try:
            raw_chars = int(homepage.get("raw_html_text_chars") or 0)
        except (TypeError, ValueError):
            raw_chars = 0
        if raw_chars < 200:
            add_finding(
                "content_availability", "critical", "raw_html_thin",
                f"Homepage raw HTML exposes only {raw_chars} characters of text; AI crawlers that do not execute JavaScript see an empty page.",
            )
    if "schema_types" in homepage and not any(f["category"] == "structured_data" for f in findings):
        if not (homepage.get("schema_types") or []):
            add_finding("structured_data", "high", "schema_missing", "No JSON-LD structured data on the homepage.")
    if "canonical" in homepage and not any(f["code"].startswith("problem_canonical") for f in findings):
        if not homepage.get("canonical"):
            add_finding("canonical_indexability", "medium", "canonical_missing", "No canonical tag on the homepage.")
    if r.get("js_shell_suspected") is True:
        add_finding(
            "rendering_fallback", "high", "js_shell_suspected",
            "Homepage is a JavaScript shell; raw HTML does not expose rendered content to non-JS crawlers.",
        )

    llms_txt = r.get("llms_txt")
    if isinstance(llms_txt, dict):
        sig = _openaeo_llms_signal(r, "llms_txt")
        if not sig["present"] and not sig["unverified"]:
            add_finding("geo_discovery", "medium", "llms_txt_missing", "llms.txt is missing on the canonical origin.")
    llms_full = r.get("llms_full_txt")
    if isinstance(llms_full, dict):
        sig = _openaeo_llms_signal(r, "llms_full_txt")
        if not sig["present"] and not sig["unverified"]:
            add_finding("geo_discovery", "low", "llms_full_missing", "llms-full.txt is missing on the canonical origin.")

    crawler_fetch = r.get("crawler_fetch")
    if isinstance(crawler_fetch, dict):
        for name, data in crawler_fetch.items():
            if not isinstance(data, dict):
                continue
            challenged = bool(data.get("challenged")) or bool(data.get("confirmed"))
            if challenged and not data.get("unverified"):
                if not any(
                    f["category"] == "geo_discovery"
                    and (str(name).lower() in f["message"].lower() or f["code"].startswith("problem_crawler"))
                    for f in findings
                ):
                    add_finding(
                        "geo_discovery", "critical" if data.get("confirmed") else "high", "crawler_challenged",
                        f"AI crawler {name} is challenged or blocked (status {data.get('status')}).",
                    )

    sitemap = r.get("sitemap")
    if isinstance(sitemap, dict) and not sitemap.get("unverified") and not sitemap.get("fetch_errors"):
        try:
            urls_counted = int(sitemap.get("urls_counted") or 0)
        except (TypeError, ValueError):
            urls_counted = 0
        if urls_counted == 0 and not any("sitemap" in f["message"].lower() for f in findings):
            add_finding("canonical_indexability", "medium", "sitemap_missing", "No sitemap found (checked robots.txt and /sitemap.xml).")

    for item in unverified_probes:
        add_finding(
            "measurement_reliability", "low", "unverified_probe",
            _surface_problem_text(item.get("probe") if isinstance(item, dict) else item) or "Probe unverified",
            status="unverified",
        )
    for item in could_not_fetch:
        add_finding(
            "measurement_reliability", "medium", "could_not_fetch",
            _surface_problem_text(item),
            status="could_not_fetch",
        )

    categories: dict[str, dict[str, Any]] = {}
    for category, weight in _SURFACE_CATEGORY_WEIGHTS.items():
        remaining = float(weight)
        category_findings = [f for f in findings if f["category"] == category]
        ordered_findings = sorted(
            category_findings,
            key=lambda f: float(f.get("fraction") or 0.0),
            reverse=True,
        )
        for finding in ordered_findings:
            requested = round(float(weight) * float(finding["fraction"]), 1)
            applied = round(min(max(remaining, 0.0), requested), 1)
            finding["requested_deduction"] = requested
            finding["deduction"] = applied
            remaining = round(max(0.0, remaining - applied), 1)
        categories[category] = {
            "weight": float(weight),
            "score": round(max(0.0, remaining), 1),
            "deduction": round(float(weight) - max(0.0, remaining), 1),
            "findings": category_findings,
        }

    probe_ok = _openaeo_surface_probe_ok(r)
    total_deduction = round(sum(c["deduction"] for c in categories.values()), 1)
    score = round(max(0.0, 100.0 - total_deduction), 1) if probe_ok else None
    signals = {
        "llms_txt": _openaeo_llms_signal(r, "llms_txt"),
        "llms_full_txt": _openaeo_llms_signal(r, "llms_full_txt"),
    }
    for key, code in (("llms_txt", "llms_txt_missing"), ("llms_full_txt", "llms_full_missing")):
        signals[key]["penalty_applied"] = round(sum(f["deduction"] for f in findings if f["code"] == code), 1)
        signals[key]["scored"] = True

    components = {
        "problems": {
            "count": len(problems),
            "items": [
                {
                    "index": idx,
                    "item": _jsonable(item),
                    "category": _classify_surface_problem(_surface_problem_text(item))[0],
                    "severity": _classify_surface_problem(_surface_problem_text(item))[1],
                }
                for idx, item in enumerate(problems)
            ],
        },
        "unverified_probes": {
            "count": len(unverified_probes),
            "items": [{"index": idx, "item": _jsonable(item)} for idx, item in enumerate(unverified_probes)],
        },
        "could_not_fetch": {
            "count": len(could_not_fetch),
            "items": [{"index": idx, "item": _jsonable(item)} for idx, item in enumerate(could_not_fetch)],
        },
    }
    return {
        "formula_version": "openaeo_surface_v2",
        "score": score,
        "grade": _grade(score),
        "unverified": not probe_ok,
        "total_deduction": total_deduction,
        "category_weights": dict(_SURFACE_CATEGORY_WEIGHTS),
        "severity_fractions": dict(_SURFACE_SEVERITY_FRACTIONS),
        "categories": categories,
        "findings": findings,
        "components": components,
        "signals": signals,
    }


def openaeo_surface_score(report: dict[str, Any] | None) -> float | None:
    """0-100 surface score from an openaeo report; None when homepage was unreachable/unverified."""
    if not _openaeo_surface_probe_ok(report):
        return None
    return openaeo_surface_breakdown(report)["score"]


def compact_openaeo_summary(report: dict[str, Any] | None) -> dict[str, Any]:
    r = report or {}
    problems = list(r.get("problems") or [])
    unverified = list(r.get("unverified_probes") or [])
    cnf = list(r.get("could_not_fetch") or [])
    return _jsonable({
        "domain": r.get("domain"),
        "canonical_origin": r.get("canonical_origin"),
        "homepage_status": (r.get("homepage") or {}).get("status"),
        "final_url": (r.get("homepage") or {}).get("final_url"),
        "aeo_surface_score": openaeo_surface_score(r),
        "aeo_surface_breakdown": openaeo_surface_breakdown(r),
        "js_shell_suspected": bool(r.get("js_shell_suspected")),
        "js_shell_reasons": list(r.get("js_shell_reasons") or []),
        "problems_count": len(problems),
        "problems": problems[:15],
        "unverified_count": len(unverified),
        "unverified_probes": unverified[:15],
        "could_not_fetch_count": len(cnf),
        "could_not_fetch": cnf[:15],
        "llms_txt_status": (r.get("llms_txt") or {}).get("status"),
        "llms_full_txt_status": (r.get("llms_full_txt") or {}).get("status"),
        "robots_status": (r.get("robots_txt") or {}).get("status"),
        "sitemap_urls": (r.get("sitemap") or {}).get("urls_counted"),
        "pricing_status": (r.get("pricing_page") or {}).get("status"),
        "sample_json_ld_types": (r.get("sample_pages_meta") or {}).get("json_ld_types"),
    })


def compact_aeo_summary(report: dict[str, Any] | None) -> dict[str, Any]:
    r = report or {}
    issues = list(r.get("issues") or [])
    return _jsonable({
        "aeo_score": r.get("aeo_score"),
        "issues_count": len(issues),
        "issues": issues[:15],
        "canonical_host": (r.get("canonical_origin") or {}).get("canonical_host"),
        "canonical_url": (r.get("canonical_origin") or {}).get("canonical_url"),
        "json_ld_types": (r.get("sample_pages_meta") or {}).get("json_ld_types"),
        "schema_types": r.get("schema_types"),
        "llms_txt": r.get("llms_txt"),
        "llms_full_txt": r.get("llms_full_txt"),
        "unverified_probes": list(r.get("unverified_probes") or [])[:15],
    })


def save_audit_snapshot(site_id: str, source: str, payload: dict[str, Any], summary: dict[str, Any]) -> str:
    """Append-only insert into site_audit_snapshots. Never touches technical_seo_plans."""
    if source not in SNAPSHOT_SOURCES:
        raise ValueError(f"invalid snapshot source: {source}")
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) "
            "VALUES (%s::uuid, %s, %s::jsonb, %s::jsonb) RETURNING audit_snapshot_id::text",
            (
                str(site_id),
                source,
                json.dumps(_jsonable(payload or {}), ensure_ascii=False, default=str),
                json.dumps(_jsonable(summary or {}), ensure_ascii=False, default=str),
            ),
        )
        return str(cur.fetchone()["audit_snapshot_id"])


# ---------------------------------------------------------------------------
# Site resolution + live views
# ---------------------------------------------------------------------------

def resolve_site_ref(site_id: str | None = None, domain: str | None = None) -> dict[str, Any] | None:
    """Resolve a site by UUID or domain using normalized exact equality (no secrets returned)."""
    cols = "site_id::text AS site_id, domain, canonical_host, gsc_property, ga4_property_id, niche, market_json, parent_domain"
    with store.transaction() as cur:
        if site_id:
            try:
                UUID(str(site_id))
            except ValueError:
                return None
            cur.execute(
                f"SELECT {cols} FROM sites WHERE site_id = %s::uuid AND is_active LIMIT 1",
                (str(site_id),),
            )
        elif domain:
            clean = normalize_domain(domain)
            if not clean:
                return None
            norm_col = store.NORM_DOMAIN_SQL.format(col="domain")
            cur.execute(
                f"SELECT {cols} FROM sites WHERE is_active = TRUE AND {norm_col} = %s LIMIT 1",
                (clean,),
            )
        else:
            return None
        row = cur.fetchone()
    return _jsonable(dict(row)) if row else None


def compute_site_health(site_id: str | None = None, domain: str | None = None) -> dict[str, Any] | None:
    site = resolve_site_ref(site_id=site_id, domain=domain)
    if not site:
        return None
    sid = str(site["site_id"])
    with store.transaction() as cur:
        cur.execute("SELECT * FROM v_site_health_signals WHERE site_id = %s::uuid", (sid,))
        sig_row = cur.fetchone()
        if not sig_row:
            return None
        sig = dict(sig_row)
        cur.execute("SELECT * FROM v_site_geo_readiness WHERE site_id = %s::uuid", (sid,))
        geo_row = cur.fetchone()
        geo = _jsonable(dict(geo_row)) if geo_row else {}
        cur.execute("SELECT * FROM v_site_search_readiness WHERE site_id = %s::uuid", (sid,))
        sr_row = cur.fetchone()
        sr = dict(sr_row) if sr_row else {}
    health = score_health(sig)
    # ensure geo readiness blockers from SQL view are represented in unified blockers
    for code in (geo.get("blockers") or []):
        if not any(str(b).startswith(str(code)) for b in health["blockers"]):
            health["blockers"].append(str(code))
    readiness = build_search_readiness(site, sr)
    rules_status = build_rules_status(readiness)
    return _jsonable({
        "site_id": sid,
        "domain": site.get("domain"),
        "canonical_host": site.get("canonical_host"),
        "health": health,
        "geo_readiness": geo,
        "search_readiness": readiness,
        "rules_status": rules_status,
        "latest_cro_score": sig.get("latest_cro_score"),
        "latest_sync_at": sig.get("latest_brain_sync_at"),
    })


def latest_audit_snapshots(site_id: str | None = None, domain: str | None = None) -> dict[str, Any] | None:
    site = resolve_site_ref(site_id=site_id, domain=domain)
    if not site:
        return None
    with store.transaction() as cur:
        cur.execute(
            "SELECT DISTINCT ON (source) audit_snapshot_id::text, source, payload, summary, created_at "
            "FROM site_audit_snapshots WHERE site_id = %s::uuid "
            "ORDER BY source, created_at DESC, audit_snapshot_id DESC",
            (str(site["site_id"]),),
        )
        rows = cur.fetchall() or []
    snapshots: dict[str, Any] = {}
    for r in rows:
        snapshots[str(r["source"])] = _jsonable({
            "audit_snapshot_id": r["audit_snapshot_id"],
            "created_at": r["created_at"],
            "summary": r["summary"],
            "payload": r["payload"],
        })
    return _jsonable({
        "site_id": str(site["site_id"]),
        "domain": site.get("domain"),
        "snapshots": snapshots,
    })


# ---------------------------------------------------------------------------
# Rule 5 — keyword -> existing page mapping
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9\u0600-\u06FF]+", re.IGNORECASE)

_PRICING_HINTS = ("سعر", "اسعار", "باقه", "باقات", "price", "pricing", "plans", "plan", "cost", "subscription")
_COMPARISON_HINTS = ("مقارنه", "مقارنة", "مقابل", "بديل", "بدائل", "vs", "versus", "compare", "comparison", "alternative", "alternatives")
_FAQ_HINTS = ("faq", "سؤال", "اسئلة", "الاسئلة", "questions")


def normalize_keyword(keyword: str) -> str:
    """Mirror site_brain_items.search_text_norm: lower + Arabic alef/teh-marbuta/yeh folding."""
    return re.sub(r"\s+", " ", store._norm_ar(str(keyword or "").strip().lower())).strip()


def _tokens(text: str) -> set[str]:
    norm = store._norm_ar(str(text or "").lower())
    out: set[str] = set()
    for tok in _TOKEN_RE.findall(norm):
        tok = tok.strip()
        if len(tok) < 2:
            continue
        # light Arabic prefix folding so leading conjunction/article forms match their stems
        if re.search(r"[\u0600-\u06FF]", tok):
            if tok.startswith("و") and len(tok) > 3:
                tok = tok[1:]
            if tok.startswith("ال") and len(tok) > 3:
                tok = tok[2:]
        if len(tok) >= 2:
            out.add(tok)
    return out


def _suggest_hub(keyword: str) -> str:
    norm = normalize_keyword(keyword)
    toks = _tokens(keyword)
    joined = " " + norm + " "
    if any(h in toks or h in joined for h in _PRICING_HINTS):
        return "pricing"
    if any(h in toks or h in joined for h in _COMPARISON_HINTS):
        return "comparison"
    if any(h in toks or h in joined for h in _FAQ_HINTS):
        return "faq"
    return "blog"


def _match_one_keyword(cur: Any, site_id: str, keyword: str, max_matches: int = 5) -> dict[str, Any]:
    norm = normalize_keyword(keyword)
    empty = {
        "keyword": keyword,
        "normalized": norm,
        "action": "new_page",
        "target_url": None,
        "score": 0.0,
        "reason": "empty keyword" if not norm else "no matching page",
        "suggested_hub": _suggest_hub(keyword),
        "matches": [],
    }
    if not norm:
        return empty
    cur.execute(
        """
        SELECT i.item_id::text, i.url, i.slug, i.title, i.asset_type, i.language,
               (i.search_text_norm LIKE '%%' || %s || '%%') AS contains,
               (translate(lower(COALESCE(i.title, '')), 'أإآةى', 'اااهي')
                    LIKE '%%' || %s || '%%') AS title_contains,
               word_similarity(%s, i.search_text_norm) AS word_sim
        FROM site_brain_items i
        WHERE i.site_id = %s::uuid
          AND COALESCE(i.slug, '') NOT IN ('llms.txt', 'llms-full.txt')
          AND i.url !~* '/llms(-full)?\\.txt$'
          AND i.url !~* '/(category|tag|author)(/|$)'
          AND i.url !~* '/page/[0-9]+(/|$)'
          AND (i.search_text_norm LIKE '%%' || %s || '%%'
               OR %s <%% i.search_text_norm)
        ORDER BY contains DESC, title_contains DESC, word_sim DESC, i.url
        LIMIT 25
        """,
        (norm, norm, norm, str(site_id), norm, norm),
    )
    rows = cur.fetchall() or []
    kw_tokens = _tokens(keyword)
    matches: list[dict[str, Any]] = []
    for r in rows:
        row = dict(r)
        title_tokens = _tokens(row.get("title") or "")
        url_tokens = _tokens(row.get("slug") or "") | _tokens(row.get("url") or "")
        combo = title_tokens | url_tokens
        overlap = (len(kw_tokens & combo) / len(kw_tokens)) if kw_tokens else 0.0
        word_sim = float(row.get("word_sim") or 0.0)
        contains = bool(row.get("contains"))
        title_contains = bool(row.get("title_contains"))
        if title_contains:
            base = 1.0
        elif contains:
            base = 0.80
        else:
            base = 0.0
        composite = min(1.0, base + 0.20 * (0.5 * word_sim + 0.5 * overlap)) if base else round(min(1.0, max(word_sim, 0.5 * word_sim + 0.5 * overlap)), 4)
        if title_contains:
            composite = 1.0
        strong = (
            title_contains
            or contains
            or word_sim >= 0.55
            or (overlap >= 0.67 and len(kw_tokens) >= 2)
        )
        matches.append({
            "url": row.get("url"),
            "title": row.get("title"),
            "slug": row.get("slug"),
            "asset_type": row.get("asset_type"),
            "language": row.get("language"),
            "contains": contains,
            "title_contains": title_contains,
            "word_sim": round(word_sim, 4),
            "token_overlap": round(overlap, 4),
            "score": round(100.0 * composite, 1),
            "strong": strong,
        })
    matches.sort(key=lambda m: (m["score"], m["title_contains"], m["contains"], m["word_sim"]), reverse=True)
    matches = matches[:max_matches]
    if matches and matches[0]["strong"]:
        best = matches[0]
        reasons = []
        if best["title_contains"]:
            reasons.append("title contains keyword")
        elif best["contains"]:
            reasons.append("page text contains keyword")
        if best["word_sim"] >= 0.55:
            reasons.append(f"word_similarity={best['word_sim']}")
        if best["token_overlap"] >= 0.67 and len(kw_tokens) >= 2:
            reasons.append(f"token_overlap={best['token_overlap']}")
        return {
            "keyword": keyword,
            "normalized": norm,
            "action": "refresh",
            "target_url": best["url"],
            "score": best["score"],
            "reason": "; ".join(reasons) or "strong match",
            "suggested_hub": None,
            "matches": matches,
        }
    return {
        "keyword": keyword,
        "normalized": norm,
        "action": "new_page",
        "target_url": None,
        "score": matches[0]["score"] if matches else 0.0,
        "reason": f"no strong match (best score {matches[0]['score'] if matches else 0.0})" if matches else "no matching page",
        "suggested_hub": _suggest_hub(keyword),
        "matches": matches,
    }


def map_keywords(
    site_id: str | None = None,
    domain: str | None = None,
    keywords: list[str] | None = None,
) -> dict[str, Any] | None:
    site = resolve_site_ref(site_id=site_id, domain=domain)
    if not site:
        return None
    sid = str(site["site_id"])
    kws = [str(k) for k in (keywords or []) if str(k or "").strip()][:50]
    results: list[dict[str, Any]] = []
    with store.transaction() as cur:
        for kw in kws:
            results.append(_match_one_keyword(cur, sid, kw))
    return _jsonable({
        "site_id": sid,
        "domain": site.get("domain"),
        "count": len(results),
        "results": results,
    })
