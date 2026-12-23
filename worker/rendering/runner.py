"""Bounded parallel Crawl4AI render batch runner with UPDATE-only Site Brain persistence."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from worker import crawl4ai_client, provenance, store
from worker.rendering import RenderingQuotaError, rendering_config
from worker.rendering.queue import (
    enqueue_url,
    lease_render_batch,
    mark_render_result,
    requeue_unfetched_renders,
)
from worker.telemetry.clarity import detect_clarity_in_html, record_clarity_check
from worker.urls import canonical_url, same_site_host

log = logging.getLogger("worker.rendering.runner")

_STATIC_EXT_RE = re.compile(
    r"\.(?:jpg|jpeg|png|webp|gif|svg|ico|css|js|pdf|zip|xml|woff2?)(?:$|[?#])",
    re.I,
)
_UTILITY_PATH_PREFIXES = (
    "/login",
    "/signin",
    "/signup",
    "/register",
    "/logout",
    "/cart",
    "/checkout",
    "/account",
    "/wp-admin",
    "/admin",
)


def extract_rendered_metadata(html: str) -> dict[str, Any]:
    """Extract rendered title, meta description, JSON-LD blocks, and visible body text."""
    raw = str(html or "")
    if not raw:
        return {"title": "", "meta_description": "", "json_ld": None, "body_text": ""}
    title = ""
    meta_desc = ""
    json_ld_blocks: list[Any] = []
    try:
        soup = BeautifulSoup(raw, "html.parser")
        if soup.title and soup.title.string:
            title = " ".join(soup.title.string.split())[:300]
        meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if meta and meta.get("content"):
            meta_desc = " ".join(str(meta.get("content")).split())[:500]
        for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
            txt = (script.string or script.get_text() or "").strip()
            if not txt:
                continue
            try:
                json_ld_blocks.append(json.loads(txt))
            except Exception:
                continue
        for tag in soup(["script", "style", "noscript", "svg", "template"]):
            tag.decompose()
        body_text = " ".join(soup.get_text(" ", strip=True).split())
    except Exception:
        body_text = crawl4ai_client.html_to_text(raw)
    json_ld: Any = None
    if len(json_ld_blocks) == 1:
        json_ld = json_ld_blocks[0]
    elif len(json_ld_blocks) > 1:
        json_ld = json_ld_blocks
    return {
        "title": title,
        "meta_description": meta_desc,
        "json_ld": json_ld,
        "body_text": body_text,
    }


def discover_internal_links(
    html: str,
    base_url: str,
    *,
    canonical_host: str,
    max_links: int = 50,
) -> list[str]:
    """Extract same-site HTTP(S) SPA routes from rendered HTML, stripping query & fragment."""
    raw = str(html or "")
    if not raw or max_links <= 0:
        return []
    found: list[str] = []
    seen: set[str] = set()
    try:
        soup = BeautifulSoup(raw, "html.parser")
        anchors = soup.find_all("a", href=True)
    except Exception:
        return []

    for a in anchors:
        href = str(a.get("href") or "").strip()
        if not href:
            continue
        low = href.lower()
        if low.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        joined = urljoin(base_url, href)
        parsed = urlparse(joined)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        path = parsed.path or "/"
        if _STATIC_EXT_RE.search(path):
            continue
        path_low = path.lower()
        if any(path_low == p or path_low.startswith(p + "/") for p in _UTILITY_PATH_PREFIXES):
            continue
        if not same_site_host(joined, canonical_host):
            continue
        # Strip query & fragment explicitly (canonical_url preserves parsed.query).
        norm = canonical_url(urlunparse((parsed.scheme, parsed.netloc, path, "", "", "")))
        p2 = urlparse(norm)
        clean = urlunparse((p2.scheme, p2.netloc, p2.path or "/", "", "", ""))
        if not clean or len(clean) > 1024 or clean in seen:
            continue
        seen.add(clean)
        found.append(clean)
        if len(found) >= max_links:
            break
    return found


def _load_clarity_config(site_id: str, tenant_id: str, conn: Any = None) -> str | None:
    """Return active ``clarity_project_id`` if Clarity is enabled for this site, else ``None``."""
    try:
        import psycopg2
        from psycopg2.extras import RealDictCursor

        def _query(c: Any) -> str | None:
            with c.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT clarity_enabled, clarity_project_id
                      FROM site_telemetry_config
                     WHERE site_id = %s::uuid AND tenant_id = %s::uuid
                    """,
                    (site_id, tenant_id),
                )
                row = cur.fetchone()
                if row and row.get("clarity_enabled") and row.get("clarity_project_id"):
                    return str(row["clarity_project_id"])
                return None

        if conn is not None:
            return _query(conn)
        opened = psycopg2.connect("")
        try:
            return _query(opened)
        finally:
            opened.close()
    except Exception:
        return None


def run_render_batch(
    site_id: str,
    site: dict[str, Any],
    *,
    limit: int = 10,
    scroll_lazy: bool = True,
    render_fn: Any = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Lease and execute a bounded parallel batch of Crawl4AI renders.

    - Preserves raw ``site_brain_items`` fields (calls UPDATE-only ``store.save_rendered_fields``).
    - Reserves ``crawl4ai_render`` quota atomically before each call (fail-closed on DB error).
    - Stops immediately on ``captcha``/``rate_limited``/``blocked``, requeuing unvisited rows
      without burning ``attempts``.
    """
    cfg = rendering_config()
    sid = str(site_id)
    tid = str(site.get("tenant_id") or "")
    canonical_host = str(site.get("domain") or site.get("canonical_host") or "").strip().lower()
    if not tid or not canonical_host:
        raise ValueError("site tenant_id and domain are required")

    eff_limit = max(1, min(int(cfg["batch_limit"]), 25, int(limit)))
    leased = lease_render_batch(sid, tid, eff_limit, conn=conn)
    if not leased:
        return {
            "site_id": sid,
            "source_key": "crawl4ai_render",
            "reliability": "proxy",
            "leased": 0,
            "rendered_ok": 0,
            "updated_site_brain": 0,
            "discovered_links": 0,
            "blocked": 0,
            "failed_or_requeued": 0,
            "requeued_unfetched": 0,
            "truncated": False,
            "results": [],
        }

    fn = render_fn or crawl4ai_client.render_url_with_status
    deadline = time.monotonic() + float(cfg["run_budget_sec"])
    max_workers = max(1, min(2, int(cfg["max_concurrency"])))
    host_delay = float(cfg["host_delay_sec"])
    max_depth = int(cfg["max_depth"])
    max_disc_run = int(cfg["max_discovered_per_run"])
    clarity_pid = _load_clarity_config(sid, tid, conn=conn)

    # Check host pacing across parallel workers without holding DB connections.
    host_lock = threading.Lock()
    last_host_ts: dict[str, float] = {}
    abort_event = threading.Event()

    def _do_one(item: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        if abort_event.is_set():
            return item, None, {"status": "unfetched", "error_code": "aborted"}
        remaining = deadline - time.monotonic()
        if remaining < 3.0:
            return item, None, {"status": "unfetched", "error_code": "budget_exhausted"}
        host = str(item.get("host") or "")
        with host_lock:
            prev = last_host_ts.get(host, 0.0)
            wait = host_delay - (time.monotonic() - prev)
            if wait > 0 and (deadline - time.monotonic()) > (wait + 3.0):
                time.sleep(wait)
            last_host_ts[host] = time.monotonic()
        remaining = deadline - time.monotonic()
        if remaining < 3.0:
            return item, None, {"status": "unfetched", "error_code": "budget_exhausted"}
        req_timeout = min(15.0, max(3.0, remaining))
        try:
            rendered, meta = fn(
                item["url"],
                timeout=req_timeout,
                allowed_host=canonical_host,
                max_attempts=1,
                scroll_lazy=bool(scroll_lazy),
            )
            return item, rendered, meta if isinstance(meta, dict) else {"status": "error"}
        except Exception as exc:
            return item, None, {"status": "error", "error_code": type(exc).__name__}

    # Reserve quota and execute in chunks of at most max_workers (<= 2) so a block/budget
    # hit stops immediately without burning quota or attempts on unvisited leased rows.
    truncated = False
    unfetched_ids: list[str] = []
    raw_outcomes: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]] = []
    first_quota_checked = False

    for chunk_start in range(0, len(leased), max_workers):
        if abort_event.is_set() or (time.monotonic() + 3.0 > deadline):
            unfetched_ids.extend(r["render_id"] for r in leased[chunk_start:])
            truncated = True
            break
        chunk = leased[chunk_start : chunk_start + max_workers]
        approved_chunk: list[dict[str, Any]] = []
        denied_break = False
        for c_idx, item in enumerate(chunk):
            if time.monotonic() + 3.0 > deadline:
                unfetched_ids.extend(r["render_id"] for r in chunk[c_idx:])
                unfetched_ids.extend(r["render_id"] for r in leased[chunk_start + len(chunk) :])
                truncated = True
                denied_break = True
                break
            q = provenance.reserve_quota_slot(
                "crawl4ai_render",
                tenant_id=tid,
                site_id=sid,
                global_daily_limit=int(cfg["global_daily_cap"]),
                site_daily_limit=int(cfg["site_daily_cap"]),
                conn=conn,
            )
            if not q.get("allowed"):
                if not first_quota_checked:
                    requeue_unfetched_renders([r["render_id"] for r in leased], tenant_id=tid, conn=conn)
                    reason = str(q.get("reason") or "quota_exceeded")
                    http_status = 429 if reason == "quota_exceeded" else 503
                    raise RenderingQuotaError(
                        http_status=http_status,
                        reason=reason,
                        source_key="crawl4ai_render",
                        backoff_until=q.get("backoff_until"),
                    )
                unfetched_ids.extend(r["render_id"] for r in chunk[c_idx:])
                unfetched_ids.extend(r["render_id"] for r in leased[chunk_start + len(chunk) :])
                truncated = True
                denied_break = True
                break
            first_quota_checked = True
            approved_chunk.append(item)

        if approved_chunk:
            if len(approved_chunk) == 1:
                outcome = _do_one(approved_chunk[0])
                raw_outcomes.append(outcome)
                if outcome[2].get("status") in ("captcha", "rate_limited", "blocked"):
                    abort_event.set()
            else:
                with ThreadPoolExecutor(max_workers=len(approved_chunk)) as pool:
                    futs = [pool.submit(_do_one, item) for item in approved_chunk]
                    for fut in as_completed(futs):
                        outcome = fut.result()
                        raw_outcomes.append(outcome)
                        if outcome[2].get("status") in ("captcha", "rate_limited", "blocked"):
                            abort_event.set()

        if denied_break:
            break

    rendered_ok = 0
    updated_sb = 0
    discovered_total = 0
    blocked_cnt = 0
    failed_cnt = 0
    results_out: list[dict[str, Any]] = []
    clarity_seen: bool | None = None

    for item, rendered, meta in raw_outcomes:
        rid = item["render_id"]
        url = item["url"]
        st = str(meta.get("status") or "error")
        if st == "unfetched":
            unfetched_ids.append(rid)
            truncated = True
            continue

        http_status = meta.get("http_status")
        err_code = meta.get("error_code")
        latency_ms = meta.get("latency_ms")
        reliability = "proxy" if (st == "ok" and rendered) else "unverified"

        fetch_id = provenance.record_fetch(
            source_key="crawl4ai_render",
            status=st if st in ("ok", "blocked", "captcha", "rate_limited", "timeout", "error", "unverified") else "error",
            reliability_label=reliability,
            tenant_id=tid,
            site_id=sid,
            target_key=url,
            http_status=http_status,
            latency_ms=latency_ms,
            error_code=err_code,
            conn=conn,
        )
        provenance.record_quota_outcome(
            "crawl4ai_render",
            tenant_id=tid,
            site_id=sid,
            status=st if st in ("ok", "blocked", "captcha", "rate_limited", "timeout", "error", "unverified") else "error",
            error_code=err_code,
            conn=conn,
        )

        if st == "ok" and rendered:
            html = str(rendered.get("html") or "")
            parsed_meta = extract_rendered_metadata(html)
            body_text = str(rendered.get("text") or parsed_meta["body_text"] or "")
            did_update = False
            try:
                if conn is not None:
                    with conn.cursor() as sp_cur:
                        sp_cur.execute("SAVEPOINT sp_save_rendered")
                did_update = bool(
                    store.save_rendered_fields(
                        sid,
                        url,
                        rendered_body_text=body_text,
                        rendered_title=parsed_meta["title"],
                        rendered_meta_description=parsed_meta["meta_description"],
                        rendered_json_ld=parsed_meta["json_ld"],
                        conn=conn,
                    )
                )
                if conn is not None:
                    with conn.cursor() as sp_cur:
                        sp_cur.execute("RELEASE SAVEPOINT sp_save_rendered")
            except Exception as exc:
                if conn is not None:
                    try:
                        with conn.cursor() as sp_cur:
                            sp_cur.execute("ROLLBACK TO SAVEPOINT sp_save_rendered")
                            sp_cur.execute("RELEASE SAVEPOINT sp_save_rendered")
                    except Exception:
                        pass
                log.warning("save_rendered_fields failed: %s", type(exc).__name__)

            if clarity_pid and clarity_seen is not True:
                if detect_clarity_in_html(html, clarity_pid):
                    clarity_seen = True
                elif clarity_seen is None:
                    clarity_seen = False

            disc_count = 0
            remaining_disc = max(0, max_disc_run - discovered_total)
            if int(item.get("depth") or 0) < max_depth and remaining_disc > 0:
                links = discover_internal_links(
                    html,
                    str(rendered.get("final_url") or url),
                    canonical_host=canonical_host,
                    max_links=remaining_disc,
                )
                for link in links:
                    if enqueue_url(
                        sid,
                        tid,
                        link,
                        canonical_host=canonical_host,
                        source_kind="rendered_link_discovery",
                        depth=int(item.get("depth") or 0) + 1,
                        priority=40,
                        conn=conn,
                    ):
                        disc_count += 1
                discovered_total += disc_count

            mark_render_result(
                rid,
                tid,
                "ok",
                http_status=http_status,
                rendered_text_chars=len(body_text),
                rendered_title=parsed_meta["title"],
                discovered_links_count=disc_count,
                updated_site_brain=did_update,
                error_code=err_code,
                fetch_id=fetch_id,
                conn=conn,
            )
            rendered_ok += 1
            if did_update:
                updated_sb += 1
            results_out.append({
                "render_id": rid,
                "url": url,
                "status": "done",
                "http_status": http_status,
                "rendered_text_chars": len(body_text),
                "updated_site_brain": did_update,
                "discovered_links": disc_count,
            })
        elif st in ("blocked", "captcha", "rate_limited"):
            mark_render_result(
                rid,
                tid,
                st,
                http_status=http_status,
                error_code=err_code or st,
                fetch_id=fetch_id,
                conn=conn,
            )
            gap_code = "crawl4ai_rate_limited" if st == "rate_limited" else "crawl4ai_blocked"
            provenance.upsert_data_gap(
                source_key="crawl4ai_render",
                gap_code=gap_code,
                message=f"Crawl4AI render {st} ({err_code or st}) for {canonical_host}",
                severity="warning",
                tenant_id=tid,
                site_id=sid,
                conn=conn,
            )
            blocked_cnt += 1
            results_out.append({"render_id": rid, "url": url, "status": "blocked", "error_code": err_code or st})
        else:
            mark_render_result(
                rid,
                tid,
                st,
                http_status=http_status,
                error_code=err_code or st,
                fetch_id=fetch_id,
                conn=conn,
            )
            failed_cnt += 1
            results_out.append({"render_id": rid, "url": url, "status": st, "error_code": err_code or st})

    if unfetched_ids:
        requeue_unfetched_renders(unfetched_ids, tenant_id=tid, conn=conn)

    if clarity_pid and clarity_seen is not None:
        try:
            if conn is not None:
                with conn.cursor() as sp_cur:
                    sp_cur.execute("SAVEPOINT sp_clarity_check")
            record_clarity_check(sid, tid, installed=clarity_seen, conn=conn)
            if conn is not None:
                with conn.cursor() as sp_cur:
                    sp_cur.execute("RELEASE SAVEPOINT sp_clarity_check")
        except Exception as exc:
            if conn is not None:
                try:
                    with conn.cursor() as sp_cur:
                        sp_cur.execute("ROLLBACK TO SAVEPOINT sp_clarity_check")
                        sp_cur.execute("RELEASE SAVEPOINT sp_clarity_check")
                except Exception:
                    pass
            log.warning("record_clarity_check skipped: %s", type(exc).__name__)

    return {
        "site_id": sid,
        "source_key": "crawl4ai_render",
        "reliability": "proxy",
        "caveat": "Proxy rendered view; does NOT change what non-JS AI crawlers see in raw HTML.",
        "leased": len(leased),
        "rendered_ok": rendered_ok,
        "updated_site_brain": updated_sb,
        "discovered_links": discovered_total,
        "blocked": blocked_cnt,
        "failed_or_requeued": failed_cnt,
        "requeued_unfetched": len(unfetched_ids),
        "truncated": truncated,
        "results": results_out,
    }


__all__ = [
    "discover_internal_links",
    "extract_rendered_metadata",
    "run_render_batch",
]
