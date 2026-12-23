"""Deterministic rule-based alert evaluator & lifecycle transitions (zero LLM calls)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from worker.alerts import ALLOWED_EVENT_STATUSES, ALLOWED_SEVERITIES, DELTA_COMPARATORS, delivery
from worker.reporting import OPS_ALERT_METRICS, TREND_WINDOW_DAYS, aggregator, repo


class ConflictStateError(Exception):
    """Raised on illegal alert event state transitions (HTTP 409)."""


def _serialize_event(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for k in ("first_triggered_at", "last_triggered_at", "cooldown_until", "snoozed_until", "acknowledged_at", "resolved_at", "updated_at"):
        if out.get(k) is not None and hasattr(out[k], "isoformat"):
            out[k] = out[k].isoformat()
    for k in ("observed_value", "baseline_value", "delta_value", "threshold"):
        if out.get(k) is not None:
            out[k] = float(out[k])
    return out


def compute_dedupe_key(site_id: str, rule_id: str, metric_key: str, window_days: int) -> str:
    raw = json.dumps([str(site_id), str(rule_id), str(metric_key), f"w{int(window_days)}"], separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def evaluate_comparator(
    comparator: str,
    observed: float,
    threshold: float,
    baseline: float | None = None,
) -> tuple[bool, float | None]:
    """Evaluate a pure deterministic comparator returning ``(triggered, delta_value)``."""
    comp = str(comparator or "").strip().lower()
    obs = float(observed)
    thr = float(threshold)
    if comp == "gt":
        return obs > thr, None
    if comp in ("gte", "count_gte"):
        return obs >= thr, None
    if comp == "lt":
        return obs < thr, None
    if comp == "lte":
        return obs <= thr, None
    if baseline is None:
        return False, None
    base = float(baseline)
    delta = round(obs - base, 4)
    if comp == "delta_gt":
        return delta > thr, delta
    if comp == "delta_lt":
        return delta < thr, delta
    if base <= 0:
        return False, delta
    if comp == "pct_drop_gt":
        return (((base - obs) / base) * 100.0) > thr, delta
    if comp == "pct_rise_gt":
        return (((obs - base) / base) * 100.0) > thr, delta
    raise ValueError(f"unsupported comparator: {comp}")


def _load_effective_rules(cur: Any, site_id: str, tenant_id: str) -> list[dict[str, Any]]:
    """Load enabled rules for site+tenant; site-scope overrides tenant-scope on matching rule_code."""
    cur.execute(
        """
        SELECT rule_id::text AS rule_id,
               tenant_id::text AS tenant_id,
               site_id::text AS site_id,
               scope, rule_code, name, metric_key, comparator,
               threshold, window_days, severity, cooldown_minutes,
               allow_unverified, enabled, notify_telegram
          FROM alert_rules
         WHERE enabled = TRUE
           AND tenant_id = %s::uuid
           AND ((scope = 'site' AND site_id = %s::uuid) OR scope = 'tenant')
         ORDER BY CASE WHEN scope = 'site' THEN 0 ELSE 1 END, rule_code ASC
        """,
        (str(tenant_id), str(site_id)),
    )
    seen_codes: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in cur.fetchall() or []:
        code = str(r["rule_code"])
        if code in seen_codes:
            continue
        seen_codes.add(code)
        out.append(dict(r))
    return out


def _build_summary(rule: dict[str, Any], observed: float, baseline: float | None, delta: float | None) -> str:
    msg = f"{rule['name']}: {rule['metric_key']} observed={observed:g} ({rule['comparator']} {float(rule['threshold']):g})"
    if baseline is not None and delta is not None:
        msg += f", baseline={baseline:g}, delta={delta:+g}"
    return msg[:500]


def evaluate_site_alerts(
    site_id: str,
    *,
    tenant_id: str | None = None,
    dry_run: bool = True,
    take_snapshot: bool = False,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Deterministically evaluate active site+tenant alert rules at canonical ``days=28``.

    When ``not dry_run and conn is None``, opens ONE dedicated Postgres connection for the
    entire lock + snapshot + report + event + delivery transaction so ``pg_advisory_xact_lock``
    is genuinely held until commit/rollback.
    """
    if not dry_run and conn is None:
        import psycopg2

        owned = psycopg2.connect("")
        try:
            res = _evaluate_site_alerts_inner(
                site_id,
                tenant_id=tenant_id,
                dry_run=False,
                take_snapshot=take_snapshot,
                now=now,
                conn=owned,
            )
            owned.commit()
            return res
        except Exception:
            owned.rollback()
            raise
        finally:
            owned.close()
    return _evaluate_site_alerts_inner(
        site_id,
        tenant_id=tenant_id,
        dry_run=dry_run,
        take_snapshot=take_snapshot,
        now=now,
        conn=conn,
    )


def _evaluate_site_alerts_inner(
    site_id: str,
    *,
    tenant_id: str | None = None,
    dry_run: bool = True,
    take_snapshot: bool = False,
    now: dt.datetime | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    site = repo.load_site_meta(site_id, tenant_id=tenant_id, conn=conn)
    if not site:
        raise LookupError("Unknown or inactive site")
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    else:
        now_utc = now_utc.astimezone(dt.timezone.utc)

    snapshot_info: dict[str, Any] | None = None
    snapshot_skipped: str | None = None
    if not dry_run:
        with repo.cursor(conn) as lock_cur:
            lock_cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (sid,))
        if take_snapshot:
            snapshot_info = aggregator.create_site_snapshot(
                sid, tenant_id=tid, snapshot_kind="daily", days=TREND_WINDOW_DAYS, report_date=now_utc.date(), conn=conn
            )
    elif take_snapshot:
        snapshot_skipped = "dry_run"

    report = aggregator.build_site_report(sid, tenant_id=tid, days=TREND_WINDOW_DAYS, now=now_utc, conn=conn)
    if not report:
        raise LookupError("Unknown or inactive site")

    with repo.cursor(conn) as cur:
        rules = _load_effective_rules(cur, sid, tid)

    decisions: list[dict[str, Any]] = []
    triggered_count = 0
    resolved_count = 0
    skipped_unverified = 0

    for rule in rules:
        mk = str(rule["metric_key"])
        comp = str(rule["comparator"])
        thr = float(rule["threshold"])
        win = int(rule["window_days"])
        dedupe_key = compute_dedupe_key(sid, rule["rule_id"], mk, win)

        obs, src_key, rel = aggregator.extract_metric_observation(report, mk)
        is_ops = mk in OPS_ALERT_METRICS
        if obs is None or (not is_ops and rel == "unverified" and not bool(rule.get("allow_unverified"))):
            skipped_unverified += 1
            decisions.append({
                "rule_id": rule["rule_id"],
                "rule_code": rule["rule_code"],
                "metric_key": mk,
                "action": "skipped_unverified",
                "data_reliability": rel,
            })
            continue

        baseline_val: float | None = None
        if comp in DELTA_COMPARATORS:
            td = aggregator.compute_trend_delta(sid, tid, mk, window_days=win, as_of_date=now_utc.date(), conn=conn)
            if td.get("trend_status") != "ok" or td.get("baseline_value") is None:
                skipped_unverified += 1
                decisions.append({
                    "rule_id": rule["rule_id"],
                    "rule_code": rule["rule_code"],
                    "metric_key": mk,
                    "action": "skipped_insufficient_history",
                    "data_reliability": rel,
                })
                continue
            baseline_val = float(td["baseline_value"])

        triggered, delta_val = evaluate_comparator(comp, float(obs), thr, baseline=baseline_val)
        summary = _build_summary(rule, float(obs), baseline_val, delta_val)
        evidence = {
            "report_version": report["report_version"],
            "rule_code": rule["rule_code"],
            "comparator": comp,
            "window_days": win,
            "source_key": src_key,
            "reliability_label": rel,
        }

        if dry_run:
            preview = delivery.process_event_delivery(
                {
                    "event_id": None,
                    "severity": rule["severity"],
                    "metric_key": mk,
                    "data_reliability": rel,
                    "observed_value": float(obs),
                    "threshold": thr,
                    "summary": summary,
                },
                rule,
                site,
                dry_run=True,
                now=now_utc,
                conn=conn,
            ) if triggered else None
            if triggered:
                triggered_count += 1
            decisions.append({
                "rule_id": rule["rule_id"],
                "rule_code": rule["rule_code"],
                "metric_key": mk,
                "action": "would_trigger" if triggered else "ok_no_trigger",
                "observed_value": float(obs),
                "baseline_value": baseline_val,
                "delta_value": delta_val,
                "threshold": thr,
                "data_reliability": rel,
                "delivery_preview": preview,
            })
            continue

        # Live transactional state transition (§6.3)
        with repo.cursor(conn) as cur:
            cur.execute(
                """
                SELECT event_id::text AS event_id, status, cooldown_until, snoozed_until, occurrences
                  FROM alert_events
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                   AND dedupe_key = %s
                   AND status IN ('open', 'acknowledged', 'snoozed')
                 LIMIT 1
                """,
                (sid, tid, dedupe_key),
            )
            active = cur.fetchone()

            if not triggered:
                if active:
                    cur.execute(
                        """
                        UPDATE alert_events
                           SET status = 'resolved',
                               resolved_at = NOW(),
                               resolution_note = 'auto_recovered',
                               snoozed_until = NULL,
                               updated_at = NOW()
                         WHERE event_id = %s::uuid
                           AND tenant_id = %s::uuid
                        RETURNING event_id::text AS event_id
                        """,
                        (active["event_id"], tid),
                    )
                    resolved_count += 1
                    decisions.append({
                        "rule_id": rule["rule_id"],
                        "rule_code": rule["rule_code"],
                        "event_id": active["event_id"],
                        "action": "auto_resolved",
                    })
                else:
                    decisions.append({
                        "rule_id": rule["rule_id"],
                        "rule_code": rule["rule_code"],
                        "action": "ok_no_trigger",
                    })
                continue

            cooldown_min = int(rule.get("cooldown_minutes") or 1440)
            new_cooldown = now_utc + dt.timedelta(minutes=cooldown_min)
            prev_status = str(active["status"]) if active else None
            prev_cd = active["cooldown_until"] if active else None
            prev_snooze = active["snoozed_until"] if active else None
            snooze_expired = False
            if prev_status == "snoozed" and prev_snooze is not None:
                ps = prev_snooze if prev_snooze.tzinfo is not None else prev_snooze.replace(tzinfo=dt.timezone.utc)
                snooze_expired = now_utc >= ps

            should_notify = (active is None) or snooze_expired or (prev_status == "open")
            if prev_status == "acknowledged" or (prev_status == "snoozed" and not snooze_expired):
                should_notify = False

            cur.execute(
                """
                INSERT INTO alert_events (
                    tenant_id, site_id, rule_id, dedupe_key, metric_key, source_key,
                    data_reliability, severity, status, observed_value, baseline_value,
                    delta_value, threshold, window_days, summary, evidence_json,
                    first_triggered_at, last_triggered_at, occurrences, cooldown_until, updated_at
                ) VALUES (
                    %s::uuid, %s::uuid, %s::uuid, %s, %s, %s,
                    %s, %s, 'open', %s, %s,
                    %s, %s, %s, %s, %s::jsonb,
                    %s, %s, 1, %s, %s
                )
                ON CONFLICT (site_id, dedupe_key) WHERE status IN ('open', 'acknowledged', 'snoozed') DO UPDATE SET
                    observed_value = EXCLUDED.observed_value,
                    baseline_value = EXCLUDED.baseline_value,
                    delta_value = EXCLUDED.delta_value,
                    severity = EXCLUDED.severity,
                    summary = EXCLUDED.summary,
                    evidence_json = EXCLUDED.evidence_json,
                    last_triggered_at = EXCLUDED.last_triggered_at,
                    occurrences = alert_events.occurrences + 1,
                    status = CASE
                        WHEN alert_events.status = 'snoozed' AND alert_events.snoozed_until IS NOT NULL AND alert_events.snoozed_until <= %s
                        THEN 'open'
                        ELSE alert_events.status
                    END,
                    snoozed_until = CASE
                        WHEN alert_events.status = 'snoozed' AND alert_events.snoozed_until IS NOT NULL AND alert_events.snoozed_until <= %s
                        THEN NULL
                        ELSE alert_events.snoozed_until
                    END,
                    cooldown_until = CASE
                        WHEN alert_events.cooldown_until IS NULL OR alert_events.cooldown_until <= %s
                        THEN EXCLUDED.cooldown_until
                        ELSE alert_events.cooldown_until
                    END,
                    updated_at = %s
                RETURNING event_id::text AS event_id,
                          tenant_id::text AS tenant_id,
                          site_id::text AS site_id,
                          rule_id::text AS rule_id,
                          dedupe_key, metric_key, source_key, data_reliability,
                          severity, status, observed_value, baseline_value, delta_value,
                          threshold, window_days, summary, evidence_json,
                          first_triggered_at, last_triggered_at, occurrences,
                          cooldown_until, snoozed_until, acknowledged_at,
                          acknowledged_by::text AS acknowledged_by,
                          resolved_at, resolution_note, updated_at
                """,
                (
                    tid,
                    sid,
                    rule["rule_id"],
                    dedupe_key,
                    mk,
                    src_key,
                    rel,
                    rule["severity"],
                    float(obs),
                    baseline_val,
                    delta_val,
                    thr,
                    win,
                    summary,
                    json.dumps(evidence, ensure_ascii=False),
                    now_utc,
                    now_utc,
                    new_cooldown,
                    now_utc,
                    now_utc,
                    now_utc,
                    now_utc,
                    now_utc,
                ),
            )
            ev_row = _serialize_event(dict(cur.fetchone()))

        triggered_count += 1
        deliv = None
        if should_notify:
            deliv = delivery.process_event_delivery(
                ev_row,
                rule,
                site,
                dry_run=False,
                prev_cooldown_until=None if snooze_expired else prev_cd,
                now=now_utc,
                conn=conn,
            )
        decisions.append({
            "rule_id": rule["rule_id"],
            "rule_code": rule["rule_code"],
            "event_id": ev_row["event_id"],
            "status": ev_row["status"],
            "occurrences": ev_row["occurrences"],
            "action": "triggered" if active is None else ("reopened_snooze_expired" if snooze_expired else "updated_active"),
            "delivery": deliv,
        })

    return {
        "site_id": sid,
        "dry_run": bool(dry_run),
        "window_days": TREND_WINDOW_DAYS,
        "rules_evaluated": len(rules),
        "triggered_count": triggered_count,
        "resolved_count": resolved_count,
        "skipped_unverified_count": skipped_unverified,
        "snapshot_skipped": snapshot_skipped,
        "snapshot": snapshot_info,
        "decisions": decisions,
    }


def list_site_alerts(
    site_id: str,
    tenant_id: str,
    *,
    status: str | None = None,
    severity: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    clauses = ["site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [str(site_id), str(tenant_id)]
    if status:
        if status not in ALLOWED_EVENT_STATUSES:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    if severity:
        if severity not in ALLOWED_SEVERITIES:
            raise ValueError(f"invalid severity: {severity}")
        clauses.append("severity = %s")
        params.append(severity)
    where_sql = " AND ".join(clauses)
    eff_lim = max(1, min(200, int(limit)))
    eff_off = max(0, int(offset))

    with repo.cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM alert_events WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT event_id::text AS event_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   rule_id::text AS rule_id,
                   dedupe_key, metric_key, source_key, data_reliability,
                   severity, status, observed_value, baseline_value, delta_value,
                   threshold, window_days, summary, evidence_json,
                   first_triggered_at, last_triggered_at, occurrences,
                   cooldown_until, snoozed_until, acknowledged_at,
                   acknowledged_by::text AS acknowledged_by,
                   resolved_at, resolution_note, updated_at
              FROM alert_events
             WHERE {where_sql}
             ORDER BY last_triggered_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_lim, eff_off]),
        )
        items = [_serialize_event(dict(r)) for r in (cur.fetchall() or [])]
    return {"site_id": str(site_id), "total": total, "limit": eff_lim, "offset": eff_off, "items": items}


def get_alert_event(event_id: str, *, tenant_id: str | None = None, conn: Any = None) -> dict[str, Any] | None:
    eid = repo.clean_uuid(event_id)
    if not eid:
        return None
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            SELECT event_id::text AS event_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   rule_id::text AS rule_id,
                   dedupe_key, metric_key, source_key, data_reliability,
                   severity, status, observed_value, baseline_value, delta_value,
                   threshold, window_days, summary, evidence_json,
                   first_triggered_at, last_triggered_at, occurrences,
                   cooldown_until, snoozed_until, acknowledged_at,
                   acknowledged_by::text AS acknowledged_by,
                   resolved_at, resolution_note, updated_at
              FROM alert_events
             WHERE event_id = %s::uuid
               AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
             LIMIT 1
            """,
            (eid, tenant_id, tenant_id),
        )
        row = cur.fetchone()
        return _serialize_event(dict(row)) if row else None


def ack_alert_event(
    event_id: str,
    *,
    tenant_id: str | None = None,
    actor_user_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    ev = get_alert_event(event_id, tenant_id=tenant_id, conn=conn)
    if not ev:
        return None
    if ev["status"] == "resolved":
        raise ConflictStateError("Cannot acknowledge a resolved alert event")
    if ev["status"] == "acknowledged":
        return ev
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_events
               SET status = 'acknowledged',
                   acknowledged_at = NOW(),
                   acknowledged_by = %s::uuid,
                   snoozed_until = NULL,
                   updated_at = NOW()
             WHERE event_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status IN ('open', 'snoozed')
            RETURNING event_id::text AS event_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      rule_id::text AS rule_id,
                      dedupe_key, metric_key, source_key, data_reliability,
                      severity, status, observed_value, baseline_value, delta_value,
                      threshold, window_days, summary, evidence_json,
                      first_triggered_at, last_triggered_at, occurrences,
                      cooldown_until, snoozed_until, acknowledged_at,
                      acknowledged_by::text AS acknowledged_by,
                      resolved_at, resolution_note, updated_at
            """,
            (repo.clean_uuid(actor_user_id), ev["event_id"], ev["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise ConflictStateError("Alert event state changed concurrently")
        return _serialize_event(dict(row))


def snooze_alert_event(
    event_id: str,
    *,
    minutes: int,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    mins = int(minutes)
    if not (15 <= mins <= 10080):
        raise ValueError("minutes must be 15..10080")
    ev = get_alert_event(event_id, tenant_id=tenant_id, conn=conn)
    if not ev:
        return None
    if ev["status"] == "resolved":
        raise ConflictStateError("Cannot snooze a resolved alert event")
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_events
               SET status = 'snoozed',
                   snoozed_until = NOW() + make_interval(mins => %s),
                   updated_at = NOW()
             WHERE event_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status IN ('open', 'acknowledged', 'snoozed')
            RETURNING event_id::text AS event_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      rule_id::text AS rule_id,
                      dedupe_key, metric_key, source_key, data_reliability,
                      severity, status, observed_value, baseline_value, delta_value,
                      threshold, window_days, summary, evidence_json,
                      first_triggered_at, last_triggered_at, occurrences,
                      cooldown_until, snoozed_until, acknowledged_at,
                      acknowledged_by::text AS acknowledged_by,
                      resolved_at, resolution_note, updated_at
            """,
            (mins, ev["event_id"], ev["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise ConflictStateError("Alert event state changed concurrently")
        return _serialize_event(dict(row))


def resolve_alert_event(
    event_id: str,
    *,
    note: str | None = None,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    ev = get_alert_event(event_id, tenant_id=tenant_id, conn=conn)
    if not ev:
        return None
    if ev["status"] == "resolved":
        raise ConflictStateError("Alert event is already resolved")
    clean_note = str(note).strip()[:300] if note else None
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_events
               SET status = 'resolved',
                   resolved_at = NOW(),
                   resolution_note = %s,
                   snoozed_until = NULL,
                   updated_at = NOW()
             WHERE event_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status IN ('open', 'acknowledged', 'snoozed')
            RETURNING event_id::text AS event_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      rule_id::text AS rule_id,
                      dedupe_key, metric_key, source_key, data_reliability,
                      severity, status, observed_value, baseline_value, delta_value,
                      threshold, window_days, summary, evidence_json,
                      first_triggered_at, last_triggered_at, occurrences,
                      cooldown_until, snoozed_until, acknowledged_at,
                      acknowledged_by::text AS acknowledged_by,
                      resolved_at, resolution_note, updated_at
            """,
            (clean_note, ev["event_id"], ev["tenant_id"]),
        )
        row = cur.fetchone()
        if not row:
            raise ConflictStateError("Alert event state changed concurrently")
        return _serialize_event(dict(row))


__all__ = [
    "ConflictStateError",
    "ack_alert_event",
    "compute_dedupe_key",
    "evaluate_comparator",
    "evaluate_site_alerts",
    "get_alert_event",
    "list_site_alerts",
    "resolve_alert_event",
    "snooze_alert_event",
]
