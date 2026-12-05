"""Database access for the worker. Connects with the limited seo_app role (PG* env vars)."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
from psycopg2.extras import RealDictCursor, execute_batch

from adapters.base import ContentItem

COLUMNS = ("external_id", "asset_type", "language", "url", "slug", "title", "meta_title",
           "meta_description", "body_text", "in_stock", "featured_image_url", "featured_image_alt")


@contextmanager
def transaction() -> Iterator[Any]:
    conn = psycopg2.connect("")
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


def load_site(site_id: str) -> dict[str, Any] | None:
    """Returns the site with decrypted credentials. The vault key never leaves PostgreSQL."""
    with transaction() as cur:
        cur.execute(
            "SELECT s.domain, s.platform_adapter, "
            "pgp_sym_decrypt(c.encrypted_payload, current_setting('app.vault_key')) AS credentials "
            "FROM sites s LEFT JOIN site_credentials c USING (site_id) "
            "WHERE s.site_id = %s AND s.is_active", (site_id,))
        row = cur.fetchone()
    if row is None:
        return None
    site = dict(row)
    site["credentials"] = json.loads(site["credentials"]) if site["credentials"] else None
    return site


def save_items(site_id: str, prefix: str, items: list[ContentItem]) -> dict[str, int]:
    """Replaces this adapter's items for one site in a single transaction."""
    rows = []
    for item in items:
        row = item.as_row()
        row["site_id"] = site_id
        row["content_hash"] = hashlib.sha256(
            json.dumps(item.as_row(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        rows.append(row)
    names = ", ".join(("site_id", *COLUMNS, "content_hash"))
    values = ", ".join(f"%({n})s" for n in ("site_id", *COLUMNS, "content_hash"))
    updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in (*COLUMNS, "content_hash") if n != "url")
    removed = 0
    with transaction() as cur:
        # An empty result is treated as suspicious: nothing is deleted.
        if rows:
            cur.execute(
                "DELETE FROM site_brain_items WHERE site_id = %s AND starts_with(external_id, %s) "
                "AND NOT (url = ANY(%s))", (site_id, prefix, [r["url"] for r in rows]))
            removed = cur.rowcount
            execute_batch(
                cur,
                f"INSERT INTO site_brain_items ({names}) VALUES ({values}) "
                f"ON CONFLICT (site_id, url) DO UPDATE SET {updates}, last_synced_at = NOW()", rows)
    return {"synced": len(rows), "removed": removed}


def claim_for_publish(calendar_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Atomically moves an awaiting_approval item to publishing. Returns (item, error_reason)."""
    with transaction() as cur:
        cur.execute(
            "SELECT calendar_id, site_id, target_slug, draft_title, draft_meta_title, "
            "draft_meta_description, draft_body_html, published_external_id, status "
            "FROM content_calendar WHERE calendar_id = %s FOR UPDATE",
            (calendar_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None, "not_found"
        if row["status"] != "awaiting_approval":
            return None, f"status_invalid:{row['status']}"
        if not row["draft_title"] or not row["draft_body_html"]:
            return None, "missing_draft"
        cur.execute(
            "UPDATE content_calendar SET status = 'publishing', updated_at = NOW() "
            "WHERE calendar_id = %s",
            (calendar_id,),
        )
        return dict(row), None


def revert_publish_claim(calendar_id: str) -> None:
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'awaiting_approval', updated_at = NOW() "
            "WHERE calendar_id = %s AND status = 'publishing'",
            (calendar_id,),
        )


def save_snapshot(site_id: str, calendar_id: str, snap: dict[str, Any]) -> str:
    with transaction() as cur:
        cur.execute(
            "INSERT INTO pre_edit_snapshot "
            "(site_id, calendar_id, external_id, action_type, url, slug, prior_title, "
            "prior_meta_title, prior_meta_description, prior_body_html) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING snapshot_id",
            (
                site_id, calendar_id, snap.get("external_id"), snap.get("action_type", "update"),
                snap.get("url", ""), snap.get("slug", ""), snap.get("prior_title"),
                snap.get("prior_meta_title"), snap.get("prior_meta_description"), snap.get("prior_body_html"),
            ),
        )
        return str(cur.fetchone()["snapshot_id"])


def mark_published(calendar_id: str, external_id: str, published_url: str) -> None:
    with transaction() as cur:
        cur.execute(
            "UPDATE content_calendar SET status = 'published', published_external_id = %s, "
            "published_url = %s, updated_at = NOW() WHERE calendar_id = %s",
            (external_id, published_url, calendar_id),
        )


def claim_snapshot_for_rollback(snapshot_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Locks and verifies a snapshot has not already been rolled back."""
    with transaction() as cur:
        cur.execute(
            "SELECT * FROM pre_edit_snapshot WHERE snapshot_id = %s FOR UPDATE",
            (snapshot_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None, "not_found"
        if row.get("rolled_back_at") is not None:
            return None, "already_rolled_back"
        return dict(row), None


def mark_rolled_back(snapshot_id: str, calendar_id: str | None) -> None:
    with transaction() as cur:
        cur.execute(
            "UPDATE pre_edit_snapshot SET rolled_back_at = NOW() WHERE snapshot_id = %s",
            (snapshot_id,),
        )
        if calendar_id:
            cur.execute(
                "UPDATE content_calendar SET status = 'rolled_back', updated_at = NOW() "
                "WHERE calendar_id = %s",
                (calendar_id,),
            )