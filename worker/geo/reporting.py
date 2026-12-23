"""Read-only tenant-scoped reporting queries for Phase B #5 GEO citation probes."""
from __future__ import annotations

from typing import Any

from worker import provenance
from worker.backlinks.parser import extract_apex_domain
from worker.geo import (
    ALLOWED_PROBE_STATUSES,
    ALLOWED_QUERY_TYPES,
    GEO_CAVEAT,
    GEO_RELIABILITY,
    GEO_SOURCE_KEY,
)


def _pct(num: int, den: int) -> float | None:
    return round(100.0 * num / den, 1) if den > 0 else None


def get_geo_probe_summary(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    conn: Any = None,
) -> dict[str, Any]:
    """Return branded vs non-branded proxy visibility summary excluding failed/unverified probes."""
    eff_days = max(1, min(90, int(days)))
    sid = str(site_id)
    tid = str(tenant_id)
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*)::int AS total_probes,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached'))::int AS valid_probes,
                   COUNT(*) FILTER (WHERE status NOT IN ('ok', 'partial', 'cached'))::int AS unverified_probes,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'branded')::int AS b_probes,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'branded' AND brand_mentioned)::int AS b_mentioned,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'branded' AND target_cited)::int AS b_cited,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'non_branded')::int AS nb_probes,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'non_branded' AND brand_mentioned)::int AS nb_mentioned,
                   COUNT(*) FILTER (WHERE status IN ('ok', 'partial', 'cached') AND query_type = 'non_branded' AND target_cited)::int AS nb_cited,
                   COALESCE(SUM(rejected_citations_count), 0)::int AS rejected_total,
                   COUNT(*) FILTER (WHERE injection_detected)::int AS injection_count,
                   COALESCE(SUM(prompt_tokens), 0)::int AS prompt_tokens,
                   COALESCE(SUM(completion_tokens), 0)::int AS completion_tokens,
                   COALESCE(SUM(estimated_cost_usd), 0)::float AS estimated_cost_usd
              FROM geo_citation_probes
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND probed_at >= NOW() - make_interval(days => %s)
            """,
            (sid, tid, eff_days),
        )
        agg = cur.fetchone() or {}

        cur.execute(
            """
            SELECT DISTINCT model_used
              FROM geo_citation_probes
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND model_used <> ''
               AND probed_at >= NOW() - make_interval(days => %s)
             ORDER BY model_used ASC
            """,
            (sid, tid, eff_days),
        )
        models_used = [str(r["model_used"]) for r in (cur.fetchall() or [])]

        cur.execute(
            """
            SELECT cited_apex_domain AS apex_domain,
                   COUNT(*)::int AS citation_count,
                   BOOL_OR(is_target_site) AS is_target_site
              FROM geo_citation_mentions
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND probed_at >= NOW() - make_interval(days => %s)
             GROUP BY cited_apex_domain
             ORDER BY citation_count DESC, cited_apex_domain ASC
             LIMIT 10
            """,
            (sid, tid, eff_days),
        )
        top_domains = [
            {
                "apex_domain": str(r["apex_domain"]),
                "citation_count": int(r["citation_count"] or 0),
                "is_target_site": bool(r["is_target_site"]),
            }
            for r in (cur.fetchall() or [])
        ]

        cur.execute(
            """
            SELECT gap_code, severity, message, status, last_seen_at
              FROM data_gaps
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND source_key = %s
               AND status = 'open'
             ORDER BY last_seen_at DESC
             LIMIT 10
            """,
            (sid, tid, GEO_SOURCE_KEY),
        )
        open_gaps = []
        for g in (cur.fetchall() or []):
            d = dict(g)
            if d.get("last_seen_at") is not None:
                d["last_seen_at"] = d["last_seen_at"].isoformat()
            open_gaps.append(d)

    b_p = int(agg.get("b_probes") or 0)
    b_m = int(agg.get("b_mentioned") or 0)
    b_c = int(agg.get("b_cited") or 0)
    nb_p = int(agg.get("nb_probes") or 0)
    nb_m = int(agg.get("nb_mentioned") or 0)
    nb_c = int(agg.get("nb_cited") or 0)

    return {
        "site_id": sid,
        "source_key": GEO_SOURCE_KEY,
        "reliability": GEO_RELIABILITY,
        "caveat": GEO_CAVEAT,
        "days": eff_days,
        "total_probes": int(agg.get("total_probes") or 0),
        "valid_probes": int(agg.get("valid_probes") or 0),
        "unverified_probes": int(agg.get("unverified_probes") or 0),
        "branded": {
            "probes": b_p,
            "mentioned_count": b_m,
            "mention_rate_pct": _pct(b_m, b_p),
            "cited_count": b_c,
            "citation_rate_pct": _pct(b_c, b_p),
        },
        "non_branded": {
            "probes": nb_p,
            "mentioned_count": nb_m,
            "mention_rate_pct": _pct(nb_m, nb_p),
            "cited_count": nb_c,
            "citation_rate_pct": _pct(nb_c, nb_p),
        },
        "top_cited_domains": top_domains,
        "rejected_citations_total": int(agg.get("rejected_total") or 0),
        "injection_detected_count": int(agg.get("injection_count") or 0),
        "models_used": models_used,
        "prompt_tokens": int(agg.get("prompt_tokens") or 0),
        "completion_tokens": int(agg.get("completion_tokens") or 0),
        "estimated_cost_usd": round(float(agg.get("estimated_cost_usd") or 0.0), 6),
        "open_gaps": open_gaps,
    }


def list_geo_probe_runs(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    status: str | None = None,
    query_type: str | None = None,
    include_citations: bool = False,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    """Return paginated ``geo_citation_probes`` scoped to ``(site_id, tenant_id)``."""
    eff_days = max(1, min(90, int(days)))
    eff_limit = max(1, min(100, int(limit)))
    eff_offset = max(0, int(offset))
    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "probed_at >= NOW() - make_interval(days => %s)",
    ]
    params: list[Any] = [str(site_id), str(tenant_id), eff_days]
    if status:
        if status not in ALLOWED_PROBE_STATUSES:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    if query_type:
        if query_type not in ALLOWED_QUERY_TYPES:
            raise ValueError(f"invalid query_type: {query_type}")
        clauses.append("query_type = %s")
        params.append(query_type)
    where_sql = " AND ".join(clauses)

    with provenance._cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM geo_citation_probes WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT probe_id::text AS probe_id, run_id, target_id::text AS target_id,
                   snapshot_id::text AS snapshot_id, source_key, query_text, query_hash,
                   query_type, locale, country, device_class, status, reliability_label,
                   brand_mentioned, target_cited, mention_sentiment, mention_position,
                   answer_summary, candidate_urls_count, valid_citations_count,
                   rejected_citations_count, competitor_domains_cited, prompt_version,
                   task_profile, model_used, prompt_tokens, completion_tokens,
                   estimated_cost_usd, injection_detected, error_code,
                   fetch_id::text AS fetch_id, probed_at
              FROM geo_citation_probes
             WHERE {where_sql}
             ORDER BY probed_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_limit, eff_offset]),
        )
        items = []
        probe_ids: list[str] = []
        for r in (cur.fetchall() or []):
            d = dict(r)
            if d.get("probed_at") is not None:
                d["probed_at"] = d["probed_at"].isoformat()
            d["estimated_cost_usd"] = round(float(d.get("estimated_cost_usd") or 0.0), 6)
            items.append(d)
            probe_ids.append(str(d["probe_id"]))

        if include_citations and probe_ids:
            cur.execute(
                """
                SELECT mention_id, probe_id::text AS probe_id, citation_index, candidate_rank,
                       cited_url, cited_host, cited_apex_domain, is_target_site,
                       source_title, claim_snippet, probed_at
                  FROM geo_citation_mentions
                 WHERE probe_id = ANY(%s::uuid[])
                   AND site_id = %s::uuid
                   AND tenant_id = %s::uuid
                 ORDER BY probe_id, citation_index ASC
                """,
                (probe_ids, str(site_id), str(tenant_id)),
            )
            by_probe: dict[str, list[dict[str, Any]]] = {}
            for c in (cur.fetchall() or []):
                cd = dict(c)
                if cd.get("probed_at") is not None:
                    cd["probed_at"] = cd["probed_at"].isoformat()
                by_probe.setdefault(str(cd["probe_id"]), []).append(cd)
            for item in items:
                item["citations"] = by_probe.get(str(item["probe_id"]), [])

    return {
        "site_id": str(site_id),
        "source_key": GEO_SOURCE_KEY,
        "reliability": GEO_RELIABILITY,
        "caveat": GEO_CAVEAT,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "items": items,
    }


def list_geo_citations(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    target_only: bool = False,
    domain: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    """Return paginated verified ``geo_citation_mentions`` scoped to ``(site_id, tenant_id)``."""
    eff_days = max(1, min(90, int(days)))
    eff_limit = max(1, min(200, int(limit)))
    eff_offset = max(0, int(offset))
    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "probed_at >= NOW() - make_interval(days => %s)",
    ]
    params: list[Any] = [str(site_id), str(tenant_id), eff_days]
    if target_only:
        clauses.append("is_target_site = TRUE")
    if domain:
        apex = extract_apex_domain(str(domain).strip().lower())
        if not apex:
            return {
                "site_id": str(site_id),
                "source_key": GEO_SOURCE_KEY,
                "reliability": GEO_RELIABILITY,
                "caveat": GEO_CAVEAT,
                "total": 0,
                "limit": eff_limit,
                "offset": eff_offset,
                "items": [],
            }
        clauses.append("cited_apex_domain = %s")
        params.append(apex)
    where_sql = " AND ".join(clauses)

    with provenance._cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM geo_citation_mentions WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT mention_id, probe_id::text AS probe_id, citation_index, candidate_rank,
                   cited_url, cited_host, cited_apex_domain, is_target_site,
                   source_title, claim_snippet, probed_at
              FROM geo_citation_mentions
             WHERE {where_sql}
             ORDER BY probed_at DESC, citation_index ASC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_limit, eff_offset]),
        )
        items = []
        for r in (cur.fetchall() or []):
            d = dict(r)
            if d.get("probed_at") is not None:
                d["probed_at"] = d["probed_at"].isoformat()
            items.append(d)

    return {
        "site_id": str(site_id),
        "source_key": GEO_SOURCE_KEY,
        "reliability": GEO_RELIABILITY,
        "caveat": GEO_CAVEAT,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "items": items,
    }


__all__ = ["get_geo_probe_summary", "list_geo_citations", "list_geo_probe_runs"]
