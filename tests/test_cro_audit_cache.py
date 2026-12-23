"""CRO audit cache and vision determinism tests."""
from __future__ import annotations

import json
import unittest
import uuid
import sys
from pathlib import Path
from unittest import mock

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import cro_audit, store


class CroAuditCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.domain = f"cro-cache-{cls.suffix}.example"
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        with cls.conn.cursor() as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"cro-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, is_active) VALUES (%s, %s, 'custom', 9911000000202, true) RETURNING site_id",
                (cls.tenant_id, cls.domain),
            )
            cls.site_id = str(cur.fetchone()[0])

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (cls.tenant_id,))
        cls.conn.close()

    def test_vision_temperature_is_zero(self):
        payload = {
            "overall_score": 42, "cta_score": 40, "ux_score": 45,
            "mobile_score": 50, "trust_score": 20,
            "executive_summary": "fixture", "p0_critical": [], "p1_high": [], "p2_medium": [],
        }
        with mock.patch.object(cro_audit, "llm_complete", return_value={"content": json.dumps(payload), "model_used": "fixture-vision"}) as mocked:
            result = cro_audit._run_vision_critique("https://shop.example/", "custom", "en", {}, None, None)
        self.assertIsInstance(result, dict)
        self.assertEqual(mocked.call_args.kwargs.get("temperature"), 0.0)

    def test_latest_valid_audit_is_reused_within_ttl(self):
        report = {
            "url": f"https://{self.domain}/",
            "audit_status": "ok",
            "overall_score": 42,
            "cta_score": 40,
            "ux_score": 45,
            "mobile_score": 50,
            "trust_score": 20,
            "vision_mode": "multimodal (fixture-vision)",
            "executive_summary": "fixture summary",
            "p0_critical": [{"title": "fixture p0", "fix": "fixture fix"}],
            "p1_high": [],
            "p2_medium": [],
            "dom_metrics": {"desktop": {"html_bytes": 1000}},
            "vision_findings": {
                "vision_model": "fixture-vision",
                "executive_summary": "fixture summary",
                "p0_critical": [{"title": "fixture p0", "fix": "fixture fix"}],
                "p1_high": [],
                "p2_medium": [],
            },
            "action_plan_md": "# CRO fixture",
        }
        saved_id = store.save_cro_ux_audit(self.site_id, report)
        cached = store.get_latest_cro_ux_audit(self.site_id, f"https://{self.domain}/", max_age_seconds=1800)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["audit_id"], saved_id)
        self.assertEqual(cached["overall_score"], 42)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["p0_critical"][0]["title"], "fixture p0")
        self.assertIsNone(store.get_latest_cro_ux_audit(self.site_id, f"https://{self.domain}/", max_age_seconds=0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
