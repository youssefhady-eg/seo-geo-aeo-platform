"""Batch 5 regression tests: zero $env in workflows, platform-admin alert scoping,
WF03 CWV evidence/INP bands, WF05 GEO run dedupe, WF09 search_text_norm + evidence prompt,
migration 015 parity, store normalization parity.

Run inside the worker container:  python tests/test_batch5_hardening.py
"""
from __future__ import annotations

import json
import sys
import unittest
import os
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF_DIR = ROOT / "n8n-workflows"
COMPOSE = ROOT / "infra" / "docker-compose.yml"
MIG015 = ROOT / "db" / "migrations" / "015_platform_admin_geo_runs_search_norm.sql"
SITE_VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
SITE_BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"
ADMIN_CHAT = "100000001"
ADMIN_UID = "e88611fd-e48f-4017-87c5-585e2f3f0428"


def _wf(name: str) -> dict:
    return json.loads((WF_DIR / name).read_text(encoding="utf-8"))


def _node(name: str, node_name: str) -> dict:
    return next(n for n in _wf(name)["nodes"] if n["name"] == node_name)


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


class EnvSweepTests(unittest.TestCase):
    def test_zero_env_references_in_all_workflows(self):
        bad = []
        for f in sorted(WF_DIR.glob("*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))
            for n in d["nodes"]:
                blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
                for needle in ("$env", "process.env", "env["):
                    if needle in blob:
                        bad.append(f"{f.name}::{n['name']} -> {needle}")
        self.assertEqual(bad, [], f"unauthorized env references: {bad}")

    def test_wf04_sync_daily_metrics_uses_worker_auth_credential(self):
        n = _node("04_daily_alerts_site_guard.json", "Sync Daily Search Metrics")
        p = n["parameters"]
        self.assertEqual(p.get("authentication"), "genericCredentialType")
        self.assertEqual(p.get("genericAuthType"), "httpHeaderAuth")
        self.assertIn("httpHeaderAuth", n.get("credentials") or {})
        self.assertIn("<WORKER_AUTH_CREDENTIAL_ID>", json.dumps(n["credentials"]))
        hdr = json.dumps(p.get("headerParameters") or {})
        self.assertNotIn("Authorization", hdr)
        self.assertNotIn("Bearer", hdr)

    def test_compose_keeps_loopback_and_webhook_url(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:5678:5678", text)
        self.assertIn("N8N_WEBHOOK_URL: ${WEBHOOK_URL}", text)
        self.assertNotIn("N8N_BLOCK_ENV_ACCESS_IN_NODE", text)


class PlatformAdminScopeTests(unittest.TestCase):
    def test_wf99_wf10_resolve_admin_chat_uses_platform_admin_flag(self):
        for fname in ("99_global_error_handler.json", "10_reconcile_stuck_items.json"):
            q = _node(fname, "Resolve Admin Chat")["parameters"]["query"]
            self.assertIn("is_platform_admin", q)
            self.assertNotIn("role IN", q)

    def test_db_admin_lookup_excludes_external_tenant_owner(self):
        import psycopg2

        raw_q = _node("99_global_error_handler.json", "Resolve Admin Chat")["parameters"]["query"].rstrip(";")
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            admin_tenant = str(uuid.uuid4())
            admin_uid = str(uuid.uuid4())
            external_tenant = str(uuid.uuid4())
            external_uid = str(uuid.uuid4())
            external_tg = 100000002
            cur.execute(
                "INSERT INTO tenants (tenant_id, name, plan_tier) VALUES (%s::uuid, 'Synthetic Platform Admin', 'agency')",
                (admin_tenant,),
            )
            cur.execute(
                "INSERT INTO users (user_id, tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin, created_at) "
                "VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'admin', TRUE, TRUE, '1970-01-01')",
                (admin_uid, admin_tenant, int(ADMIN_CHAT), int(ADMIN_CHAT), "admin-fixture@example.test"),
            )
            cur.execute(raw_q)
            self.assertEqual(str(cur.fetchone()[0]), ADMIN_CHAT)

            cur.execute(
                "INSERT INTO tenants (tenant_id, name, plan_tier) VALUES (%s::uuid, 'External Client', 'agency')",
                (external_tenant,),
            )
            cur.execute(
                "INSERT INTO users (user_id, tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin, created_at) "
                "VALUES (%s::uuid, %s::uuid, %s, %s, %s, 'owner', TRUE, FALSE, '2020-01-01')",
                (external_uid, external_tenant, external_tg, external_tg, "ext@client.example"),
            )
            cur.execute(raw_q)
            self.assertEqual(str(cur.fetchone()[0]), ADMIN_CHAT, "external tenant owner must never receive platform alerts")
            cur.execute("SELECT telegram_user_id::text FROM users WHERE is_platform_admin")
            admins = {r[0] for r in cur.fetchall()}
            self.assertIn(ADMIN_CHAT, admins)
            self.assertNotIn(str(external_tg), admins)
            conn.rollback()


class Migration015Tests(unittest.TestCase):
    def test_migration_file_and_compose_mount(self):
        self.assertTrue(MIG015.exists())
        text = MIG015.read_text(encoding="utf-8")
        self.assertIn("is_platform_admin", text)
        self.assertIn("run_id", text)
        self.assertIn("search_text_norm", text)
        compose = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("015_platform_admin_geo_runs_search_norm.sql:/docker-entrypoint-initdb.d/18_mig_015.sql", compose)

    def test_schema_objects_and_backfill_parity(self):
        import psycopg2

        with psycopg2.connect("") as conn, conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='users' AND column_name='is_platform_admin'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='geo_citation_checks' AND column_name='run_id'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='site_brain_items' AND column_name='search_text_norm'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT indexname FROM pg_indexes WHERE tablename='site_brain_items' AND indexname='idx_site_brain_search_text_norm_trgm'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT COUNT(*) FROM site_brain_items WHERE search_text_norm IS DISTINCT FROM translate(lower(COALESCE(search_text, '')), 'أإآةى', 'اااهي')")
            self.assertEqual(cur.fetchone()[0], 0, "search_text_norm backfill must match SQL normalization")
            cur.execute("SELECT COUNT(*) FROM site_brain_items WHERE search_text_norm IS NULL")
            self.assertEqual(cur.fetchone()[0], 0)

    def test_store_norm_ar_matches_sql(self):
        import psycopg2
        from worker.store import _norm_ar

        samples = ["أسعار باقات فونديرا", "منصة تجارة إلكترونية في مصر", "إعلانات وإدارة", "خطة SEO متكاملة", "مُستخدَم"]
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            for s in samples:
                cur.execute("SELECT translate(lower(%s), 'أإآةى', 'اااهي')", (s,))
                self.assertEqual(_norm_ar(s.lower()), cur.fetchone()[0], s)


class WF03EvidenceTests(unittest.TestCase):
    def test_merge_extracts_diagnostics_and_bands(self):
        js = _node("03_weekly_audit_cwv_geo_aeo.json", "Merge CWV & AEO Findings")["parameters"]["jsCode"]
        for needle in ("largest-contentful-paint-element", "server-response-time", "total-blocking-time",
                       "cwv_evidence", "cwvMetrics", "cwvItems", "crux_inp_ni", "200-500 ms", "> 500 ms",
                       "lcp_element", "ttfb_ms", "cwv_evidence: cwvEvidence"):
            self.assertIn(needle, js, needle)
        # INP 200-500 ms must be P2, >500 ms P1
        self.assertIn("cruxInp > 500) cwvItems.push({ code: 'crux_inp_poor', metric: 'inp', priority: 'P1'", js)
        self.assertIn("cruxInp >= 200) cwvItems.push({ code: 'crux_inp_ni', metric: 'inp', priority: 'P2'", js)

    def test_format_merges_evidence_and_persists_it(self):
        js = _node("03_weekly_audit_cwv_geo_aeo.json", "Format & Chunk Technical Plan")["parameters"]["jsCode"]
        for needle in ("cwv_evidence", "evidenceBlock", "plan_json: JSON.stringify({ ...plan, evidence: evidenceBlock })",
                       "Measured CWV evidence:", "Measured evidence:", "metricExact"):
            self.assertIn(needle, js, needle)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_save_weekly_audit_writes_run_id(self):
        import psycopg2

        n = _node("03_weekly_audit_cwv_geo_aeo.json", "Save Weekly Audit")
        q = n["parameters"]["query"]
        repl = n["parameters"]["options"]["queryReplacement"]
        self.assertIn("run_id", q)
        self.assertIn("$15", q)
        self.assertIn("String($execution.id)", repl)
        probes = json.dumps([{"query_text": "test category probe", "query_type": "category", "probe_status": "ok",
                               "brand_mentioned": False, "cited_urls": [], "total_results": 0}])
        params = (SITE_VONDERA, 65, 5411, 0.0248, 100, json.dumps({"test": True}), "weekly", "<b>t</b>",
                  json.dumps({"p0_critical": [], "p1_high": [], "p2_medium": []}), 0, 0, 0, "{}", probes, "run-b5-test-1")
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b5_save(uuid, int, int, numeric, int, jsonb, text, text, jsonb, int, int, int, jsonb, jsonb, text) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE b5_save(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", params)
            cur.fetchone()
            cur.execute("SELECT run_id FROM geo_citation_checks WHERE query_text = 'test category probe' ORDER BY checked_at DESC LIMIT 1")
            self.assertEqual(cur.fetchone()[0], "run-b5-test-1")
            cur.execute("DEALLOCATE ALL")
            conn.rollback()

    def test_geo_market_lexicon_and_non_brand(self):
        js = _node("03_weekly_audit_cwv_geo_aeo.json", "GEO Citation Probes")["parameters"]["jsCode"]
        self.assertIn("COUNTRY_LEXICON", js)
        self.assertIn("detectCountry(lang)", js)
        self.assertIn("http://searxng:8080", js)
        self.assertIn("hasBrand(q)", js)


class WF05GeoDedupeTests(unittest.TestCase):
    def test_query_uses_deduped_geo_latest(self):
        q = _node("05_monthly_client_report.json", "Aggregate Monthly Outcomes")["parameters"]["query"]
        self.assertIn("geo_dedup AS", q)
        self.assertIn("geo_run_rank AS", q)
        self.assertIn("ROW_NUMBER() OVER (PARTITION BY site_id, day_utc", q)
        self.assertIn("geo_latest", q)
        self.assertNotIn("FROM geo_citation_checks g WHERE", q)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_aggregate_counts_latest_run_only(self):
        import psycopg2

        q = _node("05_monthly_client_report.json", "Aggregate Monthly Outcomes")["parameters"]["query"].rstrip(";")
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b5_agg AS " + q)
            cur.execute("EXECUTE b5_agg")
            cols = [c.name for c in cur.description]
            rows = {dict(zip(cols, r))["domain"]: dict(zip(cols, r)) for r in cur.fetchall()}
            cur.execute("DEALLOCATE ALL")
            # expected: latest run per site per UTC day only
            for domain, site_id in (("vondera.app", SITE_VONDERA), ("boostrank.net", SITE_BOOSTRANK)):
                cur.execute(
                    """
                    WITH runs AS (
                      SELECT COALESCE(run_id, 'legacy:' || EXTRACT(EPOCH FROM checked_at)::text) AS rk,
                             MAX(checked_at) AS run_at,
                             (checked_at AT TIME ZONE 'UTC')::date AS d
                      FROM geo_citation_checks
                      WHERE site_id = %s::uuid AND probe_status = 'ok' AND checked_at >= NOW() - INTERVAL '30 days'
                      GROUP BY 1, 3
                    ),
                    latest AS (
                      SELECT DISTINCT ON (d) d, rk FROM runs ORDER BY d, run_at DESC
                    )
                    SELECT COUNT(*) FILTER (WHERE COALESCE(g.query_type, 'category') = 'category') AS probes,
                           COUNT(*) FILTER (WHERE COALESCE(g.query_type, 'category') = 'category' AND g.brand_mentioned) AS mentions
                    FROM geo_citation_checks g
                    JOIN latest l
                      ON l.d = (g.checked_at AT TIME ZONE 'UTC')::date
                     AND l.rk = COALESCE(g.run_id, 'legacy:' || EXTRACT(EPOCH FROM g.checked_at)::text)
                    WHERE g.site_id = %s::uuid AND g.probe_status = 'ok' AND g.checked_at >= NOW() - INTERVAL '30 days'
                    """,
                    (site_id, site_id),
                )
                exp_probes, exp_mentions = cur.fetchone()
                row = rows[domain]
                self.assertEqual(row["geo_checks_30d"], exp_probes, f"{domain} deduped probes")
                self.assertEqual(row["geo_mentions_30d"], exp_mentions, f"{domain} deduped mentions")
                # raw count over the same 30-day window (no dedupe) must be >= deduped, and strictly greater when
                # multiple runs exist on the same UTC day (stacked same-day runs must not double count)
                cur.execute(
                    "SELECT COUNT(*) FROM geo_citation_checks WHERE site_id = %s::uuid AND probe_status = 'ok' "
                    "AND COALESCE(query_type, 'category') = 'category' AND checked_at >= NOW() - INTERVAL '30 days'",
                    (site_id,),
                )
                raw_30d = cur.fetchone()[0]
                self.assertGreaterEqual(raw_30d, row["geo_checks_30d"])
                cur.execute(
                    "SELECT COUNT(DISTINCT COALESCE(run_id, 'legacy:' || EXTRACT(EPOCH FROM checked_at)::text) || '|' || (checked_at AT TIME ZONE 'UTC')::date) "
                    "FROM geo_citation_checks WHERE site_id = %s::uuid AND probe_status = 'ok' "
                    "AND COALESCE(query_type, 'category') = 'category' AND checked_at >= NOW() - INTERVAL '30 days'",
                    (site_id,),
                )
                runs_30d = cur.fetchone()[0]
                if runs_30d > 1 and raw_30d > exp_probes:
                    self.assertLess(row["geo_checks_30d"], raw_30d, f"{domain} stacked runs must be deduped to latest per day")


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class WF09PrecisionTests(unittest.TestCase):
    def test_qa_sql_uses_search_text_norm_and_evidence(self):
        import psycopg2

        q = _node("09_telegram_site_brain_chat.json", "Load Site Brain Q&A Context")["parameters"]["query"]
        self.assertIn("i.search_text_norm", q)
        self.assertIn("p.plan_json->'evidence' AS evidence", q)
        self.assertNotIn("translate(LOWER(COALESCE(i.search_text, '')), 'أإآةى', 'اااهي') AS nb", q)
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b5_qa(uuid, text, text) AS " + q.strip().rstrip(";"))
            cur.execute("EXECUTE b5_qa(%s, %s, %s)", (ADMIN_UID, "vondera.app", "اسعار,فونديرا,seo,plan"))
            cols = [c.name for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute("DEALLOCATE ALL")
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(r["domain"] == "vondera.app" for r in rows))
        self.assertTrue(any("/pricing" in (r.get("url") or "") for r in rows), "/pricing must stay in top 10")
        audits = rows[0].get("site_audits") or []
        self.assertTrue(audits)
        self.assertIn("evidence", audits[0]["technical_plan"], "technical_plan payload must expose evidence")

    def test_prompt_has_evidence_grounding_and_single_plan_rule(self):
        js = _node("09_telegram_site_brain_chat.json", "Build Site Brain Q&A Prompt")["parameters"]["jsCode"]
        for needle in ("Measured CWV evidence", "cite these exact numbers verbatim",
                       "Output the SEO action plan ONCE under a single \"SEO plan\" section at the end",
                       "no fixes inside the issues list", "cite the exact measured number and unit",
                       "Lighthouse lab CLS", "LCP element: ${ev.lcp_element}"):
            self.assertIn(needle, js, needle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
