"""Batch 9.1 tests: BiDi/invisible input stripping, clean <code> chips, failed-probe surface scoring, /sync replies.

Run inside the worker container:  python tests/test_batch9_1_bidi_input.py
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import unittest
import os
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.shared import openaeo_site_check  # noqa: E402
from worker import correlate, store, urls  # noqa: E402

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
ADMIN_USER = "e88611fd-e48f-4017-87c5-585e2f3f0428"
INVIS = "\u2066\u2069\u200f\u200b\u202a\ufeff"


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


def _sync_sql() -> str:
    js = _node(_wf(), "Prepare Command")["parameters"]["jsCode"]
    start = js.index("} else if (cmd === 'sync') {")
    end = js.index("sql_params = [userId, dom];", start)
    block = js[start:end]
    m = re.search(r"sql = `([\s\S]*?)`;", block)
    assert m, "sync SQL not found"
    return m.group(1)


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


class WorkerBidiStripTests(unittest.TestCase):
    def test_urls_strip_invisible_and_normalize(self):
        for ch in INVIS:
            self.assertEqual(urls.strip_invisible(f"a{ch}b"), "ab")
        self.assertEqual(urls.normalize_domain("\u206669r7r7a.shop\u2069"), "69r7r7a.shop")
        self.assertEqual(urls.normalize_domain("\u200bhttps://\u200fwww.Example.COM\u2069/path?q=1"), "example.com")
        self.assertEqual(urls.apex_domain("\u2066WWW.Vondera.app\u2069"), "vondera.app")

    def test_openaeo_valid_domain_strips_and_still_rejects_bad(self):
        self.assertTrue(openaeo_site_check.valid_domain("\u206669r7r7a.shop\u2069"))
        self.assertTrue(openaeo_site_check.valid_domain("\u200fvondera.app\u200b"))
        self.assertTrue(openaeo_site_check.valid_domain("69r7r7a.shop"))
        for bad in ("", "x", "bad domain", "http://x.com", "x.com/path", "x.com:443", "\u2066bad domain\u2069", "a..b"):
            self.assertFalse(openaeo_site_check.valid_domain(bad), bad)
        self.assertEqual(openaeo_site_check.strip_invisible("\u2066abc\u200f"), "abc")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_live_site_resolution_strips_invisible(self):
        site = store.load_site_by_domain("\u206669r7r7a.shop\u2069")
        self.assertIsNotNone(site)
        self.assertEqual(site["domain"], "69r7r7a.shop")
        ref = correlate.resolve_site_ref(domain="\u2066vondera.app\u2069")
        self.assertIsNotNone(ref)
        self.assertEqual(ref["domain"], "vondera.app")


class FailedProbeSurfaceScoreTests(unittest.TestCase):
    def test_openaeo_surface_score_returns_none_on_failed_homepage(self):
        failed = [
            {"detail": "domain must be a plain hostname such as example.com"},
            {"error": {"message": "timeout"}},
            {"timed_out": True},
            {"homepage": {"status": "unverified"}},
            {"homepage": {"status": None}},
            {"homepage": {"status": 0}},
            {"homepage": {"status": -1}},
            {"homepage": {"status": 500, "raw_html_text_chars": 10}, "crawler_fetch": {"GPTBot": {"status": 500}}},
            {"homepage": {"status": 200, "raw_html_text_chars": 0}, "crawler_fetch": {}},
            {},
        ]
        for report in failed:
            self.assertIsNone(correlate.openaeo_surface_score(report), report)
        summary = correlate.compact_openaeo_summary({"detail": "OpenAEO site_check failed: Couldn't reach"})
        self.assertIsNone(summary["aeo_surface_score"])

    def test_openaeo_surface_score_valid_and_zero_raw_with_crawlers(self):
        good = {
            "homepage": {"status": 200, "raw_html_text_chars": 5000, "schema_types": ["Organization"]},
            "crawler_fetch": {"GPTBot": {"status": 200, "challenged": False}},
            "problems": [], "unverified_probes": [], "could_not_fetch": [],
        }
        self.assertEqual(correlate.openaeo_surface_score(good), 100.0)
        raw0_crawlers = {
            "homepage": {"status": 200, "raw_html_text_chars": 0},
            "crawler_fetch": {"GPTBot": {"status": 200, "challenged": False}},
            "problems": [], "unverified_probes": [], "could_not_fetch": [],
        }
        self.assertEqual(correlate.openaeo_surface_score(raw0_crawlers), 75.0)
        self.assertEqual(correlate.openaeo_surface_score({**good, "problems": ["a", "b"]}), 80.0)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_failed_probe_snapshot_does_not_downgrade_live_crawl_score(self):
        src = inspect.getsource(correlate.score_health)
        self.assertIn('summary.get("aeo_surface_score")', src)
        self.assertIn("if val is not None:", src)
        health = correlate.compute_site_health(domain="vondera.app")
        self.assertIsNotNone(health)
        self.assertEqual(float(health["health"]["subscores"]["crawl_aeo"]), 100.0)


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class Wf09BidiAndCodeChipTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.nodes = {n["name"]: n for n in self.d["nodes"]}

    def test_zero_env_references(self):
        for n in self.d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")

    def test_parse_action_onboarding_prepare_strip_invisible(self):
        for name, needles in {
            "Parse Action": [
                "const stripInvisible =", "[\\u200B-\\u200F\\u202A-\\u202E\\u2060-\\u206F\\uFEFF]",
                "const text = stripInvisible(", "const cbData = stripInvisible(",
            ],
            "Process Onboarding Step": [
                "const stripInvisible =", "const args = stripInvisible(", "const cleanDomain = (raw) => stripInvisible(raw)",
                "const cleanCreds =", "const raw = stripInvisible(rawArgs).trim()",
            ],
            "Prepare Command": [
                "const stripInvisible =", "const cmd = stripInvisible(", "const args = stripInvisible(",
                "const cleanDomain = (raw) => stripInvisible(raw)",
            ],
        }.items():
            js = self.nodes[name]["parameters"]["jsCode"]
            for needle in needles:
                self.assertIn(needle, js, f"{name} missing {needle}")

    def test_code_helpers_never_put_marks_inside_code(self):
        render_js = self.nodes["Render Command Reply"]["parameters"]["jsCode"]
        self.assertNotIn("u2066", render_js)
        self.assertNotIn("u2069", render_js)
        self.assertIn("const code = (s) => `<code>${esc(s)}</code>`;", render_js)
        qa_js = self.nodes["Format Site Brain Q&A Reply"]["parameters"]["jsCode"]
        self.assertIn("(<code>.*?<\\/code>|<[^>]+>)", qa_js)
        self.assertIn("if (p.startsWith('<code>')) return `\\u2066${p}\\u2069`;", qa_js)
        self.assertIn("inCode", qa_js)
        # Static sweep: no JS string literal puts LRI/PDI/RLM immediately inside a <code> chip.
        for n in self.d["nodes"]:
            js = n["parameters"].get("jsCode") or ""
            self.assertIsNone(re.search(r"<code>[^<`]{0,40}\\\\u20(?:66|69|0[fF])", js), n["name"])
            self.assertIsNone(re.search(r"\\\\u20(?:66|69|0[fF])[^<>`]{0,40}</code>", js), n["name"])

    def test_format_audit_report_guards_failed_probe(self):
        js = self.nodes["Format Audit Report"]["parameters"]["jsCode"]
        for needle in (
            "const probeFailed =", "unverified (probe failed)", "Probe error:",
            "if (!probeFailed && deductions.length)", "if (!probeFailed && problems.length)",
            "raw_html_text_chars", "crawler_fetch",
        ):
            self.assertIn(needle, js)
        self.assertIn("res.detail || res.error", js)

    def test_sync_sql_always_returns_one_row(self):
        sql = _sync_sql()
        self.assertIn("SELECT json_build_object('domain', (", sql)
        self.assertIn("LIMIT 1", sql)
        # n8n uses $1/$2 placeholders; psycopg2 uses %s.
        pg_sql = sql.replace("$1", "%s").replace("$2", "%s")
        conn = psycopg2.connect("")
        try:
            with conn.cursor() as cur:
                def _params(domain):
                    # n8n $1/$2 placeholders may repeat; psycopg2 needs one value per %s occurrence
                    return (ADMIN_USER,) + (domain,) * max(0, pg_sql.count("%s") - 1)
                cur.execute(pg_sql, _params("69r7r7a.shop"))
                rows = cur.fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0]["domain"], "69r7r7a.shop")
                cur.execute(pg_sql, _params("does-not-exist.example"))
                rows = cur.fetchall()
                self.assertEqual(len(rows), 1)
                self.assertIsNotNone(rows[0][0])
                self.assertIsNone(rows[0][0]["domain"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
