"""Batch 10.4 synthetic tests: intent gate, language/topic-scoped QA, deterministic output."""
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
from worker.bot import composer, repo, state

INVISIBLE = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"


def _inside_code(text: str) -> list[str]:
    return re.findall(r"<code\b[^>]*>(.*?)</code>", text or "", flags=re.S | re.I)


class BotBatch104Tests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9906000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot104-a-{cls.suffix}",))
            cls.tenant_a = str(cur.fetchone()[0])
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot104-b-{cls.suffix}",))
            cls.tenant_b = str(cur.fetchone()[0])
            cls.chat_a = 9906000000202
            cls.tg_a = 9906000000102
            cls.chat_b = 9906000000203
            cls.tg_b = 9906000000103

            def add_site(tenant_id, domain, market):
                cur.execute(
                    """
                    INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                    VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true)
                    RETURNING site_id
                    """,
                    (tenant_id, domain, cls.chat_a, json.dumps(market)),
                )
                return str(cur.fetchone()[0])

            cls.alpha_domain = f"alpha-shop-{cls.suffix}.example"
            cls.beta_domain = f"beta-saas-{cls.suffix}.example"
            cls.gamma_domain = f"gamma-media-{cls.suffix}.example"
            cls.other_domain = f"delta-other-{cls.suffix}.example"
            cls.alpha_id = add_site(cls.tenant_a, cls.alpha_domain, {"pricing_path": "/pricing", "aliases": ["ألفا", "alpha"]})
            cls.beta_id = add_site(cls.tenant_a, cls.beta_domain, {"pricing_path": "/pricing", "aliases": ["بيتا", "beta"]})
            cls.gamma_id = add_site(cls.tenant_a, cls.gamma_domain, {"pricing_path": "/pricing", "aliases": ["جاما", "gamma"]})
            cls.other_id = add_site(cls.tenant_b, cls.other_domain, {"aliases": ["otherbrand"]})

            def add_user(tenant_id, tg_id, chat_id, email):
                cur.execute(
                    """
                    INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                    VALUES (%s, %s, %s, %s, 'admin', true, false)
                    RETURNING user_id
                    """,
                    (tenant_id, tg_id, chat_id, email),
                )
                return str(cur.fetchone()[0])

            cls.user_a = add_user(cls.tenant_a, cls.tg_a, cls.chat_a, f"bot104-a-{cls.suffix}@example.test")
            cls.user_b = add_user(cls.tenant_b, cls.tg_b, cls.chat_b, f"bot104-b-{cls.suffix}@example.test")
            for sid in (cls.alpha_id, cls.beta_id, cls.gamma_id):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                    (cls.user_a, sid),
                )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                (cls.user_b, cls.other_id),
            )

            # Sparse JS-shell site (synthetic) with a legacy SoftwareApplication problem string.
            sparse_payload = {
                "domain": cls.alpha_domain,
                "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{cls.alpha_domain}/"},
                "problems": [
                    "Homepage raw HTML has only 22 characters of text. AI crawlers that don't run JavaScript see an almost empty page.",
                    "No JSON-LD schema on the homepage (Organization / SoftwareApplication).",
                ],
                "unverified_probes": [], "could_not_fetch": [],
                "js_shell_suspected": True,
                "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
                "llms_txt": {"status": 404, "present": False, "unverified": False},
                "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            }
            sparse_summary = correlate.compact_openaeo_summary(sparse_payload)
            for sid in (cls.alpha_id, cls.gamma_id):
                cur.execute(
                    "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) VALUES (%s, 'live_openaeo', %s::jsonb, %s::jsonb)",
                    (sid, json.dumps(sparse_payload), json.dumps(sparse_summary)),
                )

            # Populated synthetic site: pricing rows + weekly_audit_reports CWV lab/CrUX split.
            cur.execute(
                """
                INSERT INTO site_brain_items (site_id, asset_type, language, url, slug, title, meta_description, body_text)
                VALUES (%s, 'page', 'ar', %s, 'plans', 'الخطط والأسعار', 'خطط الأسعار',
                        'الخطة الأساسية 100 EGP، الخطة الاحترافية 200 EGP، الخطة المتقدمة 300 EGP')
                """,
                (cls.beta_id, f"https://{cls.beta_domain}/pricing"),
            )
            cur.execute(
                """
                INSERT INTO weekly_audit_reports (site_id, cwv_performance_score, cwv_lcp_ms, cwv_cls, aeo_score, findings)
                VALUES (%s, 65, 4200, 0.02, 80, %s::jsonb)
                """,
                (cls.beta_id, json.dumps({
                    "cwv": {
                        "lcp_ms": 4200, "cls": 0.02, "lcp_source": "lab", "psi_status": "ok",
                        "lab": {"lcp_ms": 4200, "inp_ms": None, "cls": 0.02, "tbt_ms": 150, "ttfb_ms": 50, "perf": 65},
                        "crux": {"lcp_ms": 2600, "inp_ms": 360, "cls": 0.03, "inp_status": "ok", "overall_category": "AVERAGE"},
                    }
                })),
            )
        cls.client = TestClient(app)
        cls.auth_headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            chats = [cls.chat_a, cls.chat_b]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM audit_requests WHERE user_id IN (%s::uuid, %s::uuid)", (cls.user_a, cls.user_b))
            cur.execute("DELETE FROM user_site_access WHERE user_id IN (%s::uuid, %s::uuid)", (cls.user_a, cls.user_b))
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
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", ([self.chat_a, self.chat_b],))

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", ([self.chat_a, self.chat_b],))

    @classmethod
    def _next_update(cls, source: str = "fixture") -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        prefix = {"telegram": "tg", "shadow": "sh", "fixture": "fx"}[source]
        cls._dedupe_keys.add(f"{prefix}:{uid}")
        return uid

    def _msg(self, text: str, *, source="fixture", tg=None, chat=None, update_id=None):
        uid = update_id if update_id is not None else self._next_update(source)
        return {
            "update_id": uid,
            "source": source,
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": tg or self.tg_a, "first_name": "Fixture"},
                "chat": {"id": chat or self.chat_a, "type": "private"},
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

    def _set_last_alpha(self):
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at)
                VALUES (%s, %s, %s::uuid, NOW())
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()
                """,
                (self.chat_a, self.tg_a, self.alpha_id),
            )

    # 1. identity question with last_site_id set -> short Arabic, no site dump, last_site untouched
    def test_01_identity_arabic_with_last_site(self):
        self._set_last_alpha()
        resp = self._post_handle(self._msg("مين معايا"))
        text = self._text(resp)
        self.assertEqual(resp.get("telemetry", {}).get("intent"), "chitchat_identity")
        self.assertEqual(resp.get("telemetry", {}).get("reply_language"), "ar")
        self.assertIn("/help", text)
        self.assertNotIn(self.alpha_domain, text)
        self.assertNotIn("<b>الأسعار</b>", text)
        self.assertNotIn("<b>المشاكل المقاسة", text)
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone()[0], self.alpha_id)
        for code in _inside_code(text):
            self.assertFalse(any(ch in code for ch in INVISIBLE))

    # 2. meta complaint -> exact domain + reason + site_pick buttons, no repeated report
    def test_02_meta_complaint_explains_context(self):
        state.record_site_context(self.conn, self.chat_a, self.tg_a, self.alpha_id, self.alpha_domain, "site_picker")
        resp = self._post_handle(self._msg("انت ليه جاوبت بالموقع ده وانا مسألتش عنه ؟"))
        text = self._text(resp)
        self.assertEqual(resp.get("telemetry", {}).get("intent"), "meta_about_last_reply")
        self.assertIn(self.alpha_domain, text)
        self.assertIn("اخترته من قائمة المواقع", text)
        self.assertNotIn("<b>الأسعار</b>", text)
        self.assertNotIn("<b>المشاكل المقاسة", text)
        markup = (resp.get("reply_chunks") or [{}])[-1].get("reply_markup")
        self.assertIsNotNone(markup)
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
        self.assertTrue(cbs)
        self.assertTrue(all(cb.startswith("site_pick:") for cb in cbs if cb))
        self.assertNotIn(f"site_pick:{self.other_id}", cbs)
        self.assertTrue({cb.split(":", 1)[1] for cb in cbs}.issubset({self.alpha_id, self.beta_id, self.gamma_id}))

    # 3. generic unnamed-entity pricing -> clarify_site picker even with last_site set
    def test_03_generic_unnamed_entity_clarifies(self):
        self._set_last_alpha()
        for text_in in ("ايه اسعار براند ؟", "what are the brand prices?"):
            resp = self._post_handle(self._msg(text_in))
            text = self._text(resp)
            self.assertEqual(resp.get("telemetry", {}).get("intent"), "clarify_site", text_in)
            self.assertNotIn(self.alpha_domain, text)
            self.assertNotIn(f"<b>{self.alpha_domain}</b>", text)
            markup = (resp.get("reply_chunks") or [{}])[-1].get("reply_markup")
            self.assertIsNotNone(markup, text_in)
            cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
            picked = {cb.split(":", 1)[1] for cb in cbs if cb and cb.startswith("site_pick:")}
            self.assertEqual(picked, {self.alpha_id, self.beta_id, self.gamma_id})
        with self.conn.cursor() as cur:
            cur.execute("SELECT last_site_id::text FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone()[0], self.alpha_id)

    # 4. follow-up questioning absent prices stays on alpha, Arabic only, prices topic only
    def test_04_followup_prices_only_arabic(self):
        first = self._post_handle(self._msg("ايه اسعار alpha؟"))
        self.assertIn("غير مقروءة في HTML الخام", self._text(first))
        follow = self._post_handle(self._msg("ازاي مفيش اسعار ؟"))
        text = self._text(follow)
        tel = follow.get("telemetry", {})
        self.assertEqual(tel.get("intent"), "site_qa_followup")
        self.assertEqual(tel.get("topics"), ["prices"])
        self.assertEqual(tel.get("reply_language"), "ar")
        self.assertIn(self.alpha_domain, text)
        self.assertIn("آخر موقع نشط", text)
        self.assertIn("الأسعار غير مقروءة في HTML الخام", text)
        self.assertNotIn("Measured Issues", text)
        self.assertNotIn("Action Plan", text)
        self.assertNotIn("Unverified Telemetry", text)
        self.assertNotIn("الأسعار غير متاحة", text)
        self.assertNotIn("<b>المشاكل المقاسة", text)
        self.assertNotIn("<b>خطة العمل</b>", text)
        self.assertNotIn("<b>القياس غير المتحقق</b>", text)

    # 5. full Arabic multi-topic populated site: prices + CWV lab/CrUX split, Arabic only
    def test_05_full_arabic_multi_topic(self):
        resp = self._post_handle(self._msg(f"ايه اسعار {self.beta_domain} و SEO والمشاكل ومؤشرات CWV والخطة؟"))
        text = self._text(resp)
        tel = resp.get("telemetry", {})
        self.assertEqual(tel.get("intent"), "site_qa")
        self.assertEqual(tel.get("topics"), ["full"])
        self.assertEqual(tel.get("reply_language"), "ar")
        self.assertIn("100", text)
        self.assertIn("200", text)
        self.assertIn("300", text)
        self.assertIn("<b>الأسعار</b>", text)
        self.assertIn("المختبر (Lighthouse)", text)
        self.assertIn("الحقل (CrUX)", text)
        self.assertIn("LCP 4200 ms", text)
        self.assertIn("INP 360 ms", text)
        for bad in ("<b>Prices</b>", "Measured Issues", "Core Web Vitals", "Unverified Telemetry", "Action Plan", "Field (CrUX)", "Lab (Lighthouse)", "Site Brain Q&amp;A", "Evidence:"):
            self.assertNotIn(bad, text)
        for code in _inside_code(text):
            self.assertFalse(any(ch in code for ch in INVISIBLE))

    # 6. English issues topic only
    def test_06_english_issues_only(self):
        resp = self._post_handle(self._msg(f"What are the SEO issues on {self.beta_domain}?"))
        text = self._text(resp)
        tel = resp.get("telemetry", {})
        self.assertEqual(tel.get("intent"), "site_qa")
        self.assertEqual(tel.get("topics"), ["issues"])
        self.assertEqual(tel.get("reply_language"), "en")
        self.assertIn("Measured Issues (P0/P1/P2)", text)
        self.assertNotIn("<b>Prices</b>", text)
        self.assertNotIn("Action Plan", text)
        self.assertNotIn("الدليل", text)
        self.assertNotIn("خطة العمل", text)
        self.assertNotIn("100", text)

    # 7. duplicate low-raw-HTML / JS-shell finding collapsed; no guessed SoftwareApplication wording
    def test_07_dedupe_and_neutral_schema(self):
        ctx = repo.get_site_context(self.gamma_id, conn=self.conn)
        findings, _ = composer._collect_findings(ctx, reply_language="en")
        js_like = [
            f for f in findings
            if "raw html" in f["title"].lower() or "javascript shell" in f["title"].lower() or "js shell" in f["title"].lower()
        ]
        self.assertEqual(len(js_like), 1)
        self.assertEqual(js_like[0]["severity"], "P1")
        html = composer.compose_qa_reply(
            {"site_id": self.gamma_id, "domain": self.gamma_domain, "platform_adapter": "custom"},
            f"prices issues plan for {self.gamma_domain}",
            ctx, allow_llm=False, reply_language="en", topics=["full"],
        )
        self.assertNotIn("SoftwareApplication", html)
        self.assertIn("appropriate schema", html.lower())

    # 8. LLM classifier timeout / 429 falls back safely and never dumps a site report
    def test_08_llm_intent_failure_safe_fallback(self):
        self._set_last_alpha()
        for exc in (TimeoutError("timeout"), llm_orchestrator.TokenCapExceededError("429")):
            with mock.patch.object(llm_orchestrator, "complete", side_effect=exc):
                resp = self._post_handle(self._msg("ممكن نتكلم شوية؟"))
            text = self._text(resp)
            tel = resp.get("telemetry", {})
            self.assertEqual(tel.get("intent"), "out_of_scope")
            self.assertTrue(tel.get("llm_fallback"))
            self.assertIn("/help", text)
            self.assertNotIn(self.alpha_domain, text)
            self.assertNotIn("<b>الأسعار</b>", text)
            self.assertNotIn("<b>المشاكل المقاسة", text)

    # 9. clean DB after tests (fixture chats/dedupe only)
    def test_09_no_leftover_fixture_rows(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM bot_sessions WHERE chat_id = ANY(%s)", ([self.chat_a, self.chat_b],))
            self.assertEqual(cur.fetchone()[0], 0)
            cur.execute("SELECT count(*) FROM bot_dedupe WHERE dedupe_key = ANY(%s)", (list(self._dedupe_keys) or ["__none__"],))
            self.assertEqual(cur.fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
