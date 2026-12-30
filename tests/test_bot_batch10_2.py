"""Batch 10.2 tests: handler layer, routes, RSS parity, shadow behavior and safety."""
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
from worker.bot import composer, repo
from worker.bot.composer import make_add_sub_callback, make_cro_opt_callback

FORBIDDEN = ("vondera", "boostrank", "69r7r7a", "r7r7a", "رحرحة", "فونديرا")
INVISIBLE = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"


def _inside_code(text: str) -> list[str]:
    return re.findall(r"<code\b[^>]*>(.*?)</code>", text or "", flags=re.S | re.I)


def _agent_tool_call(name: str, args: dict) -> dict:
    raw = json.dumps(args, ensure_ascii=False)
    return {
        "content": "",
        "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": name, "arguments": raw}}],
        "finish_reason": "tool_calls",
        "assistant_message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": name, "arguments": raw}}
        ]},
        "model_used": "fixture-model",
        "fallback_used": False,
    }


def _agent_final(content: str) -> dict:
    return {
        "content": content,
        "tool_calls": [],
        "finish_reason": "stop",
        "assistant_message": {"role": "assistant", "content": content},
        "model_used": "fixture-model",
        "fallback_used": False,
    }


class BotBatch102Tests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9901000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot102-a-{cls.suffix}",))
            cls.tenant_a = str(cur.fetchone()[0])
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot102-b-{cls.suffix}",))
            cls.tenant_b = str(cur.fetchone()[0])

            cls.chat_a = 9901000000202
            cls.tg_a = 9901000000102
            cls.chat_b = 9901000000203
            cls.tg_b = 9901000000103
            cls.admin_tg = 9901000000199
            cls.admin_chat = 9901000000299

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

            cls.sparse_domain = f"bot102-sparse-{cls.suffix}.example"
            cls.other_domain = f"bot102-other-{cls.suffix}.example"
            cls.cross_domain = f"bot102-cross-{cls.suffix}.example"
            cls.prov_domain = f"bot102-prov-{cls.suffix}.example"
            cls.sparse_id = add_site(cls.tenant_a, cls.sparse_domain, {"pricing_path": "/pricing", "aliases": ["ألفا", "alphaalias"]})
            cls.other_id = add_site(cls.tenant_a, cls.other_domain, {"pricing_path": "/plans", "aliases": ["otherbrand"]})
            cls.cross_id = add_site(cls.tenant_b, cls.cross_domain, {"aliases": ["crossalias"]})

            def add_user(tenant_id, tg_id, chat_id, email, role="admin"):
                cur.execute(
                    """
                    INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                    VALUES (%s, %s, %s, %s, %s, true, false)
                    RETURNING user_id
                    """,
                    (tenant_id, tg_id, chat_id, email, role),
                )
                return str(cur.fetchone()[0])

            cls.user_a = add_user(cls.tenant_a, cls.tg_a, cls.chat_a, f"bot102-a-{cls.suffix}@example.test", role="editor")
            cls.user_b = add_user(cls.tenant_b, cls.tg_b, cls.chat_b, f"bot102-b-{cls.suffix}@example.test", role="editor")
            cls.admin_user = add_user(cls.tenant_a, cls.admin_tg, cls.admin_chat, f"bot102-admin-{cls.suffix}@example.test", role="admin")
            for sid in (cls.sparse_id, cls.other_id):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                    (cls.user_a, sid),
                )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                (cls.user_b, cls.cross_id),
            )

            payload = {
                "domain": cls.sparse_domain,
                "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{cls.sparse_domain}/"},
                "problems": ["Homepage raw HTML has only 22 characters of text. AI crawlers see an almost empty page."],
                "unverified_probes": [],
                "could_not_fetch": [],
                "js_shell_suspected": True,
                "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
                "llms_txt": {"status": 404, "present": False, "unverified": False},
                "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            }
            summary = correlate.compact_openaeo_summary(payload)
            cur.execute(
                "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) VALUES (%s, 'live_openaeo', %s::jsonb, %s::jsonb)",
                (cls.sparse_id, json.dumps(payload), json.dumps(summary)),
            )
        cls.client = TestClient(app)
        cls.auth_headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            chats = [cls.chat_a, cls.chat_b, cls.admin_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute(
                "DELETE FROM audit_requests WHERE user_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (cls.user_a, cls.user_b, cls.admin_user),
            )
            cur.execute(
                "DELETE FROM user_site_access WHERE user_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (cls.user_a, cls.user_b, cls.admin_user),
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
            chats = [self.chat_a, self.chat_b, self.admin_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute(
                "DELETE FROM audit_requests WHERE user_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (self.user_a, self.user_b, self.admin_user),
            )

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            chats = [self.chat_a, self.chat_b, self.admin_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute(
                "DELETE FROM audit_requests WHERE user_id IN (%s::uuid, %s::uuid, %s::uuid)",
                (self.user_a, self.user_b, self.admin_user),
            )

    @classmethod
    def _next_update(cls, source: str) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        prefix = {"telegram": "tg", "shadow": "sh", "fixture": "fx"}[source]
        cls._dedupe_keys.add(f"{prefix}:{uid}")
        return uid

    def _post_handle(self, payload: dict) -> dict:
        resp = self.client.post("/bot/handle", headers=self.auth_headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        return resp.json()

    def _msg(self, text: str, *, source="fixture", tg=9901000000102, chat=9901000000202, update_id=None):
        uid = update_id if update_id is not None else self._next_update(source)
        return {
            "update_id": uid,
            "source": source,
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": tg, "first_name": "Fixture"},
                "chat": {"id": chat, "type": "private"},
                "date": int(time.time()),
                "text": text,
            },
        }

    def _callback(self, data: str, *, source="fixture", tg=9901000000102, chat=9901000000202, update_id=None):
        uid = update_id if update_id is not None else self._next_update(source)
        return {
            "update_id": uid,
            "source": source,
            "callback_query": {
                "id": f"cb{uuid.uuid4().hex[:12]}",
                "from": {"id": tg, "first_name": "Fixture"},
                "message": {
                    "message_id": 1, "from": {"id": tg, "first_name": "Fixture"},
                    "chat": {"id": chat, "type": "private"}, "date": int(time.time()), "text": "card",
                },
                "data": data,
            },
        }

    def _post_action(self, *, action: dict, status: str = "ok", response=None, error=None, request_id="req-test"):
        action_id = str(action["action_id"])
        self._dedupe_keys.add(f"act:{action_id}")
        payload = {
            "request_id": request_id,
            "action_id": action_id,
            "update_id": 123,
            "continuation_token": action.get("continuation_token") or "",
            "status": status,
            "http_status": 200 if status == "ok" else None,
            "response": response,
            "error": error,
            "duration_ms": 10,
        }
        resp = self.client.post("/bot/action-result", headers=self.auth_headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        return resp.json()

    @staticmethod
    def _text(resp: dict) -> str:
        return "\n".join(c.get("text", "") for c in resp.get("reply_chunks") or [])

    # 1. /audit poisoned domain -> canonical continuation rendering
    def test_01_audit_bidi_and_canonical_breakdown(self):
        req = self._msg(f"/audit \u2066{self.sparse_domain}\u2069", source="fixture", tg=self.admin_tg, chat=self.admin_chat)
        resp = self._post_handle(req)
        actions = resp["actions"]
        self.assertEqual(len(actions), 1)
        action = actions[0]
        self.assertEqual((action["kind"], action["path"], action["auth"], action["run_mode"]),
                         ("worker_http", "/audit/openaeo", "worker_auth", "background"))
        self.assertTrue(action.get("continuation_token"))
        self.assertIn(self.sparse_domain, self._text(resp))
        for code in _inside_code(self._text(resp)):
            self.assertFalse(any(ch in code for ch in INVISIBLE))

        report = {
            "domain": self.sparse_domain,
            "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{self.sparse_domain}/"},
            "crawler_fetch": {"browser": {"status": 200}},
            "problems": ["a", "b", "c", "d"],
            "unverified_probes": [], "could_not_fetch": [],
            "llms_txt": {"status": 404, "present": False, "unverified": False},
            "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            "js_shell_suspected": True, "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
        }
        final = self._post_action(action=action, response=report)
        text = self._text(final)
        self.assertIn("55.5/100", text)
        self.assertIn("Grade F", text)
        self.assertIn("penalty_applied=6", text)
        self.assertIn("JS shell suspected: <b>true</b>", text)
        self.assertNotIn("-20", text)
        self.assertNotIn("-15", text)
        for code in _inside_code(text):
            self.assertFalse(any(ch in code for ch in INVISIBLE))

    # 2. failed /audit/openaeo continuation
    def test_02_audit_failed_probe(self):
        req = self._msg(f"/audit {self.sparse_domain}")
        resp = self._post_handle(req)
        action = resp["actions"][0]
        error_resp = self._post_action(action=action, status="error", error={"message": "boom"})
        self.assertIn("unverified (probe failed)", self._text(error_resp))
        self.assertNotIn("Total deduction", self._text(error_resp))
        # fresh audit action with ok status but failed probe fields
        resp2 = self._post_handle(self._msg(f"/audit {self.sparse_domain}"))
        action2 = resp2["actions"][0]
        failed = self._post_action(action=action2, response={"domain": self.sparse_domain, "error": "Couldn't reach homepage"})
        text = self._text(failed)
        self.assertIn("unverified (probe failed)", text)
        self.assertIn("Deductions suppressed", text)
        self.assertNotIn("Total deduction", text)
        self.assertNotIn("-20", text)

    # 3. bare /health -> await_arg -> follow-up; slash override clears
    def test_03_await_arg_health_and_slash_override(self):
        initial = self._post_handle(self._msg("/health", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        self.assertIn("<b>Usage:</b> <code>/health &lt;domain&gt;</code>", self._text(initial))
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode, step FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.admin_chat, self.admin_tg))
            row = cur.fetchone()
        self.assertEqual(row, ("await_arg", "health"))
        follow = self._post_handle(self._msg(f"\u2066{self.sparse_domain}\u2069", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        self.assertIn(self.sparse_domain, self._text(follow))
        self.assertIn("Site Health", self._text(follow))
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode, step FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.admin_chat, self.admin_tg))
            self.assertEqual(cur.fetchone(), ("idle", None))
        # slash override /cancel and /sites clear await_arg
        self._post_handle(self._msg("/health", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        cancel = self._post_handle(self._msg("/cancel", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        self.assertIn("cancelled", self._text(cancel).lower())
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.admin_chat, self.admin_tg))
            self.assertEqual(cur.fetchone()[0], "idle")
        self._post_handle(self._msg("/health", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        sites = self._post_handle(self._msg("/sites", source="fixture", tg=self.admin_tg, chat=self.admin_chat))
        self.assertIn("Active Sites", self._text(sites))
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.admin_chat, self.admin_tg))
            self.assertEqual(cur.fetchone()[0], "idle")

    # 4. bare /sync and /research usage / no actions
    def test_04_bare_sync_research_usage(self):
        for cmd in ("sync", "research"):
            resp = self._post_handle(self._msg(f"/{cmd}"))
            text = self._text(resp)
            self.assertIn(f"<b>Usage:</b> <code>/{cmd} &lt;domain&gt;", text)
            self.assertIn("<b>Example:</b>", text)
            self.assertEqual(resp["actions"], [])
        with self.conn.cursor() as cur:
            cur.execute("SELECT mode, step FROM bot_sessions WHERE chat_id=%s AND telegram_user_id=%s", (self.chat_a, self.tg_a))
            self.assertEqual(cur.fetchone(), ("idle", None))

    # 5. /sites clean code chips + readiness fields
    def test_05_sites_clean_readiness(self):
        resp = self._post_handle(self._msg("/sites"))
        text = self._text(resp)
        self.assertIn(self.sparse_domain, text)
        self.assertIn(self.other_domain, text)
        self.assertNotIn(self.cross_domain, text)
        self.assertIn("credentials: public crawl", text)
        self.assertIn("GSC ready: no", text)
        self.assertIn("pages:", text)
        codes = _inside_code(text)
        self.assertTrue(codes)
        for code in codes:
            self.assertFalse(any(ch in code for ch in INVISIBLE), repr(code))

    # 6. fixture Q&A: prices-only Arabic JS-shell note, no unsolicited sections
    def test_06_qa_js_shell_prices_and_telemetry(self):
        seq = [
            _agent_tool_call("get_site_data", {"site_id": self.sparse_id, "sections": ["prices"]}),
            _agent_final("الأسعار غير مقروءة في HTML الخام لأن الموقع JavaScript shell."),
        ]
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=lambda **kwargs: seq.pop(0)):
            resp = self._post_handle(self._msg("ازاي اسعار ألفا؟"))
        text = self._text(resp)
        tel = resp.get("telemetry", {})
        self.assertEqual(tel.get("intent"), "site_qa")
        self.assertEqual(tel.get("topics"), ["prices"])
        self.assertEqual(tel.get("reply_language"), "ar")
        self.assertIn(self.sparse_domain, text)
        self.assertNotIn(self.other_domain, text)
        self.assertIn("الأسعار غير مقروءة في HTML الخام", text)
        self.assertIn("لا يعني أن الموقع بلا أسعار", text)
        self.assertNotIn("Unverified Telemetry", text)
        self.assertNotIn("Measured Issues", text)
        self.assertNotIn("Action Plan", text)
        self.assertNotIn("Prices are not readable", text)
        self.assertNotIn("الأسعار غير متاحة", text)
        self.assertNotRegex(text.lower(), r"p2[^\n]{0,80}pricing")

    # 7. follow-up with last_site_id stays locked
    def test_07_followup_with_last_site(self):
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at)
                VALUES (%s, %s, %s::uuid, NOW())
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET last_site_id=EXCLUDED.last_site_id, last_site_at=NOW()
                """,
                (self.chat_a, self.tg_a, self.sparse_id),
            )
        seq = [
            _agent_tool_call("get_site_data", {"site_id": self.sparse_id, "sections": ["prices"]}),
            _agent_final("الأسعار غير مقروءة في HTML الخام."),
        ]
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=lambda **kwargs: seq.pop(0)):
            resp = self._post_handle(self._msg("ازاي مفيش اسعار ؟"))
        self.assertIn(self.sparse_domain, self._text(resp))
        self.assertNotIn(self.other_domain, self._text(resp))
        self.assertIsNone((resp.get("reply_chunks") or [{}])[-1].get("reply_markup"))

    # 8. follow-up without last_site returns site_pick keyboard
    def test_08_followup_without_last_site_picker(self):
        with mock.patch.object(llm_orchestrator, "complete_with_tools", return_value=_agent_tool_call(
            "show_site_picker", {"prompt_text": "اختر موقعاً مسموحاً:"}
        )):
            resp = self._post_handle(self._msg("ازاي مفيش اسعار ؟"))
        markup = (resp.get("reply_chunks") or [{}])[-1].get("reply_markup")
        self.assertIsNotNone(markup)
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
        self.assertTrue(any(cb.startswith("site_pick:") for cb in cbs if cb))
        allowed_ids = {self.sparse_id, self.other_id}
        picked = {cb.split("site_pick:", 1)[1] for cb in cbs if cb and cb.startswith("site_pick:")}
        self.assertTrue(picked.issubset(allowed_ids))

    # 9. unmatched brand / cross-tenant alias -> picker, zero cross-tenant leak
    def test_09_cross_tenant_no_leak(self):
        with mock.patch.object(llm_orchestrator, "complete_with_tools", return_value=_agent_tool_call(
            "show_site_picker", {"prompt_text": "اختر موقعاً مسموحاً:"}
        )):
            resp = self._post_handle(self._msg("ايه اسعار crossalias؟"))
            resp_b = self._post_handle(self._msg("ايه اسعار ألفا؟", tg=self.tg_b, chat=self.chat_b))
        text = self._text(resp)
        self.assertNotIn(self.cross_domain, text)
        markup = (resp.get("reply_chunks") or [{}])[-1].get("reply_markup")
        self.assertIsNotNone(markup)
        cbs = [b.get("callback_data") for row in markup.get("inline_keyboard", []) for b in row]
        self.assertTrue(all(cb.split(":", 1)[1] in {self.sparse_id, self.other_id} for cb in cbs if cb))
        self.assertNotIn(self.sparse_domain, self._text(resp_b))
        markup_b = (resp_b.get("reply_chunks") or [{}])[-1].get("reply_markup")
        self.assertIsNotNone(markup_b)
        cbs_b = [b.get("callback_data") for row in markup_b.get("inline_keyboard", []) for b in row]
        self.assertEqual(cbs_b, [f"site_pick:{self.cross_id}"])

    # 10. poisoned LLM output / timeout / 429 fall back cleanly; no severity drift
    def test_10_poisoned_llm_fallback(self):
        site = {"site_id": self.sparse_id, "domain": self.sparse_domain, "platform_adapter": "custom", "has_site_credentials": False}
        payload = {
            "homepage": {"status": 200, "raw_html_text_chars": 22},
            "problems": ["Homepage raw HTML has only 22 characters of text."],
            "js_shell_suspected": True, "js_shell_reasons": ["raw_html_text_chars=22 < 200"],
        }
        ctx = {
            "site": site, "pricing_items": [], "pricing_available": False,
            "js_shell_suspected": True, "js_shell_reasons": ["raw_html_text_chars=22 < 200"],
            "raw_html_text_chars": 22, "latest_payload": payload,
            "latest_summary": correlate.compact_openaeo_summary(payload),
            "aeo_surface_breakdown": correlate.compact_openaeo_summary(payload)["aeo_surface_breakdown"],
            "latest_plan": None, "latest_cro": None,
            "cwv_rows": [{"cwv_status": "ok", "cwv_lcp_ms": 4306, "cwv_inp_ms": 360, "cwv_cls": 0.05, "url": "https://fixture.test"}],
            "search_perf": {}, "geo_counts": {}, "brain_item_count": 0,
        }
        clean = composer.compose_qa_reply(site, "q", ctx, allow_llm=False)
        poisoned_json = json.dumps({
            "intro": "الدليل: invented fact",
            "bullets": [{"finding_id": "f1", "action": "🔵 P1 fix 799 EGP <b>bad</b> https://bad.example"}],
        })
        with mock.patch.object(llm_orchestrator, "complete", return_value={"content": poisoned_json}):
            out = composer.compose_qa_reply(site, "q", ctx, allow_llm=True)
        with mock.patch.object(llm_orchestrator, "complete", side_effect=TimeoutError("timeout")):
            out_timeout = composer.compose_qa_reply(site, "q", ctx, allow_llm=True)
        with mock.patch.object(llm_orchestrator, "complete", side_effect=llm_orchestrator.TokenCapExceededError("429")):
            out_429 = composer.compose_qa_reply(site, "q", ctx, allow_llm=True)
        self.assertEqual(out, clean)
        self.assertEqual(out_timeout, clean)
        self.assertEqual(out_429, clean)
        for bad in ("🔵", "799 EGP", "<b>bad</b>", "https://bad.example", "invented fact"):
            self.assertNotIn(bad, out)
        for line in out.splitlines():
            self.assertFalse(line.strip().startswith("الدليل:"), line)
        self.assertRegex(out, r"<b>P2</b> — INP 360 ms")
        self.assertNotRegex(out, r"<b>P1</b> — INP 360 ms")
        self.assertIn("not readable in raw HTML", out)

    # 11. atomic dedupe for updates and actions
    def test_11_atomic_dedupe(self):
        uid = self._next_update("fixture")
        first = self._post_handle(self._msg("/sites", update_id=uid))
        self.assertTrue(first.get("reply_chunks"))
        dup = self._post_handle(self._msg("/sites", update_id=uid))
        self.assertEqual((dup.get("reply_chunks"), dup.get("actions")), ([], []))
        other_source = self._post_handle(self._msg("/sites", source="shadow", update_id=uid))
        self._dedupe_keys.add(f"sh:{uid}")
        self.assertTrue(other_source.get("reply_chunks"))
        # action-result duplicate
        audit = self._post_handle(self._msg(f"/audit {self.sparse_domain}"))
        action = audit["actions"][0]
        report = {"domain": self.sparse_domain, "homepage": {"status": 200, "raw_html_text_chars": 22},
                  "problems": ["x"], "unverified_probes": [], "could_not_fetch": []}
        first_act = self._post_action(action=action, response=report)
        self.assertTrue(first_act.get("reply_chunks"))
        dup_act = self._post_action(action=action, response=report)
        self.assertEqual((dup_act.get("reply_chunks"), dup_act.get("actions")), ([], []))

    # 12. onboarding addsite aliases + malformed JSON + provision continuation; editsite aliases
    def _run_add_to_action(self, domain: str, aliases: str, creds_input: str = "skip"):
        steps = [
            ("/addsite", None),
            (domain, None),
            ("fixture niche keywords", None),
            ("EN", None),
            ("default", None),
            ("wordpress", None),
            (aliases, None),
        ]
        last = None
        for text, _ in steps:
            last = self._post_handle(self._msg(text))
        self.assertIn("Credentials", self._text(last))
        bad = self._post_handle(self._msg("{bad"))
        self.assertIn("Invalid credentials format", self._text(bad))
        with self.conn.cursor() as cur:
            cur.execute("SELECT step FROM telegram_onboarding_state WHERE chat_id=%s", (self.chat_a,))
            self.assertEqual(cur.fetchone()[0], "credentials")
        done = self._post_handle(self._msg(creds_input))
        return done

    def test_12_onboarding_and_editsite(self):
        done = self._run_add_to_action(self.prov_domain, "alias-one, alias-two")
        self.assertEqual(len(done["actions"]), 1)
        self.assertEqual(done["actions"][0]["path"], "/webhook/provision-site")
        self.assertEqual(done["actions"][0]["auth"], "webhook_header_auth")
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM telegram_onboarding_state WHERE chat_id=%s", (self.chat_a,))
            self.assertEqual(cur.fetchone()[0], 0)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true)
                RETURNING site_id
                """,
                (self.tenant_a, self.prov_domain, self.chat_a, json.dumps({"pricing_path": "/pricing"})),
            )
            prov_id = str(cur.fetchone()[0])
        cont = self._post_action(action=done["actions"][0], response={"site_id": prov_id, "domain": self.prov_domain})
        self.assertEqual(len(cont["actions"]), 1)
        self.assertEqual(cont["actions"][0]["path"], "/webhook/sync-site-brain")
        self.assertEqual(cont["actions"][0]["body"], {"domain": self.prov_domain})
        with self.conn.cursor() as cur:
            cur.execute("SELECT market_json FROM sites WHERE site_id=%s::uuid", (prov_id,))
            market = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM user_site_access WHERE user_id=%s::uuid AND site_id=%s::uuid", (self.user_a, prov_id))
            access = cur.fetchone()[0]
        self.assertEqual(market.get("pricing_path"), "/pricing")
        self.assertEqual(market.get("aliases"), ["alias-one", "alias-two"])
        self.assertEqual(access, 1)

        # failure continuation clears state and emits no WF 02 action
        fail_domain = f"bot102-fail-{self.suffix}.example"
        failed_action = self._run_add_to_action(fail_domain, "fail-alias")["actions"][0]
        self.assertTrue(failed_action)
        fail = self._post_action(action=failed_action, response={"error": "provision failed"})
        self.assertEqual(fail["actions"], [])
        self.assertIn("Provisioning failed", self._text(fail))
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM telegram_onboarding_state WHERE chat_id=%s", (self.chat_a,))
            self.assertEqual(cur.fetchone()[0], 0)

        # editsite aliases preserves existing market_json keys
        self._post_handle(self._msg(f"/editsite {self.sparse_domain}"))
        edit = self._post_handle(self._msg("editedalias, ألفا"))
        self.assertIn("Updated aliases", self._text(edit))
        with self.conn.cursor() as cur:
            cur.execute("SELECT market_json FROM sites WHERE site_id=%s::uuid", (self.sparse_id,))
            market = cur.fetchone()[0]
        self.assertEqual(market.get("pricing_path"), "/pricing")
        self.assertEqual(market.get("aliases"), ["editedalias", "ألفا"])

    # 13. all legacy callback patterns + site_pick
    def test_13_callbacks_and_limits(self):
        cid = str(uuid.uuid4())
        callbacks = [
            f"undo:{cid}", f"approve:{cid}:v1", f"reject:{cid}", f"confirm_approve:{cid}:v1",
            f"confirm_reject:{cid}:v1", f"confirm_undo:{self.sparse_domain}", "confirm_addsite:",
            f"confirm_editsite:{self.sparse_domain}", "confirm_cancel:",
            f"cro_opt:{self.sparse_domain}:/pricing", f"add_sub:sub.{self.sparse_domain}:custom:{self.sparse_domain}",
            "onb_plat:wordpress", "sub_continue:", "sub_skip:", "sub_toggle:0",
            f"site_pick:{self.other_id}",
        ]
        for cb in callbacks:
            resp = self._post_handle(self._callback(cb))
            self.assertIn("reply_chunks", resp)
            self.assertIsInstance(resp["reply_chunks"], list)
            if cb.startswith("cro_opt:"):
                self.assertTrue(any(a.get("path") == "/webhook/onpage-optimize" for a in resp["actions"]))
            if cb == "sub_toggle:0":
                self.assertIn("Legacy", self._text(resp))
        long_dom = "a" * 70 + ".example"
        self.assertLessEqual(len(make_cro_opt_callback(long_dom, "/" + "x" * 80).encode("utf-8")), 64)
        self.assertLessEqual(len(make_add_sub_callback(long_dom, "custom", long_dom).encode("utf-8")), 64)

    # 14. auth on both endpoints
    def test_14_auth_rejections(self):
        payload = self._msg("/sites", update_id=9901000999999)
        resp = self.client.post("/bot/handle", json=payload)
        self.assertIn(resp.status_code, (401, 403))
        resp_bad = self.client.post("/bot/handle", headers={"Authorization": "Bearer invalid"}, json=payload)
        self.assertIn(resp_bad.status_code, (401, 403))
        action_payload = {
            "request_id": "r", "action_id": "a", "update_id": 1, "continuation_token": "x",
            "status": "ok", "response": {},
        }
        self.assertIn(self.client.post("/bot/action-result", json=action_payload).status_code, (401, 403))
        self.assertIn(self.client.post("/bot/action-result", headers={"Authorization": "Bearer invalid"}, json=action_payload).status_code, (401, 403))

    # 16. weekly_audit_reports CWV fallback (repo._weekly_cwv_rows)
    def test_16_weekly_cwv_fallback(self):
        fake_audit_id = "11111111-1111-4111-8111-111111111111"
        fake_site_id = "22222222-2222-4222-8222-222222222222"
        fake_domain = "cwv-fixture.example"

        class _FakeCwvCursor:
            def execute(self, sql, params):
                self.sql = sql
                self.params = params

            def fetchone(self):
                return {
                    "audit_id": fake_audit_id,
                    "audited_at": "2026-12-21T05:01:08.277895+00:00",
                    "cwv_performance_score": 66,
                    "cwv_lcp_ms": 5419,
                    "cwv_cls": 0.0248,
                    "findings": json.dumps({
                        "cwv": {
                            "psi_status": "ok",
                            "lcp_ms": 5419,
                            "cls": 0.0248,
                            "crux": {"inp_ms": 360, "lcp_ms": 2275, "inp_status": "ok"},
                            "lab": {"lcp_ms": 5419, "cls": 0.0248},
                        }
                    }),
                }

        cur = _FakeCwvCursor()
        rows = repo._weekly_cwv_rows(cur, fake_site_id, fake_domain)
        self.assertIn("weekly_audit_reports", cur.sql)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["cwv_lcp_ms"], 5419)
        self.assertEqual(row["cwv_inp_ms"], 360)
        self.assertEqual(row["cwv_crux_inp_ms"], 360)
        self.assertAlmostEqual(row["cwv_lab_cls"], 0.0248)
        self.assertEqual(row["cwv_psi_status"], "ok")
        self.assertTrue(row["cwv_has_split"])
        self.assertEqual(row["cwv_status"], "poor")
        self.assertEqual(row["cwv_source"], "weekly_audit_reports")
        self.assertEqual(row["url"], fake_domain)

    # 15. static guardrails
    def test_15_static_guardrails(self):
        files = (
            list((ROOT / "worker").glob("*.py"))
            + list((ROOT / "worker" / "bot").glob("*.py"))
            + [
                ROOT / "tests" / "test_bot_batch10_2.py",
                ROOT / "tests" / "test_bot_batch11_agent.py",
                ROOT / "tests" / "test_js_rendering.py",
            ]
        )
        for p in files:
            if p.name == "subdomains.py":
                continue
            for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if p.name == "test_bot_batch10_2.py" and line.strip().startswith("FORBIDDEN ="):
                    continue
                low = line.lower().replace("boostrank_authority", "")
                for bad in FORBIDDEN:
                    self.assertNotIn(bad.lower(), low, f"{p.name}:{lineno}: {bad}")
                self.assertNotIn("6473" + "789279", line, f"{p.name}:{lineno}: live chat id")
        for p in (ROOT / "worker" / "bot").glob("*.py"):
            self.assertNotIn("http://worker:8000", p.read_text(encoding="utf-8"), p.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)