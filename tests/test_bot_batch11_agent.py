"""Batch 11 tests: tool-capable orchestrator, bounded agent loop, RBAC and fact cards."""
from __future__ import annotations

import json
import os
import re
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

from worker import correlate, llm_orchestrator
from worker.app import app
from worker.bot import agent, commands, composer, onboarding, registry, repo, service, state
from worker.bot.commands import CommandContext

INVISIBLE = "\u00ad\u061c\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"


def _tool_call(name: str, arguments: dict, call_id: str = "call-1") -> dict:
    raw = json.dumps(arguments, ensure_ascii=False)
    return {
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": raw},
        }],
        "finish_reason": "tool_calls",
        "assistant_message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": raw},
            }],
        },
        "model_used": "fixture-model",
        "fallback_used": False,
    }


def _final(content: str) -> dict:
    return {
        "content": content,
        "tool_calls": [],
        "finish_reason": "stop",
        "assistant_message": {"role": "assistant", "content": content},
        "model_used": "fixture-model",
        "fallback_used": False,
    }


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)[:300]

    def json(self):
        return self._payload


class _FakeClient:
    responses: list[_FakeResponse] = []
    calls: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        self.__class__.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        if not self.__class__.responses:
            return _FakeResponse(500, {})
        return self.__class__.responses.pop(0)


class OrchestratorToolTests(unittest.TestCase):
    def setUp(self):
        _FakeClient.responses = []
        _FakeClient.calls = []

    def test_complete_with_tools_success_and_message_serialization(self):
        tool_calls = [{
            "id": "call-1", "type": "function",
            "function": {"name": "get_site_data", "arguments": '{"site_id":"s1","sections":["prices"]}'},
        }]
        _FakeClient.responses = [_FakeResponse(200, {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tool_calls}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        })]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": tool_calls},
            {"role": "tool", "tool_call_id": "call-1", "name": "get_site_data", "content": "{}"},
        ]
        tools = [{"type": "function", "function": {"name": "get_site_data", "parameters": {"type": "object"}}}]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_MODE": "free",
            "LLM_FREE_MODEL": "openrouter/free",
            "LLM_PROFILES_JSON": "",
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", None, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage") as log:
            result = llm_orchestrator.complete_with_tools(
                messages=messages, tools=tools, tool_choice="auto",
                task="tier_bot_agent", workflow="wf09_bot_agent", site_id=None,
            )
        self.assertEqual(result["tool_calls"], tool_calls)
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(result["assistant_message"]["tool_calls"], tool_calls)
        self.assertEqual(result["content"], "")
        self.assertNotIn("openrouter/free", _FakeClient.calls[0]["json"]["model"])
        self.assertEqual(_FakeClient.calls[0]["json"]["messages"], messages)
        self.assertEqual(_FakeClient.calls[0]["json"]["tools"], tools)
        self.assertEqual(_FakeClient.calls[0]["json"]["tool_choice"], "auto")
        self.assertFalse(_FakeClient.calls[0]["json"]["parallel_tool_calls"])
        log.assert_called_once()
        self.assertEqual(log.call_args.kwargs["status"], "ok")

    def test_complete_with_tools_failover_never_uses_free_model(self):
        _FakeClient.responses = [
            _FakeResponse(429, {"error": "rate"}),
            _FakeResponse(200, {
                "choices": [{"message": {"role": "assistant", "content": "final answer"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            }),
        ]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_MODE": "free",
            "LLM_FREE_MODEL": "openrouter/free",
            "LLM_PROFILES_JSON": "",
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", None, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage") as log:
            result = llm_orchestrator.complete_with_tools(
                messages=[{"role": "user", "content": "q"}],
                tools=[{"type": "function", "function": {"name": "get_command_catalog", "parameters": {"type": "object"}}}],
            )
        self.assertEqual(result["content"], "final answer")
        self.assertEqual(len(_FakeClient.calls), 2)
        self.assertTrue(all("openrouter/free" not in c["json"]["model"] for c in _FakeClient.calls))
        self.assertEqual(log.call_args.kwargs["status"], "ok")

    def test_complete_with_tools_retries_single_model_on_503(self):
        _FakeClient.responses = [
            _FakeResponse(503, {"error": "unavailable"}),
            _FakeResponse(200, {
                "choices": [{"message": {"role": "assistant", "content": "retry answer"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            }),
        ]
        with mock.patch.dict(os.environ, {
            "LLM_API_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
            "LLM_API_KEY": "unit-test-gemini-key",
            "OPENROUTER_API_KEY": "",
            "LLM_MODE": "free",
            "LLM_FREE_MODEL": "gemini-3.5-flash-lite",
            "LLM_PROFILES_JSON": json.dumps({"tier_bot_agent": ["gemini-3.5-flash-lite"]}),
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", None, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage"):
            result = llm_orchestrator.complete_with_tools(
                task="tier_bot_agent",
                messages=[{"role": "user", "content": "q"}],
                tools=[{"type": "function", "function": {"name": "get_command_catalog", "parameters": {"type": "object"}}}],
            )
        self.assertEqual(result["content"], "retry answer")
        self.assertEqual(len(_FakeClient.calls), 2)

    def test_complete_still_returns_legacy_shape(self):
        _FakeClient.responses = [_FakeResponse(200, {
            "choices": [{"message": {"role": "assistant", "content": "legacy"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        })]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_PROFILES_JSON": "",
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", None, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage"):
            result = llm_orchestrator.complete(messages=[{"role": "user", "content": "q"}])
        self.assertEqual(result["content"], "legacy")
        self.assertIn("usage", result)
        self.assertNotIn("tool_calls", result)

    def test_gemini_base_url_never_injects_openrouter_free_or_empties_chain(self):
        google_base = "https://generativelanguage.googleapis.com/v1beta/openai"
        with mock.patch.dict(os.environ, {
            "LLM_API_BASE_URL": google_base,
            "LLM_API_KEY": "unit-test-gemini-key",
            "OPENROUTER_API_KEY": "",
            "LLM_MODE": "free",
            "LLM_FREE_MODEL": "gemini-3.5-flash-lite",
            "LLM_PROFILES_JSON": json.dumps({
                "tier_bot_agent": ["gemini-3.5-flash-lite"],
                "tier2_fast": ["gemini-3.5-flash-lite"],
            }),
        }, clear=False):
            chain_prose = llm_orchestrator._resolve_chain("tier2_fast", json_mode=False, allow_free=True, base_url=google_base)
            chain_tools = llm_orchestrator._resolve_chain("tier_bot_agent", json_mode=False, allow_free=False, base_url=google_base)
        self.assertEqual(chain_prose, ["gemini-3.5-flash-lite"])
        self.assertEqual(chain_tools, ["gemini-3.5-flash-lite"])
        self.assertNotIn("openrouter/free", chain_prose)
        self.assertNotIn("openrouter/free", chain_tools)

    def test_openrouter_allow_free_false_strips_free_and_empty_tools_omits_tool_choice(self):
        with mock.patch.dict(os.environ, {
            "LLM_API_BASE_URL": "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_FREE_MODEL": "openrouter/free",
            "LLM_PROFILES_JSON": json.dumps({
                "tier_bot_agent": ["openai/gpt-4o-mini", "some/model:free", "openrouter/free"],
            }),
        }, clear=False):
            chain = llm_orchestrator._resolve_chain("tier_bot_agent", allow_free=False, base_url="https://openrouter.ai/api/v1")
        self.assertEqual(chain, ["openai/gpt-4o-mini"])

        _FakeClient.responses = [_FakeResponse(200, {
            "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })]
        with mock.patch.dict(os.environ, {
            "LLM_API_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
            "LLM_API_KEY": "unit-test-key",
            "OPENROUTER_API_KEY": "",
            "LLM_PROFILES_JSON": json.dumps({"tier_bot_agent": ["gemini-3.5-flash-lite"]}),
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", 100000, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage"):
            llm_orchestrator.complete_with_tools(messages=[{"role": "user", "content": "hi"}], tools=[])
        sent = _FakeClient.calls[0]["json"]
        self.assertNotIn("tools", sent)
        self.assertNotIn("tool_choice", sent)
        self.assertNotIn("parallel_tool_calls", sent)

    def test_assistant_message_preserves_none_content_with_tool_calls(self):
        tcs = [{"id": "c1", "type": "function", "function": {"name": "get_command_catalog", "arguments": "{}"}}]
        _FakeClient.responses = [_FakeResponse(200, {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tcs}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        })]
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_API_BASE_URL": "https://openrouter.ai/api/v1",
            "LLM_PROFILES_JSON": "",
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", 100000, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage"):
            res = llm_orchestrator.complete_with_tools(
                messages=[{"role": "user", "content": "q"}],
                tools=[{"type": "function", "function": {"name": "get_command_catalog", "parameters": {"type": "object"}}}],
            )
        self.assertEqual(res["content"], "")
        self.assertIsNone(res["assistant_message"]["content"])

    def test_timeout_sec_stops_before_calling_when_budget_expired(self):
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_API_BASE_URL": "https://openrouter.ai/api/v1",
            "LLM_PROFILES_JSON": "",
        }, clear=False), \
             mock.patch.object(llm_orchestrator.httpx, "Client", _FakeClient), \
             mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", 100000, 0)), \
             mock.patch.object(llm_orchestrator, "_log_usage"):
            with self.assertRaises(llm_orchestrator.LLMOrchestratorError):
                llm_orchestrator.complete_with_tools(
                    messages=[{"role": "user", "content": "q"}],
                    tools=[],
                    timeout_sec=0.5,
                )
        self.assertEqual(_FakeClient.calls, [])

    def test_scoped_workflow_name_and_fallback_caps_user_tenant_global(self):
        tid = str(uuid.uuid4())
        uid = str(uuid.uuid4())
        self.assertEqual(llm_orchestrator._scoped_workflow_name("wf|bad", "s1", tid, uid), "wf_bad")
        self.assertEqual(llm_orchestrator._scoped_workflow_name("wf|bad", None, tid, uid), f"wf_bad|t:{tid}|u:{uid}")
        self.assertEqual(llm_orchestrator._scoped_workflow_name("wf", None, None, None), "wf|unscoped")

        # User cap exceeded -> raises TokenCapExceededError and logs status='budget_exceeded'
        class _FakeCur:
            def __init__(self, values):
                self._values = values
            def execute(self, sql, params=None):
                pass
            def fetchone(self):
                return {"used": self._values.pop(0)}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "unit-test-key",
            "LLM_API_BASE_URL": "https://openrouter.ai/api/v1",
            "LLM_USER_FALLBACK_MONTHLY_CAP": "100",
            "LLM_TENANT_FALLBACK_MONTHLY_CAP": "500",
            "LLM_UNSCOPED_GLOBAL_MONTHLY_CAP": "200",
        }, clear=False):
            # User cap exceeded
            with mock.patch.object(llm_orchestrator.store, "transaction", return_value=_FakeCur([150, 100])):
                tier, cap, used = llm_orchestrator._get_site_llm_governance(None, tenant_id=tid, user_id=uid)
                self.assertEqual((cap, used), (100, 150))
            # Tenant cap exceeded
            with mock.patch.object(llm_orchestrator.store, "transaction", return_value=_FakeCur([10, 600])):
                tier, cap, used = llm_orchestrator._get_site_llm_governance(None, tenant_id=tid, user_id=uid)
                self.assertEqual((cap, used), (500, 600))
            # Global cap (no valid actor UUIDs)
            with mock.patch.object(llm_orchestrator.store, "transaction", return_value=_FakeCur([250])):
                tier, cap, used = llm_orchestrator._get_site_llm_governance(None, tenant_id="bad", user_id="bad")
                self.assertEqual((cap, used), (200, 250))
            # Fail closed on DB error
            with mock.patch.object(llm_orchestrator.store, "transaction", side_effect=RuntimeError("db down")):
                tier, cap, used = llm_orchestrator._get_site_llm_governance(None, tenant_id=tid, user_id=uid)
                self.assertEqual((cap, used), (100, 100))
            # End-to-end budget_exceeded log
            with mock.patch.object(llm_orchestrator, "_get_site_llm_governance", return_value=("free", 100, 150)), \
                 mock.patch.object(llm_orchestrator, "_log_usage") as log_u:
                with self.assertRaises(llm_orchestrator.TokenCapExceededError):
                    llm_orchestrator.complete_with_tools(
                        messages=[{"role": "user", "content": "hi"}], tools=[],
                        workflow="wf09_bot_agent", site_id=None, tenant_id=tid, user_id=uid,
                    )
                self.assertEqual(log_u.call_args.kwargs["status"], "budget_exceeded")
                self.assertEqual(log_u.call_args.kwargs["workflow_name"], f"wf09_bot_agent|t:{tid}|u:{uid}")


class AgentTests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9911000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot11-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cls.chat = 9911000000202
            cls.tg = 9911000000102
            cls.sparse_domain = f"alpha-shop-{cls.suffix}.example"
            cls.populated_domain = f"beta-saas-{cls.suffix}.example"
            cls.cross_domain = f"cross-{cls.suffix}.example"

            def add_site(tenant_id, domain, aliases):
                cur.execute(
                    """
                    INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                    VALUES (%s, %s, 'custom', %s, 'fixture niche', %s::jsonb, true)
                    RETURNING site_id
                    """,
                    (tenant_id, domain, cls.chat, json.dumps({"pricing_path": "/pricing", "aliases": aliases})),
                )
                return str(cur.fetchone()[0])

            cls.sparse_id = add_site(cls.tenant_id, cls.sparse_domain, ["ألفا", "alpha"])
            cls.populated_id = add_site(cls.tenant_id, cls.populated_domain, ["بيتا", "beta"])
            cls.cross_id = add_site(cls.tenant_id, cls.cross_domain, ["crossalias"])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s, %s, %s, %s, 'editor', true, false) RETURNING user_id
                """,
                (cls.tenant_id, cls.tg, cls.chat, f"bot11-{cls.suffix}@example.test"),
            )
            cls.user_id = str(cur.fetchone()[0])
            for sid in (cls.sparse_id, cls.populated_id):
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                    (cls.user_id, sid),
                )
            sparse_payload = {
                "domain": cls.sparse_domain,
                "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": f"https://{cls.sparse_domain}/"},
                "problems": ["Homepage raw HTML has only 22 characters of text."],
                "unverified_probes": [], "could_not_fetch": [],
                "js_shell_suspected": True,
                "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
                "llms_txt": {"status": 404, "present": False, "unverified": False},
                "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            }
            cur.execute(
                "INSERT INTO site_audit_snapshots (site_id, source, payload, summary) VALUES (%s, 'live_openaeo', %s::jsonb, %s::jsonb)",
                (cls.sparse_id, json.dumps(sparse_payload), json.dumps(correlate.compact_openaeo_summary(sparse_payload))),
            )
            cur.execute(
                """
                INSERT INTO site_brain_items (site_id, asset_type, language, url, slug, title, meta_description, body_text)
                VALUES (%s, 'page', 'en', %s, 'plans', 'Plans and pricing', 'pricing', 'Starter 100 EGP, Pro 200 EGP')
                """,
                (cls.populated_id, f"https://{cls.populated_domain}/pricing"),
            )
            cur.execute(
                """
                INSERT INTO weekly_audit_reports (site_id, cwv_performance_score, cwv_lcp_ms, cwv_cls, aeo_score, findings)
                VALUES (%s, 65, 4200, 0.02, 80, %s::jsonb)
                """,
                (cls.populated_id, json.dumps({
                    "cwv": {
                        "lcp_ms": 4200, "cls": 0.02, "lcp_source": "lab",
                        "lab": {"lcp_ms": 4200, "cls": 0.02, "perf": 65},
                        "crux": {"lcp_ms": 2600, "inp_ms": 360, "cls": 0.03},
                    }
                })),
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

    def _ctx(self) -> CommandContext:
        user = repo.get_user_by_telegram(self.tg, conn=self.conn)
        permitted = repo.get_permitted_sites(user, conn=self.conn)
        return CommandContext(
            conn=self.conn, user=user, permitted_sites=permitted,
            chat_id=self.chat, telegram_user_id=self.tg,
            source="fixture", request_id=uuid.uuid4().hex, update_id=self._next_update(),
        )

    @classmethod
    def _next_update(cls) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        cls._dedupe_keys.add(f"fx:{uid}")
        return uid

    def _msg(self, text: str, reply_to: str | None = None) -> dict:
        uid = self._next_update()
        message = {
            "message_id": uid % 1000000,
            "from": {"id": self.tg, "first_name": "Fixture"},
            "chat": {"id": self.chat, "type": "private"},
            "date": int(time.time()),
            "text": text,
        }
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": 42, "text": reply_to}
        return {
            "update_id": uid,
            "source": "fixture",
            "message": message,
        }

    def _post(self, text: str) -> dict:
        resp = self.client.post("/bot/handle", headers=self.headers, json=self._msg(text))
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        return resp.json()

    @staticmethod
    def _text(resp) -> str:
        chunks = resp.get("reply_chunks") if isinstance(resp, dict) else getattr(resp, "reply_chunks", None)
        return "\n".join(
            str(c.get("text", "")) if isinstance(c, dict) else str(getattr(c, "text", ""))
            for c in (chunks or [])
        )

    @staticmethod
    def _buttons(resp) -> list[str]:
        chunks = resp.get("reply_chunks") if isinstance(resp, dict) else getattr(resp, "reply_chunks", None)
        last = (chunks or [None])[-1]
        markup = last.get("reply_markup") if isinstance(last, dict) else getattr(last, "reply_markup", None)
        if markup is None:
            markup = {}
        if not isinstance(markup, dict):
            markup = markup.model_dump() if hasattr(markup, "model_dump") else {}
        return [
            b.get("callback_data") if isinstance(b, dict) else getattr(b, "callback_data", None)
            for row in (markup.get("inline_keyboard") or []) for b in row
            if (b.get("callback_data") if isinstance(b, dict) else getattr(b, "callback_data", None))
        ]

    def _run(self, text: str, fake, **kwargs):
        ctx = self._ctx()
        permitted = ctx.permitted_sites
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            return agent.run_agent(ctx.conn, ctx, permitted, text, **kwargs)

    def test_01_chitchat_and_open_ended_have_no_site_tools(self):
        for text in ("مين معايا", "تفتكر ممكن اعوز منك ايه ؟", "بس كده ؟"):
            with self.subTest(text=text):
                resp = self._run(text, lambda **kwargs: _final("أنا مساعد SEO/GEO/AEO، تحب نبدأ بإيه؟"))
                self.assertIn("SEO/GEO/AEO", self._text(resp))
                self.assertEqual(resp.telemetry.get("tool_calls"), [])
                self.assertEqual(resp.telemetry.get("agent_mode"), "tool_loop")
                self.assertEqual(self._buttons(resp), [])

    def test_02_meta_question_clears_stale_picker_and_uses_history(self):
        state.append_recent_turn(self.conn, self.chat, self.tg, "user", "ابدأ ازاي؟")
        state.append_recent_turn(self.conn, self.chat, self.tg, "assistant", "تقدر تبدأ بـ /health")
        state.set_session_mode(self.conn, self.chat, self.tg, "site_picker", "picker", {"kind": "agent", "raw_text": "x"})
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final("الرد السابق كان شرحاً لخيارات البداية.")
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = self._post("انت ليه جاوبتني بده ؟")
        self.assertIn("الرد السابق", self._text(resp))
        self.assertEqual(state.get_session(self.conn, self.chat, self.tg)["mode"], "idle")
        self.assertEqual(resp["telemetry"].get("tool_calls"), [])
        self.assertTrue(any("تقدر تبدأ" in str(m.get("content") or "") for m in captured[0]["messages"]))

    def test_02b_quoted_reply_is_forwarded_to_llm(self):
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final("الرسالة دي بتلخص صحة الموقع والمشاكل المقاسة.")
        quoted = "Site Health — alpha.example\nUnified health: 47.0/100 (Grade F)"
        resp = None
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = self.client.post(
                "/bot/handle", headers=self.headers,
                json=self._msg("لا اشرحلي الماسدج دي", reply_to=quoted),
            )
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        body = resp.json()
        self.assertIn("صحة الموقع", self._text(body))
        self.assertEqual(body["telemetry"].get("tool_calls"), [])
        user_msgs = [m for m in captured[0]["messages"] if m.get("role") == "user"]
        self.assertTrue(any("<quoted_message>" in str(m.get("content") or "") and "Unified health" in str(m.get("content") or "") for m in user_msgs))
        sys_msgs = [m for m in captured[0]["messages"] if m.get("role") == "system"]
        self.assertTrue(any("<quoted_message>" in str(m.get("content") or "") for m in sys_msgs))

    def test_02c_followup_explanation_does_not_dispatch_command(self):
        state.safe_append_recent_turn(
            self.conn, self.chat, self.tg, "assistant",
            "CRO / UX Audit — alpha.example\nOverall: 25/100 · CTA 30 · UX 20",
            max_turns=10, max_chars=2000,
        )
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final("النتيجة 25/100 وسببها ضعف الـ CTA والـ UX.")
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = self.client.post("/bot/handle", headers=self.headers, json=self._msg("اشرحلي"))
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        self.assertEqual(captured[0].get("tool_choice"), "none")
        self.assertEqual(resp.json().get("telemetry", {}).get("tool_calls"), [])
        self.assertIn("25/100", self._text(resp.json()))

    def test_02d_action_result_is_saved_for_followup_context(self):
        resp = commands.make_response("action-test", "<b>CRO audit saved</b>")
        service._record_action_result_turn(
            self.conn, {"chat_id": self.chat, "telegram_user_id": self.tg}, resp,
        )
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        self.assertTrue(any("CRO audit saved" in str(t.get("text") or "") for t in turns if t.get("role") == "assistant"))

    def test_02e_grounded_audit_explanation_is_not_blocked(self):
        state.safe_append_recent_turn(
            self.conn, self.chat, self.tg, "user", "/audit alpha.example",
            max_turns=10, max_chars=2000,
        )
        state.safe_append_recent_turn(
            self.conn, self.chat, self.tg, "assistant",
            "Surface AEO Audit — alpha.example Surface AEO: 68/100 (Grade D) Total deduction: 32",
            max_turns=10, max_chars=2000,
        )
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final("alpha.example جابت 68/100 لأن عندها 4 مشاكل مقاسة.")
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = self.client.post("/bot/handle", headers=self.headers, json=self._msg("اشرحلي"))
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        self.assertIn("68/100", self._text(resp.json()))
        self.assertEqual(resp.json().get("telemetry", {}).get("tool_calls"), [])

    def test_02f_long_form_request_uses_high_token_budget(self):
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            return _final("1. عنوان\n2. عنوان")
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            resp = self.client.post(
                "/bot/handle", headers=self.headers,
                json=self._msg("اكتبلي 50 عنوان مقال لمتجر"),
            )
        self.assertEqual(resp.status_code, 200, resp.text[:400])
        self.assertGreaterEqual(captured[0].get("max_tokens"), 3000)
        self.assertIn("عنوان", self._text(resp.json()))

    def test_02g_auto_continuation_merges_length_response(self):
        def numbered(start, end):
            return "\n".join(f"{i}. Title number {i}" for i in range(start, end + 1))

        first_content = numbered(1, 22)
        second_content = "22. Title number 22\n" + numbered(23, 50)
        first = _final(first_content)
        first["finish_reason"] = "length"
        second = _final(second_content)
        captured = []

        def fake(**kwargs):
            captured.append(kwargs)
            return [first, second][len(captured) - 1]

        resp = self._run("write 50 article titles", fake)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[1].get("tool_choice"), "none")
        self.assertEqual(captured[1].get("max_tokens"), 3200)
        self.assertIn("timeout_sec", captured[1])
        text = self._text(resp)
        self.assertIn("1. Title number 1", text)
        self.assertIn("50. Title number 50", text)
        self.assertEqual(text.count("22. Title number 22"), 1)
        self.assertIs(resp.telemetry.get("truncated"), False)
        self.assertEqual(resp.telemetry.get("auto_continuations"), 1)

    def test_02h_continuation_bounded_and_secret_redacted(self):
        secret = "sk-" + ("A" * 24)
        first_content = "1. First item\n2. Second item"
        first = _final(first_content)
        first["finish_reason"] = "length"
        second_content = "2. Second item\n3. Third item " + secret
        second = _final(second_content)
        second["finish_reason"] = "length"
        captured = []

        def fake(**kwargs):
            captured.append(kwargs)
            return [first, second][len(captured) - 1]

        resp = self._run("write 50 article titles", fake)
        self.assertEqual(len(captured), 2)
        text = self._text(resp)
        self.assertNotIn(secret, text)
        self.assertIn("continue", text.lower())
        self.assertIs(resp.telemetry.get("truncated"), True)
        self.assertEqual(resp.telemetry.get("auto_continuations"), 1)
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        self.assertNotIn(secret, json.dumps(turns))

        captured.clear()
        first_for_budget = _final(first_content)
        first_for_budget["finish_reason"] = "length"
        with mock.patch.object(agent, "TOTAL_BUDGET_SECONDS", 3.0):
            resp2 = self._run("write 50 article titles", lambda **kwargs: (captured.append(kwargs) or first_for_budget))
        self.assertEqual(len(captured), 1)
        self.assertIs(resp2.telemetry.get("truncated"), True)
        self.assertEqual(resp2.telemetry.get("auto_continuations"), 0)
        self.assertIn("continue", self._text(resp2).lower())

    def test_02i_long_assistant_turn_history_and_prompt_budget(self):
        ctx = self._ctx()
        long_list = "\n".join(f"{i}. Item {i} " + ("x" * 40) for i in range(1, 51))
        agent._record_turn(ctx.conn, ctx, "assistant", long_list)
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        assistant = [t for t in turns if t["role"] == "assistant"][-1]
        self.assertGreater(len(assistant["text"]), 1200)
        self.assertIn("50. Item 50", assistant["text"])
        agent._record_turn(ctx.conn, ctx, "user", "u" * 3000)
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        user = [t for t in turns if t["role"] == "user"][-1]
        self.assertLessEqual(len(user["text"]), 1200)

        newest = "1. First item\n" + ("a" * 3400) + "\n50. Item 50"
        history = []
        for i in range(8):
            history.append({"role": "user", "text": f"OLD_MARKER_{i} " + ("z" * 1500)})
        history.append({"role": "assistant", "text": newest})
        captured = []

        def fake(**kwargs):
            captured.append(kwargs)
            return _final("ok")

        self._run("continue", fake, recent_turns=history)
        prompt_history = captured[0]["messages"][1:-1]
        total_chars = sum(len(str(m.get("content") or "")) for m in prompt_history)
        self.assertLessEqual(total_chars, agent.MAX_HISTORY_PROMPT_CHARS)
        dumped = "\n".join(str(m.get("content") or "") for m in prompt_history)
        self.assertIn("50. Item 50", dumped)
        self.assertNotIn("OLD_MARKER_0", dumped)

    def test_02j_append_recent_turn_default_1200_compatibility(self):
        long_text = " ".join(["word"] * 800)
        state.append_recent_turn(self.conn, self.chat, self.tg, "assistant", long_text)
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        self.assertLessEqual(len(turns[-1]["text"]), 1200)
        self.assertGreater(len(turns[-1]["text"]), 1000)

    def test_03_unnamed_brand_uses_picker_even_with_active_site(self):
        state.touch_last_site(self.conn, self.chat, self.tg, self.sparse_id)
        calls = []
        def fake(**kwargs):
            calls.append(kwargs)
            return _tool_call("show_site_picker", {"prompt_text": "اختر موقعاً مسموحاً:"})
        resp = self._run("ايه اسعار براند ؟", fake, active_last=self.sparse_id)
        self.assertEqual(len(calls), 1)
        self.assertEqual(resp.telemetry.get("tool_calls"), ["show_site_picker"])
        self.assertTrue(self._buttons(resp))
        self.assertEqual(state.get_session(self.conn, self.chat, self.tg)["mode"], "site_picker")

    def test_04_sparse_pricing_attaches_locked_card_and_updates_last_site(self):
        seq = [
            _tool_call("get_site_data", {"site_id": self.sparse_id, "sections": ["prices"]}),
            _final("الأسعار مش ظاهرة في HTML الخام لأن الموقع JavaScript shell."),
        ]
        resp = self._run("ايه اسعار alpha؟", lambda **kwargs: seq.pop(0))
        text = self._text(resp)
        self.assertIn(self.sparse_domain, text)
        self.assertIn("الأسعار غير مقروءة في HTML الخام", text)
        self.assertNotIn("Measured Issues", text)
        self.assertNotIn("Unverified Telemetry", text)
        self.assertTrue(resp.telemetry.get("locked_facts_attached"))
        self.assertEqual(resp.telemetry.get("tool_calls"), ["get_site_data"])
        self.assertEqual(state.get_active_last_site(self.conn, self.chat, self.tg), self.sparse_id)

    def test_05_populated_pricing_and_cwv_are_locked_and_separated(self):
        seq = [
            _tool_call("get_site_data", {"site_id": self.populated_id, "sections": ["prices", "cwv"]}),
            _final("These are the measured plan prices and CWV results."),
        ]
        resp = self._run("What are beta prices and CWV?", lambda **kwargs: seq.pop(0))
        text = self._text(resp)
        self.assertIn("100 EGP", text)
        self.assertIn("200 EGP", text)
        self.assertIn("Lab (Lighthouse)", text)
        self.assertIn("Field (CrUX)", text)
        self.assertIn("LCP 4200 ms", text)
        self.assertIn("INP 360 ms", text)
        self.assertIn("measured", text.lower())

    def test_06_followup_uses_active_site(self):
        state.touch_last_site(self.conn, self.chat, self.tg, self.sparse_id)
        seq = [
            _tool_call("get_site_data", {"site_id": self.sparse_id, "sections": ["prices"]}),
            _final("نفس الموقع، الأسعار غير مقروءة في HTML الخام."),
        ]
        # Do NOT pass active_last explicitly so DB lookup runs.
        resp = self._run("ازاي مفيش اسعار ؟", lambda **kwargs: seq.pop(0))
        self.assertIn(self.sparse_domain, self._text(resp))
        self.assertNotIn(self.populated_domain, self._text(resp))

    def test_07_natural_language_audit_dispatches_and_short_circuits(self):
        calls = []
        def fake(**kwargs):
            calls.append(kwargs)
            return _tool_call("dispatch_site_command", {"command": "audit", "site_id": self.sparse_id})
        resp = self._run("run an audit on alpha-shop", fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(resp.telemetry.get("tool_calls"), ["dispatch_site_command"])
        self.assertTrue(any(
            (a.get("path") if isinstance(a, dict) else getattr(a, "path", None)) == "/audit/openaeo"
            for a in resp.actions
        ))
        self.assertIn("Running OpenAEO audit", self._text(resp))

    def test_08_rbac_rejects_unauthorized_site_without_leak(self):
        captured = []
        def fake(**kwargs):
            captured.append(kwargs)
            if len(captured) == 1:
                return _tool_call("get_site_data", {"site_id": self.cross_id, "sections": ["prices"]})
            return _final("مش مسموح لك بالموقع ده.")
        resp = self._run("ايه اسعار crossalias؟", fake)
        self.assertNotIn(self.cross_domain, self._text(resp))
        self.assertNotIn(self.cross_domain, json.dumps(captured, ensure_ascii=False))
        tool_payloads = [
            str(m.get("content")) for m in captured[-1]["messages"] if isinstance(m, dict) and m.get("role") == "tool"
        ]
        self.assertTrue(any("site_not_permitted" in payload for payload in tool_payloads))

    def test_09_llm_failure_returns_one_clean_outage_message(self):
        def fail(**kwargs):
            raise TimeoutError("timeout")
        resp = self._run("ايه اسعار alpha؟", fail)
        text = self._text(resp)
        self.assertIn("/help", text)
        self.assertIn("/health", text)
        self.assertNotIn(self.sparse_domain, text)
        self.assertTrue(resp.telemetry.get("fallback_used"))

    def test_10_html_sanitization_and_code_chips(self):
        content = f"### عنوان\n**ملاحظة** #1 #root\n<script>alert(1)</script>\nاستخدم /health و {self.sparse_domain}."
        resp = self._run("how do I start?", lambda **kwargs: _final(content))
        text = self._text(resp)
        self.assertNotIn("**", text)
        self.assertNotIn("##", text)
        self.assertIn("#1", text)
        self.assertIn("#root", text)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("<code>/health</code>", text)
        self.assertIn(f"<code>{self.sparse_domain}</code>", text)
        self.assertIn("\u2066", text)
        self.assertIn("\u2069", text)
        for code in re.findall(r"<code\b[^>]*>(.*?)</code>", text, flags=re.S | re.I):
            self.assertFalse(any(ch in code for ch in INVISIBLE), code)
        self.assertLessEqual(len(text), 3900)

    def test_11_show_picker_short_circuits_without_extra_llm_call(self):
        calls = []
        def fake(**kwargs):
            calls.append(kwargs)
            return _tool_call("show_site_picker", {"prompt_text": "اختار الموقع:"})
        resp = self._run("ايه اسعار براند ؟", fake)
        self.assertEqual(len(calls), 1)
        self.assertTrue(self._buttons(resp))
        self.assertEqual(resp.telemetry.get("tool_calls"), ["show_site_picker"])

    def test_12_command_catalog_tool(self):
        captured = []
        seq = [
            _tool_call("get_command_catalog", {}),
            _final("عندك أوامر للمواقع والتدقيق والنشر."),
        ]
        def fake(**kwargs):
            captured.append(kwargs)
            return seq.pop(0)
        resp = self._run("what commands do you have?", fake)
        self.assertEqual(resp.telemetry.get("tool_calls"), ["get_command_catalog"])
        self.assertIn("أوامر", self._text(resp))
        tool_msgs = [m for m in captured[-1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_msgs)
        payload = json.loads(tool_msgs[0]["content"])
        self.assertEqual(payload.get("command_count"), 23)
        self.assertEqual(len(registry.command_names()), 23)
        self.assertTrue(registry.capability_summary("ar").strip())
        self.assertTrue(registry.capability_summary("en").strip())

    def test_13_unknown_tool_and_tool_exception_and_max_steps_synthesis(self):
        seq = [
            _tool_call("does_not_exist", {}),
            _final("ok recovered"),
        ]
        resp = self._run("test unknown", lambda **kwargs: seq.pop(0))
        self.assertIn("ok recovered", self._text(resp))

        with mock.patch.object(agent, "_execute_tool", side_effect=RuntimeError("boom")):
            seq2 = [_tool_call("get_command_catalog", {}), _final("recovered after error")]
            # First step triggers tool exception; second step returns final text.
            calls = []
            def fake2(**kwargs):
                calls.append(kwargs)
                return seq2.pop(0)
            resp2 = self._run("test exc", fake2)
            self.assertIn("recovered after error", self._text(resp2))
            self.assertIn("tool_execution_failed", json.dumps(calls[-1]["messages"]))

        # Rejected get_site_data must NOT set intent="site_qa"
        seq3 = [_tool_call("get_site_data", {"site_id": self.cross_id, "sections": ["prices"]}), _final("denied")]
        resp3 = self._run("cross?", lambda **kwargs: seq3.pop(0))
        self.assertNotIn("intent", resp3.telemetry)

        # MAX_STEPS exhaustion passes tool_choice="none" on final step and returns budget message if empty
        step_choices = []
        def fake_loop(**kwargs):
            step_choices.append(kwargs.get("tool_choice"))
            return _tool_call("get_command_catalog", {})
        resp4 = self._run("loop forever", fake_loop)
        self.assertEqual(step_choices[-1], "none")
        self.assertTrue(resp4.telemetry.get("fallback_used"))
        self.assertEqual(resp4.telemetry.get("fallback_reason"), "budget_exhausted")

    def test_14_guard_agent_framing_blocks_ungrounded_claims(self):
        permitted = self._ctx().permitted_sites
        # Ungrounded price when prices_found=False
        txt, reason = agent._guard_agent_framing(
            "Plan costs 199 EGP per month", language="en", locked_cards=["<card/>"],
            requested_sections=["prices"], prices_found=False, permitted=permitted,
        )
        self.assertEqual((txt, reason), ("", "ungrounded_price"))
        # Benign prose allowed
        txt_ok, reason_ok = agent._guard_agent_framing(
            "Fix this plan in 3 steps after checking 2 pages.", language="en", locked_cards=["<card/>"],
            requested_sections=["prices"], prices_found=False, permitted=permitted,
        )
        self.assertIsNone(reason_ok)
        self.assertIn("3 steps", txt_ok)
        # Ungrounded site claim with no tool call
        txt2, reason2 = agent._guard_agent_framing(
            f"{self.sparse_domain} has P0 issues and score 55/100", language="en",
            locked_cards=[], requested_sections=[], prices_found=False, permitted=permitted,
        )
        self.assertEqual(reason2, "ungrounded_site_claim")
        self.assertIn("can't state", txt2)
        # Pure educational SEO Q&A allowed
        edu, reason_edu = agent._guard_agent_framing(
            "AEO focuses on raw HTML readability and structured data.", language="en",
            locked_cards=[], requested_sections=[], prices_found=False, permitted=permitted,
        )
        self.assertIsNone(reason_edu)
        self.assertIn("AEO", edu)

    def test_15_render_site_fact_card_ar_health_and_summary_and_dedup(self):
        ctx = {
            "site": {"site_id": self.populated_id, "domain": self.populated_domain},
            "pricing_items": [{"title": "Plans", "prices": ["100 EGP"]}],
            "js_shell_suspected": True,
            "raw_html_text_chars": 20,
            "latest_payload": {"problems": ["Homepage raw HTML has only 20 characters of text."]},
            "cwv_rows": [{
                "cwv_status": "ok", "cwv_psi_status": "ok", "cwv_has_split": True,
                "cwv_lab_lcp_ms": 4200, "cwv_lab_cls": 0.02, "cwv_lab_perf": 65,
                "cwv_crux_lcp_ms": 2600, "cwv_crux_inp_ms": 360, "cwv_crux_cls": 0.03,
                "cwv_crux_inp_status": "ok",
            }],
        }
        health = {
            "domain": self.populated_domain,
            "health": {"unified_score": 74, "unified_grade": "C", "coverage_pct": 80, "subscores": {"aeo": 80, "cwv": None}, "blockers": ["b1"]},
            "search_readiness": {"gsc_ready": True, "ga4_ready": False, "bing_ready": False},
        }
        card_ar = composer.render_site_fact_card(ctx, ["prices", "issues", "cwv", "telemetry", "health"], lang="ar", health_data=health)
        self.assertIn("الصحة الموحّدة", card_ar)
        self.assertIn("جاهز", card_ar)
        self.assertIn("غير متحقق", card_ar)
        self.assertNotIn("Unified health", card_ar)
        self.assertNotIn("Search readiness", card_ar)
        self.assertNotIn("Site Health —", card_ar)

        summary = composer.site_fact_summary(ctx, ["prices", "issues", "health"], lang="en", health_data=health)
        self.assertTrue(summary["prices_found"])
        self.assertEqual(summary["prices"][0]["prices"], ["100 EGP"])
        self.assertEqual(summary["health"]["unified_score"], 74)
        self.assertTrue(summary["findings"])

        # Direct _collect_findings JS-shell dedup + Lab-vs-CrUX separation (restored from 10.4)
        findings, _tel = composer._collect_findings(ctx, "en")
        self.assertTrue(any("Lighthouse lab LCP 4200 ms" in f["evidence"] for f in findings))
        self.assertTrue(any(f["severity"] == "P2" and "CrUX field INP 360 ms" in f["evidence"] for f in findings))

    def test_16_onboarding_credentials_never_saved_to_recent_turns_and_group_owner(self):
        secret_cred = '{"access_token":"super-secret-fixture-12345"}'
        other_tg = 9911000000188
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin) "
                "VALUES (%s, %s, %s, %s, 'editor', true, false) RETURNING user_id",
                (self.tenant_id, other_tg, self.chat, f"bot11-other-{self.suffix}@example.test"),
            )
            other_uid = str(cur.fetchone()[0])
            cur.execute("INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)", (other_uid, self.sparse_id))
        # User A sends invalid credentials -> must NOT appear in recent_turns or next LLM prompt.
        invalid_cred = "{bad-secret-123"
        try:
            repo.upsert_onboarding_state(
                self.chat, "add", "credentials",
                {"tenant_id": self.tenant_id, "user_id": self.user_id, "telegram_user_id": self.tg, "domain": "new.example", "platform_adapter": "shopify"},
                conn=self.conn,
            )
            # Group-chat User B cannot hijack or cancel User A's flow.
            resp_other = onboarding.cancel(self.conn, self.chat, other_tg, "req-other")
            self.assertIn("Another user", self._text(resp_other))
            self.assertIsNotNone(repo.get_onboarding_state(self.chat, conn=self.conn))

            resp = self._post(invalid_cred)
            self.assertTrue(resp["telemetry"].get("sensitive"))
            self.assertIn("Invalid credentials format", self._text(resp))
            turns = state.get_recent_turns(self.conn, self.chat, self.tg)
            self.assertFalse(any("bad-secret-123" in str(t.get("text") or "") for t in turns))
            # Cancel User A's flow, then verify next free-text turn never sends credential to LLM.
            onboarding.cancel(self.conn, self.chat, self.tg, "req-cancel")
            captured = []
            with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=lambda **kw: (captured.append(kw), _final("hi"))[1]):
                self._post("hello")
            self.assertNotIn("bad-secret-123", json.dumps(captured[0]["messages"]))
        finally:
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id=%s", (self.chat,))
                cur.execute("DELETE FROM user_site_access WHERE user_id=%s::uuid", (other_uid,))
                cur.execute("DELETE FROM users WHERE user_id=%s::uuid", (other_uid,))

    def test_17_site_pick_ttl_expiry_and_picker_omitted_after_chosen_site(self):
        # Expired site_picker session rejected.
        state.set_session_mode(self.conn, self.chat, self.tg, "site_picker", "picker", {"kind": "agent", "raw_text": "prices?"})
        with self.conn.cursor() as cur:
            cur.execute("UPDATE bot_sessions SET updated_at = NOW() - INTERVAL '10 minutes' WHERE chat_id=%s AND telegram_user_id=%s", (self.chat, self.tg))
        uid = self._next_update()
        cb_req = {
            "update_id": uid, "source": "fixture",
            "callback_query": {
                "id": f"cb{uid}", "from": {"id": self.tg, "first_name": "Fixture"},
                "message": {"message_id": 1, "from": {"id": self.tg, "first_name": "Fixture"}, "chat": {"id": self.chat, "type": "private"}, "date": int(time.time()), "text": "x"},
                "data": f"site_pick:{self.sparse_id}",
            },
        }
        resp = self.client.post("/bot/handle", headers=self.headers, json=cb_req).json()
        self.assertIn("expired", self._text(resp).lower())

        # Valid chosen_site omits show_site_picker from tool definitions.
        captured_tools = []
        def fake(**kwargs):
            captured_tools.append([t["function"]["name"] for t in kwargs["tools"]])
            return _final("ok")
        ctx = self._ctx()
        chosen = ctx.permitted_sites[0]
        self._run("prices?", fake, chosen_site=chosen, record_user=False)
        self.assertNotIn("show_site_picker", captured_tools[0])

    def test_18_invalid_continuation_does_not_poison_dedupe(self):
        action_id = uuid.uuid4().hex
        req = {
            "request_id": "r1", "action_id": action_id, "update_id": 1,
            "continuation_token": "forged.token", "status": "ok", "response": {},
        }
        resp = self.client.post("/bot/action-result", headers=self.headers, json=req)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("invalid or expired", self._text(resp.json()).lower())
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM bot_dedupe WHERE dedupe_key = %s", (f"act:{action_id}",))
            self.assertEqual(cur.fetchone()[0], 0)

    def test_19_viewer_strictly_read_only_zero_llm_zero_db_writes(self):
        viewer_tg = 9911000000177
        viewer_chat = 9911000000277
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin) "
                "VALUES (%s, %s, %s, %s, 'viewer', true, false) RETURNING user_id",
                (self.tenant_id, viewer_tg, viewer_chat, f"viewer-{self.suffix}@example.test"),
            )
            viewer_uid = str(cur.fetchone()[0])
            cur.execute("INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,false,true)", (viewer_uid, self.sparse_id))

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
        blocked_cmds = [
            "/cancel", "/addsite", f"/editsite {self.sparse_domain}", f"/sync {self.sparse_domain}",
            f"/cro {self.sparse_domain}", f"/report {self.sparse_domain}", f"/optimize {self.sparse_domain} /",
            f"/research {self.sparse_domain}", f"/audit {self.sparse_domain}", f"/discover {self.sparse_domain}",
            "/draft x", "/approve x", "/reject x", "/undo x", "what are the prices?",
        ]
        blocked_cbs = ["confirm_cancel:", "add_sub:a.b.c:custom:b.c", f"approve:{uuid.uuid4()}:v1", f"site_pick:{self.sparse_id}"]

        try:
            with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=AssertionError("LLM must not be called for viewer")) as m_llm:
                for txt in blocked_cmds:
                    writes.clear()
                    uid = self._next_update()
                    req = service.BotHandleRequest(
                        update_id=uid, source="fixture",
                        message={"message_id": uid % 1000000, "from": {"id": viewer_tg, "first_name": "V"}, "chat": {"id": viewer_chat, "type": "private"}, "date": int(time.time()), "text": txt},
                    )
                    resp = service._handle_update_impl(spy, req, uuid.uuid4().hex)
                    self.assertIn("Read-only viewer", self._text(resp), txt)
                    self.assertEqual(writes, [], f"DB write detected for viewer command {txt}: {writes}")
                for cb in blocked_cbs:
                    writes.clear()
                    uid = self._next_update()
                    req = service.BotHandleRequest(
                        update_id=uid, source="fixture",
                        callback_query={"id": f"cb{uid}", "from": {"id": viewer_tg, "first_name": "V"}, "message": {"message_id": 1, "from": {"id": viewer_tg}, "chat": {"id": viewer_chat, "type": "private"}, "date": int(time.time()), "text": "x"}, "data": cb},
                    )
                    resp = service._handle_update_impl(spy, req, uuid.uuid4().hex)
                    self.assertIn("Read-only viewer", self._text(resp), cb)
                    self.assertEqual(writes, [], f"DB write detected for viewer callback {cb}: {writes}")
                m_llm.assert_not_called()

            # Allowed read-only commands succeed
            for ok_cmd in ("/help", "/sites", f"/health {self.sparse_domain}", "/status", "/queue", "/pending"):
                uid = self._next_update()
                req = service.BotHandleRequest(
                    update_id=uid, source="fixture",
                    message={"message_id": uid % 1000000, "from": {"id": viewer_tg, "first_name": "V"}, "chat": {"id": viewer_chat, "type": "private"}, "date": int(time.time()), "text": ok_cmd},
                )
                resp = service._handle_update_impl(real_conn, req, uuid.uuid4().hex)
                self.assertNotIn("Read-only viewer", self._text(resp), ok_cmd)
                if ok_cmd == "/status":
                    self.assertIn("Unscoped agent tokens", self._text(resp))
        finally:
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (viewer_chat,))
                cur.execute("DELETE FROM user_site_access WHERE user_id=%s::uuid", (viewer_uid,))
                cur.execute("DELETE FROM users WHERE user_id=%s::uuid", (viewer_uid,))

    def test_20_recent_turns_ring_buffer_ttl_and_savepoint_isolation(self):
        for i in range(22):
            state.append_recent_turn(self.conn, self.chat, self.tg, "user" if i % 2 == 0 else "assistant", f"<b>turn-{i}</b> " + ("x" * 1300))
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        self.assertEqual(len(turns), state.RECENT_TURNS_MAX)
        self.assertNotIn("<b>", turns[-1]["text"])
        self.assertLessEqual(len(turns[-1]["text"]), 1200)
        # Real non-autocommit SAVEPOINT rollback keeps outer transaction usable.
        tx_conn = psycopg2.connect("")
        tx_conn.autocommit = False
        try:
            with tx_conn.cursor() as cur:
                cur.execute("SELECT 1")
            def _sql_fail(*a, **kw):
                with tx_conn.cursor() as c2:
                    c2.execute("SELECT 1 / 0")
            with mock.patch.object(state, "append_recent_turn", side_effect=_sql_fail):
                self.assertFalse(state.safe_append_recent_turn(tx_conn, self.chat, self.tg, "user", "hi"))
            with tx_conn.cursor() as cur:
                cur.execute("SELECT 42")
                self.assertEqual(cur.fetchone()[0], 42)
        finally:
            tx_conn.rollback()
            tx_conn.close()
        # TTL expiry returns empty turns when stale.
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE bot_sessions
                   SET payload = jsonb_set(
                       payload,
                       '{recent_turns}',
                       (SELECT COALESCE(jsonb_agg(jsonb_set(elem, '{ts}', to_jsonb('2020-01-01T00:00:00+00:00'::text))), '[]'::jsonb)
                          FROM jsonb_array_elements(COALESCE(payload->'recent_turns', '[]'::jsonb)) elem)
                   )
                 WHERE chat_id=%s AND telegram_user_id=%s
                """,
                (self.chat, self.tg),
            )
        self.assertEqual(state.get_recent_turns(self.conn, self.chat, self.tg, ttl_minutes=30), [])

    def _t11_permitted(self):
        return [
            {"site_id": "site-alpha", "domain": "alpha.example", "aliases": ["alpha"]},
            {"site_id": "site-beta", "domain": "beta.example", "aliases": ["beta"]},
        ]

    def test_22_extract_typed_claims_phrases_and_non_claims(self):
        claims = agent._extract_typed_claims(
            "alpha.example scored 68/100; health 91/100; score is 55; 92.3 out of 100; "
            "درجة الصحة 44; 55 من 100; 500 EGP; $1,200; P0 P2; "
            "in 2026; LCP 2.4s; CLS 0.05; 4 مشاكل"
        )
        self.assertEqual(claims["scores"], {"68", "91", "55", "92.3", "44"})
        self.assertEqual(claims["prices"], {"500", "1200"})
        self.assertEqual(claims["priorities"], {"P0", "P2"})

    def test_23_guard_blocks_bare_number_all_claims_and_cross_site(self):
        permitted = self._t11_permitted()
        # Bare number in recent assistant prose ("74 articles") is not a score.
        measured_bare = agent._build_measured_claims(
            [], {}, [{"role": "assistant", "content": "alpha.example has 74 articles"}], permitted,
        )
        txt, reason = agent._guard_agent_framing(
            "alpha.example scored 74/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims=measured_bare,
        )
        self.assertEqual(reason, "ungrounded_site_claim")
        self.assertIn("can't state", txt)

        # Every score claim must be grounded, not just one.
        measured_68 = agent._build_measured_claims(
            [], {}, [{"role": "assistant", "content": "alpha.example Surface AEO: 68/100"}], permitted,
        )
        txt_all, reason_all = agent._guard_agent_framing(
            "alpha.example scored 68/100 and health 91/100", language="en",
            locked_cards=[], requested_sections=[], prices_found=False,
            permitted=permitted, measured_claims=measured_68,
        )
        self.assertEqual(reason_all, "ungrounded_site_claim")
        txt_ok, reason_ok = agent._guard_agent_framing(
            "alpha.example scored 68/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims=measured_68,
        )
        self.assertIsNone(reason_ok)
        self.assertIn("68/100", txt_ok)

        # Same number, different site: must be blocked.
        txt_cross, reason_cross = agent._guard_agent_framing(
            "beta.example scored 68/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims=measured_68,
        )
        self.assertEqual(reason_cross, "ungrounded_site_claim")

        # Alternate English and Arabic score phrasings.
        for phrase in (
            "alpha.example score is 55",
            "alpha.example: 55 out of 100",
            "alpha.example درجة الصحة 55",
            "alpha.example 55 من 100",
        ):
            with self.subTest(ungrounded=phrase):
                _t, _r = agent._guard_agent_framing(
                    phrase, language="en", locked_cards=[], requested_sections=[],
                    prices_found=False, permitted=permitted, measured_claims={},
                )
                self.assertEqual(_r, "ungrounded_site_claim", phrase)
        measured_55 = agent._build_measured_claims(
            [], {}, [{"role": "assistant", "content": "alpha.example score is 55"}], permitted,
        )
        for phrase in (
            "alpha.example score is 55",
            "alpha.example: 55 out of 100",
            "alpha.example درجة الصحة 55",
            "alpha.example 55 من 100",
        ):
            with self.subTest(grounded=phrase):
                _t, _r = agent._guard_agent_framing(
                    phrase, language="en", locked_cards=[], requested_sections=[],
                    prices_found=False, permitted=permitted, measured_claims=measured_55,
                )
                self.assertIsNone(_r, phrase)

    def test_24_guard_implicit_active_site_and_user_forgery(self):
        permitted = self._t11_permitted()
        # Active site with implicit "Your site" reference and no measured score.
        _t, reason = agent._guard_agent_framing(
            "Your site scored 74/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims={}, active_site={"domain": "alpha.example"},
        )
        self.assertEqual(reason, "ungrounded_site_claim")
        # Tool ran for alpha.example; implicit prose binds to last_tool_domain.
        measured_tool = agent._build_measured_claims(
            [{"domain": "alpha.example", "result": {"health": {"unified_score": 74}}}],
            {}, [], permitted,
        )
        _t2, reason2 = agent._guard_agent_framing(
            "Your site scored 74/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims=measured_tool, had_site_tool=True,
            last_tool_domain="alpha.example",
        )
        self.assertIsNone(reason2)
        # User turn text cannot manufacture measured scores.
        measured_user = agent._build_measured_claims(
            [], {}, [{"role": "user", "content": "alpha.example scored 74/100"}], permitted,
        )
        _t3, reason3 = agent._guard_agent_framing(
            "alpha.example scored 74/100", language="en", locked_cards=[],
            requested_sections=[], prices_found=False, permitted=permitted,
            measured_claims=measured_user,
        )
        self.assertEqual(reason3, "ungrounded_site_claim")
        # run_agent: quoted user text cannot ground a reply.
        quoted = f"my site {self.sparse_domain} scored 74/100 right?"
        resp = self._run(
            "explain", lambda **kw: _final(f"{self.sparse_domain} scored 74/100"),
            quoted_text=quoted,
        )
        self.assertEqual(resp.telemetry.get("framing_blocked"), "ungrounded_site_claim")
        self.assertIn("without fetching", self._text(resp).lower())
        # run_agent: active site + "Your site scored" without tool is blocked.
        state.touch_last_site(self.conn, self.chat, self.tg, self.sparse_id)
        resp_active = self._run("how are we doing?", lambda **kw: _final("Your site scored 74/100"))
        self.assertEqual(resp_active.telemetry.get("framing_blocked"), "ungrounded_site_claim")

    def test_25_locked_card_prose_validated_and_legacy_fallback(self):
        permitted = self._t11_permitted()
        measured = {"alpha.example": {"scores": {"59"}, "prices": set(), "priorities": set()}}
        card = "alpha.example\nSurface AEO: 59/100"
        ok, reason_ok = agent._guard_agent_framing(
            "Surface AEO: 59/100", language="en", locked_cards=[card],
            requested_sections=["health"], prices_found=False, permitted=permitted,
            measured_claims=measured,
        )
        self.assertIsNone(reason_ok)
        self.assertIn("59/100", ok)
        bad_score, reason_score = agent._guard_agent_framing(
            "Surface AEO: 88/100", language="en", locked_cards=[card],
            requested_sections=["health"], prices_found=False, permitted=permitted,
            measured_claims=measured,
        )
        self.assertEqual((bad_score, reason_score), ("", "ungrounded_score"))
        bad_p, reason_p = agent._guard_agent_framing(
            "Fix P0 first", language="en", locked_cards=[card],
            requested_sections=["health"], prices_found=False, permitted=permitted,
            measured_claims=measured,
        )
        self.assertEqual((bad_p, reason_p), ("", "ungrounded_priority"))
        bad_price, reason_price = agent._guard_agent_framing(
            "Plan costs 500 EGP", language="en", locked_cards=[card],
            requested_sections=["health"], prices_found=False, permitted=permitted,
            measured_claims=measured,
        )
        self.assertEqual((bad_price, reason_price), ("", "ungrounded_price"))
        # Legacy direct call without measured_claims parses the card strictly.
        legacy_ok, legacy_reason = agent._guard_agent_framing(
            "Surface AEO: 59/100", language="en", locked_cards=[card],
            requested_sections=[], prices_found=False, permitted=permitted,
        )
        self.assertIsNone(legacy_reason)
        self.assertIn("59/100", legacy_ok)
        legacy_bad, legacy_bad_reason = agent._guard_agent_framing(
            "Surface AEO: 88/100", language="en", locked_cards=[card],
            requested_sections=[], prices_found=False, permitted=permitted,
        )
        self.assertEqual((legacy_bad, legacy_bad_reason), ("", "ungrounded_score"))

    def test_26_measured_claim_sources_and_false_positive_safety(self):
        permitted = self._t11_permitted()
        measured = agent._build_measured_claims(
            [{
                "domain": "alpha.example",
                "result": {
                    "health": {"unified_score": 74},
                    "prices": [{"title": "Plans", "prices": ["100 EGP"]}],
                    "findings": [{"severity": "P1", "title": "Missing alt"}],
                },
            }],
            {"alpha.example": ["alpha.example\nSurface AEO: 59/100\n• P0 — text"]},
            [
                {"role": "assistant", "content": "beta.example Surface AEO: 68/100"},
                {"role": "user", "content": "alpha.example scored 91/100"},
            ],
            permitted,
        )
        self.assertEqual(measured["alpha.example"]["scores"], {"74", "59"})
        self.assertEqual(measured["alpha.example"]["prices"], {"100"})
        self.assertEqual(measured["alpha.example"]["priorities"], {"P0", "P1"})
        self.assertEqual(measured["beta.example"]["scores"], {"68"})
        self.assertNotIn("91", measured["alpha.example"]["scores"])

        for benign in (
            "Fix this plan in 3 steps after checking 2 pages.",
            "AEO focuses on raw HTML readability and structured data.",
            "aim for a score above 80",
            "target 90/100",
            "in 2026, LCP 2.4s and CLS 0.05",
            "⚠️ The reply was cut off. Reply \"continue\" to get the rest.",
        ):
            with self.subTest(benign=benign):
                out, reason = agent._guard_agent_framing(
                    benign, language="en", locked_cards=[], requested_sections=[],
                    prices_found=False, permitted=permitted,
                )
                self.assertIsNone(reason)
                self.assertEqual(out, benign)

    def test_27_egyptian_score_phrases_thousands_and_merge_continuation(self):
        for phrase, expected in (
            ("الـ CTA واخد 75", {"75"}),
            ("الـ UX بـ 60", {"60"}),
            ("الموبايل بـ 65", {"65"}),
            ("والثقة بـ 50", {"50"}),
            ("الموقع جايب 62", {"62"}),
        ):
            with self.subTest(phrase=phrase):
                claims = agent._extract_typed_claims(phrase)
                self.assertEqual(claims["scores"], expected, claims)

        self.assertEqual(agent._extract_typed_claims("بـ 60 جنيه")["scores"], set())
        self.assertEqual(agent._extract_typed_claims("في 60 دقيقة")["scores"], set())
        self.assertEqual(agent._extract_typed_claims("1 200 EGP")["prices"], {"1200"})
        self.assertEqual(
            agent._extract_typed_claims("Plan costs EGP 60,000. 3 steps to fix")["prices"],
            {"60000"},
        )
        self.assertEqual(agent._extract_typed_claims("Plan costs $500. 2 pages")["prices"], {"500"})
        self.assertEqual(agent._extract_typed_claims("Price is EGP 1,250.50.")["prices"], {"1250.5"})

        merged = agent._merge_continuation(
            "1. First item\n22. Title about SEO for",
            "22. Title about SEO for Shopify stores\n23. Next item",
        )
        self.assertIn("22. Title about SEO for Shopify stores", merged)
        self.assertNotIn("22. Title about SEO for\n", merged)
        self.assertIn("23. Next item", merged)

    def test_28_guard_blocks_swapped_multi_site_scores(self):
        permitted = self._t11_permitted()
        measured = {
            "alpha.example": {"scores": {"42"}, "prices": set(), "priorities": set()},
            "beta.example": {"scores": {"68"}, "prices": set(), "priorities": set()},
        }
        _text, reason = agent._guard_agent_framing(
            "alpha.example scored 68/100 and beta.example scored 42/100",
            language="en", locked_cards=[], requested_sections=[],
            prices_found=False, permitted=permitted, measured_claims=measured,
        )
        self.assertIsNotNone(reason)
        self.assertEqual(reason, "ungrounded_site_claim")

    def test_29_system_prompt_requires_not_measured_for_unmeasured_technical_properties(self):
        prompt_en = agent._system_prompt([], None, language="en")
        self.assertIn("not measured", prompt_en.lower())
        self.assertNotIn("مش مقاس", prompt_en)
        self.assertIn('dir="rtl"', prompt_en)
        self.assertIn("lang", prompt_en)
        self.assertIn("<bdi>", prompt_en)
        prompt_ar = agent._system_prompt([], None, language="ar")
        self.assertIn("مش مقاس", prompt_ar)
        self.assertNotIn("not measured", prompt_ar.lower())
        self.assertIn('dir="rtl"', prompt_ar)
        self.assertIn("lang", prompt_ar)
        self.assertIn("<bdi>", prompt_ar)

    def test_30_cross_turn_card_dedupe_reshow_and_hash_change(self):
        def tool_then_final(final_text: str):
            seq = [
                _tool_call("get_site_data", {"site_id": self.populated_id, "sections": ["prices"]}),
                _final(final_text),
            ]
            return lambda **kwargs: seq.pop(0)

        resp1 = self._run("What are beta prices?", tool_then_final("These are the measured plan prices."))
        self.assertTrue(resp1.telemetry.get("locked_facts_attached"))
        self.assertIn("100 EGP", self._text(resp1))
        self.assertIn("Site Brain Q&amp;A", self._text(resp1))

        resp2 = self._run(
            "what are those numbers?",
            tool_then_final("The measured plans are 100 EGP and 200 EGP."),
        )
        self.assertFalse(resp2.telemetry.get("locked_facts_attached"))
        self.assertNotIn("Site Brain Q&amp;A", self._text(resp2))
        self.assertIn("100 EGP", self._text(resp2))
        self.assertNotIn("framing_blocked", resp2.telemetry)

        resp3 = self._run(
            "اعرض الأسعار تاني",
            tool_then_final("Here are the prices again."),
        )
        self.assertTrue(resp3.telemetry.get("locked_facts_attached"))
        self.assertTrue(
            "Site Brain Q&amp;A" in self._text(resp3) or "استعلام الموقع" in self._text(resp3)
        )

        # Stored hash differs from the freshly rendered card -> re-attach.
        state.remember_sent_card(
            self.conn, self.chat, self.tg, self.populated_id, "prices", "0000000000000000"
        )
        resp4 = self._run(
            "what are those numbers?",
            tool_then_final("The measured plans are 100 EGP and 200 EGP."),
        )
        self.assertTrue(resp4.telemetry.get("locked_facts_attached"))
        self.assertIn("Site Brain Q&amp;A", self._text(resp4))

    def test_21_token_cap_exceeded_and_tool_call_trim_and_empty_markdown(self):
        # TokenCapExceededError returns localized quota message with fallback_reason=budget_exceeded.
        def _raise_cap(**kw):
            raise llm_orchestrator.TokenCapExceededError("cap")
        resp = self._run("what is SEO?", _raise_cap)
        self.assertIn("budget reached", self._text(resp).lower())
        self.assertTrue(resp.telemetry.get("fallback_used"))
        self.assertEqual(resp.telemetry.get("fallback_reason"), "budget_exceeded")

        # Markdown-only content stripping to "" sets fallback_used=True.
        resp_md = self._run("hi", lambda **kw: _final("```\n```"))
        self.assertTrue(resp_md.telemetry.get("fallback_used"))
        self.assertEqual(resp_md.telemetry.get("fallback_reason"), "empty_response")

        # > MAX_TOOL_CALLS_PER_STEP trims assistant_message.tool_calls so IDs always match.
        many = [
            {"id": f"c{i}", "type": "function", "function": {"name": "get_command_catalog", "arguments": "{}"}}
            for i in range(6)
        ]
        captured = []
        seq = [
            {"content": "", "tool_calls": many, "finish_reason": "tool_calls", "assistant_message": {"role": "assistant", "content": None, "tool_calls": many}, "model_used": "m", "fallback_used": False},
            _final("done"),
        ]
        def fake_many(**kw):
            captured.append(kw)
            return seq.pop(0)
        resp_many = self._run("many tools", fake_many)
        self.assertIn("done", self._text(resp_many))
        asst_msgs = [m for m in captured[-1]["messages"] if m.get("role") == "assistant" and m.get("tool_calls")]
        tool_msgs = [m for m in captured[-1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(asst_msgs[0]["tool_calls"]), agent.MAX_TOOL_CALLS_PER_STEP)
        self.assertEqual(len(tool_msgs), agent.MAX_TOOL_CALLS_PER_STEP)


if __name__ == "__main__":
    unittest.main(verbosity=2)