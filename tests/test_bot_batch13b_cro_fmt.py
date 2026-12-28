"""T13b tests — /cro formatter polish, prompt tightening, re-show regex narrowing."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.bot import agent, composer


class CroFormatterPolishTests(unittest.TestCase):
    def _base_payload(self, **overrides):
        payload = {
            "domain": "alpha.example",
            "url": "https://alpha.example/",
            "audit_status": "ok",
            "overall_score": 62,
            "cta_score": 75,
            "ux_score": 60,
            "mobile_score": 65,
            "trust_score": 50,
            "dom_metrics": {
                "desktop": {"telemetry_mode": "rendered_html_bs4"},
                "mobile": {"telemetry_mode": "rendered_html_bs4"},
            },
            "action_plan_md": "# CRO & UI/UX Audit — https://alpha.example/",
        }
        payload.update(overrides)
        return payload

    def test_summary_truncates_on_word_boundary_with_ellipsis(self):
        summary = (
            "The audit found clear CTA hierarchy but absent trust markers and repeated padding words "
            + "continuing with additional explanatory prose for layout checks " * 12
        ).strip()
        payload = self._base_payload(
            action_plan_md="\n".join([
                "# CRO & UI/UX Audit — https://alpha.example/",
                summary,
                "",
                "Scores: Overall 62/100 | CTA 75/100 | UX 60/100 | Mobile 65/100 | Trust 50/100",
                "Mode: dom_only_fallback",
            ])
        )
        out = composer.format_cro_report(payload)
        bullet = next(line for line in out.splitlines() if line.startswith("• The audit found"))
        self.assertTrue(bullet.endswith("…"), bullet[-40:])
        self.assertNotIn("trust ma…", bullet)
        self.assertNotIn("markers and…", bullet)
        rendered = bullet[2:]
        self.assertLessEqual(len(rendered), 240)
        self.assertIn(rendered[:-1].split()[-1], summary.split())

    def test_markdown_bold_bullet_titles_render_without_dangling_markers_or_raw_html(self):
        payload = self._base_payload(
            action_plan_md="\n".join([
                "# CRO & UI/UX Audit — https://alpha.example/",
                "## P0 Critical",
                "- **Missing trust**: Add reviews & badges <script>x</script>.",
                "- **Fix CTA**: Make the primary CTA sticky.",
            ])
        )
        out = composer.format_cro_report(payload)
        self.assertIn("• <b>Missing trust</b>: Add reviews &amp; badges &lt;script&gt;x&lt;/script&gt;.", out)
        self.assertIn("• <b>Fix CTA</b>: Make the primary CTA sticky.", out)
        self.assertNotIn("**:", out)
        self.assertNotIn("**", out)
        self.assertNotIn("<script>", out)

    def test_redundant_scores_line_dropped_when_header_has_all_five_scores(self):
        plan = "\n".join([
            "# CRO & UI/UX Audit — https://alpha.example/",
            "Summary line.",
            "Scores: Overall 62/100 | CTA 75/100 | UX 60/100 | Mobile 65/100 | Trust 50/100",
            "Mode: dom_only_fallback",
            "## P0 Critical",
            "- **Fix CTA**: Make CTA sticky.",
        ])
        out = composer.format_cro_report(self._base_payload(action_plan_md=plan))
        self.assertNotIn("Scores:", out)
        self.assertEqual(out.count("Overall:"), 1)
        self.assertIn("Overall: <b>62/100</b> · CTA 75 · UX 60 · Mobile 65 · Trust 50", out)
        partial = self._base_payload(action_plan_md=plan)
        partial["trust_score"] = None
        out_partial = composer.format_cro_report(partial)
        self.assertIn("Scores:", out_partial)

    def test_mode_shows_telemetry_mode_from_dom_metrics_and_payload(self):
        plan = "\n".join([
            "# CRO & UI/UX Audit — https://alpha.example/",
            "Mode: dom_only_fallback",
        ])
        out = composer.format_cro_report(self._base_payload(action_plan_md=plan))
        mode_line = next(line for line in out.splitlines() if "Mode:" in line)
        self.assertIn("dom_only_fallback", mode_line)
        self.assertIn("rendered_html_bs4", mode_line)
        payload = self._base_payload(action_plan_md=plan, telemetry_mode="rendered_html_bs4")
        payload["dom_metrics"] = {}
        out_top = composer.format_cro_report(payload)
        mode_top = next(line for line in out_top.splitlines() if "Mode:" in line)
        self.assertIn("rendered_html_bs4", mode_top)

    def test_system_prompt_language_only_unmeasured_and_no_hedging_or_self_echo(self):
        prompt = agent._system_prompt([], None, language="en")
        low = prompt.lower()
        self.assertIn("not measured", low)
        self.assertNotIn("مش مقاس", prompt)
        prompt_ar = agent._system_prompt([], None, language="ar")
        low_ar = prompt_ar.lower()
        self.assertIn("مش مقاس", prompt_ar)
        self.assertNotIn("not measured", low_ar)
        for needle in ("لكن غالباً", "probably", "زي ما وضحنا سابقاً", "probably a test price"):
            with self.subTest(needle=needle):
                self.assertIn(needle.lower(), low)
                self.assertIn(needle.lower(), low_ar)
        # Keep every existing prompt assertion green.
        for needle in (
            'dir="rtl"', "lang", "<bdi>",
            "anti-sycophancy", "never agree", "unverified", "flip", "fetched",
            "http", "authentication", "login", "url-encoding", "cms-permission",
            "header", "footer", "test price", "snippet",
        ):
            with self.subTest(existing=needle):
                self.assertIn(needle.lower(), low)
                self.assertIn(needle.lower(), low_ar)

    def test_card_reshow_regex_matches_explicit_commands_only(self):
        for command in (
            "اعرض الأسعار تاني",
            "وريني تاني",
            "show prices again",
            "refresh prices",
            "حدث البيانات",
            "تحديث البيانات",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(agent._CARD_RESHOW_RE.search(command))
        for ordinary in (
            "ممكن نبص علي ايه تاني عالموقع",
            "إيه تاني؟",
            "حدث خطأ",
        ):
            with self.subTest(ordinary=ordinary):
                self.assertIsNone(agent._CARD_RESHOW_RE.search(ordinary))


if __name__ == "__main__":
    unittest.main(verbosity=2)
