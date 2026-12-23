"""Read-only deterministic reporting for Phase B #3 (strict authoritative vs proxy separation)."""
from __future__ import annotations

import datetime as dt
from typing import Any

from worker import provenance
from worker.visibility import (
    ALLOWED_BUCKETS,
    ALLOWED_DEVICES,
    ALLOWED_GRAINS,
    ALLOWED_QUERY_TYPES,
    ALLOWED_SEARCH_TYPES,
    ALLOWED_SNAPSHOT_STATUSES,
    ALLOWED_TARGET_SOURCES,
    GSC_LABEL,
    GSC_RELIABILITY,
    GSC_SOURCE_KEY,
    SEARXNG_LABEL,
    SEARXNG_RELIABILITY,
    SEARXNG_SOURCE_KEY,
    classify_position_bucket,
    normalize_country,
)

GSC_CAVEATS = [
    "Authoritative Google data from GSC.",
    "Typically lags ~2 days behind live search.",
    "Zero-impression and anonymized low-volume queries are omitted by Google.",
]
SEARXNG_CAVEAT = "PROXY ONLY: SearXNG merged ordering (yahoo/bing/brave) is NOT true Google rank."

_GSC_SORT_MAP = {
    "impressions": "impressions",
    "clicks": "clicks",
    "ctr": "ctr",
    "position": "position",
    "metric_date": "metric_date",
}


def get_visibility_summary(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    dimension_grain: str = "full",
    search_type: str = "web",
    conn: Any = None,
) -> dict[str, Any]:
    """Returns strictly separated GSC ``authoritative`` and SearXNG ``proxy`` rollups."""
    eff_days = max(1, min(90, int(days)))
    grain = str(dimension_grain or "full").strip().lower()
    if grain not in ALLOWED_GRAINS:
        raise ValueError(f"Invalid dimension_grain: {grain}")
    stype = str(search_type or "web").strip().lower()
    if stype not in ALLOWED_SEARCH_TYPES:
        raise ValueError(f"Invalid search_type: {stype}")
    sid = str(site_id)
    tid = str(tenant_id)
    today = dt.datetime.now(dt.timezone.utc).date()
    curr_start = today - dt.timedelta(days=eff_days - 1)
    prev_end = curr_start - dt.timedelta(days=1)
    prev_start = prev_end - dt.timedelta(days=eff_days - 1)

    with provenance._cursor(conn) as cur:
        # 1. GSC authoritative summary (current window, scoped to search_type)
        cur.execute(
            """
            SELECT COUNT(DISTINCT LOWER(TRIM(query_text))) AS queries_count,
                   COALESCE(SUM(clicks), 0) AS clicks,
                   COALESCE(SUM(impressions), 0) AS impressions,
                   SUM(position * impressions) AS pos_weight,
                   MAX(metric_date) AS latest_date
              FROM gsc_query_positions
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND dimension_grain = %s
               AND search_type = %s
               AND metric_date >= %s
            """,
            (sid, tid, grain, stype, curr_start),
        )
        g_curr = dict(cur.fetchone() or {})
        curr_imp = int(g_curr.get("impressions") or 0)
        curr_clk = int(g_curr.get("clicks") or 0)
        curr_pos = round(float(g_curr["pos_weight"]) / curr_imp, 2) if curr_imp > 0 and g_curr.get("pos_weight") is not None else None
        curr_ctr = round(curr_clk / curr_imp, 4) if curr_imp > 0 else None

        # Previous window for position delta (positive = improved)
        cur.execute(
            """
            SELECT COALESCE(SUM(impressions), 0) AS impressions,
                   SUM(position * impressions) AS pos_weight
              FROM gsc_query_positions
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND dimension_grain = %s
               AND search_type = %s
               AND metric_date >= %s
               AND metric_date <= %s
            """,
            (sid, tid, grain, stype, prev_start, prev_end),
        )
        g_prev = dict(cur.fetchone() or {})
        prev_imp = int(g_prev.get("impressions") or 0)
        prev_pos = round(float(g_prev["pos_weight"]) / prev_imp, 2) if prev_imp > 0 and g_prev.get("pos_weight") is not None else None
        pos_delta = round(prev_pos - curr_pos, 2) if (prev_pos is not None and curr_pos is not None) else None

        # Bucket counts by distinct normalized query text (avoids inflating across countries)
        cur.execute(
            """
            SELECT LOWER(TRIM(query_text)) AS qk,
                   SUM(impressions) AS imp,
                   SUM(position * impressions) AS pos_weight,
                   AVG(position) AS avg_pos
              FROM gsc_query_positions
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND dimension_grain = %s
               AND search_type = %s
               AND metric_date >= %s
             GROUP BY LOWER(TRIM(query_text))
            """,
            (sid, tid, grain, stype, curr_start),
        )
        buckets = {"top_3": 0, "top_10": 0, "page_2": 0, "beyond_20": 0}
        for r in cur.fetchall():
            imp = int(r.get("imp") or 0)
            q_pos = (float(r["pos_weight"]) / imp) if (imp > 0 and r.get("pos_weight") is not None) else float(r.get("avg_pos") or 100.0)
            buckets[classify_position_bucket(q_pos)] += 1

        # 2. SearXNG proxy summary (latest snapshot per query_hash in window)
        cur.execute(
            """
            SELECT DISTINCT ON (query_hash)
                   status, reliability_label, site_found, best_proxy_rank,
                   brand_mentioned, observed_at
              FROM geo_visibility_snapshots
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND observed_at >= NOW() - make_interval(days => %s)
             ORDER BY query_hash, observed_at DESC, snapshot_id ASC
            """,
            (sid, tid, eff_days),
        )
        latest_snaps = [dict(r) for r in cur.fetchall()]

    proxy_snaps = [s for s in latest_snaps if s.get("reliability_label") == "proxy"]
    unverified_snaps = [s for s in latest_snaps if s.get("reliability_label") != "proxy"]
    found_snaps = [s for s in proxy_snaps if s.get("site_found")]
    brand_snaps = [s for s in proxy_snaps if s.get("brand_mentioned")]
    ranks = [int(s["best_proxy_rank"]) for s in found_snaps if s.get("best_proxy_rank") is not None]
    vis_pct = round(100.0 * len(found_snaps) / len(proxy_snaps), 1) if proxy_snaps else None
    brand_pct = round(100.0 * len(brand_snaps) / len(proxy_snaps), 1) if proxy_snaps else None
    avg_proxy_rank = round(sum(ranks) / len(ranks), 2) if ranks else None
    latest_obs = max((s["observed_at"] for s in latest_snaps if s.get("observed_at")), default=None)

    prov = provenance.get_site_provenance_summary(sid, tenant_id=tid, conn=conn)
    vis_gaps = [
        g for g in (prov.get("open_gaps") or [])
        if g.get("source_key") in (GSC_SOURCE_KEY, SEARXNG_SOURCE_KEY)
    ]

    return {
        "site_id": sid,
        "days": eff_days,
        "gsc": {
            "source_key": GSC_SOURCE_KEY,
            "label": GSC_LABEL,
            "reliability": GSC_RELIABILITY,
            "dimension_grain": grain,
            "queries_count": int(g_curr.get("queries_count") or 0),
            "clicks": curr_clk,
            "impressions": curr_imp,
            "weighted_ctr": curr_ctr,
            "weighted_position": curr_pos,
            "position_delta": pos_delta,
            "bucket_counts": buckets,
            "latest_date": g_curr["latest_date"].isoformat() if g_curr.get("latest_date") else None,
            "caveats": GSC_CAVEATS,
        },
        "searxng_proxy": {
            "source_key": SEARXNG_SOURCE_KEY,
            "label": SEARXNG_LABEL,
            "reliability": SEARXNG_RELIABILITY,
            "proxy_snapshots": len(proxy_snaps),
            "unverified_snapshots": len(unverified_snaps),
            "site_found_count": len(found_snaps),
            "visibility_rate_pct": vis_pct,
            "brand_mention_rate_pct": brand_pct,
            "avg_proxy_rank": avg_proxy_rank,
            "latest_observed_at": latest_obs.isoformat() if latest_obs else None,
            "caveat": SEARXNG_CAVEAT,
        },
        "open_gaps": vis_gaps,
    }


def list_gsc_queries(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    dimension_grain: str = "full",
    bucket: str | None = None,
    device: str | None = None,
    country: str | None = None,
    search_type: str | None = None,
    sort: str = "impressions",
    order: str = "desc",
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    if sort not in _GSC_SORT_MAP:
        raise ValueError(f"Invalid sort key; allowed: {sorted(_GSC_SORT_MAP)}")
    ord_sql = "ASC" if str(order).lower() == "asc" else ("DESC" if str(order).lower() == "desc" else "")
    if not ord_sql:
        raise ValueError("Invalid order; must be asc or desc")
    grain = str(dimension_grain or "full").strip().lower()
    if grain not in ALLOWED_GRAINS:
        raise ValueError("Invalid dimension_grain")
    if bucket and bucket not in ALLOWED_BUCKETS:
        raise ValueError("Invalid bucket filter")
    if device and device.upper() not in ALLOWED_DEVICES:
        raise ValueError("Invalid device filter")
    if search_type and search_type.lower() not in ALLOWED_SEARCH_TYPES:
        raise ValueError("Invalid search_type filter")

    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "dimension_grain = %s",
        "metric_date >= %s",
    ]
    start_date = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=max(1, min(90, int(days))) - 1)
    params: list[Any] = [str(site_id), str(tenant_id), grain, start_date]
    if bucket:
        clauses.append("position_bucket = %s")
        params.append(bucket)
    if device:
        clauses.append("device = %s")
        params.append(device.upper())
    if country:
        clauses.append("country = %s")
        params.append(normalize_country(country))
    if search_type:
        clauses.append("search_type = %s")
        params.append(search_type.lower())

    where_sql = " AND ".join(clauses)
    sort_col = _GSC_SORT_MAP[sort]
    eff_lim = max(1, min(200, int(limit)))
    eff_off = max(0, int(offset))

    with provenance._cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*) AS cnt FROM gsc_query_positions WHERE {where_sql}", params)
        total = int((cur.fetchone() or {}).get("cnt") or 0)
        cur.execute(
            f"""
            SELECT metric_date, query_text, query_hash, page_url, country, device,
                   search_type, dimension_grain, clicks, impressions, ctr, position,
                   position_bucket, gsc_property, synced_at
              FROM gsc_query_positions
             WHERE {where_sql}
             ORDER BY {sort_col} {ord_sql}, row_id ASC
             LIMIT %s OFFSET %s
            """,
            [*params, eff_lim, eff_off],
        )
        items = [
            {
                **dict(r),
                "metric_date": r["metric_date"].isoformat() if r.get("metric_date") else None,
                "synced_at": r["synced_at"].isoformat() if r.get("synced_at") else None,
                "ctr": float(r["ctr"]),
                "position": float(r["position"]),
            }
            for r in cur.fetchall()
        ]
    return {
        "site_id": str(site_id),
        "reliability": GSC_RELIABILITY,
        "total": total,
        "limit": eff_lim,
        "offset": eff_off,
        "items": items,
    }


def list_serp_snapshots(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    status: str | None = None,
    query_type: str | None = None,
    include_rankings: bool = False,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    if status and status not in ALLOWED_SNAPSHOT_STATUSES:
        raise ValueError("Invalid status filter")
    if query_type and query_type not in ALLOWED_QUERY_TYPES:
        raise ValueError("Invalid query_type filter")

    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "observed_at >= NOW() - make_interval(days => %s)",
    ]
    params: list[Any] = [str(site_id), str(tenant_id), max(1, min(90, int(days)))]
    if status:
        clauses.append("status = %s")
        params.append(status)
    if query_type:
        clauses.append("query_type = %s")
        params.append(query_type)
    where_sql = " AND ".join(clauses)
    eff_lim = max(1, min(100, int(limit)))
    eff_off = max(0, int(offset))

    with provenance._cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*) AS cnt FROM geo_visibility_snapshots WHERE {where_sql}", params)
        total = int((cur.fetchone() or {}).get("cnt") or 0)
        cur.execute(
            f"""
            SELECT snapshot_id::text AS snapshot_id, target_id::text AS target_id,
                   run_id, source_key, query_text, query_hash, query_type,
                   locale, country, engines_requested, engines_responded,
                   unresponsive_engines, status, reliability_label, total_results,
                   site_found, best_proxy_rank, best_proxy_url, brand_mentioned,
                   top_competitor_domains, observed_at
              FROM geo_visibility_snapshots
             WHERE {where_sql}
             ORDER BY observed_at DESC, snapshot_id ASC
             LIMIT %s OFFSET %s
            """,
            [*params, eff_lim, eff_off],
        )
        items = [
            {
                **dict(r),
                "observed_at": r["observed_at"].isoformat() if r.get("observed_at") else None,
            }
            for r in cur.fetchall()
        ]
        if include_rankings and items:
            snap_ids = [it["snapshot_id"] for it in items]
            cur.execute(
                """
                SELECT snapshot_id::text AS snapshot_id, result_rank, result_url,
                       result_host, result_apex_domain, is_target_site, engine,
                       result_title, result_snippet, reliability_label, engines_list, engine_positions
                  FROM serp_rankings
                 WHERE snapshot_id = ANY(%s::uuid[])
                   AND site_id = %s::uuid
                   AND tenant_id = %s::uuid
                 ORDER BY snapshot_id, result_rank ASC
                """,
                (snap_ids, str(site_id), str(tenant_id)),
            )
            by_snap: dict[str, list[dict[str, Any]]] = {}
            for r in cur.fetchall():
                by_snap.setdefault(str(r["snapshot_id"]), []).append(dict(r))
            for it in items:
                it["rankings"] = by_snap.get(it["snapshot_id"], [])

    return {
        "site_id": str(site_id),
        "label": SEARXNG_LABEL,
        "caveat": SEARXNG_CAVEAT,
        "total": total,
        "limit": eff_lim,
        "offset": eff_off,
        "items": items,
    }


def list_visibility_targets(
    site_id: str,
    tenant_id: str,
    *,
    is_active: bool | None = None,
    query_source: str | None = None,
    query_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    if query_source and query_source not in ALLOWED_TARGET_SOURCES:
        raise ValueError("Invalid query_source filter")
    if query_type and query_type not in ALLOWED_QUERY_TYPES:
        raise ValueError("Invalid query_type filter")

    clauses = ["site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [str(site_id), str(tenant_id)]
    if is_active is not None:
        clauses.append("is_active = %s")
        params.append(bool(is_active))
    if query_source:
        clauses.append("query_source = %s")
        params.append(query_source)
    if query_type:
        clauses.append("query_type = %s")
        params.append(query_type)
    where_sql = " AND ".join(clauses)
    eff_lim = max(1, min(200, int(limit)))
    eff_off = max(0, int(offset))

    with provenance._cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*) AS cnt FROM visibility_targets WHERE {where_sql}", params)
        total = int((cur.fetchone() or {}).get("cnt") or 0)
        cur.execute(
            f"""
            SELECT target_id::text AS target_id, query_text, query_norm, query_hash,
                   query_source, query_type, locale, country, search_type,
                   priority, is_active, last_gsc_seen_at, last_serp_checked_at,
                   created_at, updated_at
              FROM visibility_targets
             WHERE {where_sql}
             ORDER BY priority DESC, last_serp_checked_at ASC NULLS FIRST, target_id ASC
             LIMIT %s OFFSET %s
            """,
            [*params, eff_lim, eff_off],
        )
        items = [
            {
                **dict(r),
                "last_gsc_seen_at": r["last_gsc_seen_at"].isoformat() if r.get("last_gsc_seen_at") else None,
                "last_serp_checked_at": r["last_serp_checked_at"].isoformat() if r.get("last_serp_checked_at") else None,
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            }
            for r in cur.fetchall()
        ]
    return {
        "site_id": str(site_id),
        "total": total,
        "limit": eff_lim,
        "offset": eff_off,
        "items": items,
    }


__all__ = [
    "GSC_CAVEATS",
    "SEARXNG_CAVEAT",
    "get_visibility_summary",
    "list_gsc_queries",
    "list_serp_snapshots",
    "list_visibility_targets",
]
