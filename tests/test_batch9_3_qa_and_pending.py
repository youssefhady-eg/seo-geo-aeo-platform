"""Batch 9.3 tests: Q&A site-scope SQL, pending-arg state DB contract, no secrets/env, retry policy.

Run inside the worker container:  python tests/test_batch9_3_qa_and_pending.py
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

from worker import store  # noqa: E402

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
ADMIN_USER = "e88611fd-e48f-4017-87c5-585e2f3f0428"
BOOSTRANK = "b8ffb7fe-38e9-41e4-9198-387ddc667123"
VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
SITE_69 = "293c505b-bdac-4f1e-8e1d-1c0b364a11d1"
TEST_CHAT = 999999999902


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


def _bind_pg(query: str, values: dict[str, object]) -> tuple[str, list]:
    """Converts n8n $N placeholders to psycopg2 %s and builds the ordered param list."""
    params: list = []
    def repl(m):
        params.append(values[m.group(1)])
        return "%s"
    # psycopg2 treats literal % specially when params are passed; double them before swapping $N.
    escaped = query.replace("%", "%%")
    pg = re.sub(r"\$(\d+)", repl, escaped)
    return pg, params


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class QaSiteScopeSqlTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.qnode = _node(self.d, "Load Site Brain Q&A Context")
        self.query = self.qnode["parameters"]["query"]

    def test_sql_has_rbac_requested_site_and_no_keyword_override(self):
        assert "requested_site AS (" in self.query
        req_block = self.query[self.query.index("requested_site AS ("):self.query.index("best_site AS (")]
        self.assertIn("JOIN user_site_access usa", req_block)
        self.assertIn("usa.user_id = $1::uuid", req_block)
        self.assertIn("usa.can_chat = TRUE", req_block)
        self.assertIn("s.is_active", req_block)
        # topic override is allowed ONLY when the requested domain itself was not named in the
        # message (domain_score = 0); an explicit domain mention always wins.
        self.assertIn("rq.domain_score = 0", self.query)
        self.assertIn("domain_score", self.query)
        self.assertIn("WHEN $2 <> '' THEN COALESCE(", self.query)
        self.assertIn("WHEN rq.site_id IS NOT NULL THEN rq.site_id", self.query)
        self.assertIn("($2 = '' AND (SELECT site_id FROM target) IS NULL)", self.query)

    def test_live_sql_explicit_site_never_returns_vondera_rows(self):
        pg, params = _bind_pg(self.query, {
            "1": ADMIN_USER, "2": "69r7r7a.shop", "3": "69r7r7a,shop",
        })
        conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(pg, params)
                rows = cur.fetchall()
            self.assertGreaterEqual(len(rows), 1)
            for r in rows:
                self.assertEqual(r["domain"], "69r7r7a.shop", dict(r))
                if r.get("url"):
                    self.assertNotIn("vondera.app", r["url"])
                self.assertIsNone(r.get("search_metrics_30d"))
            self.assertEqual(str(rows[0]["resolved_site_id"]), SITE_69)
        finally:
            conn.close()

    def test_live_sql_explicit_vondera_and_unpermitted_site(self):
        conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                pg, params = _bind_pg(self.query, {"1": ADMIN_USER, "2": "vondera.app", "3": "vondera"})
                cur.execute(pg, params)
                rows = cur.fetchall()
                self.assertGreaterEqual(len(rows), 1)
                self.assertTrue(all(r["domain"] == "vondera.app" for r in rows))
                pg, params = _bind_pg(self.query, {"1": ADMIN_USER, "2": "unpermitted.example", "3": "unpermitted"})
                cur.execute(pg, params)
                rows = cur.fetchall()
                # empty scope placeholder row only: no site data, no fallback to vondera/boostrank
                self.assertLessEqual(len(rows), 1)
                for r in rows:
                    self.assertIsNone(r["domain"])
                    self.assertIsNone(r["url"])
                    self.assertIsNone(r["resolved_site_id"])
                    self.assertEqual(r["site_audits"], [])
                    self.assertEqual(r["site_sync_state"], [])
        finally:
            conn.close()

    def test_extract_tokens_and_evaluate_domain_resolution_wiring(self):
        ev = _node(self.d, "Evaluate LLM Intent")["parameters"]["jsCode"]
        for needle in ("explicitDomains", "barePermitted", "if (explicitDom) qaDom = explicitDom", "explicitDomains.length === 1"):
            self.assertIn(needle, ev)
        # No chat-history injection nodes exist in WF09 (leak was SQL target override, not history)
        blob = json.dumps(self.d)
        self.assertNotIn("chat_history", blob)
        self.assertNotIn("chatHistory", blob)


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class PendingStateDbTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.pnode = _node(self.d, "Apply Pending State")
        self.pquery = self.pnode["parameters"]["query"]

    def test_apply_pending_sql_shape(self):
        for needle in (
            "DELETE FROM telegram_onboarding_state", "mode = 'await_arg'",
            "INSERT INTO telegram_onboarding_state (chat_id, mode, step, payload, updated_at)",
            "'await_arg'", "jsonb_build_object('telegram_user_id', $4::bigint)",
            "ON CONFLICT (chat_id) DO UPDATE", "updated_at = NOW()", "WHERE $5::boolean",
        ):
            self.assertIn(needle, self.pquery)
        # Parse Action emits pending fields and TTL gate
        pa = _node(self.d, "Parse Action")["parameters"]["jsCode"]
        for needle in ("PENDING_CMDS", "PENDING_TTL_MS = 5 * 60 * 1000", "pending_write", "pending_step", "pendingFresh", "pendingExpired"):
            self.assertIn(needle, pa)
        conn = {n["name"] for n in self.d["nodes"]}
        self.assertIn("Apply Pending State", conn)
        self.assertIn("Restore Parsed Action", conn)

    def test_apply_pending_sql_roundtrip_rollback(self):
        pg, params = _bind_pg(self.pquery, {
            "1": TEST_CHAT, "2": True, "3": "health", "4": 6473789279, "5": True,
        })
        pg_clear, params_clear = _bind_pg(self.pquery, {
            "1": TEST_CHAT, "2": True, "3": "", "4": 6473789279, "5": False,
        })
        conn = psycopg2.connect("")
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = %s", (TEST_CHAT,))
                cur.execute(pg, params)
                cur.execute("SELECT mode, step, payload, updated_at FROM telegram_onboarding_state WHERE chat_id = %s", (TEST_CHAT,))
                row = cur.fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["mode"], "await_arg")
                self.assertEqual(row["step"], "health")
                self.assertEqual(int(row["payload"]["telegram_user_id"]), 6473789279)
                cur.execute(pg_clear, params_clear)
                cur.execute("SELECT 1 FROM telegram_onboarding_state WHERE chat_id = %s", (TEST_CHAT,))
                self.assertIsNone(cur.fetchone())
            conn.rollback()
        finally:
            conn.close()

    def test_live_owner_chat_state_is_clean(self):
        with store.transaction() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM telegram_onboarding_state WHERE chat_id = 6473789279")
            self.assertEqual(int(cur.fetchone()["n"]), 0)


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class WorkflowGuardrailTests(unittest.TestCase):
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

    def test_no_client_domains_hardcoded_in_workflow(self):
        raw = WF09.read_text(encoding="utf-8")
        for dom in ("boostrank.net", "vondera.app", "69r7r7a.shop", "wp_sandbox"):
            self.assertEqual(raw.count(dom), 0, f"hardcoded client domain {dom} in WF09")

    def test_parse_action_restore_wiring(self):
        d = _wf()
        conns = d["connections"]
        self.assertEqual(conns["Parse Action"]["main"][0][0]["node"], "Apply Pending State")
        self.assertEqual(conns["Apply Pending State"]["main"][0][0]["node"], "Restore Parsed Action")
        self.assertEqual(conns["Restore Parsed Action"]["main"][0][0]["node"], "Route Action")
        restore = _node(d, "Restore Parsed Action")["parameters"]["jsCode"]
        self.assertIn("$('Parse Action').first().json", restore)


if __name__ == "__main__":
    unittest.main(verbosity=2)
