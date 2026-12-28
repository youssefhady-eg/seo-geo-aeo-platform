"""Operator CLI to grant or revoke users.is_platform_admin without hardcoded IDs.

Usage:
    python scripts/set_platform_admin.py --telegram-user-id <id> --grant [--dry-run]
    python scripts/set_platform_admin.py --telegram-user-id <id> --revoke [--dry-run]

Prints only action, matched count, resulting boolean, changed boolean, and dry_run boolean.
Never prints emails, names, tokens, or other account fields. Uses PG* environment variables.
"""
from __future__ import annotations

import argparse
import sys
from typing import Iterable

import psycopg2
from psycopg2.extras import RealDictCursor


def _print_result(action: str, *, matched: int, is_admin: bool, changed: bool, dry_run: bool) -> None:
    print(
        f"action={action} matched={int(matched)} "
        f"is_platform_admin={str(bool(is_admin)).lower()} "
        f"changed={str(bool(changed)).lower()} "
        f"dry_run={str(bool(dry_run)).lower()}"
    )


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grant or revoke users.is_platform_admin explicitly")
    parser.add_argument("--telegram-user-id", type=int, required=True, help="Telegram numeric user ID")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--grant", action="store_true", help="Set is_platform_admin = TRUE")
    mode.add_argument("--revoke", action="store_true", help="Set is_platform_admin = FALSE")
    parser.add_argument("--dry-run", action="store_true", help="Run in a transaction, report, then roll back")
    args = parser.parse_args(list(argv) if argv is not None else None)
    action = "grant" if args.grant else "revoke"
    target = bool(args.grant)

    conn = psycopg2.connect("")
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT user_id, is_active, is_platform_admin FROM users WHERE telegram_user_id = %s FOR UPDATE",
                (int(args.telegram_user_id),),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                _print_result(action, matched=0, is_admin=False, changed=False, dry_run=args.dry_run)
                return 1
            current = bool(row.get("is_platform_admin"))
            if args.grant and not bool(row.get("is_active")):
                conn.rollback()
                _print_result(action, matched=1, is_admin=current, changed=False, dry_run=args.dry_run)
                return 2
            cur.execute(
                "UPDATE users SET is_platform_admin = %s WHERE user_id = %s RETURNING is_platform_admin",
                (target, row["user_id"]),
            )
            updated_row = cur.fetchone()
            updated = bool(updated_row.get("is_platform_admin")) if updated_row else target
            changed = updated != current
            if args.dry_run:
                conn.rollback()
            else:
                conn.commit()
            _print_result(action, matched=1, is_admin=updated, changed=changed, dry_run=args.dry_run)
            return 0
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"action={action} error={type(exc).__name__}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
