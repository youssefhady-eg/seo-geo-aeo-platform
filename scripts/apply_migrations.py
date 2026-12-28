"""Apply database migrations in numeric order with a schema_migrations ledger.

Usage (from repo root, with PG* pointing at the target database):
    python scripts/apply_migrations.py
    python scripts/apply_migrations.py --check
    python scripts/apply_migrations.py --dry-run
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Iterable, Sequence

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "db" / "migrations"
REQUIRED_TABLES = ("bot_sessions", "bot_memories", "telegram_outbox", "telegram_inbox", "cro_ux_audits")
MIGRATION_LOCK_KEY = "seo-geo-aeo-platform:migrations"


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(Path(directory).glob("*.sql"), key=lambda p: p.name)


def pending_migrations(files: Sequence[Path], applied: set[str]) -> list[Path]:
    return [path for path in files if path.stem not in applied]


def ensure_tracking_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    conn.commit()


def applied_versions(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
        row = cur.fetchone()
        if not row or not row[0]:
            return set()
        cur.execute("SELECT version FROM schema_migrations")
        return {str(row[0]) for row in cur.fetchall()}


def apply_migration(conn, path: Path) -> None:
    sql = Path(path).read_text(encoding="utf-8")
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            cur.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING",
                (path.stem,),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def acquire_advisory_lock(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (MIGRATION_LOCK_KEY,))
    conn.commit()


def release_advisory_lock(conn) -> None:
    try:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (MIGRATION_LOCK_KEY,))
        conn.commit()
    except psycopg2.Error:
        try:
            conn.rollback()
        except psycopg2.Error:
            pass


def missing_required_tables(conn, tables: Sequence[str] = REQUIRED_TABLES) -> list[str]:
    missing: list[str] = []
    with conn.cursor() as cur:
        for table in tables:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
            row = cur.fetchone()
            if not row or not row[0]:
                missing.append(table)
    return missing


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply seo-geo-aeo-platform SQL migrations")
    parser.add_argument("--migrations-dir", default=str(MIGRATIONS_DIR))
    parser.add_argument("--check", action="store_true", help="Only verify required tables exist")
    parser.add_argument("--dry-run", action="store_true", help="List pending migrations without applying")
    parser.add_argument("--baseline", action="store_true", help="Record existing migrations as applied without executing SQL")
    args = parser.parse_args(list(argv) if argv is not None else None)

    directory = Path(args.migrations_dir)
    files = discover_migrations(directory)
    conn = psycopg2.connect("")
    try:
        if args.check:
            missing = missing_required_tables(conn)
            if missing:
                print("MISSING_TABLES " + ",".join(missing))
                return 1
            print("REQUIRED_TABLES_OK " + ",".join(REQUIRED_TABLES))
            return 0
        if args.baseline:
            missing = missing_required_tables(conn)
            if missing:
                print("MISSING_TABLES " + ",".join(missing))
                return 1
            ensure_tracking_table(conn)
            with conn.cursor() as cur:
                for path in files:
                    cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING",
                        (path.stem,),
                    )
            conn.commit()
            print(f"BASELINE_COUNT {len(files)}")
            print("APPLIED_SQL_COUNT 0")
            print("REQUIRED_TABLES_OK " + ",".join(REQUIRED_TABLES))
            return 0

        applied = applied_versions(conn)
        pending = pending_migrations(files, applied)
        if args.dry_run:
            for path in pending:
                print(f"PENDING {path.name}")
            print(f"PENDING_COUNT {len(pending)}")
            return 0
        acquire_advisory_lock(conn)
        try:
            applied = applied_versions(conn)
            pending = pending_migrations(files, applied)
            ensure_tracking_table(conn)
            for path in pending:
                apply_migration(conn, path)
                print(f"APPLIED {path.name}")
            missing = missing_required_tables(conn)
            if missing:
                print("MISSING_TABLES " + ",".join(missing))
                return 1
            print(f"APPLIED_COUNT {len(pending)}")
            print("REQUIRED_TABLES_OK " + ",".join(REQUIRED_TABLES))
            return 0
        finally:
            release_advisory_lock(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
