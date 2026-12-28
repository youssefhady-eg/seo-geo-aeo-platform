"""Batch 8 wiring tests: archive/post-type sync fix, WF03 timeouts, WF09 /health + unified
report wiring, WF05 correlation join, migration 017.

Run inside the worker container:  python tests/test_batch8_wiring.py
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import unittest
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.custom import adapter as custom_adapter  # noqa: E402
from worker import correlate, store  # noqa: E402

WF_DIR = ROOT / "n8n-workflows"
WF03 = WF_DIR / "03_weekly_audit_cwv_geo_aeo.json"
WF05 = WF_DIR / "05_monthly_client_report.json"
WF09 = WF_DIR / "09_telegram_site_brain_chat.json"
MIG017 = ROOT / "db" / "migrations" / "017_filter_archives_and_post_types.sql"
COMPOSE = ROOT / "infra" / "docker-compose.yml"
BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"
VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
ARCHIVE_RE = re.compile(r"/(category|tag|author)(/|$)|/page/\d+(/|$)", re.I)


def _wf(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


class ArchiveAndPostTypeTests(unittest.TestCase):
    def test_archive_url_filter(self):
        for url in (
            "https://boostrank.net/category/ecommerce",
            "https://boostrank.net/author/mahmoud",
            "https://boostrank.net/tag/seo",
            "https://example.com/page/2/",
        ):
            self.assertTrue(custom_adapter._is_archive_url(url), url)
        for url in (
            "https://boostrank.net/pricing",
            "https://boostrank.net/vs/salla",
            "https://boostrank.net/ecommerce-seo-egypt-in-egypt-the-complete-guide",
            "https://example.com/",
        ):
            self.assertFalse(custom_adapter._is_archive_url(url), url)

    def test_classify_asset_type_prevents_blog_post_downgrade(self):
        flat = "https://boostrank.net/ecommerce-seo-egypt-in-egypt-the-complete-guide"
        self.assertEqual(
            custom_adapter._classify_asset_type(flat, [{"@type": "BlogPosting"}]),
            "blog_post",
        )
        self.assertEqual(
            custom_adapter._classify_asset_type(flat, [{"@graph": [{"@type": ["Article", "Thing"]}]}]),
            "blog_post",
        )
        self.assertEqual(
            custom_adapter._classify_asset_type(flat, [{"@type": "WebPage"}]),
            "page",
        )
        self.assertEqual(
            custom_adapter._classify_asset_type("https://x.com/blog/foo", []),
            "blog_post",
        )
        self.assertEqual(custom_adapter._classify_asset_type("https://x.com/pricing", []), "page")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_discover_and_sync_apply_archive_filter(self):
        self.assertIn("_is_archive_url", inspect.getsource(custom_adapter.CustomAdapter._discover_urls))
        self.assertIn("_is_archive_url", inspect.getsource(custom_adapter.CustomAdapter.sync))
        self.assertIn("_classify_asset_type", inspect.getsource(custom_adapter.CustomAdapter.sync))
        # boostrank.net is synced by the custom adapter
        with store.transaction() as cur:
            cur.execute("SELECT platform_adapter FROM sites WHERE domain = 'boostrank.net'")
            row = cur.fetchone()
        self.assertEqual(row["platform_adapter"], "custom")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_views_and_rule5_exclude_archives(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM site_brain_items i WHERE i.site_id = %s::uuid "
                "AND COALESCE(i.slug,'') <> 'llms.txt' "
                "AND i.url !~* '/(category|tag|author)(/|$)' AND i.url !~* '/page/[0-9]+(/|$)'",
                (BOOSTRANK,),
            )
            expected = int(cur.fetchone()["n"])
            cur.execute("SELECT brain_total_items FROM v_site_health_signals WHERE site_id = %s::uuid", (BOOSTRANK,))
            view_n = int(cur.fetchone()["brain_total_items"])
            cur.execute("SELECT pg_get_viewdef('v_site_health_signals'::regclass) AS d")
            viewdef = str(cur.fetchone()["d"])
        self.assertEqual(view_n, expected)
        self.assertIn("category|tag|author", viewdef)
        self.assertIn("/page/[0-9]+", viewdef)
        for kw in ("category", "author", "محمود"):
            res = correlate.map_keywords(site_id=BOOSTRANK, keywords=[kw])["results"][0]
            for m in res["matches"]:
                self.assertIsNone(ARCHIVE_RE.search(m["url"] or ""), f"{kw} matched archive {m['url']}")
        src = inspect.getsource(correlate._match_one_keyword)
        self.assertIn("/(category|tag|author)(/|$)", src)
        self.assertIn("/page/[0-9]+(/|$)", src)


class Wf03Tests(unittest.TestCase):
    def setUp(self):
        self.d = _wf(WF03)

    def test_run_worker_aeo_timeout_and_single_retry(self):
        n = _node(self.d, "Run Worker AEO/GEO Audit")
        self.assertGreaterEqual(int((n["parameters"].get("options") or {}).get("timeout") or 0), 90000)
        self.assertTrue(n.get("retryOnFail"))
        self.assertEqual(int(n.get("maxTries")), 2)
        self.assertEqual(int(n.get("waitBetweenTries")), 3000)

    def test_other_remote_http_timeouts_not_at_30s_default(self):
        for name in ("PageSpeed Insights v5 Check", "Generate P0/P1/P2 Plan (OpenRouter)", "Sync GSC & Bing Metrics"):
            n = _node(self.d, name)
            self.assertGreaterEqual(int((n["parameters"].get("options") or {}).get("timeout") or 0), 60000, name)

    def test_geo_probes_scan_full_result_array(self):
        js = _node(self.d, "GEO Citation Probes")["parameters"]["jsCode"]
        self.assertIn("const cited = results.filter(r => isSameSite(r && r.url)).map(r => r.url);", js)
        self.assertIn("total_results: results.length", js)
        self.assertNotIn("pageno", js)
        # brand scan is intentionally top-15; citations scan all returned results
        self.assertIn("results.slice(0, 15).some", js)

    def test_wf03_zero_env(self):
        blob = WF03.read_text(encoding="utf-8")
        for needle in ("$env", "process.env"):
            self.assertNotIn(needle, blob)


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class Wf09WiringTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf(WF09)
        self.nodes = {n["name"]: n for n in self.d["nodes"]}

    def test_zero_env_references(self):
        for n in self.d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")

    def test_health_command_parsed_and_routed(self):
        pa = self.nodes["Parse Action"]["parameters"]["jsCode"]
        self.assertIn("cmd === 'health' && cmd_args", pa)
        self.assertIn("action = 'health'", pa)
        rules = self.nodes["Route Action"]["parameters"]["rules"]["values"]
        self.assertEqual(rules[-1]["conditions"]["conditions"][0]["rightValue"], "health")
        self.assertEqual(rules[-1]["outputKey"], "health")
        main = self.d["connections"]["Route Action"]["main"]
        health_out = next(i for i, out in enumerate(main) if out and out[0]["node"] == "Health RBAC Guard")
        self.assertEqual(health_out, len(rules) - 1)
        # help text mentions /health
        self.assertIn("/health &lt;domain&gt;", self.nodes["Prepare Command"]["parameters"]["jsCode"])

    def test_health_rbac_binds_user_id_uuid_from_parse_action(self):
        n = self.nodes["Health RBAC Guard"]
        q = n["parameters"]["query"]
        self.assertIn("WHERE user_id = $1::uuid", q)
        self.assertIn("user_site_access", q)
        self.assertIn("$3::text AS chat_id", q)
        repl = n["parameters"]["options"]["queryReplacement"]
        self.assertIn("$('Parse Action').item.json.user_id", repl)
        self.assertNotIn("telegram_user_id", repl)
        self.assertEqual(n["credentials"], self.nodes["Audit RBAC & Rate Limit"]["credentials"])

    def test_call_worker_site_health_uses_worker_auth_credential(self):
        n = self.nodes["Call Worker Site Health"]
        p = n["parameters"]
        self.assertEqual(p["url"], "http://worker:8000/site/health")
        self.assertEqual(p["method"], "POST")
        self.assertEqual(p["authentication"], "genericCredentialType")
        self.assertEqual(p["genericAuthType"], "httpHeaderAuth")
        self.assertEqual(n["credentials"]["httpHeaderAuth"]["id"], "<WORKER_AUTH_CREDENTIAL_ID>")
        self.assertGreaterEqual(int((p.get("options") or {}).get("timeout") or 0), 60000)
        self.assertNotIn("Authorization", json.dumps(p))
        conn = self.d["connections"]
        self.assertEqual(conn["Health Allowed?"]["main"][0][0]["node"], "Call Worker Site Health")
        self.assertEqual(conn["Health Allowed?"]["main"][1][0]["node"], "Send Health Denied")
        self.assertEqual(conn["Call Worker Site Health"]["main"][0][0]["node"], "Format Health Report")
        self.assertEqual(conn["Format Health Report"]["main"][0][0]["node"], "Send Health Report")

    def test_format_health_report_renders_unverified_and_skipped_rules(self):
        js = self.nodes["Format Health Report"]["parameters"]["jsCode"]
        for needle in ("unverified", "fmtScore", "rules_status", "Rule 3 (GSC)", "Rule 4 (GA4)", "GEO discovery readiness", "Blockers", "chunks"):
            self.assertIn(needle, js)
        send = self.nodes["Send Health Report"]["parameters"]
        self.assertEqual(send["additionalFields"]["parse_mode"], "HTML")
        self.assertEqual(send["chatId"], "={{ $json.chat_id }}")

    def test_format_audit_report_surfaces_unified_health_and_blockers(self):
        js = self.nodes["Format Audit Report"]["parameters"]["jsCode"]
        for needle in (
            "res.aeo_surface_score", "res.unified_score", "res.unified_grade", "res.subscores",
            "res.coverage_pct", "res.blockers", "Surface AEO", "Unified Health", "unverified",
            "Health Blockers", "const chunks = []", "chunk_count",
        ):
            self.assertIn(needle, js)
        self.assertNotIn("<b>Score:</b> ${score}/100 (Grade ${grade})", js)
        send = self.nodes["Send Audit Report"]["parameters"]
        self.assertEqual(send["additionalFields"]["parse_mode"], "HTML")

    def test_qa_isolate_regex_keeps_trailing_period_outside_isolate(self):
        js = self.nodes["Format Site Brain Q&A Reply"]["parameters"]["jsCode"]
        self.assertIn(r"[A-Za-z][A-Za-z0-9&+_'\/-]*(?:\.[A-Za-z0-9&+_'\/-]+)*", js)
        self.assertIn(r"\/report\s+[a-z0-9-]+(?:\.[a-z0-9-]+)*", js)


class Wf05WiringTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf(WF05)
        self.nodes = {n["name"]: n for n in self.d["nodes"]}

    def test_query_joins_correlation_views_and_keeps_existing_metrics(self):
        q = self.nodes["Aggregate Monthly Outcomes"]["parameters"]["query"]
        for needle in (
            "LEFT JOIN v_site_health_signals h ON h.site_id = s.site_id",
            "LEFT JOIN v_site_geo_readiness gr ON gr.site_id = s.site_id",
            "AS health_blockers", "p0_count", "p1_count", "p2_count", "aeo_probe_failed",
            "brain_json_ld_count", "brain_total_items", "geo_category_rate", "owned_url_citations",
            # existing metrics retained
            "geo_mentions_30d", "geo_checks_30d", "gsc_clicks_30d", "ga4_sessions_30d",
            "search_clicks_30d", "latest_cro_score", "latest_aeo_score", "published_count",
        ):
            self.assertIn(needle, q)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_query_executes_live_with_new_columns(self):
        q = self.nodes["Aggregate Monthly Outcomes"]["parameters"]["query"]
        with store.transaction() as cur:
            cur.execute(q)
            rows = [dict(r) for r in (cur.fetchall() or [])]
        self.assertGreaterEqual(len(rows), 1)
        keys = set(rows[0].keys())
        for k in ("health_blockers", "p0_count", "p1_count", "p2_count", "brain_json_ld_count",
                  "geo_category_rate", "geo_owned_url_citations", "gsc_clicks_30d", "geo_mentions_30d"):
            self.assertIn(k, keys)
        self.assertTrue(all(isinstance(r.get("health_blockers"), list) for r in rows))

    def test_telegram_report_surfaces_health_signals_and_blockers(self):
        t = self.nodes["Send Internal Review Notice to Telegram"]["parameters"]["text"]
        self.assertIn("Health Signals:", t)
        self.assertIn("GEO Blockers:", t)
        self.assertIn("health_blockers", t)
        self.assertIn("GEO Discovery Citation Share", t)  # existing metric kept


class Migration017Tests(unittest.TestCase):
    def test_migration_file_objects_and_grants(self):
        sql = MIG017.read_text(encoding="utf-8")
        for needle in (
            "CREATE OR REPLACE VIEW v_site_health_signals",
            "(category|tag|author)",
            "/page/[0-9]+",
            "GRANT SELECT ON v_site_health_signals, v_site_geo_readiness, v_site_search_readiness TO seo_app",
            "GRANT SELECT ON v_site_health_signals, v_site_geo_readiness, v_site_search_readiness TO seo_worker",
        ):
            self.assertIn(needle, sql)

    def test_live_views_and_grants(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT to_regclass('v_site_health_signals') AS a, to_regclass('v_site_geo_readiness') AS b, "
                "to_regclass('v_site_search_readiness') AS c, "
                "has_table_privilege('seo_app', 'v_site_health_signals', 'SELECT') AS g1, "
                "has_table_privilege('seo_worker', 'v_site_geo_readiness', 'SELECT') AS g2"
            )
            row = cur.fetchone()
        self.assertTrue(all(bool(row[k]) for k in row.keys()), dict(row))

    def test_compose_guards_and_017_mount(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:5678:5678", text)
        self.assertIn("N8N_WEBHOOK_URL: ${WEBHOOK_URL}", text)
        for m in ("16_mig_013.sql", "17_mig_014.sql", "18_mig_015.sql", "19_mig_016.sql", "20_mig_017.sql"):
            self.assertIn(m, text)
        self.assertNotIn("N8N_BLOCK_ENV_ACCESS_IN_NODE", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
