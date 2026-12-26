"""Batch 10.1 tests: bot foundation, canonical AEO breakdown, JS-shell detection, state layer.

Run inside the worker container:  python tests/test_bot_batch10_1.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

import psycopg2
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.shared import openaeo_site_check
from worker import correlate
from worker.bot import models, registry, sanitize, site_resolver, state, telegram_fmt

INVISIBLE_CHARS = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"
FORBIDDEN_PROD_NAMES = ("vondera", "boostrank", "69r7r7a", "r7r7a", "رحرحة", "فونديرا")

# Test fixtures only (never used in production modules).
FIXTURE_SITES = [
    {"site_id": "11111111-1111-4111-8111-111111111111", "domain": "alpha.example",
     "aliases": ["رحرحة", "r7r7a", "69r7r7a"]},
    {"site_id": "22222222-2222-4222-8222-222222222222", "domain": "beta.example",
     "aliases": ["فونديرا", "beta"]},
    {"site_id": "33333333-3333-4333-8333-333333333333", "domain": "gamma.example",
     "aliases": ["بوست رانك", "gamma"]},
]


def _strip_tags(fragment: str) -> str:
    return re.sub(r"<[^>]+>", "", fragment)


def _inside_code(fragment: str) -> list[str]:
    return re.findall(r"<code\b[^>]*>(.*?)</code>", fragment, flags=re.S | re.I)


class SurfaceBreakdownTests(unittest.TestCase):
    def _report(self):
        return {
            "domain": "example.com",
            "homepage": {"status": 200, "raw_html_text_chars": 22, "final_url": "https://example.com/"},
            "crawler_fetch": {"browser": {"status": 200}},
            "problems": ["a", "b", "c", "d"],
            "unverified_probes": [],
            "could_not_fetch": [],
            "llms_txt": {"status": 404, "present": False, "unverified": False},
            "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            "js_shell_suspected": True,
            "js_shell_reasons": ["raw_html_text_chars=22 < 200", "spa_mount_node"],
        }

    def test_exact_math_and_llms_signals(self):
        report = self._report()
        self.assertEqual(correlate.openaeo_surface_score(report), 55.5)
        b = correlate.openaeo_surface_breakdown(report)
        self.assertEqual(b["formula_version"], "openaeo_surface_v2")
        self.assertEqual(b["score"], 55.5)
        self.assertEqual(b["grade"], "F")
        self.assertFalse(b["unverified"])
        self.assertEqual(b["total_deduction"], 44.5)
        self.assertEqual(b["category_weights"]["content_availability"], 25.0)
        self.assertEqual(b["categories"]["content_availability"]["score"], 0.0)
        self.assertEqual(b["categories"]["structured_data"]["score"], 20.0)
        self.assertEqual(b["categories"]["canonical_indexability"]["score"], 15.0)
        self.assertEqual(b["categories"]["geo_discovery"]["score"], 6.0)
        self.assertEqual(b["categories"]["rendering_fallback"]["score"], 4.5)
        self.assertEqual(b["categories"]["measurement_reliability"]["score"], 10.0)
        codes = [f["code"] for f in b["findings"]]
        self.assertIn("js_shell_suspected", codes)
        self.assertIn("llms_txt_missing", codes)
        self.assertIn("llms_full_missing", codes)
        self.assertFalse(b["signals"]["llms_txt"]["present"])
        self.assertEqual(b["signals"]["llms_txt"]["status"], 404)
        self.assertEqual(b["signals"]["llms_txt"]["penalty_applied"], 6.0)
        self.assertEqual(b["signals"]["llms_full_txt"]["penalty_applied"], 3.0)
        summary = correlate.compact_openaeo_summary(report)
        self.assertEqual(summary["aeo_surface_breakdown"]["score"], 55.5)
        self.assertTrue(summary["js_shell_suspected"])
        self.assertEqual(len(summary["js_shell_reasons"]), 2)

    def test_openaeo_actual_raw_problem_is_not_misclassified_as_crawler(self):
        report = {
            "domain": "alpha.example",
            "homepage": {"status": 200, "raw_html_text_chars": 22, "schema_types": [], "canonical": None},
            "crawler_fetch": {"Browser": {"status": 200}},
            "problems": [
                "Homepage raw HTML has only 22 characters of text. AI crawlers that don't run JavaScript see an almost empty page.",
                "No JSON-LD structured data on the homepage (Organization or another appropriate schema for the site type).",
                "No canonical tag on the homepage.",
                "No sitemap found (checked robots.txt and /sitemap.xml).",
            ],
            "unverified_probes": [], "could_not_fetch": [],
            "llms_txt": {"status": 404, "present": False, "unverified": False},
            "llms_full_txt": {"status": 404, "present": False, "unverified": False},
            "js_shell_suspected": True,
        }
        b = correlate.openaeo_surface_breakdown(report)
        self.assertEqual(b["score"], 29.5)
        self.assertEqual(b["grade"], "F")
        self.assertEqual(b["categories"]["content_availability"]["score"], 0.0)
        self.assertEqual(b["categories"]["structured_data"]["score"], 6.0)
        self.assertEqual(b["categories"]["canonical_indexability"]["score"], 3.0)
        self.assertEqual(b["categories"]["geo_discovery"]["score"], 6.0)
        self.assertEqual(b["categories"]["rendering_fallback"]["score"], 4.5)
        raw_findings = [f for f in b["findings"] if f["category"] == "content_availability" and "raw html" in f["message"].lower()]
        self.assertEqual(len(raw_findings), 1)

    def test_caps_and_failed_probe(self):
        report = {
            "homepage": {"status": 200, "raw_html_text_chars": 500},
            "problems": [f"p{i}" for i in range(12)],
            "unverified_probes": [f"u{i}" for i in range(10)],
            "could_not_fetch": [f"c{i}" for i in range(10)],
        }
        b = correlate.openaeo_surface_breakdown(report)
        self.assertEqual(b["categories"]["content_availability"]["score"], 0.0)
        self.assertEqual(b["categories"]["measurement_reliability"]["score"], 0.0)
        self.assertEqual(b["categories"]["structured_data"]["score"], 20.0)
        self.assertEqual(b["score"], 65.0)
        self.assertEqual(correlate.openaeo_surface_score(report), 65.0)

        failed = {"error": "boom"}
        self.assertIsNone(correlate.openaeo_surface_score(failed))
        bf = correlate.openaeo_surface_breakdown(failed)
        self.assertIsNone(bf["score"])
        self.assertTrue(bf["unverified"])
        self.assertEqual(bf["grade"], "unverified")


class JsShellTests(unittest.TestCase):
    def test_spa_shell(self):
        html = '<html><head><script type="module" src="./assets/index.js"></script></head><body><div id="root"></div></body></html>'
        out = openaeo_site_check.detect_js_shell(html, 22)
        self.assertTrue(out["js_shell_suspected"])
        self.assertTrue(out["reasons"])

    def test_normal_ssr_page(self):
        html = "<html><body>" + ("word " * 100) + '<script src="/app.js"></script></body></html>'
        out = openaeo_site_check.detect_js_shell(html, 500)
        self.assertFalse(out["js_shell_suspected"])

    def test_tiny_static_page(self):
        html = "<html><body><p>Static page</p></body></html>"
        out = openaeo_site_check.detect_js_shell(html, 11)
        self.assertFalse(out["js_shell_suspected"])


class SanitizeTests(unittest.TestCase):
    def test_invisible_parity(self):
        for ch in INVISIBLE_CHARS:
            text = f"a{ch}b"
            self.assertEqual(openaeo_site_check.INVISIBLE_RE.sub("", text), sanitize.strip_invisible(text))
            self.assertEqual(sanitize.strip_invisible(text), "ab")

    def test_arabic_folding_and_bot_mention(self):
        self.assertEqual(sanitize.fold_arabic("أإآةىـَُ"), "اااهي")
        self.assertEqual(sanitize.normalize_alias_text("  Brand_Pro!!  "), "brand pro")
        self.assertEqual(sanitize.strip_bot_mention("/health@MyBot  "), "/health")
        self.assertEqual(sanitize.strip_bot_mention("/audit@bot example.com"), "/audit example.com")
        self.assertEqual(sanitize.strip_bot_mention("\u200f/help@bot\u2069"), "/help")

    def test_clean_aliases(self):
        raw = ["  Brand  ", "brand", "\u200fBRAND\u2069", "", " Too" + " " * 1 + "Long" + "x" * 80,
               "ألفا", "الفا", "Alpha", "Beta"]
        cleaned = sanitize.clean_aliases(raw, max_count=4, max_len=20)
        self.assertEqual(cleaned[:3], ["Brand", "ألفا", "Alpha"])
        self.assertEqual(len(cleaned), 4)
        self.assertTrue(all("\u200f" not in x and len(x) <= 20 for x in cleaned))
        self.assertEqual(sanitize.clean_aliases("a, b, a, , c"), ["a", "b", "c"])


class TelegramFmtTests(unittest.TestCase):
    def test_code_chip_clean_and_usage(self):
        chip = telegram_fmt.code_chip("\u200f69\u2066r7r7a.shop\u2069")
        inside = _inside_code(chip)
        self.assertEqual(len(inside), 1)
        self.assertEqual(inside[0], "69r7r7a.shop")
        self.assertFalse(any(ch in inside[0] for ch in INVISIBLE_CHARS))
        self.assertTrue(chip.startswith(telegram_fmt.LRI) and chip.endswith(telegram_fmt.PDI))

        usage = telegram_fmt.format_usage("/health <domain>", "Check <health> & scores", "/health example.com")
        self.assertIn("<b>Usage:</b> <code>/health &lt;domain&gt;</code>", usage)
        self.assertIn("Check &lt;health&gt; &amp; scores", usage)
        self.assertIn("<b>Example:</b> <code>/health example.com</code>", usage)
        for code in _inside_code(usage):
            self.assertFalse(any(ch in code for ch in INVISIBLE_CHARS))

    def test_numeric_zero_formatting(self):
        self.assertEqual(telegram_fmt.escape_html(0), "0")
        chip = telegram_fmt.code_chip(0)
        # code_chip keeps LTR isolation outside the chip; the chip content must be exactly <code>0</code>.
        self.assertEqual(chip.replace(telegram_fmt.LRI, "").replace(telegram_fmt.PDI, ""), "<code>0</code>")
        self.assertEqual(chip, f"{telegram_fmt.LRI}<code>0</code>{telegram_fmt.PDI}")

    def test_normalize_url_lines(self):
        raw = "توسّع بـ 1,499 جنيه (الرابط:\nالرابط:\n\u200fالرابط:\nhttps://example.com/pricing"
        out = telegram_fmt.normalize_url_lines(raw)
        self.assertNotIn("(الرابط", out)
        self.assertEqual(out.count("الرابط:"), 1)
        self.assertIn("https://example.com/pricing", out)
        self.assertNotIn("(", out)

    def test_chunk_html_balance_and_code_atomic(self):
        text = " ".join(
            f"<b>Point {i}</b> {telegram_fmt.code_chip(f'example.com/page-{i}')} extra words."
            for i in range(40)
        )
        chunks = telegram_fmt.chunk_html(text, max_len=320)
        self.assertGreater(len(chunks), 3)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 320)
            for tag in ("b", "code"):
                self.assertEqual(len(re.findall(fr"<{tag}\b", chunk)), len(re.findall(fr"</{tag}>", chunk)))
            self.assertEqual(chunk.count(telegram_fmt.LRI), chunk.count(telegram_fmt.PDI))
            for code in _inside_code(chunk):
                self.assertFalse(any(ch in code for ch in INVISIBLE_CHARS), code)
                self.assertTrue(code.startswith("example.com/page-"), code[:80])
            # no partial code tags
            self.assertEqual(chunk.count("<code"), chunk.count("</code>"))
            # isolated code blocks never lose their opening/closing isolates
            self.assertEqual(chunk.count(telegram_fmt.LRI), chunk.count(telegram_fmt.PDI))


class ModelsTests(unittest.TestCase):
    def test_action_path_allowlist(self):
        ok = models.BotAction(action_id="a1", kind="worker_http", path="/audit/openaeo", auth="worker_auth")
        self.assertEqual(ok.path, "/audit/openaeo")
        for path in ("https://evil.example/x", "//evil.example/x", "/etc/passwd", "/audit/openaeo?x=1"):
            with self.assertRaises(ValidationError, msg=path):
                models.BotAction(action_id="a1", kind="worker_http", path=path, auth="worker_auth")
        with self.assertRaises(ValidationError):
            models.BotAction(action_id="a1", kind="n8n_webhook", path="/webhook/provision-site", auth="worker_auth")

    def test_bot_response_no_top_level_reply_markup(self):
        markup = {"inline_keyboard": [[{"text": "Go", "callback_data": "site_pick:x"}]]}
        chunk = models.ReplyChunk(text="ok", reply_markup=markup)
        resp = models.BotResponse(request_id="r1", reply_chunks=[chunk])
        self.assertEqual(resp.reply_chunks[0].reply_markup.inline_keyboard[0][0].text, "Go")
        with self.assertRaises(ValidationError):
            models.BotResponse(request_id="r1", reply_markup=markup)

    def test_action_plan_validator(self):
        clean = models.ActionPlanDraft(
            intro="Prioritize the measured blockers.",
            bullets=[models.ActionBullet(finding_id="f1", action="Add homepage schema and verify it.")],
        )
        self.assertEqual(clean.bullets[0].finding_id, "f1")
        bad_actions = [
            "الدليل: LCP is high",
            "السبب المحتمل: slow server",
            "Evidence: missing meta",
            "Likely cause: broken render",
            "Fix P0 issue now",
            "🔴 urgent item",
            "🟠 medium item",
            "🟡 low item",
            "🔵 unknown item",
            "<b>bold</b> action",
            "**markdown** action",
            "- list markdown action",
            "See https://unverified.example/x",
        ]
        for action in bad_actions:
            with self.assertRaises(ValidationError, msg=action):
                models.ActionBullet(finding_id="f1", action=action)
        for action in ("Set price to 799 EGP", "Offer 1,499 SAR plans", "$49 package", "سعر 799 جنيه"):
            with self.assertRaises(ValidationError, msg=action):
                models.ActionBullet(finding_id="f1", action=action, pricing_available=False)
        with self.assertRaises(ValidationError):
            models.ActionPlanDraft(pricing_available=False, bullets=[
                models.ActionBullet(finding_id="f1", action="Show 799 EGP plan", pricing_available=True)
            ])
        with self.assertRaises(ValidationError):
            models.ActionPlanDraft(intro="السبب المحتمل: image size", bullets=[])
        # clean non-price action mentioning numbers is valid
        models.ActionBullet(finding_id="f1", action="Reduce LCP below 2500 ms.", pricing_available=False)


class RegistryTests(unittest.TestCase):
    def test_catalog_and_usage(self):
        self.assertEqual(len(registry.COMMAND_ORDER), 23)
        self.assertEqual(set(registry.COMMAND_ORDER), set(registry.COMMANDS))
        expected_pending = {"discover", "cro", "health", "report", "audit", "sync"}
        pending = {name for name, spec in registry.COMMANDS.items() if spec.pending_single_domain}
        self.assertEqual(pending, expected_pending)
        for name in registry.COMMAND_ORDER:
            spec = registry.get_command(name)
            self.assertIsNotNone(spec)
            html = registry.usage_html(name)
            self.assertIn("<b>Usage:</b> <code>/", html)
            self.assertIn("<b>Example:</b> <code>/", html)
            for code in _inside_code(html):
                self.assertFalse(any(ch in code for ch in INVISIBLE_CHARS))
        help_text = registry.help_html()
        for name in registry.COMMAND_ORDER:
            self.assertIn(f"/{name}", help_text)
        for text in (help_text, *(registry.usage_html(n) for n in registry.COMMAND_ORDER)):
            low = text.lower()
            for bad in FORBIDDEN_PROD_NAMES:
                self.assertNotIn(bad.lower(), low)

    def test_no_hardcoded_client_names_in_prod_bot(self):
        bot_dir = ROOT / "worker" / "bot"
        for path in sorted(bot_dir.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            low = text.lower().replace("boostrank_authority", "")
            for bad in FORBIDDEN_PROD_NAMES:
                self.assertEqual(low.count(bad.lower()), 0, f"{path.name}: {bad}")


class SiteResolverTests(unittest.TestCase):
    def setUp(self):
        self.sites = FIXTURE_SITES
        self.a, self.b, self.c = (s["site_id"] for s in self.sites)

    def test_explicit_domains(self):
        r = site_resolver.resolve_site(self.sites, "check https://www.alpha.example/page?x=1")
        self.assertEqual((r.kind, r.site_id), ("resolved", self.a))
        r = site_resolver.resolve_site(self.sites, "check alpha.example")
        self.assertEqual(r.site_id, self.a)
        r = site_resolver.resolve_site(self.sites, "check unknown-other.example")
        self.assertEqual(r.kind, "unpermitted_domain")
        self.assertIsNone(r.site_id)
        r = site_resolver.resolve_site(self.sites, "compare alpha.example and beta.example", last_site_id=self.a)
        self.assertEqual(r.kind, "multi_site")
        self.assertIsNone(r.site_id)
        self.assertEqual(len(r.candidates), 2)
        r = site_resolver.resolve_site(self.sites, "unknown-other.example", last_site_id=self.a)
        self.assertEqual(r.kind, "unpermitted_domain")

    def test_aliases_and_ambiguity(self):
        cases = [
            ("ازاي اسعار رحرحة؟", self.a),
            ("ازاي اسعار رحرحه", self.a),
            ("كلام عن فونديرا", self.b),
            ("بوست رانك ولا ايه", self.c),
            ("69 R7R7A prices", self.a),
        ]
        for text, expected in cases:
            r = site_resolver.resolve_site(self.sites, text)
            self.assertEqual((r.kind, r.site_id), ("resolved", expected), text)

        tied = [
            {"site_id": self.a, "domain": "one.example", "aliases": ["shared"]},
            {"site_id": self.b, "domain": "two.example", "aliases": ["shared"]},
        ]
        r = site_resolver.resolve_site(tied, "shared question")
        self.assertEqual(r.kind, "ambiguous")
        self.assertIsNone(r.site_id)
        self.assertEqual(len(r.candidates), 2)

    def test_last_site_and_no_filler_fallback(self):
        msg = "ازاي مفيش اسعار ؟"
        r = site_resolver.resolve_site(self.sites, msg, last_site_id=self.a)
        self.assertEqual((r.kind, r.site_id, r.reason), ("resolved", self.a, "last_site"))
        r = site_resolver.resolve_site(self.sites, msg)
        self.assertEqual(r.kind, "needs_picker")
        self.assertIsNone(r.site_id)
        self.assertEqual(len(r.candidates), 3)
        r = site_resolver.resolve_site(self.sites, "ايه اسعار SEO؟", last_site_id=self.a)
        self.assertEqual(r.site_id, self.a)
        r = site_resolver.resolve_site(self.sites, "ايه اسعار SEO؟")
        self.assertEqual(r.kind, "needs_picker")
        r = site_resolver.resolve_site(self.sites, "compare all sites", last_site_id=self.a, multi_site=True)
        self.assertEqual(r.kind, "multi_site")
        r = site_resolver.resolve_site(self.sites, "قارن كل المواقع", last_site_id=self.a)
        self.assertEqual(r.kind, "multi_site")
        # last_site_id not permitted => picker (never fallback)
        r = site_resolver.resolve_site(self.sites, msg, last_site_id="99999999-9999-4999-8999-999999999999")
        self.assertEqual(r.kind, "needs_picker")


class StateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = False

    @classmethod
    def tearDownClass(cls):
        cls.conn.rollback()
        cls.conn.close()

    def setUp(self):
        self._sp = self.conn.cursor()
        self._sp.execute("SAVEPOINT bot_test")
        self.chat = 9900000000001
        self.user = 9900000000002
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES ('bot-test-tenant') RETURNING tenant_id")
            self.tenant_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, is_active)
                VALUES (%s, 'bot-fixture.example', 'custom', %s, true)
                RETURNING site_id
                """,
                (self.tenant_id, self.chat),
            )
            self.site_id = str(cur.fetchone()[0])

    def tearDown(self):
        self.conn.rollback()
        self._sp.close()

    def test_sessions_dedupe_precedence_and_hmac(self):
        # composite PK: same chat, different users
        self.assertTrue(state.set_session_mode(self.conn, self.chat, self.user, "await_arg", "health", {"x": 1}))
        self.assertTrue(state.set_session_mode(self.conn, self.chat, self.user + 1, "site_picker", None, {"c": []}))
        s1 = state.get_session(self.conn, self.chat, self.user)
        s2 = state.get_session(self.conn, self.chat, self.user + 1)
        self.assertEqual((s1["mode"], s1["step"], s1["payload"]["x"]), ("await_arg", "health", 1))
        self.assertEqual((s2["mode"], s2["step"]), ("site_picker", None))
        # conditional update safe
        self.assertFalse(state.set_session_mode(self.conn, self.chat, self.user, "idle", expected_mode="site_picker"))
        self.assertEqual(state.get_session(self.conn, self.chat, self.user)["mode"], "await_arg")
        self.assertTrue(state.set_session_mode(self.conn, self.chat, self.user, "site_picker", expected_mode="await_arg"))
        self.assertTrue(state.clear_session_mode(self.conn, self.chat, self.user))
        cleared = state.get_session(self.conn, self.chat, self.user)
        self.assertEqual((cleared["mode"], cleared["step"], cleared["payload"]), ("idle", None, {}))

        # last_site TTL / active check; clear_session preserves it
        self.assertTrue(state.touch_last_site(self.conn, self.chat, self.user, self.site_id))
        self.assertEqual(state.get_active_last_site(self.conn, self.chat, self.user), self.site_id)
        self.assertTrue(state.set_session_mode(self.conn, self.chat, self.user, "await_arg", "audit"))
        self.assertTrue(state.clear_session_mode(self.conn, self.chat, self.user))
        self.assertEqual(state.get_active_last_site(self.conn, self.chat, self.user), self.site_id)
        with self.conn.cursor() as cur:
            cur.execute("UPDATE bot_sessions SET last_site_at = NOW() - interval '16 minutes' WHERE chat_id=%s AND telegram_user_id=%s", (self.chat, self.user))
        self.assertIsNone(state.get_active_last_site(self.conn, self.chat, self.user))
        state.touch_last_site(self.conn, self.chat, self.user, self.site_id)
        with self.conn.cursor() as cur:
            cur.execute("UPDATE sites SET is_active = false WHERE site_id = %s", (self.site_id,))
        self.assertIsNone(state.get_active_last_site(self.conn, self.chat, self.user))
        with self.conn.cursor() as cur:
            cur.execute("UPDATE sites SET is_active = true WHERE site_id = %s", (self.site_id,))

        # onboarding precedence read-only
        self.assertFalse(state.has_active_onboarding(self.conn, self.chat))
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO telegram_onboarding_state (chat_id, mode, step, payload) VALUES (%s, 'add', 'domain', '{}')", (self.chat,))
        self.assertTrue(state.has_active_onboarding(self.conn, self.chat))
        with self.conn.cursor() as cur:
            cur.execute("UPDATE telegram_onboarding_state SET mode='edit', step='edit_menu' WHERE chat_id=%s", (self.chat,))
        self.assertTrue(state.has_active_onboarding(self.conn, self.chat))
        with self.conn.cursor() as cur:
            cur.execute("UPDATE telegram_onboarding_state SET mode='await_arg' WHERE chat_id=%s", (self.chat,))
        self.assertFalse(state.has_active_onboarding(self.conn, self.chat))

        # dedupe claim/done/release/reclaim expiry
        key = f"tg:{self.chat}"
        self.assertTrue(state.claim_dedupe(self.conn, key))
        self.assertFalse(state.claim_dedupe(self.conn, key))
        self.assertTrue(state.mark_dedupe_done(self.conn, key))
        self.assertFalse(state.claim_dedupe(self.conn, key))
        self.assertTrue(state.release_dedupe(self.conn, key))
        self.assertTrue(state.claim_dedupe(self.conn, key))
        with self.conn.cursor() as cur:
            cur.execute("UPDATE bot_dedupe SET expires_at = NOW() - interval '1 minute' WHERE dedupe_key=%s", (key,))
        self.assertTrue(state.claim_dedupe(self.conn, key))
        state.release_dedupe(self.conn, key)

        # HMAC continuation
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": "unit-test-signing-key"}, clear=False):
            token = state.sign_continuation({"request_id": "r1", "action_id": "a1"}, ttl_minutes=15)
            payload = state.verify_continuation(token)
            self.assertEqual((payload["request_id"], payload["action_id"]), ("r1", "a1"))
            self.assertIn("exp", payload)
            tampered = token[:-2] + ("AA" if token[-2:] != "AA" else "BB")
            self.assertIsNone(state.verify_continuation(tampered))
            expired = state.sign_continuation({"request_id": "r1"}, ttl_minutes=-1)
            self.assertIsNone(state.verify_continuation(expired))
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": "", "VAULT_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                state.sign_continuation({"request_id": "r1"})

    def test_privileges_and_tables(self):
        with self.conn.cursor() as cur:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cur.execute("SELECT has_table_privilege('seo_app','public.site_credentials',%s)", (priv,))
                self.assertFalse(cur.fetchone()[0], priv)
                cur.execute("SELECT has_table_privilege('seo_app','public.bot_sessions',%s)", (priv,))
                self.assertFalse(cur.fetchone()[0], priv)
                cur.execute("SELECT has_table_privilege('seo_app','public.bot_dedupe',%s)", (priv,))
                self.assertFalse(cur.fetchone()[0], priv)
                cur.execute("SELECT has_table_privilege('seo_worker','public.bot_sessions',%s)", (priv,))
                self.assertTrue(cur.fetchone()[0], priv)
                cur.execute("SELECT has_table_privilege('seo_worker','public.bot_dedupe',%s)", (priv,))
                self.assertTrue(cur.fetchone()[0], priv)
            cur.execute("SELECT to_regclass('public.bot_sessions'), to_regclass('public.bot_dedupe')")
            self.assertEqual(cur.fetchone(), ("bot_sessions", "bot_dedupe"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
