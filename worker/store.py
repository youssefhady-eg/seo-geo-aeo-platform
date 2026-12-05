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
