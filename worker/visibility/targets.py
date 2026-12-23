"""Tracked visibility query seeding & branded classification (Phase B #3)."""
from __future__ import annotations

import re
from typing import Any

from worker import provenance
from worker.backlinks.parser import extract_apex_domain
from worker.urls import strip_invisible
from worker.visibility import (
    ALLOWED_TARGET_SOURCES,
    compute_query_hash,
    normalize_country,
    normalize_query,
    visibility_config,
)

SOURCE_CAPS = {
    "gsc": 30,
    "content_calendar": 20,
    "site_brain": 15,
    "manual": 25,
    "competitor_discovery": 25,
}
SOURCE_PRIORITY = {
    "manual": 90,
    "gsc": 80,
    "content_calendar": 70,
    "competitor_discovery": 60,
    "site_brain": 50,
}


def _infer_locale(query_text: str, market_json: dict[str, Any] | None = None, explicit_locale: str | None = None) -> str:
    if explicit_locale and str(explicit_locale).strip():
        return str(explicit_locale).strip().lower()[:16]
    mj = market_json if isinstance(market_json, dict) else {}
    if mj.get("language"):
        return str(mj["language"]).strip().lower()[:16]
    if any("\u0600" <= ch <= "\u06FF" for ch in (query_text or "")):
        return "ar"
    return "en"


def classify_query_type(
    query_norm: str,
    *,
    domain: str,
    market_json: dict[str, Any] | None = None,
) -> str:
    """Zero-hardcoding branded vs non_branded check from site apex stem and market_json."""
    qn = normalize_query(query_norm, max_len=300)
    if not qn:
        return "non_branded"
    tokens: set[str] = set()
    apex = extract_apex_domain(domain or "")
    if apex:
        stem = normalize_query(apex.split(".", 1)[0], max_len=100)
        if len(stem) >= 3:
            tokens.add(stem)
    mj = market_json if isinstance(market_json, dict) else {}
    for raw_alias in (mj.get("aliases") or []):
        tok = normalize_query(str(raw_alias or ""), max_len=100)
        if len(tok) >= 3:
            tokens.add(tok)
    if mj.get("brand_name"):
        tok = normalize_query(str(mj.get("brand_name") or ""), max_len=100)
        if len(tok) >= 3:
            tokens.add(tok)
    for tok in tokens:
        if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", qn):
            return "branded"
    return "non_branded"


def seed_visibility_targets(
    site_id: str,
    site: dict[str, Any],
    *,
    sources: list[str] | None = None,
    extra_queries: list[str] | None = None,
    locale: str | None = None,
    country: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Seeds up to ``VISIBILITY_MAX_TARGETS_PER_SITE`` active tracked queries per site."""
    cfg = visibility_config()
    sid = str(site_id)
    tid = str(site["tenant_id"])
    domain = str(site.get("domain") or "")
    mj = site.get("market_json") if isinstance(site.get("market_json"), dict) else {}
    req_sources = [str(s).strip().lower() for s in (sources or ["gsc", "content_calendar", "site_brain"])]
    invalid = [s for s in req_sources if s not in ALLOWED_TARGET_SOURCES]
    if invalid:
        raise ValueError(f"Invalid target sources: {invalid}")
    eff_country = normalize_country(country if country else mj.get("country"))

    candidates: list[tuple[str, str, int]] = []  # (query_text, query_source, priority)
    with provenance._cursor(conn) as cur:
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM visibility_targets WHERE site_id = %s::uuid AND tenant_id = %s::uuid AND is_active = TRUE",
            (sid, tid),
        )
        active_count = int((cur.fetchone() or {}).get("cnt") or 0)

        if "gsc" in req_sources:
            cur.execute(
                """
                SELECT MIN(query_text) AS query_text, SUM(impressions) AS imp
                  FROM gsc_query_positions
                 WHERE site_id = %s::uuid AND tenant_id = %s::uuid
                   AND dimension_grain = 'full'
                   AND metric_date >= CURRENT_DATE - 28
                 GROUP BY LOWER(TRIM(query_text))
                 ORDER BY imp DESC
                 LIMIT %s
                """,
                (sid, tid, SOURCE_CAPS["gsc"]),
            )
            for r in cur.fetchall():
                q = strip_invisible(str(r.get("query_text") or "")).strip()[:300]
                if len(q) >= 2:
                    candidates.append((q, "gsc", SOURCE_PRIORITY["gsc"]))

        if "content_calendar" in req_sources:
            cur.execute(
                """
                SELECT DISTINCT TRIM(target_keyword) AS kw
                  FROM content_calendar
                 WHERE site_id = %s::uuid
                   AND target_keyword IS NOT NULL
                   AND TRIM(target_keyword) <> ''
                 LIMIT %s
                """,
                (sid, SOURCE_CAPS["content_calendar"]),
            )
            for r in cur.fetchall():
                q = strip_invisible(str(r.get("kw") or "")).strip()[:300]
                if len(q) >= 2:
                    candidates.append((q, "content_calendar", SOURCE_PRIORITY["content_calendar"]))

        if "site_brain" in req_sources:
            cur.execute(
                """
                SELECT title
                  FROM site_brain_items
                 WHERE site_id = %s::uuid
                   AND COALESCE(slug, '') <> 'llms.txt'
                   AND title IS NOT NULL
                   AND TRIM(title) <> ''
                 ORDER BY last_synced_at DESC NULLS LAST
                 LIMIT %s
                """,
                (sid, SOURCE_CAPS["site_brain"]),
            )
            for r in cur.fetchall():
                q = strip_invisible(str(r.get("title") or "")).strip()[:120]
                if len(q) >= 6 and len(q.split()) >= 3:
                    candidates.append((q, "site_brain", SOURCE_PRIORITY["site_brain"]))

    if extra_queries:
        extra_src = "competitor_discovery" if "competitor_discovery" in req_sources else "manual"
        for raw_q in extra_queries[: SOURCE_CAPS["manual"]]:
            q = strip_invisible(str(raw_q or "")).strip()[:200]
            if len(q) >= 2:
                candidates.append((q, extra_src, SOURCE_PRIORITY[extra_src]))

    cap_total = cfg["max_targets_per_site"]
    inserted = 0
    updated = 0
    skipped_cap = 0
    by_source: dict[str, int] = {}

    with provenance._cursor(conn) as cur:
        for q_text, q_source, prio in candidates:
            q_norm = normalize_query(q_text, max_len=300)
            if not q_norm:
                continue
            q_locale = _infer_locale(q_text, mj, explicit_locale=locale)
            q_hash = compute_query_hash(q_norm, q_locale, eff_country, "web")
            q_type = classify_query_type(q_norm, domain=domain, market_json=mj)

            cur.execute(
                "SELECT is_active FROM visibility_targets WHERE site_id = %s::uuid AND tenant_id = %s::uuid AND query_hash = %s",
                (sid, tid, q_hash),
            )
            existing_row = cur.fetchone()
            already_active = bool(existing_row and existing_row.get("is_active"))
            if not already_active and active_count >= cap_total:
                skipped_cap += 1
                continue

            cur.execute(
                """
                INSERT INTO visibility_targets (
                    tenant_id, site_id, query_text, query_norm, query_hash,
                    query_source, query_type, locale, country, search_type,
                    priority, is_active, created_at, updated_at
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s,
                    %s, %s, %s, %s, 'web',
                    %s, TRUE, NOW(), NOW()
                )
                ON CONFLICT (site_id, query_hash) DO UPDATE SET
                    priority = GREATEST(visibility_targets.priority, EXCLUDED.priority),
                    query_type = EXCLUDED.query_type,
                    is_active = TRUE,
                    updated_at = NOW()
                RETURNING (xmax = 0) AS is_new
                """,
                (tid, sid, q_text[:300], q_norm, q_hash, q_source, q_type, q_locale, eff_country, prio),
            )
            row = cur.fetchone()
            if row and row.get("is_new"):
                inserted += 1
                active_count += 1
                by_source[q_source] = by_source.get(q_source, 0) + 1
            else:
                if not already_active:
                    active_count += 1
                updated += 1

    return {
        "site_id": sid,
        "inserted": inserted,
        "updated": updated,
        "skipped_cap": skipped_cap,
        "active_targets": active_count,
        "max_targets_per_site": cap_total,
        "by_source": by_source,
    }


__all__ = ["SOURCE_CAPS", "classify_query_type", "seed_visibility_targets"]
