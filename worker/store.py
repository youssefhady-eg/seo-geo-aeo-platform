"""Database access for the worker. Connects as the seo_worker role (PG* env vars), the only role that may read site_credentials."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Any, Iterator
import os
import psycopg2
from psycopg2.extras import RealDictCursor, execute_batch

from adapters.base import ContentItem
from worker.crypto import decrypt_credentials, encrypt_credentials
from worker.urls import normalize_domain

COLUMNS = ("external_id", "asset_type", "language", "url", "slug", "title", "meta_title",
           "meta_description", "body_text", "in_stock", "featured_image_url", "featured_image_alt",
           "json_ld", "paired_language_url")

# SQL expression that normalizes sites.domain (strip scheme/www/trailing slash) for exact matching.
NORM_DOMAIN_SQL = ("TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM({col}), "
                   "'^https?://', '', 'i'), '^www\\.', '', 'i')))")


_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def _norm_ar(text: str) -> str:
    """Arabic search normalization mirrored by SQL translate(lower(x), 'أإآةى', 'اااهي')."""
    return str(text or "").translate(_AR_FOLD)


def _prepare_row(row: dict[str, Any]) -> dict[str, Any]:
    """Serializes JSONB columns and derives search_text/search_text_norm for fast AR/EN retrieval."""
    json_ld = row.get("json_ld")
    if isinstance(json_ld, (dict, list)):
        row["json_ld"] = json.dumps(json_ld, ensure_ascii=False)
    parts = [str(row.get(k) or "") for k in ("title", "meta_description", "body_text")]
    row["search_text"] = " ".join(p for p in parts if p).strip().lower()
    row["search_text_norm"] = _norm_ar(row["search_text"])
    return row


@contextmanager
def transaction() -> Iterator[Any]:
    conn = psycopg2.connect("")
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


REQUIRED_RUNTIME_TABLES = ("bot_sessions", "bot_memories", "telegram_outbox", "telegram_inbox", "cro_ux_audits")


def missing_required_tables(tables: tuple[str, ...] = REQUIRED_RUNTIME_TABLES) -> list[str]:
    """Return required runtime tables missing from the current database schema."""
    missing: list[str] = []
    with transaction() as cur:
        for table in tables:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (f"public.{table}",))
            row = cur.fetchone()
            if not row or not row.get("present"):
                missing.append(table)
    return missing


def _vault_key() -> str:
    key = os.environ.get("VAULT_KEY", "")
    if len(key) < 24:
        raise RuntimeError("VAULT_KEY is missing or shorter than 24 characters")
    return key


def load_site(site_id: str) -> dict[str, Any] | None:
    """Returns the site with decrypted credentials using the worker-only VAULT_KEY."""
    key = _vault_key()
    with transaction() as cur:
        cur.execute(
            "SELECT s.tenant_id::text AS tenant_id, s.domain, s.canonical_host, s.market_json, s.platform_adapter, s.niche, s.gsc_property, s.ga4_property_id, "
            "CASE WHEN c.encrypted_payload IS NOT NULL "
            "THEN pgp_sym_decrypt(c.encrypted_payload, %s) END AS credentials "
            "FROM sites s LEFT JOIN site_credentials c USING (site_id) "
            "WHERE s.site_id = %s AND s.is_active",
            (key, site_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    site = dict(row)
    site["credentials"] = decrypt_credentials(site["credentials"]) if site["credentials"] else None
    return site


def save_credentials(
    site_id: str,
    credentials: dict[str, Any],
    has_cms_write: bool = False,
    has_gsc_read: bool = False,
    has_ga4_read: bool = False,
) -> bool:
    """Encrypts and stores credentials for an active site."""
    key = _vault_key()
    payload = encrypt_credentials(credentials)
    with transaction() as cur:
        cur.execute("SELECT 1 FROM sites WHERE site_id = %s AND is_active", (site_id,))
        if cur.fetchone() is None:
            return False
        cur.execute(
            "INSERT INTO site_credentials (site_id, encrypted_payload, has_cms_write, has_gsc_read, has_ga4_read) "
            "VALUES (%s, pgp_sym_encrypt(%s, %s), %s, %s, %s) "
            "ON CONFLICT (site_id) DO UPDATE SET "
            "encrypted_payload = EXCLUDED.encrypted_payload, "
            "has_cms_write = EXCLUDED.has_cms_write, "
            "has_gsc_read = EXCLUDED.has_gsc_read, "
            "has_ga4_read = EXCLUDED.has_ga4_read, "
            "rotated_at = NOW()",
            (site_id, payload, key, has_cms_write, has_gsc_read, has_ga4_read),
        )
    return True


BROKEN_SITEMAP_STATUSES = frozenset({"parse_error", "soft_200_html", "fetch_error"})


def count_synced_items(site_id: str, prefix: str) -> int:
    """Counts existing non-llms synced rows for this adapter prefix (used by the prune guard)."""
    with transaction() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM site_brain_items "
            "WHERE site_id = %s AND starts_with(external_id, %s) "
            "AND COALESCE(slug, '') <> 'llms.txt'",
            (site_id, prefix),
        )
        return int(cur.fetchone()["n"])


def prune_guard(
    existing_count: int,
    new_count: int,
    sitemap_status: str | None = None,
    force_prune: bool = False,
) -> tuple[bool, str | None]:
    """Returns (allow_delete, prune_reason) for /sync stale-row pruning.

    Blocks pruning when force_prune is False AND either the sitemap is broken
    (parse_error / soft_200_html / fetch_error) or a site with >= 10 existing rows would lose
    more than half of its Site Brain items in one crawl (sharp collapse guard).
    """
    if force_prune:
        return True, None
    if sitemap_status in BROKEN_SITEMAP_STATUSES:
        return False, f"sitemap_{sitemap_status}"
    if existing_count >= 10 and new_count < existing_count * 0.5:
        return False, f"sharp_drop:{new_count}/{existing_count}"
    return True, None


def save_items(
    site_id: str,
    prefix: str,
    items: list[ContentItem],
    allow_delete: bool = True,
    content_source: str | None = None,
) -> dict[str, int]:
    """Upserts this adapter's items for one site in a single transaction.

    ``allow_delete=False`` preserves existing rows that are missing from ``items`` (used when a
    crawl had partial failures so a degraded crawl can never wipe the Site Brain).
    Never overwrites ``rendered_*`` or ``rendered_at`` columns.
    """
    eff_source = str(content_source or ("raw_html" if str(prefix).startswith("custom") else "cms_api")).strip()
    if eff_source not in ("raw_html", "raw_and_rendered", "cms_api"):
        eff_source = "raw_html"
    rows = []
    for item in items:
        base_row = item.as_row()
        row = _prepare_row(dict(base_row))
        row["site_id"] = site_id
        row["content_hash"] = hashlib.sha256(
            json.dumps(base_row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        row["content_source"] = eff_source
        rows.append(row)
    cols = ("site_id", *COLUMNS, "content_hash", "search_text", "search_text_norm", "content_source")
    names = ", ".join(cols)
    values = ", ".join(f"%({n})s" for n in cols)
    updates = ", ".join(
        f"{n} = EXCLUDED.{n}" for n in (*COLUMNS, "content_hash", "search_text", "search_text_norm") if n != "url"
    )
    content_source_update = (
        "content_source = CASE "
        "WHEN site_brain_items.rendered_at IS NOT NULL AND EXCLUDED.content_source = 'raw_html' "
        "THEN 'raw_and_rendered' "
        "ELSE EXCLUDED.content_source END"
    )
    removed = 0
    with transaction() as cur:
        # An empty result is treated as suspicious: nothing is deleted.
        if rows:
            if allow_delete:
                cur.execute(
                    "DELETE FROM site_brain_items WHERE site_id = %s AND starts_with(external_id, %s) "
                    "AND NOT (url = ANY(%s))", (site_id, prefix, [r["url"] for r in rows]))
                removed = cur.rowcount
            execute_batch(
                cur,
                f"INSERT INTO site_brain_items ({names}) VALUES ({values}) "
                f"ON CONFLICT (site_id, url) DO UPDATE SET {updates}, {content_source_update}, last_synced_at = NOW()",
                rows,
            )
    return {"synced": len(rows), "removed": removed}


def save_rendered_fields(
    site_id: str,
    url: str,
    *,
    rendered_body_text: str | None = None,
    rendered_title: str | None = None,
    rendered_meta_description: str | None = None,
    rendered_json_ld: Any = None,
    conn: Any = None,
) -> bool:
    """UPDATE-only persistence of JS-rendered DOM evidence on an existing ``site_brain_items`` row.

    Never inserts rows and never touches raw ``body_text``, ``title``, ``meta_title``,
    ``meta_description``, ``json_ld``, ``search_text``, ``search_text_norm``, or ``content_hash``.
    """
    norm_target = normalize_domain(str(url or ""), strip_www=True)
    raw_url = str(url or "").strip()
    if not site_id or not raw_url or not norm_target:
        return False
    # Build normalized host+path key matching the SQL expression below.
    from urllib.parse import urlparse as _urlparse

    parsed = _urlparse(raw_url if "://" in raw_url else f"https://{raw_url}")
    norm_path = (parsed.path or "/").rstrip("/").lower()
    norm_key = f"{norm_target}{norm_path}" if norm_path else norm_target
    body_val = str(rendered_body_text)[:12_000] if rendered_body_text is not None else None
    title_val = str(rendered_title)[:300] if rendered_title is not None else None
    meta_val = str(rendered_meta_description)[:500] if rendered_meta_description is not None else None
    json_ld_val = (
        json.dumps(rendered_json_ld, ensure_ascii=False)
        if isinstance(rendered_json_ld, (dict, list))
        else None
    )
    sql_norm = (
        "TRIM(TRAILING '/' FROM LOWER("
        "REGEXP_REPLACE("
        "REGEXP_REPLACE(REGEXP_REPLACE(TRIM(SPLIT_PART(SPLIT_PART(url, '#', 1), '?', 1)), '^https?://', '', 'i'), '^www\\.', '', 'i'), "
        "':[0-9]+(?=/|$)', ''"
        ")"
        "))"
    )
    sql = (
        f"UPDATE site_brain_items "
        f"SET rendered_body_text = %s, "
        f"    rendered_title = %s, "
        f"    rendered_meta_description = %s, "
        f"    rendered_json_ld = %s::jsonb, "
        f"    rendered_at = NOW(), "
        f"    content_source = CASE WHEN content_source = 'cms_api' THEN 'cms_api' ELSE 'raw_and_rendered' END "
        f"WHERE site_id = %s::uuid AND {sql_norm} = %s"
    )
    params = (body_val, title_val, meta_val, json_ld_val, str(site_id), norm_key)
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.rowcount > 0
    with transaction() as cur:
        cur.execute(sql, params)
        return cur.rowcount > 0


def save_llms_txt(site_id: str, item: ContentItem) -> int:
    """Persists the auto-generated llms.txt as a system_llms_txt row in site_brain_items."""
    row = item.as_row()
    row["site_id"] = site_id
    row["content_hash"] = hashlib.sha256(
        json.dumps(row, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    row = _prepare_row(row)
    names = ", ".join(("site_id", *COLUMNS, "content_hash", "search_text", "search_text_norm"))
    values = ", ".join(f"%({n})s" for n in ("site_id", *COLUMNS, "content_hash", "search_text", "search_text_norm"))
    updates = ", ".join(
        f"{n} = EXCLUDED.{n}" for n in (*COLUMNS, "content_hash", "search_text", "search_text_norm") if n != "url"
    )
    with transaction() as cur:
        cur.execute(
            f"INSERT INTO site_brain_items ({names}) VALUES ({values}) "
            f"ON CONFLICT (site_id, url) DO UPDATE SET {updates}, last_synced_at = NOW()",
            row,
        )
    return len(item.body_text)


APPROVER_ROLES = ["owner", "admin", "editor"]

_AUTHORIZE_SQL = (
    "SELECT u.user_id FROM users u "
    "JOIN user_site_access usa ON usa.user_id = u.user_id "
    "JOIN sites s ON s.site_id = usa.site_id AND s.tenant_id = u.tenant_id "
    "WHERE u.telegram_user_id = %s AND u.is_active AND u.role = ANY(%s) "
    "AND usa.can_approve AND usa.site_id = %s AND s.is_active"
)


def _authorized_user(cur: Any, telegram_user_id: int, site_id: Any) -> str | None:
    """Returns the user_id if this Telegram user may approve/undo for this exact site."""
    cur.execute(_AUTHORIZE_SQL, (telegram_user_id, APPROVER_ROLES, str(site_id)))
    row = cur.fetchone()
    return str(row["user_id"]) if row else None


def claim_for_publish(
    calendar_id: str, telegram_user_id: int, draft_version: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Atomically authorizes the approver and moves awaiting_approval -> publishing.

    Error reasons: not_found, status_invalid:<status>, stale_draft, forbidden, missing_draft.
    The draft_version must match the version the approver saw in Telegram, so a redraft
    after the button was shown cannot be published under the old approval.
    """
    with transaction() as cur:
        cur.execute(
            "SELECT calendar_id, site_id, target_slug, draft_title, draft_meta_title, "
            "draft_meta_description, draft_body_html, draft_json_ld, published_external_id, status, draft_version "
            "FROM content_calendar WHERE calendar_id = %s FOR UPDATE",
            (calendar_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None, "not_found"
        user_id = _authorized_user(cur, telegram_user_id, row["site_id"])
        if user_id is None:
            return None, "forbidden"
        if row["status"] != "awaiting_approval":
            return None, f"status_invalid:{row['status']}"
        if row["draft_version"] != draft_version:
            return None, "stale_draft"
        if not row["draft_title"] or not row["draft_body_html"]:
            return None, "missing_draft"
        cur.execute(
            "UPDATE content_calendar SET status = 'publishing', approved_by_user_id = %s, "
            "approved_at = NOW(), updated_at = NOW() WHERE calendar_id = %s",
            (user_id, calendar_id),
        )
        return dict(row), None


def revert_publish_claim(calendar_id: str) -> None:
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'awaiting_approval', approved_by_user_id = NULL, "
            "approved_at = NULL, updated_at = NOW() WHERE calendar_id = %s AND status = 'publishing'",
            (calendar_id,),
        )


def mark_needs_review(calendar_id: str) -> None:
    """The post may be live but our state is unknown. A human must check before anything retries."""
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'needs_review', updated_at = NOW() "
            "WHERE calendar_id = %s AND status = 'publishing'",
            (calendar_id,),
        )


def reconcile_stale(publishing_minutes: int = 15, drafting_minutes: int = 30) -> dict[str, list[str]]:
    """Flags items stuck in publishing (never auto-retried) and requeues items stuck in drafting."""
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'needs_review', updated_at = NOW() "
            "WHERE status = 'publishing' AND updated_at < NOW() - make_interval(mins => %s) "
            "RETURNING calendar_id", (publishing_minutes,))
        flagged = [str(r["calendar_id"]) for r in cur.fetchall()]
        cur.execute(
            "UPDATE content_calendar SET status = 'queued', updated_at = NOW() "
            "WHERE status = 'drafting' AND updated_at < NOW() - make_interval(mins => %s) "
            "RETURNING calendar_id", (drafting_minutes,))
        requeued = [str(r["calendar_id"]) for r in cur.fetchall()]
    return {"needs_review": flagged, "requeued": requeued}


def save_snapshot(site_id: str, calendar_id: str, snap: dict[str, Any]) -> str:
    with transaction() as cur:
        cur.execute(
            "INSERT INTO pre_edit_snapshot "
            "(site_id, calendar_id, external_id, action_type, url, slug, prior_title, "
            "prior_meta_title, prior_meta_description, prior_body_html) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING snapshot_id",
            (
                site_id, calendar_id, snap.get("external_id"), snap.get("action_type", "update"),
                snap.get("url", ""), (snap.get("slug") or (snap.get("url") or "").rstrip("/").rsplit("/", 1)[-1]), snap.get("prior_title"),
                snap.get("prior_meta_title"), snap.get("prior_meta_description"), snap.get("prior_body_html"),
            ),
        )
        return str(cur.fetchone()["snapshot_id"])


def mark_published(calendar_id: str, external_id: str, published_url: str) -> None:
    """Marks a real live publish. Sets published_at (never used for copy_ready packages)."""
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'published', published_external_id = %s, "
            "published_url = %s, published_at = NOW(), updated_at = NOW() WHERE calendar_id = %s",
            (external_id, published_url, calendar_id),
        )


def mark_copy_ready(calendar_id: str, external_id: str | None, published_url: str | None) -> None:
    """Marks a packaged (copy_ready) item without touching published_at."""
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'copy_ready', published_external_id = %s, "
            "published_url = %s, updated_at = NOW() WHERE calendar_id = %s::uuid",
            (external_id, published_url, calendar_id),
        )


def claim_snapshot_for_rollback(
    snapshot_id: str, telegram_user_id: int
) -> tuple[dict[str, Any] | None, str | None]:
    """Authorizes the user and persistently claims the snapshot (rolled_back_at) in one transaction,
    so two concurrent undo clicks cannot both proceed. Release with release_rollback_claim on failure."""
    with transaction() as cur:
        cur.execute("SELECT * FROM pre_edit_snapshot WHERE snapshot_id = %s FOR UPDATE", (snapshot_id,))
        row = cur.fetchone()
        if row is None:
            return None, "not_found"
        if _authorized_user(cur, telegram_user_id, row["site_id"]) is None:
            return None, "forbidden"
        if row["rolled_back_at"] is not None:
            return None, "already_rolled_back"
        cur.execute("UPDATE pre_edit_snapshot SET rolled_back_at = NOW() WHERE snapshot_id = %s", (snapshot_id,))
        return dict(row), None


def release_rollback_claim(snapshot_id: str) -> None:
    with transaction() as cur:
        cur.execute("UPDATE pre_edit_snapshot SET rolled_back_at = NULL WHERE snapshot_id = %s", (snapshot_id,))


def mark_rolled_back(calendar_id: str | None) -> None:
    if not calendar_id:
        return
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'rolled_back', updated_at = NOW() "
            "WHERE calendar_id = %s AND status = 'published'",
            (calendar_id,),
        )


def set_canonical_host(site_id: str, canonical_host: str) -> bool:
    """Persists the canonical host discovered by a live probe when it differs from the stored one."""
    host = (canonical_host or "").strip().lower().strip(".")
    if not host:
        return False
    with transaction() as cur:
        cur.execute(
            "UPDATE sites SET canonical_host = %s WHERE site_id = %s::uuid AND is_active "
            "AND COALESCE(canonical_host, '') <> %s",
            (host, str(site_id), host),
        )
        return cur.rowcount > 0


def load_site_by_domain(domain: str, tenant_id: str | None = None) -> dict[str, Any] | None:
    """Exact normalized domain match (scheme/www/trailing slash stripped); apex == www only."""
    clean = normalize_domain(domain)
    if not clean:
        return None
    norm_col = NORM_DOMAIN_SQL.format(col="domain")
    with transaction() as cur:
        if tenant_id:
            cur.execute(
                f"SELECT site_id, tenant_id, domain, platform_adapter, en_enabled, ar_enabled, canonical_host, market_json "
                f"FROM sites WHERE is_active = TRUE AND tenant_id = %s::uuid AND {norm_col} = %s LIMIT 1",
                (tenant_id, clean),
            )
        else:
            cur.execute(
                f"SELECT site_id, tenant_id, domain, platform_adapter, en_enabled, ar_enabled, canonical_host, market_json "
                f"FROM sites WHERE is_active = TRUE AND {norm_col} = %s LIMIT 1",
                (clean,),
            )
        row = cur.fetchone()
    return dict(row) if row else None


def _scores_all_zero(audit: dict[str, Any]) -> bool:
    keys = ("overall_score", "cta_score", "ux_score", "mobile_score", "trust_score")
    return all(int(audit.get(k) or 0) == 0 for k in keys)


def save_cro_ux_audit(site_id: str, audit: dict[str, Any]) -> str:
    """Persists a CRO audit. Valid rows are upserted per (site, url_canonical, UTC day); failed or
    all-zero runs are stored with audit_status='failed' (never as a valid audit)."""
    from worker.urls import canonical_url

    raw_url = str(audit.get("url") or "")
    url_canonical = canonical_url(raw_url, trailing_slash="strip") or raw_url
    status = str(audit.get("audit_status") or "ok")
    if _scores_all_zero(audit):
        status = "failed"
    params = (
        site_id,
        raw_url,
        url_canonical,
        status,
        audit.get("overall_score"),
        audit.get("cta_score"),
        audit.get("ux_score"),
        audit.get("mobile_score"),
        audit.get("trust_score"),
        json.dumps(audit.get("dom_metrics") or {}),
        json.dumps(audit.get("vision_findings") or {}),
        audit.get("action_plan_md") or "",
    )
    with transaction() as cur:
        if status == "ok":
            cur.execute(
                "DELETE FROM cro_ux_audits WHERE site_id = %s AND url_canonical = %s "
                "AND audit_status = 'ok' AND (created_at AT TIME ZONE 'UTC')::date = (NOW() AT TIME ZONE 'UTC')::date",
                (site_id, url_canonical),
            )
        cur.execute(
            "INSERT INTO cro_ux_audits "
            "(site_id, url, url_canonical, audit_status, overall_score, cta_score, ux_score, mobile_score, trust_score, "
            "dom_metrics, vision_findings, action_plan_md) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s) RETURNING id",
            params,
        )
        return str(cur.fetchone()["id"])


def get_latest_cro_ux_audit(
    site_id: str,
    url_canonical: str,
    *,
    max_age_seconds: int = 1800,
) -> dict[str, Any] | None:
    """Returns the latest valid CRO audit within the cache window, or None."""
    from worker.urls import canonical_url

    canonical = canonical_url(url_canonical, trailing_slash="strip") or url_canonical
    with transaction() as cur:
        cur.execute(
            """
            SELECT id, url, url_canonical, overall_score, cta_score, ux_score,
                   mobile_score, trust_score, dom_metrics, vision_findings,
                   action_plan_md, created_at
              FROM cro_ux_audits
             WHERE site_id = %s
               AND url_canonical = %s
               AND audit_status = 'ok'
               AND created_at >= NOW() - (%s * INTERVAL '1 second')
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (site_id, canonical, max(0, int(max_age_seconds))),
        )
        row = cur.fetchone()
    if not row:
        return None
    vision = row.get("vision_findings") if isinstance(row.get("vision_findings"), dict) else {}
    vision_model = str(vision.get("vision_model") or "")
    vision_mode = str(vision.get("vision_mode") or vision.get("mode") or "")
    if not vision_mode:
        vision_mode = f"multimodal ({vision_model})" if vision_model else "cached"
    created_at = row.get("created_at")
    return {
        "audit_id": str(row["id"]),
        "audit_status": "ok",
        "url": str(row.get("url") or row.get("url_canonical") or canonical),
        "overall_score": row.get("overall_score"),
        "cta_score": row.get("cta_score"),
        "ux_score": row.get("ux_score"),
        "mobile_score": row.get("mobile_score"),
        "trust_score": row.get("trust_score"),
        "vision_mode": vision_mode,
        "executive_summary": str(vision.get("executive_summary") or ""),
        "p0_critical": vision.get("p0_critical") or [],
        "p1_high": vision.get("p1_high") or [],
        "p2_medium": vision.get("p2_medium") or [],
        "dom_metrics": row.get("dom_metrics") if isinstance(row.get("dom_metrics"), dict) else {},
        "vision_findings": vision,
        "action_plan_md": str(row.get("action_plan_md") or ""),
        "cached": True,
        "cached_created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or ""),
    }
