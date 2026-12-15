#!/usr/bin/env python3
"""Compressed PostgreSQL backup script for seo_brain and n8n with 14-day retention.

Usage:
    uv run python scripts/backup_db.py
    uv run python scripts/backup_db.py --retention-days 14 --out-dir backups
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATABASES = ("seo_brain", "n8n")


def dump_database(pg_container: str, db_user: str, db_name: str, dest_gz: Path) -> int:
    proc = subprocess.Popen(
        ["docker", "exec", pg_container, "pg_dump", "-U", db_user, "-d", db_name, "--clean", "--if-exists"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    with gzip.open(dest_gz, "wb", compresslevel=6) as gz:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            gz.write(chunk)
    stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
    ret = proc.wait()
    if ret != 0:
        dest_gz.unlink(missing_ok=True)
        raise RuntimeError(f"pg_dump failed for {db_name} ({ret}): {stderr_out}")
    return dest_gz.stat().st_size


def prune_old_backups(out_dir: Path, retention_days: int) -> int:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=retention_days)
    removed = 0
    for f in out_dir.glob("*.sql.gz"):
        mtime = dt.datetime.fromtimestamp(f.stat().st_mtime, tz=dt.timezone.utc)
        if mtime < cutoff:
            f.unlink(missing_ok=True)
            removed += 1
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="Dump seo_brain and n8n databases to gzipped SQL files.")
    parser.add_argument("--postgres-container", default=os.getenv("SEO_POSTGRES_CONTAINER", "seo_postgres"))
    parser.add_argument("--db-user", default=os.getenv("N8N_DB_USER", "postgres"))
    parser.add_argument("--out-dir", default=str(REPO_ROOT / "backups"))
    parser.add_argument("--retention-days", type=int, default=14)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%SZ")

    for db in DEFAULT_DATABASES:
        dest = out_dir / f"{db}_{ts}.sql.gz"
        size = dump_database(args.postgres_container, args.db_user, db, dest)
        print(f"[backup] {db} -> {dest.name} ({size:,} bytes)")

    pruned = prune_old_backups(out_dir, args.retention_days)
    print(f"[backup] Pruned {pruned} backup(s) older than {args.retention_days} days.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
