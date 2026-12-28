"""T2/H6 tests: shared secret redaction across bot persistence and prompt egress."""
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

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.bot import agent, repo, service, state
from worker.bot.commands import CommandContext
from worker.bot.models import BotHandleRequest


def _fake_sk() -> str:
    return "sk-" + "proj-" + ("A" * 24)


def _fake_tg() -> str:
    return "123456789:" + ("B" * 35)


def _fake_env() -> str:
    return "env-" + "secret-" + ("Z" * 20)


class RedactionPatternTests(unittest.TestCase):
    def test_redacts_common_secret_shapes_and_keeps_context_readable(self):
        from worker.bot.sanitize import contains_secret, redact_secrets

        cases = [
            ("telegram", _fake_tg()),
            ("openrouter", "sk-" + "or-v1-" + ("A" * 24)),
            ("openai", "sk-" + "proj-" + ("C" * 24)),
            ("anthropic", "sk-" + "ant-" + "api03-" + ("D" * 24)),
            ("google", "AIza" + ("E" * 35)),
            ("github", "ghp_" + ("F" * 36)),
            ("aws", "AKIA" + ("G" * 16)),
            ("slack", "xoxb-" + "1234567890-" + ("H" * 20)),
            ("stripe", "sk_" + "live_" + ("I" * 24)),
            ("bearer", "Bearer " + ("J" * 24)),
            ("jwt", "eyJ" + ("K" * 12) + ".eyJ" + ("L" * 12) + "." + ("M" * 12)),
            ("pem", "-----" + "BEGIN RSA PRIVATE KEY-----\n" + ("N" * 32) + "\n-----" + "END RSA PRIVATE KEY-----"),
            ("db-url", "postgresql://user:" + ("P" * 16) + "@db.example.test:5432/app"),
            ("kv-equals", "api_key=" + ("Q" * 24)),
            ("kv-colon", "password: " + ("R" * 16)),
            ("json", '{"api_key": "' + ("S" * 24) + '"}'),
            ("authorization", "Authorization: Bearer " + ("T" * 24)),
            ("x-api-key", "x-api-key: " + ("U" * 24)),
            ("natural", "my password is " + ("V" * 16)),
        ]
        for name, secret in cases:
            with self.subTest(name=name):
                out = redact_secrets("value: " + secret)
                self.assertNotIn(secret, out)
                self.assertIn("[REDACTED]", out)
                self.assertTrue(contains_secret(secret))

        self.assertIn(
            "postgresql://user:[REDACTED]@db.example.test:5432/app",
            redact_secrets("postgresql://user:" + ("P" * 16) + "@db.example.test:5432/app"),
        )
        self.assertEqual(
            redact_secrets("api_key=" + ("Q" * 24)),
            "api_key=[REDACTED]",
        )
        self.assertEqual(
            redact_secrets('{"api_key": "' + ("S" * 24) + '"}'),
            '{"api_key": "[REDACTED]"}',
        )
        self.assertEqual(
            redact_secrets("redis://:" + ("L" * 16) + "@host:6379"),
            "redis://:[REDACTED]@host:6379",
        )
        self.assertEqual(redact_secrets('{"api_key": ""}'), '{"api_key": ""}')
        self.assertFalse(contains_secret('{"api_key": ""}'))

    def test_redacts_exact_runtime_env_values_without_caching(self):
        from worker.bot.sanitize import contains_secret, redact_secrets

        secret = _fake_env()
        with mock.patch.dict(os.environ, {"FAKE_API_KEY": secret}, clear=False):
            out = redact_secrets("the runtime value is " + secret)
            self.assertNotIn(secret, out)
            self.assertIn("[REDACTED]", out)
            self.assertTrue(contains_secret("x " + secret))
        # Patched env must not leak into a later call after it is removed.
        self.assertEqual(redact_secrets("now " + secret), "now " + secret)
        self.assertFalse(contains_secret("now " + secret))

        extra = "extra-" + ("Y" * 20)
        self.assertNotIn(extra, redact_secrets("prefix " + extra, extra_secrets=[extra]))
        self.assertTrue(contains_secret("prefix " + extra, extra_secrets=[extra]))

    def test_innocent_text_is_not_mangled(self):
        from worker.bot.sanitize import contains_secret, redact_secrets

        innocent = [
            "https://example.com/products/123",
            "visit example.com and /health or /remember",
            "price 1500 EGP or $49",
            "score: 92.3 and LCP 2.4s",
            "how do I rotate my api key?",
            "password reset page returns 404",
        ]
        for text in innocent:
            with self.subTest(text=text):
                self.assertEqual(redact_secrets(text), text)
                self.assertFalse(contains_secret(text))


class RedactionDBTests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9927000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        cls.chat = 9927000000201
        cls.tg = 9927000000101
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"redact-{cls.suffix}",))
            cls.tenant = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s::uuid, %s, %s, %s, 'editor', true, false)
                RETURNING user_id
                """,
                (cls.tenant, cls.tg, cls.chat, f"redact-{cls.suffix}@example.test"),
            )
            cls.user_id = str(cur.fetchone()[0])

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = %s", (cls.chat,))
            cur.execute("DELETE FROM bot_memories WHERE tenant_id = %s::uuid", (cls.tenant,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = %s", (cls.chat,))
            if cls._dedupe_keys:
                cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key = ANY(%s)", (list(cls._dedupe_keys),))
            cur.execute("DELETE FROM users WHERE user_id = %s::uuid", (cls.user_id,))
            cur.execute("DELETE FROM tenants WHERE tenant_id = %s::uuid", (cls.tenant,))
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = %s", (self.chat,))
            cur.execute("DELETE FROM bot_memories WHERE tenant_id = %s::uuid", (self.tenant,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = %s", (self.chat,))

    def _raw_payload(self) -> dict:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s",
                (self.chat, self.tg),
            )
            row = cur.fetchone()
        return row[0] if row and isinstance(row[0], dict) else {}

    def test_recent_turns_redact_user_assistant_and_quoted_text(self):
        secret = _fake_sk()
        quoted = "<quoted_message> old reply " + secret + "</quoted_message>"
        self.assertTrue(state.append_recent_turn(self.conn, self.chat, self.tg, "user", quoted))
        self.assertTrue(state.safe_append_recent_turn(self.conn, self.chat, self.tg, "assistant", "your token is " + _fake_tg()))
        payload = self._raw_payload()
        serial = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(secret, serial)
        self.assertNotIn(_fake_tg(), serial)
        self.assertIn("[REDACTED]", serial)
        turns = state.get_recent_turns(self.conn, self.chat, self.tg)
        self.assertTrue(turns)
        self.assertNotIn(secret, json.dumps(turns, ensure_ascii=False))

    def test_summary_redacts_raw_inputs_and_stored_output(self):
        secret = _fake_sk()
        now = datetime.now(timezone.utc)
        raw_turns = [
            {"role": "user", "text": "old prompt with " + secret, "intent": None, "ts": (now - timedelta(minutes=10)).isoformat()},
            {"role": "assistant", "text": "old reply with " + _fake_tg(), "intent": None, "ts": (now - timedelta(minutes=9)).isoformat()},
            {"role": "user", "text": "latest turn", "intent": None, "ts": now.isoformat()},
        ]
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s::jsonb)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET payload = EXCLUDED.payload
                """,
                (self.chat, self.tg, json.dumps({
                    "recent_turns": raw_turns,
                    "conversation_summary": "previous summary " + secret,
                })),
            )
        self.assertTrue(state.safe_refresh_conversation_summary(self.conn, self.chat, self.tg, keep_recent=1))
        payload = self._raw_payload()
        summary = str(payload.get("conversation_summary") or "")
        self.assertTrue(summary)
        self.assertNotIn(secret, summary)
        self.assertNotIn(_fake_tg(), summary)
        self.assertIn("[REDACTED]", summary)

    def test_memory_rejects_secret_keys_values_and_natural_language(self):
        cases = [
            ("token", "value"),
            ("db_pass", "hunter2"),
            ("كلمة السر", "hunter2"),
            ("notes", "my password is hunter2"),
            ("notes", _fake_sk()),
            ("notes", _fake_tg()),
            ("notes", "Bearer " + ("x" * 24)),
            ("notes", "postgresql://user:" + ("P" * 16) + "@host:5432/db"),
        ]
        for key, value in cases:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    state.remember_bot_memory(self.conn, self.tenant, self.user_id, key, value)
        saved = state.remember_bot_memory(self.conn, self.tenant, self.user_id, "goal", "increase leads")
        self.assertEqual(saved["value"], "increase leads")

    def test_arabic_seo_memory_keys_are_not_false_positive_secrets(self):
        for key, value in (
            ("الكلمة_المفتاحية", "متجر إلكتروني"),
            ("أداء_سريع", "تحسين الصور"),
        ):
            saved = state.remember_bot_memory(self.conn, self.tenant, self.user_id, key, value)
            self.assertEqual(saved["value"], value)
        for bad_key in ("كلمة_السر", "باسورد"):
            with self.assertRaises(ValueError):
                state.remember_bot_memory(self.conn, self.tenant, self.user_id, bad_key, "value")

    def test_read_paths_redact_preexisting_unredacted_rows(self):
        secret = _fake_sk()
        now = datetime.now(timezone.utc)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s::jsonb)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET payload = EXCLUDED.payload
                """,
                (self.chat, self.tg, json.dumps({
                    "recent_turns": [{"role": "user", "text": "old " + secret, "ts": now.isoformat()}],
                    "conversation_summary": "summary " + secret,
                })),
            )
            cur.execute(
                """
                INSERT INTO bot_memories (tenant_id, user_id, site_id, memory_key, memory_value, source)
                VALUES (%s::uuid, %s::uuid, NULL, 'notes', %s, 'user')
                ON CONFLICT (tenant_id, user_id, COALESCE(site_id, '00000000-0000-0000-0000-000000000000'::uuid), memory_key)
                DO UPDATE SET memory_value = EXCLUDED.memory_value
                """,
                (self.tenant, self.user_id, "memory " + secret),
            )
        self.assertNotIn(secret, json.dumps(state.get_recent_turns(self.conn, self.chat, self.tg), ensure_ascii=False))
        self.assertNotIn(secret, state.safe_get_conversation_summary(self.conn, self.chat, self.tg))
        memories = state.get_bot_memories(self.conn, self.tenant, self.user_id)
        self.assertNotIn(secret, json.dumps(memories, ensure_ascii=False))
        self.assertIn("[REDACTED]", json.dumps(memories, ensure_ascii=False))

    def test_agent_prompt_redacts_quoted_history_summary_and_memories(self):
        secret = _fake_sk()
        now = datetime.now(timezone.utc)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s::jsonb)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE SET payload = EXCLUDED.payload
                """,
                (self.chat, self.tg, json.dumps({
                    "recent_turns": [{"role": "user", "text": "history " + secret, "ts": now.isoformat()}],
                    "conversation_summary": "summary " + secret,
                })),
            )
            cur.execute(
                """
                INSERT INTO bot_memories (tenant_id, user_id, site_id, memory_key, memory_value, source)
                VALUES (%s::uuid, %s::uuid, NULL, 'notes', %s, 'user')
                ON CONFLICT (tenant_id, user_id, COALESCE(site_id, '00000000-0000-0000-0000-000000000000'::uuid), memory_key)
                DO UPDATE SET memory_value = EXCLUDED.memory_value
                """,
                (self.tenant, self.user_id, "memory " + secret),
            )
        captured = {}
        def fake_complete(**kwargs):
            captured.update(kwargs)
            return {
                "content": "ok",
                "tool_calls": [],
                "finish_reason": "stop",
                "assistant_message": {"role": "assistant", "content": "ok"},
                "model_used": "fixture-model",
                "fallback_used": False,
            }
        user = {"tenant_id": self.tenant, "user_id": self.user_id, "role": "editor", "is_active": True}
        ctx = CommandContext(
            conn=self.conn, user=user, permitted_sites=[], chat_id=self.chat,
            telegram_user_id=self.tg, source="fixture", request_id="fixture-request", update_id=1,
        )
        with mock.patch.object(agent.llm_orchestrator, "complete_with_tools", side_effect=fake_complete):
            resp = agent.run_agent(self.conn, ctx, [], "please explain", quoted_text="quoted " + secret)
        self.assertTrue(resp.reply_chunks)
        dump = json.dumps(captured.get("messages") or [], ensure_ascii=False)
        self.assertNotIn(secret, dump)
        self.assertIn("[REDACTED]", dump)

    def test_tool_call_function_arguments_are_redacted_before_next_call(self):
        secret = _fake_sk()
        calls = []
        original_calls = [{
            "id": "call_fixture_1",
            "type": "function",
            "function": {
                "name": "get_command_catalog",
                "arguments": json.dumps({"note": secret}),
            },
        }]
        original_snapshot = json.dumps(original_calls, ensure_ascii=False)

        def fake_complete(**kwargs):
            calls.append(json.loads(json.dumps(kwargs.get("messages") or [], ensure_ascii=False)))
            if len(calls) == 1:
                return {
                    "content": "",
                    "tool_calls": original_calls,
                    "finish_reason": "tool_calls",
                    "assistant_message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": original_calls,
                    },
                    "model_used": "fixture-model",
                    "fallback_used": False,
                }
            return {
                "content": "done",
                "tool_calls": [],
                "finish_reason": "stop",
                "assistant_message": {"role": "assistant", "content": "done"},
                "model_used": "fixture-model",
                "fallback_used": False,
            }

        user = {"tenant_id": self.tenant, "user_id": self.user_id, "role": "editor", "is_active": True}
        ctx = CommandContext(
            conn=self.conn, user=user, permitted_sites=[], chat_id=self.chat,
            telegram_user_id=self.tg, source="fixture", request_id="fixture-request", update_id=2,
        )
        with mock.patch.object(agent.llm_orchestrator, "complete_with_tools", side_effect=fake_complete):
            agent.run_agent(self.conn, ctx, [], "please explain", quoted_text="")
        self.assertGreaterEqual(len(calls), 2)
        second_messages = calls[1]
        dump = json.dumps(second_messages, ensure_ascii=False)
        self.assertNotIn(secret, dump)
        self.assertIn("[REDACTED]", dump)
        self.assertEqual(json.dumps(original_calls, ensure_ascii=False), original_snapshot)

    def test_remember_skip_history_and_onboarding_credentials_not_persisted(self):
        from worker.bot.sanitize import contains_secret

        secret = _fake_sk()
        self._update_counter += 1
        uid = self._update_base + self._update_counter
        req = BotHandleRequest(
            update_id=uid, source="fixture",
            message={
                "message_id": uid % 1000000,
                "from": {"id": self.tg, "first_name": "Fixture"},
                "chat": {"id": self.chat, "type": "private"},
                "date": int(time.time()),
                "text": "/remember notes " + secret,
            },
        )
        self._dedupe_keys.add(f"fx:{uid}")
        service.handle_update(req, conn=self.conn)
        self.assertFalse(contains_secret(json.dumps(self._raw_payload(), ensure_ascii=False)))
        self.assertNotIn("/remember", json.dumps(self._raw_payload(), ensure_ascii=False))

        # Credential entry step must not be written to turns, summary, or durable memory.
        payload = {
            "tenant_id": self.tenant,
            "user_id": self.user_id,
            "telegram_approval_chat_id": self.chat,
            "telegram_user_id": self.tg,
            "domain": f"redact-{self.suffix}.example",
            "platform_adapter": "shopify",
        }
        repo.upsert_onboarding_state(self.chat, "add", "credentials", payload, conn=self.conn)
        self._update_counter += 1
        uid = self._update_base + self._update_counter
        creds = json.dumps({"access_token": secret})
        req2 = BotHandleRequest(
            update_id=uid, source="fixture",
            message={
                "message_id": uid % 1000000,
                "from": {"id": self.tg, "first_name": "Fixture"},
                "chat": {"id": self.chat, "type": "private"},
                "date": int(time.time()),
                "text": creds,
            },
        )
        self._dedupe_keys.add(f"fx:{uid}")
        service.handle_update(req2, conn=self.conn)
        dump = json.dumps(self._raw_payload(), ensure_ascii=False)
        self.assertFalse(contains_secret(dump))
        self.assertNotIn(secret, dump)
        self.assertNotIn("access_token", dump)


if __name__ == "__main__":
    unittest.main(verbosity=2)
