"""Batch 10.5 synthetic tests: conversational memory, capabilities, validator, general SEO Q&A."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unittest
import uuid
from html import unescape as html_unescape
from datetime import datetime, timedelta, timezone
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
from worker.bot import composer, registry, state
from worker.bot.models import ConversationalValidator, IntentClassification, RecentTurn

INVISIBLE = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"
SENTINEL = "SENTINELPRICE987654"


class BotBatch105Tests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9908000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot105-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cls.chat_a = 9907000000202
            cls.tg_a = 9907000000102
            cls.domain = f"alpha-shop-{cls.suffix}.example"
            cls.domain_two = f"beta-saas-{cls.suffix}.example"
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true) RETURNING site_id
                """,
                (cls.tenant_id, cls.domain, cls.chat_a, json.dumps({"pricing_path": "/pricing", "aliases": ["ألفا", "alpha"]})),
            )
            cls.site_id = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true) RETURNING site_id
                """,
                (cls.tenant_id, cls.domain_two, cls.chat_a, json.dumps({"aliases": ["بيتا", "beta"]})),
            )
            cls.site_id_two = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s, %s, %s, %s, 'admin', true, false) RETURNING user_id
                """,
                (cls.tenant_id, cls.tg_a, cls.chat_a, f"bot105-{cls.suffix}@example.test"),
            )
            cls.user_id = str(cur.fetchone()[0])
            for sid in (cls.site_id, cls.site_id_two):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                    (cls.user_id, sid),
                )
            # Unique sentinel content to prove no site context/pricing rows leak into conversational prompts.
            cur.execute(
                """
                INSERT INTO site_brain_items (site_id, asset_type, language, url, slug, title, meta_description, body_text)
                VALUES (%s, 'page', 'ar', %s, 'sentinel', 'Synthetic pricing page', 'fixture',
                        %s)
                """,
                (cls.site_id, f"https://{cls.domain}/sentinel", SENTINEL),
            )
            sparse_payload = {
                "domain": cls.domain,
                "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{cls.domain}/"},
                "problems": [
                    "Homepage raw HTML has only 22 characters of text. AI crawlers that don't run JavaScript see an almost empty page."
                ],
                "unverified_probes": [], "could_not_fetch": [],
                "js_shell_suspected": True,
                "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
                "llms_txt": {"status": 404, "present": False, "unverified": False},
                "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            }
            sparse_summary = correlate.compact_openaeo_summary(sparse_payload)
            cur.execute(
                "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) VALUES (%s, 'live_openaeo', %s::jsonb, %s::jsonb)",
                (cls.site_id, json.dumps(sparse_payload), json.dumps(sparse_summary)),
            )
        cls.client = TestClient(app)
        cls.auth_headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            chats = [cls.chat_a]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM audit_requests WHERE user_id = %s::uuid", (cls.user_id,))
            cur.execute("DELETE FROM user_site_access WHERE user_id = %s::uuid", (cls.user_id,))
            cur.execute("DELETE FROM tenants WHERE tenant_id = %s::uuid", (cls.tenant_id,))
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
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = %s", (self.chat_a,))

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = %s", (self.chat_a,))

    @classmethod
    def _next_update(cls) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        cls._dedupe_keys.add(f"fx:{uid}")
        return uid

    def _msg(self, text: str, *, source="fixture", update_id=None):
        uid = update_id if update_id is not None else self._next_update()
        return {
            "update_id": uid,
            "source": source,
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": self.tg_a, "first_name": "Fixture"},
                "chat": {"id": self.chat_a, "type": "private"},
                "date": int(time.time()),
                "text": text,
            },
        }

    def _post_handle(self, payload: dict) -> dict:
        resp = self.client.post("/bot/handle", headers=self.auth_headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        return resp.json()

    @staticmethod
    def _text(resp: dict) -> str:
        return "\n".join(c.get("text", "") for c in resp.get("reply_chunks") or [])

    # 1. ConversationalValidator contract
    def test_01_conversational_validator_contract(self):
        v = ConversationalValidator(permitted_domains=[self.domain], intent="general_seo_qa")
        self.assertTrue(v.validate("Good LCP is under 2.5s (2500 ms), INP 200-500 ms, CLS 0.1."))
        self.assertTrue(v.validate("Check /robots.txt, /sitemap.xml, /llms.txt and SEO/GEO/AEO."))
        self.assertTrue(v.validate(f"See https://{self.domain}/health for details."))
        self.assertTrue(v.validate("Send /help or /health example.com."))
        self.assertFalse(v.validate("Use /notacommand to continue."))
        self.assertFalse(v.validate("Use /fakecmd to continue."))
        self.assertFalse(v.validate("The plan costs EGP 123456."))
        self.assertFalse(v.validate("Only $5 per month."))
        self.assertFalse(v.validate("Only $20 per month."))
        self.assertFalse(v.validate("السعر 12 جنيه أو 3 ريال."))
        self.assertFalse(v.validate("السعر 100 جنيه فقط."))
        self.assertFalse(v.validate(f"{self.domain} scored 87/100 with P0 issues."))
        self.assertFalse(v.validate(f"{self.domain} has a fabricated score of 91/100."))
        self.assertFalse(v.validate(f"{self.domain} has 3 issues and P1 severity."))
        self.assertTrue(v.validate("See /llms.txt and SEO/GEO/AEO ratios."))
        self.assertFalse(v.validate("GEO تعني الجغرافيا."))
        self.assertFalse(v.validate("AEO = Automated Experience Optimization."))
        self.assertFalse(v.validate("AEO هي الأتمتة."))
        self.assertEqual(v.check("GEO تعني الجغرافيا."), "terminology_mistranslation")
        self.assertTrue(v.validate("SEO = Search Engine Optimization, GEO = Generative Engine Optimization, AEO = Answer Engine Optimization."))
        self.assertFalse(v.validate("x" * 1201))
        self.assertTrue(v.validate("x" * 1200))
        self.assertTrue(ConversationalValidator.validate("Plain educational answer about canonical tags."))
        self.assertEqual(ConversationalValidator(permitted_domains=[self.domain]).check(f"{self.domain} 90/100"), "site_metric_fabrication")
        rt = RecentTurn(role="user", text="hi", intent="chitchat_identity", ts="2026-01-01T00:00:00+00:00")
        self.assertEqual(rt.role, "user")

    # 2. Registry capability catalog and summaries derive from all 20 commands
    def test_02_capability_catalog_and_summary(self):
        catalog = registry.capability_catalog()
        groups = [g["group"] for g in catalog]
        for name in ("Sites & Onboarding", "Audits & Health", "Sync & Research", "Drafting & Publishing", "Undo & Status"):
            self.assertIn(name, groups)
        names = [c["name"] for g in catalog for c in (g.get("commands") or [])]
        self.assertEqual(sorted(names), sorted(registry.command_names()))
        self.assertEqual(len(names), 20)
        en = registry.capability_summary("en")
        ar = registry.capability_summary("ar")
        en_plain = html_unescape(en)
        for name in registry.command_names():
            self.assertIn(f"/{name}", en)
            self.assertIn(f"/{name}", ar)
        self.assertIn("Natural-language site Q&A", en_plain)
        self.assertIn("General SEO/GEO/AEO Q&A", en_plain)
        self.assertLessEqual(len(en), 1200)
        self.assertLessEqual(len(ar), 1200)
        self.assertTrue(all(not any(ch in code for ch in INVISIBLE) for code in re.findall(r"<code[^>]*>(.*?)</code>", en, flags=re.S)))

    # 3. Recent-turn state storage and payload preservation
    def test_03_recent_turns_state_preservation(self):
        state.set_session_mode(self.conn, self.chat_a, self.tg_a, "site_picker", step="pick", payload={"kind": "qa", "raw_text": "x"})
        state.record_site_context(self.conn, self.chat_a, self.tg_a, self.site_id, self.domain, "site_picker")
        state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "user", "<b>Hello</b>\u200b", intent="chitchat_identity")
        state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "assistant", f"<code>/help</code> {SENTINEL}", intent="chitchat_identity", max_chars=40)
        turns = state.get_recent_turns(self.conn, self.chat_a, self.tg_a)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["text"], "Hello")
        self.assertEqual(turns[1]["role"], "assistant")
        self.assertNotIn("<", turns[1]["text"])
        self.assertLessEqual(len(turns[1]["text"]), 40)
        self.assertFalse(any(ch in turns[0]["text"] for ch in INVISIBLE))
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode, step, payload FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            mode, step, payload = cur.fetchone()
        self.assertEqual((mode, step), ("site_picker", "pick"))
        self.assertEqual(payload["kind"], "qa")
        self.assertEqual(payload["last_context_meta"]["reason"], "site_picker")
        self.assertEqual(len(payload["recent_turns"]), 2)
        for i in range(8):
            state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "user", f"turn-{i}")
        turns = state.get_recent_turns(self.conn, self.chat_a, self.tg_a)
        self.assertEqual(len(turns), 6)
        self.assertEqual(turns[-1]["text"], "turn-7")
        state.set_session_mode(self.conn, self.chat_a, self.tg_a, "await_arg", step="health", payload={"telegram_user_id": self.tg_a})
        with self.conn.cursor() as cur:
            cur.execute("SELECT payload FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            payload = cur.fetchone()[0]
        self.assertEqual(len(payload["recent_turns"]), 6)
        self.assertIn("last_context_meta", payload)
        state.clear_session_mode(self.conn, self.chat_a, self.tg_a)
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode, payload FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            mode, payload = cur.fetchone()
        self.assertEqual(mode, "idle")
        self.assertEqual(len(payload["recent_turns"]), 6)
        self.assertIn("last_context_meta", payload)
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE bot_sessions SET payload = jsonb_set(payload, '{recent_turns}', %s::jsonb) WHERE chat_id=%s AND telegram_user_id=%s",
                (json.dumps([{"role": "user", "text": "old", "intent": None, "ts": old_ts}]), self.chat_a, self.tg_a),
            )
        self.assertEqual(state.get_recent_turns(self.conn, self.chat_a, self.tg_a), [])
        with self.assertRaises(ValueError):
            state.append_recent_turn(self.conn, self.chat_a, self.tg_a, "system", "bad")

    # 4. Identity, capabilities, and short follow-up stay distinct and use recent turns
    def test_04_identity_capabilities_followup(self):
        calls = []

        def fake_complete(**kwargs):
            calls.append(kwargs)
            payload = json.loads(kwargs["messages"][1]["content"])
            intent = payload.get("intent")
            if intent == "chitchat_identity":
                return {"content": "IDENTITY_REPLY: أنا مساعد المواقع."}
            if payload.get("user_text", "").startswith("بس كده"):
                return {"content": "FOLLOWUP_REPLY: لسه فيه قدرات تانية كتير."}
            return {"content": "CAPABILITIES_REPLY: أقدر أساعدك في المواقع والأوامر."}

        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at) VALUES (%s,%s,%s::uuid,NOW()) "
                "ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()",
                (self.chat_a, self.tg_a, self.site_id),
            )
        with mock.patch.object(llm_orchestrator, "complete", side_effect=fake_complete):
            r1 = self._post_handle(self._msg("مين معايا"))
            r2 = self._post_handle(self._msg("تقدر تساعدني في ايه"))
            r3 = self._post_handle(self._msg("بس كده ؟"))
        t1, t2, t3 = self._text(r1), self._text(r2), self._text(r3)
        self.assertEqual(r1["telemetry"]["intent"], "chitchat_identity")
        self.assertIn("IDENTITY_REPLY", t1)
        self.assertIn("/help", t1)
        self.assertNotEqual(t1, t2)
        self.assertEqual(r2["telemetry"]["intent"], "capabilities_help")
        self.assertIn("CAPABILITIES_REPLY", t2)
        self.assertIn("قدرات المساعد", t2)
        self.assertIn("المواقع والإعداد", t2)
        self.assertEqual(r3["telemetry"]["intent"], "capabilities_help")
        self.assertIn("FOLLOWUP_REPLY", t3)
        self.assertNotIn("قدرات المساعد", t3)
        self.assertNotIn("المواقع والإعداد", t3)
        self.assertNotEqual(t3, t1)
        self.assertNotEqual(t3, t2)
        self.assertGreaterEqual(len(calls), 3)
        for kwargs in calls:
            self.assertEqual(kwargs.get("workflow"), "wf09_bot_chat")
            self.assertEqual(kwargs.get("temperature"), 0.4)
            self.assertEqual(kwargs.get("max_tokens"), 600)
            self.assertIs(kwargs.get("json_mode"), False)
            self.assertNotIn(self.site_id, json.dumps(kwargs))
            self.assertNotIn(SENTINEL, json.dumps(kwargs))
        cap_payload = json.loads(calls[1]["messages"][1]["content"])
        self.assertEqual(cap_payload["intent"], "capabilities_help")
        self.assertIn("capability_catalog", cap_payload)
        self.assertIn("Sites & Onboarding", json.dumps(cap_payload["capability_catalog"]))
        self.assertTrue(cap_payload["recent_turns"])
        follow_payload = json.loads(calls[2]["messages"][1]["content"])
        self.assertIn("capabilities_help", json.dumps(follow_payload["recent_turns"]))
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone()[0], self.site_id)
        turns = state.get_recent_turns(self.conn, self.chat_a, self.tg_a)
        self.assertEqual(len(turns), 6)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "user", "assistant", "user", "assistant"])

    # 5. General SEO Q&A accepts educational thresholds; invalid/timeout fallback safely
    def test_05_general_seo_qa_validation_and_fallback(self):
        calls = []

        def valid_complete(**kwargs):
            calls.append(kwargs)
            return {"content": "A good LCP is under 2.5s (2500 ms), INP 200-500 ms, and CLS 0.1 or lower."}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=valid_complete):
            r = self._post_handle(self._msg("What is a good LCP?"))
        text = self._text(r)
        self.assertEqual(r["telemetry"]["intent"], "general_seo_qa")
        self.assertEqual(r["telemetry"]["intent_source"], "deterministic")
        self.assertIn("2.5s", text)
        self.assertIn("2500 ms", text)
        self.assertFalse(r["telemetry"].get("conversational_fallback"))
        self.assertNotIn(SENTINEL, json.dumps(calls))
        self.assertNotIn(self.site_id, json.dumps(calls))

        with mock.patch.object(llm_orchestrator, "complete", return_value={"content": "Use /bogus to fix it."}):
            r_bad = self._post_handle(self._msg("How do I improve Core Web Vitals?"))
        self.assertEqual(r_bad["telemetry"]["intent"], "general_seo_qa")
        self.assertTrue(r_bad["telemetry"].get("conversational_fallback"))
        self.assertTrue(str(r_bad["telemetry"].get("validation_error") or "").startswith("unknown_command:"))
        self.assertNotIn("/bogus", self._text(r_bad))
        self.assertIn("/help", self._text(r_bad))

        with mock.patch.object(llm_orchestrator, "complete", side_effect=TimeoutError("timeout")):
            r_to = self._post_handle(self._msg("What is schema markup?"))
        self.assertEqual(r_to["telemetry"]["intent"], "general_seo_qa")
        self.assertTrue(r_to["telemetry"].get("conversational_fallback"))
        self.assertEqual(r_to["telemetry"].get("llm_error"), "TimeoutError")
        self.assertIn("/help", self._text(r_to))

    # 6. Meta context explanation uses only domain/reason and rejects fabricated site metrics
    def test_06_meta_context_validation_and_buttons(self):
        state.record_site_context(self.conn, self.chat_a, self.tg_a, self.site_id, self.domain, "site_picker")
        calls = []

        def bad_meta(**kwargs):
            calls.append(kwargs)
            return {"content": f"{self.domain} scored 92/100 with P0 issues."}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=bad_meta):
            r = self._post_handle(self._msg("انت ليه جاوبت بالموقع ده وانا مسألتش عنه ؟"))
        text = self._text(r)
        self.assertEqual(r["telemetry"]["intent"], "meta_about_last_reply")
        self.assertIn(self.domain, text)
        self.assertIn("اخترته من قائمة المواقع", text)
        self.assertNotIn("92/100", text)
        self.assertTrue(r["telemetry"].get("conversational_fallback"))
        self.assertEqual(r["telemetry"].get("validation_error"), "site_metric_fabrication")
        payload = json.loads(calls[0]["messages"][1]["content"])
        self.assertEqual(payload["last_context_meta"], {"domain": self.domain, "reason": "site_picker"})
        self.assertNotIn("site_id", payload["last_context_meta"])
        self.assertNotIn(self.site_id, json.dumps(calls))
        markup = (r["reply_chunks"] or [{}])[-1].get("reply_markup") or {}
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
        picked = {cb.split(":", 1)[1] for cb in cbs if cb and cb.startswith("site_pick:")}
        self.assertEqual(picked, {self.site_id, self.site_id_two})

        def valid_meta(**kwargs):
            calls.append(kwargs)
            return {"content": f"You selected {self.domain} from the site picker."}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=valid_meta):
            r2 = self._post_handle(self._msg("why did you answer about that site?"))
        self.assertEqual(r2["telemetry"]["intent"], "meta_about_last_reply")
        self.assertEqual(r2["telemetry"]["reply_language"], "en")
        self.assertIn(self.domain, self._text(r2))
        self.assertIn("selected it from the site picker", self._text(r2))

    # 7. Out-of-scope fallback keeps help pointer and never dumps site data
    def test_07_out_of_scope_and_cleanup(self):
        with mock.patch.object(llm_orchestrator, "complete", side_effect=TimeoutError("timeout")):
            r = self._post_handle(self._msg("ممكن نتكلم شوية؟"))
        self.assertEqual(r["telemetry"]["intent"], "out_of_scope")
        self.assertTrue(r["telemetry"].get("llm_fallback"))
        self.assertIn("/help", self._text(r))
        self.assertNotIn(self.domain, self._text(r))
        self.assertNotIn("<b>الأسعار</b>", self._text(r))
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM bot_sessions WHERE chat_id=%s", (self.chat_a,))
            self.assertGreaterEqual(cur.fetchone()[0], 0)

    # 8. All 5 conversational intents have distinct deterministic fallbacks on 429/timeout/validation failure
    def test_08_distinct_fallbacks_for_five_intents(self):
        intents = [
            "chitchat_identity", "capabilities_help", "general_seo_qa",
            "meta_about_last_reply", "out_of_scope",
        ]
        meta = {"domain": self.domain, "reason": "site_picker"}
        fallback_texts: dict[str, str] = {}
        for intent in intents:
            for exc in (llm_orchestrator.TokenCapExceededError("429"), TimeoutError("timeout")):
                def boom(**kwargs):
                    raise exc
                text, info = composer.compose_conversational_reply(
                    intent, "question", "ar",
                    recent_turns=[], last_context_meta=meta,
                    permitted_domains=[self.domain], llm_complete=boom,
                )
                self.assertTrue(info.get("conversational_fallback"), (intent, info))
                self.assertTrue(info.get("fallback"))
                self.assertEqual(info.get("source"), "fallback")
                if intent != "meta_about_last_reply":
                    self.assertIn("/help", text)
                self.assertTrue(all(not any(ch in code for ch in INVISIBLE) for code in re.findall(r"<code[^>]*>(.*?)</code>", text, flags=re.S)))
                if intent == "meta_about_last_reply":
                    self.assertIn(self.domain, text)
                    self.assertIn("اخترته من قائمة المواقع", text)
                if intent == "capabilities_help":
                    self.assertIn("/sites", text)
                    self.assertIn("SEO/GEO/AEO", text)
                fallback_texts.setdefault(intent, text)
        self.assertEqual(len(fallback_texts), 5)
        self.assertEqual(len(set(fallback_texts.values())), 5)
        bad_text, bad_info = composer.compose_conversational_reply(
            "general_seo_qa", "question", "en",
            recent_turns=[], last_context_meta=None, permitted_domains=[self.domain],
            llm_complete=lambda **kwargs: {"content": "Use /fakecmd now."},
        )
        self.assertTrue(bad_info.get("conversational_fallback"))
        self.assertTrue(str(bad_info.get("validation_error") or "").startswith("unknown_command:"))
        self.assertNotIn("/fakecmd", bad_text)

    # 9. General SEO Q&A precedence with active last_site_id (Arabic + English)
    def test_09_general_seo_qa_active_last_site_precedence(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at) VALUES (%s,%s,%s::uuid,NOW()) "
                "ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()",
                (self.chat_a, self.tg_a, self.site_id),
            )

        def fake_complete(**kwargs):
            payload = json.loads(kwargs["messages"][1]["content"])
            if payload.get("reply_language") == "ar":
                return {"content": "LCP في المختبر أقل من 2.5s، وINP في الحقل 200-500 ms، وCLS 0.1."}
            return {"content": "AEO optimizes answers for answer engines; LCP 2.5s, INP 200-500 ms, CLS 0.1."}

        with mock.patch.object(llm_orchestrator, "complete", side_effect=fake_complete):
            r_ar = self._post_handle(self._msg("الفرق بين lab LCP و CrUX INP ايه ؟"))
            r_ar2 = self._post_handle(self._msg("يعني ايه AEO؟"))
            r_en = self._post_handle(self._msg("What is AEO and why does a JS shell hurt it?"))
        for resp, lang in ((r_ar, "ar"), (r_ar2, "ar"), (r_en, "en")):
            self.assertEqual(resp["telemetry"]["intent"], "general_seo_qa")
            self.assertEqual(resp["telemetry"]["intent_source"], "deterministic")
            self.assertEqual(resp["telemetry"]["reply_language"], lang)
            self.assertNotIn("<b>الأسعار</b>", self._text(resp))
            self.assertNotIn("<b>Prices</b>", self._text(resp))
            self.assertNotIn("Site Brain Q&amp;A", self._text(resp))
            self.assertNotIn("استعلام الموقع", self._text(resp))
            with self.conn.cursor() as cur:
                cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
                self.assertEqual(cur.fetchone()[0], self.site_id)

    # 10. clarify_site + site_qa_followup regressions with active last_site_id
    def test_10_clarify_and_followup_regressions(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at) VALUES (%s,%s,%s::uuid,NOW()) "
                "ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()",
                (self.chat_a, self.tg_a, self.site_id),
            )
        r_clarify = self._post_handle(self._msg("ايه اسعار براند ؟"))
        self.assertEqual(r_clarify["telemetry"]["intent"], "clarify_site")
        self.assertEqual(r_clarify["telemetry"]["reply_language"], "ar")
        self.assertNotIn(self.domain, self._text(r_clarify))
        markup = (r_clarify["reply_chunks"] or [{}])[-1].get("reply_markup") or {}
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
        picked = {cb.split(":", 1)[1] for cb in cbs if cb and cb.startswith("site_pick:")}
        self.assertEqual(picked, {self.site_id, self.site_id_two})
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone()[0], self.site_id)
        r_price = self._post_handle(self._msg("ايه اسعار alpha؟"))
        self.assertEqual(r_price["telemetry"]["intent"], "site_qa")
        self.assertIn("الأسعار غير مقروءة في HTML الخام", self._text(r_price))
        r_follow = self._post_handle(self._msg("ازاي مفيش اسعار ؟"))
        self.assertEqual(r_follow["telemetry"]["intent"], "site_qa_followup")
        self.assertEqual(r_follow["telemetry"]["topics"], ["prices"])
        self.assertEqual(r_follow["telemetry"]["reply_language"], "ar")
        self.assertIn("الأسعار غير مقروءة في HTML الخام", self._text(r_follow))
        self.assertNotIn("Measured Issues", self._text(r_follow))
        self.assertNotIn("Action Plan", self._text(r_follow))
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone()[0], self.site_id)

    # 11. Telegram HTML safety: Markdown stripped, HTML escaped, commands/domains use code_chip
    def test_11_conversational_html_safety(self):
        raw = f"### Heading\n**Bold** and `code` <script>x</script> see /health and {self.domain}."
        with mock.patch.object(llm_orchestrator, "complete", return_value={"content": raw, "model_used": "fixture-model"}):
            r = self._post_handle(self._msg("What is AEO?"))
        text = self._text(r)
        self.assertEqual(r["telemetry"]["intent"], "general_seo_qa")
        self.assertEqual(r["telemetry"].get("model_used"), "fixture-model")
        self.assertNotIn("**", text)
        self.assertNotIn("##", text)
        self.assertNotIn("`", text)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", text)
        self.assertNotIn("<script>", text)
        codes = re.findall(r"<code[^>]*>(.*?)</code>", text, flags=re.S)
        self.assertIn("/health", codes)
        self.assertIn(self.domain, codes)
        for code in codes:
            self.assertFalse(any(ch in code for ch in INVISIBLE))
        formatted = composer._format_llm_conversational_html(raw, tuple(registry.command_names()), [self.domain])
        self.assertIn("\u2066<code>/health</code>\u2069", formatted)
        self.assertIn(f"\u2066<code>{self.domain}</code>\u2069", formatted)

    # 12. Terminology guard rejects acronym mistranslations and falls back cleanly
    def test_12_terminology_guard_and_fallback(self):
        v = ConversationalValidator(permitted_domains=[self.domain], intent="general_seo_qa")
        for bad in ("GEO تعني الجغرافيا.", "AEO = Automated Experience Optimization."):
            self.assertFalse(v.validate(bad))
            self.assertEqual(v.check(bad), "terminology_mistranslation")
            text, info = composer.compose_conversational_reply(
                "general_seo_qa", "What is AEO?", "en",
                recent_turns=[], last_context_meta=None, permitted_domains=[self.domain],
                llm_complete=lambda **kwargs: {"content": bad, "model_used": "fixture-model"},
            )
            self.assertTrue(info.get("conversational_fallback"))
            self.assertEqual(info.get("validation_error"), "terminology_mistranslation")
            self.assertNotIn("الجغرافيا", text)
            self.assertNotIn("Automated Experience Optimization", text)
            self.assertIn("SEO/GEO/AEO", text)
        good = "SEO = Search Engine Optimization; GEO = Generative Engine Optimization; AEO = Answer Engine Optimization."
        self.assertTrue(v.validate(good))

    # 13. capabilities_help follow-up must not repeat intro/capability_summary; distinct fallback
    def test_13_capabilities_followup_no_repeat(self):
        prev_turns = [
            {"role": "user", "text": "تقدر تساعدني في ايه", "intent": "capabilities_help", "ts": "2026-01-01T00:00:00+00:00"},
            {"role": "assistant", "text": "lead\n" + registry.capability_summary("ar"), "intent": "capabilities_help", "ts": "2026-01-01T00:00:01+00:00"},
        ]
        first_text, first_info = composer.compose_conversational_reply(
            "capabilities_help", "تقدر تساعدني في ايه", "ar", recent_turns=[],
            llm_complete=lambda **kwargs: {"content": "أقدر أساعدك في المواقع والأوامر."},
        )
        self.assertFalse(first_info.get("is_capabilities_followup"))
        self.assertIn("قدرات المساعد", first_text)
        self.assertIn("المواقع والإعداد", first_text)
        self.assertEqual(first_text.count("قدرات المساعد"), 1)

        follow_text, follow_info = composer.compose_conversational_reply(
            "capabilities_help", "بس كده ؟", "ar", recent_turns=prev_turns,
            llm_complete=lambda **kwargs: {"content": "أيوه، كمان فيه تدقيق تلقائي وSite Brain Q&A وبحث كلمات مفتاحية مع تراجع."},
        )
        self.assertTrue(follow_info.get("is_capabilities_followup"))
        self.assertFalse(follow_info.get("conversational_fallback"))
        self.assertIn("تدقيق", follow_text)
        self.assertNotIn("قدرات المساعد", follow_text)
        self.assertNotIn("المواقع والإعداد", follow_text)
        self.assertNotIn(registry.capability_summary("ar"), follow_text)
        self.assertNotEqual(first_text, follow_text)

        dump_text, dump_info = composer.compose_conversational_reply(
            "capabilities_help", "بس كده ؟", "ar", recent_turns=prev_turns,
            llm_complete=lambda **kwargs: {"content": registry.capability_summary("ar")},
        )
        self.assertTrue(dump_info.get("conversational_fallback"))
        self.assertEqual(dump_info.get("validation_error"), "repeated_capability_summary")
        self.assertNotIn("قدرات المساعد", dump_text)
        self.assertNotIn("المواقع والإعداد", dump_text)

        def boom(**kwargs):
            raise TimeoutError("timeout")

        fb_text, fb_info = composer.compose_conversational_reply(
            "capabilities_help", "بس كده ؟", "ar", recent_turns=prev_turns, llm_complete=boom,
        )
        self.assertTrue(fb_info.get("conversational_fallback"))
        self.assertTrue(fb_info.get("is_capabilities_followup"))
        self.assertIn("OpenAEO", fb_text)
        self.assertIn("Site Brain", fb_text)
        self.assertIn("تراجع", fb_text)
        self.assertNotIn("قدرات المساعد", fb_text)
        self.assertNotIn("المواقع والإعداد", fb_text)
        self.assertNotEqual(fb_text, first_text)
        self.assertNotEqual(fb_text, follow_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
