"""T4/H7 tests: no hardcoded platform-admin grant and safe operator bootstrap CLI."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MIG015 = ROOT / "db" / "migrations" / "015_platform_admin_geo_runs_search_norm.sql"
SCRIPT = ROOT / "scripts" / "set_platform_admin.py"


class PlatformAdminBootstrapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        cls.telegram_id = 200000000 + (uuid.uuid4().int % 100000000)
        cls.inactive_tg = cls.telegram_id + 1
        cls.missing_tg = cls.telegram_id + 2
        cls.email = f"platform-admin-{cls.suffix}@example.test"
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"platform-admin-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s::uuid, %s, %s, %s, 'editor', true, false)
                RETURNING user_id
                """,
                (cls.tenant_id, cls.telegram_id, cls.telegram_id, cls.email),
            )
            cls.user_id = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s::uuid, %s, %s, %s, 'editor', false, false)
                RETURNING user_id
                """,
                (cls.tenant_id, cls.inactive_tg, cls.inactive_tg, f"inactive-{cls.suffix}@example.test"),
            )
            cls.inactive_user_id = str(cur.fetchone()[0])

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM users WHERE tenant_id = %s::uuid", (cls.tenant_id,))
            cur.execute("DELETE FROM tenants WHERE tenant_id = %s::uuid", (cls.tenant_id,))
        cls.conn.close()

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            env=os.environ.copy(),
            timeout=30,
        )

    def _flags(self, user_id):
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT is_active, is_platform_admin FROM users WHERE user_id = %s::uuid",
                (user_id,),
            )
            row = cur.fetchone()
        return bool(row[0]), bool(row[1])

    def test_migration_015_has_no_hardcoded_platform_admin_grant(self):
        text = MIG015.read_text(encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS is_platform_admin", text)
        self.assertIsNone(re.search(r"\bUPDATE\s+users\b", text, re.I), "UPDATE users must not be in migration 015")
        self.assertIsNone(re.search(r"\bSET\s+is_platform_admin\s*=\s*TRUE\b", text, re.I), "hardcoded admin grant found")
        self.assertIsNone(re.search(r"\btelegram_user_id\s*=\s*\d", text, re.I), "hardcoded telegram_user_id found")
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE ON users", text)

    def test_grant_dry_run_then_idempotent_grant_and_revoke(self):
        # Dry-run reports match without changing the row.
        r = self._run("--telegram-user-id", str(self.telegram_id), "--grant", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr[:300])
        self.assertIn("action=grant", r.stdout)
        self.assertIn("matched=1", r.stdout)
        self.assertIn("dry_run=true", r.stdout)
        self.assertNotIn(self.email, r.stdout + r.stderr)
        self.assertFalse(self._flags(self.user_id)[1])

        # Grant is idempotent.
        r1 = self._run("--telegram-user-id", str(self.telegram_id), "--grant")
        self.assertEqual(r1.returncode, 0, r1.stderr[:300])
        self.assertIn("action=grant", r1.stdout)
        self.assertIn("is_platform_admin=true", r1.stdout)
        self.assertNotIn(self.email, r1.stdout + r1.stderr)
        self.assertTrue(self._flags(self.user_id)[1])
        r2 = self._run("--telegram-user-id", str(self.telegram_id), "--grant")
        self.assertEqual(r2.returncode, 0, r2.stderr[:300])
        self.assertTrue(self._flags(self.user_id)[1])

        # Revoke is idempotent.
        r3 = self._run("--telegram-user-id", str(self.telegram_id), "--revoke")
        self.assertEqual(r3.returncode, 0, r3.stderr[:300])
        self.assertIn("action=revoke", r3.stdout)
        self.assertIn("is_platform_admin=false", r3.stdout)
        self.assertNotIn(self.email, r3.stdout + r3.stderr)
        self.assertFalse(self._flags(self.user_id)[1])
        r4 = self._run("--telegram-user-id", str(self.telegram_id), "--revoke")
        self.assertEqual(r4.returncode, 0, r4.stderr[:300])
        self.assertFalse(self._flags(self.user_id)[1])

    def test_inactive_user_grant_refused_but_revoke_allowed(self):
        r = self._run("--telegram-user-id", str(self.inactive_tg), "--grant")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self._flags(self.inactive_user_id)[1])
        self.assertNotIn("inactive-", r.stdout + r.stderr)
        # Allow revoke even if inactive (after setting admin directly for fixture setup).
        with self.conn.cursor() as cur:
            cur.execute("UPDATE users SET is_platform_admin = true WHERE user_id = %s::uuid", (self.inactive_user_id,))
        r2 = self._run("--telegram-user-id", str(self.inactive_tg), "--revoke")
        self.assertEqual(r2.returncode, 0, r2.stderr[:300])
        self.assertIn("action=revoke", r2.stdout)
        self.assertFalse(self._flags(self.inactive_user_id)[1])

    def test_missing_user_and_mutually_exclusive_flags_fail(self):
        r = self._run("--telegram-user-id", str(self.missing_tg), "--grant")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("matched=0", r.stdout + r.stderr)
        r2 = self._run("--telegram-user-id", str(self.missing_tg), "--revoke")
        self.assertNotEqual(r2.returncode, 0)
        r3 = self._run("--telegram-user-id", str(self.telegram_id), "--grant", "--revoke")
        self.assertNotEqual(r3.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
