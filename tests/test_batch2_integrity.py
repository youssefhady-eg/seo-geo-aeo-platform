"""Batch 2 regression tests (Python side): decoding, parsers, challenge logic, retries,
bot-check rules, canonical llms.txt, and WF 03/04 SQL against real Postgres.

Run inside the worker container:  python tests/test_batch2_integrity.py
"""
from __future__ import annotations

import json
import sys
import unittest
import os
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx

from adapters.shared import openaeo_site_check as oaeo
from worker import audit, bot_check, llms_txt
from worker.safe_http import SafeHTTPError, SafeResponse

WF03 = ROOT / "n8n-workflows" / "03_weekly_audit_cwv_geo_aeo.json"
WF04 = ROOT / "n8n-workflows" / "04_daily_alerts_site_guard.json"
SITE_VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"


def _safe_resp(url: str, status: int = 200, text: str = "", headers: dict | None = None, history: list | None = None) -> SafeResponse:
    h = {"content-type": "text/html; charset=utf-8"}
    if headers:
        h.update(headers)
    return SafeResponse(status_code=status, headers=httpx.Headers(h), content=text.encode("utf-8"),
                        url=url, redirect_hops=len(history or []), history=history or [])


class DecodeTests(unittest.TestCase):
    def test_windows_1256_meta_charset_no_mojibake(self):
        html = '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1256"></head><body>مرحبا بكم في فونديرا</body></html>'
        raw = html.encode("windows-1256")
        text = oaeo._decode_body(raw, {"Content-Type": "text/html"})
        self.assertIn("مرحبا بكم في فونديرا", text)
        self.assertNotIn("Ù", text)

    def test_windows_1256_content_type_header(self):
        raw = "أسعار وباقات فونديرا".encode("windows-1256")
        text = oaeo._decode_body(raw, {"content-type": "text/html; charset=windows-1256"})
        self.assertEqual(text, "أسعار وباقات فونديرا")

    def test_charset_fallback_utf8(self):
        raw = "hello مرحبا".encode("utf-8")
        self.assertEqual(oaeo._decode_body(raw, {}), "hello مرحبا")


class ParserTests(unittest.TestCase):
    HTML = (
        '<html lang="ar"><head>'
        '<meta content="وصف الصفحة" name="description">'
        '<link href="https://shop.example/pricing" rel="Canonical">'
        '<meta content="noindex, follow" name="ROBOTS">'
        '<link hreflang="en" href="https://shop.example/en/pricing" rel="alternate">'
        '<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","offers":{"@type":"Offer"}}</script>'
        '</head><body><h1>السعر</h1><h2>ثاني</h2></body></html>'
    )

    def test_attribute_order_independent(self):
        a = audit.analyze_html("https://shop.example/pricing", self.HTML)
        self.assertEqual(a["meta_description"], "وصف الصفحة")
        self.assertEqual(a["canonical_url"], "https://shop.example/pricing")
        self.assertTrue(a["noindex"])
        self.assertEqual(a["h1"], "السعر")
        self.assertEqual(a["hreflangs"], ["en"])
        self.assertEqual(a["schema_types"], ["Offer", "Product"])
        self.assertFalse(a["has_canonical"] is False)

    def test_openaeo_parser_same_rules(self):
        seo = oaeo.extract_page_seo(self.HTML)
        self.assertEqual(seo["meta_description"], "وصف الصفحة")
        self.assertEqual(seo["canonical"], "https://shop.example/pricing")
        self.assertTrue(seo["noindex"])
        self.assertEqual(seo["hreflang"], ["en"])
        self.assertEqual(seo["json_ld_types"], ["Offer", "Product"])


class ChallengeTests(unittest.TestCase):
    def test_200_with_recaptcha_script_is_not_challenged(self):
        html = ('<html><head><title>Pricing — Shop</title>'
                '<script src="https://www.google.com/recaptcha/api.js"></script>'
                '<script>window.recaptchaSiteKey="x"; /* captcha widget */</script></head>'
                '<body>captcha protected form</body></html>')
        self.assertFalse(oaeo.looks_challenged(200, {"Content-Type": "text/html"}, html))
        self.assertIsNone(oaeo.challenge_evidence(200, {}, html))

    def test_challenge_title_and_headers_detected(self):
        html = "<html><head><title>Just a moment...</title></head><body>waiting</body></html>"
        self.assertEqual(oaeo.challenge_evidence(200, {}, html), "title")
        self.assertEqual(oaeo.challenge_evidence(403, {"cf-mitigated": "challenge"}, "<html>blocked</html>"), "header")
        self.assertEqual(oaeo.challenge_evidence(403, {}, "<html>blocked</html>"), "status")
        self.assertIsNone(oaeo.challenge_evidence(404, {}, "<html>not found</html>"))


class RetryUnverifiedTests(unittest.TestCase):
    def test_openaeo_fetch_retries_transient(self):
        calls = []
        with mock.patch.object(oaeo, "_fetch_once", side_effect=lambda u, ua, l: (calls.append(u) or (429, {}, "slow", u))):
            status, _, _, _ = oaeo.fetch("https://x.example/llms.txt", tries=3, backoff=0)
        self.assertEqual(status, 429)
        self.assertEqual(len(calls), 3)

    def test_openaeo_probe_llms_unverified_not_missing(self):
        with mock.patch.object(oaeo, "fetch", return_value=(503, {}, "unavailable", "https://x.example/llms.txt")):
            info = oaeo.probe_llms("https://x.example", "llms.txt")
        self.assertEqual(info["status"], "unverified")
        self.assertTrue(info["unverified"])
        self.assertFalse(info["present"])

    def test_openaeo_probe_llms_missing_404(self):
        with mock.patch.object(oaeo, "fetch", return_value=(404, {}, "not found", "https://x.example/llms.txt")):
            info = oaeo.probe_llms("https://x.example", "llms.txt")
        self.assertEqual(info["status"], 404)
        self.assertFalse(info["present"])
        self.assertFalse(info["unverified"])

    def test_worker_llms_probe_unverified_on_5xx(self):
        with mock.patch.object(audit, "safe_get", return_value=_safe_resp("https://x.example/llms.txt", 500, "err")):
            info = audit._probe_llms_file("https://x.example/", "llms.txt")
        self.assertEqual(info["status"], "unverified")
        self.assertTrue(info["unverified"])
        self.assertFalse(info["present"])

    def test_worker_llms_probe_unverified_on_network_error(self):
        with mock.patch.object(audit, "safe_get", side_effect=SafeHTTPError("ConnectError")):
            info = audit._probe_llms_file("https://x.example/", "llms.txt")
        self.assertEqual(info["status"], "unverified")
        self.assertTrue(info["unverified"])


class BotCheckTests(unittest.TestCase):
    class FakeSession:
        def __init__(self, responses):
            self.responses = responses  # dict ua-substring -> list of (status, headers) or Exception

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def _next(self, ua):
            key = "browser" if ua == bot_check.BROWSER_UA else ua
            seq = None
            for k, v in self.responses.items():
                if k in ua or k == key:
                    seq = v
                    break
            if seq is None:
                return 200, {}
            item = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(item, Exception):
                raise item
            return item

        def get(self, url, headers=None, **kw):
            ua = (headers or {}).get("User-Agent", "")
            status, hdrs = self._next(ua)
            return _safe_resp(url, status, "<html>ok</html>", headers=hdrs)

    def _run(self, responses, rules=None, include_training=False):
        fake = self.FakeSession(responses)
        with mock.patch.object(bot_check, "SafeSession", lambda **kw: fake):
            return bot_check.check_bot_access("shop.example", include_training_bots=include_training, rules=rules)

    def test_single_429_is_unverified_not_blocked(self):
        res = self._run({"Googlebot": [(429, {})], "browser": [(200, {})], "bingbot": [(200, {})], "OAI": [(200, {})], "Perplexity": [(200, {})], "ClaudeBot": [(200, {})]})
        entry = res["bots"]["Googlebot"]
        self.assertFalse(entry["blocked"])
        self.assertEqual(entry["status"], "unverified")
        self.assertIn("Googlebot", res["unverified_bots"])
        self.assertEqual(res["blocked_search_bots"], [])
        self.assertFalse(res["has_edge_block"])

    def test_timeout_is_unverified(self):
        res = self._run({"Googlebot": [SafeHTTPError("ReadTimeout")], "browser": [(200, {})],
                         "bingbot": [(200, {})], "OAI": [(200, {})], "Perplexity": [(200, {})], "ClaudeBot": [(200, {})]})
        self.assertEqual(res["bots"]["Googlebot"]["status"], "unverified")
        self.assertFalse(res["bots"]["Googlebot"]["blocked"])

    def test_single_403_then_200_not_blocked(self):
        res = self._run({"Googlebot": [(403, {}), (200, {})], "browser": [(200, {})],
                         "bingbot": [(200, {})], "OAI": [(200, {})], "Perplexity": [(200, {})], "ClaudeBot": [(200, {})]})
        self.assertFalse(res["bots"]["Googlebot"]["blocked"])
        self.assertEqual(res["bots"]["Googlebot"]["status"], "ok")

    def test_persistent_403_confirmed_block(self):
        res = self._run({"Googlebot": [(403, {}), (403, {})], "browser": [(200, {})],
                         "bingbot": [(200, {})], "OAI": [(200, {})], "Perplexity": [(200, {})], "ClaudeBot": [(200, {})]})
        entry = res["bots"]["Googlebot"]
        self.assertTrue(entry["blocked"])
        self.assertEqual(entry["evidence"], "status_persistent")
        self.assertEqual(res["blocked_search_bots"], ["Googlebot"])
        self.assertTrue(res["has_edge_block"])

    def test_challenge_header_single_shot_is_confirmed(self):
        res = self._run({"Perplexity": [(403, {"cf-mitigated": "challenge"})], "browser": [(200, {})],
                         "Googlebot": [(200, {})], "bingbot": [(200, {})], "OAI": [(200, {})], "ClaudeBot": [(200, {})]})
        self.assertTrue(res["bots"]["PerplexityBot"]["blocked"])
        self.assertEqual(res["bots"]["PerplexityBot"]["evidence"], "header:cf-mitigated")

    def test_baseline_blocked_downgrades_to_unverified(self):
        res = self._run({"Googlebot": [(403, {}), (403, {})], "browser": [(403, {})],
                         "bingbot": [(200, {})], "OAI": [(200, {})], "Perplexity": [(200, {})], "ClaudeBot": [(200, {})]})
        self.assertFalse(res["bots"]["Googlebot"]["blocked"])
        self.assertTrue(res["bots"]["Googlebot"].get("blocked_by_baseline"))
        self.assertEqual(res["blocked_search_bots"], [])

    def test_rules_disable_and_watchlist(self):
        off = self._run({}, rules={"check_ai_bots": False})
        self.assertTrue(off.get("skipped"))
        self.assertEqual(off["bots"], {})
        watched = self._run({"Googlebot": [(200, {})], "browser": [(200, {})]},
                            rules={"watched_bots": ["Googlebot"], "check_training_bots": True})
        self.assertEqual(sorted(watched["bots"].keys()), ["Googlebot"])
        self.assertEqual(watched["rules_applied"]["alert_cooldown_hours"], 24)


class WorkerAuditTests(unittest.TestCase):
    def test_canonical_origin_and_llms_probes(self):
        home_html = ('<html><head><title>Shop</title><meta name="description" content="d">'
                     '<link rel="canonical" href="https://www.shop.example/">'
                     '<script type="application/ld+json">{"@type":"Organization"}</script></head>'
                     '<body><h1>Shop</h1>' + ("<p>word " * 400) + '</p></body></html>')
        history = [{"from": "https://shop.example/", "to": "https://www.shop.example/", "status": 308}]

        def fake_get(url, **kw):
            if url.rstrip("/") == "https://shop.example":
                return _safe_resp("https://www.shop.example/", 200, home_html, history=history)
            if url.endswith("/llms.txt"):
                return _safe_resp(url, 200, "# www.shop.example\n\n- [Shop](https://www.shop.example/)\n", headers={"content-type": "text/plain"})
            if url.endswith("/llms-full.txt"):
                return _safe_resp(url, 404, "not found")
            return _safe_resp(url, 200, home_html)

        with mock.patch.object(audit, "safe_get", side_effect=fake_get):
            res = audit.run_aeo_audit("shop.example", sample_pages=0)
        co = res["canonical_origin"]
        self.assertEqual(co["canonical_host"], "www.shop.example")
        self.assertEqual(co["redirect_hops"], 1)
        self.assertTrue(co["apex_redirects_to_www"])
        self.assertTrue(res["llms_txt"]["present"])
        self.assertGreater(res["llms_txt"]["bytes"], 0)
        self.assertEqual(res["llms_full_txt"]["status"], 404)
        self.assertFalse(res["llms_full_txt"]["present"])
        self.assertEqual(res["sample_pages_meta"]["json_ld_types"], ["Organization"])
        self.assertEqual(res["unverified_probes"], [])


class LlmsTxtCanonicalTests(unittest.TestCase):
    def test_canonical_host_used_for_links(self):
        from adapters.base import ContentItem

        items = [
            ContentItem(external_id="1", asset_type="page", language="en", url="https://shop.example/pricing",
                        slug="pricing", title="Pricing", meta_description="Plans"),
            ContentItem(external_id="2", asset_type="blog_post", language="en", url="http://www.shop.example/blog/a",
                        slug="a", title="Post", meta_description=""),
        ]
        body = llms_txt.generate_llms_txt("shop.example", "Shop", items, canonical_host="www.shop.example")
        self.assertIn("(https://www.shop.example/pricing)", body)
        self.assertIn("(https://www.shop.example/blog/a)", body)
        self.assertNotIn("https://shop.example/", body)
        self.assertTrue(body.startswith("# www.shop.example"))
        item = llms_txt.build_llms_txt_item("shop.example", "Shop", items, canonical_host="www.shop.example")
        self.assertEqual(item.url, "https://www.shop.example/llms.txt")


class WorkflowSQLTests(unittest.TestCase):
    def _conn(self):
        import psycopg2

        return psycopg2.connect("")

    def _query(self, path, node):
        d = json.loads(path.read_text(encoding="utf-8"))
        return next(n for n in d["nodes"] if n["name"] == node)["parameters"]["query"].strip().rstrip(";")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf03_load_query_inventory(self):
        q = self._query(WF03, "Load Active Sites")
        self.assertNotIn("has_llms_txt", q)
        for col in ("total_pages", "missing_meta_title_count", "thin_pages_count", "pricing_url_count",
                    "comparison_url_count", "blog_url_count", "faq_url_count",
                    "pricing_keyword_pages", "comparison_keyword_pages", "faq_keyword_pages",
                    "latest_sync_at", "child_sites"):
            self.assertIn(col, q)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE wf03_load(text, text, text, text) AS " + q)
            cur.execute("EXECUTE wf03_load('', '', '', '')")
            rows = cur.fetchall()
            # Substring domain query must NOT match sites (exact normalized matching only).
            cur.execute("EXECUTE wf03_load('von', '', '', '')")
            self.assertEqual(cur.fetchall(), [])
            # Wrong tenant_id must NOT match even when site_id is supplied.
            cur.execute("EXECUTE wf03_load('', '', %s, '00000000-0000-0000-0000-000000000000')", (SITE_VONDERA,))
            self.assertEqual(cur.fetchall(), [])
        self.assertGreaterEqual(len(rows), 1)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf03_save_skips_failed_geo_probes(self):
        q = self._query(WF03, "Save Weekly Audit")
        self.assertIn("probe_status", q)
        probes = json.dumps([
            {"query_text": "q1", "probe_status": "ok", "brand_mentioned": True, "cited_urls": ["https://x.example/"], "total_results": 5},
            {"query_text": "q2", "probe_status": "failed", "brand_mentioned": False, "cited_urls": [], "total_results": 0, "error": "timeout"},
        ])
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("PREPARE wf03_save(uuid,int,int,numeric,int,jsonb,text,text,jsonb,int,int,int,jsonb,jsonb,text) AS " + q)
                cur.execute(
                    "EXECUTE wf03_save(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (SITE_VONDERA, None, None, None, None, json.dumps({"test": True}), "on_demand",
                     "<b>t</b>", json.dumps({"p0_critical": []}), 0, 0, 0, json.dumps({"bots": {}}), probes,
                     "wf03-batch2-test"),
                )
                out = cur.fetchone()
                self.assertEqual(int(out[2]), 1)  # only the ok probe inserted
                cur.execute(
                    "SELECT query_text, probe_status FROM geo_citation_checks WHERE site_id=%s AND query_text='q2' AND probe_status='failed'",
                    (SITE_VONDERA,),
                )
                self.assertEqual(cur.fetchall(), [])
            conn.rollback()

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf04_alert_dedup(self):
        q = self._query(WF04, "Log Alert & Dedup")
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("PREPARE wf04_dedup(uuid,text,text,int,text,text) AS " + q)
                key = "batch2_test_dedup_key"
                cur.execute("EXECUTE wf04_dedup(%s,%s,%s,%s,%s,%s)", (SITE_VONDERA, key, "info", 24, "first", "1"))
                first = cur.fetchall()
                self.assertEqual(len(first), 1)
                cur.execute("EXECUTE wf04_dedup(%s,%s,%s,%s,%s,%s)", (SITE_VONDERA, key, "info", 24, "second", "1"))
                second = cur.fetchall()
                self.assertEqual(len(second), 0)  # deduped inside cooldown window
            conn.rollback()


if __name__ == "__main__":
    unittest.main(verbosity=2)
