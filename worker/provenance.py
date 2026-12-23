"""Centralized data provenance, quota, backoff, caching, and data-gap tracking.

All ``conn`` parameters accept an optional ``psycopg2`` connection (matching
``worker/bot/repo.py:_cursor(conn)``). When ``conn`` is ``None``, each helper opens
and closes its own database connection using the worker ``PG*`` environment variables.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import psycopg2
from psycopg2.extras import RealDictCursor

from worker.urls import canonical_url

log = logging.getLogger("worker.provenance")

MAX_CACHE_PAYLOAD_BYTES = 262_144  # 256 KB hard cap on cached_payload JSONB

SOURCE_RELIABILITY_DEFAULTS: dict[str, str] = {
    "gsc": "authoritative",
    "ga4": "authoritative",
    "bing_webmaster": "authoritative",
    "psi_lighthouse": "authoritative",
    "crux_field": "authoritative",
    "cms_api": "authoritative",
    "raw_html_probe": "authoritative",
    "crawl4ai_render": "proxy",
    "axe_accessibility": "proxy",
    "searxng_serp": "proxy",
    "llm_api": "proxy",
    "geo_llm_probe": "proxy",
    "clarity": "proxy",
    "first_party_rum": "authoritative",
    "first_party_backlinks": "proxy",
    "common_crawl_backlinks": "proxy",
    "focused_backlink_crawler": "proxy",
    "gsc_query_analytics": "authoritative",
    "searxng_visibility": "proxy",
    "openserp": "proxy",
}

_SENSITIVE_QUERY_KEYS = frozenset({
    "key",
    "apikey",
    "api_key",
    "token",
    "access_token",
    "secret",
    "client_secret",
    "refresh_token",
    "password",
    "auth",
    "sig",
    "signature",
})

_BEARER_RE = re.compile(r"(?i)(authorization(?:\s|%20)*(?::|=|%3a|%3d)(?:\s|%20)*bearer(?:\s|%20)+)\S+")
_SECRET_KV_RE = re.compile(
    r'(?i)(["\']?)\b(apikey|api_key|key|access_token|refresh_token|client_secret|token|x-api-key|password|secret|auth|sig|signature)\b(["\']?)'
    r'(\s*(?:=|:|%3d|%3a)\s*)(["\']?)([^&\s,;"\'<>]+)'
)
_USERINFO_RE = re.compile(r"(?i)(https?://)[^/@\s]+@")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _clean_uuid(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    return raw if raw and _UUID_RE.match(raw) else None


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


def sanitize_target_key(value: str | None, max_len: int = 512) -> str:
    """Strips URL userinfo and sensitive query params before storing ``target_key``."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            parsed = urlparse(raw)
            host = parsed.hostname or ""
            netloc = host
            try:
                port = parsed.port
            except ValueError:
                port = None
            if port and not ((parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)):
                netloc = f"{host}:{port}"
            filtered_qs = [
                (k, v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if k.strip().lower() not in _SENSITIVE_QUERY_KEYS
            ]
            raw = urlunparse((parsed.scheme, netloc, parsed.path, "", urlencode(filtered_qs), ""))
        except Exception:
            raw = _USERINFO_RE.sub(r"\1", raw)
    raw = _USERINFO_RE.sub(r"\1", raw)
    raw = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}{m.group(5)}[REDACTED]", raw)
    return raw[:max(1, int(max_len))]


def sanitize_error_detail(text: str | None, max_len: int = 300) -> str:
    """Redacts API keys, OAuth tokens, and Bearer credentials from error text."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    raw = _BEARER_RE.sub(lambda m: f"{m.group(1)}[REDACTED]", raw)
    raw = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}{m.group(5)}[REDACTED]", raw)
    raw = re.sub(r"\s+", " ", raw)
    return raw[:max(1, int(max_len))]


def compute_cache_key(
    tenant_id: str | None,
    site_id: str | None,
    source_key: str,
    target_url: str,
    *,
    strategy: str = "",
    device: str = "",
    locale: str = "",
) -> str:
    """Tenant/site-scoped SHA-256 cache key across URL, strategy, device, and locale."""
    norm_url = sanitize_target_key(canonical_url(target_url) or target_url)
    payload = [
        str(tenant_id or "").strip().lower() or None,
        str(site_id or "").strip().lower() or None,
        str(source_key or "").strip().lower(),
        norm_url,
        str(strategy or "").strip().lower(),
        str(device or "").strip().lower(),
        str(locale or "").strip().lower(),
    ]
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def utc_day_window_start(now: dt.datetime | None = None) -> dt.datetime:
    """Returns UTC midnight for the day containing ``now``."""
    cur_dt = now or dt.datetime.now(dt.timezone.utc)
    if cur_dt.tzinfo is None:
        cur_dt = cur_dt.replace(tzinfo=dt.timezone.utc)
    else:
        cur_dt = cur_dt.astimezone(dt.timezone.utc)
    return cur_dt.replace(hour=0, minute=0, second=0, microsecond=0)


def get_cached_fetch(cache_key: str, *, conn: Any = None) -> dict[str, Any] | None:
    """Returns the newest non-expired cached ``source_fetches`` row and bumps ``meta.cache_hits``."""
    ck = str(cache_key or "").strip()
    if not ck:
        return None
    try:
        with _cursor(conn) as cur:
            cur.execute(
                """
                SELECT fetch_id::text AS fetch_id, tenant_id::text AS tenant_id, site_id::text AS site_id,
                       source_key, target_key, cache_key, status, reliability_label,
                       cached_payload, fetched_at, expires_at, meta
                  FROM source_fetches
                 WHERE cache_key = %s
                   AND status = 'ok'
                   AND cached_payload IS NOT NULL
                   AND expires_at > NOW()
                 ORDER BY fetched_at DESC
                 LIMIT 1
                """,
                (ck,),
            )
            row = cur.fetchone()
            if not row:
                return None
            result = dict(row)
            try:
                if conn is not None:
                    cur.execute("SAVEPOINT provenance_cache_hit_sp")
                cur.execute(
                    """
                    UPDATE source_fetches
                       SET meta = jsonb_set(
                           COALESCE(meta, '{}'::jsonb),
                           '{cache_hits}',
                           to_jsonb(COALESCE((meta->>'cache_hits')::int, 0) + 1),
                           true
                       )
                     WHERE fetch_id = %s::uuid
                    """,
                    (result["fetch_id"],),
                )
                if conn is not None:
                    cur.execute("RELEASE SAVEPOINT provenance_cache_hit_sp")
            except Exception as bump_exc:
                if conn is not None:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT provenance_cache_hit_sp")
                        cur.execute("RELEASE SAVEPOINT provenance_cache_hit_sp")
                    except Exception:
                        pass
                log.warning("cache_hits bump skipped: %s", type(bump_exc).__name__)
            return result
    except Exception as exc:
        log.warning("get_cached_fetch failed: %s", type(exc).__name__)
        return None


def record_fetch(
    *,
    source_key: str,
    status: str,
    tenant_id: str | None = None,
    site_id: str | None = None,
    target_key: str = "",
    cache_key: str | None = None,
    reliability_label: str | None = None,
    http_status: int | None = None,
    error_code: str | None = None,
    error_detail: str | None = None,
    latency_ms: int = 0,
    rows_affected: int = 0,
    cached_payload: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
    meta: dict[str, Any] | None = None,
    conn: Any = None,
) -> str | None:
    """Best-effort insert into ``source_fetches`` enforcing reliability, secret, and size invariants."""
    src = str(source_key or "").strip().lower()
    st = str(status or "unverified").strip().lower()
    rel = str(reliability_label or SOURCE_RELIABILITY_DEFAULTS.get(src, "unverified")).strip().lower()
    if st not in ("ok", "cached"):
        rel = "unverified"
    elif rel not in ("authoritative", "proxy", "unverified"):
        rel = "unverified"

    clean_meta = dict(meta) if isinstance(meta, dict) else {}
    payload_json: str | None = None
    if cached_payload is not None and st == "ok":
        try:
            encoded = json.dumps(cached_payload, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > MAX_CACHE_PAYLOAD_BYTES:
                clean_meta["cache_dropped"] = "payload_too_large"
            else:
                payload_json = encoded
        except (TypeError, ValueError):
            clean_meta["cache_dropped"] = "unserializable"

    clean_target = sanitize_target_key(target_key, max_len=512)
    clean_err = sanitize_error_detail(error_detail, max_len=300) if error_detail else None
    clean_code = str(error_code).strip()[:100] if error_code else None
    tid = _clean_uuid(tenant_id)
    sid = _clean_uuid(site_id)
    ttl_val = int(ttl_seconds) if (ttl_seconds is not None and int(ttl_seconds) > 0 and st == "ok") else None

    try:
        with _cursor(conn) as cur:
            cur.execute(
                """
                INSERT INTO source_fetches (
                    tenant_id, site_id, source_key, target_key, cache_key,
                    status, reliability_label, http_status, error_code, error_detail,
                    latency_ms, rows_affected, cached_payload, expires_at, meta
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s::jsonb,
                    CASE WHEN %s::int IS NOT NULL THEN NOW() + make_interval(secs => %s::int) ELSE NULL END,
                    %s::jsonb
                )
                RETURNING fetch_id::text AS fetch_id
                """,
                (
                    tid,
                    sid,
                    src,
                    clean_target,
                    (str(cache_key).strip() if cache_key else None),
                    st,
                    rel,
                    (int(http_status) if http_status is not None else None),
                    clean_code,
                    clean_err,
                    max(0, int(latency_ms or 0)),
                    max(0, int(rows_affected or 0)),
                    payload_json,
                    ttl_val,
                    ttl_val,
                    json.dumps(clean_meta, ensure_ascii=False),
                ),
            )
            row = cur.fetchone()
            return str(row["fetch_id"]) if row else None
    except Exception as exc:
        log.warning("record_fetch(%s) failed: %s", src, type(exc).__name__)
        return None


def _read_quota_denial(
    cur: Any,
    *,
    scope_type: str,
    scope_id: str,
    source_key: str,
    window_start: dt.datetime,
    now_dt: dt.datetime,
    fallback_limit: int | None,
) -> dict[str, Any]:
    cur.execute(
        """
        SELECT used_count, limit_count, backoff_until
          FROM source_quotas
         WHERE scope_type = %s AND scope_id = %s
           AND source_key = %s AND window_kind = 'daily' AND window_start = %s
         LIMIT 1
        """,
        (scope_type, scope_id, source_key, window_start),
    )
    row = cur.fetchone()
    if not row:
        return {
            "allowed": False,
            "reason": "quota_exceeded",
            "scope": scope_type,
            "backoff_until": None,
            "used": 0,
            "limit": fallback_limit,
        }
    backoff_until = row["backoff_until"]
    in_backoff = False
    if backoff_until is not None:
        bo = backoff_until if backoff_until.tzinfo is not None else backoff_until.replace(tzinfo=dt.timezone.utc)
        in_backoff = bo > now_dt
    return {
        "allowed": False,
        "reason": "backoff" if in_backoff else "quota_exceeded",
        "scope": scope_type,
        "backoff_until": backoff_until.isoformat() if backoff_until is not None else None,
        "used": int(row["used_count"] or 0),
        "limit": int(row["limit_count"]) if row["limit_count"] is not None else fallback_limit,
    }


def _attempt_reserve_on_cur(
    cur: Any,
    *,
    scope_type: str,
    scope_id: str,
    tenant_id: str | None,
    site_id: str | None,
    source_key: str,
    window_start: dt.datetime,
    limit: int | None,
    now_dt: dt.datetime,
) -> dict[str, Any] | None:
    cur.execute(
        """
        INSERT INTO source_quotas (
            scope_type, scope_id, tenant_id, site_id, source_key,
            window_kind, window_start, used_count, limit_count
        ) VALUES (%s, %s, %s::uuid, %s::uuid, %s, 'daily', %s, 0, %s)
        ON CONFLICT (scope_type, scope_id, source_key, window_kind, window_start) DO NOTHING
        """,
        (scope_type, scope_id, tenant_id, site_id, source_key, window_start, limit),
    )
    cur.execute(
        """
        UPDATE source_quotas
           SET used_count = used_count + 1,
               limit_count = COALESCE(%s, limit_count),
               updated_at = NOW()
         WHERE scope_type = %s
           AND scope_id = %s
           AND source_key = %s
           AND window_kind = 'daily'
           AND window_start = %s
           AND (backoff_until IS NULL OR backoff_until <= %s)
           AND (%s::bigint IS NULL OR used_count < %s::bigint)
         RETURNING used_count, limit_count
        """,
        (limit, scope_type, scope_id, source_key, window_start, now_dt, limit, limit),
    )
    row = cur.fetchone()
    return dict(row) if row else None


def reserve_quota_slot(
    source_key: str,
    *,
    tenant_id: str | None = None,
    site_id: str | None = None,
    global_daily_limit: int | None = None,
    site_daily_limit: int | None = None,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Atomically checks backoff and reserves ``used_count += 1`` in one transaction.

    If ``global`` succeeds and ``site`` fails (backoff or site daily cap), rolls back the
    global increment (using a ``SAVEPOINT`` when ``conn`` is caller-owned).
    """
    src = str(source_key or "").strip().lower()
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=dt.timezone.utc)
    else:
        now_dt = now_dt.astimezone(dt.timezone.utc)
    win = utc_day_window_start(now_dt)
    tid = _clean_uuid(tenant_id)
    sid = _clean_uuid(site_id)
    g_lim = int(global_daily_limit) if (global_daily_limit is not None and int(global_daily_limit) > 0) else None
    s_lim = int(site_daily_limit) if (site_daily_limit is not None and int(site_daily_limit) > 0) else None
    check_site = bool(tid and sid)

    def _run(use_savepoint: bool, active_conn: Any) -> dict[str, Any]:
        sp = "provenance_reserve_sp"
        with active_conn.cursor(cursor_factory=RealDictCursor) as cur:
            if use_savepoint:
                cur.execute(f"SAVEPOINT {sp}")
            try:
                g_row = _attempt_reserve_on_cur(
                    cur,
                    scope_type="global",
                    scope_id="global",
                    tenant_id=None,
                    site_id=None,
                    source_key=src,
                    window_start=win,
                    limit=g_lim,
                    now_dt=now_dt,
                )
                if g_row is None:
                    if use_savepoint:
                        cur.execute(f"RELEASE SAVEPOINT {sp}")
                    else:
                        active_conn.rollback()
                    return _read_quota_denial(
                        cur,
                        scope_type="global",
                        scope_id="global",
                        source_key=src,
                        window_start=win,
                        now_dt=now_dt,
                        fallback_limit=g_lim,
                    )

                if check_site:
                    s_row = _attempt_reserve_on_cur(
                        cur,
                        scope_type="site",
                        scope_id=sid,
                        tenant_id=tid,
                        site_id=sid,
                        source_key=src,
                        window_start=win,
                        limit=s_lim,
                        now_dt=now_dt,
                    )
                    if s_row is None:
                        if use_savepoint:
                            cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                            cur.execute(f"RELEASE SAVEPOINT {sp}")
                        else:
                            active_conn.rollback()
                        return _read_quota_denial(
                            cur,
                            scope_type="site",
                            scope_id=sid,
                            source_key=src,
                            window_start=win,
                            now_dt=now_dt,
                            fallback_limit=s_lim,
                        )
                    if use_savepoint:
                        cur.execute(f"RELEASE SAVEPOINT {sp}")
                    else:
                        active_conn.commit()
                    return {
                        "allowed": True,
                        "reason": None,
                        "scope": None,
                        "backoff_until": None,
                        "used": int(s_row["used_count"] or 0),
                        "limit": int(s_row["limit_count"]) if s_row["limit_count"] is not None else s_lim,
                    }

                if use_savepoint:
                    cur.execute(f"RELEASE SAVEPOINT {sp}")
                else:
                    active_conn.commit()
                return {
                    "allowed": True,
                    "reason": None,
                    "scope": None,
                    "backoff_until": None,
                    "used": int(g_row["used_count"] or 0),
                    "limit": int(g_row["limit_count"]) if g_row["limit_count"] is not None else g_lim,
                }
            except Exception:
                if use_savepoint:
                    try:
                        cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        cur.execute(f"RELEASE SAVEPOINT {sp}")
                    except Exception:
                        pass
                else:
                    try:
                        active_conn.rollback()
                    except Exception:
                        pass
                raise

    try:
        if conn is not None:
            return _run(True, conn)
        opened = psycopg2.connect("")
        try:
            return _run(False, opened)
        finally:
            opened.close()
    except Exception as exc:
        log.warning("reserve_quota_slot(%s) failed: %s", src, type(exc).__name__)
        if src in (
            "psi_lighthouse",
            "gsc_query_analytics",
            "searxng_visibility",
            "crawl4ai_render",
            "axe_accessibility",
            "geo_llm_probe",
        ):
            return {
                "allowed": False,
                "reason": "quota_check_failed",
                "scope": "global",
                "backoff_until": None,
                "used": 0,
                "limit": g_lim,
            }
        return {
            "allowed": True,
            "reason": None,
            "scope": None,
            "backoff_until": None,
            "used": 0,
            "limit": None,
        }


def _update_quota_outcome_scope(
    cur: Any,
    *,
    scope_type: str,
    scope_id: str,
    tenant_id: str | None,
    site_id: str | None,
    source_key: str,
    window_start: dt.datetime,
    status: str,
    error_code: str | None,
    retry_after_sec: int | None,
    now_dt: dt.datetime,
) -> None:
    cur.execute(
        """
        INSERT INTO source_quotas (
            scope_type, scope_id, tenant_id, site_id, source_key,
            window_kind, window_start, used_count
        ) VALUES (%s, %s, %s::uuid, %s::uuid, %s, 'daily', %s, 0)
        ON CONFLICT (scope_type, scope_id, source_key, window_kind, window_start) DO NOTHING
        """,
        (scope_type, scope_id, tenant_id, site_id, source_key, window_start),
    )
    cur.execute(
        """
        SELECT consecutive_failures
          FROM source_quotas
         WHERE scope_type = %s AND scope_id = %s
           AND source_key = %s AND window_kind = 'daily' AND window_start = %s
         FOR UPDATE
        """,
        (scope_type, scope_id, source_key, window_start),
    )
    row = cur.fetchone()
    prev_failures = int(row["consecutive_failures"] or 0) if row else 0
    clean_code = str(error_code).strip()[:100] if error_code else None

    if status == "ok":
        cur.execute(
            """
            UPDATE source_quotas
               SET consecutive_failures = 0,
                   backoff_until = NULL,
                   last_status = 'ok',
                   last_error_code = NULL,
                   updated_at = NOW()
             WHERE scope_type = %s AND scope_id = %s
               AND source_key = %s AND window_kind = 'daily' AND window_start = %s
            """,
            (scope_type, scope_id, source_key, window_start),
        )
        return

    new_failures = prev_failures + 1
    rl_inc = 1 if status == "rate_limited" else 0
    blk_inc = 1 if status in ("blocked", "captcha") else 0
    backoff_until: dt.datetime | None = None

    if status == "rate_limited":
        exp_delay = 300 * (2 ** min(max(new_failures - 1, 0), 6))
        ra = max(0, int(retry_after_sec or 0))
        delay_sec = min(86_400, max(ra, exp_delay))
        backoff_until = now_dt + dt.timedelta(seconds=delay_sec)
    elif status in ("timeout", "error", "blocked", "captcha") and new_failures >= 2:
        delay_sec = min(3_600, 120 * (2 ** min(max(new_failures - 2, 0), 4)))
        backoff_until = now_dt + dt.timedelta(seconds=delay_sec)

    cur.execute(
        """
        UPDATE source_quotas
           SET rate_limited_count = rate_limited_count + %s,
               blocked_count = blocked_count + %s,
               consecutive_failures = %s,
               backoff_until = COALESCE(%s, backoff_until),
               last_status = %s,
               last_error_code = %s,
               updated_at = NOW()
         WHERE scope_type = %s AND scope_id = %s
           AND source_key = %s AND window_kind = 'daily' AND window_start = %s
        """,
        (rl_inc, blk_inc, new_failures, backoff_until, status, clean_code, scope_type, scope_id, source_key, window_start),
    )


def record_quota_outcome(
    source_key: str,
    *,
    status: str,
    tenant_id: str | None = None,
    site_id: str | None = None,
    error_code: str | None = None,
    retry_after_sec: int | None = None,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> None:
    """Updates backoff and failure counters for global & site scopes without double-incrementing ``used_count``."""
    st = str(status or "").strip().lower()
    if st in ("cached", "skipped"):
        return
    src = str(source_key or "").strip().lower()
    now_dt = now or dt.datetime.now(dt.timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=dt.timezone.utc)
    else:
        now_dt = now_dt.astimezone(dt.timezone.utc)
    win = utc_day_window_start(now_dt)
    tid = _clean_uuid(tenant_id)
    sid = _clean_uuid(site_id)

    try:
        with _cursor(conn) as cur:
            _update_quota_outcome_scope(
                cur,
                scope_type="global",
                scope_id="global",
                tenant_id=None,
                site_id=None,
                source_key=src,
                window_start=win,
                status=st,
                error_code=error_code,
                retry_after_sec=retry_after_sec,
                now_dt=now_dt,
            )
            if tid and sid:
                _update_quota_outcome_scope(
                    cur,
                    scope_type="site",
                    scope_id=sid,
                    tenant_id=tid,
                    site_id=sid,
                    source_key=src,
                    window_start=win,
                    status=st,
                    error_code=error_code,
                    retry_after_sec=retry_after_sec,
                    now_dt=now_dt,
                )
    except Exception as exc:
        log.warning("record_quota_outcome(%s) failed: %s", src, type(exc).__name__)


def upsert_data_gap(
    *,
    tenant_id: str,
    site_id: str,
    source_key: str,
    gap_code: str,
    message: str,
    severity: str = "warning",
    last_fetch_id: str | None = None,
    conn: Any = None,
) -> None:
    """Best-effort upsert/dedupe of an open ``data_gaps`` row keyed by ``(site_id, source_key, gap_code)``."""
    tid = _clean_uuid(tenant_id)
    sid = _clean_uuid(site_id)
    if not tid or not sid:
        return
    src = str(source_key or "").strip().lower()
    code = str(gap_code or "").strip()[:120]
    sev = str(severity or "warning").strip().lower()
    if sev not in ("info", "warning", "critical"):
        sev = "warning"
    msg = sanitize_error_detail(message, max_len=500) or code
    fid = _clean_uuid(last_fetch_id)
    try:
        with _cursor(conn) as cur:
            cur.execute(
                """
                INSERT INTO data_gaps (
                    tenant_id, site_id, source_key, gap_code, severity,
                    status, message, last_fetch_id, first_seen_at, last_seen_at,
                    resolved_at, occurrences
                ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'open', %s, %s::uuid, NOW(), NOW(), NULL, 1)
                ON CONFLICT (site_id, source_key, gap_code) DO UPDATE SET
                    severity = EXCLUDED.severity,
                    status = 'open',
                    message = EXCLUDED.message,
                    last_fetch_id = COALESCE(EXCLUDED.last_fetch_id, data_gaps.last_fetch_id),
                    last_seen_at = NOW(),
                    resolved_at = NULL,
                    occurrences = data_gaps.occurrences + 1
                """,
                (tid, sid, src, code, sev, msg, fid),
            )
    except Exception as exc:
        log.warning("upsert_data_gap(%s/%s) failed: %s", src, code, type(exc).__name__)


def resolve_data_gap(
    *,
    site_id: str,
    source_key: str,
    gap_code: str,
    conn: Any = None,
) -> bool:
    """Best-effort resolves an open ``data_gaps`` row. Returns True if a row transitioned to resolved."""
    sid = _clean_uuid(site_id)
    if not sid:
        return False
    src = str(source_key or "").strip().lower()
    code = str(gap_code or "").strip()[:120]
    try:
        with _cursor(conn) as cur:
            cur.execute(
                """
                UPDATE data_gaps
                   SET status = 'resolved',
                       resolved_at = NOW()
                 WHERE site_id = %s::uuid
                   AND source_key = %s
                   AND gap_code = %s
                   AND status = 'open'
                """,
                (sid, src, code),
            )
            return cur.rowcount > 0
    except Exception as exc:
        log.warning("resolve_data_gap(%s/%s) failed: %s", src, code, type(exc).__name__)
        return False


def get_site_provenance_summary(
    site_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Returns compact provenance summary for one site (optionally scoped by ``tenant_id``)."""
    empty: dict[str, Any] = {"open_gaps": [], "latest_fetches": {}, "rendered_items_count": 0}
    sid = _clean_uuid(site_id)
    if not sid:
        return empty
    tid = _clean_uuid(tenant_id) if tenant_id else None
    try:
        with _cursor(conn) as cur:
            if tid:
                cur.execute(
                    """
                    SELECT source_key, gap_code, severity, message, occurrences, last_seen_at
                      FROM data_gaps
                     WHERE site_id = %s::uuid AND tenant_id = %s::uuid AND status = 'open'
                     ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                              last_seen_at DESC
                     LIMIT 20
                    """,
                    (sid, tid),
                )
            else:
                cur.execute(
                    """
                    SELECT source_key, gap_code, severity, message, occurrences, last_seen_at
                      FROM data_gaps
                     WHERE site_id = %s::uuid AND status = 'open'
                     ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                              last_seen_at DESC
                     LIMIT 20
                    """,
                    (sid,),
                )
            open_gaps = [
                {
                    "source_key": str(r["source_key"]),
                    "gap_code": str(r["gap_code"]),
                    "severity": str(r["severity"]),
                    "message": str(r["message"]),
                    "occurrences": int(r["occurrences"] or 1),
                    "last_seen_at": r["last_seen_at"].isoformat() if r.get("last_seen_at") else None,
                }
                for r in cur.fetchall()
            ]

            if tid:
                cur.execute(
                    """
                    SELECT DISTINCT ON (source_key)
                           source_key, status, reliability_label, fetched_at, error_code
                      FROM source_fetches
                     WHERE site_id = %s::uuid AND tenant_id = %s::uuid
                     ORDER BY source_key, fetched_at DESC
                    """,
                    (sid, tid),
                )
            else:
                cur.execute(
                    """
                    SELECT DISTINCT ON (source_key)
                           source_key, status, reliability_label, fetched_at, error_code
                      FROM source_fetches
                     WHERE site_id = %s::uuid
                     ORDER BY source_key, fetched_at DESC
                    """,
                    (sid,),
                )
            latest_fetches = {
                str(r["source_key"]): {
                    "status": str(r["status"]),
                    "reliability_label": str(r["reliability_label"]),
                    "fetched_at": r["fetched_at"].isoformat() if r.get("fetched_at") else None,
                    "error_code": r["error_code"],
                }
                for r in cur.fetchall()
            }

            if tid:
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt
                      FROM site_brain_items sbi
                      JOIN sites s ON s.site_id = sbi.site_id
                     WHERE sbi.site_id = %s::uuid AND s.tenant_id = %s::uuid
                       AND sbi.rendered_at IS NOT NULL
                    """,
                    (sid, tid),
                )
            else:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM site_brain_items WHERE site_id = %s::uuid AND rendered_at IS NOT NULL",
                    (sid,),
                )
            rendered_count = int((cur.fetchone() or {}).get("cnt") or 0)
        return {
            "open_gaps": open_gaps,
            "latest_fetches": latest_fetches,
            "rendered_items_count": rendered_count,
        }
    except Exception as exc:
        log.warning("get_site_provenance_summary failed: %s", type(exc).__name__)
        return empty


def get_status_provenance_summary(user: dict[str, Any], conn: Any = None) -> dict[str, Any]:
    """RBAC-scoped provenance summary for ``/status``.

    Global PSI counts are gated strictly on the database ``users.is_platform_admin`` column,
    never on the caller-supplied ``user`` dictionary.
    """
    empty: dict[str, Any] = {
        "open_gaps_count": 0,
        "blocked_or_429_24h": 0,
        "psi_state": "ok",
        "psi_global_used": None,
        "psi_global_limit": None,
    }
    uid = _clean_uuid((user or {}).get("user_id"))
    if not uid:
        return empty
    win = utc_day_window_start()
    try:
        with _cursor(conn) as cur:
            cur.execute(
                """
                SELECT is_platform_admin, role, tenant_id::text AS tenant_id
                  FROM users
                 WHERE user_id = %s::uuid AND is_active
                 LIMIT 1
                """,
                (uid,),
            )
            db_user = cur.fetchone()
            if not db_user:
                return empty
            is_admin = bool(db_user["is_platform_admin"])

            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                  FROM data_gaps dg
                  JOIN sites s ON s.site_id = dg.site_id
                  JOIN users u ON u.user_id = %s::uuid AND u.is_active
                 WHERE dg.status = 'open' AND s.is_active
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
                """,
                (uid,),
            )
            open_gaps_count = int((cur.fetchone() or {}).get("cnt") or 0)

            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                  FROM source_fetches sf
                  JOIN sites s ON s.site_id = sf.site_id
                  JOIN users u ON u.user_id = %s::uuid AND u.is_active
                 WHERE sf.fetched_at >= NOW() - INTERVAL '24 hours'
                   AND sf.status IN ('rate_limited', 'blocked', 'captcha')
                   AND s.is_active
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
                """,
                (uid,),
            )
            blocked_24h = int((cur.fetchone() or {}).get("cnt") or 0)

            cur.execute(
                """
                SELECT used_count, limit_count, backoff_until
                  FROM source_quotas
                 WHERE scope_type = 'global' AND scope_id = 'global'
                   AND source_key = 'psi_lighthouse'
                   AND window_kind = 'daily' AND window_start = %s
                 LIMIT 1
                """,
                (win,),
            )
            q_row = cur.fetchone()
            psi_state = "ok"
            psi_used: int | None = None
            psi_limit: int | None = None
            if q_row:
                used_val = int(q_row["used_count"] or 0)
                lim_val = int(q_row["limit_count"]) if q_row["limit_count"] is not None else None
                bo = q_row["backoff_until"]
                now_utc = dt.datetime.now(dt.timezone.utc)
                if bo is not None:
                    bo_utc = bo if bo.tzinfo is not None else bo.replace(tzinfo=dt.timezone.utc)
                    if bo_utc > now_utc:
                        psi_state = "cooling_down"
                if psi_state == "ok" and lim_val is not None and used_val >= lim_val:
                    psi_state = "quota_exceeded"
                if is_admin:
                    psi_used = used_val
                    psi_limit = lim_val
            return {
                "open_gaps_count": open_gaps_count,
                "blocked_or_429_24h": blocked_24h,
                "psi_state": psi_state,
                "psi_global_used": psi_used,
                "psi_global_limit": psi_limit,
            }
    except Exception as exc:
        log.warning("get_status_provenance_summary failed: %s", type(exc).__name__)
        return empty


def prune_expired_records(*, batch_limit: int = 5000, conn: Any = None) -> dict[str, int]:
    """Bounded ``ctid`` cleanup of expired provenance rows and Phase B #2 backlink tables."""
    lim = max(1, int(batch_limit))
    counts = {
        "payloads_cleared": 0,
        "fetches_deleted": 0,
        "gaps_deleted": 0,
        "quotas_deleted": 0,
        "frontier_leases_recovered": 0,
        "verifications_deleted": 0,
        "frontier_deleted": 0,
        "edges_deleted": 0,
        "link_sources_deleted": 0,
        "render_leases_recovered": 0,
        "render_queue_deleted": 0,
        "accessibility_audits_deleted": 0,
        "rum_events_deleted": 0,
        "geo_probes_deleted": 0,
        "report_snapshots_deleted": 0,
        "report_trend_points_deleted": 0,
        "alert_events_deleted": 0,
        "alert_deliveries_deleted": 0,
    }
    try:
        rum_retention_days = max(7, min(365, int(os.environ.get("RUM_RETENTION_DAYS", "90"))))
    except (TypeError, ValueError):
        rum_retention_days = 90
    try:
        geo_retention_days = max(7, min(365, int(os.environ.get("GEO_PROBE_RETENTION_DAYS", "90"))))
    except (TypeError, ValueError):
        geo_retention_days = 90

    def _clamp_days(env_name: str, default: int, lo: int = 7, hi: int = 730) -> int:
        try:
            return max(lo, min(hi, int(os.environ.get(env_name, str(default)))))
        except (TypeError, ValueError):
            return default

    snap_retention_days = _clamp_days("REPORT_SNAPSHOT_RETENTION_DAYS", 365)
    trend_retention_days = _clamp_days("REPORT_TREND_RETENTION_DAYS", 365)
    alert_event_retention_days = _clamp_days("ALERT_EVENT_RETENTION_DAYS", 180)
    alert_delivery_retention_days = _clamp_days("ALERT_DELIVERY_RETENTION_DAYS", 90)
    with _cursor(conn) as cur:
        cur.execute(
            """
            UPDATE source_fetches
               SET cached_payload = NULL
             WHERE ctid IN (
                 SELECT ctid
                   FROM source_fetches
                  WHERE cached_payload IS NOT NULL
                    AND expires_at IS NOT NULL
                    AND expires_at < NOW() - INTERVAL '1 day'
                  LIMIT %s
             )
            """,
            (lim,),
        )
        counts["payloads_cleared"] = int(cur.rowcount or 0)

        cur.execute(
            """
            DELETE FROM source_fetches
             WHERE ctid IN (
                 SELECT sf.ctid
                   FROM source_fetches sf
                   JOIN data_sources ds ON ds.source_key = sf.source_key
                  WHERE sf.fetched_at < NOW() - make_interval(days => ds.retention_days)
                  LIMIT %s
             )
            """,
            (lim,),
        )
        counts["fetches_deleted"] = int(cur.rowcount or 0)

        cur.execute(
            """
            DELETE FROM data_gaps
             WHERE ctid IN (
                 SELECT ctid
                   FROM data_gaps
                  WHERE status = 'resolved'
                    AND resolved_at IS NOT NULL
                    AND resolved_at < NOW() - INTERVAL '90 days'
                  LIMIT %s
             )
            """,
            (lim,),
        )
        counts["gaps_deleted"] = int(cur.rowcount or 0)

        cur.execute(
            """
            DELETE FROM source_quotas
             WHERE ctid IN (
                 SELECT ctid
                   FROM source_quotas
                  WHERE window_kind = 'daily'
                    AND window_start < NOW() - INTERVAL '90 days'
                  LIMIT %s
             )
            """,
            (lim,),
        )
        counts["quotas_deleted"] = int(cur.rowcount or 0)

        # Phase B #2 / #3 / #4 statements use unconditional SAVEPOINTs so a failure (e.g. before
        # a migration is applied) never aborts the outer transaction or rolls back earlier ops.
        b2_ops: list[tuple[str, str, tuple[Any, ...]]] = [
            (
                "frontier_leases_recovered",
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
            ),
            (
                "verifications_deleted",
                """
                DELETE FROM link_verifications
                 WHERE ctid IN (
                     SELECT ctid
                       FROM link_verifications
                      WHERE checked_at < NOW() - INTERVAL '180 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "frontier_deleted",
                """
                DELETE FROM crawl_frontier
                 WHERE ctid IN (
                     SELECT ctid
                       FROM crawl_frontier
                      WHERE (status IN ('done', 'failed', 'robots_disallowed', 'skipped')
                             AND updated_at < NOW() - INTERVAL '30 days')
                         OR (status = 'blocked'
                             AND updated_at < NOW() - INTERVAL '90 days')
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "edges_deleted",
                """
                DELETE FROM backlink_edges
                 WHERE ctid IN (
                     SELECT ctid
                       FROM backlink_edges
                      WHERE status = 'lost'
                        AND lost_at IS NOT NULL
                        AND lost_at < NOW() - INTERVAL '365 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "link_sources_deleted",
                """
                DELETE FROM link_sources
                 WHERE ctid IN (
                     SELECT ctid
                       FROM link_sources
                      WHERE status IN ('completed', 'partial', 'failed')
                        AND completed_at IS NOT NULL
                        AND completed_at < NOW() - INTERVAL '365 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "gsc_positions_deleted",
                """
                DELETE FROM gsc_query_positions
                 WHERE ctid IN (
                     SELECT ctid
                       FROM gsc_query_positions
                      WHERE metric_date < CURRENT_DATE - 180
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "visibility_snapshots_deleted",
                """
                DELETE FROM geo_visibility_snapshots
                 WHERE ctid IN (
                     SELECT ctid
                       FROM geo_visibility_snapshots
                      WHERE observed_at < NOW() - INTERVAL '90 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "visibility_targets_deleted",
                """
                DELETE FROM visibility_targets
                 WHERE ctid IN (
                     SELECT ctid
                       FROM visibility_targets
                      WHERE is_active = FALSE
                        AND updated_at < NOW() - INTERVAL '180 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "render_leases_recovered",
                """
                UPDATE render_queue
                   SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                       error_code = CASE WHEN attempts < max_attempts THEN error_code ELSE 'lease_expired' END,
                       leased_by = NULL,
                       leased_until = NULL,
                       next_fetch_at = CASE WHEN attempts < max_attempts THEN NOW() ELSE next_fetch_at END,
                       updated_at = NOW()
                 WHERE ctid IN (
                     SELECT ctid
                       FROM render_queue
                      WHERE status = 'leased'
                        AND leased_until < NOW()
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "render_queue_deleted",
                """
                DELETE FROM render_queue
                 WHERE ctid IN (
                     SELECT ctid
                       FROM render_queue
                      WHERE (status IN ('done', 'failed', 'skipped')
                             AND updated_at < NOW() - INTERVAL '30 days')
                         OR (status = 'blocked'
                             AND updated_at < NOW() - INTERVAL '90 days')
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "accessibility_audits_deleted",
                """
                DELETE FROM accessibility_audits
                 WHERE ctid IN (
                     SELECT ctid
                       FROM accessibility_audits
                      WHERE audited_at < NOW() - INTERVAL '90 days'
                      LIMIT %s
                 )
                """,
                (lim,),
            ),
            (
                "rum_events_deleted",
                """
                DELETE FROM rum_web_vitals_events
                 WHERE ctid IN (
                     SELECT ctid
                       FROM rum_web_vitals_events
                      WHERE recorded_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (rum_retention_days, lim),
            ),
            (
                "geo_probes_deleted",
                """
                DELETE FROM geo_citation_probes
                 WHERE ctid IN (
                     SELECT ctid
                       FROM geo_citation_probes
                      WHERE probed_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (geo_retention_days, lim),
            ),
            (
                "report_snapshots_deleted",
                """
                DELETE FROM report_snapshots
                 WHERE ctid IN (
                     SELECT ctid
                       FROM report_snapshots
                      WHERE generated_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (snap_retention_days, lim),
            ),
            (
                "report_trend_points_deleted",
                """
                DELETE FROM report_trend_points
                 WHERE ctid IN (
                     SELECT ctid
                       FROM report_trend_points
                      WHERE recorded_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (trend_retention_days, lim),
            ),
            (
                "alert_events_deleted",
                """
                DELETE FROM alert_events
                 WHERE ctid IN (
                     SELECT ctid
                       FROM alert_events
                      WHERE status = 'resolved'
                        AND resolved_at IS NOT NULL
                        AND resolved_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (alert_event_retention_days, lim),
            ),
            (
                "alert_deliveries_deleted",
                """
                DELETE FROM alert_deliveries
                 WHERE ctid IN (
                     SELECT ctid
                       FROM alert_deliveries
                      WHERE created_at < NOW() - make_interval(days => %s)
                      LIMIT %s
                 )
                """,
                (alert_delivery_retention_days, lim),
            ),
        ]
        for key, sql, params in b2_ops:
            sp = f"prune_b2_{key}"
            try:
                cur.execute(f"SAVEPOINT {sp}")
                cur.execute(sql, params)
                counts[key] = int(cur.rowcount or 0)
                cur.execute(f"RELEASE SAVEPOINT {sp}")
            except Exception as exc:
                try:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    cur.execute(f"RELEASE SAVEPOINT {sp}")
                except Exception:
                    pass
                log.warning("prune_expired_records(%s) skipped: %s", key, type(exc).__name__)
    return counts


__all__ = [
    "MAX_CACHE_PAYLOAD_BYTES",
    "SOURCE_RELIABILITY_DEFAULTS",
    "compute_cache_key",
    "get_cached_fetch",
    "get_site_provenance_summary",
    "get_status_provenance_summary",
    "prune_expired_records",
    "record_fetch",
    "record_quota_outcome",
    "reserve_quota_slot",
    "resolve_data_gap",
    "sanitize_error_detail",
    "sanitize_target_key",
    "upsert_data_gap",
    "utc_day_window_start",
]
