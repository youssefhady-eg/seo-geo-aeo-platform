"""Authoritative GSC query-level Search Analytics connector (Phase B #3)."""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any
from urllib.parse import quote

import httpx
from psycopg2.extras import execute_batch

from worker import provenance, search_connectors
from worker.urls import canonical_url, normalize_domain, strip_invisible
from worker.visibility import (
    ALLOWED_GRAINS,
    ALLOWED_SEARCH_TYPES,
    GSC_RELIABILITY,
    GSC_SOURCE_KEY,
    VisibilityQuotaError,
    classify_position_bucket,
    compute_page_hash,
    compute_query_hash,
    normalize_country,
    normalize_device,
    normalize_query,
    visibility_config,
)

log = logging.getLogger("worker.visibility.gsc_queries")

GSC_ROW_LIMIT = 25_000
_GSC_TRANSIENT_AND_CONFIG_GAPS = (
    "gsc_query_oauth_unset",
    "gsc_query_property_unset",
    "gsc_query_oauth_expired",
    "gsc_query_permission_denied",
    "gsc_query_rate_limited",
    "gsc_query_quota_exceeded",
    "gsc_query_backoff",
    "gsc_query_quota_check_failed",
    "gsc_query_error",
    "gsc_query_row_cap_reached",
)


def _parse_retry_after(headers: Any) -> int | None:
    try:
        raw = str(headers.get("retry-after") or "").strip() if headers else ""
        if raw.isdigit():
            return max(0, min(86_400, int(raw)))
    except Exception:
        pass
    return None


def _quota_gap_code(reason: str | None) -> str:
    if reason == "quota_exceeded":
        return "gsc_query_quota_exceeded"
    if reason == "backoff":
        return "gsc_query_backoff"
    return "gsc_query_quota_check_failed"


def _record_outcome(
    *,
    sid: str,
    tid: str,
    status: str,
    target_key: str,
    error_code: str | None = None,
    error_detail: str | None = None,
    http_status: int | None = None,
    rows_affected: int = 0,
    gap_code: str | None = None,
    gap_severity: str = "warning",
    gap_message: str | None = None,
    resolve_gaps: tuple[str, ...] = (),
    conn: Any = None,
) -> str | None:
    fid = provenance.record_fetch(
        source_key=GSC_SOURCE_KEY,
        status=status,
        tenant_id=tid,
        site_id=sid,
        target_key=target_key,
        reliability_label=(GSC_RELIABILITY if status in ("ok", "cached") else "unverified"),
        http_status=http_status,
        error_code=error_code,
        error_detail=error_detail,
        rows_affected=rows_affected,
        conn=conn,
    )
    if status == "ok":
        for gc in resolve_gaps:
            provenance.resolve_data_gap(site_id=sid, source_key=GSC_SOURCE_KEY, gap_code=gc, conn=conn)
    if gap_code:
        provenance.upsert_data_gap(
            tenant_id=tid,
            site_id=sid,
            source_key=GSC_SOURCE_KEY,
            gap_code=gap_code,
            severity=gap_severity,
            message=gap_message or error_detail or gap_code,
            last_fetch_id=fid,
            conn=conn,
        )
    return fid


def _persist_rows(
    *,
    sid: str,
    tid: str,
    gsc_property: str,
    parsed_rows: list[dict[str, Any]],
    fetch_id: str | None,
    conn: Any = None,
) -> int:
    if not parsed_rows:
        return 0
    seen_norms = sorted({r["query_norm"] for r in parsed_rows if r.get("query_norm")})
    sql = """
        INSERT INTO gsc_query_positions (
            tenant_id, site_id, metric_date, query_text, query_hash,
            page_url, page_hash, country, device, search_type, dimension_grain,
            clicks, impressions, ctr, position, position_bucket,
            gsc_property, fetch_id, synced_at
        ) VALUES (
            %(tenant_id)s::uuid, %(site_id)s::uuid, %(metric_date)s, %(query_text)s, %(query_hash)s,
            %(page_url)s, %(page_hash)s, %(country)s, %(device)s, %(search_type)s, %(dimension_grain)s,
            %(clicks)s, %(impressions)s, %(ctr)s, %(position)s, %(position_bucket)s,
            %(gsc_property)s, %(fetch_id)s::uuid, NOW()
        )
        ON CONFLICT (site_id, metric_date, query_hash, page_hash, country, device, search_type, dimension_grain)
        DO UPDATE SET
            query_text = EXCLUDED.query_text,
            page_url = EXCLUDED.page_url,
            clicks = EXCLUDED.clicks,
            impressions = EXCLUDED.impressions,
            ctr = EXCLUDED.ctr,
            position = EXCLUDED.position,
            position_bucket = EXCLUDED.position_bucket,
            gsc_property = EXCLUDED.gsc_property,
            fetch_id = EXCLUDED.fetch_id,
            synced_at = NOW()
    """
    params = [
        {
            **r,
            "tenant_id": tid,
            "site_id": sid,
            "gsc_property": gsc_property[:255],
            "fetch_id": fetch_id,
        }
        for r in parsed_rows
    ]
    with provenance._cursor(conn) as cur:
        execute_batch(cur, sql, params, page_size=500)
        if seen_norms:
            cur.execute(
                """
                UPDATE visibility_targets
                   SET last_gsc_seen_at = NOW(),
                       updated_at = NOW()
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                   AND query_norm = ANY(%s)
                """,
                (sid, tid, seen_norms),
            )
    return len(params)


def sync_gsc_query_positions(
    site_id: str,
    site: dict[str, Any],
    *,
    days: int = 7,
    dimension_grain: str = "full",
    search_type: str = "web",
    http_post: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Syncs authoritative query-level GSC rows into ``gsc_query_positions``."""
    cfg = visibility_config()
    sid = str(site_id)
    tid = str(site["tenant_id"])
    grain = str(dimension_grain or "full").strip().lower()
    if grain not in ALLOWED_GRAINS:
        raise ValueError(f"Invalid dimension_grain: {grain}")
    stype = str(search_type or "web").strip().lower()
    if stype not in ALLOWED_SEARCH_TYPES:
        raise ValueError(f"Invalid search_type: {stype}")
    eff_days = max(1, min(90, int(days)))
    domain = str(site.get("domain") or "")
    canonical_host = site.get("canonical_host") or None
    site_host = normalize_domain(canonical_host or domain)
    creds = site.get("credentials") or {}

    token, cred_source, err = search_connectors.google_token(creds, site_host or None)
    if not token:
        reason = err or "google_oauth_unset"
        if reason.startswith("oauth_error:"):
            _record_outcome(
                sid=sid, tid=tid, status="blocked", target_key=site_host,
                error_code=reason, gap_code="gsc_query_oauth_expired", gap_severity="warning",
                gap_message=f"GSC OAuth refresh failed ({reason}).", conn=conn,
            )
            return {"status": "blocked", "reason": reason, "site_id": sid, "reliability": "unverified"}
        _record_outcome(
            sid=sid, tid=tid, status="skipped", target_key=site_host,
            error_code=reason, gap_code="gsc_query_oauth_unset", gap_severity="info",
            gap_message=f"GSC query sync skipped ({reason}).", conn=conn,
        )
        return {"status": "skipped", "reason": reason, "site_id": sid, "reliability": "unverified"}

    prop, how = (
        search_connectors.resolve_gsc_property(token, site.get("gsc_property"), site_host)
        if site_host
        else (str(site.get("gsc_property") or "").strip() or None, "configured")
    )
    if not prop:
        reason = f"gsc_property_{how}"
        _record_outcome(
            sid=sid, tid=tid, status="skipped", target_key=site_host,
            error_code=reason, gap_code="gsc_query_property_unset", gap_severity="info",
            gap_message=f"GSC property unavailable ({how}).", conn=conn,
        )
        return {"status": "skipped", "reason": reason, "site_id": sid, "credential_source": cred_source, "reliability": "unverified"}

    if cred_source == "global" and (not site_host or search_connectors._property_host(prop) != site_host):
        _record_outcome(
            sid=sid, tid=tid, status="skipped", target_key=site_host,
            error_code="global_fallback_property_mismatch", gap_code="gsc_query_property_unset",
            gap_severity="info", gap_message="GSC global fallback denied: property host mismatch.", conn=conn,
        )
        return {
            "status": "skipped",
            "reason": "global_fallback_property_mismatch",
            "site_id": sid,
            "property": prop,
            "credential_source": cred_source,
            "reliability": "unverified",
        }

    end_date = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=cfg["gsc_lag_days"])
    start_date = end_date - dt.timedelta(days=eff_days - 1)
    url = f"https://www.googleapis.com/webmasters/v3/sites/{quote(prop, safe='')}/searchAnalytics/query"
    dimensions = ["date", "query", "page", "country", "device"] if grain == "full" else ["date", "query", "page"]
    poster = http_post or httpx.post
    deadline = time.monotonic() + cfg["run_budget_sec"]

    raw_rows: list[dict[str, Any]] = []
    pages_fetched = 0
    start_row = 0
    truncated = False
    stopped_reason: str | None = None
    max_pages = cfg["gsc_query_max_pages"]

    while pages_fetched < max_pages:
        if pages_fetched > 0 and time.monotonic() >= deadline:
            truncated = True
            stopped_reason = "budget_exhausted"
            break

        quota = provenance.reserve_quota_slot(
            GSC_SOURCE_KEY,
            tenant_id=tid,
            site_id=sid,
            global_daily_limit=cfg["gsc_global_daily_cap"],
            site_daily_limit=cfg["gsc_site_daily_cap"],
            conn=conn,
        )
        if not quota.get("allowed"):
            q_reason = str(quota.get("reason") or "quota_check_failed")
            gap_code = _quota_gap_code(q_reason)
            f_status = "skipped" if q_reason == "quota_exceeded" else "unverified"
            _record_outcome(
                sid=sid, tid=tid, status=f_status, target_key=prop,
                error_code=q_reason, gap_code=gap_code, gap_severity="warning",
                gap_message=f"GSC query sync denied ({q_reason}).", conn=conn,
            )
            if pages_fetched == 0:
                http_code = 429 if q_reason == "quota_exceeded" else 503
                raise VisibilityQuotaError(
                    http_code,
                    q_reason,
                    source_key=GSC_SOURCE_KEY,
                    backoff_until=quota.get("backoff_until"),
                )
            truncated = True
            stopped_reason = q_reason
            break

        payload = {
            "startDate": start_date.isoformat(),
            "endDate": end_date.isoformat(),
            "dimensions": dimensions,
            "type": stype,
            "rowLimit": GSC_ROW_LIMIT,
            "startRow": start_row,
        }
        try:
            resp = poster(url, headers={"Authorization": f"Bearer {token}"}, json=payload, timeout=30.0)
        except httpx.TimeoutException as exc:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="timeout", tenant_id=tid, site_id=sid, error_code="timeout", conn=conn)
            safe_detail = provenance.sanitize_error_detail(str(exc), max_len=200)
            _record_outcome(
                sid=sid, tid=tid, status="timeout", target_key=prop,
                error_code="gsc_timeout", error_detail=safe_detail,
                gap_code="gsc_query_error", gap_severity="warning",
                gap_message="GSC query API request timed out.", conn=conn,
            )
            if pages_fetched == 0:
                return {"status": "timeout", "reason": "gsc_timeout", "site_id": sid, "property": prop, "reliability": "unverified"}
            truncated = True
            stopped_reason = "gsc_timeout"
            break
        except Exception as exc:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=type(exc).__name__, conn=conn)
            safe_detail = provenance.sanitize_error_detail(str(exc), max_len=200)
            _record_outcome(
                sid=sid, tid=tid, status="error", target_key=prop,
                error_code=f"gsc_query:{type(exc).__name__}", error_detail=safe_detail,
                gap_code="gsc_query_error", gap_severity="warning",
                gap_message=f"GSC query failed ({type(exc).__name__}).", conn=conn,
            )
            if pages_fetched == 0:
                return {"status": "error", "reason": f"gsc_query:{type(exc).__name__}", "site_id": sid, "property": prop, "reliability": "unverified"}
            truncated = True
            stopped_reason = f"gsc_query:{type(exc).__name__}"
            break

        status_code = int(resp.status_code)
        if status_code == 401:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="blocked", tenant_id=tid, site_id=sid, error_code="http_401", conn=conn)
            _record_outcome(
                sid=sid, tid=tid, status="blocked", target_key=prop, http_status=401,
                error_code="http_401", gap_code="gsc_query_oauth_expired", gap_severity="warning",
                gap_message="GSC query API returned 401 (OAuth expired/revoked).", conn=conn,
            )
            return {"status": "blocked", "reason": "http_401", "site_id": sid, "property": prop, "reliability": "unverified"}
        if status_code == 403:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="blocked", tenant_id=tid, site_id=sid, error_code="http_403", conn=conn)
            _record_outcome(
                sid=sid, tid=tid, status="blocked", target_key=prop, http_status=403,
                error_code="http_403", gap_code="gsc_query_permission_denied", gap_severity="warning",
                gap_message="GSC query API returned 403 (permission denied).", conn=conn,
            )
            return {"status": "blocked", "reason": "http_403", "site_id": sid, "property": prop, "reliability": "unverified"}
        if status_code == 429:
            ra = _parse_retry_after(resp.headers)
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="rate_limited", tenant_id=tid, site_id=sid, error_code="http_429", retry_after_sec=ra, conn=conn)
            _record_outcome(
                sid=sid, tid=tid, status="rate_limited", target_key=prop, http_status=429,
                error_code="http_429", gap_code="gsc_query_rate_limited", gap_severity="warning",
                gap_message="GSC query API rate limited (HTTP 429).", conn=conn,
            )
            if pages_fetched == 0:
                return {"status": "rate_limited", "reason": "http_429", "site_id": sid, "property": prop, "reliability": "unverified"}
            truncated = True
            stopped_reason = "http_429"
            break
        if status_code >= 400:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"http_{status_code}", conn=conn)
            _record_outcome(
                sid=sid, tid=tid, status="error", target_key=prop, http_status=status_code,
                error_code=f"http_{status_code}", gap_code="gsc_query_error", gap_severity="warning",
                gap_message=f"GSC query API returned HTTP {status_code}.", conn=conn,
            )
            if pages_fetched == 0:
                return {"status": "error", "reason": f"http_{status_code}", "site_id": sid, "property": prop, "reliability": "unverified"}
            truncated = True
            stopped_reason = f"http_{status_code}"
            break

        try:
            body = resp.json()
            batch = body.get("rows") or []
        except Exception as exc:
            provenance.record_quota_outcome(GSC_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"parse_{type(exc).__name__}", conn=conn)
            _record_outcome(
                sid=sid, tid=tid, status="error", target_key=prop, http_status=status_code,
                error_code="parse_error", gap_code="gsc_query_error", gap_severity="warning",
                gap_message="Failed to parse GSC query API JSON response.", conn=conn,
            )
            if pages_fetched == 0:
                return {"status": "error", "reason": "parse_error", "site_id": sid, "property": prop, "reliability": "unverified"}
            truncated = True
            stopped_reason = "parse_error"
            break

        provenance.record_quota_outcome(GSC_SOURCE_KEY, status="ok", tenant_id=tid, site_id=sid, conn=conn)
        pages_fetched += 1
        if not batch:
            break
        raw_rows.extend(batch)
        if len(batch) < GSC_ROW_LIMIT:
            break
        start_row += len(batch)
        if pages_fetched >= max_pages:
            truncated = True
            stopped_reason = "row_cap_reached"
            break

    # Aggregate colliding rows (e.g. Arabic/whitespace folded variants) so clicks/impressions
    # are never overwritten by sequential ON CONFLICT DO UPDATE.
    agg: dict[tuple[Any, ...], dict[str, Any]] = {}
    rows_skipped = 0
    for r in raw_rows:
        keys = r.get("keys") or []
        if len(keys) < (5 if grain == "full" else 3):
            rows_skipped += 1
            continue
        try:
            metric_date = dt.date.fromisoformat(str(keys[0])[:10])
            position = round(float(r.get("position", 0.0)), 2)
        except (TypeError, ValueError):
            rows_skipped += 1
            continue
        if position < 1.0:
            rows_skipped += 1
            continue
        query_text = strip_invisible(str(keys[1])).strip()[:500]
        if not query_text:
            rows_skipped += 1
            continue
        query_norm = normalize_query(query_text, max_len=300)
        raw_page = str(keys[2])
        page_url = provenance.sanitize_target_key(
            canonical_url(raw_page, canonical_host=canonical_host or domain) or raw_page,
            max_len=1024,
        )
        country = normalize_country(keys[3]) if grain == "full" else "ZZZ"
        device = normalize_device(keys[4]) if grain == "full" else "ALL"
        clicks = max(0, int(r.get("clicks", 0) or 0))
        impressions = max(0, int(r.get("impressions", 0) or 0))
        ctr = round(max(0.0, min(1.0, float(r.get("ctr", 0.0) or 0.0))), 4)
        locale = "ar" if any("\u0600" <= ch <= "\u06FF" for ch in query_text) else "en"
        q_hash = compute_query_hash(query_norm, locale, country, stype)
        p_hash = compute_page_hash(page_url)
        key = (metric_date, q_hash, p_hash, country, device, stype, grain)
        prev = agg.get(key)
        if prev is None:
            agg[key] = {
                "metric_date": metric_date,
                "query_text": query_text,
                "query_norm": query_norm,
                "query_hash": q_hash,
                "page_url": page_url,
                "page_hash": p_hash,
                "country": country,
                "device": device,
                "search_type": stype,
                "dimension_grain": grain,
                "clicks": clicks,
                "impressions": impressions,
                "pos_weight": position * impressions,
                "pos_sum": position,
                "pos_cnt": 1,
                "ctr": ctr,
                "position": position,
            }
        else:
            prev["clicks"] += clicks
            prev["impressions"] += impressions
            prev["pos_weight"] += position * impressions
            prev["pos_sum"] += position
            prev["pos_cnt"] += 1
            if prev["impressions"] > 0:
                prev["position"] = round(prev["pos_weight"] / prev["impressions"], 2)
                prev["ctr"] = round(max(0.0, min(1.0, prev["clicks"] / prev["impressions"])), 4)
            else:
                prev["position"] = round(prev["pos_sum"] / prev["pos_cnt"], 2)

    parsed: list[dict[str, Any]] = []
    for item in agg.values():
        pos = max(1.0, float(item["position"]))
        parsed.append({
            "metric_date": item["metric_date"],
            "query_text": item["query_text"],
            "query_norm": item["query_norm"],
            "query_hash": item["query_hash"],
            "page_url": item["page_url"],
            "page_hash": item["page_hash"],
            "country": item["country"],
            "device": item["device"],
            "search_type": item["search_type"],
            "dimension_grain": item["dimension_grain"],
            "clicks": item["clicks"],
            "impressions": item["impressions"],
            "ctr": item["ctr"],
            "position": pos,
            "position_bucket": classify_position_bucket(pos),
        })

    # When truncated due to a mid-run failure (not just row_cap_reached), preserve the failure gap
    # that was just opened instead of clearing all transient gaps.
    if truncated and stopped_reason != "row_cap_reached":
        fetch_id = _record_outcome(
            sid=sid,
            tid=tid,
            status="ok",
            target_key=prop,
            http_status=200,
            rows_affected=len(parsed),
            gap_code="gsc_query_row_cap_reached",
            gap_severity="info",
            gap_message=f"GSC query sync partially completed ({stopped_reason}).",
            resolve_gaps=(),
            conn=conn,
        )
    else:
        fetch_id = _record_outcome(
            sid=sid,
            tid=tid,
            status="ok",
            target_key=prop,
            http_status=200,
            rows_affected=len(parsed),
            gap_code=("gsc_query_row_cap_reached" if truncated else None),
            gap_severity="info",
            gap_message=(f"GSC query sync truncated ({stopped_reason})." if truncated else None),
            resolve_gaps=(
                tuple(g for g in _GSC_TRANSIENT_AND_CONFIG_GAPS if g != "gsc_query_row_cap_reached")
                if truncated
                else _GSC_TRANSIENT_AND_CONFIG_GAPS
            ),
            conn=conn,
        )
    rows_synced = _persist_rows(sid=sid, tid=tid, gsc_property=prop, parsed_rows=parsed, fetch_id=fetch_id, conn=conn)
    return {
        "status": "ok",
        "site_id": sid,
        "property": prop,
        "property_resolution": how,
        "credential_source": cred_source,
        "reliability": GSC_RELIABILITY,
        "dimension_grain": grain,
        "search_type": stype,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "pages_fetched": pages_fetched,
        "rows_synced": rows_synced,
        "rows_skipped": rows_skipped,
        "truncated": truncated,
        "stopped_reason": stopped_reason,
    }


__all__ = ["GSC_ROW_LIMIT", "sync_gsc_query_positions"]
