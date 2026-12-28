"""T14 tests — CRO sub-score/history binding, framing log, tool-key scrubber, prices note, prompt split."""
from __future__ import annotations

import inspect
import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import llm_orchestrator
from worker.bot import agent, composer, repo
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


def _permitted():
    return [
        {"site_id": "00000000-0000-0000-0000-000000000011", "domain": "alpha.example", "aliases": []},
        {"site_id": "00000000-0000-0000-0000-000000000012", "domain": "beta.example", "aliases": []},
    ]


class GroundingPureTests(unittest.TestCase):
    def test_cro_subscore_extraction_and_non_score_false_positives(self):
        claims = agent._extract_typed_claims("Overall: 62/100 · CTA 75 · UX 60 · Mobile 65 · Trust 50")
        self.assertEqual(claims["scores"], {"62", "75", "60", "65", "50"})
        for text in ("CTA 2 steps", "UX 3 issues", "Mobile 5 pages", "Mobile 100%", "Trust 10 days", "CTA 500 EGP"):
            with self.subTest(text=text):
                self.assertEqual(agent._extract_typed_claims(text)["scores"], set())

    def test_collapsed_history_binds_whole_single_domain_turn_and_allows_followup(self):
        syn = (
            "CRO / UX Audit — alpha.example URL: https://alpha.example/ Status: ok "
            "Overall: 62/100 · CTA 75 · UX 60 · Mobile 65 · Trust 50 Action plan - Summary sentence. "
            "P0 Critical - Missing H1. P1 High - Ambiguous subhead."
        )
        measured = agent._build_measured_claims([], {}, [{"role": "assistant", "content": syn}], _permitted())
        alpha = measured["alpha.example"]
        self.assertEqual(alpha["scores"], {"62", "75", "60", "65", "50"})
        self.assertEqual(alpha["priorities"], {"P0", "P1"})

        followup = (
            "موقع alpha.example واخد 62/100، الـ CTA واخد 75 والـ UX بـ 60 "
            "والموبايل بـ 65 والثقة بـ 50 وأهم مشكلة P0 وبعدها P1"
        )
        guarded, reason = agent._guard_agent_framing(
            followup,
            language="ar",
            locked_cards=[],
            requested_sections=[],
            prices_found=False,
            permitted=_permitted(),
            measured_claims=measured,
        )
        self.assertIsNone(reason)
        self.assertEqual(guarded, followup)

    def test_two_domain_history_is_still_isolated_and_output_validation_default_is_false(self):
        two = "alpha.example Overall: 62/100. beta.example Overall: 55/100."
        segments = agent._iter_bound_segments(two, _permitted(), bind_single_domain_turn=True)
        self.assertEqual({d for d, _ in segments}, {"alpha.example", "beta.example"})
        for _, seg in segments:
            self.assertFalse("alpha.example" in seg and "beta.example" in seg, seg)
        measured = agent._build_measured_claims([], {}, [{"role": "assistant", "content": two}], _permitted())
        self.assertEqual(measured["alpha.example"]["scores"], {"62"})
        self.assertEqual(measured["beta.example"]["scores"], {"55"})

        param = inspect.signature(agent._iter_bound_segments).parameters["bind_single_domain_turn"]
        self.assertIs(param.default, False)
        # Default output validation must not widen an unbound second sentence onto alpha.example.
        self.assertIsNone(
            agent._bound_segment_claim_error("alpha.example Overall: 62/100. CTA 99.", measured, _permitted())
        )

    def test_out_of_range_and_unmeasured_claims_are_blocked(self):
        measured = {
            "alpha.example": {
                "scores": {"62", "75", "60", "65", "50"},
                "prices": set(),
                "priorities": {"P0", "P1"},
            }
        }
        ok_guarded, ok_reason = agent._guard_agent_framing(
            "موقع alpha.example واخد 62/100، الـ CTA واخد 75",
            language="ar", locked_cards=[], requested_sections=[], prices_found=False,
            permitted=_permitted(), measured_claims=measured,
        )
        self.assertIsNone(ok_reason)
        self.assertIn("75", ok_guarded)

        for candidate in (
            "موقع alpha.example الـ CTA واخد 99",
            "موقع alpha.example CTA 150",
        ):
            with self.subTest(candidate=candidate):
                guarded, reason = agent._guard_agent_framing(
                    candidate,
                    language="ar", locked_cards=[], requested_sections=[], prices_found=False,
                    permitted=_permitted(), measured_claims=measured,
                )
                self.assertIsNotNone(reason)
                self.assertNotEqual(guarded, candidate)

    def test_strip_leaked_tool_keys_and_language_not_measured(self):
        out = agent._strip_leaked_tool_keys("الموقع لا يوضح أسعار (prices_found: false).", "ar")
        self.assertEqual(out, "الموقع لا يوضح أسعار.")
        self.assertNotIn("prices_found", out)
        self.assertNotIn("()", out)
        self.assertNotIn("  ", out)
        for variant in (
            "prices_found=false",
            "rendered_prices_found: true",
            "js_shell_suspected: false",
            "card_deduped: true",
            "locked_card_attached: false",
            "deduplicated: true",
        ):
            with self.subTest(variant=variant):
                self.assertEqual(agent._strip_leaked_tool_keys(f"before {variant} after", "en"), "before after")

        self.assertEqual(agent._strip_leaked_tool_keys("هذه الخاصية `not measured`.", "ar"), "هذه الخاصية مش مقاس.")
        self.assertEqual(agent._strip_leaked_tool_keys("الخاصية (not measured).", "ar"), "الخاصية مش مقاس.")
        self.assertEqual(agent._strip_leaked_tool_keys("This is not measured.", "en"), "This is not measured.")
        self.assertEqual(agent._strip_leaked_tool_keys("هذه جملة عادية.", "ar"), "هذه جملة عادية.")
        self.assertEqual(agent._strip_leaked_tool_keys("This is a normal sentence.", "en"), "This is a normal sentence.")

    def test_empty_prices_note_only_when_prices_requested_and_not_found(self):
        empty = composer.site_fact_summary({}, ["prices"], "en")
        self.assertFalse(empty["prices_found"])
        self.assertIn("prices_note", empty)
        self.assertIn("No pricing page matched URL/slug/title/meta terms in indexed raw HTML", empty["prices_note"])
        self.assertIn("JS, images, or unmatched pages", empty["prices_note"])
        found = composer.site_fact_summary(
            {"pricing_items": [{"title": "Plans and pricing", "prices": ["EGP 10"]}]}, ["prices"], "en"
        )
        self.assertTrue(found["prices_found"])
        self.assertNotIn("prices_note", found)

    def test_prompt_language_split_and_shared_rules(self):
        en = agent._system_prompt([], None, language="en")
        ar = agent._system_prompt([], None, language="ar")
        self.assertIn("not measured", en.lower())
        self.assertNotIn("مش مقاس", en)
        self.assertIn("مش مقاس", ar)
        self.assertNotIn("not measured", ar.lower())
        shared = (
            'dir="rtl"', "lang", "<bdi>",
            "anti-sycophancy", "never agree", "unverified", "flip", "fetched",
            "http", "authentication", "login", "url-encoding", "cms-permission",
            "header", "footer", "test price", "snippet",
            "لكن غالباً", "probably", "زي ما وضحنا سابقاً", "probably a test price",
        )
        for prompt in (en, ar):
            low = prompt.lower()
            for needle in shared:
                with self.subTest(prompt_lang=("en" if prompt is en else "ar"), needle=needle):
                    self.assertIn(needle.lower(), low)


class GroundingAgentRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        cls.chat = 9911000000501
        cls.tg = 9911000000502
        cls.domain = f"alpha14-{cls.suffix}.example"
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"bot14-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', '{}'::jsonb, true)
                RETURNING site_id
                """,
                (cls.tenant_id, cls.domain, cls.chat),
            )
            cls.site_id = str(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                VALUES (%s, %s, %s, %s, 'editor', true, false) RETURNING user_id
                """,
                (cls.tenant_id, cls.tg, cls.chat, f"bot14-{cls.suffix}@example.test"),
            )
            cls.user_id = str(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s,%s,true,true)",
                (cls.user_id, cls.site_id),
            )

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (cls.chat,))
            cur.execute("DELETE FROM tenants WHERE tenant_id=%s::uuid", (cls.tenant_id,))
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM bot_sessions WHERE chat_id=%s", (self.chat,))

    def _ctx(self) -> CommandContext:
        user = repo.get_user_by_telegram(self.tg, conn=self.conn)
        permitted = repo.get_permitted_sites(user, conn=self.conn)
        return CommandContext(
            conn=self.conn, user=user, permitted_sites=permitted,
            chat_id=self.chat, telegram_user_id=self.tg,
            source="fixture", request_id=uuid.uuid4().hex, update_id=9911000000503,
        )

    def _run(self, text: str, fake):
        ctx = self._ctx()
        with mock.patch.object(llm_orchestrator, "complete_with_tools", side_effect=fake):
            return agent.run_agent(ctx.conn, ctx, ctx.permitted_sites, text)

    @staticmethod
    def _text(resp) -> str:
        return "\n".join(str(getattr(c, "text", "")) for c in (resp.reply_chunks or []))

    def test_end_to_end_arabic_tool_keys_scrubbed_and_not_measured_localized(self):
        resp = self._run(
            "هل توجد أسعار للموقع؟",
            lambda **kwargs: _final(
                'لا توجد أسعار (prices_found: false)، وخاصية dir="rtl" هي not measured.'
            ),
        )
        text = self._text(resp)
        self.assertNotIn("prices_found", text)
        self.assertNotIn("not measured", text.lower())
        self.assertIn("مش مقاس", text)
        self.assertIn("dir=", text)

    def test_run_agent_logs_framing_block_metadata_without_content_or_domain(self):
        user_marker = "blocklogmarker"
        reply_marker = "99/100"
        with self.assertLogs("worker.bot.agent", level="INFO") as cm:
            resp = self._run(
                f"{user_marker} {self.domain} score?",
                lambda **kwargs: _final(f"{self.domain} has score {reply_marker}."),
            )
        self.assertEqual(resp.telemetry.get("framing_blocked"), "ungrounded_site_claim")
        logs = "\n".join(cm.output)
        self.assertIn("framing_blocked", logs)
        self.assertIn("ungrounded_site_claim", logs)
        self.assertNotIn(user_marker, logs)
        self.assertNotIn(self.domain, logs)
        self.assertNotIn(reply_marker, logs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
