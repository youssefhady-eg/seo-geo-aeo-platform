"""Saves pre-edit rollback snapshots and enforces slug idempotency before live CMS writes."""

from typing import Any, Optional
import json
import psycopg2
from psycopg2.extras import RealDictCursor


def save_pre_edit_snapshot(
    conn: psycopg2.extensions.connection,
    site_id: str,
    calendar_id: Optional[str],
    url: str,
    slug: str,
    prior_title: Optional[str],
    prior_meta_title: Optional[str],
    prior_meta_description: Optional[str],
    prior_body_html: Optional[str],
    prior_json_ld: Optional[dict[str, Any]],
) -> str:
    """Inserts a rollback row in pre_edit_snapshot before any live page/PDP edit."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pre_edit_snapshot (
                site_id, calendar_id, url, slug,
                prior_title, prior_meta_title, prior_meta_description,
                prior_body_html, prior_json_ld
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING snapshot_id::text;
            """,
            (
                site_id,
                calendar_id,
                url,
                slug,
                prior_title,
                prior_meta_title,
                prior_meta_description,
                prior_body_html,
                json.dumps(prior_json_ld) if prior_json_ld else None,
            ),
        )
        snapshot_id = cur.fetchone()[0]
    conn.commit()
    return snapshot_id


def check_slug_exists_in_brain(
    conn: psycopg2.extensions.connection,
    site_id: str,
    slug: str,
) -> Optional[dict[str, Any]]:
    """Checks site_brain_items by (site_id, slug) to prevent duplicate posts on publish retries."""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT item_id::text, external_id, url, slug, title, last_synced_at
            FROM site_brain_items
            WHERE site_id = %s AND slug = %s
            LIMIT 1;
            """,
            (site_id, slug),
        )
        row = cur.fetchone()
    return dict(row) if row else None