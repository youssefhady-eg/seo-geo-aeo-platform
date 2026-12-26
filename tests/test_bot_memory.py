"""Layered Telegram bot memory tests: extended window, rolling summary, durable memories.

Run inside the worker container:  python tests/test_bot_memory.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import psycopg2
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import llm_orchestrator
from worker.app import app
from worker.bot import agent, commands, registry, repo, service, state
from worker.bot.commands import CommandContext


def _final(content: str) -> dict:
    return {
        "content": content,
        "tool_calls": [],
        "finish_reason": "stop",
        "assistant_message": {"role": "assistant", "content": content},
        "model_used": "fixture-model",
        "fallback_used": False,
    }


class BotMemoryTests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9926000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True

        cls.chat_a = 9926000000201
        cls.tg_a = 9926000000101
        cls.chat_b = 9926000000202
        cls.tg_b = 9926000000102
        cls.chat_v = 9926000000203
        cls.tg_v = 9926000000103

        cls.domain_a1 = f"mem-alpha-{cls.suffix}.example"
        cls.domain_a2 = f"mem-beta-{cls.suffix}.example"
        cls.domain_b1 = f"mem-other-{cls.suffix}.example"

        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"mem-t1-{cls.suffix}",))
            cls.tenant_a = str(cur.fetchone()[0])
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"mem-t2-{cls.suffix}",))
            cls.tenant_b = str(cur.fetchone()[0])

            def add_site(tid, domain, chat_id, aliases):
                cur.execute(
                    """
                    INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                    VALUES (%s::uuid, %s, 'custom', %s, 'fixture niche', %s::jsonb, true)
                    RETURNING site_id
                    """,
                    (tid, domain, chat_id, json.dumps({"aliases": aliases})),
                )
                return str(cur.fetchone()[0])

            cls.site_a1 = add_site(cls.tenant_a, cls.domain_a1, cls.chat_a, ["memalpha"])
            cls.site_a2 = add_site(cls.tenant_a, cls.domain_a2, cls.chat_a, ["membeta"])
            cls.site_b1 = add_site(cls.tenant_b, cls.domain_b1, cls.chat_b, ["memother"])

            def add_user(tid, tg_id, chat_id, email, role):
                cur.execute(
                    """
                    INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                    VALUES (%s::uuid, %s, %s, %s, %s, true, false)
                    RETURNING user_id
                    """,
                    (tid, tg_id, chat_id, email, role),
                )
                return str(cur.fetchone()[0])

            cls.user_a = add_user(cls.tenant_a, cls.tg_a, cls.chat_a, f"mema-{cls.suffix}@example.test", "editor")
            cls.user_b = add_user(cls.tenant_b, cls.tg_b, cls.chat_b, f"memb-{cls.suffix}@example.test", "editor")
            cls.viewer_a = add_user(cls.tenant_a, cls.tg_v, cls.chat_v, f"memv-{cls.suffix}@example.test", "viewer")

            for sid in (cls.site_a1, cls.site_a2):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s::uuid, %s::uuid, true, true)",
                    (cls.user_a, sid),
                )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s::uuid, %s::uuid, true, true)",
                (cls.user_b, cls.site_b1),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s::uuid, %s::uuid, false, true)",
                (cls.viewer_a, cls.site_a1),
            )

        cls.client = TestClient(app)
        cls.headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            chats = [cls.chat_a, cls.chat_b, cls.chat_v]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM bot_memories WHERE tenant_id IN (%s::uuid, %s::uuid)", (cls.tenant_a, cls.tenant_b))
            cur.execute(
                "DELETE FROM user_site_access WHERE user_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (cls.user_a, cls.user_b, cls.viewer_a),
            )
            for tid in (cls.tenant_a, cls.tenant_b):
                cur.execute("DELETE FROM tenants WHERE tenant_id = %s::uuid", (tid,))
        cls.conn.close()

    @classmethod
    def _cleanup_dedupe(cls):
        if not cls._dedupe_keys:
            return
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key = ANY(%s)", (list(cls._dedupe_keys),))
        cls._dedupe_keys.clear()

    def setUp(self):
        with self.conn.cursor() as cur:
            chats = [self.chat_a, self.chat_b, self.chat_v]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM bot_memories WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tenant_a, self.tenant_b))

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            chats = [self.chat_a, self.chat_b, self.chat_v]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM bot_memories WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tenant_a, self.tenant_b))

    @classmethod
    def _next_update(cls) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        cls._dedupe_keys.add(f"fx:{uid}")
        return uid

    def _ctx(self, tg_id: int | None = None, chat_id: int | None = None) -> CommandContext:
        tg = self.tg_a if tg_id is None else tg_id
        ch = self.chat_a if chat_id is None else chat_id
        user = repo.get_user_by_telegram(tg, conn=self.conn)
        permitted = repo.get_permitted_sites(user, conn=self.conn)
        return CommandContext(
            conn=self.conn,
            user=user,
            permitted_sites=permitted,
            chat_id=ch,
            telegram_user_id=tg,
            source="fixture",
            request_id=uuid.uuid4().hex,
            update_id=self._next_update(),
        )

    def _post(self, text: str, *, tg: int | None = None, chat: int | None = None) -> dict:
        uid = self._next_update()
        t = self.tg_a if tg is None else tg
        c = self.chat_a if chat is None else chat
        payload = {
            "update_id": uid,
            "source": "fixture",
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": t, "first_name": "Fixture"},
                "chat": {"id": c, "type": "private"},
                "date": int(time.time()),
                "text": text,
            },
        }
        resp = self.client.post("/bot/handle", headers=self.headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        return resp.json()

    @staticmethod
    def _text(resp) -> str:
        chunks = resp.get("reply_chunks") if isinstance(resp, dict) else getattr(resp, "reply_chunks", None)
        return "\n".join(
            str(c.get("text", "")) if isinstance(c, dict) else str(getattr(c, "text", ""))
            for c in (chunks or [])
        )

    def test_01_migration_table_indexes_and_privileges(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.bot_memories')")
            self.assertEqual(cur.fetchone()[0], "bot_memories")
            cur.execute(
                """
                SELECT indexname FROM pg_indexes
                 WHERE schemaname = 'public' AND tablename = 'bot_memories'
                """
            )
            idx_names = {r[0] for r in cur.fetchall()}
            self.assertIn("uq_bot_memories_key", idx_names)
            self.assertIn("idx_bot_memories_user_updated", idx_names)
            for role in ("seo_app", "seo_worker"):
                for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    cur.execute("SELECT has_table_privilege(%s, 'public.bot_memories', %s)", (role, priv))
                    self.assertTrue(cur.fetchone()[0], f"{role} missing {priv}")

    def test_02_memory_crud_upsert_scoping_and_tenant_isolation(self):
        # Normalization
        self.assertEqual(state._normalize_memory_key("‏  Primary--Goal!!  "), "primary_goal")
        self.assertEqual(len(state._normalize_memory_key("k" * 120)), state.MEMORY_KEY_MAX)
        with self.assertRaises(ValueError):
            state._normalize_memory_key("   !!!___   ")

        # Secret / credential rejection
        fake_sk = "sk-or-v1-" + "a" * 24
        fake_tg = "123456789:AA" + "z" * 34
        for bad_key, bad_val in (
            ("api_key", "some-value"),
            ("password", "hunter2"),
            ("notes", fake_sk),
            ("notes", fake_tg),
            ("notes", "Bearer " + "x" * 24),
            ("notes", "postgres://user:pass123@host:5432/db"),
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad_key}={bad_val}"):
                state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, bad_key, bad_val)

        # Upsert updates same key in place
        r1 = state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, "Primary Goal!", "brand awareness")
        self.assertEqual(r1["key"], "primary_goal")
        r2 = state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, "primary_goal", "qualified leads")
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(r2["value"], "qualified leads")

        # Site-scoped memory with same key coexists separately from user-level
        rs1 = state.remember_bot_memory(
            self.conn, self.tenant_a, self.user_a, "primary_goal", "checkout conversion", site_id=self.site_a1,
        )
        self.assertNotEqual(rs1["id"], r2["id"])
        state.remember_bot_memory(
            self.conn, self.tenant_a, self.user_a, "tone", "playful", site_id=self.site_a2,
        )

        # Second tenant memory
        state.remember_bot_memory(
            self.conn, self.tenant_b, self.user_b, "tenant_b_plan", "tenant-b-only", site_id=self.site_b1,
        )
        state.remember_bot_memory(self.conn, self.tenant_b, self.user_b, "goal", "tenant-b-user")

        # Scoping: user-only returns only site_id IS NULL for tenant_a/user_a
        user_only = state.get_bot_memories(self.conn, self.tenant_a, self.user_a)
        self.assertEqual([(m["key"], m["value"], m["site_id"]) for m in user_only], [("primary_goal", "qualified leads", None)])

        # Scoping: with site_a1 returns user-level + site_a1 (never site_a2 or tenant_b)
        with_a1 = state.get_bot_memories(self.conn, self.tenant_a, self.user_a, site_id=self.site_a1)
        keys_sites = {(m["key"], m["site_id"]) for m in with_a1}
        self.assertEqual(keys_sites, {("primary_goal", None), ("primary_goal", self.site_a1)})

        # Tenant isolation: tenant_b cannot see, forget, or clear tenant_a memories
        b_mems = state.get_bot_memories(self.conn, self.tenant_b, self.user_b, site_id=self.site_b1)
        self.assertTrue(all(m["value"] != "qualified leads" for m in b_mems))
        self.assertFalse(state.forget_bot_memory(self.conn, self.tenant_b, self.user_b, "primary_goal"))
        self.assertFalse(state.forget_bot_memory(self.conn, self.tenant_b, self.user_a, "primary_goal"))

        # Forget returns bool & respects scope
        self.assertTrue(state.forget_bot_memory(self.conn, self.tenant_a, self.user_a, "primary_goal", site_id=self.site_a1))
        self.assertFalse(state.forget_bot_memory(self.conn, self.tenant_a, self.user_a, "primary_goal", site_id=self.site_a1))
        # User-level primary_goal still intact
        self.assertEqual(len(state.get_bot_memories(self.conn, self.tenant_a, self.user_a)), 1)

        # Clear returns count deleted for tenant_a/user_a and leaves tenant_b untouched
        cleared = state.clear_bot_memories(self.conn, self.tenant_a, self.user_a)
        self.assertEqual(cleared, 2)  # user-level primary_goal + site_a2 tone
        self.assertEqual(state.get_bot_memories(self.conn, self.tenant_a, self.user_a, include_all_sites=True), [])
        self.assertEqual(len(state.get_bot_memories(self.conn, self.tenant_b, self.user_b, include_all_sites=True)), 2)

    def test_03_recent_turns_window_and_rolling_summary(self):
        # Fewer than keep_recent turns -> refresh returns False and stores no summary
        for i in range(6):
            state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "user" if i % 2 == 0 else "assistant", f"SHORT_MARKER_{i:02d}")
        self.assertFalse(state.refresh_conversation_summary(self.conn, self.chat_a, self.tg_a))
        self.assertEqual(state.get_conversation_summary(self.conn, self.chat_a, self.tg_a), "")

        # Append >20 turns total (25 turns total: 0..24), refreshing along the way
        for i in range(6, 25):
            state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "user" if i % 2 == 0 else "assistant", f"TURN_MARKER_{i:02d}")
            state.refresh_conversation_summary(self.conn, self.chat_a, self.tg_a)

        turns = state.get_recent_turns(self.conn, self.chat_a, self.tg_a)
        self.assertEqual(len(turns), state.RECENT_TURNS_MAX)
        self.assertEqual(len(turns), 20)
        turn_texts = "\n".join(t["text"] for t in turns)
        # Earliest markers rolled out of the 20-turn window
        self.assertNotIn("SHORT_MARKER_00", turn_texts)
        self.assertIn("TURN_MARKER_24", turn_texts)

        # Rolling summary preserves older markers within SUMMARY_MAX_CHARS
        summary = state.get_conversation_summary(self.conn, self.chat_a, self.tg_a)
        self.assertTrue(summary)
        self.assertLessEqual(len(summary), state.SUMMARY_MAX_CHARS)
        self.assertIn("SHORT_MARKER_00", summary)
        self.assertIn("TURN_MARKER_10", summary)

        # set_session_mode and clear_session_mode preserve conversation_summary
        state.set_session_mode(self.conn, self.chat_a, self.tg_a, "await_arg", "health", {"x": 1})
        self.assertEqual(state.get_conversation_summary(self.conn, self.chat_a, self.tg_a), summary)
        state.clear_session_mode(self.conn, self.chat_a, self.tg_a)
        self.assertEqual(state.get_conversation_summary(self.conn, self.chat_a, self.tg_a), summary)

        # 24h TTL keeps a 12-hour-old turn, drops a 25-hour-old turn
        ts_12h = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
        ts_25h = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        filtered = state._filter_recent_turns([
            {"role": "user", "text": "too old", "ts": ts_25h},
            {"role": "user", "text": "still fresh", "ts": ts_12h},
        ])
        self.assertEqual([t["text"] for t in filtered], ["still fresh"])

        # safe_refresh_conversation_summary isolates DB errors with SAVEPOINT
        tx_conn = psycopg2.connect("")
        tx_conn.autocommit = False
        try:
            with tx_conn.cursor() as cur:
                cur.execute("SELECT 1")
            def _boom(*a, **kw):
                with tx_conn.cursor() as c2:
                    c2.execute("SELECT 1 / 0")
            with mock.patch.object(state, "refresh_conversation_summary", side_effect=_boom):
                self.assertFalse(state.safe_refresh_conversation_summary(tx_conn, self.chat_a, self.tg_a))
            with tx_conn.cursor() as cur:
                cur.execute("SELECT 99")
                self.assertEqual(cur.fetchone()[0], 99)
        finally:
            tx_conn.rollback()
            tx_conn.close()

    def test_04_commands_remember_memory_forget_and_viewer_rbac(self):
        self.assertEqual(len(registry.COMMAND_ORDER), 23)
        for name in ("memory", "remember", "forget"):
            self.assertIn(name, registry.COMMAND_ORDER)
            self.assertIn(f"/{name}", registry.help_html())

        # Empty initially
        empty_resp = self._post("/memory")
        self.assertIn("No saved memories.", self._text(empty_resp))

        # /remember user-level memory
        rem_user = self._post("/remember goal: leads")
        self.assertIn("goal", self._text(rem_user))
        self.assertIn("leads", self._text(rem_user))
        self.assertIn("user", self._text(rem_user).lower())

        # /remember site-scoped memory
        rem_site = self._post(f"/remember {self.domain_a1} tone: formal Arabic")
        self.assertIn(self.domain_a1, self._text(rem_site))
        self.assertIn("tone", self._text(rem_site))

        # /remember unpermitted cross-tenant domain blocked
        rem_unperm = self._post(f"/remember {self.domain_b1} hack: nope")
        self.assertIn("Not authorized", self._text(rem_unperm))

        # /remember secret rejected and NOT recorded in recent_turns
        fake_sk = "sk-or-v1-" + "q" * 24
        rem_sec = self._post(f"/remember notes: {fake_sk}")
        self.assertIn("Cannot store secrets", self._text(rem_sec))
        turns = state.get_recent_turns(self.conn, self.chat_a, self.tg_a)
        self.assertFalse(any(fake_sk in str(t.get("text") or "") for t in turns))

        # /memory lists both user and site-scoped memories
        listed = self._text(self._post("/memory"))
        self.assertIn("goal", listed)
        self.assertIn("leads", listed)
        self.assertIn(self.domain_a1, listed)
        self.assertIn("tone", listed)
        self.assertIn("formal Arabic", listed)

        # /forget removes user-level memory
        fg1 = self._text(self._post("/forget goal"))
        self.assertIn("Forgot memory", fg1)
        fg2 = self._text(self._post("/forget goal"))
        self.assertIn("not found", fg2.lower())
        listed_after_fg = self._text(self._post("/memory"))
        self.assertNotIn("leads", listed_after_fg)
        self.assertIn("formal Arabic", listed_after_fg)

        # /memory clear empties remaining memories with count
        clr = self._text(self._post("/memory clear"))
        self.assertIn("1", clr)
        self.assertIn("No saved memories.", self._text(self._post("/memory")))

        # Viewer RBAC: allowed /memory (read-only), blocked /remember, /forget, /memory clear (zero DB writes)
        writes: list[str] = []
        real_conn = self.conn

        class _WriteSpyCur:
            def __init__(self, inner):
                self._inner = inner
            def execute(self, sql, params=None):
                head = str(sql or "").lstrip().split(None, 1)[0].upper() if str(sql or "").strip() else ""
                if head in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    writes.append(head)
                return self._inner.execute(sql, params)
            def fetchone(self): return self._inner.fetchone()
            def fetchall(self): return self._inner.fetchall()
            def __enter__(self): return self
            def __exit__(self, *a): return self._inner.__exit__(*a)

        class _WriteSpyConn:
            autocommit = True
            def cursor(self, *args, **kwargs):
                return _WriteSpyCur(real_conn.cursor(*args, **kwargs))

        spy = _WriteSpyConn()
        for blocked in ("/remember goal: leads", "/forget goal", "/memory clear"):
            writes.clear()
            uid = self._next_update()
            req = service.BotHandleRequest(
                update_id=uid, source="fixture",
                message={
                    "message_id": uid % 1000000,
                    "from": {"id": self.tg_v, "first_name": "Viewer"},
                    "chat": {"id": self.chat_v, "type": "private"},
                    "date": int(time.time()),
                    "text": blocked,
                },
            )
            resp = service._handle_update_impl(spy, req, uuid.uuid4().hex)
            self.assertIn("Read-only viewer", self._text(resp), blocked)
            self.assertEqual(writes, [], f"DB write detected for viewer command {blocked}: {writes}")

        viewer_mem = self._post("/memory", tg=self.tg_v, chat=self.chat_v)
        self.assertNotIn("Read-only viewer", self._text(viewer_mem))
        self.assertIn("No saved memories.", self._text(viewer_mem))

    def test_05_agent_system_prompt_injects_summary_and_memories_and_grounding(self):
        # Seed user memory, active site memory, other site memory, other tenant memory
        state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, "goal", "increase leads")
        state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, "voice", "direct", site_id=self.site_a1)
        state.remember_bot_memory(self.conn, self.tenant_a, self.user_a, "other_site_fact", "beta only", site_id=self.site_a2)
        state.remember_bot_memory(self.conn, self.tenant_b, self.user_b, "tenant_b_fact", "must never leak")

        # Seed conversation summary via rolling turns (> SUMMARY_KEEP_RECENT)
        for i in range(10):
            txt = (
                f"Surface AEO Audit — {self.domain_a1} score 72/100"
                if i == 0
                else f"SUMMARY_SEED_{i:02d}"
            )
            state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "assistant" if i == 0 else "user", txt)
        self.assertTrue(state.refresh_conversation_summary(self.conn, self.chat_a, self.tg_a))

        captured: list[dict] = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final(f"{self.domain_a1} scored 72/100 in that earlier summary.")

        ctx = self._ctx()
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = agent.run_agent(
                self.conn, ctx, ctx.permitted_sites,
                "explain that earlier audit score",
                active_last=self.site_a1,
            )

        self.assertTrue(captured)
        sys_prompt = captured[0]["messages"][0]["content"]
        self.assertIn("conversation_summary", sys_prompt)
        self.assertIn("memories", sys_prompt)
        self.assertIn("NOT measured site data", sys_prompt)
        self.assertIn("increase leads", sys_prompt)
        self.assertIn("direct", sys_prompt)
        self.assertIn("SUMMARY_SEED_01", sys_prompt)
        # Must NOT leak other site's or other tenant's memories
        self.assertNotIn("beta only", sys_prompt)
        self.assertNotIn("must never leak", sys_prompt)

        # Grounded explanation using score from conversation_summary was allowed (not blocked)
        self.assertIn("72/100", self._text(resp))
        self.assertNotIn("framing_blocked", resp.telemetry)

        # Confirm agent.MAX_HISTORY_TURNS and MAX_TURN_CHARS raised
        self.assertEqual(agent.MAX_HISTORY_TURNS, 20)
        self.assertEqual(agent.MAX_TURN_CHARS, 1200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
