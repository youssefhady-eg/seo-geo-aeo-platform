"""Governed alert delivery queue & suppression policy (seo_worker never sends Telegram)."""
from __future__ import annotations

import datetime as dt
from typing import Any

from worker.alerts import ALLOWED_DELIVERY_STATUSES, SEVERITY_RANK, alerts_config
from worker.reporting import formatters, repo


class DeliveryStateError(Exception):
    """Raised on illegal delivery transition or disabled kill-switch (HTTP 409)."""


def _serialize_delivery(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for k in ("approved_at", "created_at", "sent_at"):
        if out.get(k) is not None and hasattr(out[k], "isoformat"):
            out[k] = out[k].isoformat()
    return out


def is_quiet_hour(hour_utc: int, start: int | None, end: int | None) -> bool:
    """Evaluate UTC quiet hours handling overnight wrap-around (e.g. 22..7)."""
    if start is None or end is None:
        return False
    s, e, h = int(start), int(end), int(hour_utc)
    if s == e:
        return False
    if s < e:
        return s <= h < e
    return h >= s or h < e


def _insert_delivery(
    cur: Any,
    *,
    event_id: str,
    tenant_id: str,
    site_id: str,
    channel: str,
    delivery_mode: str,
    status: str,
    target_chat_id: int | None,
    dedupe_bucket: str,
    rendered_chunks_count: int,
    rendered_preview: str,
) -> dict[str, Any] | None:
    cur.execute(
        """
        INSERT INTO alert_deliveries (
            event_id, tenant_id, site_id, channel, delivery_mode, status,
            target_chat_id, dedupe_bucket, rendered_chunks_count, rendered_preview
        ) VALUES (
            %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
            %s, %s, %s, %s
        )
        ON CONFLICT (event_id, channel, dedupe_bucket)
            WHERE status IN ('pending_approval', 'approved', 'sent')
        DO NOTHING
        RETURNING delivery_id::text AS delivery_id,
                  event_id::text AS event_id,
                  tenant_id::text AS tenant_id,
                  site_id::text AS site_id,
                  channel, delivery_mode, status, target_chat_id,
                  dedupe_bucket, rendered_chunks_count, rendered_preview,
                  approved_by::text AS approved_by, approved_at,
                  error_code, created_at, sent_at
        """,
        (
            str(event_id),
            str(tenant_id),
            str(site_id),
            channel,
            delivery_mode,
            status,
            (int(target_chat_id) if target_chat_id is not None else None),
            dedupe_bucket,
            max(1, int(rendered_chunks_count)),
            str(rendered_preview or "")[:4000],
        ),
    )
    row = cur.fetchone()
    return _serialize_delivery(dict(row)) if row else None


def evaluate_delivery_decision(
    event: dict[str, Any],
    rule: dict[str, Any],
    sub: dict[str, Any],
    *,
    prev_cooldown_until: dt.datetime | None = None,
    site_daily_count: int = 0,
    global_daily_count: int = 0,
    now_utc: dt.datetime,
    live_send_enabled: bool,
    global_daily_cap: int,
) -> tuple[str, str]:
    """Pure §7.1 policy check returning ``(delivery_mode, status)``."""
    if not bool(rule.get("notify_telegram")) or not bool(sub.get("enabled")) or sub.get("telegram_chat_id") is None:
        return "dry_run", "suppressed_opt_out"
    ev_rank = SEVERITY_RANK.get(str(event.get("severity") or "warning"), 2)
    min_rank = SEVERITY_RANK.get(str(sub.get("min_alert_severity") or "warning"), 2)
    if ev_rank < min_rank:
        return "dry_run", "suppressed_opt_out"
    if prev_cooldown_until is not None:
        pc = prev_cooldown_until if prev_cooldown_until.tzinfo is not None else prev_cooldown_until.replace(tzinfo=dt.timezone.utc)
        if now_utc < pc:
            return "dry_run", "suppressed_cooldown"
    if is_quiet_hour(now_utc.hour, sub.get("quiet_hours_start"), sub.get("quiet_hours_end")):
        return "dry_run", "suppressed_quiet_hours"
    site_cap = int(sub.get("max_alerts_per_day") or 5)
    if site_daily_count >= site_cap or global_daily_count >= global_daily_cap:
        return "dry_run", "suppressed_rate_limit"
    if bool(sub.get("require_approval", True)) or not live_send_enabled:
        return "pending_approval", "pending_approval"
    return "live", "approved"


def process_event_delivery(
    event: dict[str, Any],
    rule: dict[str, Any],
    site: dict[str, Any],
    *,
    dry_run: bool = True,
    prev_cooldown_until: dt.datetime | None = None,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Apply §7.1 delivery policy and persist queued/suppressed row (never calls Telegram API)."""
    cfg = alerts_config()
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    else:
        now_utc = now_utc.astimezone(dt.timezone.utc)
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    sub = repo.get_site_subscription(sid, tid, conn=conn)
    lang = str(sub.get("language") or "en")
    chunks = formatters.format_alert_event_html(event, site, lang=lang)
    preview = chunks[0][:4000] if chunks else ""
    chunks_cnt = max(1, len(chunks))

    if dry_run:
        return {
            "channel": "telegram",
            "delivery_mode": "dry_run",
            "status": "dry_run",
            "rendered_chunks_count": chunks_cnt,
            "rendered_preview": preview,
            "dedupe_bucket": now_utc.strftime("%Y-%m-%d"),
        }

    with repo.cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*) FILTER (WHERE site_id = %s::uuid)::int AS site_cnt,
                   COUNT(*)::int AS global_cnt
              FROM alert_deliveries
             WHERE channel = 'telegram'
               AND status IN ('pending_approval', 'approved', 'sent')
               AND created_at >= date_trunc('day', %s::timestamptz AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            """,
            (sid, now_utc),
        )
        c_row = cur.fetchone() or {}
        mode, status = evaluate_delivery_decision(
            event,
            rule,
            sub,
            prev_cooldown_until=prev_cooldown_until,
            site_daily_count=int(c_row.get("site_cnt") or 0),
            global_daily_count=int(c_row.get("global_cnt") or 0),
            now_utc=now_utc,
            live_send_enabled=bool(cfg["telegram_live_send_enabled"]),
            global_daily_cap=int(cfg["telegram_global_daily_cap"]),
        )
        inserted = _insert_delivery(
            cur,
            event_id=str(event["event_id"]),
            tenant_id=tid,
            site_id=sid,
            channel="telegram",
            delivery_mode=mode,
            status=status,
            target_chat_id=sub.get("telegram_chat_id"),
            dedupe_bucket=now_utc.strftime("%Y-%m-%d"),
            rendered_chunks_count=chunks_cnt,
            rendered_preview=preview,
        )
    if inserted:
        return inserted
    return {
        "channel": "telegram",
        "delivery_mode": mode,
        "status": "suppressed_cooldown",
        "dedupe_bucket": now_utc.strftime("%Y-%m-%d"),
        "rendered_chunks_count": chunks_cnt,
        "rendered_preview": preview,
    }


def list_site_deliveries(
    site_id: str,
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    clauses = ["site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [str(site_id), str(tenant_id)]
    if status:
        if status not in ALLOWED_DELIVERY_STATUSES:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    where_sql = " AND ".join(clauses)
    eff_lim = max(1, min(200, int(limit)))
    eff_off = max(0, int(offset))
    with repo.cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM alert_deliveries WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT delivery_id::text AS delivery_id,
                   event_id::text AS event_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   channel, delivery_mode, status, target_chat_id,
                   dedupe_bucket, rendered_chunks_count, rendered_preview,
                   approved_by::text AS approved_by, approved_at,
                   error_code, created_at, sent_at
              FROM alert_deliveries
             WHERE {where_sql}
             ORDER BY created_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_lim, eff_off]),
        )
        items = [_serialize_delivery(dict(r)) for r in (cur.fetchall() or [])]
    return {"site_id": str(site_id), "total": total, "limit": eff_lim, "offset": eff_off, "items": items}


def get_delivery(
    delivery_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    did = repo.clean_uuid(delivery_id)
    if not did:
        return None
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            SELECT delivery_id::text AS delivery_id,
                   event_id::text AS event_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   channel, delivery_mode, status, target_chat_id,
                   dedupe_bucket, rendered_chunks_count, rendered_preview,
                   approved_by::text AS approved_by, approved_at,
                   error_code, created_at, sent_at
              FROM alert_deliveries
             WHERE delivery_id = %s::uuid
               AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
             LIMIT 1
            """,
            (did, tenant_id, tenant_id),
        )
        row = cur.fetchone()
        return _serialize_delivery(dict(row)) if row else None


def approve_delivery(
    delivery_id: str,
    *,
    tenant_id: str | None = None,
    actor_user_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    existing = get_delivery(delivery_id, tenant_id=tenant_id, conn=conn)
    if not existing:
        return None
    if not alerts_config()["telegram_live_send_enabled"]:
        raise DeliveryStateError("ALERT_TELEGRAM_LIVE_SEND_ENABLED is false; live approval is disabled")
    if existing["status"] != "pending_approval":
        raise DeliveryStateError(f"Cannot approve delivery in status '{existing['status']}'")
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_deliveries
               SET status = 'approved',
                   delivery_mode = 'live',
                   approved_by = %s::uuid,
                   approved_at = NOW()
             WHERE delivery_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status = 'pending_approval'
            RETURNING delivery_id::text AS delivery_id,
                      event_id::text AS event_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      channel, delivery_mode, status, target_chat_id,
                      dedupe_bucket, rendered_chunks_count, rendered_preview,
                      approved_by::text AS approved_by, approved_at,
                      error_code, created_at, sent_at
            """,
            (repo.clean_uuid(actor_user_id), existing["delivery_id"], existing["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise DeliveryStateError("Delivery state changed concurrently")
        return _serialize_delivery(dict(row))


def list_approved_deliveries(
    *,
    tenant_id: str | None = None,
    limit: int = 20,
    conn: Any = None,
) -> dict[str, Any]:
    eff_lim = max(1, min(100, int(limit)))
    clauses = ["channel = 'telegram'", "status = 'approved'"]
    params: list[Any] = []
    if tenant_id:
        clauses.append("tenant_id = %s::uuid")
        params.append(str(tenant_id))
    where_sql = " AND ".join(clauses)
    with repo.cursor(conn) as cur:
        cur.execute(
            f"""
            SELECT delivery_id::text AS delivery_id,
                   event_id::text AS event_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   channel, delivery_mode, status, target_chat_id,
                   dedupe_bucket, rendered_chunks_count, rendered_preview,
                   approved_by::text AS approved_by, approved_at,
                   error_code, created_at, sent_at
              FROM alert_deliveries
             WHERE {where_sql}
             ORDER BY created_at ASC
             LIMIT %s
            """,
            tuple(params + [eff_lim]),
        )
        items = [_serialize_delivery(dict(r)) for r in (cur.fetchall() or [])]
    return {"total": len(items), "limit": eff_lim, "items": items}


def mark_delivery_sent(
    delivery_id: str,
    *,
    status: str,
    error_code: str | None = None,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    st = str(status or "").strip().lower()
    if st not in ("sent", "failed"):
        raise ValueError("status must be 'sent' or 'failed'")
    existing = get_delivery(delivery_id, tenant_id=tenant_id, conn=conn)
    if not existing:
        return None
    if existing["status"] != "approved":
        raise DeliveryStateError(f"Only 'approved' deliveries may transition to '{st}' (current: '{existing['status']}')")
    clean_err = str(error_code).strip()[:100] if error_code else None
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_deliveries
               SET status = %s,
                   error_code = %s,
                   sent_at = CASE WHEN %s = 'sent' THEN NOW() ELSE sent_at END
             WHERE delivery_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status = 'approved'
            RETURNING delivery_id::text AS delivery_id,
                      event_id::text AS event_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      channel, delivery_mode, status, target_chat_id,
                      dedupe_bucket, rendered_chunks_count, rendered_preview,
                      approved_by::text AS approved_by, approved_at,
                      error_code, created_at, sent_at
            """,
            (st, clean_err, st, existing["delivery_id"], existing["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise DeliveryStateError("Delivery state changed concurrently")
        return _serialize_delivery(dict(row))


__all__ = [
    "DeliveryStateError",
    "approve_delivery",
    "evaluate_delivery_decision",
    "get_delivery",
    "is_quiet_hour",
    "list_approved_deliveries",
    "list_site_deliveries",
    "mark_delivery_sent",
    "process_event_delivery",
]
