"""Tests for the Crawl4AI JavaScript-rendered fallback and Batch 11.1 hardening."""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.shared import openaeo_site_check
from worker import app as worker_app
from worker import audit, crawl4ai_client
from worker.safe_http import SafeResponse


class _StreamResp:
    def __init__(self, body: bytes, status: int = 200):
        self.status_code = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_bytes(self):
        if self._body:
            yield self._body


class _Client:
    scripted: list[object] = []
    calls: list[dict] = []
    last: "_Client | None" = None

    def __init__(self, *args, **kwargs):
        self.timeout = kwargs.get("timeout")
        self.headers = dict(kwargs.get("headers") or {})
        _Client.last = self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def stream(self, method, url, json=None):
        _Client.calls.append({"method": method, "url": url, "json": json, "headers": self.headers, "timeout": self.timeout})
        if _Client.scripted:
            item = _Client.scripted.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        payload = {"results": [{
            "success": True,
            "status_code": 200,
            "url": "https://shop.example/",
            "html": "<html><head><title>Rendered Shop</title></head><body><h1>Shop</h1><p>Rendered content with 199 EGP plan and a lot more text.</p></body></html>",
        }]}
        return _StreamResp(_json_bytes(payload), 200)


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _safe_resp(url: str, status: int = 200, text: str = "") -> SafeResponse:
    return SafeResponse(
        status_code=status,
        headers=httpx.Headers({"content-type": "text/html; charset=utf-8"}),
        content=text.encode("utf-8"),
        url=url,
        redirect_hops=0,
        history=[],
    )


class RenderFallbackTests(unittest.TestCase):
    def setUp(self):
        _Client.scripted = []
        _Client.calls = []
        _Client.last = None

    def test_render_url_posts_to_crawl4ai_with_auth_header_and_safe_timeout(self):
        with mock.patch.dict(os.environ, {"CRAWL4AI_URL": "http://crawl4ai:11235", "CRAWL4AI_API_TOKEN": "test-token"}), \
             mock.patch.object(crawl4ai_client, "_resolve_public", return_value=["93.184.216.34"]), \
             mock.patch.object(crawl4ai_client.httpx, "Client", _Client):
            rendered = crawl4ai_client.render_url("https://shop.example/", timeout=10.0)
        self.assertIsNotNone(rendered)
        self.assertIn("Rendered Shop", rendered["text"])
        self.assertEqual(rendered["status_code"], 200)
        call = _Client.calls[0]
        self.assertEqual(call["url"], "http://crawl4ai:11235/crawl")
        self.assertEqual(call["headers"].get("Authorization"), "Bearer test-token")
        self.assertEqual(call["json"]["urls"], ["https://shop.example/"])
        self.assertFalse(call["json"]["crawler_config"]["params"]["screenshot"])
        page_timeout_ms = call["json"]["crawler_config"]["params"]["page_timeout"]
        self.assertLess(page_timeout_ms, 10_000)
        self.assertLessEqual(call["timeout"].read, 10.0)

    def test_render_url_rejects_non_http_and_ssrf_targets(self):
        with mock.patch.object(crawl4ai_client.httpx, "Client", _Client):
            self.assertIsNone(crawl4ai_client.render_url("file:///etc/passwd"))
            self.assertIsNone(crawl4ai_client.render_url("ftp://shop.example/"))
        with mock.patch.object(crawl4ai_client, "_resolve_public", side_effect=ValueError("private ip")), \
             mock.patch.object(crawl4ai_client.httpx, "Client", _Client):
            self.assertIsNone(crawl4ai_client.render_url("http://169.254.169.254/latest/meta-data/"))
        self.assertEqual(_Client.calls, [])

    def test_render_url_rejects_cross_host_redirect_challenge_and_bad_status(self):
        cross = _json_bytes({"results": [{
            "success": True, "status_code": 200, "redirected_url": "https://evil.other/",
            "html": "<html><title>Evil</title><body>hi</body></html>",
        }]})
        chal_title = _json_bytes({"results": [{
            "success": True, "status_code": 200, "url": "https://shop.example/",
            "html": "<html><head><title>Just a moment...</title></head><body>cf</body></html>",
        }]})
        chal_hdr = _json_bytes({"results": [{
            "success": True, "status_code": 200, "url": "https://shop.example/",
            "response_headers": {"CF-Mitigated": "challenge"},
            "html": "<html><head><title>Shop</title></head><body>ok</body></html>",
        }]})
        failed = _json_bytes({"results": [{"success": False, "status_code": 200, "url": "https://shop.example/", "html": "<p>x</p>"}]})
        http_404 = _json_bytes({"results": [{"success": True, "status_code": 404, "url": "https://shop.example/", "html": "<p>nf</p>"}]})
        with mock.patch.dict(os.environ, {"CRAWL4AI_URL": "http://crawl4ai:11235"}), \
             mock.patch.object(crawl4ai_client, "_resolve_public", return_value=["93.184.216.34"]), \
             mock.patch.object(crawl4ai_client.httpx, "Client", _Client):
            for body in (cross, chal_title, chal_hdr, failed, http_404):
                _Client.scripted = [_StreamResp(body, 200)]
                self.assertIsNone(crawl4ai_client.render_url("https://shop.example/", allowed_host="shop.example"))

    def test_render_url_enforces_byte_cap_and_no_retry_on_connect_error_or_401(self):
        oversized = b"x" * (crawl4ai_client.MAX_CRAWL4AI_RESPONSE_BYTES + 10)
        with mock.patch.dict(os.environ, {"CRAWL4AI_URL": "http://crawl4ai:11235"}), \
             mock.patch.object(crawl4ai_client, "_resolve_public", return_value=["93.184.216.34"]), \
             mock.patch.object(crawl4ai_client.httpx, "Client", _Client):
            _Client.scripted = [_StreamResp(oversized, 200)]
            self.assertIsNone(crawl4ai_client.render_url("https://shop.example/", max_attempts=2))
            _Client.calls.clear()
            _Client.scripted = [httpx.ConnectError("refused")]
            self.assertIsNone(crawl4ai_client.render_url("https://shop.example/", max_attempts=3))
            self.assertEqual(len(_Client.calls), 1)
            _Client.calls.clear()
            _Client.scripted = [_StreamResp(b"unauthorized", 401)]
            self.assertIsNone(crawl4ai_client.render_url("https://shop.example/", max_attempts=3))
            self.assertEqual(len(_Client.calls), 1)

    def test_openaeo_script_is_stdlib_only_and_preserves_raw_pricing_problem(self):
        src = (ROOT / "adapters" / "shared" / "openaeo_site_check.py").read_text(encoding="utf-8")
        self.assertNotIn("worker.crawl4ai_client", src)
        self.assertNotIn("_render_for_audit", src)
        self.assertIn("\\u061C", src)
        self.assertIn("\\u00AD", src)

        def fake_fetch(url, ua=None, **kwargs):
            if url.endswith("/pricing"):
                return 200, {}, "<html><body><div id='root'></div></body></html>", url
            if url.endswith("/robots.txt"):
                return 200, {}, "User-agent: *\nAllow: /\n", url
            if url.endswith("/sitemap.xml"):
                return 404, {}, "", url
            if url.endswith("/llms.txt") or url.endswith("/llms-full.txt"):
                return 404, {}, "", url
            return 200, {}, "<html><body><div id='root'></div><script type='module' src='/app.js'></script></body></html>", url

        with mock.patch.object(openaeo_site_check, "fetch", side_effect=fake_fetch):
            report = openaeo_site_check.check_site("shop.example", pricing="/pricing")
        self.assertTrue(any("No prices found in the raw HTML of /pricing" in p for p in report["problems"]))
        self.assertNotIn("rendered_homepage", report)

    def test_subprocess_env_has_no_crawl4ai_secrets_and_parent_render_is_additive(self):
        self.assertNotIn("CRAWL4AI_URL", worker_app._SUBPROCESS_ENV_KEYS)
        self.assertNotIn("CRAWL4AI_API_TOKEN", worker_app._SUBPROCESS_ENV_KEYS)
        report = {
            "domain": "shop.example",
            "homepage": {"status": 200, "final_url": "https://shop.example/", "raw_html_text_chars": 15},
            "pricing_page": {"status": 200, "url": "https://shop.example/pricing", "path": "/pricing", "raw_html_text_chars": 10, "prices_in_raw_html": []},
            "js_shell_suspected": True,
            "problems": ["No prices found in the raw HTML of /pricing."],
            "aeo_surface_score": 72.0,
        }
        calls = []

        def fake_render(url, **kwargs):
            calls.append((url, kwargs))
            if "/pricing" in url:
                return {"html": "<html><body><p>Starter 199 EGP Pro 399 EGP</p></body></html>", "status_code": 200, "final_url": url}
            return {"html": "<html><head><title>Home</title></head><body><h1>Home</h1><p>Full text</p></body></html>", "status_code": 200, "final_url": url}

        out = worker_app._enrich_openaeo_report_with_render(report, "shop.example", "www.shop.example", render_fn=fake_render)
        self.assertEqual(len(calls), 2)
        self.assertEqual(out["problems"], ["No prices found in the raw HTML of /pricing."])
        self.assertEqual(out["aeo_surface_score"], 72.0)
        self.assertEqual(out["rendered_homepage"]["title"], "Home")
        self.assertTrue(out["pricing_page"]["prices_in_rendered_html"])

    def test_parent_render_attaches_no_partial_evidence_when_budget_exhausted(self):
        report = {
            "domain": "shop.example",
            "homepage": {"status": 200, "final_url": "https://shop.example/", "raw_html_text_chars": 15},
            "pricing_page": {"status": 200, "url": "https://shop.example/pricing", "path": "/pricing", "raw_html_text_chars": 10, "prices_in_raw_html": []},
            "js_shell_suspected": True,
            "problems": ["raw problem"],
        }
        fake_now = [100.0]

        def fake_monotonic():
            return fake_now[0]

        def slow_render(url, **kwargs):
            # First render succeeds within budget, leaving < 4s so pricing cannot run.
            fake_now[0] += 23.0
            return {"html": "<html><head><title>Partial</title></head><body><h1>P</h1></body></html>", "status_code": 200, "final_url": url}

        with mock.patch("time.monotonic", side_effect=fake_monotonic):
            out = worker_app._enrich_openaeo_report_with_render(
                report, "shop.example", "shop.example", total_budget_sec=25.0, render_fn=slow_render
            )
        self.assertNotIn("rendered_homepage", out)
        self.assertNotIn("prices_in_rendered_html", out["pricing_page"])
        self.assertEqual(out["problems"], ["raw problem"])

    def test_sync_has_no_enrich_helper_and_returns_rendered_pages_zero(self):
        self.assertFalse(hasattr(worker_app, "_enrich_custom_sync_items"))
        fake_site = {"site_id": "11111111-1111-4111-8111-111111111111", "domain": "shop.example", "platform_adapter": "custom", "credentials": {}, "canonical_host": "shop.example"}
        fake_adapter = mock.Mock()
        fake_adapter.sync.return_value = []
        fake_adapter.external_id_prefix = "custom"
        fake_adapter.allow_delete_on_sync = False
        fake_adapter.sitemap_status = 200
        fake_adapter.resolved_canonical_host.return_value = "shop.example"
        with mock.patch.object(worker_app.store, "load_site", return_value=fake_site), \
             mock.patch.object(worker_app, "get_adapter", return_value=fake_adapter), \
             mock.patch.object(worker_app.store, "count_synced_items", return_value=0), \
             mock.patch.object(worker_app.store, "save_items", return_value={"inserted": 0, "updated": 0, "deleted": 0}), \
             mock.patch.object(worker_app.store, "save_llms_txt", return_value=0):
            res = worker_app.sync(worker_app.SyncRequest(site_id="11111111-1111-4111-8111-111111111111"))
        self.assertEqual(res.get("rendered_pages"), 0)

    def test_render_url_retry_respects_remaining_deadline(self):
        fake_now = [100.0]

        def fake_monotonic():
            return fake_now[0]

        def slow_stream(self, method, url, json=None):
            _Client.calls.append({"method": method, "url": url, "timeout": self.timeout})
            fake_now[0] += 12.0
            return _StreamResp(b"bad gateway", 502)

        orig_stream = _Client.stream
        try:
            _Client.stream = slow_stream
            with mock.patch.dict(os.environ, {"CRAWL4AI_URL": "http://crawl4ai:11235"}), \
                 mock.patch.object(crawl4ai_client, "_resolve_public", return_value=["93.184.216.34"]), \
                 mock.patch.object(crawl4ai_client.httpx, "Client", _Client), \
                 mock.patch("worker.crawl4ai_client.time.monotonic", side_effect=fake_monotonic), \
                 mock.patch("worker.crawl4ai_client.time.sleep"):
                self.assertIsNone(crawl4ai_client.render_url("https://shop.example/", timeout=15.0, max_attempts=2))
            self.assertEqual(len(_Client.calls), 2)
            self.assertLessEqual(_Client.calls[1]["timeout"].read, 3.0)
        finally:
            _Client.stream = orig_stream

    def test_run_aeo_audit_rendered_analysis_and_mock_transport_skips_live_render(self):
        raw_spa = "<html><body><div id='root'></div><script type='module' src='/app.js'></script></body></html>"
        rendered = (
            "<html><head><title>Rendered Shop</title><meta name='description' content='desc'>"
            "<link rel='canonical' href='https://shop.example/'>"
            "<script type='application/ld+json'>{\"@type\":\"Organization\"}</script></head>"
            "<body><h1>Shop</h1><a href='/pricing'>Pricing</a><p>" + ("word " * 300) + "</p></body></html>"
        )

        def fake_get(url, **kwargs):
            if url.endswith("/llms.txt") or url.endswith("/llms-full.txt"):
                return _safe_resp(url, 200, "# llms\n")
            if url.endswith("/pricing"):
                return _safe_resp(url, 200, "<html><body><h1>Pricing</h1><p>199 EGP</p></body></html>")
            return _safe_resp("https://shop.example/", 200, raw_spa)

        with mock.patch.object(audit, "safe_get", side_effect=fake_get):
            result = audit.run_aeo_audit(
                "shop.example",
                sample_pages=1,
                render_fn=lambda url, **kw: {"html": rendered, "final_url": "https://shop.example/"},
            )
        self.assertTrue(result.get("js_shell_suspected"))
        self.assertEqual(result["rendered_analysis"]["schema_types"], ["Organization"])
        self.assertGreater(result["rendered_analysis"]["word_count"], 250)
        self.assertNotIn("word_count_rendered", result["rendered_analysis"])
        sampled = (result.get("sample_pages_meta") or {}).get("pages") or []
        self.assertTrue(any("/pricing" in str(p.get("url") or "") for p in sampled))

        # Static short page without JS shell markers must NOT be falsely marked js_shell_suspected.
        static_short = "<html><body><h1>Coming Soon</h1><p>Short static page.</p></body></html>"
        with mock.patch.object(audit, "safe_get", side_effect=lambda u, **kw: _safe_resp(u, 200, static_short)):
            static_res = audit.run_aeo_audit(
                "shop.example",
                sample_pages=0,
                render_fn=lambda url, **kw: {"html": static_short, "final_url": "https://shop.example/"},
            )
        self.assertFalse(static_res.get("js_shell_suspected"))

        # When transport is supplied without render_fn, live render_url must NOT be called.
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=raw_spa, headers={"content-type": "text/html"}))
        with mock.patch.object(audit, "render_url") as live_render, \
             mock.patch("adapters.shared.extractor_client._resolve_public", return_value=("shop.example", "93.184.216.34", 443)):
            audit.run_aeo_audit("shop.example", transport=transport, sample_pages=0)
        live_render.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
