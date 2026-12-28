"""Phase B #6 stdlib unit & transactional DB tests: unified reporting, dashboard & alerts."""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from worker import app as worker_app  # noqa: E402
from worker import provenance  # noqa: E402
from worker.alerts import (  # noqa: E402
    DEFAULT_RULE_TEMPLATES,
    delivery as alert_delivery,
    evaluator as alert_eval,
    rules as alert_rules,
)
from worker.bot import composer, models as bot_models, repo as bot_repo  # noqa: E402
from worker.reporting import (  # noqa: E402
    OPS_ALERT_METRICS,
    SECTION_ORDER,
    TREND_WINDOW_DAYS,
    VERIFIED_METRIC_CATALOG,
    aggregator,
    formatters,
    repo as b6_repo,
)

INVISIBLE_CHARS = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\ufeff"


def _has_pg() -> bool:
    return bool(os.environ.get("PGHOST") or os.environ.get("PGDATABASE"))


def _connect():
    import psycopg2

    conn = psycopg2.connect("")
    conn.autocommit = False
    return conn


def _inside_code(fragment: str) -> list[str]:
    return re.findall(r"<code\b[^>]*>(.*?)</code>", fragment, flags=re.S | re.I)


def _sample_report(domain: str = "acme.example.test") -> dict:
    return {
        "report_version": "report_v1",
        "site": {
            "site_id": "11111111-1111-4111-8111-111111111111",
            "tenant_id": "22222222-2222-4222-8222-222222222222",
            "domain": domain,
            "canonical_host": domain,
            "platform_adapter": "custom",
            "parent_domain": None,
        },
        "window_days": 28,
        "generated_at": "2026-12-23T06:00:00+00:00",
        "overall_status": "partial",
        "verified_sections_count": 5,
        "unverified_sections_count": 3,
        "open_gaps_count": 1,
        "provenance_summary": {
            "open_gaps": [{"source_key": "gsc", "gap_code": "oauth_unset", "severity": "warning", "message": "unset"}],
            "open_gaps_critical": 0,
            "blocked_24h": 0,
            "quota_exceeded_24h": 0,
        },
        "sections": {
            "site_brain": {"status": "ok", "source_key": "raw_html_probe", "reliability_label": "authoritative", "measured_at": None, "caveat": "raw", "data": {"total_items": 10, "json_ld_count": 4, "rendered_items_count": 2, "rendered_reliability_label": "proxy"}},
            "audits": {"status": "ok", "source_key": "raw_html_probe", "reliability_label": "authoritative", "measured_at": None, "caveat": "raw AEO", "data": {"unified_score": 72.0, "unified_grade": "C", "aeo_score": 68.0, "aeo_probe_failed": False, "p0_count": 0, "p1_count": 1, "p2_count": 2, "cro": {"overall_score": 80.0, "reliability_label": "proxy"}}},
            "cwv": {"status": "ok", "source_key": "psi_lighthouse", "reliability_label": "authoritative", "measured_at": None, "caveat": "Lab vs CrUX", "data": {"lab": {"status": "ok", "source_key": "psi_lighthouse", "reliability_label": "authoritative", "lcp_ms": 4200.0, "cls": 0.12, "perf": 61.0}, "crux_field": {"status": "ok", "source_key": "crux_field", "reliability_label": "authoritative", "inp_status": "crux_no_data", "lcp_ms": 2800.0, "inp_ms": None, "cls": 0.08}}},
            "backlinks": {"status": "ok", "source_key": "first_party_backlinks", "reliability_label": "proxy", "measured_at": None, "caveat": "proxy", "data": {"label": "Boost&Rank Authority", "boostrank_authority": None, "authority_status": "insufficient_graph", "referring_domains": 3, "active_backlinks": 10, "lost_backlinks": 1}},
            "visibility": {"status": "unverified", "source_key": None, "reliability_label": "unverified", "measured_at": None, "caveat": "proxy", "data": {"gsc": {"status": "unverified", "reliability_label": "unverified", "queries_count": 0, "clicks": None, "weighted_position": None}, "searxng_proxy": {"status": "unverified", "reliability_label": "unverified", "proxy_snapshots": 0, "visibility_rate_pct": None}}},
            "rendering_accessibility": {"status": "ok", "source_key": "crawl4ai_render", "reliability_label": "proxy", "measured_at": None, "caveat": "partial", "data": {"render_queue": {"status": "ok", "rendered_site_brain_items": 2}, "accessibility": {"status": "ok", "ok_audits": 1, "critical_total": 1, "serious_total": 2}, "clarity": {"clarity_enabled": False, "clarity_install_status": "not_configured", "rum_enabled": True}}},
            "rum": {"status": "unverified", "source_key": "first_party_rum", "reliability_label": "unverified", "measured_at": None, "caveat": "distinct", "data": {"total_events": 0, "metrics": {"LCP": {"p75": 4500.0, "sample_status": "low_sample"}}}},
            "geo_probes": {"status": "unverified", "source_key": "geo_llm_probe", "reliability_label": "unverified", "measured_at": None, "caveat": "LLM proxy", "data": {"valid_probes": 0, "non_branded": {"probes": 0, "mention_rate_pct": None, "citation_rate_pct": None}}},
        },
    }


class PhaseB6PureUnitTests(unittest.TestCase):
    def test_catalog_counts_and_zero_llm_imports(self) -> None:
        self.assertEqual(len(VERIFIED_METRIC_CATALOG), 27)
        self.assertEqual(len(OPS_ALERT_METRICS), 3)
        self.assertEqual(len(SECTION_ORDER), 8)
        self.assertEqual(len(DEFAULT_RULE_TEMPLATES), 8)
        self.assertEqual(TREND_WINDOW_DAYS, 28)

        # Ensure zero LLM orchestrator / Telegram HTTP / VAULT_KEY calls inside worker/reporting and worker/alerts
        import ast

        root = Path(_REPO_ROOT)
        for pkg in ("reporting", "alerts"):
            for py in sorted((root / "worker" / pkg).glob("*.py")):
                src = py.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(py))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn("llm_orchestrator", alias.name, str(py))
                    elif isinstance(node, ast.ImportFrom):
                        self.assertNotIn("llm_orchestrator", str(node.module or ""), str(py))
                    elif isinstance(node, ast.Call):
                        fn = node.func
                        name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                        self.assertNotEqual(name, "load_site", str(py))
                self.assertNotIn("api.telegram.org", src, str(py))
                low = src.lower().replace("boostrank_authority", "")
                self.assertNotIn("boostrank", low, str(py))

    def test_routes_excluded_from_allowed_worker_paths_and_unique(self) -> None:
        for p in bot_models.ALLOWED_WORKER_PATHS:
            self.assertFalse(p.startswith("/reports"), p)
            self.assertFalse(p.startswith("/alerts"), p)
        seen: set[tuple[str, str]] = set()
        for r in worker_app.app.routes:
            path = getattr(r, "path", "")
            for method in (getattr(r, "methods", None) or ()):
                if method in ("HEAD", "OPTIONS"):
                    continue
                key = (method, path)
                self.assertNotIn(key, seen, f"Duplicate route {key}")
                seen.add(key)
        # Unauthenticated GET /health unchanged
        h = worker_app.health()
        self.assertEqual(h["status"], "ok")
        self.assertNotIn("alerts", h)
        self.assertNotIn("reports", h)

        # Malformed X-Tenant-Id header -> 422, empty -> None
        from fastapi import HTTPException

        self.assertIsNone(worker_app._clean_tenant_header(None))
        self.assertIsNone(worker_app._clean_tenant_header(""))
        self.assertIsNone(worker_app._clean_tenant_header("   "))
        with self.assertRaises(HTTPException) as ctx:
            worker_app._clean_tenant_header("not-a-uuid")
        self.assertEqual(ctx.exception.status_code, 422)
        valid_u = "22222222-2222-4222-8222-222222222222"
        self.assertEqual(worker_app._clean_tenant_header(valid_u), valid_u)

    def test_evaluate_site_alerts_uses_single_conn_when_none(self) -> None:
        fake_conn = mock.MagicMock()
        with mock.patch("psycopg2.connect", return_value=fake_conn) as m_conn, \
             mock.patch.object(alert_eval, "_evaluate_site_alerts_inner", return_value={"ok": True}) as m_inner:
            res = alert_eval.evaluate_site_alerts("11111111-1111-4111-8111-111111111111", dry_run=False, conn=None)
        self.assertEqual(res, {"ok": True})
        m_conn.assert_called_once()
        self.assertIs(m_inner.call_args.kwargs["conn"], fake_conn)
        fake_conn.commit.assert_called_once()
        fake_conn.close.assert_called_once()

    def test_comparators_and_validation(self) -> None:
        self.assertEqual(alert_eval.evaluate_comparator("gt", 10, 5), (True, None))
        self.assertEqual(alert_eval.evaluate_comparator("gt", 5, 5), (False, None))
        self.assertEqual(alert_eval.evaluate_comparator("gte", 5, 5), (True, None))
        self.assertEqual(alert_eval.evaluate_comparator("lt", 4, 5), (True, None))
        self.assertEqual(alert_eval.evaluate_comparator("lte", 5, 5), (True, None))
        self.assertEqual(alert_eval.evaluate_comparator("count_gte", 3, 3), (True, None))
        self.assertEqual(alert_eval.evaluate_comparator("delta_gt", 12, 2, baseline=9), (True, 3.0))
        self.assertEqual(alert_eval.evaluate_comparator("delta_lt", 60, -10, baseline=75), (True, -15.0))
        self.assertEqual(alert_eval.evaluate_comparator("pct_drop_gt", 75, 20, baseline=100), (True, -25.0))
        self.assertEqual(alert_eval.evaluate_comparator("pct_rise_gt", 130, 20, baseline=100), (True, 30.0))
        self.assertEqual(alert_eval.evaluate_comparator("pct_rise_gt", 70, 20, baseline=100), (False, -30.0))
        # baseline=0 safety
        self.assertEqual(alert_eval.evaluate_comparator("pct_drop_gt", 10, 20, baseline=0), (False, 10.0))
        self.assertEqual(alert_eval.evaluate_comparator("pct_rise_gt", 10, 20, baseline=0), (False, 10.0))
        # allow_unverified rejected on non-ops metrics
        with self.assertRaises(ValueError):
            alert_rules.validate_rule_spec(
                metric_key="cwv.lab_lcp_ms", comparator="gt", threshold=4000,
                window_days=7, severity="warning", cooldown_minutes=1440, allow_unverified=True,
            )
        # delta/pct comparators rejected on ops metrics
        for bad_comp in ("delta_gt", "delta_lt", "pct_drop_gt", "pct_rise_gt"):
            with self.assertRaises(ValueError):
                alert_rules.validate_rule_spec(
                    metric_key="ops.source_blocked_24h", comparator=bad_comp, threshold=1,
                    window_days=1, severity="warning", cooldown_minutes=1440, allow_unverified=True,
                )
        # NaN/Inf rejected
        for bad_thr in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                alert_rules.validate_rule_spec(
                    metric_key="cwv.lab_lcp_ms", comparator="gt", threshold=bad_thr,
                    window_days=7, severity="warning", cooldown_minutes=1440, allow_unverified=False,
                )

    def test_quiet_hours_and_delivery_decisions(self) -> None:
        self.assertTrue(alert_delivery.is_quiet_hour(23, 22, 7))
        self.assertTrue(alert_delivery.is_quiet_hour(3, 22, 7))
        self.assertFalse(alert_delivery.is_quiet_hour(7, 22, 7))
        self.assertFalse(alert_delivery.is_quiet_hour(15, 22, 7))
        self.assertTrue(alert_delivery.is_quiet_hour(10, 9, 12))
        self.assertFalse(alert_delivery.is_quiet_hour(10, 8, 8))
        self.assertFalse(alert_delivery.is_quiet_hour(10, None, None))

        now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        ev = {"severity": "warning"}
        rule = {"notify_telegram": True}
        sub = {"enabled": True, "telegram_chat_id": 123, "min_alert_severity": "warning", "require_approval": True, "max_alerts_per_day": 5}
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, sub, now_utc=now, live_send_enabled=False, global_daily_cap=50),
            ("pending_approval", "pending_approval"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, {"notify_telegram": False}, sub, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_opt_out"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision({"severity": "info"}, rule, sub, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_opt_out"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, sub, prev_cooldown_until=now + dt.timedelta(hours=1), now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_cooldown"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, {**sub, "quiet_hours_start": 10, "quiet_hours_end": 14}, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_quiet_hours"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, sub, site_daily_count=5, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_rate_limit"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, sub, global_daily_count=50, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("dry_run", "suppressed_rate_limit"),
        )
        self.assertEqual(
            alert_delivery.evaluate_delivery_decision(ev, rule, {**sub, "require_approval": False}, now_utc=now, live_send_enabled=True, global_daily_cap=50),
            ("live", "approved"),
        )

    def test_extract_trend_points_and_telegram_html_bidi_and_dashboard_xss(self) -> None:
        rep = _sample_report()
        pts = aggregator.extract_trend_points(rep)
        keys = {p["metric_key"] for p in pts}
        self.assertIn("cwv.lab_lcp_ms", keys)
        self.assertIn("cwv.crux_lcp_ms", keys)
        self.assertNotIn("cwv.crux_inp_ms", keys)  # crux_no_data excluded
        self.assertNotIn("backlinks.boostrank_authority", keys)  # insufficient_graph excluded
        self.assertNotIn("rum.lcp_p75", keys)  # low_sample excluded
        self.assertNotIn("visibility.gsc_clicks", keys)  # unverified excluded

        for lang in ("en", "ar"):
            chunks = formatters.format_unified_report_html(rep, lang=lang)
            self.assertGreaterEqual(len(chunks), 1)
            for ch in chunks:
                self.assertLessEqual(len(ch), 3900)
                for code in _inside_code(ch):
                    self.assertFalse(any(c in code for c in INVISIBLE_CHARS))
            ev_chunks = formatters.format_alert_event_html(
                {"severity": "critical", "metric_key": "cwv.lab_lcp_ms", "data_reliability": "authoritative", "observed_value": 4200, "threshold": 4000, "summary": "<script>alert(1)</script>"},
                rep["site"],
                lang=lang,
            )
            for ch in ev_chunks:
                self.assertLessEqual(len(ch), 3900)
                self.assertNotIn("<script>", ch)

        # Dashboard HTML XSS & zero-script & zero-secrets
        xss_rep = _sample_report(domain='bad.example.test"><script>alert(1)</script>')
        html_out = formatters.render_dashboard_html(
            xss_rep,
            active_alerts=[{"severity": "critical", "status": "open", "metric_key": "cwv.lab_lcp_ms", "summary": "<img src=x onerror=alert(1)>"}],
        )
        self.assertNotIn("<script>", html_out.lower())
        self.assertNotIn("<img ", html_out.lower())
        self.assertIn("&lt;script&gt;", html_out)
        self.assertNotIn("rum_write_key", html_out)
        self.assertIn("default-src 'none'", formatters.DASHBOARD_SECURITY_HEADERS["Content-Security-Policy"])

        # Telegram /health & site_fact_summary compact active-alerts line (Decision #7)
        health_en = composer.format_health_report(
            {"domain": "acme.example.test", "health": {"unified_score": 80, "unified_grade": "B", "coverage_pct": 100}, "alerts_summary": {"open_count": 2, "critical_open_count": 1, "active_total": 2}},
            lang="en",
        )
        self.assertIn("Active Alerts: <b>2</b> open (1 critical)", health_en)
        health_ar = composer.format_health_report(
            {"domain": "acme.example.test", "health": {"unified_score": 80, "unified_grade": "B", "coverage_pct": 100}, "alerts_summary": {"open_count": 2, "critical_open_count": 1, "active_total": 2}},
            lang="ar",
        )
        self.assertIn("التنبيهات النشطة: <b>2</b> مفتوح (1 حرج)", health_ar)
        sf = composer.site_fact_summary({"site": {"domain": "acme.example.test"}, "alerts_summary": {"open_count": 2, "critical_open_count": 1, "active_total": 2}}, ["health"])
        self.assertEqual(sf["alerts"]["open_count"], 2)


@unittest.skipUnless(_has_pg(), "Postgres env vars not set")
class PhaseB6DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _connect()
        self.tid_a = str(uuid.uuid4())
        self.tid_b = str(uuid.uuid4())
        self.sid_a = str(uuid.uuid4())
        self.sid_b = str(uuid.uuid4())
        self.uid_viewer = str(uuid.uuid4())
        self.uid_editor = str(uuid.uuid4())
        self.uid_admin = str(uuid.uuid4())
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s::uuid, 'B6 Tenant A'), (%s::uuid, 'B6 Tenant B')", (self.tid_a, self.tid_b))
            cur.execute(
                """
                INSERT INTO sites (site_id, tenant_id, domain, platform_adapter, telegram_approval_chat_id)
                VALUES (%s::uuid, %s::uuid, %s, 'custom', 10001),
                       (%s::uuid, %s::uuid, %s, 'custom', 10002)
                """,
                (self.sid_a, self.tid_a, f"b6a-{self.sid_a[:8]}.example.test", self.sid_b, self.tid_b, f"b6b-{self.sid_b[:8]}.example.test"),
            )
            cur.execute(
                """
                INSERT INTO users (user_id, tenant_id, role, is_active, is_platform_admin)
                VALUES (%s::uuid, %s::uuid, 'viewer', TRUE, FALSE),
                       (%s::uuid, %s::uuid, 'editor', TRUE, FALSE),
                       (%s::uuid, %s::uuid, 'admin', TRUE, FALSE)
                """,
                (self.uid_viewer, self.tid_a, self.uid_editor, self.tid_a, self.uid_admin, self.tid_a),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s::uuid, %s::uuid, FALSE, TRUE), (%s::uuid, %s::uuid, FALSE, TRUE)",
                (self.uid_viewer, self.sid_a, self.uid_editor, self.sid_a),
            )

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def test_migration_marker_privileges_and_nan_inf_checks(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM schema_migration_markers WHERE name = '024_reporting_alerts'")
            self.assertIsNotNone(cur.fetchone())
            tables = (
                "report_snapshots", "report_trend_points", "alert_rules",
                "alert_events", "alert_deliveries", "report_subscriptions",
            )
            for t in tables:
                cur.execute("SELECT has_table_privilege('seo_app', %s, 'SELECT'), has_table_privilege('seo_app', %s, 'INSERT')", (t, t))
                self.assertEqual(cur.fetchone(), (True, False), t)
                cur.execute("SELECT has_table_privilege('seo_worker', %s, 'INSERT'), has_table_privilege('seo_worker', %s, 'DELETE')", (t, t))
                self.assertEqual(cur.fetchone(), (True, True), t)
            # NaN, +Infinity, -Infinity rejected by PG16 CHECK
            for bad in ("'NaN'::float8", "'Infinity'::float8", "'-Infinity'::float8"):
                cur.execute("SAVEPOINT sp_nan")
                with self.assertRaises(Exception):
                    cur.execute(
                        f"INSERT INTO report_trend_points (tenant_id, site_id, report_date, metric_key, metric_value, reliability_label) VALUES (%s::uuid, %s::uuid, CURRENT_DATE, 'audits.aeo_score', {bad}, 'authoritative')",
                        (self.tid_a, self.sid_a),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_nan")
                cur.execute("RELEASE SAVEPOINT sp_nan")
            # Half-configured quiet hours rejected
            cur.execute("SAVEPOINT sp_qh")
            with self.assertRaises(Exception):
                cur.execute(
                    "INSERT INTO report_subscriptions (tenant_id, site_id, quiet_hours_start) VALUES (%s::uuid, %s::uuid, 22)",
                    (self.tid_a, self.sid_a),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_qh")
            cur.execute("RELEASE SAVEPOINT sp_qh")

    def test_report_strips_rum_write_key_snapshot_idempotency_and_delta(self) -> None:
        secret_key = "rk_live_secret_test_key_1234567890"
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO site_telemetry_config (site_id, tenant_id, rum_enabled, rum_write_key) VALUES (%s::uuid, %s::uuid, TRUE, %s)",
                (self.sid_a, self.tid_a, secret_key),
            )
        rep = aggregator.build_site_report(self.sid_a, tenant_id=self.tid_a, days=28, conn=self.conn)
        self.assertIsNotNone(rep)
        self.assertNotIn(secret_key, str(rep))
        self.assertNotIn("rum_write_key", str(rep))

        # daily snapshot rejects days != 28
        with self.assertRaises(ValueError):
            aggregator.create_site_snapshot(self.sid_a, tenant_id=self.tid_a, snapshot_kind="daily", days=7, conn=self.conn)
        # manual non-28 skips trend writes
        m_snap = aggregator.create_site_snapshot(self.sid_a, tenant_id=self.tid_a, snapshot_kind="manual", days=7, conn=self.conn)
        self.assertTrue(m_snap["trend_points_skipped_non_canonical_window"])
        self.assertEqual(m_snap["trend_points_written"], 0)
        # upsert idempotency
        s1 = aggregator.create_site_snapshot(self.sid_a, tenant_id=self.tid_a, snapshot_kind="daily", days=28, conn=self.conn)
        s2 = aggregator.create_site_snapshot(self.sid_a, tenant_id=self.tid_a, snapshot_kind="daily", days=28, conn=self.conn)
        self.assertEqual(s1["snapshot"]["snapshot_id"], s2["snapshot"]["snapshot_id"])

        # Real trend delta vs insufficient_history
        empty_d = aggregator.compute_trend_delta(self.sid_a, self.tid_a, "audits.aeo_score", window_days=7, conn=self.conn)
        self.assertEqual(empty_d["trend_status"], "insufficient_history")
        self.assertIsNone(empty_d["delta"])

        today = dt.date(2026, 12, 23)
        b6_repo.upsert_trend_points(
            snapshot_id=None, tenant_id=self.tid_a, site_id=self.sid_a,
            report_date=today - dt.timedelta(days=10),
            points=[{"metric_key": "audits.aeo_score", "metric_value": 80.0, "source_key": "raw_html_probe", "reliability_label": "authoritative"}],
            conn=self.conn,
        )
        b6_repo.upsert_trend_points(
            snapshot_id=None, tenant_id=self.tid_a, site_id=self.sid_a,
            report_date=today,
            points=[{"metric_key": "audits.aeo_score", "metric_value": 65.0, "source_key": "raw_html_probe", "reliability_label": "authoritative"}],
            conn=self.conn,
        )
        delta = aggregator.compute_trend_delta(self.sid_a, self.tid_a, "audits.aeo_score", window_days=7, as_of_date=today, conn=self.conn)
        self.assertEqual(delta["trend_status"], "ok")
        self.assertEqual(delta["delta"], -15.0)
        self.assertEqual(delta["pct_change"], -18.75)

    def test_alert_lifecycle_precedence_delivery_and_retention(self) -> None:
        # Seed defaults idempotently
        sr1 = alert_rules.seed_default_rules(self.sid_a, self.tid_a, conn=self.conn)
        sr2 = alert_rules.seed_default_rules(self.sid_a, self.tid_a, conn=self.conn)
        self.assertEqual((sr1["inserted"], sr2["inserted"]), (8, 0))

        # Enable subscription (still require_approval=True)
        b6_repo.upsert_site_subscription(
            self.sid_a, self.tid_a, enabled=True, require_approval=True,
            telegram_chat_id=99999, min_alert_severity="warning", max_alerts_per_day=5, conn=self.conn,
        )
        # Create tenant-scope rule and overriding site-scope rule with same rule_code
        alert_rules.create_alert_rule(
            tenant_id=self.tid_a, scope="tenant", site_id=None, rule_code="blk_override",
            name="Tenant rule", metric_key="ops.source_blocked_24h", comparator="count_gte",
            threshold=100, window_days=1, severity="warning", allow_unverified=True, notify_telegram=True, conn=self.conn,
        )
        alert_rules.create_alert_rule(
            tenant_id=self.tid_a, scope="site", site_id=self.sid_a, rule_code="blk_override",
            name="Site rule", metric_key="ops.source_blocked_24h", comparator="count_gte",
            threshold=1, window_days=1, severity="critical", allow_unverified=True, notify_telegram=True, conn=self.conn,
        )
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO source_fetches (tenant_id, site_id, source_key, status, reliability_label) VALUES (%s::uuid, %s::uuid, 'searxng_visibility', 'blocked', 'unverified')",
                (self.tid_a, self.sid_a),
            )

        # dry_run=True writes zero events and skips snapshot
        dr = alert_eval.evaluate_site_alerts(self.sid_a, tenant_id=self.tid_a, dry_run=True, take_snapshot=True, conn=self.conn)
        self.assertEqual(dr["snapshot_skipped"], "dry_run")
        self.assertEqual(alert_eval.list_site_alerts(self.sid_a, self.tid_a, conn=self.conn)["total"], 0)

        # Live eval triggers site override rule (not tenant) & queues pending_approval
        with mock.patch.dict(os.environ, {"ALERT_TELEGRAM_LIVE_SEND_ENABLED": "false"}, clear=False):
            res = alert_eval.evaluate_site_alerts(self.sid_a, tenant_id=self.tid_a, dry_run=False, conn=self.conn)
            self.assertEqual(res["triggered_count"], 1)
            ev_id = [d["event_id"] for d in res["decisions"] if d.get("event_id")][0]
            # Telegram /health compact active-alerts summary
            al_sum = bot_repo.get_site_alerts_summary(self.sid_a, tenant_id=self.tid_a, conn=self.conn)
            self.assertEqual(al_sum["open_count"], 1)
            self.assertEqual(al_sum["critical_open_count"], 1)

            deliv_list = alert_delivery.list_site_deliveries(self.sid_a, self.tid_a, conn=self.conn)["items"]
            self.assertEqual(len(deliv_list), 1)
            self.assertEqual(deliv_list[0]["status"], "pending_approval")
            # Kill-switch blocks approve -> DeliveryStateError (409)
            with self.assertRaises(alert_delivery.DeliveryStateError):
                alert_delivery.approve_delivery(deliv_list[0]["delivery_id"], tenant_id=self.tid_a, conn=self.conn)
            # mark-sent blocked on pending_approval
            with self.assertRaises(alert_delivery.DeliveryStateError):
                alert_delivery.mark_delivery_sent(deliv_list[0]["delivery_id"], status="sent", tenant_id=self.tid_a, conn=self.conn)

        # With kill-switch enabled: approve -> mark-sent
        with mock.patch.dict(os.environ, {"ALERT_TELEGRAM_LIVE_SEND_ENABLED": "true"}, clear=False):
            app_d = alert_delivery.approve_delivery(deliv_list[0]["delivery_id"], tenant_id=self.tid_a, actor_user_id=self.uid_admin, conn=self.conn)
            self.assertEqual(app_d["status"], "approved")
            sent_d = alert_delivery.mark_delivery_sent(app_d["delivery_id"], status="sent", tenant_id=self.tid_a, conn=self.conn)
            self.assertEqual(sent_d["status"], "sent")

        # Event lifecycle: ack (idempotent) -> snooze -> resolve -> 409 out of resolved
        ack1 = alert_eval.ack_alert_event(ev_id, tenant_id=self.tid_a, actor_user_id=self.uid_admin, conn=self.conn)
        ack2 = alert_eval.ack_alert_event(ev_id, tenant_id=self.tid_a, actor_user_id=self.uid_admin, conn=self.conn)
        self.assertEqual(ack1["status"], "acknowledged")
        self.assertEqual(ack2["status"], "acknowledged")
        snz = alert_eval.snooze_alert_event(ev_id, minutes=60, tenant_id=self.tid_a, conn=self.conn)
        self.assertEqual(snz["status"], "snoozed")
        res_ev = alert_eval.resolve_alert_event(ev_id, note="fixed", tenant_id=self.tid_a, conn=self.conn)
        self.assertEqual(res_ev["status"], "resolved")
        with self.assertRaises(alert_eval.ConflictStateError):
            alert_eval.ack_alert_event(ev_id, tenant_id=self.tid_a, conn=self.conn)
        with self.assertRaises(alert_eval.ConflictStateError):
            alert_eval.resolve_alert_event(ev_id, tenant_id=self.tid_a, conn=self.conn)

        # Retention pruning deletes only resolved old events, preserves active
        with self.conn.cursor() as cur:
            cur.execute("UPDATE alert_events SET resolved_at = NOW() - INTERVAL '200 days' WHERE event_id = %s::uuid", (ev_id,))
        pruned = provenance.prune_expired_records(conn=self.conn)
        self.assertGreaterEqual(pruned["alert_events_deleted"], 1)

    def test_rbac_viewer_editor_and_cross_tenant_isolation(self) -> None:
        # Cross-tenant X-Tenant-Id -> 404
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(
                target_tenant_id=self.tid_a,
                header_tenant_id=self.tid_b,
                actor_user_id=self.uid_editor,
                conn=self.conn,
            )
        self.assertEqual(ctx.exception.http_status, 404)
        # Viewer blocked on mutating & approved queue -> 403
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(target_tenant_id=self.tid_a, site_id=self.sid_a, actor_user_id=self.uid_viewer, mutating=True, conn=self.conn)
        self.assertEqual(ctx.exception.http_status, 403)
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(actor_user_id=self.uid_viewer, require_approved_queue_access=True, conn=self.conn)
        self.assertEqual(ctx.exception.http_status, 403)
        # Editor blocked on admin scope & approved queue -> 403
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(target_tenant_id=self.tid_a, actor_user_id=self.uid_editor, require_admin_scope=True, conn=self.conn)
        self.assertEqual(ctx.exception.http_status, 403)
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(actor_user_id=self.uid_editor, require_approved_queue_access=True, conn=self.conn)
        self.assertEqual(ctx.exception.http_status, 403)
        # Admin allowed on own tenant without user_site_access
        auth = b6_repo.authorize_b6_actor(target_tenant_id=self.tid_a, site_id=self.sid_a, actor_user_id=self.uid_admin, mutating=True, require_approved_queue_access=True, conn=self.conn)
        self.assertEqual(auth["tenant_id"], self.tid_a)

    def test_missing_actor_fails_closed_direct_and_over_http(self) -> None:
        from fastapi.testclient import TestClient

        for bad_actor in (None, "", "   "):
            with self.subTest(actor=repr(bad_actor)):
                with self.assertRaises(b6_repo.AuthorizationError) as ctx:
                    b6_repo.authorize_b6_actor(
                        target_tenant_id=self.tid_a,
                        actor_user_id=bad_actor,
                        conn=self.conn,
                    )
                self.assertEqual(ctx.exception.http_status, 403)

        # Missing actor + mismatched tenant header must fail closed before probing the target.
        with self.assertRaises(b6_repo.AuthorizationError) as ctx:
            b6_repo.authorize_b6_actor(
                target_tenant_id=self.tid_a,
                header_tenant_id=self.tid_b,
                conn=self.conn,
            )
        self.assertEqual(ctx.exception.http_status, 403)

        token = "t" * 32
        headers = {"Authorization": f"Bearer {token}"}
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": token}, clear=False):
            client = TestClient(worker_app.app)

            # Read route: no X-Actor-User-Id header -> 403.
            with mock.patch.object(
                worker_app,
                "_load_b6_site",
                return_value={"site_id": self.sid_a, "tenant_id": self.tid_a},
            ):
                read = client.get(f"/reports/site/{self.sid_a}/latest", headers=headers)
            self.assertEqual(read.status_code, 403, read.text[:300])

            # Mutating route: valid body, no X-Actor-User-Id header -> 403.
            create = client.post(
                "/alerts/rules",
                headers=headers,
                json={
                    "scope": "tenant",
                    "tenant_id": self.tid_a,
                    "rule_code": "missing_actor_probe",
                    "name": "Missing Actor Probe",
                    "metric_key": "ops.source_blocked_24h",
                    "comparator": "count_gte",
                    "threshold": 1,
                },
            )
            self.assertEqual(create.status_code, 403, create.text[:300])


if __name__ == "__main__":
    unittest.main(verbosity=2)
