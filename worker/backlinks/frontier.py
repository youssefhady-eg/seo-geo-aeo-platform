"""Postgres SKIP LOCKED crawl frontier queue with strict single-host lease exclusivity."""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import psycopg2
from psycopg2.extras import RealDictCursor

from adapters.shared.extractor_client import _resolve_public
from worker import provenance
from worker.backlinks.parser import compute_url_hash, normalize_backlink_url
from worker.urls import normalize_domain

log = logging.getLogger("worker.backlinks.frontier")

SEED_PRIORITIES: dict[str, int] = {
    "reverify": 80,
    "common_crawl": 70,
    "niche_directory": 65,
    "searxng": 60,
    "gsc": 55,
    "sitemap": 50,
    "site_brain": 40,
}

SEED_CAPS: dict[str, int] = {
    "reverify": 50,
    "common_crawl": 200,
    "niche_directory": 50,
    "searxng": 40,
    "gsc": 50,
    "sitemap": 50,
    "site_brain": 50,
}

ALLOWED_SEED_SOURCES = frozenset(SEED_PRIORITIES.keys())


def _is_valid_public_seed(url: str, *, validate_public: bool) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    if not validate_public:
        return True
    try:
        _resolve_public(url)
        return True
    except ValueError:
        return False


def seed_frontier(
    tenant_id: str,
    target_site_id: str,
    urls_by_source: dict[str, list[str]],
    *,
    depth: int = 0,
    validate_public: bool = True,
    conn: Any = None,
) -> dict[str, Any]:
    """Seeds ``crawl_frontier`` idempotently with SSRF/userinfo validation and per-source caps."""
    seeded = 0
    skipped = 0
    rejected = 0
    by_source: dict[str, int] = {}
    eff_depth = max(0, min(3, int(depth)))

    with provenance._cursor(conn) as cur:
        for source, raw_urls in (urls_by_source or {}).items():
            src = str(source or "").strip().lower()
            if src not in ALLOWED_SEED_SOURCES:
                rejected += len(raw_urls or [])
                continue
            cap = SEED_CAPS[src]
            prio = SEED_PRIORITIES[src]
            src_seeded = 0
            for raw_url in (raw_urls or [])[:cap]:
                candidate = str(raw_url or "").strip()
                if not candidate or not _is_valid_public_seed(candidate, validate_public=validate_public):
                    rejected += 1
                    continue
                norm = normalize_backlink_url(candidate)
                if not norm:
                    rejected += 1
                    continue
                host = normalize_domain(norm, strip_www=False)[:255]
                uhash = compute_url_hash(norm)
                cur.execute(
                    """
                    INSERT INTO crawl_frontier (
                        tenant_id, target_site_id, url, url_hash, host,
                        seed_source, depth, priority, status
                    ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s, %s, 'queued')
                    ON CONFLICT (target_site_id, url_hash) DO NOTHING
                    """,
                    (str(tenant_id), str(target_site_id), norm, uhash, host, src, eff_depth, prio),
                )
                if cur.rowcount and cur.rowcount > 0:
                    seeded += 1
                    src_seeded += 1
                else:
                    skipped += 1
            by_source[src] = src_seeded
    return {"seeded": seeded, "skipped": skipped, "rejected": rejected, "by_source": by_source}


def collect_seed_urls(
    site: dict[str, Any],
    sources: list[str] | None = None,
    *,
    extra_urls: list[str] | None = None,
    conn: Any = None,
) -> tuple[dict[str, list[str]], int]:
    """Collects seed URLs from configured internal sources and validated ``extra_urls``."""
    requested = [str(s).strip().lower() for s in (sources or ["site_brain", "gsc", "searxng", "sitemap"])]
    sid = str(site["site_id"])
    dom = str(site.get("domain") or "")
    out: dict[str, list[str]] = {}
    rejected = 0

    with provenance._cursor(conn) as cur:
        if "site_brain" in requested:
            cur.execute(
                """
                SELECT url FROM site_brain_items
                 WHERE site_id = %s::uuid AND COALESCE(slug, '') <> 'llms.txt'
                 ORDER BY last_synced_at DESC NULLS LAST
                 LIMIT %s
                """,
                (sid, SEED_CAPS["site_brain"]),
            )
            out["site_brain"] = [str(r["url"]) for r in cur.fetchall() if r.get("url")]

        if "gsc" in requested:
            cur.execute(
                """
                SELECT url, SUM(COALESCE(clicks, 0)) AS c
                  FROM search_performance_metrics
                 WHERE site_id = %s::uuid AND source = 'gsc'
                 GROUP BY url
                 ORDER BY c DESC
                 LIMIT %s
                """,
                (sid, SEED_CAPS["gsc"]),
            )
            out["gsc"] = [str(r["url"]) for r in cur.fetchall() if r.get("url")]

    if "sitemap" in requested and dom:
        out["sitemap"] = [f"https://{dom}/sitemap.xml"]

    if "searxng" in requested and dom:
        try:
            from worker.keyword_research import _searxng_search

            results, _ = _searxng_search(
                f'"{dom}" -site:{dom}',
                site_id=sid,
                tenant_id=site.get("tenant_id"),
            )
            out["searxng"] = [str(r.get("url") or "") for r in results[: SEED_CAPS["searxng"]] if r.get("url")]
        except Exception as exc:
            log.warning("searxng seed skipped for %s: %s", sid, type(exc).__name__)
            out["searxng"] = []

    if extra_urls:
        clean_extra: list[str] = []
        for u in extra_urls[: SEED_CAPS["niche_directory"]]:
            if _is_valid_public_seed(str(u), validate_public=True):
                clean_extra.append(str(u))
            else:
                rejected += 1
        out["niche_directory"] = clean_extra
    return out, rejected


def count_host_daily_fetches(host: str, *, conn: Any = None) -> int:
    """UTC-safe per-host daily fetch count from ``crawl_frontier`` (does NOT use ``source_quotas``)."""
    h = normalize_domain(host, strip_www=False)
    if not h:
        return 0
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM crawl_frontier
             WHERE host = %s
               AND (status IN ('leased', 'done', 'failed', 'blocked') OR attempts > 0)
               AND updated_at >= date_trunc('day', NOW(), 'UTC')
            """,
            (h,),
        )
        row = cur.fetchone()
        return int((row or {}).get("cnt") or 0)


_DEQUEUE_SQL = """
WITH ranked AS (
    SELECT f.frontier_id, f.host,
           ROW_NUMBER() OVER (
               PARTITION BY f.host
               ORDER BY f.priority DESC, f.next_fetch_at ASC, f.created_at ASC
           ) AS rn
      FROM crawl_frontier f
     WHERE f.target_site_id = %s::uuid
       AND f.status = 'queued'
       AND f.next_fetch_at <= NOW()
       AND NOT EXISTS (
           SELECT 1 FROM crawl_frontier active
            WHERE active.host = f.host
              AND active.status = 'leased'
       )
),
picked AS (
    SELECT f.frontier_id
      FROM crawl_frontier f
      JOIN ranked r ON r.frontier_id = f.frontier_id AND r.rn = 1
     ORDER BY f.priority DESC, f.next_fetch_at ASC, f.created_at ASC
     LIMIT %s
       FOR UPDATE OF f SKIP LOCKED
)
UPDATE crawl_frontier f
   SET status = 'leased',
       leased_by = %s,
       leased_until = NOW() + make_interval(secs => %s),
       attempts = f.attempts + 1,
       updated_at = NOW()
  FROM picked
 WHERE f.frontier_id = picked.frontier_id
RETURNING f.*;
"""


def lease_batch(
    target_site_id: str,
    limit: int = 10,
    *,
    worker_id: str = "worker",
    lease_sec: int = 300,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Atomically leases up to ``limit`` queued rows with at most one active lease per host."""
    lim = max(1, int(limit))
    wid = str(worker_id or "worker")[:100]
    lsec = max(30, int(lease_sec))
    unique_err = psycopg2.errors.UniqueViolation

    with provenance._cursor(conn) as cur:
        try:
            cur.execute("SAVEPOINT bl_lease_batch_sp")
            cur.execute(_DEQUEUE_SQL, (str(target_site_id), lim, wid, lsec))
            rows = [dict(r) for r in cur.fetchall()]
            cur.execute("RELEASE SAVEPOINT bl_lease_batch_sp")
            return rows
        except unique_err:
            cur.execute("ROLLBACK TO SAVEPOINT bl_lease_batch_sp")
            cur.execute("RELEASE SAVEPOINT bl_lease_batch_sp")
            leased: list[dict[str, Any]] = []
            for idx in range(lim):
                sp = f"bl_lease_one_{idx}"
                try:
                    cur.execute(f"SAVEPOINT {sp}")
                    cur.execute(_DEQUEUE_SQL, (str(target_site_id), 1, wid, lsec))
                    row = cur.fetchone()
                    cur.execute(f"RELEASE SAVEPOINT {sp}")
                    if not row:
                        break
                    leased.append(dict(row))
                except unique_err:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    cur.execute(f"RELEASE SAVEPOINT {sp}")
                    continue
            return leased


def requeue_unfetched(
    frontier_ids: list[str],
    *,
    defer_tomorrow: bool = False,
    conn: Any = None,
) -> None:
    """Returns unfetched leased rows to ``queued`` without consuming ``attempts``."""
    ids = [str(fid) for fid in frontier_ids if fid]
    if not ids:
        return
    with provenance._cursor(conn) as cur:
        if defer_tomorrow:
            cur.execute(
                """
                UPDATE crawl_frontier
                   SET status = 'queued',
                       leased_by = NULL,
                       leased_until = NULL,
                       attempts = GREATEST(0, attempts - 1),
                       next_fetch_at = date_trunc('day', NOW(), 'UTC') + INTERVAL '1 day',
                       updated_at = NOW()
                 WHERE frontier_id = ANY(%s::uuid[])
                """,
                (ids,),
            )
        else:
            cur.execute(
                """
                UPDATE crawl_frontier
                   SET status = 'queued',
                       leased_by = NULL,
                       leased_until = NULL,
                       attempts = GREATEST(0, attempts - 1),
                       updated_at = NOW()
                 WHERE frontier_id = ANY(%s::uuid[])
                """,
                (ids,),
            )


def mark_result(
    frontier_id: str,
    status: str,
    *,
    http_status: int | None = None,
    error_code: str | None = None,
    retry_after_sec: int | None = None,
    conn: Any = None,
) -> None:
    """Transitions a leased frontier row to terminal status or exponential-backoff requeue."""
    st = str(status or "failed").strip().lower()
    code = str(error_code).strip()[:100] if error_code else None
    with provenance._cursor(conn) as cur:
        if st == "failed":
            cur.execute(
                "SELECT attempts, max_attempts FROM crawl_frontier WHERE frontier_id = %s::uuid",
                (str(frontier_id),),
            )
            row = cur.fetchone()
            attempts = int((row or {}).get("attempts") or 1)
            max_attempts = int((row or {}).get("max_attempts") or 3)
            if attempts < max_attempts:
                delay = min(86_400, max(int(retry_after_sec or 0), 300 * (2 ** max(attempts - 1, 0))))
                cur.execute(
                    """
                    UPDATE crawl_frontier
                       SET status = 'queued',
                           leased_by = NULL,
                           leased_until = NULL,
                           next_fetch_at = NOW() + make_interval(secs => %s),
                           last_http_status = %s,
                           last_error_code = %s,
                           updated_at = NOW()
                     WHERE frontier_id = %s::uuid
                    """,
                    (delay, http_status, code, str(frontier_id)),
                )
                return
        cur.execute(
            """
            UPDATE crawl_frontier
               SET status = %s,
                   leased_by = NULL,
                   leased_until = NULL,
                   last_http_status = %s,
                   last_error_code = %s,
                   updated_at = NOW()
             WHERE frontier_id = %s::uuid
            """,
            (st, http_status, code, str(frontier_id)),
        )


def recover_stale_leases(*, batch_limit: int = 5000, conn: Any = None) -> int:
    lim = max(1, int(batch_limit))
    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            UPDATE crawl_frontier
               SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                   last_error_code = CASE WHEN attempts < max_attempts THEN last_error_code ELSE 'lease_expired' END,
                   leased_by = NULL,
                   leased_until = NULL,
                   next_fetch_at = CASE WHEN attempts < max_attempts THEN NOW() ELSE next_fetch_at END,
                   updated_at = NOW()
             WHERE ctid IN (
                 SELECT ctid
                   FROM crawl_frontier
                  WHERE status = 'leased'
                    AND leased_until < NOW()
                  LIMIT %s
             )
            """,
            (lim,),
        )
        return int(cur.rowcount or 0)


__all__ = [
    "ALLOWED_SEED_SOURCES",
    "SEED_CAPS",
    "SEED_PRIORITIES",
    "collect_seed_urls",
    "count_host_daily_fetches",
    "lease_batch",
    "mark_result",
    "recover_stale_leases",
    "seed_frontier",
]
