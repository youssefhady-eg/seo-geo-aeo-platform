"""Vendored axe-core automated accessibility checks (partial WCAG 2.0/2.1 A/AA only)."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import psycopg2
from psycopg2.extras import RealDictCursor

from adapters.shared.extractor_client import _resolve_public
from worker import crawl4ai_client, provenance
from worker.rendering import RenderingQuotaError, compute_url_hash, rendering_config
from worker.urls import same_site_host

log = logging.getLogger("worker.rendering.accessibility")

WCAG_TAGS = ("wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice")
IMPACT_TO_SEVERITY = {
    "critical": "P0",
    "serious": "P1",
    "moderate": "P2",
    "minor": "info",
}
AXE_CAVEAT = (
    "AUTOMATED CHECK ONLY: axe-core covers a subset of WCAG 2.0/2.1 A/AA issues "
    "and does NOT guarantee full accessibility compliance."
)

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
_AXE_CACHE: tuple[str, str] | None = None
_AXE_SCRIPT_TAG_RE = re.compile(
    r'<script[^>]+id=["\']__br_axe_result["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)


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


def load_vendored_axe() -> tuple[str, str]:
    """Load and SHA-256 verify vendored ``worker/assets/axe.min.js`` (zero runtime CDN)."""
    global _AXE_CACHE
    if _AXE_CACHE is not None:
        return _AXE_CACHE
    meta_path = _ASSETS_DIR / "axe.version.json"
    js_path = _ASSETS_DIR / "axe.min.js"
    if not meta_path.is_file() or not js_path.is_file():
        raise RuntimeError("vendored axe-core assets are missing")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    expected_sha = str(meta.get("sha256") or "").strip().lower()
    version = str(meta.get("version") or "").strip()
    raw = js_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest().lower()
    if not expected_sha or actual_sha != expected_sha:
        raise RuntimeError("vendored axe-core SHA-256 verification failed")
    _AXE_CACHE = (raw.decode("utf-8"), version)
    return _AXE_CACHE


def _build_injection_js(axe_source: str) -> str:
    tags_json = json.dumps(list(WCAG_TAGS))
    return (
        f"{axe_source}\n"
        ";(async () => {\n"
        "  try {\n"
        f"    const res = await window.axe.run(document, {{ runOnly: {{ type: 'tag', values: {tags_json} }}, resultTypes: ['violations', 'incomplete'] }});\n"
        "    const compact = {\n"
        "      axe_version: (res.testEngine && res.testEngine.version) || '',\n"
        "      violations: (res.violations || []).slice(0, 50).map(v => ({\n"
        "        id: v.id, impact: v.impact, help: v.help, helpUrl: v.helpUrl, tags: v.tags,\n"
        "        nodes: (v.nodes || []).slice(0, 10).map(n => ({ target: (n.target || []).slice(0, 5), failureSummary: String(n.failureSummary || '').slice(0, 240) }))\n"
        "      })),\n"
        "      incomplete_count: (res.incomplete || []).length\n"
        "    };\n"
        "    let el = document.getElementById('__br_axe_result');\n"
        "    if (!el) { el = document.createElement('script'); el.type = 'application/json'; el.id = '__br_axe_result'; document.body.appendChild(el); }\n"
        "    el.textContent = JSON.stringify(compact);\n"
        "    return compact;\n"
        "  } catch (e) {\n"
        "    return { error: String((e && e.message) || e).slice(0, 200) };\n"
        "  }\n"
        "})();"
    )


def parse_axe_payload(raw_payload: dict[str, Any] | list[Any] | str | None, *, fallback_html: str = "") -> dict[str, Any]:
    """Parse axe-core output (unwrapping ``results[0]`` if present) with severity mapping & caps."""
    data: Any = raw_payload
    if isinstance(data, str):
        s = data.strip()
        if s:
            try:
                data = json.loads(s)
            except Exception:
                data = None
        else:
            data = None

    if isinstance(data, dict) and isinstance(data.get("results"), list) and data["results"]:
        data = data["results"][0]
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = None

    if not isinstance(data, dict) and fallback_html:
        m = _AXE_SCRIPT_TAG_RE.search(fallback_html)
        if m:
            try:
                data = json.loads(m.group(1).strip())
            except Exception:
                data = None

    if not isinstance(data, dict):
        return {
            "ok": False,
            "error_code": "axe_payload_missing",
            "axe_version": "",
            "counts": {"critical": 0, "serious": 0, "moderate": 0, "minor": 0, "incomplete": 0},
            "violations": [],
        }
    if data.get("error"):
        return {
            "ok": False,
            "error_code": "axe_runtime_error",
            "axe_version": "",
            "counts": {"critical": 0, "serious": 0, "moderate": 0, "minor": 0, "incomplete": 0},
            "violations": [],
        }

    raw_inc_cnt = data.get("incomplete_count")
    if raw_inc_cnt is not None:
        try:
            inc_cnt = max(0, int(raw_inc_cnt))
        except (TypeError, ValueError):
            inc_cnt = 0
    else:
        raw_inc_list = data.get("incomplete")
        inc_cnt = len(raw_inc_list) if isinstance(raw_inc_list, list) else 0

    counts = {
        "critical": 0,
        "serious": 0,
        "moderate": 0,
        "minor": 0,
        "incomplete": inc_cnt,
    }
    raw_violations = data.get("violations")
    violations_list = raw_violations[:50] if isinstance(raw_violations, list) else []
    violations_out: list[dict[str, Any]] = []
    for raw_v in violations_list:
        if not isinstance(raw_v, dict):
            continue
        impact = str(raw_v.get("impact") or "minor").strip().lower()
        if impact not in IMPACT_TO_SEVERITY:
            impact = "minor"
        counts[impact] += 1
        raw_nodes = raw_v.get("nodes")
        nodes_list = raw_nodes if isinstance(raw_nodes, list) else []
        nodes_out = []
        for raw_n in nodes_list[:10]:
            if not isinstance(raw_n, dict):
                continue
            raw_targets = raw_n.get("target")
            targets = [str(t)[:160] for t in (raw_targets[:5] if isinstance(raw_targets, list) else [])]
            nodes_out.append({
                "target": targets,
                "failure_summary": str(raw_n.get("failureSummary") or raw_n.get("failure_summary") or "")[:240],
            })
        raw_tags = raw_v.get("tags")
        tags_list = [str(t)[:40] for t in (raw_tags[:12] if isinstance(raw_tags, list) else [])]
        violations_out.append({
            "id": str(raw_v.get("id") or "")[:100],
            "impact": impact,
            "severity": IMPACT_TO_SEVERITY[impact],
            "help": str(raw_v.get("help") or "")[:200],
            "help_url": str(raw_v.get("helpUrl") or raw_v.get("help_url") or "")[:300],
            "tags": tags_list,
            "node_count": len(nodes_list),
            "sample_nodes": nodes_out,
        })

    te = data.get("testEngine")
    te_ver = te.get("version") if isinstance(te, dict) else ""
    return {
        "ok": True,
        "error_code": None,
        "axe_version": str(data.get("axe_version") or te_ver or "")[:32],
        "counts": counts,
        "violations": violations_out,
    }


def run_accessibility_audit(
    site_id: str,
    site: dict[str, Any],
    url: str,
    *,
    render_fn: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Run one single-pass vendored ``axe-core`` audit and persist into ``accessibility_audits``."""
    cfg = rendering_config()
    sid = str(site_id)
    tid = str(site.get("tenant_id") or "")
    canonical_host = str(site.get("domain") or site.get("canonical_host") or "").strip().lower()
    if not tid or not canonical_host:
        raise ValueError("site tenant_id and domain are required")

    target = str(url or "").strip()
    if not target or len(target) > 1024:
        raise ValueError("invalid url")
    if not same_site_host(target, canonical_host):
        raise ValueError("url host does not match site domain")
    _resolve_public(target)

    axe_source, axe_ver = load_vendored_axe()

    q = provenance.reserve_quota_slot(
        "axe_accessibility",
        tenant_id=tid,
        site_id=sid,
        global_daily_limit=int(cfg["axe_global_daily_cap"]),
        site_daily_limit=int(cfg["axe_site_daily_cap"]),
        conn=conn,
    )
    if not q.get("allowed"):
        reason = str(q.get("reason") or "quota_exceeded")
        http_status = 429 if reason == "quota_exceeded" else 503
        raise RenderingQuotaError(
            http_status=http_status,
            reason=reason,
            source_key="axe_accessibility",
            backoff_until=q.get("backoff_until"),
        )

    fn = render_fn or crawl4ai_client.render_url_with_status
    rendered, meta = fn(
        target,
        js_code=_build_injection_js(axe_source),
        timeout=20.0,
        max_attempts=1,
        allowed_host=canonical_host,
    )
    meta = meta if isinstance(meta, dict) else {"status": "error"}
    raw_st = str(meta.get("status") or "error")
    err_code = meta.get("error_code")

    parsed = (
        parse_axe_payload(
            rendered.get("js_execution_result"),
            fallback_html=str(rendered.get("html") or ""),
        )
        if (raw_st == "ok" and rendered)
        else {
            "ok": False,
            "error_code": err_code or raw_st,
            "axe_version": axe_ver,
            "counts": {"critical": 0, "serious": 0, "moderate": 0, "minor": 0, "incomplete": 0},
            "violations": [],
        }
    )

    if raw_st == "ok" and parsed["ok"]:
        eff_status = "ok"
        reliability = "proxy"
    elif raw_st in ("blocked", "captcha", "rate_limited", "timeout"):
        eff_status = raw_st
        reliability = "unverified"
    else:
        eff_status = "unverified" if raw_st == "ok" else "error"
        reliability = "unverified"

    eff_axe_ver = parsed["axe_version"] or axe_ver
    counts = parsed["counts"]
    fetch_id = provenance.record_fetch(
        source_key="axe_accessibility",
        status=eff_status,
        reliability_label=reliability,
        tenant_id=tid,
        site_id=sid,
        target_key=target,
        http_status=meta.get("http_status"),
        latency_ms=meta.get("latency_ms"),
        error_code=parsed.get("error_code") or err_code,
        conn=conn,
    )
    provenance.record_quota_outcome(
        "axe_accessibility",
        tenant_id=tid,
        site_id=sid,
        status=eff_status,
        error_code=parsed.get("error_code") or err_code,
        conn=conn,
    )

    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO accessibility_audits (
                tenant_id, site_id, url, url_hash, status, reliability_label,
                axe_version, wcag_tags, critical_count, serious_count,
                moderate_count, minor_count, incomplete_count, violations_json, fetch_id
            ) VALUES (
                %s::uuid, %s::uuid, %s, %s, %s, %s,
                %s, %s::jsonb, %s, %s,
                %s, %s, %s, %s::jsonb, %s::uuid
            )
            RETURNING audit_id::text, audited_at
            """,
            (
                tid,
                sid,
                target,
                compute_url_hash(target),
                eff_status,
                reliability,
                eff_axe_ver,
                json.dumps(list(WCAG_TAGS)),
                counts["critical"],
                counts["serious"],
                counts["moderate"],
                counts["minor"],
                counts["incomplete"],
                json.dumps(parsed["violations"]),
                fetch_id,
            ),
        )
        inserted = cur.fetchone()

    return {
        "audit_id": inserted["audit_id"] if inserted else None,
        "site_id": sid,
        "url": target,
        "source_key": "axe_accessibility",
        "status": eff_status,
        "reliability": reliability,
        "axe_version": eff_axe_ver,
        "wcag_tags": list(WCAG_TAGS),
        "counts": counts,
        "violations": parsed["violations"],
        "error_code": parsed.get("error_code") or err_code,
        "caveat": AXE_CAVEAT,
        "audited_at": inserted["audited_at"].isoformat() if (inserted and inserted.get("audited_at")) else None,
    }


def get_accessibility_summary(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 30,
    conn: Any = None,
) -> dict[str, Any]:
    """Return latest per-site automated accessibility counts and caveat."""
    eff_days = max(1, min(90, int(days)))
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT COUNT(*)::int AS total_audits,
                   COUNT(*) FILTER (WHERE status = 'ok')::int AS ok_audits,
                   COUNT(*) FILTER (WHERE status <> 'ok')::int AS unverified_audits,
                   COALESCE(SUM(critical_count) FILTER (WHERE status = 'ok'), 0)::int AS critical_total,
                   COALESCE(SUM(serious_count) FILTER (WHERE status = 'ok'), 0)::int AS serious_total,
                   COALESCE(SUM(moderate_count) FILTER (WHERE status = 'ok'), 0)::int AS moderate_total,
                   COALESCE(SUM(minor_count) FILTER (WHERE status = 'ok'), 0)::int AS minor_total,
                   MAX(audited_at) FILTER (WHERE status = 'ok') AS last_ok_at
              FROM accessibility_audits
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND audited_at >= NOW() - make_interval(days => %s)
            """,
            (site_id, tenant_id, eff_days),
        )
        row = cur.fetchone() or {}

    return {
        "site_id": str(site_id),
        "source_key": "axe_accessibility",
        "reliability": "proxy",
        "days": eff_days,
        "total_audits": int(row.get("total_audits") or 0),
        "ok_audits": int(row.get("ok_audits") or 0),
        "unverified_audits": int(row.get("unverified_audits") or 0),
        "critical_total": int(row.get("critical_total") or 0),
        "serious_total": int(row.get("serious_total") or 0),
        "moderate_total": int(row.get("moderate_total") or 0),
        "minor_total": int(row.get("minor_total") or 0),
        "last_ok_at": row["last_ok_at"].isoformat() if row.get("last_ok_at") else None,
        "caveat": AXE_CAVEAT,
    }


def list_accessibility_audits(
    site_id: str,
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    """Return paginated ``accessibility_audits`` scoped to ``site_id`` and ``tenant_id``."""
    eff_limit = max(1, min(100, int(limit)))
    eff_offset = max(0, int(offset))
    clauses = ["site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [site_id, tenant_id]
    if status:
        valid_st = {"ok", "blocked", "captcha", "rate_limited", "timeout", "error", "unverified"}
        if status not in valid_st:
            raise ValueError(f"invalid status: {status}")
        clauses.append("status = %s")
        params.append(status)
    where_sql = " AND ".join(clauses)

    with _cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*)::int AS total FROM accessibility_audits WHERE {where_sql}", tuple(params))
        row = cur.fetchone()
        total = int(row["total"] or 0) if row else 0
        cur.execute(
            f"""
            SELECT audit_id::text, url, status, reliability_label, axe_version,
                   wcag_tags, critical_count, serious_count, moderate_count,
                   minor_count, incomplete_count, violations_json, audited_at
              FROM accessibility_audits
             WHERE {where_sql}
             ORDER BY audited_at DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params + [eff_limit, eff_offset]),
        )
        items = []
        for r in cur.fetchall() or []:
            d = dict(r)
            if d.get("audited_at") is not None:
                d["audited_at"] = d["audited_at"].isoformat()
            items.append(d)

    return {
        "site_id": str(site_id),
        "source_key": "axe_accessibility",
        "caveat": AXE_CAVEAT,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "items": items,
    }


__all__ = [
    "AXE_CAVEAT",
    "IMPACT_TO_SEVERITY",
    "WCAG_TAGS",
    "get_accessibility_summary",
    "list_accessibility_audits",
    "load_vendored_axe",
    "parse_axe_payload",
    "run_accessibility_audit",
]
