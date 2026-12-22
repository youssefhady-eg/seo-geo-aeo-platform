"""Polite, SSRF-safe, robots-respecting focused vertical backlink crawler."""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any
from urllib.robotparser import RobotFileParser

from worker import provenance
from worker.backlinks import BOT_USER_AGENT, backlink_config
from worker.backlinks.frontier import count_host_daily_fetches, lease_batch, mark_result, requeue_unfetched
from worker.backlinks.parser import compute_edge_key, extract_apex_domain, parse_links
from worker.crawl4ai_client import html_to_text, is_challenge_page, render_url_with_status
from worker.safe_http import SafeHTTPError, SafeSession, UnsafeURLError
from worker.urls import normalize_domain

log = logging.getLogger("worker.backlinks.crawler")

ROBOTS_CACHE_MAX_HOSTS = 1000
ROBOTS_CACHE_TTL_SEC = 86_400.0
ROBOTS_ERROR_TTL_SEC = 300.0
_ROBOTS_LOCK = threading.Lock()
_ROBOTS_CACHE: OrderedDict[str, tuple[float, float, RobotFileParser | None, float, str | None]] = OrderedDict()


def _parse_retry_after(header_value: str | None) -> int | None:
    raw = str(header_value or "").strip()
    if raw.isdigit():
        return max(0, min(86_400, int(raw)))
    return None


def _check_robots(
    host: str,
    url: str,
    session: Any,
    default_delay: float,
) -> tuple[bool, float, str | None]:
    """Returns ``(allowed, crawl_delay_sec, block_status)``.

    NEVER calls ``RobotFileParser.read()`` (which bypasses IP-pinned SSRF checks).
    """
    h = normalize_domain(host, strip_www=False)
    now = time.monotonic()
    with _ROBOTS_LOCK:
        cached = _ROBOTS_CACHE.get(h)
        if cached and (now - cached[0]) < cached[1]:
            _ROBOTS_CACHE.move_to_end(h)
            rp, delay, block_st = cached[2], cached[3], cached[4]
            if block_st:
                return False, delay, block_st
            return (rp.can_fetch(BOT_USER_AGENT, url) if rp else True), delay, None

    rp: RobotFileParser | None = RobotFileParser()
    delay = default_delay
    block_st: str | None = None
    ttl = ROBOTS_CACHE_TTL_SEC
    try:
        resp = session.get(f"https://{h}/robots.txt", timeout=10.0, follow_redirects=True)
        if resp.status_code == 404:
            rp = None
        elif resp.status_code in (401, 403, 451):
            rp, block_st = None, "blocked"
        elif resp.status_code == 429:
            rp, block_st, ttl = None, "rate_limited", ROBOTS_ERROR_TTL_SEC
        elif resp.status_code == 200:
            body = resp.text
            if is_challenge_page(dict(resp.headers), body):
                rp, block_st, ttl = None, "captcha", ROBOTS_ERROR_TTL_SEC
            else:
                rp.parse(body.splitlines())
                rd = rp.crawl_delay(BOT_USER_AGENT) or rp.crawl_delay("*")
                if rd is not None:
                    delay = max(2.0, min(30.0, float(rd)))
        elif resp.status_code >= 500:
            rp, block_st, ttl = None, "error", ROBOTS_ERROR_TTL_SEC
        else:
            rp, ttl = None, ROBOTS_ERROR_TTL_SEC
    except UnsafeURLError:
        rp, block_st, ttl = None, "blocked", ROBOTS_ERROR_TTL_SEC
    except SafeHTTPError:
        rp, ttl = None, ROBOTS_ERROR_TTL_SEC

    with _ROBOTS_LOCK:
        _ROBOTS_CACHE[h] = (now, ttl, rp, delay, block_st)
        _ROBOTS_CACHE.move_to_end(h)
        while len(_ROBOTS_CACHE) > ROBOTS_CACHE_MAX_HOSTS:
            _ROBOTS_CACHE.popitem(last=False)

    if block_st:
        return False, delay, block_st
    return (rp.can_fetch(BOT_USER_AGENT, url) if rp else True), delay, None


def _upsert_discovered_edge(
    cur: Any,
    *,
    tenant_id: str,
    target_site_id: str,
    edge: dict[str, Any],
    http_status: int | None,
    link_source_id: str | None,
    is_js_rendered: bool,
) -> bool:
    edge_key = compute_edge_key(target_site_id, edge["source_url"], edge["target_url"])
    cur.execute(
        """
        INSERT INTO backlink_edges (
            tenant_id, target_site_id, edge_key,
            source_url, source_host, source_apex_domain,
            target_url, target_host, anchor_text,
            rel_nofollow, rel_sponsored, rel_ugc, link_type,
            http_status, discovery_source, link_source_id,
            source_language, source_country, status,
            consecutive_block_count, is_js_rendered,
            first_seen_at, last_seen_at, lost_at
        ) VALUES (
            %s::uuid, %s::uuid, %s,
            %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s,
            %s, 'focused_backlink_crawler', %s::uuid,
            %s, %s, 'active',
            0, %s,
            NOW(), NOW(), NULL
        )
        ON CONFLICT (target_site_id, edge_key) DO UPDATE SET
            anchor_text = EXCLUDED.anchor_text,
            rel_nofollow = EXCLUDED.rel_nofollow,
            rel_sponsored = EXCLUDED.rel_sponsored,
            rel_ugc = EXCLUDED.rel_ugc,
            link_type = EXCLUDED.link_type,
            http_status = EXCLUDED.http_status,
            source_language = COALESCE(EXCLUDED.source_language, backlink_edges.source_language),
            source_country = COALESCE(EXCLUDED.source_country, backlink_edges.source_country),
            status = 'active',
            consecutive_block_count = 0,
            is_js_rendered = EXCLUDED.is_js_rendered OR backlink_edges.is_js_rendered,
            last_seen_at = NOW(),
            lost_at = NULL
        RETURNING (xmax = 0) AS inserted
        """,
        (
            tenant_id, target_site_id, edge_key,
            edge["source_url"], edge["source_host"], edge["source_apex_domain"],
            edge["target_url"], edge["target_host"], edge["anchor_text"],
            edge["rel_nofollow"], edge["rel_sponsored"], edge["rel_ugc"], edge["link_type"],
            http_status, link_source_id,
            edge["source_language"], edge["source_country"],
            bool(is_js_rendered),
        ),
    )
    row = cur.fetchone()
    return bool(row and row.get("inserted"))


def run_crawl(
    site: dict[str, Any],
    *,
    max_pages: int = 25,
    budget_sec: float | None = None,
    session: Any = None,
    render_fn: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Runs a bounded, polite crawl batch for one target site."""
    cfg = backlink_config()
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    target_apex = extract_apex_domain(str(site.get("canonical_host") or site.get("domain") or ""))
    eff_max_pages = max(1, min(cfg["site_run_cap"], int(max_pages)))
    eff_budget = max(1.0, min(120.0, float(budget_sec if budget_sec is not None else cfg["run_budget_sec"])))
    deadline = time.monotonic() + eff_budget

    link_source_id: str | None = None
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO link_sources (tenant_id, site_id, source_type, status)
            VALUES (%s::uuid, %s::uuid, 'focused_crawl', 'running')
            RETURNING link_source_id::text AS link_source_id
            """,
            (tid, sid),
        )
        row = cur.fetchone()
        link_source_id = str(row["link_source_id"]) if row else None

    stats: dict[str, Any] = {
        "site_id": sid,
        "link_source_id": link_source_id,
        "crawled": 0,
        "edges_discovered": 0,
        "js_rendered": 0,
        "blocked": 0,
        "robots_disallowed": 0,
        "failed": 0,
        "budget_exhausted": False,
    }
    own_session = session is None
    active_session = session or SafeSession(timeout=15.0, headers={"User-Agent": BOT_USER_AGENT}, max_redirects=3)
    host_last_fetch: dict[str, float] = {}
    js_used = 0
    renderer = render_fn or render_url_with_status

    try:
        while stats["crawled"] + stats["blocked"] + stats["robots_disallowed"] + stats["failed"] < eff_max_pages:
            if time.monotonic() >= deadline:
                stats["budget_exhausted"] = True
                break
            remaining_slots = eff_max_pages - (stats["crawled"] + stats["blocked"] + stats["robots_disallowed"] + stats["failed"])
            batch = lease_batch(sid, limit=min(10, remaining_slots), worker_id="seo_worker", lease_sec=180, conn=conn)
            if not batch:
                break
            for idx, item in enumerate(batch):
                if time.monotonic() >= deadline:
                    requeue_unfetched([str(r["frontier_id"]) for r in batch[idx:]], conn=conn)
                    stats["budget_exhausted"] = True
                    break
                fid = str(item["frontier_id"])
                url = str(item["url"])
                host = str(item["host"])

                if count_host_daily_fetches(host, conn=conn) > cfg["host_daily_cap"]:
                    requeue_unfetched([fid], defer_tomorrow=True, conn=conn)
                    continue

                allowed, delay_sec, robots_block = _check_robots(host, url, active_session, cfg["host_delay_sec"])
                if robots_block:
                    if robots_block == "error":
                        mark_result(fid, "failed", error_code="robots_error", conn=conn)
                        provenance.record_fetch(
                            source_key="focused_backlink_crawler", status="error",
                            tenant_id=tid, site_id=sid, target_key=url,
                            reliability_label="unverified", error_code="robots_error", conn=conn,
                        )
                        stats["failed"] += 1
                    else:
                        mark_result(fid, "blocked", error_code=f"robots_{robots_block}", conn=conn)
                        provenance.record_fetch(
                            source_key="focused_backlink_crawler", status=robots_block,
                            tenant_id=tid, site_id=sid, target_key=url,
                            reliability_label="unverified", error_code=f"robots_{robots_block}", conn=conn,
                        )
                        provenance.record_quota_outcome(
                            "focused_backlink_crawler", status=robots_block,
                            tenant_id=tid, site_id=sid, error_code=f"robots_{robots_block}", conn=conn,
                        )
                        stats["blocked"] += 1
                    continue
                if not allowed:
                    mark_result(fid, "robots_disallowed", error_code="robots_disallow", conn=conn)
                    stats["robots_disallowed"] += 1
                    continue

                last_t = host_last_fetch.get(host)
                if last_t is not None and delay_sec > 0:
                    wait = delay_sec - (time.monotonic() - last_t)
                    if wait > 0:
                        if (time.monotonic() + wait) >= deadline:
                            requeue_unfetched([str(r["frontier_id"]) for r in batch[idx:]], conn=conn)
                            stats["budget_exhausted"] = True
                            break
                        time.sleep(wait)
                host_last_fetch[host] = time.monotonic()

                t0 = time.monotonic()
                try:
                    resp = active_session.get(url, timeout=15.0, follow_redirects=True)
                except UnsafeURLError as exc:
                    mark_result(fid, "blocked", error_code="ssrf_blocked", conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="blocked",
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", error_code="ssrf_blocked",
                        error_detail=str(exc), conn=conn,
                    )
                    stats["blocked"] += 1
                    continue
                except SafeHTTPError as exc:
                    is_to = "timeout" in str(exc).lower()
                    st = "timeout" if is_to else "error"
                    mark_result(fid, "failed", error_code=type(exc).__name__, conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status=st,
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", error_code=type(exc).__name__,
                        error_detail=str(exc), conn=conn,
                    )
                    stats["failed"] += 1
                    continue

                latency_ms = max(0, int((time.monotonic() - t0) * 1000))
                headers_dict = dict(resp.headers)
                if resp.status_code in (401, 403, 451):
                    mark_result(fid, "blocked", http_status=resp.status_code, error_code=f"http_{resp.status_code}", conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="blocked",
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", http_status=resp.status_code,
                        error_code=f"http_{resp.status_code}", latency_ms=latency_ms, conn=conn,
                    )
                    provenance.record_quota_outcome(
                        "focused_backlink_crawler", status="blocked",
                        tenant_id=tid, site_id=sid, error_code=f"http_{resp.status_code}", conn=conn,
                    )
                    stats["blocked"] += 1
                    continue
                if resp.status_code == 429:
                    ra = _parse_retry_after(resp.headers.get("retry-after"))
                    mark_result(fid, "blocked", http_status=429, error_code="http_429", retry_after_sec=ra, conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="rate_limited",
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", http_status=429,
                        error_code="http_429", latency_ms=latency_ms, conn=conn,
                    )
                    provenance.record_quota_outcome(
                        "focused_backlink_crawler", status="rate_limited",
                        tenant_id=tid, site_id=sid, error_code="http_429", retry_after_sec=ra, conn=conn,
                    )
                    stats["blocked"] += 1
                    continue
                if resp.status_code >= 400:
                    mark_result(fid, "failed", http_status=resp.status_code, error_code=f"http_{resp.status_code}", conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="error",
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", http_status=resp.status_code,
                        error_code=f"http_{resp.status_code}", latency_ms=latency_ms, conn=conn,
                    )
                    stats["failed"] += 1
                    continue

                html = resp.text
                if is_challenge_page(headers_dict, html):
                    mark_result(fid, "blocked", http_status=resp.status_code, error_code="challenge_page", conn=conn)
                    provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="captcha",
                        tenant_id=tid, site_id=sid, target_key=url,
                        reliability_label="unverified", http_status=resp.status_code,
                        error_code="challenge_page", latency_ms=latency_ms, conn=conn,
                    )
                    provenance.record_quota_outcome(
                        "focused_backlink_crawler", status="captcha",
                        tenant_id=tid, site_id=sid, error_code="challenge_page", conn=conn,
                    )
                    stats["blocked"] += 1
                    continue

                used_js = False
                visible_len = len(html_to_text(html))
                if visible_len < 150 and js_used < cfg["js_render_cap"] and (deadline - time.monotonic()) >= 15.0:
                    rendered, r_meta = renderer(resp.url, timeout=15.0, max_attempts=1, allowed_host=host)
                    js_used += 1
                    if rendered and rendered.get("html"):
                        html = str(rendered["html"])
                        used_js = True
                        stats["js_rendered"] += 1
                    elif r_meta and r_meta.get("status") in ("captcha", "blocked"):
                        r_st = str(r_meta.get("status"))
                        r_code = str(r_meta.get("error_code") or "js_render_blocked")
                        mark_result(fid, "blocked", http_status=r_meta.get("http_status"), error_code=r_code, conn=conn)
                        provenance.record_fetch(
                            source_key="focused_backlink_crawler", status=r_st,
                            tenant_id=tid, site_id=sid, target_key=url,
                            reliability_label="unverified", http_status=r_meta.get("http_status"),
                            error_code=r_code, conn=conn,
                        )
                        provenance.record_quota_outcome(
                            "focused_backlink_crawler", status=r_st,
                            tenant_id=tid, site_id=sid, error_code=r_code, conn=conn,
                        )
                        stats["blocked"] += 1
                        continue

                found = parse_links(html, resp.url, target_apex, content_language=resp.headers.get("content-language"))
                if found:
                    with provenance._cursor(conn) as cur:
                        for edge in found:
                            if _upsert_discovered_edge(
                                cur,
                                tenant_id=tid,
                                target_site_id=sid,
                                edge=edge,
                                http_status=resp.status_code,
                                link_source_id=link_source_id,
                                is_js_rendered=used_js,
                            ):
                                stats["edges_discovered"] += 1
                mark_result(fid, "done", http_status=resp.status_code, conn=conn)
                provenance.record_fetch(
                    source_key="focused_backlink_crawler", status="ok",
                    tenant_id=tid, site_id=sid, target_key=resp.url,
                    reliability_label="proxy", http_status=resp.status_code,
                    latency_ms=latency_ms, rows_affected=len(found), conn=conn,
                )
                stats["crawled"] += 1
    finally:
        if own_session:
            active_session.close()
        if link_source_id:
            final_status = "partial" if stats["budget_exhausted"] else "completed"
            with provenance._cursor(conn) as cur:
                cur.execute(
                    """
                    UPDATE link_sources
                       SET status = %s,
                           urls_processed = %s,
                           edges_discovered = %s,
                           completed_at = NOW()
                     WHERE link_source_id = %s::uuid
                    """,
                    (final_status, stats["crawled"], stats["edges_discovered"], link_source_id),
                )
    return stats


__all__ = ["ROBOTS_CACHE_MAX_HOSTS", "ROBOTS_CACHE_TTL_SEC", "run_crawl"]
