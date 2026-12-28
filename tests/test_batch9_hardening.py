"""Batch 9 hardening tests: prune guard, /sites RBAC SQL, dead-module removal, WF09 invariants.

Run inside the worker container:  python tests/test_batch9_hardening.py
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import unittest
import os
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.custom import adapter as custom_adapter  # noqa: E402
from worker import store  # noqa: E402

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
ADMIN_USER = "e88611fd-e48f-4017-87c5-585e2f3f0428"
TENANT = "095cba5f-1db0-4b7a-82d1-565da2af3be9"
VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


def _sites_sql() -> str:
    js = _node(_wf(), "Prepare Command")["parameters"]["jsCode"]
    m = re.search(r"cmd === 'sites'\)\s*\{\s*sql = `([\s\S]*?)`;", js)
    assert m, "/sites SQL block not found in Prepare Command"
    return m.group(1)


class PruneGuardTests(unittest.TestCase):
    def test_broken_sitemap_blocks_prune_even_with_many_rows(self):
        for status in ("soft_200_html", "parse_error", "fetch_error"):
            allow, reason = store.prune_guard(30, 30, status, False)
            self.assertFalse(allow, status)
            self.assertEqual(reason, f"sitemap_{status}")

    def test_sharp_drop_blocks_prune_and_force_prune_overrides(self):
        allow, reason = store.prune_guard(20, 6, "ok", False)
        self.assertFalse(allow)
        self.assertEqual(reason, "sharp_drop:6/20")
        allow, reason = store.prune_guard(20, 6, "soft_200_html", True)
        self.assertTrue(allow)
        self.assertIsNone(reason)
        allow, reason = store.prune_guard(30, 1, "parse_error", True)
        self.assertTrue(allow)

    def test_healthy_delta_and_boundary_prune_normally(self):
        self.assertEqual(store.prune_guard(20, 18, "ok", False), (True, None))
        self.assertEqual(store.prune_guard(20, 10, "ok", False), (True, None))  # 50% is not < 50%
        self.assertEqual(store.prune_guard(20, 10, None, False), (True, None))

    def test_small_site_prunes_normally_unless_sitemap_broken(self):
        self.assertEqual(store.prune_guard(5, 1, "missing", False), (True, None))
        self.assertEqual(store.prune_guard(9, 0, None, False), (True, None))
        allow, reason = store.prune_guard(5, 5, "soft_200_html", False)
        self.assertFalse(allow)
        self.assertEqual(reason, "sitemap_soft_200_html")

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_count_synced_items_excludes_llms(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT s.site_id, COUNT(*) FILTER (WHERE starts_with(i.external_id,'custom_') "
                "AND COALESCE(i.slug,'') <> 'llms.txt') AS n "
                "FROM sites s JOIN site_brain_items i USING (site_id) "
                "WHERE s.domain='69r7r7a.shop' GROUP BY s.site_id"
            )
            row = cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(store.count_synced_items(str(row["site_id"]), "custom_"), int(row["n"]))
        self.assertGreaterEqual(int(row["n"]), 1)


class SitemapStatusAndSyncWiringTests(unittest.TestCase):
    def test_sitemap_status_summarizer(self):
        s = custom_adapter._summarize_sitemap_status
        self.assertEqual(s(["missing", "missing"]), "missing")
        self.assertEqual(s(["soft_200_html", "missing"]), "soft_200_html")
        self.assertEqual(s(["fetch_error", "ok"]), "ok")
        self.assertEqual(s(["parse_error", "fetch_error"]), "parse_error")
        self.assertEqual(s([]), "missing")

    def test_custom_adapter_tracks_sitemap_status(self):
        a = custom_adapter.CustomAdapter("example.com")
        self.assertIsNone(a.sitemap_status)
        src = inspect.getsource(custom_adapter.CustomAdapter._discover_urls)
        self.assertIn("_summarize_sitemap_status", src)
        self.assertIn("self.sitemap_status =", src)
        self.assertIn("soft_200_html", src)
        self.assertIn("parse_error", src)

    def test_app_sync_force_prune_and_guard_wiring(self):
        src = (ROOT / "worker" / "app.py").read_text(encoding="utf-8")
        for needle in (
            "class SyncRequest(BaseModel):\n    site_id: UUID\n    force_prune: bool = False",
            "store.count_synced_items(",
            "store.prune_guard(",
            '"prune_skipped": prune_skipped',
            '"prune_reason": (prune_reason if prune_skipped else None)',
            "allow_delete=(adapter_allow_delete and allow_prune)",
        ):
            self.assertIn(needle, src)
        store_src = inspect.getsource(store)
        self.assertIn("BROKEN_SITEMAP_STATUSES", store_src)
        self.assertIn("def prune_guard(", store_src)
        self.assertIn("def count_synced_items(", store_src)


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class Wf09SitesTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.sql = _sites_sql()

    def test_zero_env_and_help_lists_sites(self):
        for n in self.d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")
        pc = _node(self.d, "Prepare Command")["parameters"]["jsCode"]
        self.assertIn("<code>/sites</code> — List active sites (adapter, credentials, pages, plan counts)", pc)

    def test_sites_sql_selects_no_credential_values_and_has_rbac(self):
        for needle in (
            "is_platform_admin", "user_site_access", "u.user_id = $1::uuid", "u.is_active",
            "v_site_search_readiness", "has_site_credentials", "credential_status", "canonical_host", "pages_count",
            "blog_post_count", "last_synced_at", "p0_count", "p1_count", "p2_count", "plan_at",
        ):
            self.assertIn(needle, self.sql)
        lowered = self.sql.lower()
        self.assertIsNone(re.search(r"\bsite_credentials\b", lowered), "must not query site_credentials directly")
        for forbidden in (
            "encrypted_payload", "api_key", "access_token", "oauth_token",
            "manager_token", "app_password", "admin_access_token", "api_secret",
        ):
            self.assertNotIn(forbidden, lowered)
        # n8n's Postgres role (seo_app) has no SELECT on site_credentials; the boolean view is granted.
        with store.transaction() as cur:
            cur.execute(
                "SELECT has_table_privilege('seo_app', 'site_credentials', 'SELECT') AS cred_direct, "
                "has_table_privilege('seo_app', 'v_site_search_readiness', 'SELECT') AS view_ok"
            )
            priv = cur.fetchone()
        self.assertFalse(bool(priv["cred_direct"]))
        self.assertTrue(bool(priv["view_ok"]))

    def test_platform_admin_sees_active_sites_live(self):
        with store.transaction() as cur:
            cur.execute(self.sql.replace("$1", "%s"), (ADMIN_USER,))
            payload = cur.fetchone()["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        sites = payload["sites"]
        self.assertEqual(int(payload["count"]), len(sites))
        domains = [s["domain"] for s in sites]
        for dom in ("69r7r7a.shop", "boostrank.net", "vondera.app"):
            self.assertIn(dom, domains)
        by_domain = {s["domain"]: s for s in sites}
        s69 = by_domain["69r7r7a.shop"]
        self.assertEqual(s69["platform_adapter"], "custom")
        self.assertEqual(s69["credential_status"], "public crawl")
        self.assertGreaterEqual(int(s69["pages_count"]), 1)
        v = by_domain["vondera.app"]
        self.assertIn(v["credential_status"], ("stored", "public crawl"))
        self.assertIn("p0_count", v)
        self.assertIn("plan_at", v)
        for s in sites:
            self.assertNotIn("encrypted_payload", s)
            self.assertNotIn("credentials", s)
            self.assertNotIn("api_key", s)

    def test_external_tenant_user_sees_only_granted_site(self):
        conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "INSERT INTO users (tenant_id, role, is_platform_admin, is_active, telegram_user_id) "
                    "VALUES (%s::uuid, 'editor', false, true, %s) RETURNING user_id",
                    (TENANT, 999999999901),
                )
                uid = str(cur.fetchone()["user_id"])
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) "
                    "VALUES (%s::uuid, %s::uuid, false, true)",
                    (uid, VONDERA),
                )
                cur.execute(self.sql.replace("$1", "%s"), (uid,))
                payload = cur.fetchone()["payload"]
            conn.rollback()
        finally:
            conn.close()
        if isinstance(payload, str):
            payload = json.loads(payload)
        self.assertEqual([s["domain"] for s in payload["sites"]], ["vondera.app"])
        self.assertEqual(int(payload["count"]), 1)


class DeadFilesAndReadmeTests(unittest.TestCase):
    DEAD = ("gsc_url_inspection.py", "snapshot_rollback.py", "webp_media.py")

    def test_dead_files_removed(self):
        for name in self.DEAD:
            self.assertFalse((ROOT / "adapters" / "shared" / name).exists(), name)

    def test_zero_live_imports_or_workflow_refs(self):
        mods = ("gsc_url_inspection", "snapshot_rollback", "webp_media")
        roots = [ROOT / "worker", ROOT / "adapters", ROOT / "scripts", ROOT / "n8n-workflows"]
        hits = []
        for root in roots:
            for path in root.rglob("*"):
                if path.is_dir() or "__pycache__" in path.parts or path.suffix not in (".py", ".json", ".mjs", ".js", ".yml", ".yaml"):
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                for mod in mods:
                    if mod in text:
                        hits.append(f"{path.relative_to(ROOT)}:{mod}")
        for path in (ROOT / "tests").glob("*.py"):
            if path.name in ("test_batch7_correlation.py", "test_batch9_hardening.py"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for mod in mods:
                if mod in text:
                    hits.append(f"{path.relative_to(ROOT)}:{mod}")
        self.assertEqual(hits, [], f"dead-module references remain: {hits}")

    def test_readme_has_no_dead_markers(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for mod in ("gsc_url_inspection", "snapshot_rollback", "webp_media"):
            self.assertNotIn(mod, readme)
        self.assertNotIn("DEAD", readme)
        self.assertNotIn(":::dead", readme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
