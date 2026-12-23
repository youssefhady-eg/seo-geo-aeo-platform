"""Self-hosted SearXNG visibility proxy runner (Phase B #3 — NOT Google rank)."""
from __future__ import annotations

import ipaddress
import json
import logging
import time
import urllib.parse
import uuid
from typing import Any

from worker import provenance
from worker.backlinks.parser import extract_apex_domain
from worker.crawl4ai_client import is_challenge_page
from worker.safe_http import SafeHTTPError, UnsafeURLError, safe_get
from worker.urls import canonical_url, normalize_domain, same_site_host, strip_invisible
from worker.visibility import (
    ALLOWED_ENGINES,
    SEARXNG_LABEL,
    SEARXNG_RELIABILITY,
    SEARXNG_SOURCE_KEY,
    VisibilityQuotaError,
    normalize_query,
    visibility_config,
)
from worker.visibility.targets import classify_query_type

log = logging.getLogger("worker.visibility.searxng_runner")

_MAX_PERSISTED_RESULTS = 20
_CAPTCHA_HINTS = ("captcha", "recaptcha", "turnstile", "challenge", "cloudflare")
_RATE_HINTS = ("429", "too many", "suspended", "rate")
_BLOCK_HINTS = ("403", "access denied", "forbidden", "blocked")
_TRANSIENT_GAPS = (
    "searxng_probe_failed",
    "searxng_engines_blocked",
    "searxng_rate_limited",
    "searxng_quota_exceeded",
    "searxng_backoff",
    "searxng_quota_check_failed",
    "searxng_partial_coverage",
)


def _parse_retry_after(headers: Any) -> int | None:
    try:
        raw = str(headers.get("retry-after") or "").strip() if headers else ""
        if raw.isdigit():
            return max(0, min(86_400, int(raw)))
    except Exception:
        pass
    return None


def _validate_searxng_base(raw_url: str) -> str:
    base = str(raw_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid SEARXNG_URL configuration")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("SEARXNG_URL must not include credentials, query, or fragment")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError("SEARXNG_URL must not point to link-local/metadata IP")
    except ValueError as exc:
        if "SEARXNG_URL" in str(exc):
            raise
    return base


def _quota_gap_code(reason: str | None) -> str:
    if reason == "quota_exceeded":
        return "searxng_quota_exceeded"
    if reason == "backoff":
        return "searxng_backoff"
    return "searxng_quota_check_failed"


def _classify_unresponsive(unresponsive: list[Any]) -> str | None:
    joined = " ".join(str(x).lower() for x in unresponsive)
    if any(h in joined for h in _CAPTCHA_HINTS):
        return "captcha"
    if any(h in joined for h in _RATE_HINTS):
        return "rate_limited"
    if any(h in joined for h in _BLOCK_HINTS):
        return "blocked"
    return None


def _unresponsive_engine_names(unresponsive: list[Any]) -> set[str]:
    names: set[str] = set()
    for item in unresponsive:
        if isinstance(item, (list, tuple)) and item:
            names.add(str(item[0]).strip().lower())
        elif isinstance(item, dict) and item.get("engine"):
            names.add(str(item["engine"]).strip().lower())
    return names


def _extract_rankings(
    raw_results: list[dict[str, Any]],
    *,
    site_host: str,
    domain: str,
    market_json: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], bool, int | None, str | None, bool, list[str]]:
    rows: list[dict[str, Any]] = []
    site_found = False
    best_rank: int | None = None
    best_url: str | None = None
    brand_mentioned = False
    competitors: list[str] = []
    seen_comp: set[str] = set()

    for idx, r in enumerate(raw_results[:_MAX_PERSISTED_RESULTS], start=1):
        raw_url = str(r.get("url") or "").strip()
        if not raw_url:
            continue
        clean_url = provenance.sanitize_target_key(canonical_url(raw_url) or raw_url, max_len=1024)
        res_host = normalize_domain(clean_url, strip_www=False)
        res_apex = extract_apex_domain(res_host)
        is_target = bool(site_host and same_site_host(res_host, site_host))
        title = strip_invisible(str(r.get("title") or "")).strip()[:300]
        snippet = strip_invisible(str(r.get("content") or r.get("snippet") or "")).strip()[:500]
        if is_target and not site_found:
            site_found = True
            best_rank = idx
            best_url = clean_url
        if not brand_mentioned:
            combined = normalize_query(f"{title} {snippet}", max_len=500)
            if combined and classify_query_type(combined, domain=domain, market_json=market_json) == "branded":
                brand_mentioned = True
        if not is_target and res_apex and res_apex not in seen_comp and len(competitors) < 10:
            seen_comp.add(res_apex)
            competitors.append(res_apex)
        engines_raw = r.get("engines")
        engines_list = [str(e)[:64] for e in engines_raw][:10] if isinstance(engines_raw, list) else []
        pos_raw = r.get("positions")
        eng_pos = {"positions": [int(p) for p in pos_raw[:10] if isinstance(p, (int, float))]} if isinstance(pos_raw, list) else {}
        rows.append({
            "result_rank": idx,
            "result_url": clean_url,
            "result_host": res_host[:255],
            "result_apex_domain": res_apex[:255],
            "is_target_site": is_target,
            "engine": str(r.get("engine") or "searxng_merged")[:64],
            "result_title": title,
            "result_snippet": snippet,
            "engines_list": engines_list,
            "engine_positions": eng_pos,
        })
    return rows, site_found, best_rank, best_url, brand_mentioned, competitors


def _persist_snapshot(
    cur: Any,
    *,
    tid: str,
    sid: str,
    target_id: str | None,
    run_id: str,
    query_text: str,
    query_hash: str,
    query_type: str,
    locale: str,
    country: str,
    engines_requested: list[str],
    engines_responded: list[str],
    unresponsive_engines: list[Any],
    status: str,
    reliability_label: str,
    total_results: int,
    site_found: bool,
    best_proxy_rank: int | None,
    best_proxy_url: str | None,
    brand_mentioned: bool,
    top_competitor_domains: list[str],
    fetch_id: str | None,
    rankings: list[dict[str, Any]],
) -> str:
    cur.execute(
        """
        INSERT INTO geo_visibility_snapshots (
            tenant_id, site_id, target_id, run_id, source_key,
            query_text, query_hash, query_type, locale, country,
            engines_requested, engines_responded, unresponsive_engines,
            status, reliability_label, total_results,
            site_found, best_proxy_rank, best_proxy_url,
            brand_mentioned, top_competitor_domains, fetch_id, observed_at
        ) VALUES (
            %s::uuid, %s::uuid, %s::uuid, %s, %s,
            %s, %s, %s, %s, %s,
            %s::jsonb, %s::jsonb, %s::jsonb,
            %s, %s, %s,
            %s, %s, %s,
            %s, %s::jsonb, %s::uuid, NOW()
        )
        RETURNING snapshot_id::text AS snapshot_id
        """,
        (
            tid, sid, target_id, run_id, SEARXNG_SOURCE_KEY,
            query_text[:300], query_hash, query_type, locale[:16], country[:3],
            json.dumps(engines_requested), json.dumps(engines_responded), json.dumps(unresponsive_engines),
            status, reliability_label, int(total_results),
            bool(site_found), best_proxy_rank, best_proxy_url,
            bool(brand_mentioned), json.dumps(top_competitor_domains), fetch_id,
        ),
    )
    snap_id = str(cur.fetchone()["snapshot_id"])
    for row in rankings:
        cur.execute(
            """
            INSERT INTO serp_rankings (
                tenant_id, site_id, target_id, snapshot_id, source_key, reliability_label,
                engine, query_text, locale, country,
                result_rank, result_url, result_host, result_apex_domain,
                is_target_site, result_title, result_snippet,
                engines_list, engine_positions, fetch_id, observed_at
            ) VALUES (
                %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s::jsonb, %s::jsonb, %s::uuid, NOW()
            )
            ON CONFLICT (snapshot_id, result_rank) DO NOTHING
            """,
            (
                tid, sid, target_id, snap_id, SEARXNG_SOURCE_KEY, reliability_label,
                row["engine"], query_text[:300], locale[:16], country[:3],
                row["result_rank"], row["result_url"], row["result_host"], row["result_apex_domain"],
                row["is_target_site"], row["result_title"], row["result_snippet"],
                json.dumps(row["engines_list"]), json.dumps(row["engine_positions"]), fetch_id,
            ),
        )
    if target_id:
        cur.execute(
            """
            UPDATE visibility_targets
               SET last_serp_checked_at = NOW(),
                   updated_at = NOW()
             WHERE target_id = %s::uuid
               AND site_id = %s::uuid
               AND tenant_id = %s::uuid
            """,
            (target_id, sid, tid),
        )
    return snap_id


def run_searxng_visibility(
    site_id: str,
    site: dict[str, Any],
    *,
    limit: int = 15,
    engines: list[str] | None = None,
    force_refresh: bool = False,
    http_get: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Runs bounded, cached, rate-limited SearXNG proxy visibility snapshots."""
    cfg = visibility_config()
    base = _validate_searxng_base(cfg["searxng_url"])
    allowed_set = set(cfg["searxng_engines"]) & ALLOWED_ENGINES
    if engines is not None:
        engines_sorted = sorted({str(e).strip().lower() for e in engines if str(e).strip().lower() in allowed_set})
        if not engines_sorted:
            raise ValueError("No allowed SearXNG engines requested")
    else:
        engines_sorted = sorted(allowed_set)

    sid = str(site_id)
    tid = str(site["tenant_id"])
    domain = str(site.get("domain") or "")
    canonical_host = site.get("canonical_host") or None
    site_host = normalize_domain(canonical_host or domain)
    mj = site.get("market_json") if isinstance(site.get("market_json"), dict) else {}
    eff_limit = max(1, min(cfg["searxng_max_queries_per_run"], int(limit)))
    run_id = uuid.uuid4().hex[:16]
    getter = http_get or (lambda u: safe_get(u, timeout=10.0, allow_private=True, follow_redirects=False))
    deadline = time.monotonic() + cfg["run_budget_sec"]

    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT target_id::text AS target_id, query_text, query_hash, query_type, locale, country
              FROM visibility_targets
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND is_active = TRUE
             ORDER BY priority DESC, last_serp_checked_at ASC NULLS FIRST, target_id ASC
             LIMIT %s
            """,
            (sid, tid, eff_limit),
        )
        targets = [dict(r) for r in cur.fetchall()]

    stats: dict[str, Any] = {
        "site_id": sid,
        "run_id": run_id,
        "label": SEARXNG_LABEL,
        "reliability": SEARXNG_RELIABILITY,
        "engines": engines_sorted,
        "queries_selected": len(targets),
        "queries_ok": 0,
        "queries_cached": 0,
        "queries_partial": 0,
        "queries_unverified": 0,
        "site_found_count": 0,
        "aborted": False,
        "truncated": False,
        "stopped_reason": None,
    }
    if not targets:
        return stats

    uncached_sent = 0
    consecutive_net_errors = 0
    last_fetch_t: float | None = None

    for t in targets:
        target_id = str(t["target_id"])
        q_text = str(t["query_text"])
        q_hash = str(t["query_hash"])
        q_type = str(t["query_type"])
        locale = str(t["locale"] or "en")
        country = str(t["country"] or "ZZZ")

        # Relative /q/<hash> path avoids canonical_url parsing colon as port.
        cache_key = provenance.compute_cache_key(
            tid,
            sid,
            SEARXNG_SOURCE_KEY,
            f"/q/{q_hash}",
            strategy=",".join(engines_sorted),
            locale=locale,
        )

        if not force_refresh:
            cached = provenance.get_cached_fetch(cache_key, conn=conn)
            if cached and isinstance(cached.get("cached_payload"), dict):
                cp = cached["cached_payload"]
                raw_res = [r for r in (cp.get("results") or []) if isinstance(r, dict)]
                unresp = list(cp.get("unresponsive_engines") or [])
                eng_resp = list(cp.get("engines_responded") or [])
                rankings, found, best_r, best_u, brand_m, comps = _extract_rankings(
                    raw_res, site_host=site_host, domain=domain, market_json=mj
                )
                with provenance._cursor(conn) as cur:
                    _persist_snapshot(
                        cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                        query_text=q_text, query_hash=q_hash, query_type=q_type,
                        locale=locale, country=country,
                        engines_requested=engines_sorted, engines_responded=eng_resp,
                        unresponsive_engines=unresp, status="cached", reliability_label="proxy",
                        total_results=len(raw_res), site_found=found, best_proxy_rank=best_r,
                        best_proxy_url=best_u, brand_mentioned=brand_m, top_competitor_domains=comps,
                        fetch_id=cached.get("fetch_id"), rankings=rankings,
                    )
                stats["queries_cached"] += 1
                if found:
                    stats["site_found_count"] += 1
                continue

        if time.monotonic() >= deadline:
            stats["truncated"] = True
            stats["stopped_reason"] = "budget_exhausted"
            break

        if last_fetch_t is not None:
            wait = cfg["searxng_query_delay_sec"] - (time.monotonic() - last_fetch_t)
            if wait > 0:
                if (time.monotonic() + wait) >= deadline:
                    stats["truncated"] = True
                    stats["stopped_reason"] = "budget_exhausted"
                    break
                time.sleep(wait)

        quota = provenance.reserve_quota_slot(
            SEARXNG_SOURCE_KEY,
            tenant_id=tid,
            site_id=sid,
            global_daily_limit=cfg["searxng_global_daily_cap"],
            site_daily_limit=cfg["searxng_site_daily_cap"],
            conn=conn,
        )
        if not quota.get("allowed"):
            q_reason = str(quota.get("reason") or "quota_check_failed")
            gap_code = _quota_gap_code(q_reason)
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code=gap_code, severity="warning",
                message=f"SearXNG visibility run denied ({q_reason}).", conn=conn,
            )
            if uncached_sent == 0 and stats["queries_cached"] == 0:
                raise VisibilityQuotaError(
                    429 if q_reason == "quota_exceeded" else 503,
                    q_reason,
                    source_key=SEARXNG_SOURCE_KEY,
                    backoff_until=quota.get("backoff_until"),
                )
            stats["truncated"] = True
            stats["stopped_reason"] = q_reason
            break

        params = urllib.parse.urlencode({
            "q": q_text,
            "format": "json",
            "language": locale,
            "engines": ",".join(engines_sorted),
        })
        req_url = f"{base}/search?{params}"
        t0 = time.monotonic()
        last_fetch_t = t0
        uncached_sent += 1

        try:
            resp = getter(req_url)
        except (UnsafeURLError, SafeHTTPError, Exception) as exc:
            is_to = "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower()
            st = "timeout" if is_to else "error"
            latency_ms = max(0, int((time.monotonic() - t0) * 1000))
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid, error_code=type(exc).__name__, conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", error_code=type(exc).__name__,
                error_detail=provenance.sanitize_error_detail(str(exc)), latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_probe_failed", severity="warning",
                message=f"SearXNG visibility probe failed ({type(exc).__name__}).", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status=st, reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            consecutive_net_errors += 1
            if isinstance(exc, UnsafeURLError) or consecutive_net_errors >= 2:
                stats["aborted"] = True
                stats["stopped_reason"] = "unsafe_url" if isinstance(exc, UnsafeURLError) else st
                break
            continue

        consecutive_net_errors = 0
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        http_status = int(resp.status_code)
        headers_dict = dict(resp.headers) if resp.headers else {}
        body_text = resp.text or ""

        # Unexpected 3xx with follow_redirects=False -> error/unverified, abort
        if 300 <= http_status < 400:
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code=f"unexpected_redirect_{http_status}", latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_probe_failed", severity="warning",
                message=f"SearXNG returned unexpected redirect HTTP {http_status}.", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status="error", reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            stats["aborted"] = True
            stats["stopped_reason"] = f"http_{http_status}"
            break

        if http_status in (401, 403, 429):
            st = "rate_limited" if http_status == 429 else "blocked"
            gap = "searxng_rate_limited" if http_status == 429 else "searxng_engines_blocked"
            ra = _parse_retry_after(headers_dict) if http_status == 429 else None
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", retry_after_sec=ra, conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code=f"http_{http_status}", latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code=gap, severity="warning",
                message=f"SearXNG returned HTTP {http_status}.", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status=st, reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            stats["aborted"] = True
            stats["stopped_reason"] = f"http_{http_status}"
            break

        if http_status >= 400:
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code=f"http_{http_status}", latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_probe_failed", severity="warning",
                message=f"SearXNG returned HTTP {http_status}.", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status="error", reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            continue

        if is_challenge_page(headers_dict, body_text):
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="captcha", tenant_id=tid, site_id=sid, error_code="challenge_page", conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status="captcha", tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code="challenge_page", latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_engines_blocked", severity="warning",
                message="SearXNG returned a CAPTCHA/challenge page.", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status="captcha", reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            stats["aborted"] = True
            stats["stopped_reason"] = "captcha"
            break

        try:
            data = json.loads(body_text)
            if not isinstance(data, dict):
                raise ValueError("JSON root must be object")
        except Exception as exc:
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code="parse_error", conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code="parse_error", error_detail=provenance.sanitize_error_detail(str(exc)),
                latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_probe_failed", severity="warning",
                message="Failed to parse SearXNG JSON response.", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                    status="error", reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            continue

        raw_results = [r for r in (data.get("results") or []) if isinstance(r, dict)]
        unresponsive = list(data.get("unresponsive_engines") or [])
        unresp_names = _unresponsive_engine_names(unresponsive)
        engines_responded = [e for e in engines_sorted if e not in unresp_names]

        if not raw_results and not unresponsive:
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY,
                status="unverified",
                tenant_id=tid,
                site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified",
                http_status=http_status,
                error_code="empty_results",
                latency_ms=latency_ms,
                conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_probe_failed", severity="info",
                message="SearXNG returned 0 results with no unresponsive engines reported (marked unverified, not cached).",
                last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=engines_responded,
                    unresponsive_engines=[], status="unverified", reliability_label="unverified",
                    total_results=0, site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            continue

        if not raw_results and unresponsive:
            cls = _classify_unresponsive(unresponsive) or "error"
            gap = "searxng_rate_limited" if cls == "rate_limited" else ("searxng_engines_blocked" if cls in ("captcha", "blocked") else "searxng_probe_failed")
            provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=cls, tenant_id=tid, site_id=sid, error_code=f"unresponsive_{cls}", conn=conn)
            fid = provenance.record_fetch(
                source_key=SEARXNG_SOURCE_KEY, status=cls, tenant_id=tid, site_id=sid,
                target_key=provenance.sanitize_target_key(q_text, max_len=200),
                reliability_label="unverified", http_status=http_status,
                error_code=f"unresponsive_{cls}", latency_ms=latency_ms, conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code=gap, severity="warning",
                message=f"All SearXNG engines failed ({cls}).", last_fetch_id=fid, conn=conn,
            )
            with provenance._cursor(conn) as cur:
                _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=unresponsive,
                    status=cls, reliability_label="unverified", total_results=0,
                    site_found=False, best_proxy_rank=None, best_proxy_url=None,
                    brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
                )
            stats["queries_unverified"] += 1
            if cls in ("captcha", "rate_limited", "blocked"):
                stats["aborted"] = True
                stats["stopped_reason"] = cls
                break
            continue

        rankings, found, best_r, best_u, brand_m, comps = _extract_rankings(
            raw_results, site_host=site_host, domain=domain, market_json=mj
        )
        is_partial = bool(raw_results and unresponsive)
        snap_status = "partial" if is_partial else "ok"
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="ok", tenant_id=tid, site_id=sid, conn=conn)

        compact_payload = None
        if not is_partial:
            compact_payload = {
                "results": [
                    {
                        "url": row["result_url"],
                        "title": row["result_title"],
                        "content": row["result_snippet"],
                        "engine": row["engine"],
                        "engines": row["engines_list"],
                        "positions": (row["engine_positions"] or {}).get("positions") or [],
                    }
                    for row in rankings
                ],
                "unresponsive_engines": unresponsive,
                "engines_responded": engines_responded,
            }

        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY,
            status="ok",
            tenant_id=tid,
            site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            cache_key=(cache_key if not is_partial else None),
            cached_payload=compact_payload,
            ttl_seconds=(cfg["searxng_cache_ttl_seconds"] if not is_partial else None),
            reliability_label="proxy",
            http_status=http_status,
            latency_ms=latency_ms,
            rows_affected=len(rankings),
            meta=({"partial": True, "unresponsive_engines": unresponsive} if is_partial else {}),
            conn=conn,
        )
        if is_partial:
            provenance.upsert_data_gap(
                tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
                gap_code="searxng_partial_coverage", severity="info",
                message="SearXNG returned partial results (one or more engines unresponsive).",
                last_fetch_id=fid, conn=conn,
            )
            stats["queries_partial"] += 1
        else:
            for gc in _TRANSIENT_GAPS:
                provenance.resolve_data_gap(site_id=sid, source_key=SEARXNG_SOURCE_KEY, gap_code=gc, conn=conn)
            stats["queries_ok"] += 1

        with provenance._cursor(conn) as cur:
            _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=engines_responded,
                unresponsive_engines=unresponsive, status=snap_status, reliability_label="proxy",
                total_results=len(raw_results), site_found=found, best_proxy_rank=best_r,
                best_proxy_url=best_u, brand_mentioned=brand_m, top_competitor_domains=comps,
                fetch_id=fid, rankings=rankings,
            )
        if found:
            stats["site_found_count"] += 1

    return stats


def fetch_single_searxng_query(
    site_id: str,
    site: dict[str, Any],
    target_row: dict[str, Any],
    *,
    run_id: str | None = None,
    engines: list[str] | None = None,
    force_refresh: bool = False,
    http_get: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Fetch, validate, and snapshot one SearXNG query for reuse by Phase B #5 GEO probes.

    Never raises ``VisibilityQuotaError`` — on quota/backoff denial returns
    ``status='rate_limited'`` with ``error_code=reason``.
    """
    cfg = visibility_config()
    base = _validate_searxng_base(cfg["searxng_url"])
    allowed_set = set(cfg["searxng_engines"]) & ALLOWED_ENGINES
    if engines is not None:
        engines_sorted = sorted({str(e).strip().lower() for e in engines if str(e).strip().lower() in allowed_set})
        if not engines_sorted:
            raise ValueError("No allowed SearXNG engines requested")
    else:
        engines_sorted = sorted(allowed_set)

    sid = str(site_id)
    tid = str(site["tenant_id"])
    domain = str(site.get("domain") or "")
    canonical_host = site.get("canonical_host") or None
    site_host = normalize_domain(canonical_host or domain)
    mj = site.get("market_json") if isinstance(site.get("market_json"), dict) else {}
    eff_run_id = str(run_id or uuid.uuid4().hex[:16])[:64]
    getter = http_get or (lambda u: safe_get(u, timeout=10.0, allow_private=True, follow_redirects=False))

    target_id = str(target_row.get("target_id")) if target_row.get("target_id") else None
    q_text = str(target_row["query_text"])
    q_hash = str(target_row["query_hash"])
    q_type = str(target_row.get("query_type") or "non_branded")
    locale = str(target_row.get("locale") or "en")
    country = str(target_row.get("country") or "ZZZ")

    def _out(
        status: str,
        *,
        snapshot_id: str | None = None,
        error_code: str | None = None,
        http_status: int | None = None,
        latency_ms: int = 0,
        fetch_id: str | None = None,
        rankings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "snapshot_id": snapshot_id,
            "status": status,
            "error_code": error_code,
            "http_status": http_status,
            "latency_ms": latency_ms,
            "fetch_id": fetch_id,
            "rankings": list(rankings or []),
        }

    cache_key = provenance.compute_cache_key(
        tid,
        sid,
        SEARXNG_SOURCE_KEY,
        f"/q/{q_hash}",
        strategy=",".join(engines_sorted),
        locale=locale,
    )
    if not force_refresh:
        cached = provenance.get_cached_fetch(cache_key, conn=conn)
        if cached and isinstance(cached.get("cached_payload"), dict):
            cp = cached["cached_payload"]
            raw_res = [r for r in (cp.get("results") or []) if isinstance(r, dict)]
            unresp = list(cp.get("unresponsive_engines") or [])
            eng_resp = list(cp.get("engines_responded") or [])
            rankings, found, best_r, best_u, brand_m, comps = _extract_rankings(
                raw_res, site_host=site_host, domain=domain, market_json=mj
            )
            with provenance._cursor(conn) as cur:
                snap_id = _persist_snapshot(
                    cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                    query_text=q_text, query_hash=q_hash, query_type=q_type,
                    locale=locale, country=country,
                    engines_requested=engines_sorted, engines_responded=eng_resp,
                    unresponsive_engines=unresp, status="cached", reliability_label="proxy",
                    total_results=len(raw_res), site_found=found, best_proxy_rank=best_r,
                    best_proxy_url=best_u, brand_mentioned=brand_m, top_competitor_domains=comps,
                    fetch_id=cached.get("fetch_id"), rankings=rankings,
                )
            return _out("cached", snapshot_id=snap_id, fetch_id=cached.get("fetch_id"), rankings=rankings)

    quota = provenance.reserve_quota_slot(
        SEARXNG_SOURCE_KEY,
        tenant_id=tid,
        site_id=sid,
        global_daily_limit=cfg["searxng_global_daily_cap"],
        site_daily_limit=cfg["searxng_site_daily_cap"],
        conn=conn,
    )
    if not quota.get("allowed"):
        q_reason = str(quota.get("reason") or "quota_check_failed")
        gap_code = _quota_gap_code(q_reason)
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code=gap_code, severity="warning",
            message=f"SearXNG single-query fetch denied ({q_reason}).", conn=conn,
        )
        return _out(
            "rate_limited",
            error_code=q_reason,
            http_status=429 if q_reason == "quota_exceeded" else 503,
        )

    params = urllib.parse.urlencode({
        "q": q_text,
        "format": "json",
        "language": locale,
        "engines": ",".join(engines_sorted),
    })
    req_url = f"{base}/search?{params}"
    t0 = time.monotonic()
    try:
        resp = getter(req_url)
    except (UnsafeURLError, SafeHTTPError, Exception) as exc:
        is_to = "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower()
        st = "timeout" if is_to else "error"
        latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid, error_code=type(exc).__name__, conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", error_code=type(exc).__name__,
            error_detail=provenance.sanitize_error_detail(str(exc)), latency_ms=latency_ms, conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code="searxng_probe_failed", severity="warning",
            message=f"SearXNG visibility probe failed ({type(exc).__name__}).", last_fetch_id=fid, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status=st, reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out(st, snapshot_id=snap_id, error_code=type(exc).__name__, latency_ms=latency_ms, fetch_id=fid)

    latency_ms = max(0, int((time.monotonic() - t0) * 1000))
    http_status = int(resp.status_code)
    headers_dict = dict(resp.headers) if resp.headers else {}
    body_text = resp.text or ""

    if 300 <= http_status < 400:
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code=f"unexpected_redirect_{http_status}", latency_ms=latency_ms, conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code="searxng_probe_failed", severity="warning",
            message=f"SearXNG returned unexpected redirect HTTP {http_status}.", last_fetch_id=fid, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status="error", reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out("error", snapshot_id=snap_id, error_code=f"unexpected_redirect_{http_status}", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    if http_status in (401, 403, 429):
        st = "rate_limited" if http_status == 429 else "blocked"
        gap = "searxng_rate_limited" if http_status == 429 else "searxng_engines_blocked"
        ra = _parse_retry_after(headers_dict) if http_status == 429 else None
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", retry_after_sec=ra, conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status=st, tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code=f"http_{http_status}", latency_ms=latency_ms, conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code=gap, severity="warning",
            message=f"SearXNG returned HTTP {http_status}.", last_fetch_id=fid, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status=st, reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out(st, snapshot_id=snap_id, error_code=f"http_{http_status}", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    if http_status >= 400:
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code=f"http_{http_status}", conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code=f"http_{http_status}", latency_ms=latency_ms, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status="error", reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out("error", snapshot_id=snap_id, error_code=f"http_{http_status}", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    if is_challenge_page(headers_dict, body_text):
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="captcha", tenant_id=tid, site_id=sid, error_code="challenge_page", conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status="captcha", tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code="challenge_page", latency_ms=latency_ms, conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code="searxng_engines_blocked", severity="warning",
            message="SearXNG returned a CAPTCHA/challenge page.", last_fetch_id=fid, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status="captcha", reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out("captcha", snapshot_id=snap_id, error_code="challenge_page", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    try:
        data = json.loads(body_text)
        if not isinstance(data, dict):
            raise ValueError("JSON root must be object")
    except Exception as exc:
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid, error_code="parse_error", conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status="error", tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code="parse_error", error_detail=provenance.sanitize_error_detail(str(exc)),
            latency_ms=latency_ms, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=[],
                status="error", reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out("error", snapshot_id=snap_id, error_code="parse_error", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    raw_results = [r for r in (data.get("results") or []) if isinstance(r, dict)]
    unresponsive = list(data.get("unresponsive_engines") or [])
    unresp_names = _unresponsive_engine_names(unresponsive)
    engines_responded = [e for e in engines_sorted if e not in unresp_names]

    if not raw_results and not unresponsive:
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status="unverified", tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code="empty_results", latency_ms=latency_ms, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=engines_responded,
                unresponsive_engines=[], status="unverified", reliability_label="unverified",
                total_results=0, site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out("unverified", snapshot_id=snap_id, error_code="empty_results", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    if not raw_results and unresponsive:
        cls = _classify_unresponsive(unresponsive) or "error"
        gap = "searxng_rate_limited" if cls == "rate_limited" else ("searxng_engines_blocked" if cls in ("captcha", "blocked") else "searxng_probe_failed")
        provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status=cls, tenant_id=tid, site_id=sid, error_code=f"unresponsive_{cls}", conn=conn)
        fid = provenance.record_fetch(
            source_key=SEARXNG_SOURCE_KEY, status=cls, tenant_id=tid, site_id=sid,
            target_key=provenance.sanitize_target_key(q_text, max_len=200),
            reliability_label="unverified", http_status=http_status,
            error_code=f"unresponsive_{cls}", latency_ms=latency_ms, conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code=gap, severity="warning",
            message=f"All SearXNG engines failed ({cls}).", last_fetch_id=fid, conn=conn,
        )
        with provenance._cursor(conn) as cur:
            snap_id = _persist_snapshot(
                cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
                query_text=q_text, query_hash=q_hash, query_type=q_type,
                locale=locale, country=country,
                engines_requested=engines_sorted, engines_responded=[], unresponsive_engines=unresponsive,
                status=cls, reliability_label="unverified", total_results=0,
                site_found=False, best_proxy_rank=None, best_proxy_url=None,
                brand_mentioned=False, top_competitor_domains=[], fetch_id=fid, rankings=[],
            )
        return _out(cls, snapshot_id=snap_id, error_code=f"unresponsive_{cls}", http_status=http_status, latency_ms=latency_ms, fetch_id=fid)

    rankings, found, best_r, best_u, brand_m, comps = _extract_rankings(
        raw_results, site_host=site_host, domain=domain, market_json=mj
    )
    is_partial = bool(raw_results and unresponsive)
    snap_status = "partial" if is_partial else "ok"
    provenance.record_quota_outcome(SEARXNG_SOURCE_KEY, status="ok", tenant_id=tid, site_id=sid, conn=conn)

    compact_payload = None
    if not is_partial:
        compact_payload = {
            "results": [
                {
                    "url": row["result_url"],
                    "title": row["result_title"],
                    "content": row["result_snippet"],
                    "engine": row["engine"],
                    "engines": row["engines_list"],
                    "positions": (row["engine_positions"] or {}).get("positions") or [],
                }
                for row in rankings
            ],
            "unresponsive_engines": unresponsive,
            "engines_responded": engines_responded,
        }

    fid = provenance.record_fetch(
        source_key=SEARXNG_SOURCE_KEY, status="ok", tenant_id=tid, site_id=sid,
        target_key=provenance.sanitize_target_key(q_text, max_len=200),
        cache_key=(cache_key if not is_partial else None),
        cached_payload=compact_payload,
        ttl_seconds=(cfg["searxng_cache_ttl_seconds"] if not is_partial else None),
        reliability_label="proxy", http_status=http_status, latency_ms=latency_ms,
        rows_affected=len(rankings),
        meta=({"partial": True, "unresponsive_engines": unresponsive} if is_partial else {}),
        conn=conn,
    )
    if is_partial:
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key=SEARXNG_SOURCE_KEY,
            gap_code="searxng_partial_coverage", severity="info",
            message="SearXNG returned partial results (one or more engines unresponsive).",
            last_fetch_id=fid, conn=conn,
        )
    else:
        for gc in _TRANSIENT_GAPS:
            provenance.resolve_data_gap(site_id=sid, source_key=SEARXNG_SOURCE_KEY, gap_code=gc, conn=conn)

    with provenance._cursor(conn) as cur:
        snap_id = _persist_snapshot(
            cur, tid=tid, sid=sid, target_id=target_id, run_id=eff_run_id,
            query_text=q_text, query_hash=q_hash, query_type=q_type,
            locale=locale, country=country,
            engines_requested=engines_sorted, engines_responded=engines_responded,
            unresponsive_engines=unresponsive, status=snap_status, reliability_label="proxy",
            total_results=len(raw_results), site_found=found, best_proxy_rank=best_r,
            best_proxy_url=best_u, brand_mentioned=brand_m, top_competitor_domains=comps,
            fetch_id=fid, rankings=rankings,
        )
    return _out(snap_status, snapshot_id=snap_id, http_status=http_status, latency_ms=latency_ms, fetch_id=fid, rankings=rankings)


__all__ = ["fetch_single_searxng_query", "run_searxng_visibility"]
