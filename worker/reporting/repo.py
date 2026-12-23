"""Metadata-only site loader, RBAC guard, and Postgres persistence for Phase B #6 reporting."""
from __future__ import annotations

import datetime as dt
import json
import re
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
from psycopg2.extras import RealDictCursor

from worker.reporting import ALLOWED_LANGUAGES, ALLOWED_SNAPSHOT_KINDS

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_ALLOWED_CADENCES = frozenset({"daily", "weekly", "alerts_only"})
_ALLOWED_SEVERITIES = frozenset({"info", "warning", "critical"})


class AuthorizationError(Exception):
    """Typed RBAC/tenant isolation error mapped directly to HTTP status codes."""

    def __init__(self, http_status: int, detail: str) -> None:
        super().__init__(detail)
        self.http_status = int(http_status)
        self.detail = str(detail)


def clean_uuid(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    return raw if raw and _UUID_RE.match(raw) else None


@contextmanager
def cursor(conn: Any = None) -> Iterator[Any]:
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


def load_site_meta(
    site_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return non-secret site metadata ONLY (zero site_credentials / VAULT_KEY access)."""
    sid = clean_uuid(site_id)
    if not sid:
        return None
    tid: str | None = None
    if tenant_id is not None:
        tid = clean_uuid(tenant_id)
        if not tid:
            return None
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT site_id::text AS site_id,
                   tenant_id::text AS tenant_id,
                   domain,
                   canonical_host,
                   niche,
                   parent_domain,
                   platform_adapter,
                   telegram_approval_chat_id,
                   alert_profile_id,
                   report_mode,
                   en_enabled,
                   ar_enabled,
                   is_active
              FROM sites
             WHERE site_id = %s::uuid
               AND is_active = TRUE
               AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
             LIMIT 1
            """,
            (sid, tid, tid),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def authorize_b6_actor(
    *,
    target_tenant_id: str | None = None,
    site_id: str | None = None,
    header_tenant_id: str | None = None,
    actor_user_id: str | None = None,
    mutating: bool = False,
    require_admin_scope: bool = False,
    require_approved_queue_access: bool = False,
    conn: Any = None,
) -> dict[str, Any]:
    """Enforce X-Tenant-Id and optional X-Actor-User-Id RBAC rules for Phase B #6 routes.

    Returns ``{"tenant_id": effective_tenant_id, "user_id": ..., "role": ..., "is_platform_admin": ...}``.
    """
    hdr_tid: str | None = None
    if header_tenant_id is not None and str(header_tenant_id).strip() != "":
        hdr_tid = clean_uuid(header_tenant_id)
        if not hdr_tid:
            raise AuthorizationError(422, "Invalid X-Tenant-Id header")

    tgt_tid = clean_uuid(target_tenant_id) if target_tenant_id else None
    if hdr_tid and tgt_tid and hdr_tid != tgt_tid:
        raise AuthorizationError(404, "Resource not found")

    if actor_user_id is None or str(actor_user_id).strip() == "":
        return {
            "tenant_id": tgt_tid or hdr_tid,
            "user_id": None,
            "role": "system",
            "is_platform_admin": True,
        }

    uid = clean_uuid(actor_user_id)
    if not uid:
        raise AuthorizationError(422, "Invalid X-Actor-User-Id header")

    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT user_id::text AS user_id,
                   tenant_id::text AS tenant_id,
                   role,
                   is_active,
                   is_platform_admin
              FROM users
             WHERE user_id = %s::uuid
               AND is_active = TRUE
             LIMIT 1
            """,
            (uid,),
        )
        actor = cur.fetchone()
        if not actor:
            raise AuthorizationError(403, "Unknown or inactive actor user")

        actor_tid = str(actor["tenant_id"]).lower()
        role = str(actor["role"] or "").strip().lower()
        is_admin = bool(actor["is_platform_admin"])

        if not is_admin:
            if hdr_tid and hdr_tid != actor_tid:
                raise AuthorizationError(404, "Resource not found")
            if tgt_tid and tgt_tid != actor_tid:
                raise AuthorizationError(404, "Resource not found")

        if require_approved_queue_access and not is_admin and role not in ("owner", "admin"):
            raise AuthorizationError(403, "Admin role required for approved deliveries queue")

        if mutating and role == "viewer" and not is_admin:
            raise AuthorizationError(403, "Read-only viewer accounts cannot perform mutations")

        if require_admin_scope and not is_admin and role not in ("owner", "admin"):
            raise AuthorizationError(403, "Owner or admin role required for this action")

        if site_id and not is_admin and role not in ("owner", "admin"):
            sid = clean_uuid(site_id)
            if not sid:
                raise AuthorizationError(404, "Resource not found")
            cur.execute(
                """
                SELECT 1
                  FROM user_site_access
                 WHERE user_id = %s::uuid
                   AND site_id = %s::uuid
                   AND can_chat = TRUE
                 LIMIT 1
                """,
                (uid, sid),
            )
            if not cur.fetchone():
                raise AuthorizationError(404, "Resource not found")

    return {
        "tenant_id": tgt_tid or hdr_tid or (None if is_admin else actor_tid),
        "user_id": uid,
        "role": role,
        "is_platform_admin": is_admin,
    }


def upsert_report_snapshot(
    *,
    tenant_id: str,
    site_id: str,
    report_date: dt.date,
    snapshot_kind: str,
    report_version: str,
    overall_status: str,
    verified_sections_count: int,
    unverified_sections_count: int,
    open_gaps_count: int,
    payload_json: dict[str, Any],
    payload_sha256: str,
    conn: Any = None,
) -> dict[str, Any]:
    kind = str(snapshot_kind or "").strip().lower()
    if kind not in ALLOWED_SNAPSHOT_KINDS:
        raise ValueError(f"invalid snapshot_kind: {snapshot_kind}")
    with cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO report_snapshots (
                tenant_id, site_id, report_date, snapshot_kind, report_version,
                overall_status, verified_sections_count, unverified_sections_count,
                open_gaps_count, payload_json, payload_sha256, generated_at
            ) VALUES (
                %s::uuid, %s::uuid, %s, %s, %s,
                %s, %s, %s,
                %s, %s::jsonb, %s, NOW()
            )
            ON CONFLICT (site_id, report_date, snapshot_kind) DO UPDATE SET
                report_version = EXCLUDED.report_version,
                overall_status = EXCLUDED.overall_status,
                verified_sections_count = EXCLUDED.verified_sections_count,
                unverified_sections_count = EXCLUDED.unverified_sections_count,
                open_gaps_count = EXCLUDED.open_gaps_count,
                payload_json = EXCLUDED.payload_json,
                payload_sha256 = EXCLUDED.payload_sha256,
                generated_at = NOW()
             WHERE report_snapshots.tenant_id = EXCLUDED.tenant_id
            RETURNING snapshot_id::text AS snapshot_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      report_date, snapshot_kind, report_version,
                      overall_status, verified_sections_count, unverified_sections_count,
                      open_gaps_count, payload_sha256, generated_at
            """,
            (
                str(tenant_id),
                str(site_id),
                report_date,
                kind,
                str(report_version),
                str(overall_status),
                int(verified_sections_count),
                int(unverified_sections_count),
                int(open_gaps_count),
                json.dumps(payload_json, ensure_ascii=False, separators=(",", ":")),
                str(payload_sha256),
            ),
        )
        row = cur.fetchone()
        if not row:
            raise AuthorizationError(404, "Snapshot tenant mismatch")
        out = dict(row)
        out["report_date"] = out["report_date"].isoformat()
        out["generated_at"] = out["generated_at"].isoformat()
        return out


def upsert_trend_points(
    *,
    snapshot_id: str | None,
    tenant_id: str,
    site_id: str,
    report_date: dt.date,
    points: list[dict[str, Any]],
    conn: Any = None,
) -> int:
    if not points:
        return 0
    written = 0
    with cursor(conn) as cur:
        for p in points:
            rel = str(p.get("reliability_label") or "").strip().lower()
            if rel not in ("authoritative", "proxy"):
                continue
            val = p.get("metric_value")
            if val is None or isinstance(val, bool):
                continue
            fval = float(val)
            cur.execute(
                """
                INSERT INTO report_trend_points (
                    snapshot_id, tenant_id, site_id, report_date, metric_key,
                    metric_value, source_key, reliability_label, measured_at, recorded_at
                ) VALUES (
                    %s::uuid, %s::uuid, %s::uuid, %s, %s,
                    %s, %s, %s, %s, NOW()
                )
                ON CONFLICT (site_id, report_date, metric_key) DO UPDATE SET
                    snapshot_id = EXCLUDED.snapshot_id,
                    metric_value = EXCLUDED.metric_value,
                    source_key = EXCLUDED.source_key,
                    reliability_label = EXCLUDED.reliability_label,
                    measured_at = EXCLUDED.measured_at,
                    recorded_at = NOW()
                 WHERE report_trend_points.tenant_id = EXCLUDED.tenant_id
                """,
                (
                    snapshot_id,
                    str(tenant_id),
                    str(site_id),
                    report_date,
                    str(p["metric_key"]),
                    fval,
                    p.get("source_key"),
                    rel,
                    p.get("measured_at"),
                ),
            )
            written += int(cur.rowcount or 0)
    return written


def list_report_snapshots(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 90,
    snapshot_kind: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    eff_days = max(1, min(365, int(days)))
    eff_limit = max(1, min(200, int(limit)))
    eff_offset = max(0, int(offset))
    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "report_date >= CURRENT_DATE - %s",
    ]
    params: list[Any] = [str(site_id), str(tenant_id), eff_days]
    if snapshot_kind:
        kind = str(snapshot_kind).strip().lower()
        if kind not in ALLOWED_SNAPSHOT_KINDS:
            raise ValueError(f"invalid snapshot_kind: {snapshot_kind}")
        clauses.append("snapshot_kind = %s")
        params.append(kind)
    where_sql = " AND ".join(clauses)

    with cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM report_snapshots WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT snapshot_id::text AS snapshot_id,
                   report_date, snapshot_kind, report_version, overall_status,
                   verified_sections_count, unverified_sections_count,
                   open_gaps_count, payload_sha256, generated_at
              FROM report_snapshots
             WHERE {where_sql}
             ORDER BY report_date DESC, generated_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_limit, eff_offset]),
        )
        items = []
        for r in cur.fetchall() or []:
            d = dict(r)
            d["report_date"] = d["report_date"].isoformat()
            d["generated_at"] = d["generated_at"].isoformat()
            items.append(d)
    return {"site_id": str(site_id), "total": total, "limit": eff_limit, "offset": eff_offset, "items": items}


def list_trend_points(
    site_id: str,
    tenant_id: str,
    metric_key: str,
    *,
    days: int = 90,
    limit: int = 90,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    eff_days = max(1, min(365, int(days)))
    eff_limit = max(1, min(200, int(limit)))
    eff_offset = max(0, int(offset))
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*)::int AS total
              FROM report_trend_points
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND metric_key = %s
               AND report_date >= CURRENT_DATE - %s
            """,
            (str(site_id), str(tenant_id), str(metric_key), eff_days),
        )
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            """
            SELECT point_id, snapshot_id::text AS snapshot_id, report_date,
                   metric_key, metric_value, source_key, reliability_label,
                   measured_at, recorded_at
              FROM report_trend_points
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND metric_key = %s
               AND report_date >= CURRENT_DATE - %s
             ORDER BY report_date DESC
             LIMIT %s OFFSET %s
            """,
            (str(site_id), str(tenant_id), str(metric_key), eff_days, eff_limit, eff_offset),
        )
        items = []
        for r in cur.fetchall() or []:
            d = dict(r)
            d["report_date"] = d["report_date"].isoformat()
            d["measured_at"] = d["measured_at"].isoformat() if d.get("measured_at") else None
            d["recorded_at"] = d["recorded_at"].isoformat()
            items.append(d)
    return {
        "site_id": str(site_id),
        "metric_key": str(metric_key),
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "items": items,
    }


def get_site_subscription(
    site_id: str,
    tenant_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT subscription_id::text AS subscription_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   channel, enabled, require_approval, telegram_chat_id,
                   cadence, min_alert_severity, quiet_hours_start, quiet_hours_end,
                   max_alerts_per_day, language, created_at, updated_at
              FROM report_subscriptions
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND channel = 'telegram'
             LIMIT 1
            """,
            (str(site_id), str(tenant_id)),
        )
        row = cur.fetchone()
    if not row:
        return {
            "subscription_id": None,
            "tenant_id": str(tenant_id),
            "site_id": str(site_id),
            "channel": "telegram",
            "enabled": False,
            "require_approval": True,
            "telegram_chat_id": None,
            "cadence": "weekly",
            "min_alert_severity": "warning",
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "max_alerts_per_day": 5,
            "language": "en",
            "created_at": None,
            "updated_at": None,
        }
    out = dict(row)
    out["created_at"] = out["created_at"].isoformat() if out.get("created_at") else None
    out["updated_at"] = out["updated_at"].isoformat() if out.get("updated_at") else None
    return out


def upsert_site_subscription(
    site_id: str,
    tenant_id: str,
    *,
    enabled: bool = False,
    require_approval: bool = True,
    telegram_chat_id: int | None = None,
    cadence: str = "weekly",
    min_alert_severity: str = "warning",
    quiet_hours_start: int | None = None,
    quiet_hours_end: int | None = None,
    max_alerts_per_day: int = 5,
    language: str = "en",
    conn: Any = None,
) -> dict[str, Any]:
    cad = str(cadence or "weekly").strip().lower()
    if cad not in _ALLOWED_CADENCES:
        raise ValueError(f"invalid cadence: {cadence}")
    sev = str(min_alert_severity or "warning").strip().lower()
    if sev not in _ALLOWED_SEVERITIES:
        raise ValueError(f"invalid min_alert_severity: {min_alert_severity}")
    lang = str(language or "en").strip().lower()
    if lang not in ALLOWED_LANGUAGES:
        raise ValueError(f"invalid language: {language}")
    if (quiet_hours_start is None) != (quiet_hours_end is None):
        raise ValueError("quiet_hours_start and quiet_hours_end must both be set or both be null")
    if quiet_hours_start is not None and not (0 <= int(quiet_hours_start) <= 23):
        raise ValueError("quiet_hours_start must be 0..23")
    if quiet_hours_end is not None and not (0 <= int(quiet_hours_end) <= 23):
        raise ValueError("quiet_hours_end must be 0..23")
    cap = int(max_alerts_per_day)
    if not (1 <= cap <= 50):
        raise ValueError("max_alerts_per_day must be 1..50")
    if enabled and telegram_chat_id is None:
        raise ValueError("telegram_chat_id is required when enabled=true")

    with cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO report_subscriptions (
                tenant_id, site_id, channel, enabled, require_approval,
                telegram_chat_id, cadence, min_alert_severity,
                quiet_hours_start, quiet_hours_end, max_alerts_per_day, language, updated_at
            ) VALUES (
                %s::uuid, %s::uuid, 'telegram', %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, NOW()
            )
            ON CONFLICT (site_id, channel) DO UPDATE SET
                enabled = EXCLUDED.enabled,
                require_approval = EXCLUDED.require_approval,
                telegram_chat_id = EXCLUDED.telegram_chat_id,
                cadence = EXCLUDED.cadence,
                min_alert_severity = EXCLUDED.min_alert_severity,
                quiet_hours_start = EXCLUDED.quiet_hours_start,
                quiet_hours_end = EXCLUDED.quiet_hours_end,
                max_alerts_per_day = EXCLUDED.max_alerts_per_day,
                language = EXCLUDED.language,
                updated_at = NOW()
             WHERE report_subscriptions.tenant_id = EXCLUDED.tenant_id
            RETURNING subscription_id::text AS subscription_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      channel, enabled, require_approval, telegram_chat_id,
                      cadence, min_alert_severity, quiet_hours_start, quiet_hours_end,
                      max_alerts_per_day, language, created_at, updated_at
            """,
            (
                str(tenant_id),
                str(site_id),
                bool(enabled),
                bool(require_approval),
                (int(telegram_chat_id) if telegram_chat_id is not None else None),
                cad,
                sev,
                (int(quiet_hours_start) if quiet_hours_start is not None else None),
                (int(quiet_hours_end) if quiet_hours_end is not None else None),
                cap,
                lang,
            ),
        )
        row = cur.fetchone()
        if not row:
            raise AuthorizationError(404, "Subscription tenant mismatch")
    out = dict(row)
    out["created_at"] = out["created_at"].isoformat() if out.get("created_at") else None
    out["updated_at"] = out["updated_at"].isoformat() if out.get("updated_at") else None
    return out


__all__ = [
    "AuthorizationError",
    "authorize_b6_actor",
    "clean_uuid",
    "cursor",
    "get_site_subscription",
    "list_report_snapshots",
    "list_trend_points",
    "load_site_meta",
    "upsert_report_snapshot",
    "upsert_site_subscription",
    "upsert_trend_points",
]
