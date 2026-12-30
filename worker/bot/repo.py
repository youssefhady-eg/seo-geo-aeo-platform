"""Postgres repositories for the bot layer (parameterized SQL, no credential exposure)."""
from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from typing import Any

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from worker.bot.sanitize import clean_aliases, normalize_domain, strip_invisible
from worker.urls import normalize_domain as _normalize_domain

PRICE_RE = re.compile(
    r"(?:[$€£¥₹]\s*\d[\d,.]*"
    r"(?:\s*(?:[KMB](?![A-Za-z])|ألف|آلاف|مليون|ملايين|مليار|مليارات))?|"
    r"\d[\d,.]*"
    r"(?:\s*(?:[KMB](?![A-Za-z])|ألف|آلاف|مليون|ملايين|مليار|مليارات))?"
    r"\s*(?:EGP|USD|EUR|GBP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD|"
    r"جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل)|"
    r"\b(?:EGP|USD|EUR|GBP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD)\s*"
    r"\d[\d,.]*"
    r"(?:\s*(?:[KMB](?![A-Za-z])|ألف|آلاف|مليون|ملايين|مليار|مليارات))?)",
    re.I,
)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


@contextmanager
def _cursor(conn=None):
    own = conn is None
    c = psycopg2.connect("") if own else conn
    try:
        with c.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        if own:
            c.commit()
    except Exception:
        if own:
            c.rollback()
        raise
    finally:
        if own:
            c.close()


def _market(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("market_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}
    return {}


def _site_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    market = _market(row)
    out["market_json"] = market
    aliases = market.get("aliases") if isinstance(market.get("aliases"), list) else []
    out["aliases"] = clean_aliases(aliases)
    out["has_site_credentials"] = bool(row.get("has_site_credentials"))
    out["has_site_google_creds"] = bool(row.get("has_site_google_creds"))
    return out


def extract_prices(text: str | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in PRICE_RE.finditer(strip_invisible(text or "")):
        val = re.sub(r"\s+", " ", match.group(0)).strip().rstrip(".,;:،").strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            found.append(val)
    return found


def _extract_price_snippet(text: str, max_len: int = 120) -> str:
    """Return compact whitespace-collapsed context around the first price match."""
    cleaned = re.sub(r"\s+", " ", strip_invisible(text or "")).strip()
    match = PRICE_RE.search(cleaned)
    if not match:
        return ""
    start = max(0, match.start() - 50)
    end = min(len(cleaned), match.end() + 50)
    snippet = re.sub(r"\s+", " ", cleaned[start:end]).strip()
    if max_len and len(snippet) > max_len:
        snippet = snippet[:max_len].strip()
    return snippet


def get_latest_cro_audit(site_id: str, conn=None) -> dict[str, Any] | None:
    """Return the latest stored valid CRO/UX audit row for a site (read-only)."""
    if not site_id:
        return None
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT created_at, url, url_canonical, audit_status, overall_score,
                   cta_score, ux_score, mobile_score, trust_score,
                   dom_metrics, vision_findings, action_plan_md
              FROM cro_ux_audits
             WHERE site_id = %s::uuid AND audit_status = 'ok'
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (str(site_id),),
        )
        row = cur.fetchone()
    if not row:
        return None
    data = dict(row)
    created_at = data.get("created_at")
    data["created_at"] = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or "")
    if not isinstance(data.get("dom_metrics"), dict):
        data["dom_metrics"] = {}
    if not isinstance(data.get("vision_findings"), dict):
        data["vision_findings"] = {}
    return data


def _cwv_status(lcp: Any, inp: Any, cls: Any) -> str:
    """Map CWV metrics to search_cwv_metrics' allowed status vocabulary."""
    vals = {}
    for key, raw in (("lcp", lcp), ("inp", inp), ("cls", cls)):
        try:
            vals[key] = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            vals[key] = None
    lcp_v, inp_v, cls_v = vals["lcp"], vals["inp"], vals["cls"]
    if (lcp_v is not None and lcp_v > 4000) or (inp_v is not None and inp_v > 500) or (cls_v is not None and cls_v > 0.25):
        return "poor"
    if (lcp_v is not None and lcp_v >= 2500) or (inp_v is not None and inp_v >= 200) or (cls_v is not None and cls_v >= 0.1):
        return "needs_improvement"
    return "good"


def is_viewer(user: dict[str, Any] | None) -> bool:
    """Return True strictly for non-platform-admin viewer accounts."""
    u = user or {}
    return str(u.get("role") or "").strip().lower() == "viewer" and not bool(u.get("is_platform_admin"))


def _weekly_cwv_rows(cur, site_id: str, domain: str = "") -> list[dict[str, Any]]:
    """Fallback CWV source: latest weekly_audit_reports findings.cwv / columns."""
    cur.execute(
        """
        SELECT audit_id::text AS audit_id, audited_at, cwv_performance_score,
               cwv_lcp_ms, cwv_cls, findings
          FROM weekly_audit_reports
         WHERE site_id = %s::uuid
         ORDER BY audited_at DESC, audit_id DESC
         LIMIT 1
        """,
        (str(site_id),),
    )
    row = cur.fetchone()
    if not row:
        return []
    findings = row.get("findings")
    if isinstance(findings, str):
        try:
            findings = json.loads(findings)
        except Exception:
            findings = {}
    if not isinstance(findings, dict):
        findings = {}
    cwv = findings.get("cwv") if isinstance(findings.get("cwv"), dict) else {}
    crux = cwv.get("crux") if isinstance(cwv.get("crux"), dict) else {}
    lab = cwv.get("lab") if isinstance(cwv.get("lab"), dict) else {}

    def _num(value: Any) -> Any:
        if value is None:
            return None
        try:
            f = float(value)
            return int(f) if f.is_integer() else f
        except (TypeError, ValueError):
            return None

    psi_status = str(cwv.get("psi_status") or "ok").strip().lower()
    psi_ok = psi_status == "ok"

    lab_lcp = (_num(lab.get("lcp_ms")) if lab.get("lcp_ms") is not None else _num(row.get("cwv_lcp_ms"))) if psi_ok else None
    lab_inp = _num(lab.get("inp_ms")) if psi_ok else None
    lab_cls = (_num(lab.get("cls")) if lab.get("cls") is not None else _num(row.get("cwv_cls"))) if psi_ok else None
    lab_tbt = _num(lab.get("tbt_ms")) if psi_ok else None
    lab_ttfb = _num(lab.get("ttfb_ms")) if psi_ok else None
    lab_perf = (_num(lab.get("perf")) if lab.get("perf") is not None else _num(row.get("cwv_performance_score"))) if psi_ok else None

    raw_crux_inp = _num(crux.get("inp_ms"))
    inp_status = str(crux.get("inp_status") or ("ok" if raw_crux_inp is not None else "crux_no_data")).strip().lower()
    crux_lcp = _num(crux.get("lcp_ms"))
    crux_inp = None if inp_status == "crux_no_data" else raw_crux_inp
    crux_cls = _num(crux.get("cls"))

    has_any_metric = any(
        v is not None
        for v in (lab_lcp, lab_cls, lab_inp, lab_tbt, lab_ttfb, lab_perf, crux_lcp, crux_cls, crux_inp)
    )
    if psi_ok and not has_any_metric:
        return []

    has_crux = any(v is not None for v in (crux_lcp, crux_inp, crux_cls))
    if not psi_ok and not has_crux:
        cwv_status = "unverified"
    elif not psi_ok:
        cwv_status = _cwv_status(crux_lcp, crux_inp, crux_cls)
    else:
        status_rank = {"good": 0, "needs_improvement": 1, "poor": 2}
        lab_status = _cwv_status(lab_lcp, None, lab_cls)
        crux_status = _cwv_status(crux_lcp, crux_inp, crux_cls) if has_crux else "good"
        cwv_status = max((lab_status, crux_status), key=lambda s: status_rank.get(s, 0))

    lcp_summary = (lab_lcp if lab_lcp is not None else crux_lcp) if psi_ok else crux_lcp
    cls_summary = (lab_cls if lab_cls is not None else crux_cls) if psi_ok else crux_cls
    # Never fall back CrUX/summary INP to Lighthouse lab INP.
    inp_summary = crux_inp

    audited_at = row.get("audited_at")
    metric_date = audited_at.date() if hasattr(audited_at, "date") else audited_at
    return [{
        "metric_id": None,
        "url": domain or "",
        "metric_date": metric_date,
        "cwv_lcp_ms": lcp_summary,
        "cwv_inp_ms": inp_summary,
        "cwv_cls": cls_summary,
        "cwv_status": cwv_status,
        "cwv_psi_status": psi_status,
        "cwv_has_split": True,
        "cwv_source": "weekly_audit_reports",
        "audit_id": row.get("audit_id"),
        "cwv_performance_score": _num(row.get("cwv_performance_score")) if psi_ok else None,
        "cwv_lab_lcp_ms": lab_lcp,
        "cwv_lab_inp_ms": lab_inp,
        "cwv_lab_cls": lab_cls,
        "cwv_lab_tbt_ms": lab_tbt,
        "cwv_lab_ttfb_ms": lab_ttfb,
        "cwv_lab_perf": lab_perf,
        "cwv_crux_lcp_ms": crux_lcp,
        "cwv_crux_inp_ms": crux_inp,
        "cwv_crux_cls": crux_cls,
        "cwv_crux_inp_status": inp_status,
        "cwv_crux_overall_category": crux.get("overall_category"),
    }]


def get_user_by_telegram(telegram_user_id: int, conn=None) -> dict[str, Any] | None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT user_id::text AS user_id, tenant_id::text AS tenant_id,
                   telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin
              FROM users
             WHERE telegram_user_id = %s AND is_active
             ORDER BY created_at
             LIMIT 1
            """,
            (int(telegram_user_id),),
        )
        row = cur.fetchone()
        return dict(row) if row else None


_SITE_SELECT = """
    SELECT s.site_id::text AS site_id, s.domain, s.tenant_id::text AS tenant_id,
           s.platform_adapter, s.niche, s.canonical_host, s.gsc_property, s.ga4_property_id,
           s.en_enabled, s.ar_enabled, s.ar_dialect, s.parent_domain, s.market_json,
           s.monthly_post_quota, s.monthly_token_cap, s.tokens_used_current_month,
           COALESCE(sr.has_site_credentials, false) AS has_site_credentials,
           COALESCE(sr.has_site_google_creds, false) AS has_site_google_creds,
           COALESCE(sr.gsc_ready, false) AS gsc_ready,
           COALESCE(sr.ga4_ready, false) AS ga4_ready,
           COALESCE(sr.bing_ready, false) AS bing_ready,
           COALESCE(sr.gsc_property_set, false) AS gsc_property_set,
           COALESCE(sr.ga4_property_set, false) AS ga4_property_set,
           sr.latest_gsc_sync
      FROM sites s
      LEFT JOIN v_site_search_readiness sr ON sr.site_id = s.site_id
"""


def get_permitted_sites(user: dict[str, Any], conn=None) -> list[dict[str, Any]]:
    with _cursor(conn) as cur:
        cur.execute(
            _SITE_SELECT + """
             JOIN users u ON u.user_id = %s::uuid
            WHERE s.is_active AND u.is_active
              AND (
                u.is_platform_admin
                OR (s.tenant_id = u.tenant_id AND (
                    u.role IN ('owner', 'admin')
                    OR EXISTS (
                        SELECT 1 FROM user_site_access usa
                         WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat
                    )
                ))
              )
            ORDER BY s.domain
            """,
            (str(user["user_id"]),),
        )
        return [_site_row(dict(r)) for r in cur.fetchall()]


def get_sites_overview(user: dict[str, Any], conn=None) -> list[dict[str, Any]]:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT s.site_id::text AS site_id, s.domain, s.platform_adapter, s.canonical_host,
                   s.niche, s.market_json,
                   CASE WHEN COALESCE(sr.has_site_credentials, false) THEN 'stored' ELSE 'public crawl' END AS credential_status,
                   COALESCE(sr.has_site_credentials, false) AS has_site_credentials,
                   COALESCE(sr.has_site_google_creds, false) AS has_site_google_creds,
                   COALESCE(sr.gsc_ready, false) AS gsc_ready,
                   COALESCE(sr.ga4_ready, false) AS ga4_ready,
                   COALESCE(sr.bing_ready, false) AS bing_ready,
                   COALESCE(sr.gsc_property_set, false) AS gsc_property_set,
                   COALESCE(sr.ga4_property_set, false) AS ga4_property_set,
                   (SELECT COUNT(*) FROM site_brain_items i
                     WHERE i.site_id = s.site_id AND COALESCE(i.slug,'') <> 'llms.txt'
                       AND i.url !~* '/(category|tag|author)(/|$)' AND i.url !~* '/page/[0-9]+(/|$)') AS pages_count,
                   (SELECT COUNT(*) FROM site_brain_items i
                     WHERE i.site_id = s.site_id AND i.asset_type = 'blog_post'
                       AND COALESCE(i.slug,'') <> 'llms.txt'
                       AND i.url !~* '/(category|tag|author)(/|$)' AND i.url !~* '/page/[0-9]+(/|$)') AS blog_post_count,
                   (SELECT MAX(i.last_synced_at) FROM site_brain_items i
                     WHERE i.site_id = s.site_id AND COALESCE(i.slug,'') <> 'llms.txt') AS last_synced_at,
                   p.p0_count, p.p1_count, p.p2_count, p.created_at AS plan_at
              FROM sites s
              JOIN users u ON u.user_id = %s::uuid
              LEFT JOIN v_site_search_readiness sr ON sr.site_id = s.site_id
              LEFT JOIN LATERAL (
                  SELECT p0_count, p1_count, p2_count, created_at
                    FROM technical_seo_plans p
                   WHERE p.site_id = s.site_id
                   ORDER BY p.created_at DESC, p.plan_id DESC
                   LIMIT 1
              ) p ON true
             WHERE s.is_active AND u.is_active
               AND (
                 u.is_platform_admin
                 OR (s.tenant_id = u.tenant_id AND (
                     u.role IN ('owner', 'admin')
                     OR EXISTS (
                         SELECT 1 FROM user_site_access usa
                          WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat
                     )
                 ))
               )
             ORDER BY s.domain
            """,
            (str(user["user_id"]),),
        )
        rows = []
        for r in cur.fetchall():
            d = _site_row(dict(r))
            d["pages_count"] = int(d.get("pages_count") or 0)
            d["blog_post_count"] = int(d.get("blog_post_count") or 0)
            rows.append(d)
        return rows


def get_site(site_id: str, conn=None, include_inactive: bool = False) -> dict[str, Any] | None:
    with _cursor(conn) as cur:
        cur.execute(
            _SITE_SELECT + " WHERE s.site_id = %s::uuid" + ("" if include_inactive else " AND s.is_active"),
            (str(site_id),),
        )
        row = cur.fetchone()
        return _site_row(dict(row)) if row else None


def get_site_by_domain(domain: str, tenant_id: str | None = None, conn=None) -> dict[str, Any] | None:
    dom = normalize_domain(domain)
    if not dom:
        return None
    with _cursor(conn) as cur:
        cur.execute(
            _SITE_SELECT + """
            WHERE s.is_active
              AND TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i'))) = %s
              AND (%s::uuid IS NULL OR s.tenant_id = %s::uuid)
            ORDER BY s.domain
            LIMIT 1
            """,
            (dom, tenant_id, tenant_id),
        )
        row = cur.fetchone()
        return _site_row(dict(row)) if row else None


def can_reprovision_site(user_id: str, site_id: str, conn=None) -> bool:
    """True when the active user may re-provision this active site (owner/admin or can_approve)."""
    uid = str(user_id or "").strip()
    sid = str(site_id or "").strip()
    if not uid or not sid:
        return False
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT 1
              FROM sites s
              JOIN users u ON u.user_id = %s::uuid
             WHERE s.site_id = %s::uuid
               AND s.is_active AND u.is_active
               AND (
                 u.is_platform_admin
                 OR (s.tenant_id = u.tenant_id AND (
                     u.role IN ('owner', 'admin')
                     OR EXISTS (
                         SELECT 1 FROM user_site_access usa
                          WHERE usa.user_id = u.user_id
                            AND usa.site_id = s.site_id
                            AND usa.can_approve
                     )
                 ))
               )
             LIMIT 1
            """,
            (uid, sid),
        )
        return cur.fetchone() is not None


def update_site_aliases(site_id: str, aliases, conn=None) -> bool:
    cleaned = clean_aliases(aliases or [])
    with _cursor(conn) as cur:
        cur.execute(
            """
            UPDATE sites
               SET market_json = jsonb_set(COALESCE(market_json, '{}'::jsonb), '{aliases}', %s::jsonb, true),
                   updated_at = NOW()
             WHERE site_id = %s::uuid AND is_active
            """,
            (Json(cleaned), str(site_id)),
        )
        return cur.rowcount > 0


def grant_user_site_access(user_id: str, site_id: str, conn=None) -> bool:
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat)
            SELECT %s::uuid, s.site_id, true, true
              FROM sites s
             WHERE s.site_id = %s::uuid AND s.is_active
               AND s.tenant_id = (SELECT tenant_id FROM users WHERE user_id = %s::uuid)
            ON CONFLICT (user_id, site_id) DO NOTHING
            RETURNING user_id
            """,
            (str(user_id), str(site_id), str(user_id)),
        )
        return cur.fetchone() is not None


# --- onboarding state (compatible with live WF 09) -----------------------------------------


def get_onboarding_state(chat_id: int, conn=None) -> dict[str, Any] | None:
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT chat_id, mode, step, payload, updated_at FROM telegram_onboarding_state WHERE chat_id = %s",
            (int(chat_id),),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def upsert_onboarding_state(chat_id: int, mode: str, step: str, payload: dict | None, conn=None) -> None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO telegram_onboarding_state (chat_id, mode, step, payload, updated_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (chat_id) DO UPDATE
               SET mode = EXCLUDED.mode, step = EXCLUDED.step, payload = EXCLUDED.payload, updated_at = NOW()
            """,
            (int(chat_id), str(mode), str(step), Json(payload or {})),
        )


def delete_onboarding_state(chat_id: int, mode: str | None = None, conn=None) -> bool:
    with _cursor(conn) as cur:
        if mode:
            cur.execute(
                "DELETE FROM telegram_onboarding_state WHERE chat_id = %s AND mode = %s",
                (int(chat_id), str(mode)),
            )
        else:
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = %s", (int(chat_id),))
        return cur.rowcount > 0


# --- audit rate limiting --------------------------------------------------------------------


def consume_audit_request(
    user_id: str, domain: str, limit: int = 10, record: bool = True, conn=None
) -> dict[str, Any]:
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM audit_requests WHERE user_id = %s::uuid AND requested_at > NOW() - INTERVAL '1 hour'",
            (str(user_id),),
        )
        recent = int(cur.fetchone()["cnt"])
        allowed = recent < int(limit)
        recorded = False
        if allowed and record:
            cur.execute(
                "INSERT INTO audit_requests (user_id, domain) VALUES (%s::uuid, %s) RETURNING request_id",
                (str(user_id), str(domain)),
            )
            recorded = cur.fetchone() is not None
    return {"allowed": allowed, "recent_requests": recent, "recorded": recorded}


# --- site context / facts -------------------------------------------------------------------


def _latest_snapshot(site_id: str, conn=None) -> dict[str, Any] | None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT audit_snapshot_id::text AS audit_snapshot_id, source, payload, summary, created_at
              FROM site_audit_snapshots
             WHERE site_id = %s::uuid
             ORDER BY (source = 'live_openaeo') DESC, created_at DESC
             LIMIT 1
            """,
            (str(site_id),),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_site_visibility_summary(site_id: str, *, tenant_id: str | None = None, conn=None) -> dict[str, Any]:
    """Read-only compact visibility summary (GSC authoritative + SearXNG proxy). Returns {} if absent."""
    sid = str(site_id or "").strip()
    tid = str(tenant_id or "").strip()
    if not sid:
        return {}
    try:
        from uuid import UUID as _UUID

        _UUID(sid)
        if tid:
            _UUID(tid)
        from worker.visibility import reporting

        if not tid:
            with _cursor(conn) as cur:
                cur.execute("SELECT tenant_id::text AS tenant_id FROM sites WHERE site_id = %s::uuid LIMIT 1", (sid,))
                r = cur.fetchone()
                tid = str(r["tenant_id"]) if r and r.get("tenant_id") else ""
        if not tid:
            return {}
        data = reporting.get_visibility_summary(sid, tid, days=28, dimension_grain="full", conn=conn)
        g = data.get("gsc") or {}
        s = data.get("searxng_proxy") or {}
        if not g.get("queries_count") and not s.get("proxy_snapshots"):
            return {}
        return {
            "gsc": {
                "queries_count": int(g.get("queries_count") or 0),
                "weighted_position": g.get("weighted_position"),
                "top_10_count": int((g.get("bucket_counts") or {}).get("top_3") or 0)
                + int((g.get("bucket_counts") or {}).get("top_10") or 0),
                "reliability": "authoritative",
            },
            "searxng_proxy": {
                "proxy_snapshots": int(s.get("proxy_snapshots") or 0),
                "unverified_snapshots": int(s.get("unverified_snapshots") or 0),
                "site_found_count": int(s.get("site_found_count") or 0),
                "visibility_rate_pct": s.get("visibility_rate_pct"),
                "reliability": "proxy",
            },
        }
    except Exception:
        return {}


def get_site_backlink_summary(site_id: str, *, tenant_id: str | None = None, conn=None) -> dict[str, Any]:
    """Read-only compact Boost&Rank Authority summary for one site (returns {} if absent)."""
    sid = str(site_id or "").strip()
    if not sid:
        return {}
    try:
        with _cursor(conn) as cur:
            if tenant_id:
                cur.execute(
                    """
                    SELECT boostrank_authority, authority_status, referring_domains,
                           active_backlinks, computed_at
                      FROM domain_metrics
                     WHERE site_id = %s::uuid AND tenant_id = %s::uuid AND is_target_site = TRUE
                     LIMIT 1
                    """,
                    (sid, str(tenant_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT boostrank_authority, authority_status, referring_domains,
                           active_backlinks, computed_at
                      FROM domain_metrics
                     WHERE site_id = %s::uuid AND is_target_site = TRUE
                     LIMIT 1
                    """,
                    (sid,),
                )
            row = cur.fetchone()
            if not row:
                return {}
            return {
                "boostrank_authority": float(row["boostrank_authority"]) if row.get("boostrank_authority") is not None else None,
                "authority_status": str(row.get("authority_status") or "insufficient_graph"),
                "referring_domains": int(row.get("referring_domains") or 0),
                "active_backlinks": int(row.get("active_backlinks") or 0),
                "label": "Boost&Rank Authority",
                "reliability": "proxy",
                "computed_at": row["computed_at"].isoformat() if row.get("computed_at") else None,
            }
    except Exception:
        return {}


def get_site_telemetry_summary(site_id: str, tenant_id: str | None = None, conn=None) -> dict[str, Any]:
    """Fail-safe read-only Phase B #4 RUM + automated accessibility summary for Telegram /health."""
    sid = str(site_id or "").strip()
    if not sid:
        return {}
    out: dict[str, Any] = {}
    try:
        with _cursor(conn) as cur:
            if tenant_id:
                cur.execute(
                    """
                    SELECT metric_name,
                           COUNT(*)::int AS cnt,
                           PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY metric_value) AS p75
                      FROM rum_web_vitals_events
                     WHERE site_id = %s::uuid
                       AND tenant_id = %s::uuid
                       AND recorded_at >= NOW() - INTERVAL '28 days'
                     GROUP BY metric_name
                    """,
                    (sid, str(tenant_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT metric_name,
                           COUNT(*)::int AS cnt,
                           PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY metric_value) AS p75
                      FROM rum_web_vitals_events
                     WHERE site_id = %s::uuid
                       AND recorded_at >= NOW() - INTERVAL '28 days'
                     GROUP BY metric_name
                    """,
                    (sid,),
                )
            rum_metrics: dict[str, dict[str, Any]] = {}
            rum_total = 0
            for r in cur.fetchall() or []:
                m = str(r.get("metric_name") or "").upper()
                cnt = int(r.get("cnt") or 0)
                rum_total += cnt
                rum_metrics[m] = {
                    "count": cnt,
                    "p75": round(float(r["p75"]), 3 if m == "CLS" else 1) if r.get("p75") is not None else None,
                }
            if rum_total > 0:
                from worker.telemetry import telemetry_config

                min_s = int(telemetry_config()["rum_min_samples_for_p75"])
                out["rum"] = {
                    "total_events": rum_total,
                    "lcp_p75": (rum_metrics.get("LCP") or {}).get("p75"),
                    "inp_p75": (rum_metrics.get("INP") or {}).get("p75"),
                    "cls_p75": (rum_metrics.get("CLS") or {}).get("p75"),
                    "sample_status": "sufficient" if rum_total >= min_s else "low_sample",
                    "reliability": "authoritative",
                }
    except Exception:
        pass
    try:
        with _cursor(conn) as cur:
            if tenant_id:
                cur.execute(
                    """
                    SELECT COUNT(*)::int AS ok_audits,
                           COALESCE(SUM(critical_count), 0)::int AS critical_total,
                           COALESCE(SUM(serious_count), 0)::int AS serious_total
                      FROM accessibility_audits
                     WHERE site_id = %s::uuid
                       AND tenant_id = %s::uuid
                       AND status = 'ok'
                       AND audited_at >= NOW() - INTERVAL '30 days'
                    """,
                    (sid, str(tenant_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT COUNT(*)::int AS ok_audits,
                           COALESCE(SUM(critical_count), 0)::int AS critical_total,
                           COALESCE(SUM(serious_count), 0)::int AS serious_total
                      FROM accessibility_audits
                     WHERE site_id = %s::uuid
                       AND status = 'ok'
                       AND audited_at >= NOW() - INTERVAL '30 days'
                    """,
                    (sid,),
                )
            row = cur.fetchone()
            if row and int(row.get("ok_audits") or 0) > 0:
                out["accessibility"] = {
                    "ok_audits": int(row.get("ok_audits") or 0),
                    "critical_total": int(row.get("critical_total") or 0),
                    "serious_total": int(row.get("serious_total") or 0),
                    "reliability": "proxy",
                }
    except Exception:
        pass
    return out


def get_site_geo_probe_summary(site_id: str, tenant_id: str | None = None, conn=None) -> dict[str, Any]:
    """Fail-safe read-only Phase B #5 LLM-assisted GEO citation probe summary for Telegram /health."""
    sid = str(site_id or "").strip()
    if not sid:
        return {}
    try:
        with _cursor(conn) as cur:
            if conn is not None:
                cur.execute("SAVEPOINT sp_geo_probe_summary")
            if tenant_id:
                cur.execute(
                    """
                    SELECT COUNT(*)::int AS valid_probes,
                           COUNT(*) FILTER (WHERE brand_mentioned)::int AS mentioned_count,
                           COUNT(*) FILTER (WHERE target_cited)::int AS cited_count
                      FROM geo_citation_probes
                     WHERE site_id = %s::uuid
                       AND tenant_id = %s::uuid
                       AND status IN ('ok', 'partial', 'cached')
                       AND probed_at >= NOW() - INTERVAL '28 days'
                    """,
                    (sid, str(tenant_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT COUNT(*)::int AS valid_probes,
                           COUNT(*) FILTER (WHERE brand_mentioned)::int AS mentioned_count,
                           COUNT(*) FILTER (WHERE target_cited)::int AS cited_count
                      FROM geo_citation_probes
                     WHERE site_id = %s::uuid
                       AND status IN ('ok', 'partial', 'cached')
                       AND probed_at >= NOW() - INTERVAL '28 days'
                    """,
                    (sid,),
                )
            row = cur.fetchone()
            if conn is not None:
                cur.execute("RELEASE SAVEPOINT sp_geo_probe_summary")
            n = int(row.get("valid_probes") or 0) if row else 0
            if n <= 0:
                return {}
            m = int(row.get("mentioned_count") or 0)
            c = int(row.get("cited_count") or 0)
            return {
                "valid_probes": n,
                "mentioned_count": m,
                "cited_count": c,
                "mention_rate_pct": round(100.0 * m / n, 1),
                "citation_rate_pct": round(100.0 * c / n, 1),
                "reliability": "proxy",
            }
    except Exception:
        if conn is not None:
            try:
                with _cursor(conn) as sp_cur:
                    sp_cur.execute("ROLLBACK TO SAVEPOINT sp_geo_probe_summary")
                    sp_cur.execute("RELEASE SAVEPOINT sp_geo_probe_summary")
            except Exception:
                pass
        return {}


def get_site_alerts_summary(site_id: str, tenant_id: str | None = None, conn=None) -> dict[str, Any]:
    """Fail-safe read-only Phase B #6 active-alerts count for Telegram /health."""
    sid = str(site_id or "").strip()
    if not sid:
        return {}
    try:
        with _cursor(conn) as cur:
            if conn is not None:
                cur.execute("SAVEPOINT sp_alerts_summary")
            if tenant_id:
                cur.execute(
                    """
                    SELECT COUNT(*) FILTER (WHERE status = 'open')::int AS open_count,
                           COUNT(*) FILTER (WHERE status = 'open' AND severity = 'critical')::int AS critical_open_count,
                           COUNT(*) FILTER (WHERE status = 'acknowledged')::int AS ack_count,
                           COUNT(*) FILTER (WHERE status = 'snoozed')::int AS snoozed_count
                      FROM alert_events
                     WHERE site_id = %s::uuid
                       AND tenant_id = %s::uuid
                       AND status IN ('open', 'acknowledged', 'snoozed')
                    """,
                    (sid, str(tenant_id)),
                )
            else:
                cur.execute(
                    """
                    SELECT COUNT(*) FILTER (WHERE status = 'open')::int AS open_count,
                           COUNT(*) FILTER (WHERE status = 'open' AND severity = 'critical')::int AS critical_open_count,
                           COUNT(*) FILTER (WHERE status = 'acknowledged')::int AS ack_count,
                           COUNT(*) FILTER (WHERE status = 'snoozed')::int AS snoozed_count
                      FROM alert_events
                     WHERE site_id = %s::uuid
                       AND status IN ('open', 'acknowledged', 'snoozed')
                    """,
                    (sid,),
                )
            row = cur.fetchone()
            if conn is not None:
                cur.execute("RELEASE SAVEPOINT sp_alerts_summary")
            if not row:
                return {}
            open_n = int(row.get("open_count") or 0)
            crit_n = int(row.get("critical_open_count") or 0)
            ack_n = int(row.get("ack_count") or 0)
            snz_n = int(row.get("snoozed_count") or 0)
            if (open_n + ack_n + snz_n) <= 0:
                return {}
            return {
                "open_count": open_n,
                "critical_open_count": crit_n,
                "acknowledged_count": ack_n,
                "snoozed_count": snz_n,
                "active_total": open_n + ack_n + snz_n,
            }
    except Exception:
        if conn is not None:
            try:
                with _cursor(conn) as sp_cur:
                    sp_cur.execute("ROLLBACK TO SAVEPOINT sp_alerts_summary")
                    sp_cur.execute("RELEASE SAVEPOINT sp_alerts_summary")
            except Exception:
                pass
        return {}


def get_site_context(site_id: str, conn=None) -> dict[str, Any]:
    site = get_site(site_id, conn=conn)
    if site is None:
        return {}
    sid = str(site["site_id"])
    ctx: dict[str, Any] = {"site": site}
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT * FROM v_site_health_signals WHERE site_id = %s::uuid",
            (sid,),
        )
        row = cur.fetchone()
        ctx["health_signals"] = dict(row) if row else {}
        cur.execute(
            """
            SELECT plan_id::text AS plan_id, summary_html, plan_json, p0_count, p1_count, p2_count,
                   bot_checks, created_at
              FROM technical_seo_plans
             WHERE site_id = %s::uuid
             ORDER BY created_at DESC, plan_id DESC
             LIMIT 1
            """,
            (sid,),
        )
        row = cur.fetchone()
        ctx["latest_plan"] = dict(row) if row else None
        cur.execute(
            """
            SELECT id::text AS id, url, overall_score, cta_score, ux_score, mobile_score, trust_score,
                   dom_metrics, vision_findings, action_plan_md, created_at, url_canonical, audit_status
              FROM cro_ux_audits
             WHERE site_id = %s::uuid
             ORDER BY created_at DESC, id DESC
             LIMIT 1
            """,
            (sid,),
        )
        row = cur.fetchone()
        ctx["latest_cro"] = dict(row) if row else None
        cur.execute(
            """
            SELECT metric_id, url, metric_date, cwv_lcp_ms, cwv_inp_ms, cwv_cls, cwv_status
              FROM search_cwv_metrics
             WHERE site_id = %s::uuid
             ORDER BY metric_date DESC, metric_id DESC
             LIMIT 10
            """,
            (sid,),
        )
        ctx["cwv_rows"] = [dict(r) for r in cur.fetchall()]
        if not ctx["cwv_rows"]:
            ctx["cwv_rows"] = _weekly_cwv_rows(cur, sid, str(site.get("domain") or ""))
        cur.execute(
            """
            SELECT source, COUNT(*) AS rows, MAX(metric_date) AS latest_date,
                   COALESCE(SUM(clicks), 0) AS clicks, COALESCE(SUM(impressions), 0) AS impressions
              FROM search_performance_metrics
             WHERE site_id = %s::uuid
             GROUP BY source
            """,
            (sid,),
        )
        ctx["search_perf"] = {str(r["source"]): dict(r) for r in cur.fetchall()}
        cur.execute(
            """
            SELECT COUNT(*) FILTER (WHERE probe_status = 'ok') AS ok_checks,
                   COUNT(*) FILTER (WHERE probe_status = 'ok' AND brand_mentioned) AS mentions,
                   COUNT(*) FILTER (WHERE probe_status = 'ok' AND checked_at >= NOW() - INTERVAL '30 days') AS checks_30d
              FROM geo_citation_checks
             WHERE site_id = %s::uuid
            """,
            (sid,),
        )
        ctx["geo_counts"] = dict(cur.fetchone() or {})
        cur.execute(
            """
            SELECT COUNT(*) FILTER (WHERE COALESCE(slug,'') <> 'llms.txt') AS item_count,
                   COUNT(*) FILTER (WHERE COALESCE(slug,'') <> 'llms.txt'
                                      AND json_ld IS NOT NULL AND json_ld::text NOT IN ('null','[]','{}')) AS json_ld_count
              FROM site_brain_items
             WHERE site_id = %s::uuid
            """,
            (sid,),
        )
        brain_stats = dict(cur.fetchone() or {})
        ctx["brain_item_count"] = int(brain_stats.get("item_count") or 0)
        ctx["brain_json_ld_count"] = int(brain_stats.get("json_ld_count") or 0)
        cur.execute(
            """
            SELECT url, title, meta_description, body_text, slug
              FROM site_brain_items
             WHERE site_id = %s::uuid AND COALESCE(slug,'') <> 'llms.txt'
               AND COALESCE(asset_type, '') <> 'blog_post'
               AND (
                 COALESCE(title,'') ILIKE ANY (ARRAY['%%pricing%%','%%price%%','%%plan%%','%%plans%%','%%package%%','%%cost%%','%%سعر%%','%%اسعار%%','%%أسعار%%','%%باقة%%','%%باقات%%'])
                 OR COALESCE(meta_description,'') ILIKE ANY (ARRAY['%%pricing%%','%%price%%','%%plan%%','%%plans%%','%%package%%','%%cost%%','%%سعر%%','%%اسعار%%','%%أسعار%%','%%باقة%%','%%باقات%%'])
                 OR COALESCE(url,'') ILIKE ANY (ARRAY['%%pricing%%','%%price%%','%%plan%%','%%plans%%','%%package%%'])
                 OR COALESCE(slug,'') ILIKE ANY (ARRAY['%%pricing%%','%%price%%','%%plan%%','%%plans%%','%%package%%','%%سعر%%','%%اسعار%%','%%أسعار%%','%%باقة%%','%%باقات%%'])
               )
             ORDER BY (COALESCE(url,'') ILIKE '%%pricing%%') DESC, last_synced_at DESC NULLS LAST
             LIMIT 20
            """,
            (sid,),
        )
        pricing_items = []
        for r in cur.fetchall():
            combined_text = " ".join(str(r.get(k) or "") for k in ("title", "meta_description", "body_text"))
            prices = extract_prices(combined_text)
            if prices:
                pricing_items.append({
                    "url": r.get("url") or "",
                    "title": r.get("title") or "",
                    "slug": r.get("slug") or "",
                    "prices": prices,
                    "snippet": _extract_price_snippet(combined_text),
                })
        ctx["pricing_items"] = pricing_items
        rendered_pricing_items = []
        try:
            cur.execute(
                """
                SELECT url, rendered_title, rendered_meta_description, rendered_body_text, rendered_at
                  FROM site_brain_items
                 WHERE site_id = %s::uuid
                   AND COALESCE(slug, '') <> 'llms.txt'
                   AND rendered_at IS NOT NULL
                 ORDER BY (COALESCE(url, '') ILIKE '%%pricing%%') DESC, rendered_at DESC
                 LIMIT 20
                """,
                (sid,),
            )
            for r in cur.fetchall():
                r_prices = extract_prices(
                    " ".join(str(r.get(k) or "") for k in ("rendered_title", "rendered_meta_description", "rendered_body_text"))
                )
                if r_prices:
                    rendered_pricing_items.append({
                        "url": r.get("url") or "",
                        "title": r.get("rendered_title") or "",
                        "prices": r_prices,
                        "price_snippet": " · ".join(str(p) for p in r_prices[:8]),
                        "source": "crawl4ai_render",
                        "reliability": "proxy",
                        "rendered_at": r["rendered_at"].isoformat() if hasattr(r.get("rendered_at"), "isoformat") else str(r.get("rendered_at") or ""),
                    })
        except Exception:
            rendered_pricing_items = []
        ctx["rendered_pricing_items"] = rendered_pricing_items
    ctx["pricing_available"] = bool(ctx["pricing_items"])
    from worker import provenance

    ctx["provenance"] = provenance.get_site_provenance_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    ctx["backlink_summary"] = get_site_backlink_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    ctx["visibility_summary"] = get_site_visibility_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    ctx["telemetry_summary"] = get_site_telemetry_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    ctx["geo_probe_summary"] = get_site_geo_probe_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    ctx["alerts_summary"] = get_site_alerts_summary(sid, tenant_id=site.get("tenant_id"), conn=conn)
    snap = _latest_snapshot(sid, conn=conn)
    ctx["latest_snapshot"] = snap
    summary = (snap or {}).get("summary") or {}
    payload = (snap or {}).get("payload") or {}
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(payload, dict):
        payload = {}
    ctx["latest_summary"] = summary
    ctx["latest_payload"] = payload
    home = payload.get("homepage") or {}
    raw_chars = home.get("raw_html_text_chars")
    if raw_chars is None:
        raw_chars = home.get("raw_chars")
    ctx["raw_html_text_chars"] = raw_chars
    ctx["raw_html_status"] = home.get("status")
    js_shell = bool(summary.get("js_shell_suspected") or payload.get("js_shell_suspected"))
    reasons = summary.get("js_shell_reasons") or payload.get("js_shell_reasons") or []
    if not js_shell and isinstance(raw_chars, int) and raw_chars < 200 and ctx["brain_item_count"] <= 2:
        js_shell = True
        reasons = reasons or [f"raw_html_text_chars={raw_chars} < 200"]
    ctx["js_shell_suspected"] = js_shell
    ctx["js_shell_reasons"] = list(reasons) if isinstance(reasons, list) else []
    ctx["aeo_surface_breakdown"] = summary.get("aeo_surface_breakdown")
    ctx["llms_txt_signal"] = ((ctx["aeo_surface_breakdown"] or {}).get("signals") or {}).get("llms_txt") or {}
    return ctx


# --- content calendar / approvals -----------------------------------------------------------


def get_queue(user: dict[str, Any], domain: str | None = None, conn=None) -> list[dict[str, Any]]:
    dom = normalize_domain(domain or "")
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT cc.calendar_id::text AS calendar_id, s.domain, cc.status, cc.draft_version,
                   cc.language, cc.target_keyword, cc.updated_at
              FROM content_calendar cc
              JOIN sites s ON s.site_id = cc.site_id
              JOIN users u ON u.user_id = %s::uuid
             WHERE s.is_active AND u.is_active
               AND (
                 u.is_platform_admin
                 OR (s.tenant_id = u.tenant_id AND (
                     u.role IN ('owner', 'admin')
                     OR EXISTS (SELECT 1 FROM user_site_access usa WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat)
                 ))
               )
               AND cc.status IN ('queued', 'drafting', 'awaiting_approval', 'draft_failed')
               AND (%s = '' OR TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i'))) = %s)
             ORDER BY cc.updated_at DESC
             LIMIT 20
            """,
            (str(user["user_id"]), dom, dom),
        )
        return [dict(r) for r in cur.fetchall()]


def get_pending_drafts(user: dict[str, Any], domain: str | None = None, conn=None) -> list[dict[str, Any]]:
    dom = normalize_domain(domain or "")
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT cc.calendar_id::text AS calendar_id, s.domain, cc.language, cc.target_keyword,
                   cc.draft_version, cc.draft_title, cc.updated_at,
                   COALESCE(usa.can_approve, false) AS can_approve
              FROM content_calendar cc
              JOIN sites s ON s.site_id = cc.site_id
              JOIN users u ON u.user_id = %s::uuid
              LEFT JOIN user_site_access usa ON usa.user_id = u.user_id AND usa.site_id = s.site_id
             WHERE cc.status = 'awaiting_approval' AND s.is_active AND u.is_active
               AND (
                 u.is_platform_admin
                 OR (s.tenant_id = u.tenant_id AND (
                     u.role IN ('owner', 'admin')
                     OR COALESCE(usa.can_chat, false)
                 ))
               )
               AND (%s = '' OR TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i'))) = %s)
             ORDER BY cc.updated_at DESC
             LIMIT 15
            """,
            (str(user["user_id"]), dom, dom),
        )
        return [dict(r) for r in cur.fetchall()]


def get_calendar_item(calendar_id: str, conn=None) -> dict[str, Any] | None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT cc.calendar_id::text AS calendar_id, cc.site_id::text AS site_id, cc.status,
                   cc.draft_version, cc.target_slug, cc.target_keyword, cc.draft_title,
                   cc.published_url, cc.published_external_id, s.domain
              FROM content_calendar cc
              JOIN sites s ON s.site_id = cc.site_id
             WHERE cc.calendar_id = %s::uuid
            """,
            (str(calendar_id),),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9\u0600-\u06FF]+", "-", str(value or "").lower()).strip("-")[:80]
    return slug or "post"


def insert_draft(user: dict[str, Any], domain: str, keyword: str, conn=None) -> dict[str, Any] | None:
    dom = normalize_domain(domain)
    with _cursor(conn) as cur:
        cur.execute(
            """
            WITH target_site AS (
                SELECT s.site_id,
                       CASE WHEN s.ar_enabled AND NOT s.en_enabled THEN 'ar' ELSE 'en' END AS lang
                  FROM sites s
                  JOIN users u ON u.user_id = %s::uuid
                 WHERE s.is_active AND u.is_active
                   AND TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i'))) = %s
                   AND (
                     u.is_platform_admin
                     OR (s.tenant_id = u.tenant_id AND (
                         u.role IN ('owner', 'admin')
                         OR EXISTS (SELECT 1 FROM user_site_access usa
                                     WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_approve)
                     ))
                   )
                 LIMIT 1
            ), ins AS (
                INSERT INTO content_calendar (site_id, language, asset_type, target_keyword, target_slug, scheduled_date, status)
                SELECT site_id, lang, 'blog_post', %s, %s, CURRENT_DATE, 'queued'
                  FROM target_site
                ON CONFLICT (site_id, language, target_keyword) DO UPDATE
                   SET status = 'queued', target_slug = EXCLUDED.target_slug, updated_at = NOW()
                RETURNING calendar_id, target_keyword, target_slug, status, draft_version
            )
            SELECT calendar_id::text AS calendar_id, target_keyword, target_slug, status, draft_version FROM ins
            """,
            (str(user["user_id"]), dom, str(keyword), _slugify(keyword)),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def reject_draft(calendar_id: str, user_id: str, conn=None) -> bool:
    with _cursor(conn) as cur:
        cur.execute(
            """
            UPDATE content_calendar cc
               SET status = 'rejected', updated_at = NOW()
             WHERE cc.calendar_id = %s::uuid
               AND cc.status = 'awaiting_approval'
               AND EXISTS (
                   SELECT 1
                     FROM users u
                     JOIN user_site_access usa ON usa.user_id = u.user_id
                     JOIN sites s ON s.site_id = usa.site_id AND s.tenant_id = u.tenant_id
                    WHERE u.user_id = %s::uuid AND u.is_active
                      AND u.role IN ('owner', 'admin', 'editor')
                      AND usa.can_approve AND usa.site_id = cc.site_id AND s.is_active
               )
            RETURNING cc.calendar_id
            """,
            (str(calendar_id), str(user_id)),
        )
        return cur.fetchone() is not None


def resolve_undo_snapshot(ref: str, user_id: str, conn=None) -> str | None:
    raw = strip_invisible(ref or "").strip()
    if not raw:
        return None
    if _UUID_RE.match(raw):
        return raw
    dom = normalize_domain(raw.split()[0])
    slug_hint = raw.split()[1] if len(raw.split()) > 1 else ""
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT pes.snapshot_id::text AS snapshot_id
              FROM pre_edit_snapshot pes
              JOIN sites s ON s.site_id = pes.site_id
              JOIN user_site_access usa ON usa.site_id = s.site_id
             WHERE usa.user_id = %s::uuid AND usa.can_approve AND s.is_active
               AND pes.rolled_back_at IS NULL
               AND TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i'))) = %s
               AND (%s = '' OR LOWER(COALESCE(pes.url,'') || ' ' || COALESCE(pes.slug,'')) LIKE '%%' || LOWER(%s) || '%%')
             ORDER BY pes.captured_at DESC
             LIMIT 1
            """,
            (str(user_id), dom, slug_hint, slug_hint),
        )
        row = cur.fetchone()
        return row["snapshot_id"] if row else None


def get_status_summary(user: dict[str, Any], conn=None) -> dict[str, Any]:
    uid = str(user["user_id"])
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT COALESCE(json_object_agg(status, cnt), '{}'::json) AS calendar
              FROM (
                SELECT cc.status, COUNT(*) AS cnt
                  FROM content_calendar cc
                  JOIN sites s ON s.site_id = cc.site_id
                  JOIN users u ON u.user_id = %s::uuid
                 WHERE s.is_active AND u.is_active
                   AND (
                     u.is_platform_admin
                     OR (s.tenant_id = u.tenant_id AND (
                         u.role IN ('owner', 'admin')
                         OR EXISTS (SELECT 1 FROM user_site_access usa WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat)
                     ))
                   )
                 GROUP BY cc.status
              ) c
            """,
            (uid,),
        )
        calendar = cur.fetchone()["calendar"] or {}
        cur.execute(
            """
            SELECT COUNT(*) AS stuck
              FROM content_calendar cc
              JOIN sites s ON s.site_id = cc.site_id
              JOIN users u ON u.user_id = %s::uuid
             WHERE s.is_active AND u.is_active
               AND cc.status IN ('drafting', 'publishing')
               AND cc.updated_at < NOW() - INTERVAL '15 minutes'
               AND (u.is_platform_admin OR (s.tenant_id = u.tenant_id AND (
                   u.role IN ('owner', 'admin')
                   OR EXISTS (SELECT 1 FROM user_site_access usa WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat)
               )))
            """,
            (uid,),
        )
        stuck = int(cur.fetchone()["stuck"] or 0)
        cur.execute(
            """
            SELECT COALESCE(SUM(l.prompt_tokens + l.completion_tokens), 0) AS tokens,
                   COALESCE(SUM(l.prompt_tokens + l.completion_tokens) FILTER (WHERE l.site_id IS NULL), 0) AS unscoped_tokens,
                   COUNT(*) AS calls,
                   COUNT(*) FILTER (WHERE l.fallback_used) AS fallbacks,
                   COALESCE(ROUND(SUM(l.estimated_cost_usd)::numeric, 4), 0) AS cost_usd
              FROM llm_usage_logs l
              JOIN users u ON u.user_id = %s::uuid AND u.is_active
             WHERE l.created_at >= date_trunc('month', NOW())
               AND (
                   l.site_id IN (
                       SELECT s.site_id FROM sites s
                        WHERE s.is_active AND (u.is_platform_admin OR (s.tenant_id = u.tenant_id AND (
                            u.role IN ('owner', 'admin')
                            OR EXISTS (SELECT 1 FROM user_site_access usa WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat)
                        )))
                   )
                   OR (
                       l.site_id IS NULL AND (
                           l.workflow_name ~ ('[|]u:' || u.user_id::text || '([|]|$)')
                           OR (u.role IN ('owner', 'admin') AND l.workflow_name ~ ('[|]t:' || u.tenant_id::text || '([|]|$)'))
                           OR u.is_platform_admin
                       )
                   )
               )
            """,
            (uid,),
        )
        llm = dict(cur.fetchone() or {})
        unscoped_tokens = int(llm.pop("unscoped_tokens", 0) or 0)
        cur.execute(
            """
            SELECT COALESCE(SUM(s.monthly_token_cap), 0) AS cap
              FROM sites s JOIN users u ON u.user_id = %s::uuid
             WHERE s.is_active AND u.is_active
               AND (u.is_platform_admin OR (s.tenant_id = u.tenant_id AND (
                   u.role IN ('owner', 'admin')
                   OR EXISTS (SELECT 1 FROM user_site_access usa WHERE usa.user_id = u.user_id AND usa.site_id = s.site_id AND usa.can_chat)
               )))
            """,
            (uid,),
        )
        cap = int(cur.fetchone()["cap"] or 0)
    from worker import provenance
    from worker.llm_orchestrator import _fallback_caps

    user_cap, tenant_cap, _global_cap = _fallback_caps()
    role = str(user.get("role") or "").strip().lower()
    fallback_token_cap = tenant_cap if (bool(user.get("is_platform_admin")) or role in ("owner", "admin")) else user_cap
    return {
        "calendar": calendar if isinstance(calendar, dict) else {},
        "stuck": stuck,
        "llm_month": llm,
        "token_cap": cap,
        "unscoped_tokens": unscoped_tokens,
        "fallback_token_cap": fallback_token_cap,
        "provenance": provenance.get_status_provenance_summary(user, conn=conn),
    }


__all__ = [
    "PRICE_RE",
    "can_reprovision_site",
    "consume_audit_request",
    "delete_onboarding_state",
    "extract_prices",
    "get_calendar_item",
    "get_onboarding_state",
    "get_pending_drafts",
    "get_permitted_sites",
    "get_queue",
    "get_site",
    "get_site_by_domain",
    "get_site_context",
    "get_site_geo_probe_summary",
    "get_site_telemetry_summary",
    "get_site_visibility_summary",
    "get_sites_overview",
    "get_status_summary",
    "get_user_by_telegram",
    "grant_user_site_access",
    "insert_draft",
    "is_viewer",
    "reject_draft",
    "resolve_undo_snapshot",
    "update_site_aliases",
    "upsert_onboarding_state",
]
