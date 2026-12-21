"""Batch 9.4 tests: data-driven site aliases, alias SQL resolution, unmatched-brand safety, guards.

Run inside the worker container:  python tests/test_batch9_4_site_aliases.py
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
ADMIN_USER = "e88611fd-e48f-4017-87c5-585e2f3f0428"
SITE_69 = "293c505b-bdac-4f1e-8e1d-1c0b364a11d1"
VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


def _bind_pg(query: str, values: dict[str, object]) -> tuple[str, list]:
    params: list = []

    def repl(m):
        params.append(values[m.group(1)])
        return "%s"

    escaped = query.replace("%", "%%")
    return re.sub(r"\$(\d+)", repl, escaped), params


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class SiteAliasSqlTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.query = _node(self.d, "Load Site Brain Q&A Context")["parameters"]["query"]

    def _execute(self, user_id: str, qa_domain: str, tokens: str, *, conn=None) -> list[dict]:
        pg, params = _bind_pg(self.query, {"1": user_id, "2": qa_domain, "3": tokens})
        own = conn is None
        if own:
            conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(pg, params)
                return cur.fetchall()
        finally:
            if own:
                conn.close()

    def _assert_single_site(self, rows: list[dict], domain: str, site_id: str):
        self.assertGreaterEqual(len(rows), 1, f"expected rows for {domain}")
        self.assertEqual({r["domain"] for r in rows}, {domain}, [r.get("domain") for r in rows])
        self.assertEqual(str(rows[0]["resolved_site_id"]), site_id)
        for r in rows:
            if r.get("url"):
                self.assertEqual(domain in r["url"], True, r["url"])

    def test_market_json_has_aliases_and_preserves_future_keys(self):
        conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT domain, market_json FROM sites WHERE domain IN ('69r7r7a.shop','vondera.app','boostrank.net')")
                data = {r["domain"]: r["market_json"] for r in cur.fetchall()}
            self.assertIsInstance(data["69r7r7a.shop"].get("aliases"), list)
            self.assertIn("رحرحة", data["69r7r7a.shop"]["aliases"])
            self.assertIn("فونديرا", data["vondera.app"]["aliases"])
            self.assertIn("بوست رانك", data["boostrank.net"]["aliases"])
        finally:
            conn.close()

    def test_sql_alias_matching_arabic_brand_resolves_strictly_69(self):
        rows = self._execute(ADMIN_USER, "", "اسعار,رحرحه,مشاكلهم,seo,الاسباب,plan")
        self._assert_single_site(rows, "69r7r7a.shop", SITE_69)
        self.assertFalse(any("vondera.app" in str(r.get("url") or "") for r in rows))
        self.assertFalse(any(r.get("domain") == "vondera.app" for r in rows))

    def test_sql_alias_normalization_variants_and_mixed_latin(self):
        for toks in ("اسعار,رحرحه", "اسعار,رحرحة", "اسعار,69,r7r7a", "اسعار,69,r7r7a,shop"):
            with self.subTest(tokens=toks):
                rows = self._execute(ADMIN_USER, "", toks)
                self._assert_single_site(rows, "69r7r7a.shop", SITE_69)
        rows = self._execute(ADMIN_USER, "", "اسعار,فونديرا,seo,plan")
        self._assert_single_site(rows, "vondera.app", VONDERA)
        rows = self._execute(ADMIN_USER, "", "اسعار,بوست,رانك,seo")
        self._assert_single_site(rows, "boostrank.net", BOOSTRANK)
        rows = self._execute(ADMIN_USER, "", "اسعار,بوسترانك")
        self._assert_single_site(rows, "boostrank.net", BOOSTRANK)

    def test_unpermitted_and_unknown_brands_never_fall_back(self):
        # Unknown placeholder brand: empty scope placeholder row only.
        for toks in ("اسعار,براند,مجهول", "اسعار,شوبفاي"):
            with self.subTest(tokens=toks):
                rows = self._execute(ADMIN_USER, "", toks)
                self.assertLessEqual(len(rows), 1)
                for r in rows:
                    self.assertIsNone(r["domain"])
                    self.assertIsNone(r["resolved_site_id"])
                    self.assertEqual(r["site_audits"], [])
                    self.assertEqual(r["site_sync_state"], [])
                    self.assertEqual(r["site_health"], [])

        # External tenant user granted only vondera.app asking about رحرحة (not permitted for them).
        conn = psycopg2.connect("")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (tenant_id, email, role, is_active) "
                    "SELECT tenant_id, 'b94_external@example.invalid', 'viewer', true FROM users WHERE user_id = %s::uuid "
                    "RETURNING user_id",
                    (ADMIN_USER,),
                )
                ext_uid = str(cur.fetchone()[0])
                cur.execute(
                    "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s::uuid, %s::uuid, false, true)",
                    (ext_uid, VONDERA),
                )
                rows = self._execute(ext_uid, "", "اسعار,رحرحه,مشاكلهم,seo,الاسباب,plan", conn=conn)
                self.assertLessEqual(len(rows), 1)
                for r in rows:
                    self.assertIsNone(r["domain"])
                    self.assertIsNone(r["resolved_site_id"])
                    self.assertEqual(r["site_audits"], [])
                # Sanity: same external user can resolve their permitted site by alias.
                rows_ok = self._execute(ext_uid, "", "اسعار,فونديرا,seo", conn=conn)
                self._assert_single_site(rows_ok, "vondera.app", VONDERA)
            conn.rollback()
        finally:
            conn.close()

    def test_sql_has_alias_cte_meaningful_tokens_and_health_context(self):
        q = self.query
        for needle in (
            "market_json->'aliases'",
            "jsonb_array_elements_text",
            "alias_sites AS (",
            "match_source = 'alias'",
            "meaningful_tokens",
            "meaningful_count",
            "meaningful_score",
            "health_signals AS (",
            "v_site_health_signals",
            "health_signals.health_context AS site_health",
        ):
            self.assertIn(needle, q, f"missing SQL element: {needle}")


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class WorkflowBatch94GuardrailTests(unittest.TestCase):
    def test_zero_env_and_retry_policy(self):
        d = _wf()
        for n in d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")
        tg = [n for n in d["nodes"] if n["type"].endswith(".telegram")]
        self.assertEqual([n["name"] for n in tg if n.get("retryOnFail")], ["Send Onboarding Reply"])
        so = _node(d, "Send Onboarding Reply")
        self.assertEqual(int(so.get("maxTries")), 2)
        self.assertEqual(int(so.get("waitBetweenTries")), 2000)

    def test_zero_hardcoded_client_domains_and_aliases_in_workflow(self):
        raw = WF09.read_text(encoding="utf-8")
        for needle in ("69r7r7a.shop", "vondera.app", "boostrank.net", "r7r7a", "رحرحة", "فونديرا"):
            self.assertEqual(raw.count(needle), 0, f"hardcoded client domain/alias in WF09: {needle}")

    def test_alias_wiring_in_router_evaluate_extract(self):
        d = _wf()
        enq = _node(d, "Enforce RBAC Scope")["parameters"]["query"]
        self.assertIn("permitted_sites", enq)
        self.assertIn("market_json->'aliases'", enq)
        router = _node(d, "Build Intent Router Prompt")["parameters"]["jsCode"]
        self.assertIn("permittedSites", router)
        self.assertIn("aliases", router)
        self.assertIn("NEVER guess a site from generic words", router)
        ev = _node(d, "Evaluate LLM Intent")["parameters"]["jsCode"]
        for needle in ("normMatch", "aliasDomain", "unmatchedBrand", "siteChips", "route_mode: 'clarify'"):
            self.assertIn(needle, ev)
        ex = _node(d, "Extract QA Search Tokens")["parameters"]["jsCode"]
        for needle in ("aliasDomain", "unmatched_brand", "explicitPermitted", "aliasDomain === qaDomain"):
            self.assertIn(needle, ex)

    def test_sparse_prompt_grounding_wired(self):
        js = _node(_wf(), "Build Site Brain Q&A Prompt")["parameters"]["jsCode"]
        for needle in (
            "SITE HEALTH & SPARSE-SITE EVIDENCE",
            "pricing is not available in the crawled data",
            "Never invent, estimate or borrow prices from another site",
            "Technical SEO plan / CWV: unverified",
            "GEO unverified",
            "healthSignals",
        ):
            self.assertIn(needle, js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
