"""Deterministic alert rule validation, CRUD, and opt-in default template seeding."""
from __future__ import annotations

import math
import re
from typing import Any

import psycopg2

from worker.alerts import (
    ALLOWED_COMPARATORS,
    ALLOWED_SCOPES,
    ALLOWED_SEVERITIES,
    DEFAULT_RULE_TEMPLATES,
    DELTA_COMPARATORS,
    OPS_ALLOWED_COMPARATORS,
)
from worker.reporting import ALL_ALERT_METRICS, OPS_ALERT_METRICS, repo

_RULE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


class DuplicateRuleError(Exception):
    """Raised when rule_code already exists for the target site/tenant scope (HTTP 409)."""


def _serialize_rule(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    if out.get("created_at") is not None and hasattr(out["created_at"], "isoformat"):
        out["created_at"] = out["created_at"].isoformat()
    if out.get("updated_at") is not None and hasattr(out["updated_at"], "isoformat"):
        out["updated_at"] = out["updated_at"].isoformat()
    out["threshold"] = float(out["threshold"])
    return out


def validate_rule_spec(
    *,
    metric_key: str,
    comparator: str,
    threshold: float,
    window_days: int,
    severity: str,
    cooldown_minutes: int,
    allow_unverified: bool,
    rule_code: str | None = None,
    name: str | None = None,
    scope: str | None = None,
    site_id: str | None = None,
) -> dict[str, Any]:
    mk = str(metric_key or "").strip()
    if mk not in ALL_ALERT_METRICS:
        raise ValueError(f"unsupported metric_key: {mk}")
    comp = str(comparator or "").strip().lower()
    if comp not in ALLOWED_COMPARATORS:
        raise ValueError(f"unsupported comparator: {comp}")
    thr = float(threshold)
    if not math.isfinite(thr):
        raise ValueError("threshold must be a finite number")
    win = int(window_days)
    if not (1 <= win <= 90):
        raise ValueError("window_days must be 1..90")
    sev = str(severity or "warning").strip().lower()
    if sev not in ALLOWED_SEVERITIES:
        raise ValueError(f"invalid severity: {sev}")
    cd = int(cooldown_minutes)
    if not (15 <= cd <= 43200):
        raise ValueError("cooldown_minutes must be 15..43200")
    allow_u = bool(allow_unverified)
    if allow_u and mk not in OPS_ALERT_METRICS:
        raise ValueError("allow_unverified=true is only permitted for operational alert metrics")
    if mk in OPS_ALERT_METRICS and comp in DELTA_COMPARATORS:
        raise ValueError(f"comparator {comp} is not supported for operational metric {mk}")
    if mk in OPS_ALERT_METRICS and comp not in OPS_ALLOWED_COMPARATORS:
        raise ValueError(f"unsupported comparator {comp} for operational metric {mk}")

    out: dict[str, Any] = {
        "metric_key": mk,
        "comparator": comp,
        "threshold": thr,
        "window_days": win,
        "severity": sev,
        "cooldown_minutes": cd,
        "allow_unverified": allow_u,
    }
    if rule_code is not None:
        rc = str(rule_code).strip().lower()
        if not _RULE_CODE_RE.match(rc):
            raise ValueError("rule_code must match ^[a-z0-9][a-z0-9_-]{1,63}$")
        out["rule_code"] = rc
    if name is not None:
        nm = str(name).strip()
        if not (1 <= len(nm) <= 120):
            raise ValueError("name must be 1..120 characters")
        out["name"] = nm
    if scope is not None:
        sc = str(scope).strip().lower()
        if sc not in ALLOWED_SCOPES:
            raise ValueError(f"invalid scope: {sc}")
        if sc == "site" and not site_id:
            raise ValueError("site_id is required when scope='site'")
        if sc == "tenant" and site_id:
            raise ValueError("site_id must be null when scope='tenant'")
        out["scope"] = sc
    return out


def list_alert_rules(
    *,
    tenant_id: str | None = None,
    site_id: str | None = None,
    enabled: bool | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    if not tenant_id and not site_id:
        raise ValueError("At least one of site_id or tenant_id is required")
    clauses: list[str] = []
    params: list[Any] = []
    if tenant_id:
        clauses.append("tenant_id = %s::uuid")
        params.append(str(tenant_id))
    if site_id:
        clauses.append("(site_id = %s::uuid OR scope = 'tenant')")
        params.append(str(site_id))
    if enabled is not None:
        clauses.append("enabled = %s")
        params.append(bool(enabled))
    where_sql = " AND ".join(clauses)
    eff_lim = max(1, min(200, int(limit)))
    eff_off = max(0, int(offset))

    with repo.cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM alert_rules WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT rule_id::text AS rule_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   scope, rule_code, name, metric_key, comparator,
                   threshold, window_days, severity, cooldown_minutes,
                   allow_unverified, enabled, notify_telegram,
                   created_at, updated_at
              FROM alert_rules
             WHERE {where_sql}
             ORDER BY scope ASC, rule_code ASC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_lim, eff_off]),
        )
        items = [_serialize_rule(dict(r)) for r in (cur.fetchall() or [])]
    return {"total": total, "limit": eff_lim, "offset": eff_off, "items": items}


def get_alert_rule(
    rule_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    rid = repo.clean_uuid(rule_id)
    if not rid:
        return None
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            SELECT rule_id::text AS rule_id,
                   tenant_id::text AS tenant_id,
                   site_id::text AS site_id,
                   scope, rule_code, name, metric_key, comparator,
                   threshold, window_days, severity, cooldown_minutes,
                   allow_unverified, enabled, notify_telegram,
                   created_at, updated_at
              FROM alert_rules
             WHERE rule_id = %s::uuid
               AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
             LIMIT 1
            """,
            (rid, tenant_id, tenant_id),
        )
        row = cur.fetchone()
        return _serialize_rule(dict(row)) if row else None


def create_alert_rule(
    *,
    tenant_id: str,
    scope: str,
    site_id: str | None,
    rule_code: str,
    name: str,
    metric_key: str,
    comparator: str,
    threshold: float,
    window_days: int = 7,
    severity: str = "warning",
    cooldown_minutes: int = 1440,
    allow_unverified: bool = False,
    enabled: bool = True,
    notify_telegram: bool = False,
    conn: Any = None,
) -> dict[str, Any]:
    v = validate_rule_spec(
        metric_key=metric_key,
        comparator=comparator,
        threshold=threshold,
        window_days=window_days,
        severity=severity,
        cooldown_minutes=cooldown_minutes,
        allow_unverified=allow_unverified,
        rule_code=rule_code,
        name=name,
        scope=scope,
        site_id=site_id,
    )
    try:
        with repo.cursor(conn) as cur:
            if conn is not None:
                cur.execute("SAVEPOINT sp_create_alert_rule")
            cur.execute(
                """
                INSERT INTO alert_rules (
                    tenant_id, site_id, scope, rule_code, name, metric_key,
                    comparator, threshold, window_days, severity, cooldown_minutes,
                    allow_unverified, enabled, notify_telegram
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s
                )
                RETURNING rule_id::text AS rule_id,
                          tenant_id::text AS tenant_id,
                          site_id::text AS site_id,
                          scope, rule_code, name, metric_key, comparator,
                          threshold, window_days, severity, cooldown_minutes,
                          allow_unverified, enabled, notify_telegram,
                          created_at, updated_at
                """,
                (
                    str(tenant_id),
                    str(site_id) if site_id else None,
                    v["scope"],
                    v["rule_code"],
                    v["name"],
                    v["metric_key"],
                    v["comparator"],
                    v["threshold"],
                    v["window_days"],
                    v["severity"],
                    v["cooldown_minutes"],
                    v["allow_unverified"],
                    bool(enabled),
                    bool(notify_telegram),
                ),
            )
            row = cur.fetchone()
            if conn is not None:
                cur.execute("RELEASE SAVEPOINT sp_create_alert_rule")
            return _serialize_rule(dict(row))
    except psycopg2.IntegrityError as exc:
        if conn is not None:
            try:
                with repo.cursor(conn) as sp_cur:
                    sp_cur.execute("ROLLBACK TO SAVEPOINT sp_create_alert_rule")
                    sp_cur.execute("RELEASE SAVEPOINT sp_create_alert_rule")
            except Exception:
                pass
        pgcode = getattr(exc, "pgcode", None)
        if pgcode == "23505":
            raise DuplicateRuleError(f"Rule code '{v['rule_code']}' already exists in this scope") from exc
        if pgcode == "23503":
            raise ValueError("Referenced tenant or site does not exist") from exc
        raise
    except Exception:
        if conn is not None:
            try:
                with repo.cursor(conn) as sp_cur:
                    sp_cur.execute("ROLLBACK TO SAVEPOINT sp_create_alert_rule")
                    sp_cur.execute("RELEASE SAVEPOINT sp_create_alert_rule")
            except Exception:
                pass
        raise


def update_alert_rule(
    rule_id: str,
    *,
    tenant_id: str | None = None,
    name: str | None = None,
    comparator: str | None = None,
    threshold: float | None = None,
    window_days: int | None = None,
    severity: str | None = None,
    cooldown_minutes: int | None = None,
    allow_unverified: bool | None = None,
    enabled: bool | None = None,
    notify_telegram: bool | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    existing = get_alert_rule(rule_id, tenant_id=tenant_id, conn=conn)
    if not existing:
        return None
    v = validate_rule_spec(
        metric_key=existing["metric_key"],
        comparator=comparator if comparator is not None else existing["comparator"],
        threshold=threshold if threshold is not None else existing["threshold"],
        window_days=window_days if window_days is not None else existing["window_days"],
        severity=severity if severity is not None else existing["severity"],
        cooldown_minutes=cooldown_minutes if cooldown_minutes is not None else existing["cooldown_minutes"],
        allow_unverified=allow_unverified if allow_unverified is not None else existing["allow_unverified"],
        name=name if name is not None else existing["name"],
    )
    eff_enabled = bool(enabled) if enabled is not None else bool(existing["enabled"])
    eff_notify = bool(notify_telegram) if notify_telegram is not None else bool(existing["notify_telegram"])

    with repo.cursor(conn) as cur:
        cur.execute(
            """
            UPDATE alert_rules
               SET name = %s,
                   comparator = %s,
                   threshold = %s,
                   window_days = %s,
                   severity = %s,
                   cooldown_minutes = %s,
                   allow_unverified = %s,
                   enabled = %s,
                   notify_telegram = %s,
                   updated_at = NOW()
             WHERE rule_id = %s::uuid
               AND tenant_id = %s::uuid
            RETURNING rule_id::text AS rule_id,
                      tenant_id::text AS tenant_id,
                      site_id::text AS site_id,
                      scope, rule_code, name, metric_key, comparator,
                      threshold, window_days, severity, cooldown_minutes,
                      allow_unverified, enabled, notify_telegram,
                      created_at, updated_at
            """,
            (
                v["name"],
                v["comparator"],
                v["threshold"],
                v["window_days"],
                v["severity"],
                v["cooldown_minutes"],
                v["allow_unverified"],
                eff_enabled,
                eff_notify,
                str(existing["rule_id"]),
                str(existing["tenant_id"]),
            ),
        )
        row = cur.fetchone()
        return _serialize_rule(dict(row)) if row else None


def delete_alert_rule(
    rule_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> bool:
    rid = repo.clean_uuid(rule_id)
    if not rid:
        return False
    with repo.cursor(conn) as cur:
        cur.execute(
            """
            DELETE FROM alert_rules
             WHERE rule_id = %s::uuid
               AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
            """,
            (rid, tenant_id, tenant_id),
        )
        return cur.rowcount > 0


def seed_default_rules(
    site_id: str,
    tenant_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Idempotently seed the 8 opt-in site-scoped templates (all notify_telegram=False)."""
    inserted = 0
    skipped = 0
    with repo.cursor(conn) as cur:
        for tpl in DEFAULT_RULE_TEMPLATES:
            cur.execute(
                """
                INSERT INTO alert_rules (
                    tenant_id, site_id, scope, rule_code, name, metric_key,
                    comparator, threshold, window_days, severity, cooldown_minutes,
                    allow_unverified, enabled, notify_telegram
                ) VALUES (
                    %s::uuid, %s::uuid, 'site', %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s
                )
                ON CONFLICT (site_id, rule_code) WHERE scope = 'site' DO NOTHING
                """,
                (
                    str(tenant_id),
                    str(site_id),
                    tpl["rule_code"],
                    tpl["name"],
                    tpl["metric_key"],
                    tpl["comparator"],
                    float(tpl["threshold"]),
                    int(tpl["window_days"]),
                    tpl["severity"],
                    int(tpl["cooldown_minutes"]),
                    bool(tpl["allow_unverified"]),
                    bool(tpl["enabled"]),
                    bool(tpl["notify_telegram"]),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
    return {"site_id": str(site_id), "inserted": inserted, "skipped": skipped, "total_templates": len(DEFAULT_RULE_TEMPLATES)}


__all__ = [
    "DuplicateRuleError",
    "create_alert_rule",
    "delete_alert_rule",
    "get_alert_rule",
    "list_alert_rules",
    "seed_default_rules",
    "update_alert_rule",
    "validate_rule_spec",
]
