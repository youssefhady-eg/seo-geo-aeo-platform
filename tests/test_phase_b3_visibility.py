"""Phase B #3 — Visibility / Rank Worker tests (stdlib unittest, zero live network)."""
from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg2
from psycopg2.extras import RealDictCursor

from worker import app as worker_app
from worker import provenance
from worker.bot import commands, composer, models, repo
from worker.visibility import (
    VisibilityQuotaError,
    classify_position_bucket,
    compute_page_hash,
    compute_query_hash,
    gsc_queries,
    normalize_country,
    normalize_device,
    normalize_query,
    reporting,
    searxng_runner,
    targets,
)


def _db_available() -> bool:
    try:
        conn = psycopg2.connect("")
        conn.close()
        return True
    except Exception:
        return False


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str | None = None, headers: dict | None = None):
        import json as _json

        self.status_code = status_code
        self._json = json_data
        if text is not None:
            self.text = text
        elif isinstance(json_data, (dict, list)):
            self.text = _json.dumps(json_data)
        else:
            self.text = ""
        self.headers = headers or {}

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


class PureVisibilityTests(unittest.TestCase):
    def test_normalization_helpers(self):
        self.assertEqual(normalize_query("  أفضل\u200b متجر  إلكتروني "), "افضل متجر الكتروني")
        self.assertEqual(normalize_country("eg"), "EGY")
        self.assertEqual(normalize_country("sa"), "SAU")
        self.assertEqual(normalize_country("usa"), "USA")
        self.assertEqual(normalize_country("xx"), "ZZZ")
        self.assertEqual(normalize_country(None), "ZZZ")
        self.assertEqual(normalize_device("mobile"), "MOBILE")
        self.assertEqual(normalize_device("watch"), "ALL")
        self.assertEqual(classify_position_bucket(1.0), "top_3")
        self.assertEqual(classify_position_bucket(3.0), "top_3")
        self.assertEqual(classify_position_bucket(7.5), "top_10")
        self.assertEqual(classify_position_bucket(15.0), "page_2")
        self.assertEqual(classify_position_bucket(20.1), "beyond_20")
        self.assertEqual(len(compute_query_hash("test query", "en", "eg")), 64)
        self.assertEqual(len(compute_page_hash("https://alpha.example/pricing?utm_source=x")), 64)

    def test_branded_detection_zero_hardcoding(self):
        self.assertEqual(
            targets.classify_query_type("alpha platform pricing", domain="alpha.example"),
            "branded",
        )
        self.assertEqual(
            targets.classify_query_type("مراجعة متجر ألفا", domain="alpha.example", market_json={"aliases": ["ألفا"]}),
            "branded",
        )
        self.assertEqual(
            targets.classify_query_type("best online store software", domain="alpha.example"),
            "non_branded",
        )
        # Word-boundary guard: short stem "top" must not match "laptop"
        self.assertEqual(
            targets.classify_query_type("best laptop deals", domain="top.example"),
            "non_branded",
        )
        self.assertEqual(
            targets.classify_query_type("top official site", domain="top.example"),
            "branded",
        )

    def test_visibility_routes_excluded_from_telegram_and_unauth_health(self):
        for p in models.ALLOWED_WORKER_PATHS:
            self.assertFalse(p.startswith("/visibility"), f"Must not expose {p} to Telegram")
        health = worker_app.health()
        self.assertNotIn("visibility", health)
        self.assertNotIn("gsc", health)
        self.assertNotIn("searxng", health)

    def test_compose_mounts_and_guards(self):
        txt = (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertEqual(txt.count("127.0.0.1:5678:5678"), 1)
        self.assertEqual(txt.count("N8N_WEBHOOK_URL: ${WEBHOOK_URL}"), 1)
        self.assertEqual(txt.count("21_mig_018_bot_state.sql:ro"), 1)
        self.assertEqual(txt.count("22_mig_019_data_provenance_quota.sql:ro"), 1)
        self.assertEqual(txt.count("23_mig_020_backlink_index.sql:ro"), 1)
        self.assertEqual(txt.count("24_mig_021_visibility_rank.sql:ro"), 1)
        self.assertEqual(txt.count("SEARXNG_URL: ${SEARXNG_URL:-http://searxng:8080}"), 1)
        self.assertEqual(txt.count("N8N_BLOCK_ENV_ACCESS_IN_NODE"), 0)
        self.assertIn("../data/backlinks:/data/backlinks:ro", txt)

    def test_cmd_health_and_composer_render_authoritative_vs_proxy(self):
        vis = {
            "gsc": {"queries_count": 42, "weighted_position": 8.4, "top_10_count": 15, "reliability": "authoritative"},
            "searxng_proxy": {"proxy_snapshots": 10, "site_found_count": 6, "visibility_rate_pct": 60.0, "reliability": "proxy"},
        }
        en = composer.format_health_report({"domain": "alpha.example", "health": {}, "visibility_summary": vis}, lang="en")
        ar = composer.format_health_report({"domain": "alpha.example", "health": {}, "visibility_summary": vis}, lang="ar")
        self.assertIn("GSC Visibility [authoritative]: <b>42</b>", en)
        self.assertIn("SearXNG Visibility [proxy, not Google rank]: <b>60.0%</b> (6/10 queries)", en)
        self.assertIn("ظهور GSC [authoritative]", ar)
        self.assertIn("ظهور SearXNG [proxy، ليس ترتيب جوجل]", ar)

        ctx = {
            "domain": "alpha.example",
            "visibility_summary": vis,
            "site_brain_count": 0,
            "findings": [],
        }
        fact = composer.site_fact_summary(ctx, ["health"])
        self.assertEqual(fact["visibility"]["gsc"]["reliability"], "authoritative")
        self.assertEqual(fact["visibility"]["searxng_proxy"]["reliability"], "proxy")

    def test_fastapi_auth_validation_and_404(self):
        from fastapi.testclient import TestClient

        client = TestClient(worker_app.app)
        sid = str(uuid.uuid4())
        # Missing token -> 401/403
        r = client.get(f"/visibility/site/{sid}/summary")
        self.assertIn(r.status_code, (401, 403))

        tok = "test-worker-token-0123456789abcdef"
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": tok}):
            hdr = {"Authorization": f"Bearer {tok}"}
            with mock.patch("worker.store.load_site", return_value=None):
                self.assertEqual(client.get(f"/visibility/site/{sid}/summary", headers=hdr).status_code, 404)
            fake_site = {"tenant_id": str(uuid.uuid4()), "domain": "alpha.example"}
            with mock.patch("worker.store.load_site", return_value=fake_site):
                # Invalid sort -> 422
                r_sort = client.get(f"/visibility/site/{sid}/gsc-queries?sort=drop_table", headers=hdr)
                self.assertEqual(r_sort.status_code, 422)
                # Invalid SearXNG engine -> 422
                r_eng = client.post("/visibility/searxng/run", json={"site_id": sid, "engines": ["google"]}, headers=hdr)
                self.assertEqual(r_eng.status_code, 422)
                # First-slot quota denial -> 429
                with mock.patch(
                    "worker.visibility.gsc_queries.sync_gsc_query_positions",
                    side_effect=VisibilityQuotaError(429, "quota_exceeded", source_key="gsc_query_analytics"),
                ):
                    r_q = client.post("/visibility/gsc/sync", json={"site_id": sid}, headers=hdr)
                    self.assertEqual(r_q.status_code, 429)


@unittest.skipUnless(_db_available(), "Postgres not available")
class VisibilityDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect("")
        self.conn.autocommit = False
        self.tid_a = str(uuid.uuid4())
        self.tid_b = str(uuid.uuid4())
        self.sid_a = str(uuid.uuid4())
        self.sid_b = str(uuid.uuid4())
        self.dom_a = f"syn-{self.sid_a[:8]}.example"
        self.dom_b = f"syn-{self.sid_b[:8]}.example"
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s::uuid, %s), (%s::uuid, %s)",
                (self.tid_a, "Syn Vis Tenant A", self.tid_b, "Syn Vis Tenant B"),
            )
            cur.execute(
                "INSERT INTO sites (site_id, tenant_id, domain, platform_adapter, telegram_approval_chat_id, is_active) "
                "VALUES (%s::uuid, %s::uuid, %s, 'custom', 900003001, TRUE), "
                "(%s::uuid, %s::uuid, %s, 'custom', 900003002, TRUE)",
                (self.sid_a, self.tid_a, self.dom_a, self.sid_b, self.tid_b, self.dom_b),
            )
        self.site_a = {
            "tenant_id": self.tid_a,
            "domain": self.dom_a,
            "canonical_host": self.dom_a,
            "market_json": {"country": "eg", "language": "en", "aliases": ["synbrand"]},
            "gsc_property": f"sc-domain:{self.dom_a}",
            "credentials": {},
        }

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    def test_migration_021_privileges_and_checks(self):
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schema_migration_markers WHERE name = '021_visibility_rank'")
            self.assertIsNotNone(cur.fetchone())
            cur.execute("SELECT is_active FROM data_sources WHERE source_key = 'openserp'")
            self.assertFalse(cur.fetchone()["is_active"])
            for tbl in ("visibility_targets", "gsc_query_positions", "geo_visibility_snapshots", "serp_rankings"):
                cur.execute(
                    "SELECT has_table_privilege('seo_worker', %s, 'INSERT') AS w_ins, "
                    "has_table_privilege('seo_app', %s, 'SELECT') AS a_sel, "
                    "has_table_privilege('seo_app', %s, 'INSERT') AS a_ins, "
                    "has_table_privilege('public', %s, 'SELECT') AS pub_sel",
                    (tbl, tbl, tbl, tbl),
                )
                p = cur.fetchone()
                self.assertTrue(p["w_ins"])
                self.assertTrue(p["a_sel"])
                self.assertFalse(p["a_ins"])
                self.assertFalse(p["pub_sel"])
            # Cross-column CHECK must reject status='ok' + reliability_label='unverified'
            cur.execute("SAVEPOINT chk_sp")
            with self.assertRaises(psycopg2.errors.CheckViolation):
                cur.execute(
                    """
                    INSERT INTO geo_visibility_snapshots (
                        tenant_id, site_id, run_id, source_key, query_text, query_hash,
                        status, reliability_label
                    ) VALUES (%s::uuid, %s::uuid, 'r1', 'searxng_visibility', 'q', %s, 'ok', 'unverified')
                    """,
                    (self.tid_a, self.sid_a, "a" * 64),
                )
            cur.execute("ROLLBACK TO SAVEPOINT chk_sp")
            cur.execute("RELEASE SAVEPOINT chk_sp")

    def test_gsc_sync_errors_sanitization_and_query_norm_feedback(self):
        # 1) Unset creds -> skipped
        with mock.patch("worker.search_connectors.google_token", return_value=(None, "none", "google_oauth_unset")):
            r_skip = gsc_queries.sync_gsc_query_positions(self.sid_a, self.site_a, conn=self.conn)
        self.assertEqual(r_skip["status"], "skipped")

        # 2) OAuth error -> blocked / gsc_query_oauth_expired
        with mock.patch("worker.search_connectors.google_token", return_value=(None, "site", "oauth_error:HTTPStatusError")):
            r_blk = gsc_queries.sync_gsc_query_positions(self.sid_a, self.site_a, conn=self.conn)
        self.assertEqual(r_blk["status"], "blocked")

        # 3) Global fallback host mismatch -> skipped
        with mock.patch("worker.search_connectors.google_token", return_value=("tok", "global", None)), \
             mock.patch("worker.search_connectors.resolve_gsc_property", return_value=("sc-domain:other.example", "sites_api")):
            r_mm = gsc_queries.sync_gsc_query_positions(self.sid_a, self.site_a, conn=self.conn)
        self.assertEqual(r_mm["reason"], "global_fallback_property_mismatch")

        # Seed a target first with country='EGY' to verify query_norm join matches GSC row with country='USA'
        targets.seed_visibility_targets(
            self.sid_a, self.site_a, sources=["manual"], extra_queries=["best widget tool"], conn=self.conn
        )

        # 4) Successful sync with sensitive URL query param sanitization
        today_str = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=2)).isoformat()
        fake_rows = [
            {
                "keys": [today_str, "best widget tool", f"https://{self.dom_a}/p?token=SECRET123&ok=1", "usa", "mobile"],
                "clicks": 10,
                "impressions": 100,
                "ctr": 0.1,
                "position": 4.2,
            },
            {
                "keys": [today_str, "second query", f"https://{self.dom_a}/q", "egy", "desktop"],
                "clicks": 5,
                "impressions": 50,
                "ctr": 0.1,
                "position": 12.0,
            },
        ]
        with mock.patch("worker.search_connectors.google_token", return_value=("tok", "site", None)), \
             mock.patch("worker.search_connectors.resolve_gsc_property", return_value=(f"sc-domain:{self.dom_a}", "configured")):
            res = gsc_queries.sync_gsc_query_positions(
                self.sid_a,
                self.site_a,
                days=7,
                http_post=lambda *_a, **_kw: _FakeResponse(200, {"rows": fake_rows}),
                conn=self.conn,
            )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["rows_synced"], 2)

        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT page_url, country, device FROM gsc_query_positions WHERE site_id = %s::uuid ORDER BY position ASC", (self.sid_a,))
            rows = cur.fetchall()
            self.assertNotIn("SECRET123", rows[0]["page_url"])
            self.assertEqual(rows[0]["country"], "USA")
            self.assertEqual(rows[0]["device"], "MOBILE")
            cur.execute("SELECT last_gsc_seen_at FROM visibility_targets WHERE site_id = %s::uuid", (self.sid_a,))
            self.assertIsNotNone(cur.fetchone()["last_gsc_seen_at"])

        # Weighted summary math & tenant isolation
        s_a = reporting.get_visibility_summary(self.sid_a, self.tid_a, days=28, conn=self.conn)
        # (4.2*100 + 12.0*50) / 150 = 1020 / 150 = 6.8
        self.assertEqual(s_a["gsc"]["weighted_position"], 6.8)
        self.assertEqual(s_a["gsc"]["weighted_ctr"], 0.1)
        self.assertEqual(s_a["gsc"]["bucket_counts"]["top_10"], 1)
        self.assertEqual(s_a["gsc"]["bucket_counts"]["page_2"], 1)
        # Tenant B sees zero rows
        s_b = reporting.get_visibility_summary(self.sid_a, self.tid_b, days=28, conn=self.conn)
        self.assertEqual(s_b["gsc"]["queries_count"], 0)

    def test_searxng_cache_partial_captcha_redirect_and_unverified_exclusion(self):
        targets.seed_visibility_targets(
            self.sid_a, self.site_a, sources=["manual"],
            extra_queries=["query one", "query two"], conn=self.conn,
        )

        # 1) Partial response on 'query one' only -> status='partial', reliability='proxy', NOT cached
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE visibility_targets SET is_active = (query_text = 'query one'), "
                "priority = CASE WHEN query_text = 'query one' THEN 95 ELSE 80 END "
                "WHERE site_id = %s::uuid",
                (self.sid_a,),
            )
        partial_json = {
            "results": [{"url": f"https://{self.dom_a}/a", "title": "synbrand guide", "content": "hi", "engine": "yahoo", "engines": ["yahoo"]}],
            "unresponsive_engines": [["bing", "timeout"]],
        }
        p_res = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=1,
            http_get=lambda _u: _FakeResponse(200, partial_json),
            conn=self.conn,
        )
        self.assertEqual(p_res["queries_partial"], 1)
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT status, cached_payload FROM source_fetches WHERE site_id = %s::uuid AND source_key = 'searxng_visibility' ORDER BY fetched_at DESC LIMIT 1", (self.sid_a,))
            sf = cur.fetchone()
            self.assertEqual(sf["status"], "ok")
            self.assertIsNone(sf["cached_payload"])

        # 2) Clean OK then cache hit strictly on 'query two'
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE visibility_targets SET is_active = (query_text = 'query two') "
                "WHERE site_id = %s::uuid",
                (self.sid_a,),
            )
        ok_json = {
            "results": [{"url": f"https://{self.dom_a}/b", "title": "synbrand", "content": "review", "engine": "bing", "engines": ["bing", "yahoo"]}],
            "unresponsive_engines": [],
        }
        ok_res = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=1,
            http_get=lambda _u: _FakeResponse(200, ok_json),
            conn=self.conn,
        )
        self.assertEqual(ok_res["queries_ok"], 1)
        self.assertEqual(ok_res["site_found_count"], 1)
        cache_res = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=1,
            http_get=lambda _u: (_ for _ in ()).throw(AssertionError("should hit cache")),
            conn=self.conn,
        )
        self.assertEqual(cache_res["queries_cached"], 1)

        # Reactivate both with explicit priority so 'query one' (95) ALWAYS runs before 'query two' (80)
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE visibility_targets SET is_active = TRUE, "
                "priority = CASE WHEN query_text = 'query one' THEN 95 ELSE 80 END, "
                "last_serp_checked_at = CASE WHEN query_text = 'query one' THEN NULL ELSE NOW() END "
                "WHERE site_id = %s::uuid",
                (self.sid_a,),
            )

        # 3) Empty response {"results": [], "unresponsive_engines": []} on 'query one' -> unverified, NOT cached
        empty_res = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=1, force_refresh=True,
            http_get=lambda _u: _FakeResponse(200, {"results": [], "unresponsive_engines": []}),
            conn=self.conn,
        )
        self.assertEqual(empty_res["queries_unverified"], 1)
        self.assertEqual(empty_res["queries_ok"], 0)

        # 4) Unexpected 3xx redirect on 'query one' -> error/unverified & aborts before 'query two'
        r302 = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=2, force_refresh=True,
            http_get=lambda _u: _FakeResponse(302, None, text="", headers={"location": "http://127.0.0.1/"}),
            conn=self.conn,
        )
        self.assertTrue(r302["aborted"])
        self.assertEqual(r302["queries_unverified"], 1)

        # 5) CAPTCHA in unresponsive_engines on 'query one' -> status='captcha', aborts before 'query two'
        # Backdate earlier snapshots inside this single test transaction so NOW() tie-breaking never picks an older row.
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE geo_visibility_snapshots SET observed_at = NOW() - INTERVAL '10 minutes' "
                "WHERE site_id = %s::uuid",
                (self.sid_a,),
            )
        cap_json = {"results": [], "unresponsive_engines": [["yahoo", "CAPTCHA required"]]}
        rcap = searxng_runner.run_searxng_visibility(
            self.sid_a, self.site_a, limit=2, force_refresh=True,
            http_get=lambda _u: _FakeResponse(200, cap_json),
            conn=self.conn,
        )
        self.assertTrue(rcap["aborted"])
        self.assertEqual(rcap["stopped_reason"], "captcha")
        self.assertEqual(rcap["queries_unverified"], 1)

        # Mixed case (deterministic): 'query two' latest is proxy (site_found=True), 'query one' latest is unverified
        summ_mixed = reporting.get_visibility_summary(self.sid_a, self.tid_a, days=28, conn=self.conn)
        self.assertEqual(summ_mixed["searxng_proxy"]["proxy_snapshots"], 1)
        self.assertEqual(summ_mixed["searxng_proxy"]["unverified_snapshots"], 1)
        self.assertEqual(summ_mixed["searxng_proxy"]["visibility_rate_pct"], 100.0)

        # All-unverified case (deterministic): run CAPTCHA on 'query two' only, with older snapshots backdated
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE geo_visibility_snapshots SET observed_at = NOW() - INTERVAL '5 minutes' "
                "WHERE site_id = %s::uuid AND query_text = 'query two'",
                (self.sid_a,),
            )
            cur.execute(
                "UPDATE visibility_targets SET is_active = (query_text = 'query two') "
                "WHERE site_id = %s::uuid",
                (self.sid_a,),
            )
        with mock.patch("worker.provenance.reserve_quota_slot", return_value={"allowed": True}):
            rcap2 = searxng_runner.run_searxng_visibility(
                self.sid_a, self.site_a, limit=1, force_refresh=True,
                http_get=lambda _u: _FakeResponse(200, cap_json),
                conn=self.conn,
            )
        self.assertTrue(rcap2["aborted"])
        self.assertEqual(rcap2["stopped_reason"], "captcha")
        with self.conn.cursor() as cur:
            cur.execute("UPDATE visibility_targets SET is_active = TRUE WHERE site_id = %s::uuid", (self.sid_a,))

        summ_all_unv = reporting.get_visibility_summary(self.sid_a, self.tid_a, days=28, conn=self.conn)
        self.assertEqual(summ_all_unv["searxng_proxy"]["proxy_snapshots"], 0)
        self.assertEqual(summ_all_unv["searxng_proxy"]["unverified_snapshots"], 2)
        self.assertIsNone(summ_all_unv["searxng_proxy"]["visibility_rate_pct"])

    def test_reserve_quota_fail_closed_and_prune_savepoints(self):
        with mock.patch("worker.provenance.psycopg2.connect", side_effect=RuntimeError("db down")):
            for sk in ("gsc_query_analytics", "searxng_visibility"):
                q = provenance.reserve_quota_slot(sk, tenant_id=self.tid_a, site_id=self.sid_a, global_daily_limit=10, site_daily_limit=5)
                self.assertFalse(q["allowed"])
                self.assertEqual(q["reason"], "quota_check_failed")
        counts = provenance.prune_expired_records(conn=self.conn, batch_limit=10)
        for key in ("gsc_positions_deleted", "visibility_snapshots_deleted", "visibility_targets_deleted"):
            self.assertIn(key, counts)


if __name__ == "__main__":
    unittest.main(verbosity=2)
