"""Batch 4 regression tests: WF09 guard/deny bindings, Q&A formatting/hint, canonical_host
persistence (/sync + /audit/openaeo), WF99/WF10 admin-chat lookup, errorWorkflow wiring,
compose migration parity, dead token-counter write removal.

Run inside the worker container:  python tests/test_batch4_cleanup.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF_DIR = ROOT / "n8n-workflows"
COMPOSE = ROOT / "infra" / "docker-compose.yml"
SITE_VONDERA = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
ERROR_WF_ID = "wX0cKTsouWMEVztS"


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


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class WF09GuardTests(unittest.TestCase):
    def test_audit_guard_binds_user_id_uuid(self):
        guard = _node("09_telegram_site_brain_chat.json", "Audit RBAC & Rate Limit")
        repl = guard["parameters"]["options"]["queryReplacement"]
        self.assertIn("$('Parse Action').item.json.user_id", repl)
        self.assertNotIn("telegram_user_id", repl)

    def test_send_audit_denied_has_fallbacks(self):
        deny = _node("09_telegram_site_brain_chat.json", "Send Audit Denied")["parameters"]
        self.assertIn("$('Parse Action').item.json.chat_id", deny["chatId"])
        self.assertIn("||", deny["chatId"])
        self.assertIn("||", deny["text"])
        self.assertGreater(len(deny["text"]), 40)


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class WF09QnAFormattingTests(unittest.TestCase):
    def test_format_node_normalizes_digits_and_orders_fallbacks(self):
        js = _node("09_telegram_site_brain_chat.json", "Format Site Brain Q&A Reply")["parameters"]["jsCode"]
        self.assertIn("normDigits", js)
        self.assertIn("anyTierShown", js)
        self.assertIn("!anyTierShown", js)
        # staleness loop must come AFTER the pricing fallback block
        self.assertLess(js.index("pricing.sentence"), js.index("stale_audits"))
        # staleness note recommends /report <domain>, never /audit
        self.assertIn("/report", js)
        self.assertNotIn("إعادة تشغيل /audit", js)
        self.assertNotIn("re-run /audit", js)
        self.assertIn("s.domain", js)

    def test_prompt_staleness_hint_uses_report(self):
        js = _node("09_telegram_site_brain_chat.json", "Build Site Brain Q&A Prompt")["parameters"]["jsCode"]
        self.assertIn("/report ${a.domain}", js)
        self.assertIn("run /report <domain> to refresh the audit", js)
        self.assertNotIn("re-run /audit", js)


    def test_qa_sql_resolves_site_by_topic_when_classifier_domain_is_wrong(self):
        import psycopg2

        q = _node("09_telegram_site_brain_chat.json", "Load Site Brain Q&A Context")["parameters"]["query"]
        self.assertIn("site_token_scores", q)
        self.assertIn("target AS", q)
        user = "e88611fd-e48f-4017-87c5-585e2f3f0428"
        vondera_id = "0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7"
        boostrank_id = "b8ffb7fe-38e9-41e4-9198-387ddc667123"
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            cur.execute("DEALLOCATE ALL")
            cur.execute("PREPARE b4_qa(uuid, text, text) AS " + q.strip().rstrip(";"))
            cases = [
                # wrong classifier domain + Arabic brand token -> must resolve to vondera.app
                ("boostrank.net", "اسعار,فونديرا,مشاكلهم,seo,الاسباب,اسباب,plan", vondera_id, "vondera.app"),
                # legit boostrank tokens keep boostrank.net
                ("boostrank.net", "boostrank,seo,pricing,platform", boostrank_id, "boostrank.net"),
                # empty domain resolves by strongest topical match
                ("", "اسعار,فونديرا,seo,plan", vondera_id, "vondera.app"),
            ]
            for dom, toks, expect_id, expect_domain in cases:
                cur.execute("EXECUTE b4_qa(%s, %s, %s)", (user, dom, toks))
                cols = [c.name for c in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                self.assertTrue(rows, f"no rows for {dom}")
                self.assertEqual({r["domain"] for r in rows}, {expect_domain})
                self.assertEqual(str(rows[0]["resolved_site_id"]), expect_id)
            cur.execute("DEALLOCATE ALL")


class CanonicalHostPersistenceTests(unittest.TestCase):
    def test_sync_persists_canonical_host_and_llms_uses_it(self):
        from adapters.base import ContentItem
        from worker import app as app_mod

        item = ContentItem(
            external_id="custom_1", asset_type="page", language="en",
            url="https://www.shop.example/pricing", slug="pricing", title="Pricing", body_text="body",
        )

        class FakeAdapter:
            external_id_prefix = "custom_"
            allow_delete_on_sync = True

            def sync(self):
                return [item]

            def resolved_canonical_host(self):
                return "www.shop.example"

        saved_llms = {}
        with mock.patch.object(app_mod.store, "load_site", return_value={
            "domain": "shop.example", "canonical_host": None, "niche": None,
            "platform_adapter": "custom", "credentials": {},
        }), mock.patch.object(app_mod, "get_adapter", return_value=FakeAdapter()), \
                mock.patch.object(app_mod.store, "save_items", return_value={"synced": 1, "removed": 0}), \
                mock.patch.object(app_mod.store, "set_canonical_host", return_value=True) as set_host, \
                mock.patch.object(app_mod.store, "save_llms_txt",
                                  side_effect=lambda site_id, llms_item: (saved_llms.update(item=llms_item) or 123)):
            res = app_mod.sync(app_mod.SyncRequest(site_id=UUID(SITE_VONDERA)))
        set_host.assert_called_once_with(SITE_VONDERA, "www.shop.example")
        self.assertEqual(res["canonical_host"], "www.shop.example")
        self.assertEqual(saved_llms["item"].url, "https://www.shop.example/llms.txt")
        self.assertIn("https://www.shop.example/pricing", saved_llms["item"].body_text)

    def test_sync_keeps_existing_host_when_adapter_has_none(self):
        from adapters.base import ContentItem
        from worker import app as app_mod

        item = ContentItem(
            external_id="x_1", asset_type="page", language="en",
            url="https://www.shop.example/", slug="home", title="Home", body_text="body",
        )

        class FakeAdapter:
            external_id_prefix = "x_"
            allow_delete_on_sync = True

            def sync(self):
                return [item]

        with mock.patch.object(app_mod.store, "load_site", return_value={
            "domain": "shop.example", "canonical_host": "www.shop.example", "niche": None,
            "platform_adapter": "wordpress", "credentials": {"x": "y"},
        }), mock.patch.object(app_mod, "get_adapter", return_value=FakeAdapter()), \
                mock.patch.object(app_mod.store, "save_items", return_value={"synced": 1, "removed": 0}), \
                mock.patch.object(app_mod.store, "set_canonical_host", return_value=True) as set_host, \
                mock.patch.object(app_mod.store, "save_llms_txt", return_value=10):
            res = app_mod.sync(app_mod.SyncRequest(site_id=UUID(SITE_VONDERA)))
        set_host.assert_not_called()
        self.assertEqual(res["canonical_host"], "www.shop.example")

    def test_audit_openaeo_persists_canonical_host(self):
        from worker import app as app_mod

        report = {
            "domain": "shop.example",
            "canonical_origin": {"canonical_host": "www.shop.example", "requested_url": "https://shop.example/"},
            "problems": [],
        }

        def fake_run(cmd, capture_output=True, text=True, timeout=None, env=None):
            out_idx = cmd.index("--out") + 1
            Path(cmd[out_idx]).write_text(json.dumps(report), encoding="utf-8")
            return mock.Mock(returncode=0, stdout="", stderr="")

        site = {"site_id": SITE_VONDERA, "domain": "shop.example", "canonical_host": None}
        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch("adapters.shared.extractor_client._resolve_public", return_value=("shop.example", "93.184.216.34", 443)), \
                mock.patch.object(app_mod.store, "load_site_by_domain", return_value=site), \
                mock.patch.object(app_mod.store, "set_canonical_host", return_value=True) as set_host:
            res = app_mod.audit_openaeo(app_mod.OpenAEORequest(domain="shop.example"))
        set_host.assert_called_once_with(SITE_VONDERA, "www.shop.example")
        self.assertEqual(res["canonical_origin"]["canonical_host"], "www.shop.example")


class ErrorHandlerTests(unittest.TestCase):
    def test_no_admin_chat_placeholder_left(self):
        for f in WF_DIR.glob("*.json"):
            text = f.read_text(encoding="utf-8")
            self.assertNotIn("<TELEGRAM_ADMIN_CHAT_ID>", text, f"{f.name} still has the placeholder")

    def test_wf99_and_wf10_resolve_admin_chat_from_db(self):
        for fname, node_name in (("99_global_error_handler.json", "Resolve Admin Chat"),
                                 ("10_reconcile_stuck_items.json", "Resolve Admin Chat")):
            node = _node(fname, node_name)
            q = node["parameters"]["query"]
            self.assertIn("u.telegram_chat_id", q)
            self.assertIn("u.is_platform_admin", q)
            self.assertIn("u.is_active", q)
            wf = _wf(fname)
            ifnode = next(n for n in wf["nodes"] if n["name"] == "Has Admin Chat?")
            self.assertEqual(ifnode["type"], "n8n-nodes-base.if")
        tg = _node("99_global_error_handler.json", "Alert Admin in Telegram")["parameters"]
        self.assertIn("Resolve Admin Chat", tg["chatId"])
        self.assertIn("Error Trigger", tg["text"])
        tg10 = _node("10_reconcile_stuck_items.json", "Alert Admin")["parameters"]
        self.assertIn("Resolve Admin Chat", tg10["chatId"])
        self.assertIn("Needs a Human?", tg10["text"])

    def test_admin_chat_lookup_returns_owner_chat(self):
        import psycopg2

        q = _node("99_global_error_handler.json", "Resolve Admin Chat")["parameters"]["query"].rstrip(";")
        with psycopg2.connect("") as conn, conn.cursor() as cur:
            tenant_id = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO tenants (tenant_id, name, plan_tier) VALUES (%s::uuid, 'Synthetic Admin Lookup', 'agency')",
                (tenant_id,),
            )
            cur.execute(
                "INSERT INTO users (user_id, tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin, created_at) "
                "VALUES (%s::uuid, %s::uuid, 100000001, 100000001, 'admin-fixture@example.test', 'admin', TRUE, TRUE, '1970-01-01')",
                (str(uuid.uuid4()), tenant_id),
            )
            cur.execute(q)
            row = cur.fetchone()
            self.assertEqual(str(row[0]), "100000001")
            conn.rollback()

    def test_error_workflow_wired_on_01_to_10(self):
        seen = []
        for i in range(1, 11):
            files = [f for f in WF_DIR.glob(f"{i:02d}_*.json")]
            self.assertEqual(len(files), 1, f"workflow {i:02d} file missing")
            d = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual(d.get("settings", {}).get("errorWorkflow"), ERROR_WF_ID, files[0].name)
            seen.append(files[0].name[:2])
        self.assertEqual(len(seen), 10)
        d99 = _wf("99_global_error_handler.json")
        self.assertNotIn("errorWorkflow", d99.get("settings", {}))


class InfraCleanupTests(unittest.TestCase):
    def test_compose_mounts_migrations_013_014(self):
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("013_audit_integrity_and_canonical.sql:/docker-entrypoint-initdb.d/16_mig_013.sql", text)
        self.assertIn("014_telemetry_grain_and_geo_type.sql:/docker-entrypoint-initdb.d/17_mig_014.sql", text)
        self.assertIn("127.0.0.1:5678:5678", text)
        self.assertIn("N8N_WEBHOOK_URL", text)

    def test_dead_token_counter_write_removed(self):
        src = (ROOT / "worker" / "llm_orchestrator.py").read_text(encoding="utf-8")
        self.assertNotIn("tokens_used_current_month", src)
        for f in WF_DIR.glob("*.json"):
            self.assertNotIn("tokens_used_current_month", f.read_text(encoding="utf-8"), f.name)

    def test_all_workflow_json_valid(self):
        for f in WF_DIR.glob("*.json"):
            d = json.loads(f.read_text(encoding="utf-8"))
            self.assertIn("nodes", d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
