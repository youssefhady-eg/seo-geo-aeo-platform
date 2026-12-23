"""Unified 8-section read-only site report aggregator & deterministic trend math.

Strict guarantees:
  - ZERO LLM imports or calls.
  - ZERO store.load_site() / VAULT_KEY / site_credentials access.
  - Strict allowlist projection on get_site_telemetry_config (strips rum_write_key).
  - Pure correlate.score_health(sig) over v_site_health_signals.
  - Direct plan_evidence / weekly_audit_reports.findings.cwv read for Lab vs CrUX CWV.
  - Never fabricates missing/unverified values as 0.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from decimal import Decimal
from typing import Any

from worker import correlate, provenance
from worker.geo import reporting as geo_reporting
from worker.rendering import accessibility as a11y
from worker.rendering import queue as render_queue
from worker.reporting import (
    REPORT_VERSION,
    SECTION_ORDER,
    TREND_WINDOW_DAYS,
    VERIFIED_METRIC_CATALOG,
    repo,
    reporting_config,
)
from worker.telemetry import rum
from worker.visibility import reporting as visibility_reporting


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    return obj


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dt.datetime, dt.date)):
        return val.isoformat()
    return str(val)


def _load_json(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _canonical_sha256(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "payload_sha256"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _section(
    *,
    status: str,
    source_key: str | None,
    reliability_label: str,
    measured_at: str | None,
    caveat: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    return {
        "status": "ok" if status == "ok" else "unverified",
        "source_key": source_key,
        "reliability_label": reliability_label if status == "ok" else "unverified",
        "measured_at": measured_at,
        "caveat": caveat,
        "data": data,
    }


def _extract_cwv_blocks(sig: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Extract strictly separated Lab (PSI/Lighthouse) and Field (CrUX) CWV from DB signals."""
    s = sig or {}
    evidence = _load_json(s.get("plan_evidence"))
    measured_at = _iso(s.get("plan_created_at"))
    weekly_findings = _load_json(s.get("weekly_findings"))
    weekly_cwv = weekly_findings.get("cwv") if isinstance(weekly_findings.get("cwv"), dict) else {}

    if not evidence and weekly_cwv:
        lab_raw = weekly_cwv.get("lab") if isinstance(weekly_cwv.get("lab"), dict) else {}
        crux_raw = weekly_cwv.get("crux") if isinstance(weekly_cwv.get("crux"), dict) else {}
        psi_status = str(weekly_cwv.get("psi_status") or "ok").strip().lower()
        psi_ok = psi_status == "ok"
        evidence = {
            "psi_status": psi_status,
            "lab_lcp_ms": lab_raw.get("lcp_ms") if psi_ok else None,
            "lab_cls": lab_raw.get("cls") if psi_ok else None,
            "lab_tbt_ms": lab_raw.get("tbt_ms") if psi_ok else None,
            "ttfb_ms": lab_raw.get("ttfb_ms") if psi_ok else None,
            "lab_perf": lab_raw.get("perf") if psi_ok else None,
            "crux_lcp_ms": crux_raw.get("lcp_ms"),
            "crux_inp_ms": crux_raw.get("inp_ms"),
            "crux_cls": crux_raw.get("cls"),
            "crux_inp_status": crux_raw.get("inp_status"),
            "crux_overall_category": crux_raw.get("overall_category"),
        }
        measured_at = _iso(s.get("weekly_audited_at"))

    psi_status = str(evidence.get("psi_status") or "").strip().lower()
    psi_ok = bool(evidence) and (not psi_status or psi_status == "ok")
    lab_lcp = _num(evidence.get("lab_lcp_ms")) if psi_ok else None
    lab_cls = _num(evidence.get("lab_cls")) if psi_ok else None
    lab_tbt = _num(evidence.get("lab_tbt_ms")) if psi_ok else None
    lab_ttfb = _num(evidence.get("ttfb_ms")) if psi_ok else None
    lab_perf = _num(evidence.get("lab_perf") if evidence.get("lab_perf") is not None else evidence.get("performance_score")) if psi_ok else None
    lab_has_data = any(v is not None for v in (lab_lcp, lab_cls, lab_tbt, lab_ttfb, lab_perf))

    crux_inp_status = str(evidence.get("crux_inp_status") or "").strip().lower()
    crux_lcp = _num(evidence.get("crux_lcp_ms"))
    crux_inp = None if crux_inp_status == "crux_no_data" else _num(evidence.get("crux_inp_ms"))
    crux_cls = _num(evidence.get("crux_cls"))
    crux_has_data = any(v is not None for v in (crux_lcp, crux_inp, crux_cls))

    lab_block = {
        "status": "ok" if lab_has_data else "unverified",
        "source_key": "psi_lighthouse",
        "reliability_label": "authoritative" if lab_has_data else "unverified",
        "psi_status": psi_status or ("ok" if lab_has_data else "missing"),
        "perf": lab_perf,
        "lcp_ms": lab_lcp,
        "cls": lab_cls,
        "tbt_ms": lab_tbt,
        "ttfb_ms": lab_ttfb,
    }
    crux_block = {
        "status": "ok" if crux_has_data else "unverified",
        "source_key": "crux_field",
        "reliability_label": "authoritative" if crux_has_data else "unverified",
        "inp_status": crux_inp_status or ("ok" if crux_inp is not None else "crux_no_data"),
        "overall_category": evidence.get("crux_overall_category"),
        "lcp_ms": crux_lcp,
        "inp_ms": crux_inp,
        "cls": crux_cls,
    }
    return lab_block, crux_block, measured_at


def _query_ops_counts(sid: str, tid: str, *, conn: Any = None) -> dict[str, int]:
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*)::int AS cnt
              FROM data_gaps
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status = 'open'
               AND severity = 'critical'
            """,
            (sid, tid),
        )
        open_gaps_critical = int((cur.fetchone() or {}).get("cnt") or 0)

        cur.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status IN ('blocked', 'captcha'))::int AS blocked_24h,
                   COUNT(*) FILTER (WHERE status = 'rate_limited')::int AS quota_exceeded_24h
              FROM source_fetches
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND fetched_at >= NOW() - INTERVAL '24 hours'
            """,
            (sid, tid),
        )
        sf_row = cur.fetchone() or {}
    return {
        "open_gaps_critical": open_gaps_critical,
        "blocked_24h": int(sf_row.get("blocked_24h") or 0),
        "quota_exceeded_24h": int(sf_row.get("quota_exceeded_24h") or 0),
    }


def _safe_call(fn, default, *, conn: Any = None):
    if conn is None:
        try:
            return fn()
        except Exception:
            return default
    try:
        with repo.cursor(conn) as sp_cur:
            sp_cur.execute("SAVEPOINT sp_b6_report_sub")
        res = fn()
        with repo.cursor(conn) as sp_cur:
            sp_cur.execute("RELEASE SAVEPOINT sp_b6_report_sub")
        return res
    except Exception:
        try:
            with repo.cursor(conn) as sp_cur:
                sp_cur.execute("ROLLBACK TO SAVEPOINT sp_b6_report_sub")
                sp_cur.execute("RELEASE SAVEPOINT sp_b6_report_sub")
        except Exception:
            pass
        return default


def _truncate_report_payload(payload: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) <= max_bytes:
        return payload
    trimmed = json.loads(encoded.decode("utf-8"))
    prov = trimmed.get("provenance_summary")
    if isinstance(prov, dict) and isinstance(prov.get("open_gaps"), list):
        prov["open_gaps"] = prov["open_gaps"][:10]
    sections = trimmed.get("sections") or {}
    aud = (sections.get("audits") or {}).get("data")
    if isinstance(aud, dict) and isinstance(aud.get("blockers"), list):
        aud["blockers"] = aud["blockers"][:10]
    rum_d = (sections.get("rum") or {}).get("data")
    if isinstance(rum_d, dict) and isinstance(rum_d.get("slowest_lcp_paths"), list):
        rum_d["slowest_lcp_paths"] = rum_d["slowest_lcp_paths"][:5]
    geo_d = (sections.get("geo_probes") or {}).get("data")
    if isinstance(geo_d, dict) and isinstance(geo_d.get("top_cited_domains"), list):
        geo_d["top_cited_domains"] = geo_d["top_cited_domains"][:5]
    encoded2 = json.dumps(trimmed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded2) > max_bytes:
        raise ValueError(f"report payload exceeds max bytes ({len(encoded2)} > {max_bytes})")
    return trimmed


def build_site_report(
    site_id: str,
    *,
    tenant_id: str | None = None,
    days: int = TREND_WINDOW_DAYS,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Assemble the canonical unified ``report_v1`` dict over existing measured tables only."""
    site = repo.load_site_meta(site_id, tenant_id=tenant_id, conn=conn)
    if not site:
        return None
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    eff_days = max(1, min(90, int(days)))
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=dt.timezone.utc)

    # 1. Core signals + pure score_health (ZERO store.load_site / VAULT_KEY access)
    sig: dict[str, Any] = {}
    brain_raw = {"total_items": 0, "json_ld_count": 0, "rendered_items_count": 0, "last_synced_at": None}
    dm_row: dict[str, Any] = {}
    latest_crawl_row: dict[str, Any] = {}
    with repo.cursor(conn) as cur:
        cur.execute("SELECT * FROM v_site_health_signals WHERE site_id = %s::uuid LIMIT 1", (sid,))
        r = cur.fetchone()
        if r:
            sig = dict(r)
        cur.execute(
            """
            SELECT COUNT(*) FILTER (WHERE COALESCE(slug, '') <> 'llms.txt'
                                      AND url !~* '/(category|tag|author)(/|$)'
                                      AND url !~* '/page/[0-9]+(/|$)')::int AS total_items,
                   COUNT(*) FILTER (WHERE COALESCE(slug, '') <> 'llms.txt'
                                      AND url !~* '/(category|tag|author)(/|$)'
                                      AND url !~* '/page/[0-9]+(/|$)'
                                      AND json_ld IS NOT NULL
                                      AND json_ld::text NOT IN ('null', '[]', '{}'))::int AS json_ld_count,
                   COUNT(*) FILTER (WHERE COALESCE(slug, '') <> 'llms.txt'
                                      AND rendered_at IS NOT NULL)::int AS rendered_items_count,
                   MAX(last_synced_at) FILTER (WHERE COALESCE(slug, '') <> 'llms.txt') AS last_synced_at
              FROM site_brain_items
             WHERE site_id = %s::uuid
            """,
            (sid,),
        )
        br = cur.fetchone()
        if br:
            brain_raw = dict(br)
        cur.execute(
            """
            SELECT boostrank_authority, authority_status, referring_domains,
                   dofollow_referring_domains, active_backlinks, lost_backlinks,
                   broken_target_links, computed_at
              FROM domain_metrics
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND is_target_site = TRUE
             LIMIT 1
            """,
            (sid, tid),
        )
        dr = cur.fetchone()
        if dr:
            dm_row = dict(dr)
        cur.execute(
            """
            SELECT source_type, snapshot_id, status, completed_at
              FROM link_sources
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
             ORDER BY started_at DESC
             LIMIT 1
            """,
            (sid, tid),
        )
        lc = cur.fetchone()
        if lc:
            latest_crawl_row = dict(lc)

    # 2. Subsystem read-only summaries (all tenant/site scoped)
    prov = _safe_call(
        lambda: provenance.get_site_provenance_summary(sid, tenant_id=tid, conn=conn),
        {"open_gaps": [], "latest_fetches": {}, "rendered_items_count": 0},
        conn=conn,
    )
    ops_counts = _safe_call(
        lambda: _query_ops_counts(sid, tid, conn=conn),
        {"open_gaps_critical": 0, "blocked_24h": 0, "quota_exceeded_24h": 0},
        conn=conn,
    )
    vis = _safe_call(
        lambda: visibility_reporting.get_visibility_summary(sid, tid, days=eff_days, conn=conn),
        {"gsc": {}, "searxng_proxy": {}},
        conn=conn,
    )
    rq = _safe_call(lambda: render_queue.get_render_summary(sid, tid, conn=conn), {}, conn=conn)
    acc = _safe_call(lambda: a11y.get_accessibility_summary(sid, tid, days=eff_days, conn=conn), {}, conn=conn)
    tel_cfg = _safe_call(lambda: rum.get_site_telemetry_config(sid, tid, conn=conn), {}, conn=conn)
    rum_sum = _safe_call(lambda: rum.get_rum_summary(sid, tid, days=eff_days, conn=conn), {}, conn=conn)
    geo_sum = _safe_call(lambda: geo_reporting.get_geo_probe_summary(sid, tid, days=eff_days, conn=conn), {}, conn=conn)

    # Section 1: site_brain
    brain_total = int(brain_raw.get("total_items") or 0)
    sec_site_brain = _section(
        status="ok" if brain_total > 0 else "unverified",
        source_key="cms_api" if site.get("platform_adapter") != "custom" else "raw_html_probe",
        reliability_label="authoritative",
        measured_at=_iso(brain_raw.get("last_synced_at")),
        caveat="Raw synced items count excludes llms.txt and archives; rendered_items_count is proxy evidence only.",
        data={
            "total_items": brain_total,
            "json_ld_count": int(brain_raw.get("json_ld_count") or 0),
            "rendered_items_count": int(brain_raw.get("rendered_items_count") or 0),
            "rendered_reliability_label": "proxy",
        },
    )

    # Section 2: audits (pure score_health; raw AEO findings preserved)
    health = correlate.score_health(sig) if sig else {}
    aeo_failed = bool(sig.get("aeo_probe_failed"))
    aeo_score = None if aeo_failed else _num((health.get("subscores") or {}).get("crawl_aeo"))
    plan_present = sig.get("plan_created_at") is not None
    cro_score = _num(sig.get("latest_cro_score"))
    has_audit_ok = bool(health.get("unified_score") is not None or aeo_score is not None or plan_present or cro_score is not None)
    sec_audits = _section(
        status="ok" if has_audit_ok else "unverified",
        source_key="raw_html_probe",
        reliability_label="authoritative" if (aeo_score is not None or plan_present) else "proxy",
        measured_at=_iso(
            health.get("live_audit_at")
            or sig.get("live_openaeo_at")
            or sig.get("live_aeo_at")
            or sig.get("weekly_audited_at")
            or sig.get("plan_created_at")
        ),
        caveat="Raw-HTML AEO findings are authoritative for non-JS AI crawlers and are preserved even when rendered DOM exists.",
        data={
            "unified_score": _num(health.get("unified_score")),
            "unified_grade": health.get("unified_grade") or "unverified",
            "coverage_pct": _num(health.get("coverage_pct")),
            "aeo_score": aeo_score,
            "aeo_probe_failed": aeo_failed,
            "p0_count": int(sig.get("p0_count") or 0) if plan_present else None,
            "p1_count": int(sig.get("p1_count") or 0) if plan_present else None,
            "p2_count": int(sig.get("p2_count") or 0) if plan_present else None,
            "blockers": [str(b)[:200] for b in (health.get("blockers") or [])[:15]],
            "cro": {
                "source_key": "crawl4ai_render",
                "reliability_label": "proxy" if cro_score is not None else "unverified",
                "overall_score": cro_score,
                "measured_at": _iso(sig.get("latest_cro_at")),
            },
        },
    )

    # Section 3: cwv (strict Lab vs CrUX separation from DB evidence)
    lab_block, crux_block, cwv_at = _extract_cwv_blocks(sig)
    cwv_ok = lab_block["status"] == "ok" or crux_block["status"] == "ok"
    sec_cwv = _section(
        status="ok" if cwv_ok else "unverified",
        source_key="psi_lighthouse" if lab_block["status"] == "ok" else ("crux_field" if crux_block["status"] == "ok" else None),
        reliability_label="authoritative",
        measured_at=cwv_at,
        caveat="PSI Lab (Lighthouse) and CrUX Field are strictly separated and never merged with each other or with first-party RUM.",
        data={
            "lab": lab_block,
            "crux_field": crux_block,
        },
    )

    # Section 4: backlinks (Boost&Rank Authority [proxy])
    bl_has_row = bool(dm_row)
    auth_status = str(dm_row.get("authority_status") or "insufficient_graph")
    auth_val = None if auth_status == "insufficient_graph" else _num(dm_row.get("boostrank_authority"))
    sec_backlinks = _section(
        status="ok" if bl_has_row else "unverified",
        source_key="first_party_backlinks",
        reliability_label="proxy",
        measured_at=_iso(dm_row.get("computed_at")),
        caveat="Boost&Rank Authority is a focused first-party proxy graph — NOT global Ahrefs DR, Moz DA, or Majestic TF.",
        data={
            "label": "Boost&Rank Authority",
            "boostrank_authority": auth_val,
            "authority_status": auth_status,
            "referring_domains": int(dm_row.get("referring_domains") or 0) if bl_has_row else None,
            "dofollow_referring_domains": int(dm_row.get("dofollow_referring_domains") or 0) if bl_has_row else None,
            "active_backlinks": int(dm_row.get("active_backlinks") or 0) if bl_has_row else None,
            "lost_backlinks": int(dm_row.get("lost_backlinks") or 0) if bl_has_row else None,
            "broken_target_links": int(dm_row.get("broken_target_links") or 0) if bl_has_row else None,
            "latest_crawl": (
                {
                    "source_type": latest_crawl_row.get("source_type"),
                    "snapshot_id": latest_crawl_row.get("snapshot_id"),
                    "status": latest_crawl_row.get("status"),
                    "completed_at": _iso(latest_crawl_row.get("completed_at")),
                }
                if latest_crawl_row
                else None
            ),
        },
    )

    # Section 5: visibility (strict GSC authoritative vs SearXNG proxy separation)
    gsc = vis.get("gsc") if isinstance(vis.get("gsc"), dict) else {}
    sx = vis.get("searxng_proxy") if isinstance(vis.get("searxng_proxy"), dict) else {}
    gsc_ok = int(gsc.get("queries_count") or 0) > 0
    sx_ok = int(sx.get("proxy_snapshots") or 0) > 0
    sec_visibility = _section(
        status="ok" if (gsc_ok or sx_ok) else "unverified",
        source_key="gsc_query_analytics" if gsc_ok else ("searxng_visibility" if sx_ok else None),
        reliability_label="authoritative" if gsc_ok else "proxy",
        measured_at=gsc.get("latest_date") or sx.get("latest_observed_at"),
        caveat="GSC is authoritative (~2d lag, omits zero-impression queries). SearXNG merged order is PROXY ONLY, NOT true Google rank.",
        data={
            "gsc": {
                "status": "ok" if gsc_ok else "unverified",
                "source_key": "gsc_query_analytics",
                "reliability_label": "authoritative" if gsc_ok else "unverified",
                "queries_count": int(gsc.get("queries_count") or 0),
                "clicks": int(gsc.get("clicks") or 0) if gsc_ok else None,
                "impressions": int(gsc.get("impressions") or 0) if gsc_ok else None,
                "weighted_ctr": _num(gsc.get("weighted_ctr")) if gsc_ok else None,
                "weighted_position": _num(gsc.get("weighted_position")) if gsc_ok else None,
                "position_delta": _num(gsc.get("position_delta")) if gsc_ok else None,
                "bucket_counts": gsc.get("bucket_counts") if gsc_ok else None,
                "latest_date": gsc.get("latest_date"),
            },
            "searxng_proxy": {
                "status": "ok" if sx_ok else "unverified",
                "source_key": "searxng_visibility",
                "reliability_label": "proxy" if sx_ok else "unverified",
                "proxy_snapshots": int(sx.get("proxy_snapshots") or 0),
                "unverified_snapshots": int(sx.get("unverified_snapshots") or 0),
                "site_found_count": int(sx.get("site_found_count") or 0) if sx_ok else None,
                "visibility_rate_pct": _num(sx.get("visibility_rate_pct")) if sx_ok else None,
                "brand_mention_rate_pct": _num(sx.get("brand_mention_rate_pct")) if sx_ok else None,
                "avg_proxy_rank": _num(sx.get("avg_proxy_rank")) if sx_ok else None,
                "latest_observed_at": sx.get("latest_observed_at"),
            },
        },
    )

    # Section 6: rendering_accessibility (STRICT ALLOWLIST — NEVER copy rum_write_key or rum_allowed_origins!)
    rq_counts = rq.get("queue_counts") if isinstance(rq.get("queue_counts"), dict) else {}
    rq_ok = bool(sum(int(v or 0) for v in rq_counts.values()) > 0 or int(rq.get("rendered_site_brain_items") or 0) > 0)
    a11y_ok = int(acc.get("ok_audits") or 0) > 0
    clarity_safe = {
        "source_key": "clarity",
        "reliability_label": "proxy",
        "clarity_enabled": bool(tel_cfg.get("clarity_enabled")),
        "clarity_project_id": tel_cfg.get("clarity_project_id"),
        "clarity_consent_required": bool(tel_cfg.get("clarity_consent_required", True)),
        "clarity_install_status": str(tel_cfg.get("clarity_install_status") or "not_configured"),
        "clarity_verified_at": _iso(tel_cfg.get("clarity_verified_at")),
        "rum_enabled": bool(tel_cfg.get("rum_enabled")),
    }
    clarity_ok = clarity_safe["clarity_install_status"] != "not_configured"
    sec_render_a11y = _section(
        status="ok" if (rq_ok or a11y_ok or clarity_ok) else "unverified",
        source_key="crawl4ai_render" if rq_ok else ("axe_accessibility" if a11y_ok else ("clarity" if clarity_ok else None)),
        reliability_label="proxy",
        measured_at=acc.get("last_ok_at") or clarity_safe["clarity_verified_at"],
        caveat="Rendered DOM is proxy only. axe-core is a PARTIAL automated check and does NOT establish full WCAG compliance. Clarity stores install metadata only.",
        data={
            "render_queue": {
                "status": "ok" if rq_ok else "unverified",
                "source_key": "crawl4ai_render",
                "reliability_label": "proxy" if rq_ok else "unverified",
                "queue_counts": rq_counts,
                "rendered_site_brain_items": int(rq.get("rendered_site_brain_items") or 0),
            },
            "accessibility": {
                "status": "ok" if a11y_ok else "unverified",
                "source_key": "axe_accessibility",
                "reliability_label": "proxy" if a11y_ok else "unverified",
                "ok_audits": int(acc.get("ok_audits") or 0),
                "unverified_audits": int(acc.get("unverified_audits") or 0),
                "critical_total": int(acc.get("critical_total") or 0) if a11y_ok else None,
                "serious_total": int(acc.get("serious_total") or 0) if a11y_ok else None,
                "moderate_total": int(acc.get("moderate_total") or 0) if a11y_ok else None,
                "minor_total": int(acc.get("minor_total") or 0) if a11y_ok else None,
                "last_ok_at": acc.get("last_ok_at"),
            },
            "clarity": clarity_safe,
        },
    )

    # Section 7: rum (first-party authoritative, strictly separate from PSI Lab & CrUX)
    rum_total = int(rum_sum.get("total_events") or 0)
    sec_rum = _section(
        status="ok" if rum_total > 0 else "unverified",
        source_key="first_party_rum",
        reliability_label="authoritative",
        measured_at=None,
        caveat="First-party real-user field telemetry (p75 requires >= 20 samples); strictly distinct from PSI Lab and CrUX Field.",
        data={
            "total_events": rum_total,
            "min_samples_for_p75": int(rum_sum.get("min_samples_for_p75") or 20),
            "metrics": rum_sum.get("metrics") or {},
            "slowest_lcp_paths": list(rum_sum.get("slowest_lcp_paths") or [])[:10],
        },
    )

    # Section 8: geo_probes (LLM-assisted proxy)
    geo_valid = int(geo_sum.get("valid_probes") or 0)
    sec_geo = _section(
        status="ok" if geo_valid > 0 else "unverified",
        source_key="geo_llm_probe",
        reliability_label="proxy",
        measured_at=None,
        caveat="LLM-assisted GEO visibility proxy ONLY — NOT ChatGPT, Perplexity, or Google AI Overview consumer citation telemetry.",
        data={
            "total_probes": int(geo_sum.get("total_probes") or 0),
            "valid_probes": geo_valid,
            "unverified_probes": int(geo_sum.get("unverified_probes") or 0),
            "branded": geo_sum.get("branded") or {},
            "non_branded": geo_sum.get("non_branded") or {},
            "top_cited_domains": list(geo_sum.get("top_cited_domains") or [])[:10],
            "rejected_citations_total": int(geo_sum.get("rejected_citations_total") or 0),
            "injection_detected_count": int(geo_sum.get("injection_detected_count") or 0),
        },
    )

    sections = {
        "site_brain": sec_site_brain,
        "audits": sec_audits,
        "cwv": sec_cwv,
        "backlinks": sec_backlinks,
        "visibility": sec_visibility,
        "rendering_accessibility": sec_render_a11y,
        "rum": sec_rum,
        "geo_probes": sec_geo,
    }
    verified_cnt = sum(1 for k in SECTION_ORDER if sections[k]["status"] == "ok")
    unverified_cnt = len(SECTION_ORDER) - verified_cnt
    overall_status = "complete" if verified_cnt == len(SECTION_ORDER) else ("partial" if verified_cnt > 0 else "unverified")

    open_gaps = list(prov.get("open_gaps") or [])
    payload: dict[str, Any] = _jsonable({
        "report_version": REPORT_VERSION,
        "site": {
            "site_id": sid,
            "tenant_id": tid,
            "domain": site.get("domain"),
            "canonical_host": site.get("canonical_host"),
            "platform_adapter": site.get("platform_adapter"),
            "parent_domain": site.get("parent_domain"),
        },
        "window_days": eff_days,
        "generated_at": now_dt.isoformat(),
        "overall_status": overall_status,
        "verified_sections_count": verified_cnt,
        "unverified_sections_count": unverified_cnt,
        "open_gaps_count": len(open_gaps),
        "provenance_summary": {
            "open_gaps": open_gaps,
            "open_gaps_critical": ops_counts["open_gaps_critical"],
            "blocked_24h": ops_counts["blocked_24h"],
            "quota_exceeded_24h": ops_counts["quota_exceeded_24h"],
        },
        "sections": sections,
    })
    max_bytes = int(reporting_config()["max_payload_bytes"])
    payload = _truncate_report_payload(payload, max_bytes)
    payload["payload_sha256"] = _canonical_sha256(payload)
    return payload


def extract_metric_observation(
    report: dict[str, Any],
    metric_key: str,
) -> tuple[float | None, str | None, str]:
    """Return ``(value, source_key, reliability_label)`` for any of the 27 verified or 3 ops metrics."""
    sec = report.get("sections") or {}
    aud = (sec.get("audits") or {}).get("data") or {}
    cro = aud.get("cro") if isinstance(aud.get("cro"), dict) else {}
    cwv_d = (sec.get("cwv") or {}).get("data") or {}
    lab = cwv_d.get("lab") if isinstance(cwv_d.get("lab"), dict) else {}
    crux = cwv_d.get("crux_field") if isinstance(cwv_d.get("crux_field"), dict) else {}
    bl = (sec.get("backlinks") or {}).get("data") or {}
    vis_d = (sec.get("visibility") or {}).get("data") or {}
    gsc = vis_d.get("gsc") if isinstance(vis_d.get("gsc"), dict) else {}
    sx = vis_d.get("searxng_proxy") if isinstance(vis_d.get("searxng_proxy"), dict) else {}
    ra = (sec.get("rendering_accessibility") or {}).get("data") or {}
    acc = ra.get("accessibility") if isinstance(ra.get("accessibility"), dict) else {}
    rum_d = (sec.get("rum") or {}).get("data") or {}
    rum_m = rum_d.get("metrics") if isinstance(rum_d.get("metrics"), dict) else {}
    geo_d = (sec.get("geo_probes") or {}).get("data") or {}
    nb = geo_d.get("non_branded") if isinstance(geo_d.get("non_branded"), dict) else {}
    prov_s = report.get("provenance_summary") or {}

    def _rum_val(name: str) -> float | None:
        m = rum_m.get(name) if isinstance(rum_m.get(name), dict) else {}
        return _num(m.get("p75")) if m.get("sample_status") == "sufficient" else None

    mapping: dict[str, tuple[float | None, str | None, str]] = {
        "health.unified_score": (_num(aud.get("unified_score")), "raw_html_probe", "authoritative"),
        "audits.aeo_score": (None if aud.get("aeo_probe_failed") else _num(aud.get("aeo_score")), "raw_html_probe", "authoritative"),
        "audits.p0_count": (_num(aud.get("p0_count")), "raw_html_probe", "authoritative"),
        "audits.p1_count": (_num(aud.get("p1_count")), "raw_html_probe", "authoritative"),
        "audits.p2_count": (_num(aud.get("p2_count")), "raw_html_probe", "authoritative"),
        "audits.cro_overall_score": (_num(cro.get("overall_score")), "crawl4ai_render", "proxy"),
        "cwv.lab_lcp_ms": (_num(lab.get("lcp_ms")) if lab.get("status") == "ok" else None, "psi_lighthouse", "authoritative"),
        "cwv.lab_cls": (_num(lab.get("cls")) if lab.get("status") == "ok" else None, "psi_lighthouse", "authoritative"),
        "cwv.lab_perf": (_num(lab.get("perf")) if lab.get("status") == "ok" else None, "psi_lighthouse", "authoritative"),
        "cwv.crux_lcp_ms": (_num(crux.get("lcp_ms")) if crux.get("status") == "ok" else None, "crux_field", "authoritative"),
        "cwv.crux_inp_ms": (_num(crux.get("inp_ms")) if (crux.get("status") == "ok" and crux.get("inp_status") != "crux_no_data") else None, "crux_field", "authoritative"),
        "cwv.crux_cls": (_num(crux.get("cls")) if crux.get("status") == "ok" else None, "crux_field", "authoritative"),
        "backlinks.boostrank_authority": (None if bl.get("authority_status") == "insufficient_graph" else _num(bl.get("boostrank_authority")), "first_party_backlinks", "proxy"),
        "backlinks.referring_domains": (_num(bl.get("referring_domains")), "first_party_backlinks", "proxy"),
        "backlinks.active_backlinks": (_num(bl.get("active_backlinks")), "first_party_backlinks", "proxy"),
        "backlinks.lost_backlinks": (_num(bl.get("lost_backlinks")), "first_party_backlinks", "proxy"),
        "visibility.gsc_clicks": (_num(gsc.get("clicks")) if gsc.get("status") == "ok" else None, "gsc_query_analytics", "authoritative"),
        "visibility.gsc_impressions": (_num(gsc.get("impressions")) if gsc.get("status") == "ok" else None, "gsc_query_analytics", "authoritative"),
        "visibility.gsc_weighted_position": (_num(gsc.get("weighted_position")) if gsc.get("status") == "ok" else None, "gsc_query_analytics", "authoritative"),
        "visibility.searxng_visibility_pct": (_num(sx.get("visibility_rate_pct")) if sx.get("status") == "ok" else None, "searxng_visibility", "proxy"),
        "a11y.critical_total": (_num(acc.get("critical_total")) if acc.get("status") == "ok" else None, "axe_accessibility", "proxy"),
        "a11y.serious_total": (_num(acc.get("serious_total")) if acc.get("status") == "ok" else None, "axe_accessibility", "proxy"),
        "rum.lcp_p75": (_rum_val("LCP"), "first_party_rum", "authoritative"),
        "rum.inp_p75": (_rum_val("INP"), "first_party_rum", "authoritative"),
        "rum.cls_p75": (_rum_val("CLS"), "first_party_rum", "authoritative"),
        "geo.non_branded_mention_rate_pct": (_num(nb.get("mention_rate_pct")) if int(nb.get("probes") or 0) > 0 else None, "geo_llm_probe", "proxy"),
        "geo.non_branded_citation_rate_pct": (_num(nb.get("citation_rate_pct")) if int(nb.get("probes") or 0) > 0 else None, "geo_llm_probe", "proxy"),
        "ops.open_gaps_critical": (_num(prov_s.get("open_gaps_critical")), None, "unverified"),
        "ops.source_blocked_24h": (_num(prov_s.get("blocked_24h")), None, "unverified"),
        "ops.source_quota_exceeded_24h": (_num(prov_s.get("quota_exceeded_24h")), None, "unverified"),
    }
    if metric_key not in mapping:
        raise ValueError(f"unknown metric_key: {metric_key}")
    val, src, rel = mapping[metric_key]
    if val is None and metric_key in VERIFIED_METRIC_CATALOG:
        return None, src, "unverified"
    return val, src, rel


def extract_trend_points(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract only measured, sufficient, non-null verified trend points (authoritative/proxy)."""
    out: list[dict[str, Any]] = []
    measured_fallback = report.get("generated_at")
    for metric_key, meta in VERIFIED_METRIC_CATALOG.items():
        val, src, rel = extract_metric_observation(report, metric_key)
        if val is None or rel not in ("authoritative", "proxy"):
            continue
        out.append({
            "metric_key": metric_key,
            "metric_value": float(val),
            "source_key": src or meta["source_key"],
            "reliability_label": rel,
            "measured_at": measured_fallback,
        })
    return out


def create_site_snapshot(
    site_id: str,
    *,
    tenant_id: str | None = None,
    snapshot_kind: str = "daily",
    days: int = TREND_WINDOW_DAYS,
    report_date: dt.date | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Build and idempotently persist a ``report_snapshots`` row (+ verified trend points at days=28)."""
    kind = str(snapshot_kind or "daily").strip().lower()
    if kind not in ("daily", "weekly", "manual"):
        raise ValueError(f"invalid snapshot_kind: {snapshot_kind}")
    eff_days = int(days)
    if kind in ("daily", "weekly") and eff_days != TREND_WINDOW_DAYS:
        raise ValueError(f"{kind} snapshots require canonical days={TREND_WINDOW_DAYS}")

    report = build_site_report(site_id, tenant_id=tenant_id, days=eff_days, conn=conn)
    if not report:
        raise LookupError("Unknown or inactive site")
    r_date = report_date or dt.datetime.now(dt.timezone.utc).date()
    sid = str(report["site"]["site_id"])
    tid = str(report["site"]["tenant_id"])

    snap = repo.upsert_report_snapshot(
        tenant_id=tid,
        site_id=sid,
        report_date=r_date,
        snapshot_kind=kind,
        report_version=report["report_version"],
        overall_status=report["overall_status"],
        verified_sections_count=report["verified_sections_count"],
        unverified_sections_count=report["unverified_sections_count"],
        open_gaps_count=report["open_gaps_count"],
        payload_json=report,
        payload_sha256=report["payload_sha256"],
        conn=conn,
    )
    trend_written = 0
    if eff_days == TREND_WINDOW_DAYS:
        points = extract_trend_points(report)
        trend_written = repo.upsert_trend_points(
            snapshot_id=snap["snapshot_id"],
            tenant_id=tid,
            site_id=sid,
            report_date=r_date,
            points=points,
            conn=conn,
        )
    return {
        "snapshot": snap,
        "trend_points_written": trend_written,
        "trend_points_skipped_non_canonical_window": eff_days != TREND_WINDOW_DAYS,
    }


def compute_trend_delta(
    site_id: str,
    tenant_id: str,
    metric_key: str,
    *,
    window_days: int = 7,
    as_of_date: dt.date | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Compute real delta vs bounded lookback baseline; never invent synthetic trend points."""
    win = max(1, min(90, int(window_days)))
    lookback = max(win, 14)
    with repo.cursor(conn) as cur:
        if as_of_date is not None:
            cur.execute(
                """
                SELECT report_date, metric_value, reliability_label, source_key
                  FROM report_trend_points
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                   AND metric_key = %s
                   AND report_date <= %s
                 ORDER BY report_date DESC
                 LIMIT 1
                """,
                (str(site_id), str(tenant_id), str(metric_key), as_of_date),
            )
        else:
            cur.execute(
                """
                SELECT report_date, metric_value, reliability_label, source_key
                  FROM report_trend_points
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                   AND metric_key = %s
                 ORDER BY report_date DESC
                 LIMIT 1
                """,
                (str(site_id), str(tenant_id), str(metric_key)),
            )
        latest = cur.fetchone()
        if not latest:
            return {
                "metric_key": str(metric_key),
                "window_days": win,
                "trend_status": "insufficient_history",
                "latest_date": None,
                "latest_value": None,
                "baseline_date": None,
                "baseline_value": None,
                "delta": None,
                "pct_change": None,
            }

        target_date = latest["report_date"] - dt.timedelta(days=win)
        floor_date = target_date - dt.timedelta(days=lookback)
        cur.execute(
            """
            SELECT report_date, metric_value
              FROM report_trend_points
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND metric_key = %s
               AND report_date BETWEEN %s AND %s
             ORDER BY report_date DESC
             LIMIT 1
            """,
            (str(site_id), str(tenant_id), str(metric_key), floor_date, target_date),
        )
        baseline = cur.fetchone()

    latest_val = float(latest["metric_value"])
    if not baseline:
        return {
            "metric_key": str(metric_key),
            "window_days": win,
            "trend_status": "insufficient_history",
            "latest_date": latest["report_date"].isoformat(),
            "latest_value": latest_val,
            "baseline_date": None,
            "baseline_value": None,
            "delta": None,
            "pct_change": None,
        }

    base_val = float(baseline["metric_value"])
    delta = round(latest_val - base_val, 4)
    pct_change = round(100.0 * (latest_val - base_val) / abs(base_val), 2) if base_val != 0 else None
    return {
        "metric_key": str(metric_key),
        "window_days": win,
        "trend_status": "ok",
        "latest_date": latest["report_date"].isoformat(),
        "latest_value": latest_val,
        "baseline_date": baseline["report_date"].isoformat(),
        "baseline_value": base_val,
        "delta": delta,
        "pct_change": pct_change,
    }


__all__ = [
    "build_site_report",
    "compute_trend_delta",
    "create_site_snapshot",
    "extract_metric_observation",
    "extract_trend_points",
]
