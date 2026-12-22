"""Live backlink verification with 3-strike WAF/CAPTCHA tolerance and append-only audit trail."""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from worker import provenance
from worker.backlinks import BOT_USER_AGENT, backlink_config
from worker.backlinks.crawler import _check_robots
from worker.backlinks.parser import extract_apex_domain, normalize_backlink_url, parse_links
from worker.crawl4ai_client import is_challenge_page
from worker.safe_http import SafeHTTPError, SafeSession, UnsafeURLError

log = logging.getLogger("worker.backlinks.verifier")


def _check_target_url(target_url: str, session: Any, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    norm = normalize_backlink_url(target_url) or target_url
    if norm in cache:
        return cache[norm]
    res: dict[str, Any] = {
        "http_status": None,
        "redirected": False,
        "redirect_target_url": None,
        "redirect_chain": [],
        "block_outcome": None,
        "broken": False,
    }
    try:
        resp = session.head(target_url, timeout=10.0, follow_redirects=True)
        if resp.status_code in (405, 501):
            resp = session.get(
                target_url,
                headers={"Range": "bytes=0-1023"},
                max_bytes=4096,
                timeout=10.0,
                follow_redirects=True,
            )
        res["http_status"] = resp.status_code
        res["redirect_chain"] = list(resp.history or [])
        if resp.history and 200 <= resp.status_code < 300:
            res["redirected"] = True
            res["redirect_target_url"] = normalize_backlink_url(resp.url) or resp.url
        elif resp.status_code in (404, 410) or resp.status_code >= 500:
            res["broken"] = True
        elif resp.status_code in (401, 403, 429, 451):
            res["block_outcome"] = "blocked"
    except (UnsafeURLError, SafeHTTPError) as exc:
        res["block_outcome"] = "timeout" if "timeout" in str(exc).lower() else "blocked"
    cache[norm] = res
    return res


def _record_verification(
    cur: Any,
    *,
    tenant_id: str,
    target_site_id: str,
    edge_id: str,
    source_http_status: int | None,
    target_http_status: int | None,
    link_present: bool | None,
    outcome: str,
    rel_snapshot: dict[str, Any] | None = None,
    redirect_chain: list[dict[str, Any]] | None = None,
    fetch_id: str | None = None,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> None:
    clean_detail = provenance.sanitize_error_detail(error_detail, max_len=300) if error_detail else None
    cur.execute(
        """
        INSERT INTO link_verifications (
            tenant_id, target_site_id, edge_id, checked_at,
            source_http_status, target_http_status, link_present, outcome,
            rel_snapshot, redirect_chain, fetch_id, error_code, error_detail
        ) VALUES (
            %s::uuid, %s::uuid, %s::uuid, NOW(),
            %s, %s, %s, %s,
            %s::jsonb, %s::jsonb, %s::uuid, %s, %s
        )
        """,
        (
            tenant_id, target_site_id, edge_id,
            source_http_status, target_http_status, link_present, outcome,
            json.dumps(rel_snapshot or {}), json.dumps(redirect_chain or []),
            fetch_id, (error_code[:100] if error_code else None), clean_detail,
        ),
    )


def run_verification(
    site: dict[str, Any],
    *,
    limit: int = 50,
    budget_sec: float | None = None,
    session: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Re-verifies due ``backlink_edges`` using the §6.1 transition table."""
    cfg = backlink_config()
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    target_apex = extract_apex_domain(str(site.get("canonical_host") or site.get("domain") or ""))
    eff_limit = max(1, min(100, int(limit)))
    eff_budget = max(1.0, min(120.0, float(budget_sec if budget_sec is not None else cfg["run_budget_sec"])))
    deadline = time.monotonic() + eff_budget

    stats: dict[str, Any] = {
        "site_id": sid,
        "checked": 0,
        "verified_active": 0,
        "redirected": 0,
        "lost": 0,
        "broken_target": 0,
        "blocked": 0,
        "errors": 0,
        "budget_exhausted": False,
    }

    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT edge_id::text AS edge_id, source_url, source_host, target_url,
                   status, consecutive_block_count
              FROM backlink_edges
             WHERE target_site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND status IN ('active', 'unverified', 'blocked', 'broken_target')
               AND (last_verified_at IS NULL OR last_verified_at < NOW() - INTERVAL '14 days')
             ORDER BY last_verified_at ASC NULLS FIRST
             LIMIT %s
            """,
            (sid, tid, eff_limit),
        )
        edges = [dict(r) for r in cur.fetchall()]

    any_blocked = False
    any_broken = False

    if edges:
        own_session = session is None
        active_session = session or SafeSession(timeout=15.0, headers={"User-Agent": BOT_USER_AGENT}, max_redirects=3)
        target_cache: dict[str, dict[str, Any]] = {}
        host_last_fetch: dict[str, float] = {}

        try:
            for edge in edges:
                if time.monotonic() >= deadline:
                    stats["budget_exhausted"] = True
                    break
                eid = str(edge["edge_id"])
                src_url = str(edge["source_url"])
                src_host = str(edge["source_host"])
                tgt_url = str(edge["target_url"])

                allowed, _delay, robots_block = _check_robots(src_host, src_url, active_session, cfg["host_delay_sec"])
                if robots_block or not allowed:
                    outcome = "captcha" if robots_block == "captcha" else ("error" if robots_block == "error" else "blocked")
                    fetch_id = provenance.record_fetch(
                        source_key="focused_backlink_crawler",
                        status=(robots_block or "blocked"),
                        tenant_id=tid, site_id=sid, target_key=src_url,
                        reliability_label="unverified", error_code=(f"robots_{robots_block}" if robots_block else "robots_disallow"),
                        conn=conn,
                    )
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = CASE WHEN consecutive_block_count + 1 >= 3 THEN 'blocked' ELSE status END,
                                   consecutive_block_count = consecutive_block_count + 1,
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            RETURNING status
                            """,
                            (eid, tid),
                        )
                        if ((cur.fetchone() or {}).get("status")) == "blocked":
                            any_blocked = True
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=None, target_http_status=None, link_present=None,
                            outcome=outcome,
                            fetch_id=fetch_id, error_code=(f"robots_{robots_block}" if robots_block else "robots_disallow"),
                        )
                    stats["errors" if outcome == "error" else "blocked"] += 1
                    stats["checked"] += 1
                    continue

                last_t = host_last_fetch.get(src_host)
                if last_t is not None and _delay > 0:
                    wait = _delay - (time.monotonic() - last_t)
                    if wait > 0:
                        if (time.monotonic() + wait) >= deadline:
                            stats["budget_exhausted"] = True
                            break
                        time.sleep(wait)
                host_last_fetch[src_host] = time.monotonic()

                try:
                    resp = active_session.get(src_url, timeout=15.0, follow_redirects=True)
                except (UnsafeURLError, SafeHTTPError) as exc:
                    is_to = "timeout" in str(exc).lower()
                    outcome = "timeout" if is_to else ("blocked" if isinstance(exc, UnsafeURLError) else "error")
                    fetch_id = provenance.record_fetch(
                        source_key="focused_backlink_crawler", status=outcome,
                        tenant_id=tid, site_id=sid, target_key=src_url,
                        reliability_label="unverified", error_code=type(exc).__name__,
                        error_detail=str(exc), conn=conn,
                    )
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = CASE WHEN consecutive_block_count + 1 >= 3 THEN 'blocked' ELSE status END,
                                   consecutive_block_count = consecutive_block_count + 1,
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            RETURNING status
                            """,
                            (eid, tid),
                        )
                        if ((cur.fetchone() or {}).get("status")) == "blocked":
                            any_blocked = True
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=None, target_http_status=None, link_present=None,
                            outcome=outcome, fetch_id=fetch_id,
                            error_code=type(exc).__name__, error_detail=str(exc),
                        )
                    stats["blocked" if outcome != "error" else "errors"] += 1
                    stats["checked"] += 1
                    continue

                src_status = resp.status_code
                # Source 404/410 -> lost
                if src_status in (404, 410):
                    fetch_id = provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="ok",
                        tenant_id=tid, site_id=sid, target_key=src_url,
                        reliability_label="proxy", http_status=src_status, conn=conn,
                    )
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = 'lost',
                                   http_status = %s,
                                   consecutive_block_count = 0,
                                   lost_at = COALESCE(lost_at, NOW()),
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            """,
                            (src_status, eid, tid),
                        )
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=None,
                            link_present=False, outcome="source_404", fetch_id=fetch_id,
                        )
                    stats["lost"] += 1
                    stats["checked"] += 1
                    continue

                # Source 401/403/429/451/5xx or challenge page -> 3-strike tolerance
                html = resp.text if src_status == 200 else ""
                is_chall = src_status == 200 and is_challenge_page(dict(resp.headers), html)
                if src_status in (401, 403, 429, 451) or src_status >= 500 or is_chall:
                    outcome = "captcha" if is_chall else ("error" if src_status >= 500 else "blocked")
                    fetch_st = "captcha" if is_chall else ("rate_limited" if src_status == 429 else ("error" if src_status >= 500 else "blocked"))
                    fetch_id = provenance.record_fetch(
                        source_key="focused_backlink_crawler", status=fetch_st,
                        tenant_id=tid, site_id=sid, target_key=src_url,
                        reliability_label="unverified", http_status=src_status,
                        error_code=("challenge_page" if is_chall else f"http_{src_status}"), conn=conn,
                    )
                    provenance.record_quota_outcome(
                        "focused_backlink_crawler", status=fetch_st,
                        tenant_id=tid, site_id=sid,
                        error_code=("challenge_page" if is_chall else f"http_{src_status}"), conn=conn,
                    )
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = CASE WHEN consecutive_block_count + 1 >= 3 THEN 'blocked' ELSE status END,
                                   http_status = %s,
                                   consecutive_block_count = consecutive_block_count + 1,
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            RETURNING status
                            """,
                            (src_status, eid, tid),
                        )
                        if ((cur.fetchone() or {}).get("status")) == "blocked":
                            any_blocked = True
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=None,
                            link_present=None, outcome=outcome, fetch_id=fetch_id,
                            error_code=("challenge_page" if is_chall else f"http_{src_status}"),
                        )
                    stats["errors" if outcome == "error" else "blocked"] += 1
                    stats["checked"] += 1
                    continue

                # Source 200: check if backlink to target_url / target_apex is still present
                found = parse_links(html, resp.url, target_apex, content_language=resp.headers.get("content-language"))
                norm_tgt = normalize_backlink_url(tgt_url) or tgt_url
                matched = next((e for e in found if e["target_url"] == norm_tgt), None)
                if matched is None:
                    fetch_id = provenance.record_fetch(
                        source_key="focused_backlink_crawler", status="ok",
                        tenant_id=tid, site_id=sid, target_key=src_url,
                        reliability_label="proxy", http_status=src_status, conn=conn,
                    )
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = 'lost',
                                   http_status = %s,
                                   consecutive_block_count = 0,
                                   lost_at = COALESCE(lost_at, NOW()),
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            """,
                            (src_status, eid, tid),
                        )
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=None,
                            link_present=False, outcome="lost_removed", fetch_id=fetch_id,
                        )
                    stats["lost"] += 1
                    stats["checked"] += 1
                    continue

                # Link is present -> verify target URL via HEAD (with 405/501 Range GET fallback)
                t_check = _check_target_url(tgt_url, active_session, target_cache)
                rel_snap = {
                    "nofollow": matched["rel_nofollow"],
                    "sponsored": matched["rel_sponsored"],
                    "ugc": matched["rel_ugc"],
                    "link_type": matched["link_type"],
                }
                fetch_id = provenance.record_fetch(
                    source_key="focused_backlink_crawler", status="ok",
                    tenant_id=tid, site_id=sid, target_key=src_url,
                    reliability_label="proxy", http_status=src_status, conn=conn,
                )

                if t_check["block_outcome"]:
                    # Target WAF/timeout does NOT increment source consecutive_block_count or change status.
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET target_http_status = %s,
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            """,
                            (t_check["http_status"], eid, tid),
                        )
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=t_check["http_status"],
                            link_present=True, outcome=t_check["block_outcome"],
                            rel_snapshot=rel_snap, fetch_id=fetch_id,
                        )
                    stats["checked"] += 1
                    continue

                if t_check["broken"]:
                    any_broken = True
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = 'broken_target',
                                   http_status = %s,
                                   target_http_status = %s,
                                   consecutive_block_count = 0,
                                   lost_at = NULL,
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            """,
                            (src_status, t_check["http_status"], eid, tid),
                        )
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=t_check["http_status"],
                            link_present=True, outcome="target_broken",
                            rel_snapshot=rel_snap, redirect_chain=t_check["redirect_chain"], fetch_id=fetch_id,
                        )
                    stats["broken_target"] += 1
                    stats["checked"] += 1
                    continue

                if t_check["redirected"]:
                    with provenance._cursor(conn) as cur:
                        cur.execute(
                            """
                            UPDATE backlink_edges
                               SET status = 'active',
                                   link_type = 'redirect',
                                   anchor_text = %s,
                                   rel_nofollow = %s,
                                   rel_sponsored = %s,
                                   rel_ugc = %s,
                                   http_status = %s,
                                   target_http_status = %s,
                                   redirect_target_url = %s,
                                   consecutive_block_count = 0,
                                   lost_at = NULL,
                                   last_seen_at = NOW(),
                                   last_verified_at = NOW()
                             WHERE edge_id = %s::uuid
                               AND tenant_id = %s::uuid
                            """,
                            (
                                matched["anchor_text"], matched["rel_nofollow"],
                                matched["rel_sponsored"], matched["rel_ugc"],
                                src_status, t_check["http_status"],
                                t_check["redirect_target_url"], eid, tid,
                            ),
                        )
                        _record_verification(
                            cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                            source_http_status=src_status, target_http_status=t_check["http_status"],
                            link_present=True, outcome="redirected",
                            rel_snapshot=rel_snap, redirect_chain=t_check["redirect_chain"], fetch_id=fetch_id,
                        )
                    stats["redirected"] += 1
                    stats["checked"] += 1
                    continue

                with provenance._cursor(conn) as cur:
                    cur.execute(
                        """
                        UPDATE backlink_edges
                           SET status = 'active',
                               link_type = %s,
                               anchor_text = %s,
                               rel_nofollow = %s,
                               rel_sponsored = %s,
                               rel_ugc = %s,
                               http_status = %s,
                               target_http_status = %s,
                               redirect_target_url = NULL,
                               consecutive_block_count = 0,
                               lost_at = NULL,
                               last_seen_at = NOW(),
                               last_verified_at = NOW()
                         WHERE edge_id = %s::uuid
                           AND tenant_id = %s::uuid
                        """,
                        (
                            matched["link_type"], matched["anchor_text"],
                            matched["rel_nofollow"], matched["rel_sponsored"], matched["rel_ugc"],
                            src_status, t_check["http_status"], eid, tid,
                        ),
                    )
                    _record_verification(
                        cur, tenant_id=tid, target_site_id=sid, edge_id=eid,
                        source_http_status=src_status, target_http_status=t_check["http_status"],
                        link_present=True, outcome="verified_active",
                        rel_snapshot=rel_snap, fetch_id=fetch_id,
                    )
                stats["verified_active"] += 1
                stats["checked"] += 1
        finally:
            if own_session:
                active_session.close()

    # Maintain data_gaps accurately
    with provenance._cursor(conn) as cur:
        cur.execute(
            "SELECT COUNT(*) FILTER (WHERE status = 'blocked') AS blocked_cnt, "
            "COUNT(*) FILTER (WHERE status = 'broken_target') AS broken_cnt "
            "FROM backlink_edges "
            "WHERE target_site_id = %s::uuid AND tenant_id = %s::uuid "
            "AND status IN ('blocked', 'broken_target')",
            (sid, tid),
        )
        g_row = cur.fetchone() or {}
        blocked_remaining = int(g_row.get("blocked_cnt") or 0)
        broken_remaining = int(g_row.get("broken_cnt") or 0)

    if any_blocked:
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key="first_party_backlinks",
            gap_code="backlinks_verification_blocked", severity="warning",
            message="One or more backlink source pages hit repeated WAF/CAPTCHA/rate-limit blocks.",
            conn=conn,
        )
    elif blocked_remaining == 0:
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_verification_blocked", conn=conn)

    if any_broken:
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key="first_party_backlinks",
            gap_code="backlinks_broken_targets", severity="warning",
            message="Active backlinks point to broken target URLs (404/410/5xx).",
            conn=conn,
        )
    elif broken_remaining == 0:
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_broken_targets", conn=conn)

    return stats


__all__ = ["run_verification"]
