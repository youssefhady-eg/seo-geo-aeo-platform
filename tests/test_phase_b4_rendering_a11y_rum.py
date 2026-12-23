"""Phase B #4 stdlib unit & transactional DB tests: JS rendering scale, axe-core a11y, Clarity & RUM."""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from worker import crawl4ai_client, provenance  # noqa: E402
from worker.bot import composer, models as bot_models  # noqa: E402
from worker.rendering import (  # noqa: E402
    RenderingQuotaError,
    accessibility,
    queue as render_queue,
    runner as render_runner,
)
from worker.telemetry import clarity, rum  # noqa: E402


def _has_pg() -> bool:
    return bool(os.environ.get("PGHOST") or os.environ.get("PGDATABASE"))


def _connect():
    import psycopg2

    conn = psycopg2.connect("")
    conn.autocommit = False
    return conn


class PhaseB4PureUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        rum.reset_rate_limiters()

    def test_discover_internal_links_filters_and_strips_query(self) -> None:
        html = """
        <html><body>
          <a href="/pricing?utm_source=x#top">Pricing</a>
          <a href="https://shop.example.test/docs/intro?ref=1">Docs</a>
          <a href="https://evil.example.org/steal">External</a>
          <a href="/logo.png">Logo</a>
          <a href="/wp-admin/edit.php">Admin</a>
          <a href="/login">Login</a>
          <a href="/account/settings">Account</a>
          <a href="mailto:test@example.test">Mail</a>
          <a href="javascript:void(0)">JS</a>
          <a href="#section">Anchor</a>
          <a href="/features/">Features</a>
        </body></html>
        """
        links = render_runner.discover_internal_links(
            html, "https://example.test/", canonical_host="example.test", max_links=50
        )
        self.assertEqual(
            links,
            [
                "https://example.test/pricing",
                "https://example.test/features",
            ],
        )

    def test_extract_rendered_metadata_and_json_ld(self) -> None:
        html = (
            '<html><head><title>Synthetic Page</title>'
            '<meta name="description" content="Short desc">'
            '<script type="application/ld+json">{"@type":"WebPage","name":"Synthetic"}</script>'
            '</head><body><script>var x=1;</script><p>Visible rendered copy</p></body></html>'
        )
        meta = render_runner.extract_rendered_metadata(html)
        self.assertEqual(meta["title"], "Synthetic Page")
        self.assertEqual(meta["meta_description"], "Short desc")
        self.assertEqual(meta["json_ld"]["@type"], "WebPage")
        self.assertIn("Visible rendered copy", meta["body_text"])
        self.assertNotIn("var x=1", meta["body_text"])

    def test_crawl4ai_scroll_lazy_js_caps_and_ssrf_preserved(self) -> None:
        # SSRF still blocked immediately
        res, meta = crawl4ai_client.render_url_with_status("http://127.0.0.1/secret", scroll_lazy=True)
        self.assertIsNone(res)
        self.assertEqual(meta["status"], "blocked")
        self.assertEqual(meta["error_code"], "ssrf_blocked")

        # js_code > 1MB rejected before any network call
        big_js = "a" * (crawl4ai_client.MAX_JS_CODE_BYTES + 10)
        with mock.patch.object(crawl4ai_client, "_resolve_public", return_value=None):
            res2, meta2 = crawl4ai_client.render_url_with_status("https://example.test/", js_code=big_js)
        self.assertIsNone(res2)
        self.assertEqual(meta2["error_code"], "js_code_too_large")

        # Oversized js_execution_result (> 512KB) nulled with error_code
        oversized_result = {"blob": "x" * (crawl4ai_client.MAX_JS_RESULT_BYTES + 100)}
        fake_resp = mock.MagicMock()
        fake_resp.status_code = 200
        fake_resp.iter_bytes.return_value = [
            json.dumps({
                "results": [{
                    "url": "https://example.test/",
                    "status_code": 200,
                    "success": True,
                    "html": "<html><title>OK</title><body>Hello</body></html>",
                    "js_execution_result": oversized_result,
                }]
            }).encode("utf-8")
        ]
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_resp
        fake_cm.__exit__.return_value = False
        fake_client = mock.MagicMock()
        fake_client.stream.return_value = fake_cm
        fake_client_cm = mock.MagicMock()
        fake_client_cm.__enter__.return_value = fake_client
        fake_client_cm.__exit__.return_value = False

        with mock.patch.object(crawl4ai_client, "_resolve_public", return_value=None), \
             mock.patch.object(crawl4ai_client.httpx, "Client", return_value=fake_client_cm):
            rendered, meta3 = crawl4ai_client.render_url_with_status(
                "https://example.test/", scroll_lazy=True, js_code="return {ok:1};"
            )
        self.assertIsNotNone(rendered)
        self.assertIsNone(rendered["js_execution_result"])
        self.assertEqual(meta3["status"], "ok")
        self.assertEqual(meta3["error_code"], "js_result_too_large")
        sent_payload = fake_client.stream.call_args.kwargs["json"]
        js_sent = sent_payload["crawler_config"]["params"]["js_code"]
        self.assertIsInstance(js_sent, list)
        self.assertEqual(len(js_sent), 2)

    def test_vendored_axe_sha256_and_payload_parsing(self) -> None:
        js_src, ver = accessibility.load_vendored_axe()
        self.assertEqual(ver, "4.10.2")
        self.assertGreater(len(js_src), 100_000)

        payload = {
            "results": [{
                "axe_version": "4.10.2",
                "violations": [
                    {"id": "color-contrast", "impact": "serious", "help": "Contrast", "helpUrl": "https://deque.example/1", "tags": ["wcag2aa"], "nodes": [{"target": [".btn"], "failureSummary": "low"}]},
                    {"id": "image-alt", "impact": "critical", "help": "Alt text", "helpUrl": "https://deque.example/2", "tags": ["wcag2a"], "nodes": [{"target": ["img"], "failureSummary": "missing"}]},
                    {"id": "region", "impact": "moderate", "help": "Region", "helpUrl": "", "tags": ["best-practice"], "nodes": []},
                    {"id": "meta-name", "impact": "minor", "help": "Minor", "helpUrl": "", "tags": [], "nodes": []},
                ],
                "incomplete_count": 3,
            }]
        }
        parsed = accessibility.parse_axe_payload(payload)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["counts"], {"critical": 1, "serious": 1, "moderate": 1, "minor": 1, "incomplete": 3})
        sevs = {v["id"]: v["severity"] for v in parsed["violations"]}
        self.assertEqual(sevs, {"image-alt": "P0", "color-contrast": "P1", "region": "P2", "meta-name": "info"})

        # Fallback HTML script tag extraction
        fallback_html = '<html><body><script type="application/json" id="__br_axe_result">{"axe_version":"4.10.2","violations":[],"incomplete_count":1}</script></body></html>'
        parsed_fb = accessibility.parse_axe_payload(None, fallback_html=fallback_html)
        self.assertTrue(parsed_fb["ok"])
        self.assertEqual(parsed_fb["counts"]["incomplete"], 1)

        # Runtime error payload & malformed field types never crash
        parsed_err = accessibility.parse_axe_payload({"error": "boom"})
        self.assertFalse(parsed_err["ok"])
        self.assertEqual(parsed_err["error_code"], "axe_runtime_error")
        parsed_mal = accessibility.parse_axe_payload(
            {"incomplete_count": "bad", "violations": {"nope": 1}, "testEngine": "invalid"}
        )
        self.assertTrue(parsed_mal["ok"])
        self.assertEqual(parsed_mal["counts"]["incomplete"], 0)
        self.assertEqual(parsed_mal["violations"], [])

    def test_clarity_validation_snippet_and_detection_boundaries(self) -> None:
        self.assertEqual(clarity.validate_clarity_project_id("abc123XYZ"), "abc123XYZ")
        self.assertIsNone(clarity.validate_clarity_project_id(None))
        with self.assertRaises(ValueError):
            clarity.validate_clarity_project_id("bad-id!")
        with self.assertRaises(ValueError):
            clarity.validate_clarity_project_id("ab12")

        snip_consent = clarity.generate_clarity_snippet("abc123XYZ", consent_required=True)
        self.assertIn("window.clarity('consent',false)", snip_consent)
        self.assertIn("abc123XYZ", snip_consent)

        snip_open = clarity.generate_clarity_snippet("abc123XYZ", consent_required=False)
        self.assertNotIn("consent',false", snip_open)

        # Exact delimiter boundary check: abc123 must NOT match abc1234
        self.assertTrue(clarity.detect_clarity_in_html('<script src="https://www.clarity.ms/tag/abc123"></script>', "abc123"))
        self.assertFalse(clarity.detect_clarity_in_html('<script src="https://www.clarity.ms/tag/abc1234"></script>', "abc123"))
        self.assertTrue(clarity.detect_clarity_in_html('("clarity", "script", "abc123")', "abc123"))
        self.assertFalse(clarity.detect_clarity_in_html('("clarity", "script", "abc1234")', "abc123"))
        # Commented-out snippet must not false-positive
        self.assertFalse(clarity.detect_clarity_in_html('<!-- clarity.ms/tag/abc123 -->', "abc123"))

    def test_rum_security_origin_null_cf_headers_dnt_bot_and_ratings(self) -> None:
        # Explicit Origin: null MUST reject even with a valid Referer
        self.assertIsNone(
            rum.validate_origin(
                "null",
                "https://example.test/page",
                canonical_host="example.test",
                allowed_origins=[],
            )
        )
        # Missing Origin falls back to valid Referer
        self.assertEqual(
            rum.validate_origin(
                None,
                "https://example.test/page?q=secret",
                canonical_host="example.test",
                allowed_origins=[],
            ),
            "https://example.test",
        )
        # Wildcard / null / paths rejected in allowed_origins
        for bad in (["*"], ["null"], ["https://example.test/path"], ["https://*.example.test"]):
            with self.assertRaises(ValueError):
                rum.validate_allowed_origins(bad)
        self.assertEqual(
            rum.validate_allowed_origins(["https://app.example.test", "docs.example.test"]),
            ["https://app.example.test", "docs.example.test"],
        )

        # CF-Connecting-IP and CF-IPCountry ignored when RUM_TRUST_CF_HEADERS=false (default)
        with mock.patch.dict(os.environ, {"RUM_TRUST_CF_HEADERS": "false"}, clear=False):
            ip, country = rum.extract_client_ip(
                "172.18.0.5",
                {
                    "CF-Connecting-IP": "93.184.216.34",
                    "CF-IPCountry": "EG",
                    "X-Forwarded-For": "1.1.1.1, 10.0.0.1",
                },
            )
            self.assertEqual(ip, "1.1.1.1")
            self.assertEqual(country, "ZZZ")

        # Trusted when RUM_TRUST_CF_HEADERS=true AND peer is private/loopback proxy
        with mock.patch.dict(os.environ, {"RUM_TRUST_CF_HEADERS": "true"}, clear=False):
            ip2, country2 = rum.extract_client_ip(
                "172.18.0.5",
                {"CF-Connecting-IP": "93.184.216.34", "CF-IPCountry": "EG"},
            )
            self.assertEqual(ip2, "93.184.216.34")
            self.assertEqual(country2, "EGY")
            # Untrusted public peer ignores CF headers even when flag is true
            ip3, country3 = rum.extract_client_ip(
                "93.184.216.34",
                {"CF-Connecting-IP": "8.8.8.8", "CF-IPCountry": "US"},
            )
            self.assertEqual(ip3, "93.184.216.34")
            self.assertEqual(country3, "ZZZ")

        # > 4KB body returns 413 without DB call
        st, _h, body = rum.ingest_rum_beacon(b"x" * 4097, headers={}, client_ip="127.0.0.1")
        self.assertEqual(st, 413)
        self.assertIsNotNone(body)

        # DNT / GPC silently drop with 204
        st_dnt, _h, b_dnt = rum.ingest_rum_beacon(b"{}", headers={"DNT": "1"}, client_ip="127.0.0.1")
        st_gpc, _h, b_gpc = rum.ingest_rum_beacon(b"{}", headers={"Sec-GPC": "1"}, client_ip="127.0.0.1")
        self.assertEqual((st_dnt, b_dnt), (204, None))
        self.assertEqual((st_gpc, b_gpc), (204, None))

        # Bot UA silently drops with 204
        st_bot, _h, b_bot = rum.ingest_rum_beacon(
            b"{}", headers={"User-Agent": "HeadlessChrome/131.0"}, client_ip="127.0.0.1"
        )
        self.assertEqual((st_bot, b_bot), (204, None))

        # IP rate limit triggers 429 BEFORE any DB connection
        with mock.patch.dict(os.environ, {"RUM_IP_RATE_LIMIT_PER_MIN": "5"}, clear=False):
            for _ in range(5):
                s_i, _, _ = rum.ingest_rum_beacon(b"not-json", headers={}, client_ip="198.51.100.7")
                self.assertEqual(s_i, 422)
            s_rl, h_rl, _ = rum.ingest_rum_beacon(b"not-json", headers={}, client_ip="198.51.100.7")
            self.assertEqual(s_rl, 429)
            self.assertEqual(h_rl.get("Retry-After"), "60")

        # Server-side CWV rating thresholds + NUL/control stripping + userinfo Origin rejection
        self.assertEqual(rum.compute_metric_rating("LCP", 2500), "good")
        self.assertEqual(rum.compute_metric_rating("LCP", 3000), "needs-improvement")
        self.assertEqual(rum.compute_metric_rating("LCP", 4500), "poor")
        self.assertEqual(rum.compute_metric_rating("CLS", 0.08), "good")
        self.assertEqual(rum.compute_metric_rating("CLS", 0.15), "needs-improvement")
        self.assertEqual(rum.compute_metric_rating("CLS", 0.30), "poor")
        self.assertEqual(rum.sanitize_page_path("https://example.test/shop/item?email=a@b.c#frag"), "/shop/item")
        self.assertEqual(rum.sanitize_page_path("/a\x00b\n\tc"), "/abc")
        self.assertIsNone(
            rum.validate_origin("https://evil.org@example.test", None, canonical_host="example.test", allowed_origins=[])
        )

    def test_allowed_worker_paths_excludes_b4_and_health_formatter_lines(self) -> None:
        for p in bot_models.ALLOWED_WORKER_PATHS:
            for prefix in ("/rendering/", "/accessibility/", "/telemetry/", "/rum/"):
                self.assertFalse(p.startswith(prefix), f"B4 path leaked into ALLOWED_WORKER_PATHS: {p}")

        health_payload = {
            "domain": "example.test",
            "health": {"unified_score": 80, "unified_grade": "B", "coverage_pct": 75, "subscores": {}},
            "telemetry_summary": {
                "rum": {"total_events": 25, "lcp_p75": 2100.0, "inp_p75": 120.0, "cls_p75": 0.05},
                "accessibility": {"ok_audits": 2, "critical_total": 1, "serious_total": 3},
            },
        }
        en_html = composer.format_health_report(health_payload, lang="en")
        self.assertIn("RUM [authoritative, first-party]", en_html)
        self.assertIn("Accessibility [proxy, partial axe-core]", en_html)
        ar_html = composer.format_health_report(health_payload, lang="ar")
        self.assertIn("RUM [authoritative", ar_html)
        self.assertIn("إتاحة الوصول [proxy", ar_html)

    def test_fastapi_routes_no_duplicates_auth_and_rum_collect(self) -> None:
        from fastapi.testclient import TestClient

        from worker import app as worker_app

        seen: set[tuple[str, str]] = set()
        dups: list[tuple[str, str]] = []
        for route in worker_app.app.routes:
            methods = getattr(route, "methods", None) or set()
            path = getattr(route, "path", "")
            for method in methods:
                if method in ("HEAD", "OPTIONS") and path != "/rum/collect":
                    continue
                key = (method, path)
                if key in seen:
                    dups.append(key)
                seen.add(key)
        self.assertEqual(dups, [], f"Duplicate FastAPI routes found: {dups}")

        client = TestClient(worker_app.app)
        h = client.get("/health")
        self.assertEqual(h.status_code, 200)
        h_body = h.json()
        for forbidden_key in ("rum", "accessibility", "telemetry"):
            self.assertNotIn(forbidden_key, h_body)

        sample_sid = str(uuid.uuid4())
        for path in (
            f"/rendering/site/{sample_sid}/summary",
            f"/accessibility/site/{sample_sid}/summary",
            f"/telemetry/site/{sample_sid}/config",
            f"/rum/site/{sample_sid}/summary",
        ):
            r = client.get(path)
            self.assertEqual(r.status_code, 401, f"Expected 401 for unauthenticated {path}, got {r.status_code}")

        r_big = client.post("/rum/collect", content=b"x" * 4097)
        self.assertEqual(r_big.status_code, 413)

        r_dnt = client.post("/rum/collect", content=b"{}", headers={"DNT": "1"})
        self.assertEqual(r_dnt.status_code, 204)


@unittest.skipUnless(_has_pg(), "Postgres env not configured")
class PhaseB4DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        rum.reset_rate_limiters()
        self.conn = _connect()
        self.tenant_id = str(uuid.uuid4())
        self.site_id = str(uuid.uuid4())
        self.domain = f"b4-{uuid.uuid4().hex[:8]}.example.test"
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s::uuid, %s)",
                (self.tenant_id, f"b4-tenant-{uuid.uuid4().hex[:6]}"),
            )
            cur.execute(
                """
                INSERT INTO sites (site_id, tenant_id, domain, canonical_host, platform_adapter, telegram_approval_chat_id, is_active)
                VALUES (%s::uuid, %s::uuid, %s, %s, 'custom', 0, TRUE)
                """,
                (self.site_id, self.tenant_id, self.domain, self.domain),
            )
        self.site = {"site_id": self.site_id, "tenant_id": self.tenant_id, "domain": self.domain}

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def test_migration_022_privileges_and_check_constraints(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT name FROM schema_migration_markers WHERE name = '022_rum_metrics'")
            self.assertEqual(cur.fetchone()[0], "022_rum_metrics")
            cur.execute(
                """
                SELECT source_key FROM data_sources
                 WHERE source_key IN ('crawl4ai_render', 'axe_accessibility', 'clarity', 'first_party_rum')
                   AND is_active = TRUE
                """
            )
            self.assertEqual(len(cur.fetchall()), 4)
            # seo_app is SELECT-only
            cur.execute(
                """
                SELECT table_name, privilege_type FROM information_schema.table_privileges
                 WHERE grantee = 'seo_app'
                   AND table_name IN ('render_queue','accessibility_audits','site_telemetry_config','rum_web_vitals_events')
                   AND privilege_type IN ('INSERT','UPDATE','DELETE')
                """
            )
            self.assertEqual(cur.fetchall(), [])
            # Cross-column CHECK on accessibility_audits
            cur.execute("SAVEPOINT sp_chk_a11y")
            with self.assertRaises(Exception):
                cur.execute(
                    """
                    INSERT INTO accessibility_audits (
                        tenant_id, site_id, url, url_hash, status, reliability_label
                    ) VALUES (%s::uuid, %s::uuid, %s, %s, 'blocked', 'proxy')
                    """,
                    (self.tenant_id, self.site_id, f"https://{self.domain}/", "a" * 64),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_chk_a11y")
            # metric_value CHECK on rum_web_vitals_events
            cur.execute("SAVEPOINT sp_chk_rum")
            with self.assertRaises(Exception):
                cur.execute(
                    """
                    INSERT INTO rum_web_vitals_events (
                        tenant_id, site_id, page_path, metric_name, metric_value, rating
                    ) VALUES (%s::uuid, %s::uuid, '/', 'LCP', -1, 'good')
                    """,
                    (self.tenant_id, self.site_id),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_chk_rum")

    def test_render_queue_preserves_raw_site_brain_and_discovers_links(self) -> None:
        raw_url = f"https://{self.domain}/"
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO site_brain_items (site_id, asset_type, url, slug, title, meta_description, body_text)
                VALUES (%s::uuid, 'page', %s, 'home', 'RAW TITLE', 'RAW DESC', 'short raw')
                """,
                (self.site_id, raw_url),
            )
        seeded = render_queue.seed_render_queue(self.site_id, self.site, sources=["sync_thin"], conn=self.conn)
        self.assertEqual(seeded["enqueued_thin"], 1)

        def fake_render(url: str, **_kwargs):
            return (
                {
                    "url": url,
                    "final_url": url,
                    "status_code": 200,
                    "html": (
                        f'<html><head><title>RENDERED TITLE</title>'
                        f'<meta name="description" content="RENDERED DESC"></head>'
                        f'<body><p>Rendered rich content here</p>'
                        f'<a href="/spa-route?x=1">SPA</a></body></html>'
                    ),
                    "text": "Rendered rich content here",
                },
                {"status": "ok", "http_status": 200, "error_code": None, "latency_ms": 50},
            )

        out = render_runner.run_render_batch(self.site_id, self.site, limit=5, render_fn=fake_render, conn=self.conn)
        self.assertEqual(out["rendered_ok"], 1)
        self.assertEqual(out["updated_site_brain"], 1)
        self.assertEqual(out["discovered_links"], 1)

        # Raw columns MUST remain untouched!
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT title, meta_description, body_text, rendered_title, rendered_meta_description, rendered_body_text
                  FROM site_brain_items
                 WHERE site_id = %s::uuid AND url = %s
                """,
                (self.site_id, raw_url),
            )
            row = cur.fetchone()
            self.assertEqual(row[0], "RAW TITLE")
            self.assertEqual(row[1], "RAW DESC")
            self.assertEqual(row[2], "short raw")
            self.assertEqual(row[3], "RENDERED TITLE")
            self.assertEqual(row[4], "RENDERED DESC")
            self.assertIn("Rendered rich content", row[5])

        # Requeue unfetched does not burn attempts
        leased = render_queue.lease_render_batch(self.site_id, self.tenant_id, limit=5, conn=self.conn)
        self.assertEqual(len(leased), 1)
        self.assertEqual(leased[0]["attempts"], 1)
        render_queue.requeue_unfetched_renders([leased[0]["render_id"]], tenant_id=self.tenant_id, conn=self.conn)
        with self.conn.cursor() as cur:
            cur.execute("SELECT status, attempts FROM render_queue WHERE render_id = %s::uuid", (leased[0]["render_id"],))
            st, att = cur.fetchone()
            self.assertEqual((st, att), ("queued", 0))

    def test_rum_ingest_preflight_p75_and_prune_savepoints(self) -> None:
        cfg = rum.upsert_site_telemetry_config(
            self.site_id,
            self.tenant_id,
            clarity_enabled=True,
            clarity_project_id="proj12345",
            rum_enabled=True,
            rum_allowed_origins=[f"https://app.{self.domain}"],
            conn=self.conn,
        )
        key = cfg["rum_write_key"]
        self.assertIsNotNone(key)

        # Preflight OPTIONS
        st_opt, h_opt = rum.check_preflight_origin(f"https://app.{self.domain}", conn=self.conn)
        self.assertEqual(st_opt, 204)
        self.assertEqual(h_opt["Access-Control-Allow-Origin"], f"https://app.{self.domain}")
        self.assertEqual(rum.check_preflight_origin("null", conn=self.conn)[0], 403)
        self.assertEqual(rum.check_preflight_origin("https://other.example.org", conn=self.conn)[0], 403)

        # Explicit Origin: null with valid Referer MUST return 403
        body = json.dumps({"site_key": key, "metric": "LCP", "value": 2000, "path": "/a?secret=1"}).encode()
        st_null, _, _ = rum.ingest_rum_beacon(
            body,
            headers={"Origin": "null", "Referer": f"https://{self.domain}/a"},
            client_ip="127.0.0.1",
            conn=self.conn,
        )
        self.assertEqual(st_null, 403)

        # Ingest 20 LCP samples (100..2000) -> sufficient & exact p75 = 1525.0
        with mock.patch.dict(os.environ, {"RUM_IP_RATE_LIMIT_PER_MIN": "100"}, clear=False):
            for i in range(1, 21):
                b = json.dumps({
                    "site_key": key,
                    "metric": "LCP",
                    "value": i * 100.0,
                    "path": "/pricing?token=leak",
                    "device": "mobile",
                }).encode()
                st, hdrs, err = rum.ingest_rum_beacon(
                    b,
                    headers={"Origin": f"https://{self.domain}"},
                    client_ip="127.0.0.1",
                    conn=self.conn,
                )
                self.assertEqual((st, err), (204, None))
                self.assertEqual(hdrs["Access-Control-Allow-Origin"], f"https://{self.domain}")

        summary = rum.get_rum_summary(self.site_id, self.tenant_id, days=28, device_class="mobile", conn=self.conn)
        self.assertEqual(summary["source_key"], "first_party_rum")
        self.assertEqual(summary["reliability"], "authoritative")
        self.assertEqual(summary["metrics"]["LCP"]["count"], 20)
        self.assertEqual(summary["metrics"]["LCP"]["sample_status"], "sufficient")
        self.assertAlmostEqual(summary["metrics"]["LCP"]["p75"], 1525.0, places=1)
        self.assertEqual(summary["slowest_lcp_paths"][0]["page_path"], "/pricing")

        # Verify prune_expired_records includes all 4 B4 keys cleanly
        pruned = provenance.prune_expired_records(batch_limit=10, conn=self.conn)
        for k in ("render_leases_recovered", "render_queue_deleted", "accessibility_audits_deleted", "rum_events_deleted"):
            self.assertIn(k, pruned)

        # Verify data_gaps wiring on Clarity check, get_site_telemetry_config, and get_render_summary
        self.assertEqual(clarity.record_clarity_check(self.site_id, self.tenant_id, installed=False, conn=self.conn), "missing_on_site")
        cfg_with_gap = rum.get_site_telemetry_config(self.site_id, self.tenant_id, conn=self.conn)
        self.assertTrue(any(g["gap_code"] == "clarity_snippet_missing" for g in cfg_with_gap["open_gaps"]))
        self.assertEqual(clarity.record_clarity_check(self.site_id, self.tenant_id, installed=True, conn=self.conn), "verified")
        cfg_resolved = rum.get_site_telemetry_config(self.site_id, self.tenant_id, conn=self.conn)
        self.assertFalse(any(g["gap_code"] == "clarity_snippet_missing" for g in cfg_resolved["open_gaps"]))

        # Blocked render opens crawl4ai_blocked gap without crashing & get_render_summary reads it
        def fake_blocked(url: str, **_kwargs):
            return None, {"status": "blocked", "http_status": 403, "error_code": "http_403", "latency_ms": 20}
        with mock.patch.object(render_queue, "_resolve_public", return_value=None):
            render_queue.seed_render_queue(self.site_id, self.site, sources=["manual"], extra_urls=[f"https://{self.domain}/blocked-page"], conn=self.conn)
            b_out = render_runner.run_render_batch(self.site_id, self.site, limit=2, render_fn=fake_blocked, conn=self.conn)
        self.assertEqual(b_out["blocked"], 1)
        r_sum = render_queue.get_render_summary(self.site_id, self.tenant_id, conn=self.conn)
        self.assertTrue(any(g["gap_code"] == "crawl4ai_blocked" for g in r_sum["open_gaps"]))

        # Verify NUL-byte path beacon succeeds safely (stripped) and low_sample status on <20 samples
        with mock.patch.dict(os.environ, {"RUM_IP_RATE_LIMIT_PER_MIN": "100"}, clear=False):
            b_nul = json.dumps({"site_key": key, "metric": "INP", "value": 150.0, "path": "/x\x00y", "device": "desktop"}).encode()
            st_n, _, err_n = rum.ingest_rum_beacon(b_nul, headers={"Origin": f"https://{self.domain}"}, client_ip="127.0.0.1", conn=self.conn)
            self.assertEqual((st_n, err_n), (204, None))
        d_sum = rum.get_rum_summary(self.site_id, self.tenant_id, days=28, device_class="desktop", conn=self.conn)
        self.assertEqual(d_sum["metrics"]["INP"]["sample_status"], "low_sample")
        self.assertEqual(d_sum["metrics"]["INP"]["count"], 1)

    def test_accessibility_audit_persists_proxy_and_blocks_ssrf(self) -> None:
        with self.assertRaises(ValueError):
            accessibility.run_accessibility_audit(
                self.site_id, self.site, f"https://evil.example.org/", conn=self.conn
            )

        def fake_axe_render(url: str, **_kwargs):
            return (
                {
                    "url": url,
                    "final_url": url,
                    "status_code": 200,
                    "html": "<html><body>OK</body></html>",
                    "js_execution_result": {
                        "axe_version": "4.10.2",
                        "violations": [{"id": "html-has-lang", "impact": "serious", "help": "lang", "tags": ["wcag2a"], "nodes": []}],
                        "incomplete_count": 0,
                    },
                },
                {"status": "ok", "http_status": 200, "error_code": None, "latency_ms": 80},
            )

        with mock.patch.object(accessibility, "_resolve_public", return_value=None):
            res = accessibility.run_accessibility_audit(
                self.site_id, self.site, f"https://{self.domain}/", render_fn=fake_axe_render, conn=self.conn
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["reliability"], "proxy")
        self.assertEqual(res["counts"]["serious"], 1)
        self.assertIn("AUTOMATED CHECK ONLY", res["caveat"])

        summary = accessibility.get_accessibility_summary(self.site_id, self.tenant_id, conn=self.conn)
        self.assertEqual(summary["ok_audits"], 1)
        self.assertEqual(summary["serious_total"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
