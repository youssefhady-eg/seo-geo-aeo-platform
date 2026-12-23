"""Bounded LLM + SearXNG GEO citation probe runner (Phase B #5)."""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from worker import llm_orchestrator, provenance
from worker.geo import (
    ALLOWED_DEVICE_CLASSES,
    ALLOWED_QUERY_TYPES,
    GEO_CAVEAT,
    GEO_PROMPT_VERSION,
    GEO_RELIABILITY,
    GEO_SOURCE_KEY,
    GeoProbeQuotaError,
    TRANSIENT_GEO_GAPS,
    geo_probe_config,
)
from worker.geo.prompt import build_probe_messages
from worker.geo.validator import validate_probe_response
from worker.llm_orchestrator import LLMOrchestratorError, TokenCapExceededError
from worker.visibility import VisibilityQuotaError, searxng_runner

log = logging.getLogger("worker.geo.runner")


def _insert_probe(
    conn: Any,
    *,
    tid: str,
    sid: str,
    run_id: str,
    target_id: str | None,
    snapshot_id: str | None,
    query_text: str,
    query_hash: str,
    query_type: str,
    locale: str,
    country: str,
    device_class: str,
    status: str,
    reliability_label: str,
    brand_mentioned: bool = False,
    target_cited: bool = False,
    mention_sentiment: str = "unknown",
    mention_position: int | None = None,
    answer_summary: str = "",
    candidate_urls_count: int = 0,
    valid_citations_count: int = 0,
    rejected_citations_count: int = 0,
    competitor_domains_cited: list[str] | None = None,
    task_profile: str = "tier2_fast",
    model_used: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    injection_detected: bool = False,
    error_code: str | None = None,
    fetch_id: str | None = None,
    citations: list[dict[str, Any]] | None = None,
) -> str:
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO geo_citation_probes (
                tenant_id, site_id, run_id, target_id, snapshot_id, source_key,
                query_text, query_hash, query_type, locale, country, device_class,
                status, reliability_label, brand_mentioned, target_cited,
                mention_sentiment, mention_position, answer_summary,
                candidate_urls_count, valid_citations_count, rejected_citations_count,
                competitor_domains_cited, prompt_version, task_profile, model_used,
                prompt_tokens, completion_tokens, estimated_cost_usd,
                injection_detected, error_code, fetch_id
            ) VALUES (
                %s::uuid, %s::uuid, %s, %s::uuid, %s::uuid, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s,
                %s::jsonb, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s::uuid
            )
            RETURNING probe_id::text AS probe_id
            """,
            (
                tid, sid, run_id, target_id, snapshot_id, GEO_SOURCE_KEY,
                query_text[:300], query_hash, query_type, locale[:16], country[:3], device_class,
                status, reliability_label, bool(brand_mentioned), bool(target_cited),
                mention_sentiment, mention_position, answer_summary[:2000],
                int(candidate_urls_count), int(valid_citations_count), int(rejected_citations_count),
                json.dumps(list(competitor_domains_cited or [])), GEO_PROMPT_VERSION, task_profile[:64], str(model_used or "")[:128],
                max(0, int(prompt_tokens or 0)), max(0, int(completion_tokens or 0)), max(0.0, float(estimated_cost_usd or 0.0)),
                bool(injection_detected), (str(error_code)[:100] if error_code else None), fetch_id,
            ),
        )
        probe_id = str(cur.fetchone()["probe_id"])
        for c in (citations or []):
            cur.execute(
                """
                INSERT INTO geo_citation_mentions (
                    probe_id, tenant_id, site_id, citation_index, candidate_rank,
                    cited_url, cited_host, cited_apex_domain, is_target_site,
                    source_title, claim_snippet
                ) VALUES (
                    %s::uuid, %s::uuid, %s::uuid, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s
                )
                ON CONFLICT (probe_id, cited_url) DO NOTHING
                """,
                (
                    probe_id, tid, sid, int(c["citation_index"]), int(c["candidate_rank"]),
                    str(c["cited_url"])[:1024], str(c["cited_host"])[:255], str(c["cited_apex_domain"])[:255],
                    bool(c["is_target_site"]), str(c.get("source_title") or "")[:300], str(c.get("claim_snippet") or "")[:300],
                ),
            )
    return probe_id


def _load_fresh_snapshot(
    sid: str,
    tid: str,
    query_hash: str,
    *,
    locale: str,
    country: str,
    max_age_sec: int,
    max_candidates: int,
    conn: Any = None,
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT snapshot_id::text AS snapshot_id, status
              FROM geo_visibility_snapshots
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND query_hash = %s
               AND locale = %s
               AND country = %s
               AND status IN ('ok', 'cached', 'partial')
               AND observed_at >= NOW() - make_interval(secs => %s)
             ORDER BY observed_at DESC
             LIMIT 1
            """,
            (sid, tid, query_hash, locale[:16], country[:3], int(max_age_sec)),
        )
        snap = cur.fetchone()
        if not snap:
            return None, None, []
        snap_id = str(snap["snapshot_id"])
        snap_status = str(snap["status"])
        cur.execute(
            """
            SELECT result_rank, result_url, result_host, result_apex_domain,
                   is_target_site, result_title, result_snippet
              FROM serp_rankings
             WHERE snapshot_id = %s::uuid
               AND site_id = %s::uuid
               AND tenant_id = %s::uuid
             ORDER BY result_rank ASC
             LIMIT %s
            """,
            (snap_id, sid, tid, int(max_candidates)),
        )
        rankings = [dict(r) for r in (cur.fetchall() or [])]
        return snap_id, snap_status, rankings


def run_geo_probes(
    site_id: str,
    site: dict[str, Any],
    *,
    limit: int = 5,
    query_type: str | None = None,
    device_class: str = "desktop",
    reuse_serp_snapshot: bool = True,
    force_refresh: bool = False,
    llm_complete_fn: Any = None,
    serp_fetch_fn: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Run bounded LLM + SearXNG GEO citation probes for one site."""
    cfg = geo_probe_config()
    sid = str(site_id)
    tid = str(site.get("tenant_id") or "")
    domain = str(site.get("domain") or "")
    mj = site.get("market_json") if isinstance(site.get("market_json"), dict) else {}
    if not tid or not domain:
        raise ValueError("site tenant_id and domain are required")
    if query_type is not None and query_type not in ALLOWED_QUERY_TYPES:
        raise ValueError(f"invalid query_type: {query_type}")
    eff_device = str(device_class or "desktop").strip().lower()
    if eff_device not in ALLOWED_DEVICE_CLASSES:
        raise ValueError(f"invalid device_class: {device_class}")
    eff_limit = max(1, min(int(cfg["max_queries_per_run"]), 10, int(limit)))
    run_id = uuid.uuid4().hex[:16]
    deadline = time.monotonic() + float(cfg["run_budget_sec"])

    # Default wrapper binds run_id so custom test injectors taking (site_id, site, target_row, *, conn=None) never hit TypeError.
    def _default_serp_fetch(s_id: str, s_obj: dict[str, Any], t_row: dict[str, Any], *, conn: Any = None) -> dict[str, Any]:
        return searxng_runner.fetch_single_searxng_query(s_id, s_obj, t_row, run_id=run_id, conn=conn)

    fetch_serp = serp_fetch_fn or _default_serp_fetch
    call_llm = llm_complete_fn or llm_orchestrator.complete

    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT vt.target_id::text AS target_id, vt.query_text, vt.query_hash,
                   vt.query_type, vt.locale, vt.country
              FROM visibility_targets vt
              LEFT JOIN LATERAL (
                  SELECT MAX(probed_at) AS last_probed_at
                    FROM geo_citation_probes gp
                   WHERE gp.site_id = vt.site_id
                     AND gp.tenant_id = vt.tenant_id
                     AND gp.target_id = vt.target_id
              ) lp ON TRUE
             WHERE vt.site_id = %s::uuid
               AND vt.tenant_id = %s::uuid
               AND vt.is_active = TRUE
               AND (%s::text IS NULL OR vt.query_type = %s::text)
             ORDER BY vt.priority DESC, lp.last_probed_at ASC NULLS FIRST, vt.target_id ASC
             LIMIT %s
            """,
            (sid, tid, query_type, query_type, eff_limit),
        )
        targets = [dict(r) for r in (cur.fetchall() or [])]

    stats: dict[str, Any] = {
        "site_id": sid,
        "run_id": run_id,
        "source_key": GEO_SOURCE_KEY,
        "reliability": GEO_RELIABILITY,
        "caveat": GEO_CAVEAT,
        "queries_selected": len(targets),
        "queries_ok": 0,
        "queries_partial": 0,
        "queries_cached": 0,
        "queries_unverified": 0,
        "llm_calls_attempted": 0,
        "valid_citations_total": 0,
        "rejected_citations_total": 0,
        "injection_detected_count": 0,
        "aborted": False,
        "truncated": False,
        "stopped_reason": None,
        "results": [],
    }
    if not targets:
        return stats

    def _append_result(
        probe_id: str,
        t: dict[str, Any],
        status: str,
        *,
        brand_mentioned: bool = False,
        target_cited: bool = False,
        valid_cites: int = 0,
        rejected_cites: int = 0,
        injection_detected: bool = False,
        error_code: str | None = None,
    ) -> None:
        stats["results"].append({
            "probe_id": probe_id,
            "target_id": t.get("target_id"),
            "query_text": str(t.get("query_text") or ""),
            "query_type": str(t.get("query_type") or "non_branded"),
            "status": status,
            "brand_mentioned": bool(brand_mentioned),
            "target_cited": bool(target_cited),
            "valid_citations_count": int(valid_cites),
            "rejected_citations_count": int(rejected_cites),
            "injection_detected": bool(injection_detected),
            "error_code": error_code,
        })

    for t in targets:
        target_id = str(t["target_id"]) if t.get("target_id") else None
        q_text = str(t["query_text"])
        q_hash = str(t["query_hash"])
        q_type = str(t.get("query_type") or "non_branded")
        locale = str(t.get("locale") or "en")
        country = str(t.get("country") or "ZZZ")

        cache_key = provenance.compute_cache_key(
            tid,
            sid,
            GEO_SOURCE_KEY,
            f"/q/{q_hash}",
            strategy=GEO_PROMPT_VERSION,
            device=eff_device,
            locale=f"{locale}|{country}",
        )

        # 1. Probe-level cache check (zero SearXNG & zero LLM spend on hit)
        if not force_refresh:
            cached = provenance.get_cached_fetch(cache_key, conn=conn)
            if cached and isinstance(cached.get("cached_payload"), dict):
                cp = cached["cached_payload"]
                c_cites = [c for c in (cp.get("valid_citations") or []) if isinstance(c, dict)]
                pid = _insert_probe(
                    conn,
                    tid=tid, sid=sid, run_id=run_id, target_id=target_id,
                    snapshot_id=cp.get("snapshot_id"),
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country, device_class=eff_device,
                    status="cached", reliability_label="proxy",
                    brand_mentioned=bool(cp.get("brand_mentioned")),
                    target_cited=bool(cp.get("target_cited")),
                    mention_sentiment=str(cp.get("mention_sentiment") or "unknown"),
                    mention_position=cp.get("mention_position"),
                    answer_summary=str(cp.get("answer_summary") or ""),
                    candidate_urls_count=int(cp.get("candidate_urls_count") or 0),
                    valid_citations_count=len(c_cites),
                    rejected_citations_count=int(cp.get("rejected_citations_count") or 0),
                    competitor_domains_cited=list(cp.get("competitor_domains_cited") or []),
                    task_profile=cfg["task_profile"],
                    model_used=str(cp.get("model_used") or ""),
                    injection_detected=bool(cp.get("injection_detected")),
                    fetch_id=cached.get("fetch_id"),
                    citations=c_cites,
                )
                stats["queries_cached"] += 1
                stats["valid_citations_total"] += len(c_cites)
                stats["rejected_citations_total"] += int(cp.get("rejected_citations_count") or 0)
                if cp.get("injection_detected"):
                    stats["injection_detected_count"] += 1
                _append_result(
                    pid, t, "cached",
                    brand_mentioned=bool(cp.get("brand_mentioned")),
                    target_cited=bool(cp.get("target_cited")),
                    valid_cites=len(c_cites),
                    rejected_cites=int(cp.get("rejected_citations_count") or 0),
                    injection_detected=bool(cp.get("injection_detected")),
                )
                continue

        # 2. Candidate acquisition (fresh snapshot or single-query SearXNG fetch)
        snap_id: str | None = None
        snap_status: str | None = None
        candidates: list[dict[str, Any]] = []
        if reuse_serp_snapshot:
            snap_id, snap_status, candidates = _load_fresh_snapshot(
                sid, tid, q_hash,
                locale=locale,
                country=country,
                max_age_sec=int(cfg["serp_max_age_seconds"]),
                max_candidates=int(cfg["max_candidates"]),
                conn=conn,
            )

        if not snap_id or not candidates:
            try:
                serp_res = fetch_serp(sid, site, t, conn=conn)
            except VisibilityQuotaError as exc:
                serp_res = {
                    "snapshot_id": None,
                    "status": "rate_limited",
                    "error_code": exc.reason,
                    "rankings": [],
                }
            snap_id = serp_res.get("snapshot_id")
            snap_status = str(serp_res.get("status") or "error")
            candidates = list(serp_res.get("rankings") or [])[: int(cfg["max_candidates"])]
            serp_err = serp_res.get("error_code")

            if snap_status in ("blocked", "captcha", "rate_limited"):
                pid = _insert_probe(
                    conn,
                    tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country, device_class=eff_device,
                    status=snap_status, reliability_label="unverified",
                    task_profile=cfg["task_profile"],
                    error_code=serp_err or snap_status,
                )
                provenance.upsert_data_gap(
                    tenant_id=tid, site_id=sid, source_key=GEO_SOURCE_KEY,
                    gap_code="geo_probe_serp_blocked", severity="warning",
                    message=f"SearXNG candidate fetch {snap_status} ({serp_err or snap_status}).",
                    conn=conn,
                )
                stats["queries_unverified"] += 1
                stats["aborted"] = True
                stats["stopped_reason"] = f"serp_{snap_status}"
                _append_result(pid, t, snap_status, error_code=serp_err or snap_status)
                break

            if snap_status in ("timeout", "error", "unverified") or not candidates:
                err_c = serp_err or ("no_candidates" if not candidates else snap_status)
                pid = _insert_probe(
                    conn,
                    tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country, device_class=eff_device,
                    status="unverified", reliability_label="unverified",
                    task_profile=cfg["task_profile"],
                    error_code=err_c,
                )
                stats["queries_unverified"] += 1
                _append_result(pid, t, "unverified", error_code=err_c)
                continue

        # 3. Budget check & daily geo_llm_probe quota reservation
        remaining = deadline - time.monotonic()
        if remaining < 5.0:
            stats["truncated"] = True
            stats["stopped_reason"] = "run_budget_exhausted"
            break

        quota = provenance.reserve_quota_slot(
            GEO_SOURCE_KEY,
            tenant_id=tid,
            site_id=sid,
            global_daily_limit=int(cfg["global_daily_cap"]),
            site_daily_limit=int(cfg["site_daily_cap"]),
            conn=conn,
        )
        if not quota.get("allowed"):
            q_reason = str(quota.get("reason") or "quota_check_failed")
            gap_code = (
                "geo_probe_quota_exceeded" if q_reason == "quota_exceeded"
                else ("geo_probe_backoff" if q_reason == "backoff" else "geo_probe_quota_check_failed")
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=GEO_SOURCE_KEY,
                gap_code=gap_code, severity="warning",
                message=f"GEO probe run denied ({q_reason}).", conn=conn,
            )
            provenance.record_fetch(
                source_key=GEO_SOURCE_KEY,
                status=("rate_limited" if q_reason == "quota_exceeded" else "unverified"),
                tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified",
                error_code=q_reason,
                meta={"reason": q_reason},
                conn=conn,
            )
            if stats["llm_calls_attempted"] == 0 and stats["queries_cached"] == 0 and stats["queries_unverified"] == 0:
                raise GeoProbeQuotaError(
                    429 if q_reason == "quota_exceeded" else 503,
                    q_reason,
                    GEO_SOURCE_KEY,
                    quota.get("backoff_until"),
                )
            stats["truncated"] = True
            stats["stopped_reason"] = q_reason
            break

        # 4. Build fenced untrusted-data prompt & invoke tool-free JSON LLM
        messages, inj_detected = build_probe_messages(
            query_text=q_text,
            locale=locale,
            country=country,
            candidates=candidates,
        )
        if inj_detected:
            stats["injection_detected_count"] += 1

        t0 = time.monotonic()
        stats["llm_calls_attempted"] += 1
        try:
            llm_res = call_llm(
                task=cfg["task_profile"],
                messages=messages,
                site_id=sid,
                tenant_id=tid,
                workflow=GEO_SOURCE_KEY,
                temperature=0.1,
                max_tokens=int(cfg["max_tokens"]),
                json_mode=True,
                timeout_sec=min(25.0, max(5.0, deadline - time.monotonic())),
            )
        except TokenCapExceededError:
            fid = provenance.record_fetch(
                source_key=GEO_SOURCE_KEY, status="rate_limited",
                tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", error_code="llm_budget_exceeded",
                meta={"reason": "llm_budget_exceeded"}, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=GEO_SOURCE_KEY,
                gap_code="geo_probe_llm_budget_exceeded", severity="warning",
                message="Per-site or fallback monthly LLM token cap exceeded during GEO probe.",
                last_fetch_id=fid, conn=conn,
            )
            pid = _insert_probe(
                conn,
                tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country, device_class=eff_device,
                status="quota_exceeded", reliability_label="unverified",
                candidate_urls_count=len(candidates),
                task_profile=cfg["task_profile"],
                injection_detected=inj_detected,
                error_code="llm_budget_exceeded",
                fetch_id=fid,
            )
            stats["queries_unverified"] += 1
            _append_result(pid, t, "quota_exceeded", injection_detected=inj_detected, error_code="llm_budget_exceeded")
            if stats["llm_calls_attempted"] == 1 and stats["queries_cached"] == 0 and stats["queries_unverified"] == 1:
                raise GeoProbeQuotaError(429, "llm_budget_exceeded", GEO_SOURCE_KEY)
            stats["truncated"] = True
            stats["stopped_reason"] = "llm_budget_exceeded"
            break
        except LLMOrchestratorError as exc:
            latency_ms = max(0, int((time.monotonic() - t0) * 1000))
            err_code = "llm_orchestrator_error"
            provenance.record_quota_outcome(
                GEO_SOURCE_KEY, tenant_id=tid, site_id=sid, status="error", error_code=err_code, conn=conn
            )
            fid = provenance.record_fetch(
                source_key=GEO_SOURCE_KEY, status="error",
                tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", error_code=err_code,
                error_detail=provenance.sanitize_error_detail(str(exc)),
                latency_ms=latency_ms, conn=conn,
            )
            pid = _insert_probe(
                conn,
                tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country, device_class=eff_device,
                status="error", reliability_label="unverified",
                candidate_urls_count=len(candidates),
                task_profile=cfg["task_profile"],
                injection_detected=inj_detected,
                error_code=err_code,
                fetch_id=fid,
            )
            stats["queries_unverified"] += 1
            _append_result(pid, t, "error", injection_detected=inj_detected, error_code=err_code)
            continue

        latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        usage = llm_res.get("usage") if isinstance(llm_res.get("usage"), dict) else {}
        model_used = str(llm_res.get("model_used") or "")
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        est_cost = float(usage.get("estimated_cost_usd") or 0.0)

        # 5. Deterministic validation against exact SearXNG candidate URLs
        val = validate_probe_response(
            llm_res.get("content") or "",
            candidates=candidates,
            domain=domain,
            market_json=mj,
            query_type=q_type,
        )
        if not val["ok"]:
            fid = provenance.record_fetch(
                source_key=GEO_SOURCE_KEY, status="unverified",
                tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", error_code="invalid_llm_json",
                latency_ms=latency_ms, conn=conn,
            )
            # Do NOT call record_quota_outcome(status='error') on a single JSON formatting glitch.
            pid = _insert_probe(
                conn,
                tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country, device_class=eff_device,
                status="unverified", reliability_label="unverified",
                candidate_urls_count=len(candidates),
                task_profile=cfg["task_profile"], model_used=model_used,
                prompt_tokens=p_tok, completion_tokens=c_tok, estimated_cost_usd=est_cost,
                injection_detected=inj_detected, error_code="invalid_llm_json",
                fetch_id=fid,
            )
            stats["queries_unverified"] += 1
            _append_result(pid, t, "unverified", injection_detected=inj_detected, error_code="invalid_llm_json")
            continue

        is_partial = snap_status == "partial"
        probe_status = "partial" if is_partial else "ok"
        valid_cites = val["valid_citations"]
        rej_cites = int(val["rejected_citations_count"])

        cached_payload = None
        if not is_partial:
            cached_payload = {
                "snapshot_id": snap_id,
                "answer_summary": val["answer_summary"],
                "brand_mentioned": val["brand_mentioned"],
                "target_cited": val["target_cited"],
                "mention_sentiment": val["mention_sentiment"],
                "mention_position": val["mention_position"],
                "candidate_urls_count": len(candidates),
                "valid_citations": valid_cites,
                "rejected_citations_count": rej_cites,
                "competitor_domains_cited": val["competitor_domains_cited"],
                "model_used": model_used,
                "injection_detected": inj_detected,
            }

        fid = provenance.record_fetch(
            source_key=GEO_SOURCE_KEY,
            status="ok",
            tenant_id=tid,
            site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            cache_key=(cache_key if not is_partial else None),
            cached_payload=cached_payload,
            ttl_seconds=(int(cfg["cache_ttl_seconds"]) if not is_partial else None),
            reliability_label="proxy",
            latency_ms=latency_ms,
            rows_affected=len(valid_cites),
            meta=({"partial": True} if is_partial else {"partial": False}),
            conn=conn,
        )
        if not is_partial:
            provenance.record_quota_outcome(GEO_SOURCE_KEY, tenant_id=tid, site_id=sid, status="ok", conn=conn)
            for gc in TRANSIENT_GEO_GAPS:
                provenance.resolve_data_gap(site_id=sid, source_key=GEO_SOURCE_KEY, gap_code=gc, conn=conn)
            stats["queries_ok"] += 1
        else:
            stats["queries_partial"] += 1

        pid = _insert_probe(
            conn,
            tid=tid, sid=sid, run_id=run_id, target_id=target_id, snapshot_id=snap_id,
            query_text=q_text, query_hash=q_hash, query_type=q_type,
            locale=locale, country=country, device_class=eff_device,
            status=probe_status, reliability_label="proxy",
            brand_mentioned=val["brand_mentioned"],
            target_cited=val["target_cited"],
            mention_sentiment=val["mention_sentiment"],
            mention_position=val["mention_position"],
            answer_summary=val["answer_summary"],
            candidate_urls_count=len(candidates),
            valid_citations_count=len(valid_cites),
            rejected_citations_count=rej_cites,
            competitor_domains_cited=val["competitor_domains_cited"],
            task_profile=cfg["task_profile"], model_used=model_used,
            prompt_tokens=p_tok, completion_tokens=c_tok, estimated_cost_usd=est_cost,
            injection_detected=inj_detected, fetch_id=fid,
            citations=valid_cites,
        )
        stats["valid_citations_total"] += len(valid_cites)
        stats["rejected_citations_total"] += rej_cites
        _append_result(
            pid, t, probe_status,
            brand_mentioned=val["brand_mentioned"],
            target_cited=val["target_cited"],
            valid_cites=len(valid_cites),
            rejected_cites=rej_cites,
            injection_detected=inj_detected,
        )

    return stats


__all__ = ["run_geo_probes"]
