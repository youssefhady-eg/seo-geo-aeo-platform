"""Batch 7 regression tests: correlation layer (unified health score, GEO readiness join,
keyword->page mapping, GSC/GA4 readiness stubs, append-only audit snapshots, migration 016).

Run inside the worker container:  python tests/test_batch7_correlation.py
"""
from __future__ import annotations

import inspect
import re
import sys
import unittest
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import correlate, store  # noqa: E402
from worker import subdomains as sub  # noqa: E402

VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"
MIG016 = ROOT / "db" / "migrations" / "016_correlation_and_health.sql"
COMPOSE = ROOT / "infra" / "docker-compose.yml"


def _vondera_signals(**overrides):
    sig = {
        "plan_created_at": "2026-12-20T21:33:42+00:00",
        "weekly_audited_at": "2026-12-20T21:33:42+00:00",
        "live_openaeo_at": None, "live_openaeo_summary": None,
        "live_aeo_at": None, "live_aeo_summary": None,
        "p0_count": 1, "p1_count": 0, "p2_count": 1,
        "plan_evidence": {
            "psi_status": "ok", "lab_lcp_ms": 5193, "crux_lcp_ms": 2280,
            "crux_inp_ms": 360, "crux_inp_status": "ok",
            "lab_cls": 0.0248, "crux_cls": 0.01, "ttfb_ms": 6,
        },
        "weekly_aeo_score": 100, "aeo_probe_failed": False,
        "brain_total_items": 160, "brain_json_ld_count": 160,
        "brain_schema_types": ["Organization", "WebSite", "FAQPage", "SoftwareApplication"],
        "live_schema_types": ["Organization", "WebSite", "FAQPage", "SoftwareApplication"],
        "geo_category_checks_30d": 5, "geo_category_mentions_30d": 3,
        "geo_category_owned_citations_30d": 0,
        "geo_branded_checks_30d": 1, "geo_branded_mentions_30d": 1,
        "hub_pricing_urls": 1, "hub_comparison_urls": 14, "hub_faq_urls": 0, "hub_blog_urls": 44,
        "llms_txt_present": True,
    }
    sig.update(overrides)
    return sig


def _boostrank_signals(**overrides):
    sig = {
        "plan_created_at": "2026-12-20T21:33:42+00:00",
        "weekly_audited_at": "2026-12-20T21:33:42+00:00",
        "live_openaeo_at": None, "live_openaeo_summary": None,
        "live_aeo_at": None, "live_aeo_summary": None,
        "p0_count": 0, "p1_count": 0, "p2_count": 0,
        "plan_evidence": {
            "psi_status": "ok", "lab_lcp_ms": 1375, "crux_lcp_ms": None,
            "crux_inp_ms": None, "crux_inp_status": "crux_no_data",
            "lab_cls": 0.01, "crux_cls": None, "ttfb_ms": 400,
        },
        "weekly_aeo_score": None, "aeo_probe_failed": True,
        "brain_total_items": 18, "brain_json_ld_count": 18,
        "brain_schema_types": ["Organization", "WebSite", "BlogPosting"],
        "live_schema_types": [],
        "geo_category_checks_30d": 5, "geo_category_mentions_30d": 0,
        "geo_category_owned_citations_30d": 0,
        "geo_branded_checks_30d": 1, "geo_branded_mentions_30d": 1,
        "hub_pricing_urls": 0, "hub_comparison_urls": 0, "hub_faq_urls": 0, "hub_blog_urls": 0,
        "llms_txt_present": None,
    }
    sig.update(overrides)
    return sig


class Rule1ScoreTests(unittest.TestCase):
    def test_vondera_like_fixture_capped_and_blockers_cite_measured_values(self):
        out = correlate.score_health(_vondera_signals())
        self.assertLessEqual(out["unified_score"], 59.0)
        self.assertNotEqual(out["unified_grade"], "A")
        self.assertIn(out["unified_grade"], ("C", "D", "F"))
        self.assertTrue(any("LCP 5193 ms > 4000 ms (lab, Poor)" in b for b in out["blockers"]), out["blockers"])
        self.assertTrue(any("INP 360 ms (CrUX, Needs Improvement)" in b for b in out["blockers"]), out["blockers"])
        self.assertEqual(out["cap_applied"], "p0_count>0 (cap 59)")
        # 100/100 crawl_aeo cannot hide the flagged CWV subscore
        self.assertEqual(out["subscores"]["crawl_aeo"], 100.0)
        self.assertLess(out["subscores"]["speed_cwv"], 60.0)

    def test_missing_psi_and_oauth_renormalise_and_skip_rules(self):
        sig = _vondera_signals(
            plan_evidence={"psi_status": "quota_exceeded"},
            weekly_aeo_score=None, aeo_probe_failed=True,
            p0_count=0, p2_count=0,
            brain_total_items=0, brain_json_ld_count=0,
            brain_schema_types=[], live_schema_types=[],
            geo_category_checks_30d=0, geo_category_mentions_30d=0,
            hub_pricing_urls=1,
        )
        out = correlate.score_health(sig)
        self.assertIsNone(out["subscores"]["speed_cwv"])
        self.assertIsNone(out["subscores"]["crawl_aeo"])
        self.assertIsNone(out["subscores"]["geo_discovery"])
        self.assertLess(out["coverage_pct"], 100.0)
        self.assertEqual(out["unified_grade"], "unverified")
        self.assertTrue(any("PSI" in b for b in out["blockers"]))
        readiness = {
            "google_credential_source": "none", "google_unavailable_reason": "google_oauth_unset",
            "gsc_ready": False, "ga4_ready": False, "bing_ready": False,
            "gsc_property_set": False, "ga4_property_set": False,
            "gsc_daily_rows_30d": 0, "ga4_daily_rows_30d": 0, "bing_daily_rows_30d": 0,
        }
        rules = correlate.build_rules_status(readiness)
        self.assertEqual(rules["rule3_gsc"], {"status": "skipped", "reason": "google_oauth_unset"})
        self.assertEqual(rules["rule4_ga4"], {"status": "skipped", "reason": "google_oauth_unset"})
        self.assertEqual(rules["bing"], {"status": "skipped", "reason": "bing_api_key_unset"})
        # never fake 0 clicks
        for r in rules.values():
            self.assertNotIn("clicks", r)

    def test_weight_renormalisation_over_verified_components_only(self):
        sig = _vondera_signals(
            plan_evidence={"psi_status": "quota_exceeded"},
            p0_count=0, p2_count=0, weekly_aeo_score=90, aeo_probe_failed=False,
            brain_total_items=10, brain_json_ld_count=10,
            brain_schema_types=list(correlate.SCHEMA_KEY_TYPES),
            live_schema_types=list(correlate.SCHEMA_KEY_TYPES),
            geo_category_checks_30d=5, geo_category_mentions_30d=3,
        )
        out = correlate.score_health(sig)
        self.assertEqual(out["verified_components"], ["crawl_aeo", "geo_discovery", "schema"])
        self.assertEqual(out["coverage_pct"], 70.0)
        # (90*25 + 100*20 + 60*25) / 70 = 82.14
        self.assertAlmostEqual(out["unified_score"], 82.1, delta=0.1)
        self.assertEqual(out["subscores"]["schema"], 100.0)
        self.assertEqual(out["subscores"]["geo_discovery"], 60.0)

    def test_geo_discovery_ignores_branded_and_llms_txt(self):
        base = correlate.score_health(_vondera_signals(geo_branded_checks_30d=0, geo_branded_mentions_30d=0, llms_txt_present=False))
        branded = correlate.score_health(_vondera_signals(geo_branded_checks_30d=25, geo_branded_mentions_30d=25, llms_txt_present=False))
        with_llms = correlate.score_health(_vondera_signals(llms_txt_present=True))
        self.assertEqual(base["subscores"]["geo_discovery"], 60.0)
        self.assertEqual(branded["subscores"]["geo_discovery"], 60.0)
        self.assertEqual(with_llms["subscores"]["geo_discovery"], 60.0)
        self.assertEqual(base["unified_score"], branded["unified_score"])

    def test_boostrank_like_fixture_flags_mismatch_and_geo_blockers(self):
        out = correlate.score_health(_boostrank_signals())
        self.assertIsNone(out["subscores"]["crawl_aeo"])
        self.assertTrue(any("aeo_probe_unverified" in b for b in out["blockers"]), out["blockers"])
        self.assertTrue(any("schema_live_vs_brain_mismatch" in b for b in out["blockers"]), out["blockers"])
        self.assertTrue(any("hub_urls_missing" in b for b in out["blockers"]), out["blockers"])
        self.assertTrue(any("no_owned_url_cited" in b for b in out["blockers"]), out["blockers"])
        self.assertLessEqual(out["subscores"]["schema"], 75.0)
        self.assertNotEqual(out["unified_grade"], "A")


class Rule2GeoReadinessTests(unittest.TestCase):
    def test_geo_blockers_pure_boostrank_fixture(self):
        row = {
            "category_checks": 5, "category_mentions": 0, "owned_url_citations": 0,
            "hub_urls": {"pricing": 0, "comparison": 0, "faq": 0, "blog": 0},
            "brain_json_ld_count": 18, "brain_total_items": 18,
            "live_schema_types": [], "aeo_probe_failed": True,
        }
        self.assertEqual(
            correlate.geo_blockers(row),
            ["hub_urls_missing", "no_owned_url_cited", "aeo_probe_unverified", "schema_live_vs_brain_mismatch"],
        )
        # live schema types present and probe healthy -> no mismatch blocker
        row2 = dict(row, live_schema_types=["Organization"], aeo_probe_failed=False)
        self.assertNotIn("schema_live_vs_brain_mismatch", correlate.geo_blockers(row2))

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_views_exist_and_live_boostrank_blockers(self):
        with store.transaction() as cur:
            cur.execute("SELECT to_regclass('site_audit_snapshots') AS t, to_regclass('v_site_health_signals') AS v1, "
                        "to_regclass('v_site_geo_readiness') AS v2, to_regclass('v_site_search_readiness') AS v3")
            row = cur.fetchone()
            self.assertIsNotNone(row["t"])
            self.assertIsNotNone(row["v1"])
            self.assertIsNotNone(row["v2"])
            self.assertIsNotNone(row["v3"])
            cur.execute(
                "SELECT category_checks, category_mentions, branded_checks, branded_mentions, "
                "owned_url_citations, blockers, active.aeo_probe_failed, active.brain_json_ld_count "
                "FROM v_site_geo_readiness active JOIN sites s USING (site_id) WHERE s.domain = 'boostrank.net'"
            )
            b = cur.fetchone()
        self.assertIsNotNone(b)
        self.assertGreaterEqual(int(b["branded_checks"]), 0)
        self.assertEqual(int(b["branded_mentions"]), int(b["branded_checks"]))  # branded probes cite the brand
        blockers = list(b["blockers"] or [])
        # Deterministic blockers for the live site state: no pricing/comparison/faq hub URLs and
        # category probes without owned-URL citations. Probe/schema flags are state-dependent
        # (they clear once a fresh WF03 AEO probe succeeds and/or the synced site has no JSON-LD).
        self.assertIn("hub_urls_missing", blockers)
        self.assertIn("no_owned_url_cited", blockers)
        if b["aeo_probe_failed"]:
            self.assertIn("aeo_probe_unverified", blockers)
            if int(b["brain_json_ld_count"] or 0) > 0:
                self.assertIn("schema_live_vs_brain_mismatch", blockers)
        self.assertIn("brain_json_ld_count", b.keys())


class Rule5KeywordMappingTests(unittest.TestCase):
    def _map(self, keywords):
        res = correlate.map_keywords(site_id=VONDERA, keywords=keywords)
        self.assertIsNotNone(res)
        return {r["keyword"]: r for r in res["results"]}

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_arabic_match_and_separated_variant_map_to_pricing(self):
        got = self._map(["اسعار فونديرا", "الباقات والاسعار - فونديرا"])
        r1 = got["اسعار فونديرا"]
        self.assertEqual(r1["action"], "refresh")
        self.assertTrue(r1["target_url"].endswith("/pricing"), r1["target_url"])
        self.assertEqual(r1["normalized"], "اسعار فونديرا")
        r2 = got["الباقات والاسعار - فونديرا"]
        self.assertEqual(r2["action"], "refresh")
        self.assertTrue(r2["target_url"].endswith("/pricing"), r2["target_url"])
        self.assertGreaterEqual(r2["matches"][0]["token_overlap"], 0.67)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_arabic_comparison_maps_to_vs_salla(self):
        got = self._map(["مقارنة سلة وفونديرا"])
        r = got["مقارنة سلة وفونديرا"]
        self.assertEqual(r["action"], "refresh")
        self.assertTrue(r["target_url"].endswith("/vs/salla"), r["target_url"])

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_english_match_maps_to_brand(self):
        got = self._map(["vondera brand"])
        r = got["vondera brand"]
        self.assertEqual(r["action"], "refresh")
        self.assertTrue(r["target_url"].endswith("/brand"), r["target_url"])
        self.assertTrue(r["matches"][0]["title_contains"])

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_unrelated_topic_returns_new_page(self):
        got = self._map(["best pizza recipe in cairo", "how to choose ecommerce platform egypt"])
        for kw, r in got.items():
            self.assertEqual(r["action"], "new_page", f"{kw}: {r}")
            self.assertIsNone(r["target_url"])
            self.assertIn(r["suggested_hub"], ("blog", "pricing", "comparison", "faq"))

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_llms_txt_excluded_from_matches(self):
        got = self._map(["llms.txt"])
        r = got["llms.txt"]
        self.assertEqual(r["action"], "new_page")
        for m in r["matches"]:
            self.assertNotIn("llms.txt", (m["url"] or "").lower())
            self.assertNotIn("llms.txt", (m["slug"] or "").lower())

    def test_search_text_norm_trigram_index_plan(self):
        with store.transaction() as cur:
            cur.execute("SET enable_seqscan = off")
            cur.execute("EXPLAIN SELECT url FROM site_brain_items WHERE search_text_norm LIKE '%اسعار فونديرا%'")
            plan_like = " ".join(str(list(r.values())[0]) for r in cur.fetchall())
            self.assertIn("idx_site_brain_search_text_norm_trgm", plan_like)
            cur.execute("EXPLAIN SELECT url FROM site_brain_items WHERE 'اسعار فونديرا' <% search_text_norm")
            plan_word = " ".join(str(list(r.values())[0]) for r in cur.fetchall())
            self.assertIn("idx_site_brain_search_text_norm_trgm", plan_word)


class SplitStateTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_openaeo_snapshot_insert_leaves_plans_untouched(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n, (SELECT plan_id::text FROM technical_seo_plans WHERE site_id = %s::uuid "
                "ORDER BY created_at DESC, plan_id DESC LIMIT 1) AS latest FROM technical_seo_plans WHERE site_id = %s::uuid",
                (VONDERA, VONDERA),
            )
            before = dict(cur.fetchone())
        sample_report = {
            "domain": "vondera.app",
            "homepage": {"status": 200, "final_url": "https://www.vondera.app/", "raw_html_text_chars": 12000},
            "crawler_fetch": {"GPTBot": {"status": 200, "challenged": False}},
            "problems": [],
            "unverified_probes": [],
            "could_not_fetch": [],
        }
        snap_id = correlate.save_audit_snapshot(
            VONDERA, "live_openaeo", sample_report, correlate.compact_openaeo_summary(sample_report)
        )
        try:
            with store.transaction() as cur:
                cur.execute(
                    "SELECT COUNT(*) AS n, (SELECT plan_id::text FROM technical_seo_plans WHERE site_id = %s::uuid "
                    "ORDER BY created_at DESC, plan_id DESC LIMIT 1) AS latest FROM technical_seo_plans WHERE site_id = %s::uuid",
                    (VONDERA, VONDERA),
                )
                after = dict(cur.fetchone())
                cur.execute("SELECT source, summary FROM site_audit_snapshots WHERE audit_snapshot_id = %s::uuid", (snap_id,))
                snap = cur.fetchone()
            self.assertEqual(before["n"], after["n"])
            self.assertEqual(before["latest"], after["latest"])
            self.assertEqual(snap["source"], "live_openaeo")
            self.assertEqual(snap["summary"]["aeo_surface_score"], 100.0)
            with store.transaction() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM site_audit_snapshots WHERE site_id = %s::uuid", (VONDERA,))
                self.assertGreaterEqual(int(cur.fetchone()["n"]), 1)
        finally:
            with store.transaction() as cur:
                cur.execute("DELETE FROM site_audit_snapshots WHERE audit_snapshot_id = %s::uuid", (snap_id,))

    def test_openaeo_surface_score(self):
        valid = {"homepage": {"status": 200, "raw_html_text_chars": 12000}, "crawler_fetch": {"GPTBot": {"status": 200}}, "problems": []}
        self.assertEqual(correlate.openaeo_surface_score(valid), 100.0)
        self.assertIsNone(correlate.openaeo_surface_score({"homepage": {"status": "unverified"}, "problems": []}))
        self.assertLess(correlate.openaeo_surface_score({
            **valid, "problems": ["a", "b", "c"], "unverified_probes": [{"x": 1}], "could_not_fetch": ["u"]
        }), 100.0)
        self.assertIsNone(correlate.openaeo_surface_score({"homepage": {"status": 200, "raw_html_text_chars": 0}, "crawler_fetch": {}}))

    def test_app_and_keyword_research_wiring(self):
        app_src = (ROOT / "worker" / "app.py").read_text(encoding="utf-8")
        self.assertIn('"/site/health"', app_src)
        self.assertIn('"/site/audit/latest"', app_src)
        self.assertIn('"/keywords/map-existing"', app_src)
        self.assertIn('correlate.save_audit_snapshot(site_id, "live_aeo"', app_src)
        self.assertIn('correlate.save_audit_snapshot(snapshot_site_id, "live_openaeo"', app_src)
        self.assertIn('report["aeo_surface_score"]', app_src)
        self.assertIn('report["unified_score"]', app_src)
        kr_src = (ROOT / "worker" / "keyword_research.py").read_text(encoding="utf-8")
        self.assertIn('item["page_match"]', kr_src)
        self.assertIn("correlate.map_keywords", kr_src)


class MigrationAndApiTests(unittest.TestCase):
    def test_migration_016_objects_and_grants(self):
        sql = MIG016.read_text(encoding="utf-8")
        for needle in (
            "CREATE TABLE IF NOT EXISTS site_audit_snapshots",
            "CHECK (source IN ('live_openaeo', 'live_aeo', 'weekly_plan'))",
            "CREATE OR REPLACE VIEW v_site_health_signals",
            "CREATE OR REPLACE VIEW v_site_geo_readiness",
            "CREATE OR REPLACE VIEW v_site_search_readiness",
            "GRANT SELECT, INSERT ON site_audit_snapshots TO seo_app",
            "GRANT SELECT ON v_site_health_signals, v_site_geo_readiness, v_site_search_readiness TO seo_app",
            "TO seo_worker",
        ):
            self.assertIn(needle, sql)
        with store.transaction() as cur:
            cur.execute(
                "SELECT has_table_privilege('seo_app', 'site_audit_snapshots', 'SELECT') AS a1, "
                "has_table_privilege('seo_app', 'site_audit_snapshots', 'INSERT') AS a2, "
                "has_table_privilege('seo_worker', 'site_audit_snapshots', 'INSERT') AS w1, "
                "has_table_privilege('seo_worker', 'v_site_health_signals', 'SELECT') AS w2, "
                "has_table_privilege('seo_app', 'v_site_geo_readiness', 'SELECT') AS a3, "
                "has_table_privilege('seo_app', 'v_site_search_readiness', 'SELECT') AS a4"
            )
            row = cur.fetchone()
        self.assertTrue(all(bool(row[k]) for k in row.keys()), dict(row))

    def test_compose_preserves_guards_and_mounts_mig_016(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:5678:5678", text)
        self.assertIn("N8N_WEBHOOK_URL: ${WEBHOOK_URL}", text)
        self.assertIn("16_mig_013.sql", text)
        self.assertIn("17_mig_014.sql", text)
        self.assertIn("18_mig_015.sql", text)
        self.assertIn("19_mig_016.sql", text)
        self.assertIn("../db/migrations/016_correlation_and_health.sql:/docker-entrypoint-initdb.d/19_mig_016.sql:ro", text)
        self.assertNotIn("N8N_BLOCK_ENV_ACCESS_IN_NODE", text)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_live_vondera_health_via_correlate(self):
        health = correlate.compute_site_health(domain="vondera.app")
        self.assertIsNotNone(health)
        h = health["health"]
        self.assertLessEqual(h["unified_score"], 59.0)
        self.assertTrue(any(re.match(r"LCP \d+ ms > 4000 ms", str(b)) for b in h["blockers"]), h["blockers"])
        self.assertIn("geo_readiness", health)
        self.assertIn("rules_status", health)
        self.assertIn("rule3_gsc", health["rules_status"])
        self.assertIn("rule4_ga4", health["rules_status"])
        self.assertIn("category_checks", health["geo_readiness"])
        self.assertEqual(health["search_readiness"]["global_google_fallback_enabled"],
                         correlate.allow_global_google_fallback())
        snaps = correlate.latest_audit_snapshots(domain="vondera.app")
        self.assertIsNotNone(snaps)
        self.assertIn("snapshots", snaps)

    def test_readme_has_verified_mermaid_and_dead_markers(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("```mermaid", readme)
        self.assertIn("flowchart TB", readme)
        self.assertIn("correlate.py", readme)
        self.assertIn("worker/", readme)
        self.assertIn("site_audit_snapshots", readme)
        self.assertIn("v_site_health_signals", readme)
        self.assertIn("v_site_geo_readiness", readme)
        self.assertIn("v_site_search_readiness", readme)
        for dead in ("gsc_url_inspection.py", "snapshot_rollback.py", "webp_media.py"):
            self.assertNotIn(dead, readme)
            self.assertFalse((ROOT / "adapters" / "shared" / dead).exists(), dead)
        self.assertIn("subdomains.py (LIVE)", readme)
        self.assertIn("All six adapters are wired into the worker", readme)
        self.assertNotIn("standalone stubs that are not called", readme)
        self.assertIn("n8n DB", readme)
        self.assertNotIn("WebP media optimization", readme)


class SubdomainsSmokeTests(unittest.TestCase):
    def test_normalize_root_and_add_host(self):
        self.assertEqual(sub._normalize_root("https://www.Vondera.app/pricing?x=1"), "vondera.app")
        hosts: set[str] = set()
        saw_wc = sub._add_host(hosts, "*.vondera.app\nshop.vondera.app\nwww.vondera.app\nvondera.app\nblog.vondera.app", "vondera.app")
        self.assertTrue(saw_wc)
        self.assertEqual(hosts, {"shop.vondera.app", "blog.vondera.app"})

    def test_noise_prefix_and_response_signature(self):
        self.assertTrue(sub._is_noise_subdomain("mail.vondera.app", "vondera.app"))
        self.assertTrue(sub._is_noise_subdomain("_dmarc.vondera.app", "vondera.app"))
        self.assertFalse(sub._is_noise_subdomain("shop.vondera.app", "vondera.app"))
        sig1 = sub._response_signature(200, "<html>  hello   world  </html>")
        sig2 = sub._response_signature(200, "<html> hello world </html>")
        self.assertEqual(sig1, sig2)
        self.assertEqual(len(sig1), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
