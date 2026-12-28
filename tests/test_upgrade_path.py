"""T1 upgrade-path tests: migration runner, startup schema check, savepoint reads."""
from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.bot import state


class UpgradePathTests(unittest.TestCase):
    def test_migration_runner_discovers_025_and_026_in_order(self):
        from scripts import apply_migrations as am

        files = am.discover_migrations()
        versions = [f.stem for f in files]
        self.assertIn("025_telegram_outbox", versions)
        self.assertIn("026_bot_memories", versions)
        self.assertEqual(versions, sorted(versions))

    def test_migration_runner_discovers_027_and_requires_telegram_inbox(self):
        from scripts import apply_migrations as am
        from worker import store

        versions = [f.stem for f in am.discover_migrations()]
        self.assertIn("027_telegram_inbox", versions)
        self.assertEqual(versions, sorted(versions))
        self.assertIn("telegram_inbox", am.REQUIRED_TABLES)
        self.assertIn("telegram_inbox", store.REQUIRED_RUNTIME_TABLES)

    def test_pending_migrations_skips_already_applied(self):
        from scripts import apply_migrations as am

        self.assertEqual(am.pending_migrations([], set()), [])
        class _Fake:
            def __init__(self, stem):
                self.stem = stem
        self.assertEqual(
            [f.stem for f in am.pending_migrations([_Fake("001_a"), _Fake("002_b")], {"001_a"})],
            ["002_b"],
        )

    def test_required_tables_are_present_after_migrations(self):
        from scripts import apply_migrations as am
        from worker import store

        conn = psycopg2.connect("")
        try:
            self.assertEqual(am.missing_required_tables(conn), [])
        finally:
            conn.close()
        self.assertEqual(store.missing_required_tables(), [])
        self.assertEqual(
            store.missing_required_tables(("table_that_does_not_exist_t1",)),
            ["table_that_does_not_exist_t1"],
        )

    def test_missing_bot_memories_read_does_not_abort_transaction(self):
        conn = psycopg2.connect("")
        conn.autocommit = False
        try:
            with self.assertRaises(psycopg2.errors.UndefinedTable):
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM table_that_does_not_exist_t1")
            conn.rollback()
            # Re-check with a fresh transaction: savepoint wrapper must isolate the failure.
            def _boom(*args, **kwargs):
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM table_that_does_not_exist_t1")
            with mock.patch.object(state, "get_bot_memories", side_effect=_boom):
                result = state.safe_get_bot_memories(conn, "t1", "u1")
            self.assertEqual(result, [])
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                self.assertEqual(cur.fetchone()[0], 1)
            conn.rollback()
        finally:
            conn.close()

    def test_safe_memory_reads_propagate_non_undefined_errors(self):
        conn = psycopg2.connect("")
        try:
            with mock.patch.object(state, "get_bot_memories", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    state.safe_get_bot_memories(conn, "t1", "u1")
            with mock.patch.object(state, "get_conversation_summary", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    state.safe_get_conversation_summary(conn, 1, 2)
            conn.rollback()
        finally:
            conn.close()

    def test_runner_uses_advisory_lock_and_per_migration_rollback(self):
        from scripts import apply_migrations as am

        source = Path(am.__file__).read_text(encoding="utf-8")
        self.assertIn("pg_advisory_lock", source)
        self.assertIn("pg_advisory_unlock", source)
        self.assertIn("conn.rollback()", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
