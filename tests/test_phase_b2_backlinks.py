"""Phase B #2 — Focused First-Party Backlink Index MVP tests (synthetic fixtures, zero live network)."""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COMPOSE = ROOT / "infra" / "docker-compose.yml"

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None  # type: ignore[assignment]
    RealDictCursor = None  # type: ignore[assignment]

from worker import app as worker_app
from worker import crawl4ai_client, provenance
from worker.backlinks import (
    AUTHORITY_LABEL,
    authority,
    cc_backfill,
    crawler,
    frontier,
    parser,
    verifier,
)
from worker.bot import commands, composer, models, repo
from worker.safe_http import SafeSession


def _db_available() -> bool:
    if psycopg2 is None:
        return False
    try:
        c = psycopg2.connect("")
        c.close()
        return True
    except Exception:
        return False


class PureBacklinkTests(unittest.TestCase):
    def test_compose_mounts_and_guards(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertEqual(text.count("127.0.0.1:5678:5678"), 1)
        self.assertEqual(text.count("N8N_WEBHOOK_URL: ${WEBHOOK_URL}"), 1)
        self.assertEqual(text.count("21_mig_018_bot_state.sql"), 1)
        self.assertEqual(text.count("22_mig_019_data_provenance_quota.sql:ro"), 1)
        self.assertEqual(text.count("23_mig_020_backlink_index.sql:ro"), 1)
        self.assertEqual(text.count("../data/backlinks:/data/backlinks:ro"), 1)
        self.assertEqual(text.count("N8N_BLOCK_ENV_ACCESS_IN_NODE"), 0)

    def test_backlink_routes_excluded_from_telegram_paths(self):
        for p in (
            "/backlinks/seed",
            "/backlinks/crawl/run",
            "/backlinks/verify/run",
            "/backlinks/authority/recompute",
            "/backlinks/site/{site_id}/summary",
        ):
            self.assertNotIn(p, models.ALLOWED_WORKER_PATHS)

    def test_extract_apex_domain_multi_label_cctlds(self):
        self.assertEqual(parser.extract_apex_domain("https://blog.shop.co.uk/a"), "shop.co.uk")
        self.assertEqual(parser.extract_apex_domain("www.brand.com.eg"), "brand.com.eg")
        self.assertEqual(parser.extract_apex_domain("sub.portal.com.sa"), "portal.com.sa")
        self.assertEqual(parser.extract_apex_domain("api.store.com.ae"), "store.com.ae")
        self.assertEqual(parser.extract_apex_domain("news.alpha.example"), "alpha.example")

    def test_normalize_url_preserves_600_chars_and_strips_tracking(self):
        long_path = "/article/" + ("a" * 580)
        url = f"https://WWW.Blog.Example{long_path}?utm_source=x&fbclid=y&keep=1#section"
        norm = parser.normalize_backlink_url(url)
        self.assertGreater(len(norm), 580)
        self.assertLessEqual(len(norm), 1024)
        self.assertNotIn("utm_source", norm)
        self.assertNotIn("fbclid", norm)
        self.assertNotIn("#section", norm)
        self.assertIn("keep=1", norm)
        self.assertTrue(norm.startswith("https://blog.example/article/"))

    def test_parse_links_rel_anchor_img_alt_internal_exclusion(self):
        html = """
        <html lang="ar-EG"><body>
          <a href="https://alpha.example/home" rel="nofollow ugc">My Anchor</a>
          <a href="https://alpha.example/promo" rel="sponsored"><img src="x.png" alt="Logo Alt" /></a>
          <a href="https://alpha.example/dofollow">Direct Link</a>
          <a href="https://ref-blog.com.eg/internal">Internal</a>
        </body></html>
        """
        edges = parser.parse_links(html, "https://ref-blog.com.eg/post", "alpha.example")
        self.assertEqual(len(edges), 3)
        by_target = {e["target_url"]: e for e in edges}
        e1 = by_target["https://alpha.example/home"]
        self.assertTrue(e1["rel_nofollow"])
        self.assertTrue(e1["rel_ugc"])
        self.assertEqual(e1["link_type"], "ugc")
        self.assertEqual(e1["anchor_text"], "My Anchor")
        self.assertEqual(e1["source_language"], "ar")
        self.assertEqual(e1["source_country"], "EG")
        e2 = by_target["https://alpha.example/promo"]
        self.assertEqual(e2["link_type"], "sponsored")
        self.assertEqual(e2["anchor_text"], "Logo Alt")
        e3 = by_target["https://alpha.example/dofollow"]
        self.assertEqual(e3["link_type"], "dofollow")

    def test_cc_reversed_host_and_wat_parser(self):
        self.assertEqual(cc_backfill.decode_reversed_host("com.example.www"), "example.com")
        self.assertEqual(cc_backfill.decode_reversed_host("uk.co.shop.blog"), "shop.co.uk")
        wat = {
            "Envelope": {
                "WARC-Header-Metadata": {"WARC-Target-URI": "https://ref.example/page"},
                "Payload-Metadata": {
                    "HTTP-Response-Metadata": {
                        "HTML-Metadata": {
                            "Links": [
                                {"url": "https://alpha.example/pricing?utm_medium=cc", "text": "See plans", "rel": "nofollow"},
                                {"url": "https://ref.example/about", "text": "Self"},
                            ]
                        }
                    }
                },
            }
        }
        edges = cc_backfill.parse_wat_record(
            wat, target_apex="alpha.example", target_site_id="site-1", snapshot_id="CC-MAIN-2026-10"
        )
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["link_type"], "nofollow")
        self.assertEqual(edges[0]["discovery_source"], "common_crawl_backlinks")
        self.assertEqual(edges[0]["discovery_snapshot"], "CC-MAIN-2026-10")

    def test_edges_path_confinement_and_cross_tenant_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            snap = base / "CC-MAIN-2026-10"
            snap.mkdir()
            sid_a = "11111111-1111-4111-8111-111111111111"
            sid_b = "22222222-2222-4222-8222-222222222222"
            file_a = snap / f"host_edges_{sid_a}.jsonl.gz"
            file_b = snap / f"host_edges_{sid_b}.jsonl.gz"
            with gzip.open(file_a, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"src_apex": "ref.example", "dst_apex": "alpha.example", "snapshot_id": "CC-MAIN-2026-10"}) + "\n")
            with gzip.open(file_b, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"src_apex": "other.example", "dst_apex": "beta.example", "snapshot_id": "CC-MAIN-2026-10"}) + "\n")

            ok_path = authority.validate_edges_path(str(file_a), sid_a, data_dir=str(base))
            edges, snap_id = authority.load_jsonl_gz_edges(ok_path)
            self.assertEqual(edges, [("ref.example", "alpha.example", 1.0)])
            self.assertEqual(snap_id, "CC-MAIN-2026-10")

            # Cross-tenant file basename rejected
            with self.assertRaises(ValueError):
                authority.validate_edges_path(str(file_b), sid_a, data_dir=str(base))
            # Path traversal rejected
            with self.assertRaises(ValueError):
                authority.validate_edges_path(str(snap / ".." / snap.name / file_a.name), sid_a, data_dir=str(base))
            # Wrong extension rejected
            with self.assertRaises(ValueError):
                authority.validate_edges_path(str(snap / f"host_edges_{sid_a}.parquet"), sid_a, data_dir=str(base))

    def test_authority_scoring_sitewide_cap_trust_fallback_and_thresholds(self):
        # Insufficient graph (< 25 nodes) -> NULL
        tiny = authority.compute_domain_authority(
            [("a.example", "target.example", 1.0), ("b.example", "target.example", 1.0)],
            target_domain="target.example",
        )
        self.assertIsNone(tiny["boostrank_authority"])
        self.assertEqual(tiny["authority_status"], "insufficient_graph")
        self.assertNotIn("ahrefs", tiny["label"].lower())

        # Build >= 30 nodes and >= 60 edges with NO trust seeds -> trust_fallback
        edges = []
        nodes = [f"n{i}.example" for i in range(30)]
        for i in range(30):
            edges.append((nodes[i], nodes[(i + 1) % 30], 1.0))
            edges.append((nodes[i], "target.example", 1.0))
        # Add duplicate sitewide links from n0 -> target (must cap at 1.0)
        for _ in range(10):
            edges.append(("n0.example", "target.example", 1.0))
        # Add nofollow zero-weight edge
        edges.append(("nf.example", "target.example", 0.0))

        res_fb = authority.compute_domain_authority(edges, target_domain="target.example")
        self.assertIsNotNone(res_fb["boostrank_authority"])
        self.assertGreater(res_fb["boostrank_authority"], 0.0)
        self.assertLessEqual(res_fb["boostrank_authority"], 100.0)
        self.assertEqual(res_fb["authority_status"], "low_coverage")
        self.assertTrue(res_fb["trust_fallback"])
        self.assertEqual(res_fb["blend"], "trust_fallback")
        self.assertNotIn("nf.example", res_fb["domains"])

        # Add 3 public trust seeds -> pr_tr blend
        seeded_edges = edges + [
            ("wikipedia.org", "target.example", 1.0),
            ("w3.org", "target.example", 1.0),
            ("github.com", "target.example", 1.0),
        ]
        res_tr = authority.compute_domain_authority(seeded_edges, target_domain="target.example")
        self.assertFalse(res_tr["trust_fallback"])
        self.assertEqual(res_tr["blend"], "pr_tr")
        self.assertEqual(res_tr["trust_seeds_found"], 3)

    def test_safe_session_head_and_range_get_fallback(self):
        seen_methods: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_methods.append((request.method, request.headers.get("range")))
            if request.method == "HEAD":
                return httpx.Response(405)
            return httpx.Response(200, content=b"ok")

        with mock.patch("worker.safe_http.extractor_client._resolve_public", return_value=("alpha.example", "93.184.216.34", 443)):
            with SafeSession(transport=httpx.MockTransport(handler)) as sess:
                cache: dict = {}
                out = verifier._check_target_url("https://alpha.example/p", sess, cache)
        self.assertEqual(out["http_status"], 200)
        self.assertEqual(seen_methods[0][0], "HEAD")
        self.assertEqual(seen_methods[1], ("GET", "bytes=0-1023"))

    def test_robots_uses_safe_session_not_read_and_challenge_detected(self):
        crawler._ROBOTS_CACHE.clear()
        sess = mock.Mock()
        resp = mock.Mock(status_code=200, headers={}, text="User-agent: *\nDisallow: /private/\nCrawl-delay: 1\n")
        sess.get.return_value = resp
        with mock.patch("urllib.robotparser.RobotFileParser.read", side_effect=AssertionError("must never call .read()")):
            allowed, delay, block_st = crawler._check_robots("ref.example", "https://ref.example/private/x", sess, 2.0)
        self.assertFalse(allowed)
        self.assertIsNone(block_st)
        self.assertGreaterEqual(delay, 2.0)
        self.assertTrue(crawl4ai_client.is_challenge_page({}, "<title>Just a moment...</title>"))

    def test_cmd_health_wires_backlink_summary_into_format_health_report(self):
        ctx = mock.Mock()
        ctx.request_id = "r1"
        ctx.update_id = 1
        ctx.chat_id = 1
        ctx.telegram_user_id = 1
        ctx.conn = None
        ctx.user = {"user_id": str(uuid.uuid4()), "tenant_id": "t-admin", "is_platform_admin": True}
        site = {"site_id": str(uuid.uuid4()), "domain": "alpha.example", "tenant_id": "t-client"}
        bl_sum = {
            "boostrank_authority": 44.1,
            "authority_status": "low_coverage",
            "referring_domains": 12,
            "active_backlinks": 18,
            "label": "Boost&Rank Authority",
            "reliability": "proxy",
            "computed_at": None,
        }
        with mock.patch("worker.bot.commands._resolve_domain", return_value=(site, None)), \
             mock.patch("worker.bot.commands.correlate.compute_site_health", return_value={"domain": "alpha.example", "health": {"unified_score": 78, "unified_grade": "C", "coverage_pct": 100}}), \
             mock.patch("worker.provenance.get_site_provenance_summary", return_value={"open_gaps": []}), \
             mock.patch("worker.bot.repo.get_site_backlink_summary", return_value=bl_sum) as mock_bl, \
             mock.patch("worker.bot.commands._touch"):
            resp = commands._cmd_health(ctx, "alpha.example")
        mock_bl.assert_called_once_with(site["site_id"], tenant_id="t-client", conn=None)
        text = resp.reply_chunks[0].text
        self.assertIn("Boost&amp;Rank Authority [proxy]", text)
        self.assertIn("44.1/100", text)
        ar = composer.format_health_report({"domain": "alpha.example", "health": {}, "backlink_summary": bl_sum}, lang="ar")
        self.assertIn("موثوقية Boost&amp;Rank [proxy]", ar)


@unittest.skipUnless(_db_available(), "Postgres not available")
class BacklinkDatabaseTests(unittest.TestCase):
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
            cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s::uuid, %s), (%s::uuid, %s)",
                        (self.tid_a, "Syn BL Tenant A", self.tid_b, "Syn BL Tenant B"))
            cur.execute(
                "INSERT INTO sites (site_id, tenant_id, domain, platform_adapter, telegram_approval_chat_id, is_active) "
                "VALUES (%s::uuid, %s::uuid, %s, 'custom', 900002001, TRUE), "
                "(%s::uuid, %s::uuid, %s, 'custom', 900002002, TRUE)",
                (self.sid_a, self.tid_a, self.dom_a, self.sid_b, self.tid_b, self.dom_b),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            for tbl in ("link_verifications", "backlink_edges", "domain_metrics", "crawl_frontier", "link_sources", "data_gaps", "source_fetches"):
                cur.execute(f"DELETE FROM {tbl} WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
            cur.execute("DELETE FROM sites WHERE site_id IN (%s::uuid, %s::uuid)", (self.sid_a, self.sid_b))
            cur.execute("DELETE FROM tenants WHERE tenant_id IN (%s::uuid, %s::uuid)", (self.tid_a, self.tid_b))
        self.conn.commit()
        self.conn.close()

    def test_migration_020_privileges_and_constraints(self):
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            for tbl in ("link_sources", "backlink_edges", "link_verifications", "domain_metrics", "crawl_frontier"):
                cur.execute(
                    "SELECT has_table_privilege('seo_worker', %s, 'INSERT') AS w_ins, "
                    "has_table_privilege('seo_app', %s, 'SELECT') AS a_sel, "
                    "has_table_privilege('seo_app', %s, 'INSERT') AS a_ins, "
                    "has_table_privilege('public', %s, 'SELECT') AS p_sel",
                    (tbl, tbl, tbl, tbl),
                )
                r = cur.fetchone()
                self.assertTrue(r["w_ins"], tbl)
                self.assertTrue(r["a_sel"], tbl)
                self.assertFalse(r["a_ins"], tbl)
                self.assertFalse(r["p_sel"], tbl)
            # Check link_sources nullability parity CHECK
            cur.execute("SAVEPOINT sp_ls")
            with self.assertRaises(Exception):
                cur.execute(
                    "INSERT INTO link_sources (tenant_id, site_id, source_type) VALUES (%s::uuid, NULL, 'focused_crawl')",
                    (self.tid_a,),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_ls")
            # Check domain_metrics insufficient_graph score MUST be NULL
            cur.execute("SAVEPOINT sp_dm")
            with self.assertRaises(Exception):
                cur.execute(
                    "INSERT INTO domain_metrics (tenant_id, site_id, domain, boostrank_authority, authority_status) "
                    "VALUES (%s::uuid, %s::uuid, 'x.example', 50.0, 'insufficient_graph')",
                    (self.tid_a, self.sid_a),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_dm")

    def test_frontier_single_host_exclusivity_and_stale_lease_recovery(self):
        frontier.seed_frontier(
            self.tid_a, self.sid_a,
            {"common_crawl": [
                "https://same-host.example/p1",
                "https://same-host.example/p2",
                "https://other-host.example/p1",
            ]},
            validate_public=False, conn=self.conn,
        )
        batch = frontier.lease_batch(self.sid_a, limit=5, worker_id="w1", conn=self.conn)
        hosts = [b["host"] for b in batch]
        self.assertEqual(len(hosts), 2)
        self.assertEqual(len(set(hosts)), 2)

        # Force one leased row to look expired; second lease_batch must NOT collide/retry-storm on same-host.example
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE crawl_frontier SET leased_until = NOW() - INTERVAL '10 minutes' "
                "WHERE target_site_id = %s::uuid AND host = 'same-host.example' AND status = 'leased'",
                (self.sid_a,),
            )
            cur.execute(
                "UPDATE crawl_frontier SET attempts = max_attempts "
                "WHERE target_site_id = %s::uuid AND host = 'other-host.example' AND status = 'leased'",
                (self.sid_a,),
            )
            cur.execute(
                "UPDATE crawl_frontier SET leased_until = NOW() - INTERVAL '10 minutes' "
                "WHERE target_site_id = %s::uuid AND host = 'other-host.example' AND status = 'leased'",
                (self.sid_a,),
            )
        next_batch = frontier.lease_batch(self.sid_a, limit=5, worker_id="w2", conn=self.conn)
        self.assertEqual(next_batch, [])

        recovered = frontier.recover_stale_leases(conn=self.conn)
        self.assertEqual(recovered, 2)
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT host, status, last_error_code FROM crawl_frontier WHERE target_site_id = %s::uuid ORDER BY host, url",
                (self.sid_a,),
            )
            rows = cur.fetchall()
        by_host = {}
        for r in rows:
            by_host.setdefault(r["host"], []).append((r["status"], r["last_error_code"]))
        self.assertIn(("failed", "lease_expired"), by_host["other-host.example"])
        self.assertTrue(all(st == "queued" for st, _ in by_host["same-host.example"]))

    def test_verifier_3_strike_block_tolerance_and_lost_rediscovery(self):
        src = "https://ref-news.example/story"
        tgt = f"https://{self.dom_a}/landing"
        ekey = parser.compute_edge_key(self.sid_a, src, tgt)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO backlink_edges (
                    tenant_id, target_site_id, edge_key, source_url, source_host, source_apex_domain,
                    target_url, target_host, discovery_source, status, consecutive_block_count
                ) VALUES (%s::uuid, %s::uuid, %s, %s, 'ref-news.example', 'ref-news.example',
                          %s, %s, 'focused_backlink_crawler', 'active', 0)
                """,
                (self.tid_a, self.sid_a, ekey, src, tgt, self.dom_a),
            )
        site = {"site_id": self.sid_a, "tenant_id": self.tid_a, "domain": self.dom_a}

        blocked_sess = mock.Mock()
        blocked_sess.get.return_value = mock.Mock(status_code=403, headers={}, text="Forbidden")
        with mock.patch("worker.backlinks.verifier._check_robots", return_value=(True, 0.0, None)):
            # Strikes 1 & 2 keep edge active
            for expected_cnt in (1, 2):
                with self.conn.cursor() as cur:
                    cur.execute("UPDATE backlink_edges SET last_verified_at = NULL WHERE target_site_id = %s::uuid", (self.sid_a,))
                verifier.run_verification(site, limit=10, session=blocked_sess, conn=self.conn)
                with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SELECT status, consecutive_block_count FROM backlink_edges WHERE edge_key = %s", (ekey,))
                    r = cur.fetchone()
                self.assertEqual(r["status"], "active")
                self.assertEqual(r["consecutive_block_count"], expected_cnt)
            # Strike 3 moves to blocked & opens data_gap
            with self.conn.cursor() as cur:
                cur.execute("UPDATE backlink_edges SET last_verified_at = NULL WHERE target_site_id = %s::uuid", (self.sid_a,))
            verifier.run_verification(site, limit=10, session=blocked_sess, conn=self.conn)
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT status, consecutive_block_count FROM backlink_edges WHERE edge_key = %s", (ekey,))
                r = cur.fetchone()
            self.assertEqual(r["status"], "blocked")
            self.assertEqual(r["consecutive_block_count"], 3)
            with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT status FROM data_gaps WHERE site_id = %s::uuid AND gap_code = 'backlinks_verification_blocked'",
                    (self.sid_a,),
                )
                g = cur.fetchone()
            self.assertIsNotNone(g)
            self.assertEqual(g["status"], "open")

    def test_authority_recompute_tenant_isolation(self):
        site_a = {"site_id": self.sid_a, "tenant_id": self.tid_a, "domain": self.dom_a}
        out = authority.recompute_site_authority(site_a, conn=self.conn)
        self.assertEqual(out["authority_status"], "insufficient_graph")
        self.assertIsNone(out["boostrank_authority"])
        # Tenant B sees empty summary (strict tenant isolation)
        self.assertEqual(repo.get_site_backlink_summary(self.sid_b, tenant_id=self.tid_b, conn=self.conn), {})
        sum_a = repo.get_site_backlink_summary(self.sid_a, tenant_id=self.tid_a, conn=self.conn)
        self.assertEqual(sum_a["authority_status"], "insufficient_graph")
        self.assertEqual(sum_a["reliability"], "proxy")

    def test_review_fixes_snapshot_id_edges_cap_and_robots_unsafe(self):
        from worker.safe_http import UnsafeURLError

        # snapshot_id traversal rejection
        self.assertEqual(cc_backfill.validate_snapshot_id("CC-MAIN-2026-40"), "CC-MAIN-2026-40")
        for bad in ("../etc", "CC-MAIN-2026-40/..", "evil", "CC-MAIN-2026-4"):
            with self.assertRaises(ValueError):
                cc_backfill.validate_snapshot_id(bad)

        # edges_path missing file and line cap
        with tempfile.TemporaryDirectory() as td:
            sid = str(uuid.uuid4())
            missing = Path(td) / f"host_edges_{sid}.jsonl.gz"
            with self.assertRaises(ValueError):
                authority.validate_edges_path(str(missing), sid, data_dir=td)
            import gzip as _gzip
            import json as _json
            with _gzip.open(missing, "wt", encoding="utf-8") as fh:
                for i in range(5):
                    fh.write(_json.dumps({"src_apex": f"s{i}.example", "dst_apex": "t.example"}) + "\n")
            validated = authority.validate_edges_path(str(missing), sid, data_dir=td)
            with self.assertRaises(ValueError):
                authority.load_jsonl_gz_edges(validated, max_edges=3)

        # robots.txt UnsafeURLError fails closed as blocked
        class _UnsafeSess:
            def get(self, *_a, **_kw):
                raise UnsafeURLError("private ip")

        crawler._ROBOTS_CACHE.clear()
        allowed, _delay, block_st = crawler._check_robots("unsafe-test.example", "https://unsafe-test.example/", _UnsafeSess(), 2.0)
        self.assertFalse(allowed)
        self.assertEqual(block_st, "blocked")

    def test_gap_resolution_with_broken_target_only_and_requeue_unfetched(self):
        # 1) broken_target > 0 with blocked == 0 must resolve backlinks_verification_blocked
        src_url = "https://blog-gap.example/post"
        tgt_url = f"https://{self.dom_a}/gone"
        ekey = parser.compute_edge_key(self.sid_a, src_url, tgt_url)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO backlink_edges (
                    tenant_id, target_site_id, edge_key, source_url, source_host, source_apex_domain,
                    target_url, target_host, link_type, status, target_http_status, discovery_source, last_verified_at
                ) VALUES (%s::uuid, %s::uuid, %s, %s, 'blog-gap.example', 'blog-gap.example',
                          %s, %s, 'dofollow', 'broken_target', 404, 'focused_backlink_crawler', NOW() - INTERVAL '10 days')
                """,
                (self.tid_a, self.sid_a, ekey, src_url, tgt_url, self.dom_a),
            )
            cur.execute(
                """
                INSERT INTO data_gaps (tenant_id, site_id, source_key, gap_code, severity, message, status)
                VALUES (%s::uuid, %s::uuid, 'first_party_backlinks', 'backlinks_verification_blocked',
                        'warning', 'stale block', 'open')
                ON CONFLICT (site_id, source_key, gap_code) DO UPDATE SET status = 'open'
                """,
                (self.tid_a, self.sid_a),
            )
        verifier.run_verification(
            {"site_id": self.sid_a, "tenant_id": self.tid_a, "domain": self.dom_a},
            limit=5, session=object(), conn=self.conn,
        )
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT status FROM data_gaps WHERE site_id = %s::uuid AND gap_code = 'backlinks_verification_blocked'",
                (self.sid_a,),
            )
            self.assertEqual(cur.fetchone()["status"], "resolved")

        # 2) requeue_unfetched restores attempts and clears lease
        import hashlib as _hashlib
        seed_url = "https://requeue-test.example/page"
        url_hash = _hashlib.sha256(seed_url.encode("utf-8")).hexdigest()
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO crawl_frontier (
                    tenant_id, target_site_id, url, url_hash, host, seed_source, status, attempts, leased_by, leased_until
                ) VALUES (%s::uuid, %s::uuid, %s, %s, 'requeue-test.example', 'niche_directory', 'leased', 1, 'w', NOW() + INTERVAL '1 min')
                RETURNING frontier_id
                """,
                (self.tid_a, self.sid_a, seed_url, url_hash),
            )
            fid = str(cur.fetchone()["frontier_id"])
        frontier.requeue_unfetched([fid], conn=self.conn)
        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT status, attempts, leased_by, leased_until FROM crawl_frontier WHERE frontier_id = %s::uuid", (fid,))
            row = cur.fetchone()
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["attempts"], 0)
            self.assertIsNone(row["leased_by"])
            self.assertIsNone(row["leased_until"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
