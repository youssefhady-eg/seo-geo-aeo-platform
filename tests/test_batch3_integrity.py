"""Batch 3 regression tests: telemetry grain, connectors, token accounting, Q&A & audit guard SQL.

Run inside the worker container:  python tests/test_batch3_integrity.py
"""
from __future__ import annotations

import datetime as dt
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

from worker import llm_orchestrator, search_connectors, store
from worker.urls import canonical_url

WF03 = ROOT / "n8n-workflows" / "03_weekly_audit_cwv_geo_aeo.json"
WF05 = ROOT / "n8n-workflows" / "05_monthly_client_report.json"
WF06 = ROOT / "n8n-workflows" / "06_high_volume_blog_pipeline.json"
WF08 = ROOT / "n8n-workflows" / "08_onpage_pdp_meta_refresh.json"
WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
UID = "e88611fd-e48f-4017-87c5-585e2f3f0428"
VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=None, response=None)

    def json(self):
        return self._json


def _node(path: Path, name: str) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    return next(n for n in d["nodes"] if n["name"] == name)


class GSCConnectorTests(unittest.TestCase):
    def test_daily_rows_and_pagination(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            if "oauth2.googleapis.com/token" in url:
                return _FakeResp(200, {"access_token": "tok"})
            calls.append(json)
            assert "searchAnalytics" in url
            if json["startRow"] == 0:
                return _FakeResp(200, {"rows": [
                    {"keys": ["2026-12-10", "https://www.shop.example/pricing"], "clicks": 3, "impressions": 30, "ctr": 0.1, "position": 4.5},
                    {"keys": ["2026-12-11", "https://www.shop.example/pricing"], "clicks": 5, "impressions": 50, "ctr": 0.1, "position": 3.2},
                ]})
            return _FakeResp(200, {"rows": []})

        captured = {}
        with mock.patch.object(search_connectors.httpx, "post", side_effect=fake_post), \
                mock.patch.object(search_connectors, "_upsert_metrics",
                                  side_effect=lambda site_id, source, rows: (captured.update(rows=rows) or len(rows))), \
                mock.patch.dict("os.environ", {"ALLOW_GLOBAL_GOOGLE_FALLBACK": "false"}):
            res = search_connectors.sync_gsc_metrics(
                "site-1", "sc-domain:shop.example", days=28,
                credentials={"google_client_id": "cid", "google_client_secret": "cs", "google_refresh_token": "rt"},
                domain="shop.example", canonical_host="www.shop.example",
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows_synced"], 2)
        self.assertEqual(calls[0]["dimensions"], ["date", "page"])
        self.assertEqual(calls[0]["startRow"], 0)
        dates = sorted({r["metric_date"].isoformat() for r in captured["rows"]})
        self.assertEqual(dates, ["2026-12-10", "2026-12-11"])
        self.assertTrue(all(r["grain"] == "daily" for r in captured["rows"]))
        self.assertTrue(all(r["url"].startswith("https://www.shop.example/") for r in captured["rows"]))

    def test_startrow_pagination_loop(self):
        """When a page is exactly full, the next request must advance startRow."""
        rows_full = [{"keys": ["2026-12-10", f"https://shop.example/p{i}"], "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 5}
                     for i in range(search_connectors.GSC_ROW_LIMIT)]
        seen_start_rows = []

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            if "token" in url:
                return _FakeResp(200, {"access_token": "tok"})
            seen_start_rows.append(json["startRow"])
            if json["startRow"] == 0:
                return _FakeResp(200, {"rows": rows_full})
            return _FakeResp(200, {"rows": [{"keys": ["2026-12-09", "https://shop.example/x"], "clicks": 2, "impressions": 5, "ctr": 0.4, "position": 2}]})

        with mock.patch.object(search_connectors.httpx, "post", side_effect=fake_post), \
                mock.patch.object(search_connectors, "_upsert_metrics", side_effect=lambda s, src, rows: len(rows)):
            res = search_connectors.sync_gsc_metrics(
                "site-1", "sc-domain:shop.example",
                credentials={"google_client_id": "cid", "google_client_secret": "cs", "google_refresh_token": "rt"},
                domain="shop.example",
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(seen_start_rows, [0, search_connectors.GSC_ROW_LIMIT])
        self.assertEqual(res["rows_synced"], search_connectors.GSC_ROW_LIMIT + 1)

    def test_property_resolution_via_sites_api(self):
        def fake_get(url, headers=None, timeout=None):
            return _FakeResp(200, {"siteEntries": [
                {"siteUrl": "https://other.example/"},
                {"siteUrl": "https://www.shop.example/"},
                {"siteUrl": "sc-domain:shop.example"},
            ]})

        with mock.patch.object(search_connectors.httpx, "get", side_effect=fake_get):
            prop, how = search_connectors.resolve_gsc_property("tok", None, "www.shop.example")
        self.assertEqual(prop, "sc-domain:shop.example")
        self.assertEqual(how, "sites_api")


class GA4ConnectorTests(unittest.TestCase):
    def test_hostname_filter_and_column_separation(self):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            if "token" in url:
                return _FakeResp(200, {"access_token": "tok"})
            assert json["dimensions"] == [{"name": "date"}, {"name": "pagePath"}, {"name": "hostName"}]
            total = len(json["dimensions"])
            assert total == 3
            return _FakeResp(200, {"rowCount": 3, "rows": [
                {"dimensionValues": [{"value": "20261210"}, {"value": "/pricing"}, {"value": "shop.example"}],
                 "metricValues": [{"value": "42"}, {"value": "120"}]},
                {"dimensionValues": [{"value": "20261210"}, {"value": "/pricing"}, {"value": "www.shop.example"}],
                 "metricValues": [{"value": "8"}, {"value": "20"}]},
                {"dimensionValues": [{"value": "20261210"}, {"value": "/blog/x"}, {"value": "child.shop.example"}],
                 "metricValues": [{"value": "99"}, {"value": "999"}]},
            ]})

        with mock.patch.object(search_connectors.httpx, "post", side_effect=fake_post), \
                mock.patch.object(search_connectors, "_upsert_metrics",
                                  side_effect=lambda site_id, source, rows: (captured.update(rows=rows) or len(rows))):
            res = search_connectors.sync_ga4_metrics(
                "site-1", "123456", credentials={"google_client_id": "cid", "google_client_secret": "cs", "google_refresh_token": "rt"},
                domain="shop.example",
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows_synced"], 2)
        self.assertIn("child.shop.example", res["skipped_foreign_hosts"])
        for r in captured["rows"]:
            self.assertIsNone(r["clicks"])
            self.assertIsNone(r["impressions"])
            self.assertIsNone(r["position"])
            self.assertEqual(r["grain"], "daily")
            self.assertEqual(r["url"], "https://shop.example/pricing")
            self.assertIsNotNone(r["sessions"])
            self.assertIsNotNone(r["pageviews"])
        sessions = sorted(r["sessions"] for r in captured["rows"])
        self.assertEqual(sessions, [8.0, 42.0])


class GlobalFallbackTests(unittest.TestCase):
    CREDS = {"google_client_id": "cid", "google_client_secret": "cs", "google_refresh_token": "rt"}

    def test_global_fallback_blocked_by_default(self):
        env = {"GOOGLE_CLIENT_ID": "gcid", "GOOGLE_CLIENT_SECRET": "gcs", "GOOGLE_REFRESH_TOKEN": "grt"}
        with mock.patch.dict("os.environ", env, clear=False):
            import os
            os.environ.pop("ALLOW_GLOBAL_GOOGLE_FALLBACK", None)
            creds, source, err = search_connectors.resolve_google_credentials({}, "vondera.app")
        self.assertIsNone(creds)
        self.assertEqual(source, "none")
        self.assertEqual(err, "google_oauth_unset")

    def test_global_fallback_allowed_when_enabled_and_host_known(self):
        env = {"GOOGLE_CLIENT_ID": "gcid", "GOOGLE_CLIENT_SECRET": "gcs", "GOOGLE_REFRESH_TOKEN": "grt",
               "ALLOW_GLOBAL_GOOGLE_FALLBACK": "true"}
        with mock.patch.dict("os.environ", env, clear=False):
            creds, source, err = search_connectors.resolve_google_credentials({}, "vondera.app")
            self.assertEqual(source, "global")
            self.assertIsNone(err)
            self.assertEqual(creds["google_client_id"], "gcid")
            creds2, source2, err2 = search_connectors.resolve_google_credentials({}, None)
            self.assertIsNone(creds2)
            self.assertEqual(err2, "global_fallback_host_unknown")

    def test_global_fallback_property_host_mismatch_skips(self):
        env = {"GOOGLE_CLIENT_ID": "gcid", "GOOGLE_CLIENT_SECRET": "gcs", "GOOGLE_REFRESH_TOKEN": "grt",
               "ALLOW_GLOBAL_GOOGLE_FALLBACK": "true"}
        with mock.patch.dict("os.environ", env, clear=False), \
                mock.patch.object(search_connectors, "google_token", return_value=("tok", "global", None)):
            res = search_connectors.sync_gsc_metrics(
                "site-1", "sc-domain:other.example", domain="shop.example", canonical_host=None
            )
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "global_fallback_property_mismatch")


class OrchestratorGovernanceTests(unittest.TestCase):
    class _FakeCur:
        def __init__(self, site_row=None, used=0):
            self.site_row = site_row
            self.used = used
            self._calls = 0

        def execute(self, *a, **k):
            self._calls += 1

        def fetchone(self):
            if self._calls == 1:
                return self.site_row
            return {"used": self.used}

    class _FakeTx:
        def __init__(self, cur):
            self.cur = cur

        def __enter__(self):
            return self.cur

        def __exit__(self, *a):
            return False

    class _FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }

    class _FakeClient:
        calls: list[dict] = []

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            self.__class__.calls.append({"url": url, "json": json})
            return OrchestratorGovernanceTests._FakeResponse()

    _ENV = {
        "OPENROUTER_API_KEY": "unit-test-key",
        "LLM_API_BASE_URL": "https://openrouter.ai/api/v1",
        "LLM_PROFILES_JSON": "",
        "LLM_SAFE_DEFAULT_CAP": "777",
    }

    def setUp(self):
        self._FakeClient.calls = []

    def test_db_error_fails_closed_with_cap(self):
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
             mock.patch.object(store, "transaction", side_effect=RuntimeError("db down")):
            tier, cap, used = llm_orchestrator._get_site_llm_governance("site-1")
        self.assertEqual(tier, "free")
        self.assertEqual(cap, 777)
        self.assertEqual(used, cap)

    def test_unknown_site_fails_closed_with_cap(self):
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
             mock.patch.object(store, "transaction", return_value=self._FakeTx(self._FakeCur(site_row=None))):
            tier, cap, used = llm_orchestrator._get_site_llm_governance("missing-site")
        self.assertEqual(tier, "free")
        self.assertEqual(cap, 777)
        self.assertEqual(used, cap)

    def test_unknown_site_blocks_before_provider_request(self):
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
             mock.patch.object(store, "transaction", return_value=self._FakeTx(self._FakeCur(site_row=None))), \
             mock.patch.object(llm_orchestrator.httpx, "Client", self._FakeClient), \
             mock.patch.object(llm_orchestrator, "_log_usage"), \
             mock.patch("worker.provenance.upsert_data_gap"):
            with self.assertRaises(llm_orchestrator.TokenCapExceededError):
                llm_orchestrator.complete(
                    messages=[{"role": "user", "content": "hi"}],
                    site_id="missing-site",
                )
        self.assertEqual(self._FakeClient.calls, [])

    def test_db_error_blocks_before_provider_request(self):
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
             mock.patch.object(store, "transaction", side_effect=RuntimeError("db down")), \
             mock.patch.object(llm_orchestrator.httpx, "Client", self._FakeClient), \
             mock.patch.object(llm_orchestrator, "_log_usage"), \
             mock.patch("worker.provenance.upsert_data_gap"):
            with self.assertRaises(llm_orchestrator.TokenCapExceededError):
                llm_orchestrator.complete(
                    messages=[{"role": "user", "content": "hi"}],
                    site_id=UID,
                )
        self.assertEqual(self._FakeClient.calls, [])

    def test_normal_site_call_reaches_provider_under_cap(self):
        site_row = {"llm_tier": "free", "monthly_token_cap": 1000}
        cur = self._FakeCur(site_row=site_row, used=5)
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
             mock.patch.object(store, "transaction", return_value=self._FakeTx(cur)), \
             mock.patch.object(llm_orchestrator.httpx, "Client", self._FakeClient), \
             mock.patch.object(llm_orchestrator, "_log_usage") as log_u, \
             mock.patch("worker.provenance.resolve_data_gap"):
            result = llm_orchestrator.complete(
                messages=[{"role": "user", "content": "hi"}],
                site_id=UID,
            )
        self.assertEqual(result["content"], "ok")
        self.assertEqual(len(self._FakeClient.calls), 1)
        self.assertTrue(self._FakeClient.calls[0]["url"].endswith("/chat/completions"))
        self.assertEqual(log_u.call_args.kwargs["status"], "ok")


class WorkflowSQLTests(unittest.TestCase):
    def _conn(self):
        import psycopg2

        return psycopg2.connect("")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf05_filters_source_grain_query_type_weighted_position(self):
        q = _node(WF05, "Aggregate Monthly Outcomes")["parameters"]["query"]
        self.assertIn("m.source = 'gsc'", q)
        self.assertIn("m.source = 'bing'", q)
        self.assertIn("m.source = 'ga4'", q)
        self.assertIn("m.grain = 'daily'", q)
        self.assertNotIn("window_28d", q)
        self.assertIn("SUM(m.position * m.impressions) / NULLIF(SUM(m.impressions), 0)", q)
        self.assertIn("g.probe_status = 'ok'", q)
        self.assertIn("query_type", q)
        self.assertIn("COALESCE(g.query_type, 'category') = 'category'", q)
        self.assertNotIn("tokens_used_current_month", q)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(q)  # executes cleanly on real schema
            rows = cur.fetchall()
        self.assertGreaterEqual(len(rows), 1)

    def _wf06_params(self, cur, language: str, keyword: str):
        cur.execute("SELECT tenant_id, domain, parent_domain FROM sites WHERE site_id = %s::uuid", (VONDERA,))
        tenant_id, domain, parent_domain = cur.fetchone()
        return (language, "blog_post", VONDERA, "pricing", keyword, domain, parent_domain or "", str(tenant_id))

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf06_copy_snippets_empty_when_score_zero(self):
        q = _node(WF06, "Load Skills & Context")["parameters"]["query"]
        self.assertIn("match_score > 0", q)
        with self._conn() as conn, conn.cursor() as cur:
            params = self._wf06_params(cur, "en", "zzzzznomatchingkeyword")
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b3_wf06(text, text, uuid, text, text, text, text, uuid) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE b3_wf06(%s, %s, %s, %s, %s, %s, %s, %s)", params)
            row = cur.fetchone()
            col_names = [d.name for d in cur.description]
            payload = row[col_names.index("site_copy_snippets")]
        if isinstance(payload, str):
            payload = json.loads(payload)
        self.assertEqual(payload, [], "score==0 must return no snippets (never legal/privacy fallback pages)")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_wf06_copy_snippets_returns_matched_pages(self):
        q = _node(WF06, "Load Skills & Context")["parameters"]["query"]
        with self._conn() as conn, conn.cursor() as cur:
            params = self._wf06_params(cur, "ar", "أسعار باقات")
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b3_wf06(text, text, uuid, text, text, text, text, uuid) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE b3_wf06(%s, %s, %s, %s, %s, %s, %s, %s)", params)
            row = cur.fetchone()
            col_names = [d.name for d in cur.description]
            payload = row[col_names.index("site_copy_snippets")]
        if isinstance(payload, str):
            payload = json.loads(payload)
        self.assertGreater(len(payload), 0)
        self.assertTrue(any("/pricing" in (p.get("url") or "") for p in payload))

    def test_wf08_no_direct_token_counter_update(self):
        d = json.loads(WF08.read_text(encoding="utf-8"))
        blob = json.dumps(d["nodes"])
        self.assertNotIn("tokens_used_current_month", blob)
        self.assertNotIn("$18", blob)

    @unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
    def test_wf09_qa_sql_uses_search_text_and_pricing_in_top10(self):
        q = _node(WF09, "Load Site Brain Q&A Context")["parameters"]["query"]
        self.assertIn("i.search_text", q)
        self.assertNotIn("i.body_text", q)
        self.assertIn("m.grain = 'daily'", q)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b3_qa(uuid, text, text) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE b3_qa(%s, %s, %s)", (UID, "vondera.app", "اسعار,فونديرا,seo,plan"))
            rows = cur.fetchall()
            cols = [c.name for c in cur.description]
        urls = [r[cols.index("url")] for r in rows]
        self.assertEqual(len(urls), 10)
        self.assertTrue(any(u.rstrip("/").endswith("/pricing") for u in urls), f"/pricing missing from top10: {urls}")

    @unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
    def test_wf09_status_tokens_from_llm_usage_and_admin_global(self):
        js = _node(WF09, "Prepare Command")["parameters"]["jsCode"]
        self.assertIn("FROM llm_usage_logs l", js)
        self.assertNotIn("tokens_used_current_month", js)
        self.assertIn("tokens_month_global", js)
        self.assertIn("IN ('owner', 'admin')", js)
        # llm_month must not include global NULL-site usage in tenant scope
        self.assertNotIn("l.site_id IS NULL OR l.site_id IN", js)

    @unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
    def test_wf09_audit_guard_sql(self):
        guard = _node(WF09, "Audit RBAC & Rate Limit")["parameters"]["query"]
        with self._conn() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("PREPARE b3_guard(uuid, text, text) AS " + guard.strip().rstrip(";"))
                    # owned domain -> allowed
                    cur.execute("EXECUTE b3_guard(%s, %s, %s)", (UID, "vondera.app", "123"))
                    row = dict(zip([c.name for c in cur.description], cur.fetchone()))
                    self.assertTrue(row["allowed"])
                    self.assertEqual(row["audit_domain"], "vondera.app")
                    self.assertEqual(row["role"], "admin")
                    # admin can audit a brand-new domain
                    cur.execute("EXECUTE b3_guard(%s, %s, %s)", (UID, "newbrand.example", "123"))
                    row2 = dict(zip([c.name for c in cur.description], cur.fetchone()))
                    self.assertTrue(row2["allowed"])
                    # empty domain -> usage message, not allowed
                    cur.execute("EXECUTE b3_guard(%s, %s, %s)", (UID, "", "123"))
                    row3 = dict(zip([c.name for c in cur.description], cur.fetchone()))
                    self.assertFalse(row3["allowed"])
                    self.assertIn("Usage", row3["deny_message"])
                    # non-admin user without site access -> denied with explicit message
                    cur.execute("UPDATE users SET role = 'viewer' WHERE user_id = %s::uuid", (UID,))
                    cur.execute("EXECUTE b3_guard(%s, %s, %s)", (UID, "someone-elses.example", "123"))
                    row4 = dict(zip([c.name for c in cur.description], cur.fetchone()))
                    self.assertFalse(row4["allowed"])
                    self.assertIn("do not have access", row4["deny_message"])
                    # owned domain still allowed for the member
                    cur.execute("EXECUTE b3_guard(%s, %s, %s)", (UID, "vondera.app", "123"))
                    row5 = dict(zip([c.name for c in cur.description], cur.fetchone()))
                    self.assertTrue(row5["allowed"])
            finally:
                conn.rollback()

if __name__ == "__main__":
    unittest.main(verbosity=2)
