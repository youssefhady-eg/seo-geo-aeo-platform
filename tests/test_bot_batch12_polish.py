"""T12 polish regression tests — synthetic fixtures only (no client data)."""
from __future__ import annotations

import html
import json
import os
import re
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import audit, correlate
from worker.bot import agent, composer, onboarding, repo


def _has_db() -> bool:
    try:
        conn = psycopg2.connect("")
        conn.close()
        return True
    except Exception:
        return False


class PolishPureTests(unittest.TestCase):
    def test_composer_unescapes_preecoded_db_title_once(self):
        ctx = {
            "pricing_items": [
                {
                    "title": "SEO &amp; Ads — Isn&#039;t",
                    "prices": ["EGP 100"],
                    "url": "https://alpha.example/pricing",
                }
            ]
        }
        rendered = "\n".join(composer._render_prices(ctx, {"platform_adapter": "custom"}, "en"))
        visible = html.unescape(rendered)
        self.assertIn("SEO & Ads — Isn't", visible)
        self.assertNotIn("&amp;amp;", rendered)
        self.assertNotIn("&amp;#039;", rendered)
        boundary = composer._esc_text("x" * 98 + "&amp; trailing", 100)
        self.assertTrue(boundary.endswith("&amp; "), boundary[-20:])
        self.assertIsNone(re.search(r"&[A-Za-z]+$", boundary))

    def test_tool_definitions_get_site_data_schema_includes_cro(self):
        defs = agent._tool_definitions()
        tool = next(d for d in defs if d.get("function", {}).get("name") == "get_site_data")
        enum = tool["function"]["parameters"]["properties"]["sections"]["items"]["enum"]
        self.assertEqual(enum, list(agent._ALLOWED_SECTIONS))
        self.assertIn("cro", enum)

    def test_llms_soft_200_rendered_with_label(self):
        breakdown = {
            "score": 80,
            "grade": "B",
            "total_deduction": 20,
            "formula_version": "openaeo_surface_v2",
            "categories": {},
            "components": {},
            "signals": {
                "llms_txt": {"present": False, "status": 200, "unverified": False, "penalty_applied": 0},
                "llms_full_txt": {"present": False, "status": 200, "unverified": False, "penalty_applied": 0},
            },
        }
        out = composer.format_audit_report(
            {"aeo_surface_breakdown": breakdown, "homepage": {"status": 200}}, "alpha.example"
        )
        self.assertIn("llms.txt:", out)
        self.assertIn("llms-full.txt:", out)
        self.assertEqual(out.count("soft-200 HTML"), 2)

    def test_correlate_mismatch_detail_scope_without_leaked_instruction(self):
        sig = {
            "brain_total_items": 16,
            "brain_json_ld_count": 10,
            "live_schema_types": [],
            "aeo_probe_failed": True,
        }
        out = correlate.score_health(sig)
        self.assertTrue(out.get("schema_live_vs_brain_mismatch"))
        detail = next(b for b in out["blockers"] if "schema_live_vs_brain_mismatch" in b)
        self.assertNotIn("do not claim", detail.lower())
        self.assertIn("site-wide", detail.lower())
        self.assertIn("homepage", detail.lower())

    def test_check_rtl_direction_flags_arabic_unprotected_and_clears_marked_or_english(self):
        arabic_bad = (
            "<html lang='en'><body><main>"
            "<p>هذا نص عربي طويل يحتوي على English words بدون عزل داخل الفقرة.</p>"
            "<p>المزيد من المحتوى العربي داخل الصفحة لرفع نسبة الأحرف العربية.</p>"
            "</main></body></html>"
        )
        bad = audit.check_rtl_direction(arabic_bad)
        self.assertTrue(bad["arabic_content_missing_rtl"])
        self.assertTrue(bad["arabic_mixed_bidi_unprotected"])
        self.assertTrue(bad["flags"]["arabic_content_missing_rtl"])
        self.assertTrue(bad["flags"]["arabic_mixed_bidi_unprotected"])

        arabic_ok = (
            "<html lang='ar' dir='rtl'><body><main>"
            "<article lang='ar' dir='rtl'>"
            "<p>هذا نص عربي مع <bdi>English phrase</bdi> داخل الفقرة بشكل صحيح.</p>"
            "<p>المزيد من المحتوى العربي الواضح داخل المقال.</p>"
            "</article></main></body></html>"
        )
        good = audit.check_rtl_direction(arabic_ok)
        self.assertFalse(good["arabic_content_missing_rtl"])
        self.assertFalse(good["arabic_mixed_bidi_unprotected"])

        english = "<html lang='en'><body><main><p>English only page without Arabic.</p></main></body></html>"
        en = audit.check_rtl_direction(english)
        self.assertFalse(en["arabic_content_missing_rtl"])
        self.assertFalse(en["arabic_mixed_bidi_unprotected"])

    def test_cro_fact_card_and_summary_and_missing_row(self):
        cro = {
            "created_at": "2026-12-28T10:00:00+00:00",
            "url": "https://alpha.example/",
            "overall_score": 62,
            "cta_score": 75,
            "ux_score": 60,
            "mobile_score": 65,
            "trust_score": 50,
            "dom_metrics": {
                "desktop": {
                    "telemetry_mode": "rendered_html_bs4",
                    "h1_text": "ALPHA HOME",
                    "images_missing_alt": 7,
                },
                "mobile": {"telemetry_mode": "rendered_html_bs4", "h1_text": "ALPHA HOME", "images_missing_alt": 7},
            },
            "vision_findings": {
                "p0_critical": [{"title": "P0 fixture issue", "fix": "Fix it"}],
                "p1_high": [{"title": "P1 fixture issue", "fix": "Improve it"}],
                "p2_medium": [],
            },
        }
        ctx = {"site": {"domain": "alpha.example"}, "cro_audit": cro}
        card = composer.render_site_fact_card(ctx, ["cro"], lang="en")
        for token in ("62", "75", "60", "65", "50", "rendered_html_bs4", "ALPHA HOME", "7", "2026-12-28", "P0 fixture issue"):
            self.assertIn(token, card)
        summary = composer.site_fact_summary(ctx, ["cro"], lang="en")
        self.assertIn("cro", summary)
        self.assertEqual(summary["cro"]["overall_score"], 62)
        self.assertEqual(summary["cro"]["h1_text"], "ALPHA HOME")
        self.assertEqual(summary["cro"]["images_missing_alt"], 7)

        missing = composer.render_site_fact_card(
            {"site": {"domain": "alpha.example"}, "cro_audit": None}, ["cro"], lang="en"
        )
        self.assertIn("not measured", missing.lower())
        self.assertNotIn("62/100", missing)

    def test_onboarding_rejects_redacted_placeholder_credentials(self):
        self.assertEqual(onboarding._clean_creds({"access_token": " [ReDaCtEd] "}), {"access_token": ""})
        self.assertEqual(onboarding._clean_creds(" [REDACTED] "), "")
        self.assertEqual(onboarding.analyze_creds("custom", "[REDACTED]")["kind"], "invalid")
        self.assertEqual(
            onboarding.analyze_creds("custom", json.dumps({"access_token": " [redacted] "}))["kind"],
            "invalid",
        )
        self.assertEqual(onboarding.analyze_creds("wordpress", "fixture-user: [REDACTED] ")["kind"], "invalid")
        ok = onboarding.analyze_creds("custom", json.dumps({"access_token": "fixture-token"}))
        self.assertEqual(ok["kind"], "ok")


class PolishDbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"t12-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()["tenant_id"])
            cls.domain = f"t12-{cls.suffix}.example"
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', '{}'::jsonb, true)
                RETURNING site_id
                """,
                (cls.tenant_id, cls.domain, 9911000000301),
            )
            cls.site_id = str(cur.fetchone()["site_id"])
            cls.sparse_id = None
            cur.execute(
                "INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active) "
                "VALUES (%s, %s, 'custom', %s, 'fixture niche', '{}'::jsonb, true) RETURNING site_id",
                (cls.tenant_id, f"empty-{cls.suffix}.example", 9911000000301),
            )
            cls.sparse_id = str(cur.fetchone()["site_id"])
            cur.execute(
                """
                INSERT INTO site_brain_items (site_id, asset_type, language, url, slug, title, meta_description, body_text)
                VALUES
                  (%s, 'blog_post', 'en', %s, 'roas-pricing', 'ROAS campaign pricing example', 'pricing', 'ROAS 1,200 EGP ad spend example.'),
                  (%s, 'page', 'en', %s, 'plans', 'Plans and pricing', 'pricing', 'Starter plan costs EGP 60,000.')
                """,
                (
                    cls.site_id, f"https://{cls.domain}/roas-pricing",
                    cls.site_id, f"https://{cls.domain}/plans",
                ),
            )
            cur.execute(
                """
                INSERT INTO cro_ux_audits
                  (site_id, url, url_canonical, audit_status, overall_score, cta_score, ux_score, mobile_score, trust_score,
                   dom_metrics, vision_findings, action_plan_md)
                VALUES (%s, %s, %s, 'ok', 62, 75, 60, 65, 50, %s::jsonb, %s::jsonb, 'fixture plan')
                """,
                (
                    cls.site_id, f"https://{cls.domain}/", f"https://{cls.domain}/",
                    json.dumps({
                        "desktop": {"telemetry_mode": "rendered_html_bs4", "h1_text": "ALPHA HOME", "images_missing_alt": 7},
                        "mobile": {"telemetry_mode": "rendered_html_bs4", "h1_text": "ALPHA HOME", "images_missing_alt": 7},
                    }),
                    json.dumps({
                        "p0_critical": [{"title": "P0 fixture issue", "fix": "Fix it"}],
                        "p1_high": [], "p2_medium": [],
                    }),
                ),
            )

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM tenants WHERE tenant_id=%s::uuid", (cls.tenant_id,))
        cls.conn.close()

    def test_get_site_context_pricing_excludes_blog_posts_and_strips_punctuation(self):
        ctx = repo.get_site_context(self.site_id, conn=self.conn)
        items = ctx.get("pricing_items") or []
        self.assertEqual(len(items), 1, items)
        self.assertNotIn("roas", str(items[0].get("url") or "").lower())
        self.assertNotIn("ROAS", str(items[0].get("title") or ""))
        self.assertEqual(items[0]["prices"], ["EGP 60,000"])

    def test_get_site_data_cro_section_loads_db_row_and_attaches_locked_card(self):
        self.assertIn("cro", agent._ALLOWED_SECTIONS)
        site = {"site_id": self.site_id, "domain": self.domain, "aliases": []}
        ctx = SimpleNamespace(chat_id=9911000000301, telegram_user_id=9911000000203)
        locked_cards: list[str] = []
        seen: set[tuple[str, str]] = set()
        by_domain: dict[str, list[str]] = {}
        with mock.patch.object(agent.state, "record_site_context"):
            result = agent._get_site_data(
                conn=self.conn, ctx=ctx, permitted=[site],
                args={"site_id": self.site_id, "sections": ["cro"]}, language="en",
                locked_cards=locked_cards, seen_sections=seen, locked_cards_by_domain=by_domain,
            )
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("locked_card_attached"))
        self.assertEqual(len(locked_cards), 1)
        for token in ("62", "75", "60", "65", "50", "rendered_html_bs4", "ALPHA HOME", "7", "P0 fixture issue"):
            self.assertIn(token, locked_cards[0])
        self.assertEqual(by_domain.get(self.domain.lower()), [locked_cards[0]])
        self.assertIn((self.site_id, "cro"), seen)
        self.assertIn("cro", result)
        self.assertEqual(result["cro"]["overall_score"], 62)

    def test_get_site_data_cro_missing_row_is_honest(self):
        domain = f"empty-{self.suffix}.example"
        site = {"site_id": self.sparse_id, "domain": domain, "aliases": []}
        ctx = SimpleNamespace(chat_id=9911000000301, telegram_user_id=9911000000203)
        locked_cards: list[str] = []
        with mock.patch.object(agent.state, "record_site_context"):
            result = agent._get_site_data(
                conn=self.conn, ctx=ctx, permitted=[site],
                args={"site_id": self.sparse_id, "sections": ["cro"]}, language="en",
                locked_cards=locked_cards, seen_sections=set(), locked_cards_by_domain={},
            )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(locked_cards), 1)
        self.assertIn("not measured", locked_cards[0].lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
