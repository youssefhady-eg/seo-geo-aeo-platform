"""Batch 1 regression tests: URLs, SSRF-safe HTTP, partial-sync safety, CRO hygiene, WF SQL.

Standalone (no pytest required): run inside the worker container with
    python tests/test_batch1_integrity.py
"""
from __future__ import annotations

import contextlib
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx

from adapters.base import ContentItem
from adapters.custom import adapter as adapter_mod
from worker import cro_audit, store
from worker.safe_http import SafeHTTPError, SafeResponse, UnsafeURLError, resolve_canonical_origin, safe_get
from worker.urls import canonical_url, normalize_domain, same_site_host

WF05 = ROOT / "n8n-workflows" / "05_monthly_client_report.json"
WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
UID = "e88611fd-e48f-4017-87c5-585e2f3f0428"
SITE_ID = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"


def _resp(url: str, status: int = 200, text: str = "", content_type: str = "text/html") -> SafeResponse:
    return SafeResponse(
        status_code=status,
        headers=httpx.Headers({"content-type": content_type}),
        content=text.encode("utf-8"),
        url=url,
    )


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


class URLTests(unittest.TestCase):
    def test_normalize_domain(self):
        self.assertEqual(normalize_domain("https://WWW.Example.COM/path?x=1#f"), "example.com")
        self.assertEqual(normalize_domain("www.example.com.", strip_www=False), "www.example.com")
        self.assertEqual(normalize_domain("example.com/"), "example.com")

    def test_canonical_url_table(self):
        self.assertEqual(canonical_url("https://vondera.app/"), "https://vondera.app/")
        self.assertEqual(canonical_url("https://www.vondera.app/pricing/"), "https://www.vondera.app/pricing")
        self.assertEqual(canonical_url("/pricing", canonical_host="www.vondera.app"), "https://www.vondera.app/pricing")
        self.assertEqual(canonical_url("vondera.app"), "https://vondera.app/")
        self.assertEqual(canonical_url("http://vondera.app/pricing/?a=1#frag"), "https://vondera.app/pricing?a=1")
        self.assertEqual(canonical_url("https://vondera.app/", canonical_host="www.vondera.app"), "https://www.vondera.app/")

    def test_same_site_host(self):
        self.assertTrue(same_site_host("https://vondera.app/pricing", "www.vondera.app"))
        self.assertTrue(same_site_host("https://www.vondera.app/", "vondera.app"))
        self.assertTrue(same_site_host("/pricing", "vondera.app"))
        self.assertFalse(same_site_host("https://shop.vondera.app/", "vondera.app"))
        self.assertFalse(same_site_host("https://evil.example/vondera.app", "vondera.app"))
        self.assertFalse(same_site_host("https://notvondera.app/", "vondera.app"))


class SSRFTests(unittest.TestCase):
    def test_private_targets_rejected(self):
        for target in (
            "http://127.0.0.1/",
            "http://postgres:5432/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "file:///etc/passwd",
        ):
            with self.subTest(target=target):
                with self.assertRaises((UnsafeURLError, SafeHTTPError)):
                    safe_get(target, timeout=3.0)

    def test_cross_host_redirect_rejected_after_vetted_hop(self):
        """A public host redirecting to a private address must fail validation on the hop."""
        calls = []

        def fake_resolve(url, allow_private):
            calls.append(url)
            raise UnsafeURLError("Refusing non-public IP address (10.0.0.5)")

        with mock.patch("worker.safe_http._resolve", side_effect=fake_resolve):
            with self.assertRaises(UnsafeURLError):
                with mock.patch.object(httpx.Client, "stream") as stream:
                    stream.return_value.__enter__.return_value = mock.Mock(
                        status_code=302, headers=httpx.Headers({"location": "http://10.0.0.5/admin"})
                    )
                    safe_get("https://public.example/")

    def test_cross_host_robots_sitemap_rejected(self):
        adapter = adapter_mod.CustomAdapter("shop.example")
        adapter.canonical_host = "shop.example"

        class FakeSession:
            def get(self, url, **kwargs):
                if url.endswith("/robots.txt"):
                    return _resp(url, 200, "Sitemap: https://evil.example/sitemap.xml\nSitemap: https://shop.example/sitemap.xml\n", "text/plain")
                if url.endswith("/sitemap.xml"):
                    return _resp(url, 200, "<urlset><url><loc>https://shop.example/pricing</loc></url></urlset>", "application/xml")
                return _resp(url, 200, "<html><title>Home</title></html>")

        failures: list[str] = []
        sitemaps = adapter._collect_sitemap_urls(FakeSession(), failures)
        self.assertEqual(sitemaps, ["https://shop.example/sitemap.xml"])
        self.assertTrue(any("cross-host" in f for f in failures))

    def test_cro_target_rejects_cross_host(self):
        from worker import app as app_mod

        site = {"domain": "vondera.app", "canonical_host": "www.vondera.app"}
        # relative path is accepted and resolved to canonical
        self.assertEqual(app_mod._cro_target_url(site, "/pricing"), "https://www.vondera.app/pricing")
        self.assertEqual(app_mod._cro_target_url(site, "pricing"), "https://www.vondera.app/pricing")
        self.assertEqual(app_mod._cro_target_url(site, None), "https://www.vondera.app/")
        for bad in ("https://evil.example/pricing", "http://169.254.169.254/", "//evil.example/x",
                    "javascript:alert(1)", "evil.example/path", "https://shop.vondera.app/"):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception) as ctx:
                    app_mod._cro_target_url(site, bad)
                self.assertEqual(getattr(ctx.exception, "status_code", None), 400)


class CanonicalOriginTests(unittest.TestCase):
    def test_resolve_canonical_origin_vondera_sni(self):
        """Live TLS check: apex redirects to www and the certificate verifies (SNI preserved)."""
        try:
            info = resolve_canonical_origin("vondera.app", timeout=20.0)
        except SafeHTTPError as exc:
            self.fail(f"TLS/SSRF-safe fetch failed: {exc}")
        self.assertEqual(info["canonical_host"], "www.vondera.app")
        self.assertTrue(info["apex_redirects_to_www"])
        self.assertEqual(info["requested_url"], "https://vondera.app/")
        self.assertGreaterEqual(info["redirect_hops"], 1)


class PartialSyncTests(unittest.TestCase):
    def _fake_session(self):
        sitemap = (
            "<urlset>"
            "<url><loc>https://shop.example/</loc></url>"
            "<url><loc>https://shop.example/about</loc></url>"
            "<url><loc>https://shop.example/pricing</loc></url>"
            "<url><loc>https://shop.example/contact</loc></url>"
            "</urlset>"
        )

        class FakeSession:
            def get(self, url, **kwargs):
                if url.endswith("/robots.txt"):
                    return _resp(url, 200, "Sitemap: https://shop.example/sitemap.xml\n", "text/plain")
                if url.endswith("/sitemap.xml"):
                    return _resp(url, 200, sitemap, "application/xml")
                if url.rstrip("/").endswith("/contact"):
                    raise SafeHTTPError("ConnectError")
                return _resp(url, 200, "<html lang='en'><head><title>Page</title></head><body>Hello world content</body></html>")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return FakeSession()

    def test_more_than_10_percent_failures_aborts_non_destructively(self):
        fake = self._fake_session()
        adapter = adapter_mod.CustomAdapter("shop.example", {"max_pages": 4})
        with mock.patch.object(adapter_mod, "SafeSession", lambda **kw: fake), \
                mock.patch.object(adapter_mod, "_RETRY_BACKOFF_S", 0.01):
            with self.assertRaises(adapter_mod.PlatformError) as ctx:
                adapter.sync()
        msg = str(ctx.exception)
        self.assertIn("1/4", msg)
        self.assertIn("not modified", msg)

    def test_save_items_allow_delete_false_skips_delete(self):
        executed: list[str] = []

        class FakeCur:
            rowcount = 1

            def execute(self, sql, *a, **k):
                executed.append(sql)

            def __enter__(self):
                return self

            def __exit__(self, *e):
                return False

        @contextlib.contextmanager
        def fake_tx():
            yield FakeCur()

        item = ContentItem(
            external_id="custom_1", asset_type="page", language="en",
            url="https://shop.example/pricing", slug="pricing", title="Pricing", body_text="body",
        )
        with mock.patch.object(store, "transaction", fake_tx), \
                mock.patch.object(store, "execute_batch", lambda cur, sql, rows, **kw: executed.append(sql)):
            store.save_items("site-1", "custom_", [item], allow_delete=False)
            self.assertFalse(any("DELETE" in s for s in executed))
            executed.clear()
            store.save_items("site-1", "custom_", [item], allow_delete=True)
            self.assertTrue(any("DELETE" in s for s in executed))


class CROHygieneTests(unittest.TestCase):
    def test_crawl_failure_skips_vision_and_marks_failed(self):
        failed = {"error": "crawl_failed", "html_bytes": 0, "screenshot_captured": False,
                  "http_status": None, "final_url": "https://shop.example/"}
        with mock.patch.object(cro_audit, "_crawl_viewport", return_value=(failed, None)), \
                mock.patch.object(cro_audit, "_run_vision_critique", side_effect=AssertionError("vision must not be called")):
            report = cro_audit.audit_cro_ux("https://shop.example/")
        self.assertEqual(report["audit_status"], "failed")
        self.assertEqual(report["overall_score"], 0)
        self.assertEqual(report["p0_critical"], [])

    def test_all_zero_vision_output_rejected(self):
        ok_metrics = {"above_fold_ctas": 2, "horizontal_overflow": False, "html_bytes": 1000, "trust_markers": {}}
        zero_vision = {
            "overall_score": 0, "cta_score": 0, "ux_score": 0, "mobile_score": 0, "trust_score": 0,
            "executive_summary": "x", "p0_critical": [], "p1_high": [], "p2_medium": [],
        }
        with mock.patch.object(cro_audit, "_crawl_viewport", return_value=(ok_metrics, "AAA")), \
                mock.patch.object(cro_audit, "_run_vision_critique", return_value=zero_vision):
            report = cro_audit.audit_cro_ux("https://shop.example/")
        self.assertEqual(report["audit_status"], "failed")


class WorkflowSQLTests(unittest.TestCase):
    def _conn(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        return psycopg2.connect("")


    def test_wf05_audited_at_sql(self):
        q = None
        for n in json.loads(WF05.read_text(encoding="utf-8"))["nodes"]:
            query = n.get("parameters", {}).get("query")
            if isinstance(query, str) and "latest_aeo_score" in query:
                q = query
                break
        self.assertIsNotNone(q)
        self.assertIn("w.audited_at", q)
        self.assertNotIn("w.created_at", q)
        # Strip the n8n $vars (WF05 has no queryReplacement; placeholders are none or literal params)
        params = re.findall(r"\$(\d+)", q)
        with self._conn() as conn, conn.cursor() as cur:
            if params:
                n = max(int(p) for p in params)
                cur.execute("PREPARE wf05 AS " + q)
                cur.execute(f"EXECUTE wf05({', '.join(['NULL'] * n)})")
            else:
                cur.execute(q)
            cur.fetchall()

    @unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
    def test_wf09_qa_sql_executes(self):
        q = None
        for n in json.loads(WF09.read_text(encoding="utf-8"))["nodes"]:
            if n["name"] == "Load Site Brain Q&A Context":
                q = n["parameters"]["query"]
        self.assertIsNotNone(q)
        self.assertNotIn("LIKE '%' || LOWER($2) || '%'", q)
        self.assertIn("s.tenant_id", q)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("PREPARE qa(uuid, text, text) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE qa(%s, %s, %s)", (UID, "vondera.app", "seo,plan"))
            rows = cur.fetchall()
        self.assertEqual(len(rows), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
