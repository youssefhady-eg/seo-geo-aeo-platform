"""Durable Postgres SKIP LOCKED queue for scalable Crawl4AI JS rendering."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2.extras import RealDictCursor

from adapters.shared.extractor_client import _resolve_public
from worker.rendering import compute_url_hash, rendering_config
from worker.urls import canonical_url, same_site_host

log = logging.getLogger("worker.rendering.queue")

VALID_SEED_SOURCES = frozenset({"sync_thin", "manual"})
VALID_QUEUE_STATUSES = frozenset({"queued", "leased", "done", "failed", "blocked", "skipped"})
VALID_SOURCE_KINDS = frozenset({"sync_thin", "rendered_link_discovery", "manual", "accessibility_audit"})


@contextmanager
def _cursor(conn: Any = None) -> Iterator[Any]:
    if conn is not None:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        return
    opened = psycopg2.connect("")
    try:
        with opened, opened.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
    finally:
        opened.close()


def _strip_query_fragment(url: str) -> str:
    """Canonicalize URL and explicitly clear query & fragment (canonical_url preserves query)."""
    norm = canonical_url(str(url or "").strip())
    parsed = urlparse(norm)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", "", ""))


def enqueue_url(
    site_id: str,
    tenant_id: str,
    url: str,
    *,
    canonical_host: str,
    source_kind: str = "manual",
    depth: int = 0,
    priority: int = 50,
    conn: Any = None,
) -> bool:
    """Insert a single normalized public URL into ``render_queue`` (deduped by ``url_hash``)."""
    clean = _strip_query_fragment(url)
    if not clean or len(clean) > 1024:
        return False
    if not same_site_host(clean, canonical_host):
        return False
    if source_kind not in VALID_SOURCE_KINDS:
        return False
    host = (urlparse(clean).hostname or "").strip().lower()[:255]
    if not host:
        return False
    u_hash = compute_url_hash(clean)
    eff_depth = max(0, min(2, int(depth)))
    eff_prio = max(1, min(100, int(priority)))
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO render_queue (
                tenant_id, site_id, url, url_hash, host, source_kind, depth, priority, status
            ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s, %s, 'queued')
            ON CONFLICT (site_id, url_hash) DO NOTHING
            RETURNING render_id
            """,
            (tenant_id, site_id, clean, u_hash, host, source_kind, eff_depth, eff_prio),
        )
        return cur.fetchone() is not None


def seed_render_queue(
    site_id: str,
    site: dict[str, Any],
    *,
    sources: list[str] | None = None,
    extra_urls: list[str] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Seed ``render_queue`` from thin ``site_brain_items`` and/or validated manual URLs."""
    cfg = rendering_config()
    sid = str(site_id)
    tid = str(site.get("tenant_id") or "")
    canonical_host = str(site.get("domain") or site.get("canonical_host") or "").strip().lower()
    if not tid or not canonical_host:
        raise ValueError("site tenant_id and domain are required")

    req_sources = list(sources) if sources is not None else ["sync_thin"]
    for src in req_sources:
        if src not in VALID_SEED_SOURCES:
            raise ValueError(f"unsupported seed source: {src}")

    manual_urls = list(extra_urls or [])
    if len(manual_urls) > 50:
        raise ValueError("extra_urls exceeds maximum of 50")

    # Validate all manual URLs up front (fail fast with ValueError -> HTTP 400).
    validated_manual: list[str] = []
    for raw in manual_urls:
        clean = _strip_query_fragment(raw)
        if not clean or len(clean) > 1024:
            raise ValueError("invalid manual URL")
        if not same_site_host(clean, canonical_host):
            raise ValueError("manual URL host does not match site domain")
        _resolve_public(clean)  # raises ValueError on private/loopback/metadata IPs
        validated_manual.append(clean)

    enqueued_thin = 0
    enqueued_manual = 0
    skipped = 0

    with _cursor(conn) as cur:
        if "sync_thin" in req_sources:
            cur.execute(
                """
                SELECT url
                  FROM site_brain_items
                 WHERE site_id = %s::uuid
                   AND COALESCE(slug, '') <> 'llms.txt'
                   AND length(COALESCE(body_text, '')) < 300
                   AND url IS NOT NULL
                   AND length(url) > 0
                 ORDER BY rendered_at ASC NULLS FIRST, url ASC
                 LIMIT %s
                """,
                (sid, int(cfg["seed_max_urls"])),
            )
            for row in cur.fetchall() or []:
                clean = _strip_query_fragment(row.get("url") or "")
                if not clean or len(clean) > 1024 or not same_site_host(clean, canonical_host):
                    skipped += 1
                    continue
                host = (urlparse(clean).hostname or "").strip().lower()[:255]
                cur.execute(
                    """
                    INSERT INTO render_queue (
                        tenant_id, site_id, url, url_hash, host, source_kind, depth, priority, status
                    ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'sync_thin', 0, 60, 'queued')
                    ON CONFLICT (site_id, url_hash) DO NOTHING
                    RETURNING render_id
                    """,
                    (tid, sid, clean, compute_url_hash(clean), host),
                )
                if cur.fetchone() is not None:
                    enqueued_thin += 1
                else:
                    skipped += 1

        for clean in validated_manual:
            host = (urlparse(clean).hostname or "").strip().lower()[:255]
            cur.execute(
                """
                INSERT INTO render_queue (
                    tenant_id, site_id, url, url_hash, host, source_kind, depth, priority, status
                ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'manual', 0, 80, 'queued')
                ON CONFLICT (site_id, url_hash) DO NOTHING
                RETURNING render_id
                """,
                (tid, sid, clean, compute_url_hash(clean), host),
            )
            if cur.fetchone() is not None:
                enqueued_manual += 1
            else:
                skipped += 1

    return {
        "site_id": sid,
        "enqueued": enqueued_thin + enqueued_manual,
        "enqueued_thin": enqueued_thin,
        "enqueued_manual": enqueued_manual,
        "skipped": skipped,
    }


def lease_render_batch(
    site_id: str,
    tenant_id: str,
    limit: int = 10,
    *,
    worker_id: str = "seo_worker",
    lease_sec: int = 180,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Atomically lease up to ``limit`` queued rows via ``FOR UPDATE SKIP LOCKED``."""
    eff_limit = max(1, min(25, int(limit)))
    eff_lease = max(30, min(600, int(lease_sec)))
    eff_worker = str(worker_id or "seo_worker").strip()[:100]
    with _cursor(conn) as cur:
        cur.execute(
            """
            WITH picked AS (
                SELECT render_id
                  FROM render_queue
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                   AND status = 'queued'
                   AND next_fetch_at <= NOW()
                 ORDER BY priority DESC, next_fetch_at ASC, created_at ASC
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
            )
            UPDATE render_queue rq
               SET status = 'leased',
                   attempts = rq.attempts + 1,
                   leased_by = %s,
                   leased_until = NOW() + make_interval(secs => %s),
                   updated_at = NOW()
              FROM picked
             WHERE rq.render_id = picked.render_id
         RETURNING rq.render_id::text, rq.tenant_id::text, rq.site_id::text,
                   rq.url, rq.url_hash, rq.host, rq.source_kind, rq.depth,
                   rq.priority, rq.attempts, rq.max_attempts
            """,
            (site_id, tenant_id, eff_limit, eff_worker, eff_lease),
        )
        rows = [dict(r) for r in (cur.fetchall() or [])]
    return rows


def requeue_unfetched_renders(
    render_ids: list[str],
    *,
    tenant_id: str,
    conn: Any = None,
) -> None:
    """Return unvisited leased rows to ``queued`` without burning ``attempts``."""
    ids = [str(rid) for rid in (render_ids or []) if rid]
    if not ids:
        return
    with _cursor(conn) as cur:
        cur.execute(
            """
            UPDATE render_queue
               SET status = 'queued',
                   attempts = GREATEST(0, attempts - 1),
                   leased_by = NULL,
                   leased_until = NULL,
                   next_fetch_at = NOW(),
                   updated_at = NOW()
             WHERE render_id = ANY(%s::uuid[])
               AND tenant_id = %s::uuid
               AND status = 'leased'
            """,
            (ids, tenant_id),
        )


def mark_render_result(
    render_id: str,
    tenant_id: str,
    status: str,
    *,
    http_status: int | None = None,
    rendered_text_chars: int | None = None,
    rendered_title: str | None = None,
    discovered_links_count: int = 0,
    updated_site_brain: bool = False,
    error_code: str | None = None,
    fetch_id: str | None = None,
    conn: Any = None,
) -> None:
    """Persist the outcome of one leased ``render_queue`` item with retry/backoff mapping."""
    eff_status = str(status or "error").strip().lower()
    eff_err = str(error_code).strip()[:100] if error_code else None
    eff_title = str(rendered_title).strip()[:300] if rendered_title else None
    eff_chars = max(0, int(rendered_text_chars)) if rendered_text_chars is not None else None
    eff_links = max(0, int(discovered_links_count or 0))
    eff_http = int(http_status) if http_status is not None else None

    with _cursor(conn) as cur:
        if eff_status == "ok":
            cur.execute(
                """
                UPDATE render_queue
                   SET status = 'done',
                       leased_by = NULL,
                       leased_until = NULL,
                       http_status = %s,
                       rendered_text_chars = %s,
                       rendered_title = %s,
                       discovered_links_count = %s,
                       updated_site_brain = %s,
                       error_code = %s,
                       fetch_id = %s::uuid,
                       updated_at = NOW()
                 WHERE render_id = %s::uuid
                   AND tenant_id = %s::uuid
                """,
                (
                    eff_http,
                    eff_chars,
                    eff_title,
                    eff_links,
                    bool(updated_site_brain),
                    eff_err,
                    fetch_id,
                    render_id,
                    tenant_id,
                ),
            )
            return

        if eff_status in ("blocked", "captcha", "rate_limited"):
            cur.execute(
                """
                UPDATE render_queue
                   SET status = 'blocked',
                       leased_by = NULL,
                       leased_until = NULL,
                       http_status = %s,
                       error_code = %s,
                       fetch_id = %s::uuid,
                       updated_at = NOW()
                 WHERE render_id = %s::uuid
                   AND tenant_id = %s::uuid
                """,
                (eff_http, eff_err or eff_status, fetch_id, render_id, tenant_id),
            )
            return

        if eff_status == "skipped":
            cur.execute(
                """
                UPDATE render_queue
                   SET status = 'skipped',
                       leased_by = NULL,
                       leased_until = NULL,
                       http_status = %s,
                       error_code = %s,
                       updated_at = NOW()
                 WHERE render_id = %s::uuid
                   AND tenant_id = %s::uuid
                """,
                (eff_http, eff_err, render_id, tenant_id),
            )
            return

        # timeout / error / unverified: retry with exponential backoff up to max_attempts
        cur.execute(
            """
            UPDATE render_queue
               SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                   leased_by = NULL,
                   leased_until = NULL,
                   http_status = %s,
                   error_code = %s,
                   fetch_id = %s::uuid,
                   next_fetch_at = CASE
                       WHEN attempts < max_attempts
                       THEN NOW() + make_interval(secs => LEAST(3600, 60 * (2 ^ GREATEST(0, attempts - 1)))::int)
                       ELSE next_fetch_at
                   END,
                   updated_at = NOW()
             WHERE render_id = %s::uuid
               AND tenant_id = %s::uuid
            """,
            (eff_http, eff_err or eff_status, fetch_id, render_id, tenant_id),
        )


def get_render_summary(
    site_id: str,
    tenant_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Return queue status counts, rendered ``site_brain_items`` count, and open render gaps."""
    counts = {k: 0 for k in sorted(VALID_QUEUE_STATUSES)}
    rendered_items = 0
    open_gaps: list[dict[str, Any]] = []
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT status, COUNT(*)::int AS cnt
              FROM render_queue
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid
             GROUP BY status
            """,
            (site_id, tenant_id),
        )
        for row in cur.fetchall() or []:
            st = str(row.get("status") or "")
            if st in counts:
                counts[st] = int(row.get("cnt") or 0)

        cur.execute(
            """
            SELECT COUNT(*)::int AS cnt
              FROM site_brain_items
             WHERE site_id = %s::uuid AND rendered_at IS NOT NULL
            """,
            (site_id,),
        )
        r = cur.fetchone()
        rendered_items = int(r["cnt"] or 0) if r else 0

        cur.execute(
            """
            SELECT gap_code, severity, message, status, last_seen_at
              FROM data_gaps
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND source_key = 'crawl4ai_render'
               AND status = 'open'
             ORDER BY last_seen_at DESC
             LIMIT 10
            """,
            (site_id, tenant_id),
        )
        for row in cur.fetchall() or []:
            item = dict(row)
            if item.get("last_seen_at") is not None:
                item["last_seen_at"] = item["last_seen_at"].isoformat()
            open_gaps.append(item)

    return {
        "site_id": str(site_id),
        "source_key": "crawl4ai_render",
        "reliability": "proxy",
        "caveat": "Proxy rendered view; does NOT change what non-JS AI crawlers see in raw HTML.",
        "queue_counts": counts,
        "rendered_site_brain_items": rendered_items,
        "open_gaps": open_gaps,
    }


def list_render_queue(
    site_id: str,
    tenant_id: str,
    *,
    status: str | None = None,
    source_kind: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    """Return paginated ``render_queue`` items scoped to ``site_id`` and ``tenant_id``."""
    eff_limit = max(1, min(200, int(limit)))
    eff_offset = max(0, int(offset))
    clauses = ["site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [site_id, tenant_id]
    if status:
        if status not in VALID_QUEUE_STATUSES:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    if source_kind:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"invalid source_kind: {source_kind}")
        clauses.append("source_kind = %s")
        params.append(source_kind)
    where_sql = " AND ".join(clauses)

    with _cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM render_queue WHERE {where_sql}", tuple(params))
        row = cur.fetchone()
        total = int(row["total"] or 0) if row else 0
        cur.execute(
            f"""
            SELECT render_id::text, url, host, source_kind, depth, priority,
                   status, attempts, max_attempts, http_status, rendered_text_chars,
                   rendered_title, discovered_links_count, updated_site_brain,
                   error_code, next_fetch_at, created_at, updated_at
              FROM render_queue
             WHERE {where_sql}
             ORDER BY priority DESC, updated_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_limit, eff_offset]),
        )
        items = []
        for r in cur.fetchall() or []:
            d = dict(r)
            for k in ("next_fetch_at", "created_at", "updated_at"):
                if d.get(k) is not None:
                    d[k] = d[k].isoformat()
            items.append(d)

    return {
        "site_id": str(site_id),
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "items": items,
    }


__all__ = [
    "VALID_QUEUE_STATUSES",
    "VALID_SEED_SOURCES",
    "VALID_SOURCE_KINDS",
    "enqueue_url",
    "get_render_summary",
    "lease_render_batch",
    "list_render_queue",
    "mark_render_result",
    "requeue_unfetched_renders",
    "seed_render_queue",
]
