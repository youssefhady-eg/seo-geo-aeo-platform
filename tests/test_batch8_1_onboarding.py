"""Batch 8.1 regression tests: onboarding credential guard + Telegram onboarding retry + 69r7r7a unblock.

Run inside the worker container:  python tests/test_batch8_1_onboarding.py
"""
from __future__ import annotations

import json
import sys
import unittest
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import store  # noqa: E402

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _node(d: dict, name: str) -> dict:
    return next(n for n in d["nodes"] if n["name"] == name)


_WF09_LEGACY_SKIP_REASON = "WF09 legacy 87-node internals archived at commit 214dd04; active WF 09 is thin relay"


def _wf09_is_legacy() -> bool:
    try:
        _d = json.loads((ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json").read_text(encoding="utf-8"))
        return len(_d.get("nodes", [])) > 20 or any(n.get("name") == "Load Site Brain Q&A Context" for n in _d.get("nodes", []))
    except Exception:
        return True


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class OnboardingCredentialGuardTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.js = _node(self.d, "Process Onboarding Step")["parameters"]["jsCode"]

    def test_parse_creds_handles_skip_and_empty_input(self):
        self.assertIn("const raw = stripInvisible(rawArgs).trim();", self.js)
        self.assertIn("if (!raw || raw.toLowerCase() === 'skip') return null;", self.js)
        self.assertIn("const usableCreds = (creds) => !!creds && typeof creds === 'object'", self.js)

    def test_credentials_step_falls_back_to_custom_public_crawl(self):
        # credentials branch defaults to custom when no usable credentials are supplied
        self.assertIn("const effectivePlat = creds ? requestedPlat : 'custom';", self.js)
        self.assertIn("platform_adapter: effectivePlat,", self.js)
        self.assertIn("public crawl, no ${esc(requestedPlat)} credentials supplied", self.js)
        # subdomain credentials branch has the same fallback
        self.assertIn("const effectivePlat = (plat === 'custom' || creds) ? plat : 'custom';", self.js)
        self.assertIn("public crawl, no ${esc(plat)} credentials supplied", self.js)
        # valid credentials still preserve the selected non-custom adapter
        self.assertIn("const creds = usableCreds(parsed) ? parsed : null;", self.js)

    def test_workflow_has_zero_env_references(self):
        for n in self.d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class OnboardingTelegramRetryTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()

    def test_send_onboarding_reply_retries_on_connection_drop(self):
        n = _node(self.d, "Send Onboarding Reply")
        self.assertTrue(n.get("retryOnFail"))
        self.assertEqual(int(n.get("maxTries")), 2)
        self.assertEqual(int(n.get("waitBetweenTries")), 2000)
        self.assertEqual(n["parameters"]["additionalFields"]["parse_mode"], "HTML")
        self.assertIn("Process Onboarding Step", n["parameters"]["chatId"])
        self.assertIn("Process Onboarding Step", n["parameters"]["text"])

    def test_retry_only_enabled_where_duplicate_send_is_acceptable(self):
        # Minimal: only the idempotent onboarding confirmation retries; approval/publish/Q&A
        # sends keep retry disabled to avoid duplicate cards or duplicated multi-chunk replies.
        telegram_nodes = [n for n in self.d["nodes"] if n["type"].endswith(".telegram")]
        with_retry = [n["name"] for n in telegram_nodes if n.get("retryOnFail")]
        self.assertEqual(with_retry, ["Send Onboarding Reply"])
        self.assertGreaterEqual(len(telegram_nodes), 20)


class Live69r7r7aUnblockTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_69r7r7a_adapter_is_custom_with_zero_credentials(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT s.site_id, s.platform_adapter, "
                "(SELECT COUNT(*) FROM site_credentials sc WHERE sc.site_id = s.site_id) AS cred_rows "
                "FROM sites s WHERE s.domain = '69r7r7a.shop'"
            )
            row = cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["platform_adapter"], "custom")
        self.assertEqual(int(row["cred_rows"]), 0)

    @unittest.skipUnless(os.environ.get("RUN_LIVE_DATA_TESTS") == "1", "requires populated live seo_brain client fixtures")
    def test_69r7r7a_has_no_stuck_onboarding_state_and_brain_items_exist(self):
        with store.transaction() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM telegram_onboarding_state "
                "WHERE payload->>'domain' = '69r7r7a.shop'"
            )
            self.assertEqual(int(cur.fetchone()["n"]), 0)
            cur.execute(
                "SELECT COUNT(*) AS n FROM site_brain_items i JOIN sites s USING (site_id) "
                "WHERE s.domain = '69r7r7a.shop' AND COALESCE(i.slug,'') <> 'llms.txt'"
            )
            self.assertGreaterEqual(int(cur.fetchone()["n"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
