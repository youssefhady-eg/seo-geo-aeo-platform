"""Phase B #1 — Data Provenance & Quota Layer tests (synthetic fixtures only)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
MIG019 = ROOT / "db" / "migrations" / "019_data_provenance_quota.sql"
COMPOSE = ROOT / "infra" / "docker-compose.yml"

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None  # type: ignore[assignment]
    RealDictCursor = None  # type: ignore[assignment]

from adapters.base import ContentItem
from worker import app as worker_app
from worker import crawl4ai_client, provenance, psi_client, search_connectors, store
from worker.bot import commands, composer, models, repo


def _db_available() -> bool:
    if psycopg2 is None:
        return False
    try:
        conn = psycopg2.connect("")
        conn.close()
        return True
    except Exception:
        return False


class PureUnitTests(unittest.TestCase):
    def test_sanitize_error_detail_redacts_secrets(self):
        raw = (
            "GET https://example.test/api?apikey=SECRET123&key=KEY456 "
            "api_key%3DENCODED789 access_token=ATOK refresh_token:RTOK "
            "client_secret=CSEC x-api-key:XKEY password=PASSVAL secret=SECVAL auth=AUTHVAL "
            '{"access_token": "JSONTOK"} access_token="QUOTEDTOK" '
            "Authorization:%20Bearer%20URLENCJWT Authorization: Bearer MYJWTTOKEN"
        )
        out = provenance.sanitize_error_detail(raw)
        for leak in (
            "SECRET123", "KEY456", "ENCODED789", "ATOK", "RTOK", "CSEC", "XKEY",
            "PASSVAL", "SECVAL", "AUTHVAL", "JSONTOK", "QUOTEDTOK", "URLENCJWT", "MYJWTTOKEN",
        ):
            self.assertNotIn(leak, out, out)
        self.assertIn("[REDACTED]", out)
        self.assertLessEqual(len(out), 300)

    def test_sanitize_target_key_strips_userinfo_and_sensitive_query(self):
        url = "https://user:pass@site-alpha.example/page?apikey=AAA&utm=ok&token=BBB&client_secret=CCC"
        out = provenance.sanitize_target_key(url)
        self.assertNotIn("user:pass", out)
        self.assertNotIn("AAA", out)
        self.assertNotIn("BBB", out)
        self.assertNotIn("CCC", out)
        self.assertIn("utm=ok", out)

    def test_compute_cache_key_scopes_tenant_site_url_strategy_device_locale(self):
        base = provenance.compute_cache_key(
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "psi_lighthouse",
            "https://site-alpha.example/",
            strategy="mobile",
            device="mobile",
            locale="en",
        )
        other_tenant = provenance.compute_cache_key(
            "33333333-3333-4333-8333-333333333333",
            "22222222-2222-4222-8222-222222222222",
            "psi_lighthouse",
            "https://site-alpha.example/",
            strategy="mobile",
            device="mobile",
            locale="en",
        )
        other_device = provenance.compute_cache_key(
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "psi_lighthouse",
            "https://site-alpha.example/",
            strategy="mobile",
            device="desktop",
            locale="en",
        )
        other_locale = provenance.compute_cache_key(
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "psi_lighthouse",
            "https://site-alpha.example/",
            strategy="mobile",
            device="mobile",
            locale="ar",
        )
        self.assertNotEqual(base, other_tenant)
        self.assertNotEqual(base, other_device)
        self.assertNotEqual(base, other_locale)

    def test_psi_excluded_from_telegram_worker_paths_and_subprocess_env(self):
        self.assertNotIn("/provenance/psi", models.ALLOWED_WORKER_PATHS)
        self.assertNotIn("/provenance/site/{site_id}", models.ALLOWED_WORKER_PATHS)
        self.assertNotIn("PAGESPEED_API_KEY", worker_app._SUBPROCESS_ENV_KEYS)

    def test_compose_mount_and_pagespeed_passthrough(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertEqual(text.count("127.0.0.1:5678:5678"), 1)
        self.assertEqual(text.count("N8N_WEBHOOK_URL: ${WEBHOOK_URL}"), 1)
        self.assertEqual(text.count("21_mig_018_bot_state.sql"), 1)
        self.assertEqual(text.count("22_mig_019_data_provenance_quota.sql:ro"), 1)
        self.assertEqual(text.count("N8N_BLOCK_ENV_ACCESS_IN_NODE"), 0)
        self.assertIn("PAGESPEED_API_KEY: ${PAGESPEED_API_KEY:-}", text)

    def test_psi_rejects_mismatched_device_userinfo_and_ports(self):
        tid = str(uuid.uuid4())
        sid = str(uuid.uuid4())
        with mock.patch("worker.psi_client._resolve_public", return_value=["93.184.216.34"]):
            r1 = psi_client.check_psi(
                site_id=sid, tenant_id=tid, domain="site-alpha.example",
                url="https://site-alpha.example/", strategy="mobile", device="desktop",
            )
            self.assertEqual(r1["error"]["code"], 400)
            r2 = psi_client.check_psi(
                site_id=sid, tenant_id=tid, domain="site-alpha.example",
                url="https://u:p@site-alpha.example/", strategy="mobile", device="mobile",
            )
            self.assertEqual(r2["error"]["code"], 400)
            r3 = psi_client.check_psi(
                site_id=sid, tenant_id=tid, domain="site-alpha.example",
                url="https://site-alpha.example:8443/", strategy="mobile", device="mobile",
            )
            self.assertEqual(r3["error"]["code"], 400)
            r4 = psi_client.check_psi(
                site_id=sid, tenant_id=tid, domain="site-alpha.example",
                url="https://other-site.example/", strategy="mobile", device="mobile",
            )
            self.assertEqual(r4["error"]["code"], 400)

    def test_composer_preserves_raw_js_shell_warning_with_proxy_rendered_prices(self):
        ctx = {
            "pricing_items": [],
            "rendered_pricing_items": [
                {
                    "url": "https://site-alpha.example/pricing",
                    "title": "Plans",
                    "prices": ["$49"],
                    "price_snippet": "$49",
                    "source": "crawl4ai_render",
                    "reliability": "proxy",
                }
            ],
            "js_shell_suspected": True,
            "js_shell_reasons": ["raw_html_text_chars=40 < 200"],
            "raw_html_text_chars": 40,
            "provenance": {
                "open_gaps": [{"source_key": "crux_field", "gap_code": "crux_no_data", "severity": "info"}],
                "latest_fetches": {"psi_lighthouse": {"reliability_label": "authoritative"}},
            },
        }
        site = {"domain": "site-alpha.example", "platform_adapter": "custom", "has_site_credentials": False}
        en_html = composer.render_site_fact_card(ctx, ["prices", "telemetry"], lang="en")
        self.assertIn("not readable in raw HTML", en_html)
        self.assertIn("Rendered DOM [proxy]", en_html)
        self.assertIn("$49", en_html)
        self.assertIn("psi_lighthouse=authoritative", en_html)
        self.assertIn("crux_no_data", en_html)
        ar_html = composer.render_site_fact_card(ctx, ["prices"], lang="ar")
        self.assertIn("HTML الخام", ar_html)
        self.assertIn("[proxy]", ar_html)
        summ = composer.site_fact_summary(ctx, ["prices", "telemetry"], lang="en")
        self.assertEqual(summ["provenance"]["open_gaps_count"], 1)
        self.assertTrue(summ["provenance"]["rendered_prices_found"])
        self.assertFalse(summ["prices_found"])

    def test_search_connectors_redacts_bing_apikey_in_error(self):
        fake_key = "SUPERSECRETBINGKEY999"

        def boom(*_a, **_kw):
            raise RuntimeError(f"request failed for url https://ssl.bing.com/GetPageStats?apikey={fake_key}")

        with mock.patch.dict(os.environ, {"BING_WEBMASTER_API_KEY": fake_key}), \
             mock.patch("worker.search_connectors.httpx.get", side_effect=boom), \
             mock.patch("worker.search_connectors._record_connector_outcome"):
            res = search_connectors.sync_bing_metrics(str(uuid.uuid4()), "site-alpha.example", tenant_id=str(uuid.uuid4()))
        self.assertEqual(res["status"], "error")
        self.assertNotIn(fake_key, res.get("detail", ""))
        self.assertIn("[REDACTED]", res.get("detail", ""))

    def test_crawl4ai_render_url_with_status_distinguishes_captcha_blocked_timeout(self):
        real_client_cls = httpx.Client

        def _make_client(status_code=200, body=None):
            def handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(status_code, json=body or {})
            return real_client_cls(transport=httpx.MockTransport(handler))

        with mock.patch("worker.crawl4ai_client._resolve_public", return_value=["93.184.216.34"]), \
             mock.patch("worker.crawl4ai_client.httpx.Client") as mock_client:
            # Challenge/CAPTCHA
            mock_client.return_value = _make_client(200, {"results": [{
                "success": True, "status_code": 200, "url": "https://site-alpha.example/",
                "html": "<html><head><title>Just a moment...</title></head><body>verify</body></html>",
            }]})
            r, m = crawl4ai_client.render_url_with_status("https://site-alpha.example/", allowed_host="site-alpha.example")
            self.assertIsNone(r)
            self.assertEqual(m["status"], "captcha")

            # Blocked HTTP 403
            mock_client.return_value = _make_client(200, {"results": [{
                "success": True, "status_code": 403, "url": "https://site-alpha.example/",
                "html": "<html><body>forbidden</body></html>",
            }]})
            r2, m2 = crawl4ai_client.render_url_with_status("https://site-alpha.example/", allowed_host="site-alpha.example")
            self.assertIsNone(r2)
            self.assertEqual(m2["status"], "blocked")

            # Timeout
            def _timeout_handler(request: httpx.Request) -> httpx.Response:
                raise httpx.ReadTimeout("timed out")
            mock_client.return_value = real_client_cls(transport=httpx.MockTransport(_timeout_handler))
            r3, m3 = crawl4ai_client.render_url_with_status("https://site-alpha.example/", allowed_host="site-alpha.example")
            self.assertIsNone(r3)
            self.assertEqual(m3["status"], "timeout")

    def test_enrich_openaeo_persists_only_when_site_id_known_and_preserves_raw(self):
        report = {
            "domain": "site-alpha.example",
            "aeo_surface_score": 42,
            "problems": ["No visible prices in raw HTML"],
            "js_shell_suspected": True,
            "homepage": {"status": 200, "final_url": "https://site-alpha.example/", "raw_html_text_chars": 40},
            "pricing_page": {"status": 200, "url": "https://site-alpha.example/pricing", "raw_html_text_chars": 40, "prices_in_raw_html": []},
        }

        def fake_render(url, **_kw):
            return {"status_code": 200, "final_url": url, "html": "<html><head><title>Prices</title></head><body>Plan $99</body></html>"}

        with mock.patch("worker.store.save_rendered_fields") as mock_save:
            worker_app._enrich_openaeo_report_with_render(
                dict(report), "site-alpha.example", None, site_id=None, render_fn=fake_render
            )
            mock_save.assert_not_called()

            out = worker_app._enrich_openaeo_report_with_render(
                json.loads(json.dumps(report)), "site-alpha.example", None,
                site_id="22222222-2222-4222-8222-222222222222", render_fn=fake_render,
            )
            self.assertEqual(out["aeo_surface_score"], 42)
            self.assertEqual(out["problems"], ["No visible prices in raw HTML"])
            self.assertEqual(mock_save.call_count, 2)
            for call in mock_save.call_args_list:
                self.assertIsNone(call.kwargs.get("rendered_json_ld"))

    def test_cmd_health_uses_site_tenant_id_not_user_tenant_id(self):
        ctx = mock.Mock()
        ctx.request_id = "req-1"
        ctx.update_id = 1
        ctx.chat_id = 123
        ctx.telegram_user_id = 123
        ctx.conn = None
        ctx.user = {"user_id": str(uuid.uuid4()), "tenant_id": "tenant-admin", "is_platform_admin": True}
        site = {"site_id": str(uuid.uuid4()), "domain": "site-alpha.example", "tenant_id": "tenant-client"}
        with mock.patch("worker.bot.commands._resolve_domain", return_value=(site, None)), \
             mock.patch("worker.bot.commands.correlate.compute_site_health", return_value={"domain": "site-alpha.example", "health": {"unified_score": 80, "unified_grade": "B", "coverage_pct": 100}}), \
             mock.patch("worker.provenance.get_site_provenance_summary", return_value={"open_gaps": []}) as mock_prov, \
             mock.patch("worker.bot.commands._touch"):
            commands._cmd_health(ctx, "site-alpha.example")
        mock_prov.assert_called_once_with(site["site_id"], tenant_id="tenant-client", conn=None)

    def test_psi_busy_does_not_consume_quota_slot(self):
        busy_sem = mock.Mock()
        busy_sem.acquire.return_value = False
        with mock.patch("worker.psi_client._resolve_public", return_value=["93.184.216.34"]), \
             mock.patch("worker.psi_client.provenance.get_cached_fetch", return_value=None), \
             mock.patch("worker.psi_client._get_semaphore", return_value=busy_sem), \
             mock.patch("worker.psi_client.provenance.reserve_quota_slot") as mock_reserve, \
             mock.patch("worker.psi_client.provenance.record_fetch"), \
             mock.patch("worker.psi_client.provenance.upsert_data_gap"):
            res = psi_client.check_psi(
                site_id=str(uuid.uuid4()), tenant_id=str(uuid.uuid4()),
                domain="site-alpha.example", url="https://site-alpha.example/",
                strategy="mobile", device="mobile",
            )
        self.assertEqual(res["error"]["code"], 503)
        self.assertEqual(res["error"]["message"], "psi_busy")
        mock_reserve.assert_not_called()

    def test_ga4_oauth_failure_uses_ga4_oauth_unset_gap_code(self):
        with mock.patch("worker.search_connectors.google_token", return_value=(None, "none", "google_oauth_unset")), \
             mock.patch("worker.search_connectors._record_connector_outcome") as mock_rec:
            res = search_connectors.sync_ga4_metrics(
                str(uuid.uuid4()), "123456", domain="site-alpha.example", tenant_id=str(uuid.uuid4()),
            )
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(mock_rec.call_args.kwargs.get("gap_code"), "ga4_oauth_unset")


@unittest.skipUnless(_db_available(), "Postgres not available")
class DatabaseIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect("")
        self.conn.autocommit = False
        self.tid_a = str(uuid.uuid4())
        self.tid_b = str(uuid.uuid4())
        self.sid_a = str(uuid.uuid4())
        self.sid_b = str(uuid.uuid4())
        self.uid_viewer = str(uuid.uuid4())
        self.uid_admin = str(uuid.uuid4())
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s::uuid, %s), (%s::uuid, %s)",
                        (self.tid_a, "Syn Tenant A", self.tid_b, "Syn Tenant B"))
            cur.execute(
                "INSERT INTO sites (site_id, tenant_id, domain, platform_adapter, telegram_approval_chat_id, is_active) "
                "VALUES (%s::uuid, %s::uuid, %s, 'custom', %s, TRUE), (%s::uuid, %s::uuid, %s, 'custom', %s, TRUE)",
                (
                    self.sid_a, self.tid_a, f"syn-{self.sid_a[:8]}.example", 900001001,
                    self.sid_b, self.tid_b, f"syn-{self.sid_b[:8]}.example", 900001002,
                ),
            )
            cur.execute(
                "INSERT INTO users (user_id, tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin) "
                "VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'viewer', TRUE, FALSE), "
                "(%s::uuid, %s::uuid, %s, %s, %s, 'owner', TRUE, TRUE)",
                (
                    self.uid_viewer, self.tid_a, 900001001, 900001001, f"v-{self.uid_viewer[:6]}@syn.example",
                    self.uid_admin, self.tid_a, 900001002, 900001002, f"a-{self.uid_admin[:6]}@syn.example",
                ),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_chat, can_approve) VALUES (%s::uuid, %s::uuid, TRUE, FALSE)",
                (self.uid_viewer, self.sid_a),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM source_fetches WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
            cur.execute("DELETE FROM source_quotas WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
            cur.execute("DELETE FROM data_gaps WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
            cur.execute("DELETE FROM site_brain_items WHERE site_id IN (%s::uuid, %s::uuid)", (self.sid_a, self.sid_b))
            cur.execute("DELETE FROM user_site_access WHERE user_id IN (%s::uuid, %s::uuid)", (self.uid_viewer, self.uid_admin))
            cur.execute("DELETE FROM users WHERE user_id IN (%s::uuid, %s::uuid)", (self.uid_viewer, self.uid_admin))
            cur.execute("DELETE FROM sites WHERE site_id IN (%s::uuid, %s::uuid)", (self.sid_a, self.sid_b))
            cur.execute("DELETE FROM tenants WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
        self.conn.commit()
        self.conn.close()

    def test_migration_019_privileges_and_check_constraints(self):
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            for tbl in ("data_sources", "source_fetches", "source_quotas", "data_gaps"):
                cur.execute(
                    "SELECT has_table_privilege('seo_worker', %s, 'INSERT') AS w_ins, "
                    "has_table_privilege('seo_app', %s, 'SELECT') AS a_sel, "
                    "has_table_privilege('seo_app', %s, 'INSERT') AS a_ins, "
                    "has_table_privilege('public', %s, 'SELECT') AS p_sel",
                    (tbl, tbl, tbl, tbl),
                )
                row = cur.fetchone()
                self.assertTrue(row["w_ins"], tbl)
                self.assertTrue(row["a_sel"], tbl)
                self.assertFalse(row["a_ins"], tbl)
                self.assertFalse(row["p_sel"], tbl)
            # Non-ok/cached status forces reliability_label='unverified'
            cur.execute("SAVEPOINT sp_chk")
            with self.assertRaises(Exception):
                cur.execute(
                    "INSERT INTO source_fetches (tenant_id, site_id, source_key, status, reliability_label) "
                    "VALUES (%s::uuid, %s::uuid, 'gsc', 'error', 'authoritative')",
                    (self.tid_a, self.sid_a),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_chk")

    def test_cache_hit_bumps_counter_without_duplicate_row_and_payload_cap(self):
        ck = provenance.compute_cache_key(
            self.tid_a, self.sid_a, "psi_lighthouse", f"https://syn-{self.sid_a[:8]}.example/",
            strategy="mobile", device="mobile", locale="en",
        )
        fid = provenance.record_fetch(
            source_key="psi_lighthouse", status="ok", tenant_id=self.tid_a, site_id=self.sid_a,
            target_key=f"https://syn-{self.sid_a[:8]}.example/", cache_key=ck,
            cached_payload={"lighthouseResult": {"categories": {"performance": {"score": 0.9}}}},
            ttl_seconds=3600, conn=self.conn,
        )
        self.assertIsNotNone(fid)
        hit1 = provenance.get_cached_fetch(ck, conn=self.conn)
        hit2 = provenance.get_cached_fetch(ck, conn=self.conn)
        self.assertIsNotNone(hit1)
        self.assertIsNotNone(hit2)
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt, MAX((meta->>'cache_hits')::int) AS hits FROM source_fetches WHERE cache_key = %s", (ck,))
            row = cur.fetchone()
        self.assertEqual(row["cnt"], 1)
        self.assertEqual(row["hits"], 2)

        # Oversized payload (> 256 KB) dropped gracefully
        big_fid = provenance.record_fetch(
            source_key="psi_lighthouse", status="ok", tenant_id=self.tid_a, site_id=self.sid_a,
            cached_payload={"blob": "x" * (provenance.MAX_CACHE_PAYLOAD_BYTES + 1000)},
            ttl_seconds=3600, conn=self.conn,
        )
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT cached_payload, meta FROM source_fetches WHERE fetch_id = %s::uuid", (big_fid,))
            brow = cur.fetchone()
        self.assertIsNone(brow["cached_payload"])
        self.assertEqual(brow["meta"].get("cache_dropped"), "payload_too_large")

    def test_reserve_quota_slot_rolls_back_global_when_site_cap_hit(self):
        # Use a fixed future date window so we never touch today's real global psi_lighthouse row.
        win_dt = dt.datetime(2099, 1, 2, 12, 0, tzinfo=dt.timezone.utc)
        r1 = provenance.reserve_quota_slot(
            "psi_lighthouse", tenant_id=self.tid_a, site_id=self.sid_a,
            global_daily_limit=100, site_daily_limit=1, now=win_dt, conn=self.conn,
        )
        self.assertTrue(r1["allowed"])
        r2 = provenance.reserve_quota_slot(
            "psi_lighthouse", tenant_id=self.tid_a, site_id=self.sid_a,
            global_daily_limit=100, site_daily_limit=1, now=win_dt, conn=self.conn,
        )
        self.assertFalse(r2["allowed"])
        self.assertEqual(r2["reason"], "quota_exceeded")
        self.assertEqual(r2["scope"], "site")
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT used_count FROM source_quotas WHERE scope_type='global' AND source_key='psi_lighthouse' AND window_start=%s",
                (provenance.utc_day_window_start(win_dt),),
            )
            self.assertEqual(int(cur.fetchone()["used_count"]), 1)
        # Clean up 2099 test rows on rollback
        self.conn.rollback()

    def test_status_provenance_gates_global_psi_on_db_admin_flag(self):
        provenance.upsert_data_gap(
            tenant_id=self.tid_b, site_id=self.sid_b, source_key="gsc",
            gap_code="gsc_oauth_unset", message="Tenant B gap", severity="info", conn=self.conn,
        )
        # Even if caller lies is_platform_admin=True, DB says FALSE for viewer.
        fake_admin_dict = {"user_id": self.uid_viewer, "is_platform_admin": True, "role": "viewer"}
        st_viewer = provenance.get_status_provenance_summary(fake_admin_dict, conn=self.conn)
        self.assertEqual(st_viewer["open_gaps_count"], 0)
        self.assertIsNone(st_viewer["psi_global_used"])
        self.assertIsNone(st_viewer["psi_global_limit"])

        st_admin = provenance.get_status_provenance_summary({"user_id": self.uid_admin}, conn=self.conn)
        self.assertGreaterEqual(st_admin["open_gaps_count"], 1)

    def test_save_rendered_fields_is_update_only_and_preserves_raw_columns(self):
        dom = f"syn-{self.sid_a[:8]}.example"
        item = ContentItem(
            external_id="custom:home", asset_type="page", language="en",
            url=f"https://{dom}/", slug="", title="Raw Title",
            meta_title="Raw Meta Title", meta_description="Raw Meta Desc",
            body_text="Raw thin shell body", in_stock=True,
            featured_image_url=None, featured_image_alt=None, json_ld=None,
            paired_language_url=None,
        )
        store.save_items(self.sid_a, "custom:", [item], allow_delete=False, content_source="raw_html")

        # Missing URL returns False (never inserts)
        self.assertFalse(store.save_rendered_fields(
            self.sid_a, f"https://{dom}/does-not-exist", rendered_body_text="Rendered $99",
        ))
        # Existing row updates ONLY rendered_* fields (mixed-case path + fragment + default port)
        pricing_item = ContentItem(
            external_id="custom:pricing", asset_type="page", language="en",
            url=f"https://{dom}:443/Pricing#top", slug="pricing", title="Raw Pricing",
            meta_title="Raw Pricing Meta", meta_description="Raw Pricing Desc",
            body_text="Raw pricing shell", in_stock=True,
            featured_image_url=None, featured_image_alt=None, json_ld=None,
            paired_language_url=None,
        )
        store.save_items(self.sid_a, "custom:", [item, pricing_item], allow_delete=False, content_source="raw_html")
        self.assertTrue(store.save_rendered_fields(
            self.sid_a, f"https://www.{dom}/Pricing", rendered_body_text="Plan Pro $99/mo",
            rendered_title="Rendered Title", rendered_meta_description="Rendered Desc",
            rendered_json_ld=None,
        ))
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT title, meta_description, body_text, rendered_title, rendered_body_text, content_source, rendered_at "
                "FROM site_brain_items WHERE site_id = %s::uuid AND slug = 'pricing'",
                (self.sid_a,),
            )
            row = cur.fetchone()
        self.assertEqual(row["title"], "Raw Pricing")
        self.assertEqual(row["meta_description"], "Raw Pricing Desc")
        self.assertEqual(row["body_text"], "Raw pricing shell")
        self.assertEqual(row["rendered_title"], "Rendered Title")
        self.assertIn("$99", row["rendered_body_text"])
        self.assertEqual(row["content_source"], "raw_and_rendered")
        self.assertIsNotNone(row["rendered_at"])

        # Subsequent raw re-sync preserves rendered_* and keeps raw_and_rendered
        store.save_items(self.sid_a, "custom:", [item, pricing_item], allow_delete=False, content_source="raw_html")
        ctx = repo.get_site_context(self.sid_a, conn=self.conn)
        self.assertEqual(ctx["pricing_items"], [])
        self.assertEqual(len(ctx["rendered_pricing_items"]), 1)
        self.assertEqual(ctx["rendered_pricing_items"][0]["reliability"], "proxy")

    def test_record_quota_outcome_sets_backoff_on_blocked_and_captcha(self):
        win_dt = dt.datetime(2099, 2, 3, 12, 0, tzinfo=dt.timezone.utc)
        provenance.record_quota_outcome(
            "crawl4ai_render", status="blocked", tenant_id=self.tid_a, site_id=self.sid_a, now=win_dt, conn=self.conn,
        )
        provenance.record_quota_outcome(
            "crawl4ai_render", status="captcha", tenant_id=self.tid_a, site_id=self.sid_a, now=win_dt, conn=self.conn,
        )
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT blocked_count, consecutive_failures, backoff_until FROM source_quotas "
                "WHERE scope_type='site' AND site_id=%s::uuid AND source_key='crawl4ai_render' AND window_start=%s",
                (self.sid_a, provenance.utc_day_window_start(win_dt)),
            )
            row = cur.fetchone()
        self.assertEqual(row["blocked_count"], 2)
        self.assertEqual(row["consecutive_failures"], 2)
        self.assertIsNotNone(row["backoff_until"])
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main(verbosity=2)
