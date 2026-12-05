#!/usr/bin/env python3
"""Cleanly offboards a site: exports final JSON archive, revokes vault secrets, and purges site rows."""

import argparse
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
import psycopg2
from psycopg2.extras import RealDictCursor


def main() -> None:
    parser = argparse.ArgumentParser(description="Offboard and purge a site from PostgreSQL Site Brain.")
    parser.add_argument("--site-id", required=True, type=lambda v: str(uuid.UUID(v)), help="UUID of the site to offboard")
    parser.add_argument("--export-dir", default="./offboard_exports", help="Directory for final archive")
    parser.add_argument("--confirm-purge", action="store_true", help="Required flag to delete rows")
    args = parser.parse_args()

    if not args.confirm_purge:
        raise SystemExit("Refusing to purge without --confirm-purge.")

    conn = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "seo_brain"),
        user=os.getenv("POSTGRES_USER", "seo_admin"),
        password=os.environ["POSTGRES_PASSWORD"],
        cursor_factory=RealDictCursor,
    )

    export_path = Path(args.export_dir)
    export_path.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    with conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM sites WHERE site_id = %s;", (args.site_id,))
        site = cur.fetchone()
        if not site:
            raise SystemExit(f"Site {args.site_id} not found.")

        archive = {"exported_at": ts, "site": dict(site)}
        for table in ("site_brain_items", "content_calendar", "store_glossary", "store_feedback_rules", "ctr_experiments",
                      "pre_edit_snapshot", "search_cwv_metrics", "alert_log", "user_site_access"):
            cur.execute(f"SELECT * FROM {table} WHERE site_id = %s;", (args.site_id,))
            archive[table] = [dict(r) for r in cur.fetchall()]

        safe_domain = re.sub(r"[^A-Za-z0-9.-]+", "_", site["domain"])
        out_file = export_path / f"offboard_{safe_domain}_{ts}.json"
        out_file.write_text(json.dumps(archive, default=str, indent=2), encoding="utf-8")
        print(f"Exported final archive to {out_file}")

        # Revoke vault credentials and cascade-delete all site records
        cur.execute("DELETE FROM site_credentials WHERE site_id = %s;", (args.site_id,))
        cur.execute("DELETE FROM sites WHERE site_id = %s;", (args.site_id,))
        print(f"Deleted stored credentials and purged site {site['domain']} ({args.site_id}).")
        print("Revoke the API tokens in each platform account as well.")

    conn.close()


if __name__ == "__main__":
    main()