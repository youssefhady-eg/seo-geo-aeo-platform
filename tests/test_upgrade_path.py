"""T1 upgrade-path tests: migration runner, startup schema check, savepoint reads."""
from __future__ import annotations

import io
import sys
import unittest
import uuid
from contextlib import redirect_stdout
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

    def test_baseline_refuses_missing_tables_and_records_without_sql(self):
        from scripts import apply_migrations as am

        class _FakeCursor:
            def __init__(self, conn):
                self.conn = conn
                self._row = None
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, sql, params=None):
                self.conn.executed.append((sql, params))
                low = " ".join(str(sql).split()).lower()
                self._row = None
                self._rows = []
                if low.startswith("select to_regclass('public.schema_migrations')"):
                    self._row = (False,)
                elif low.startswith("select version from schema_migrations"):
                    self._rows = []

            def fetchone(self):
                return self._row

            def fetchall(self):
                return list(self._rows)

            def close(self):
                pass

        class _FakeConn:
            def __init__(self):
                self.executed = []
                self.committed = 0

            def cursor(self):
                return _FakeCursor(self)

            def commit(self):
                self.committed += 1

            def rollback(self):
                pass

            def close(self):
                pass

        # Missing required table -> refuse before writing ledger.
        conn_missing = _FakeConn()
        out_missing = io.StringIO()
        with mock.patch.object(am.psycopg2, "connect", return_value=conn_missing), \
             mock.patch.object(am, "missing_required_tables", return_value=["bot_memories"]), \
             redirect_stdout(out_missing):
            rc_missing = am.main(["--baseline"])
        self.assertEqual(rc_missing, 1)
        self.assertIn("MISSING_TABLES bot_memories", out_missing.getvalue())
        self.assertFalse(any("INSERT INTO schema_migrations" in str(sql) for sql, _ in conn_missing.executed))

        # All required tables present -> record filenames only, execute zero migration SQL.
        conn_ok = _FakeConn()
        out_ok = io.StringIO()
        discovered = am.discover_migrations()
        with mock.patch.object(am.psycopg2, "connect", return_value=conn_ok), \
             mock.patch.object(am, "missing_required_tables", return_value=[]), \
             redirect_stdout(out_ok):
            rc_ok = am.main(["--baseline"])
        self.assertEqual(rc_ok, 0, out_ok.getvalue())
        self.assertIn("APPLIED_SQL_COUNT 0", out_ok.getvalue())
        insert_versions = [
            params[0] for sql, params in conn_ok.executed
            if "INSERT INTO schema_migrations" in str(sql) and params
        ]
        self.assertEqual(sorted(insert_versions), sorted(p.stem for p in discovered))
        self.assertFalse(any("telegram_inbox" in str(sql) for sql, _ in conn_ok.executed if "CREATE TABLE" in str(sql)))
        self.assertFalse(any("CREATE TABLE bot_sessions" in str(sql) for sql, _ in conn_ok.executed))


if __name__ == "__main__":
    unittest.main(verbosity=2)
