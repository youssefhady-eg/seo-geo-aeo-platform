"""Batch 10.6 synthetic tests: conversational boundary, last_reply_meta and meta coherence."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psycopg2
from fastapi.testclient import TestClient
from psycopg2.extras import Json

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import correlate, llm_orchestrator
from worker.app import app
from worker.bot import state

INVISIBLE = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"


class BotBatch106Tests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9909000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot106-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cls.chat = 9907000000302
            cls.tg = 9907000000303
            cls.domain = f"alpha-shop-{cls.suffix}.example"
            cls.domain_two = f"beta-saas-{cls.suffix}.example"
            def add_site(domain, aliases):
                cur.execute(
                    """
                    INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                    VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true) RETURNING site_id
                    """,
                    (cls.tenant_id, domain, cls.chat, json.dumps({"pricing_path": "/pricing", "aliases": aliases})),
                )
                return str(cur.fetchone()[0])
            cls.site_id = add_site(cls.domain, ["ألفا", "alpha"])
            cls.site_two = add_site(cls.domain_two, ["بيتا", "beta"])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s, %s, %s, %s, 'admin', true, false) RETURNING user_id
                """,
                (cls.tenant_id, cls.tg, cls.chat, f"bot106-{cls.suffix}@example.test"),
            )
            cls.user_id = str(cur.fetchone()[0])
            for sid in (cls.site_id, cls.site_two):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                    (cls.user_id, sid),
                )
            sparse_payload = {
                "domain": cls.domain,
                "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{cls.domain}/"},
                "problems": ["Homepage raw HTML has only 22 characters of text."],
                "unverified_probes": [], "could_not_fetch": [],
                "js_shell_suspected": True,
                "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
                "llms_txt": {"status": 404, "present": False, "unverified": False},
                "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            }
            cur.execute(
                "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) VALUES (%s, 'live_openaeo', %s::jsonb, %s::jsonb)",
                (cls.site_id, json.dumps(sparse_payload), json.dumps(correlate.compact_openaeo_summary(sparse_payload))),
            )
        cls.client = TestClient(app)
        cls.headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (cls.chat,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id=%s", (cls.chat,))
            cur.execute("DELETE FROM audit_requests WHERE user_id=%s::uuid", (cls.user_id,))
            cur.execute("DELETE FROM user_site_access WHERE user_id=%s::uuid", (cls.user_id,))
            cur.execute("DELETE FROM tenants WHERE tenant_id=%s::uuid", (cls.tenant_id,))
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
            cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (self.chat,))

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (self.chat,))

    @classmethod
    def _next_update(cls) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        cls._dedupe_keys.add(f"fx:{uid}")
        return uid

    def _msg(self, text: str, update_id: int | None = None) -> dict:
        uid = update_id if update_id is not None else self._next_update()
        return {
            "update_id": uid,
            "source": "fixture",
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": self.tg, "first_name": "Fixture"},
                "chat": {"id": self.chat, "type": "private"},
                "date": int(time.time()),
                "text": text,
            },
        }

    def _post(self, payload: dict) -> dict:
        resp = self.client.post("/bot/handle", headers=self.headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        return resp.json()

    @staticmethod
    def _text(resp: dict) -> str:
        return "\n".join(str(c.get("text", "")) for c in (resp.get("reply_chunks") or []))

    @staticmethod
    def _site_pick_buttons(resp: dict) -> list[str]:
        markup = (resp.get("reply_chunks") or [{}])[-1].get("reply_markup") or {}
        return [
            b.get("callback_data") for row in (markup.get("inline_keyboard") or []) for b in row
            if isinstance(b.get("callback_data"), str) and b["callback_data"].startswith("site_pick:")
        ]

    def _set_active_site(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at) VALUES (%s,%s,%s::uuid,NOW()) "
                "ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()",
                (self.chat, self.tg, self.site_id),
            )

    def _session_mode(self) -> str:
        session = state.get_session(self.conn, self.chat, self.tg)
        return str((session or {}).get("mode") or "idle")

    # Exact 4-turn regression sequence
    def test_01_four_turn_conversational_sequence(self):
        calls = []

        def fake_complete(**kwargs):
            calls.append(kwargs)
            payload = json.loads(kwargs["messages"][1]["content"])
            intent = payload.get("intent")
            if intent == "chitchat_identity":
                return {"content": "أنا مساعد SEO/GEO/AEO للمواقع والأسئلة العامة."}
            if intent == "capabilities_help":
                if payload.get("is_capabilities_followup"):
                    return {"content": "أيوه، ممكن نبدأ بتدقيق موقع، مراجعة مشاكل SEO، أو قراءة CWV."}
                return {"content": "أقدر أساعدك في المواقع والأوامر دي."}
            if intent == "meta_about_last_reply":
                return {"content": "الرد السابق كان عن قدرات البوت وخيارات البداية، مش عن موقع محدد."}
            return {"content": "تمام، تحب نبدأ بإيه؟"}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=fake_complete):
            r1 = self._post(self._msg("تقدر تساعدني في ايه بظبط ؟"))
            r2 = self._post(self._msg("تمام انت مين بقي ؟"))
            r3 = self._post(self._msg("تفتكر ممكن اعوز منك ايه ؟"))
            r4 = self._post(self._msg("انت ليه جاوبتني بده ؟"))

        self.assertEqual(r1["telemetry"]["intent"], "capabilities_help")
        self.assertEqual(r2["telemetry"]["intent"], "chitchat_identity")
        self.assertEqual(r3["telemetry"]["intent"], "capabilities_help")
        self.assertNotEqual(r3["telemetry"]["intent"], "clarify_site")
        self.assertNotIn("لم أتعرف على موقع محدد", self._text(r3))
        self.assertEqual(self._site_pick_buttons(r3), [])
        self.assertNotIn("قدرات المساعد", self._text(r3))
        self.assertEqual(r4["telemetry"]["intent"], "meta_about_last_reply")
        self.assertNotIn("لا يوجد سياق موقع محفوظ", self._text(r4))
        self.assertNotIn("مساعد SEO/GEO/AEO", self._text(r4))
        self.assertEqual(self._site_pick_buttons(r4), [])
        self.assertGreaterEqual(len(calls), 4)
        # last_reply_meta tracks the actual latest handled reply.
        meta = state.get_last_reply_meta(self.conn, self.chat, self.tg)
        self.assertEqual(meta["intent"], "meta_about_last_reply")
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat, self.tg))
            self.assertEqual(cur.fetchone()[0], "idle")

    # Meta-complaint immediately after forced clarify_site
    def test_02_meta_after_clarify_explains_picker_without_buttons(self):
        r_clarify = self._post(self._msg("ايه اسعار براند ؟"))
        self.assertEqual(r_clarify["telemetry"]["intent"], "clarify_site")
        self.assertTrue(self._site_pick_buttons(r_clarify))
        self.assertEqual(self._session_mode(), "site_picker")
        with mock.patch.object(llm_orchestrator, "complete", side_effect=TimeoutError("timeout")):
            r_meta = self._post(self._msg("انت ليه جاوبتني بده ؟"))
        text = self._text(r_meta)
        self.assertEqual(r_meta["telemetry"]["intent"], "meta_about_last_reply")
        self.assertIn("سألك تختار موقع", text)
        self.assertNotIn("لا يوجد سياق موقع محفوظ", text)
        self.assertNotIn("مساعد SEO/GEO/AEO", text)
        self.assertEqual(self._site_pick_buttons(r_meta), [])
        self.assertEqual(self._session_mode(), "idle")
        self.assertEqual(state.get_last_reply_meta(self.conn, self.chat, self.tg)["intent"], "meta_about_last_reply")

    # Meta-complaint after a real site reply keeps site_pick buttons and exact domain
    def test_03_meta_after_site_reply_keeps_buttons(self):
        r_site = self._post(self._msg("ايه اسعار alpha؟"))
        self.assertEqual(r_site["telemetry"]["intent"], "site_qa")
        self.assertIn("الأسعار غير مقروءة في HTML الخام", self._text(r_site))
        meta = state.get_last_reply_meta(self.conn, self.chat, self.tg)
        self.assertEqual(meta["intent"], "site_qa")
        self.assertEqual(meta["domain"], self.domain)
        with mock.patch.object(llm_orchestrator, "complete", side_effect=TimeoutError("timeout")):
            r_meta = self._post(self._msg("انت ليه جاوبتني بده ؟"))
        text = self._text(r_meta)
        self.assertEqual(r_meta["telemetry"]["intent"], "meta_about_last_reply")
        self.assertIn(self.domain, text)
        self.assertIn("طابقت اسماً مستعاراً", text)
        self.assertNotIn("لا يوجد سياق موقع محفوظ", text)
        buttons = self._site_pick_buttons(r_meta)
        self.assertTrue(buttons)
        self.assertEqual(len({b.split(":", 1)[1] for b in buttons}), 2)

    # Classifier guard downgrades empty clarify/site_qa on open-ended prompt
    def test_04_classifier_guard_downgrades_empty_site_classification(self):
        classification = {
            "intent": "clarify_site",
            "reply_language": "ar",
            "topics": [],
            "explicit_entity": None,
            "uses_last_site": False,
            "asks_multi_site": False,
        }

        def fake_complete(**kwargs):
            if kwargs.get("json_mode"):
                return {"content": json.dumps(classification)}
            return {"content": "تمام، تحب نبدأ بإيه؟"}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=fake_complete):
            r = self._post(self._msg("ممكن نبدأ بإيه تاني ؟"))
        self.assertNotIn(r["telemetry"]["intent"], ("clarify_site", "site_qa"))
        self.assertNotIn("لم أتعرف على موقع محدد", self._text(r))
        self.assertEqual(self._site_pick_buttons(r), [])

    # Regression: genuine site-data request without a site still clarifies even with last_site_id
    def test_05_clarify_site_regression_with_active_last_site(self):
        self._set_active_site()
        r = self._post(self._msg("ايه اسعار براند ؟"))
        self.assertEqual(r["telemetry"]["intent"], "clarify_site")
        self.assertTrue(self._site_pick_buttons(r))
        self.assertNotIn(self.domain, self._text(r))
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat, self.tg))
            self.assertEqual(cur.fetchone()[0], self.site_id)

    # last_reply_meta preservation and non-site turns do not move last_context_meta
    def test_06_last_reply_meta_preserves_site_context(self):
        state.record_site_context(self.conn, self.chat, self.tg, self.site_id, self.domain, "alias")
        state.record_reply_meta(self.conn, self.chat, self.tg, "site_qa", reason="alias", domain=self.domain, site_id=self.site_id)
        with mock.patch.object(llm_orchestrator, "complete", return_value={"content": "أنا مساعد SEO/GEO/AEO."}):
            self._post(self._msg("مين معايا"))
        meta = state.get_last_reply_meta(self.conn, self.chat, self.tg)
        self.assertEqual(meta["intent"], "chitchat_identity")
        self.assertIsNone(meta["domain"])
        self.assertEqual(state.get_last_context_meta(self.conn, self.chat, self.tg)["domain"], self.domain)
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat, self.tg))
            self.assertEqual(cur.fetchone()[0], self.site_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)