"""Batch 10.3 tests: thin WF 09 relay structural invariants."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
FORBIDDEN = ("vondera", "boostrank", "69r7r7a", "r7r7a", "رحرحة", "فونديرا")
WORKER_PATHS = ["/audit/openaeo", "/audit/cro-ux", "/discover-subdomains", "/site/health", "/publish", "/undo", "/llm/complete"]
WEBHOOK_PATHS = ["/webhook/provision-site", "/webhook/sync-site-brain", "/webhook/run-audit-report", "/webhook/research-calendar", "/webhook/onpage-optimize"]


def _wf() -> dict:
    return json.loads(WF09.read_text(encoding="utf-8"))


def _targets(wf: dict, source: str, output: int = 0) -> list[str]:
    main = wf["connections"].get(source, {}).get("main", [])
    branch = main[output] if output < len(main) else []
    return [c["node"] for c in branch]


class ThinRelayStructureTests(unittest.TestCase):
    def setUp(self):
        self.wf = _wf()
        self.nodes = {n["name"]: n for n in self.wf["nodes"]}

    def test_node_count_and_identity(self):
        self.assertLessEqual(len(self.wf["nodes"]), 21)
        self.assertEqual(len(self.wf["nodes"]), 21)
        self.assertEqual(self.wf.get("id"), "OcIwli4L2eladdx5")
        self.assertEqual(self.wf.get("settings", {}).get("errorWorkflow"), "wX0cKTsouWMEVztS")
        trigger = self.nodes["Telegram Chat & Callback Trigger"]
        self.assertEqual(trigger["type"], "n8n-nodes-base.webhook")
        self.assertEqual(trigger["id"], "w09_tg_trigger")
        self.assertEqual(trigger["webhookId"], "260c772b-b3a3-4b72-947e-c5090cc75e69")
        self.assertEqual(trigger["parameters"]["httpMethod"], "POST")
        self.assertEqual(trigger["parameters"]["path"], "260c772b-b3a3-4b72-947e-c5090cc75e69/webhook")
        self.assertEqual(trigger["parameters"]["authentication"], "headerAuth")

    def test_required_nodes_and_connections(self):
        required = {
            "Telegram Chat & Callback Trigger", "Normalize Update", "Respond 200", "Call Worker /bot/handle",
            "Validate Worker Response", "Has Answer?", "Answer Callback Query", "Prepare Reply",
            "Has Reply Chunks?", "Send Reply Chunks", "Prepare Actions", "Is Worker Action?",
            "Call Worker Action", "Call N8N Webhook Action", "Build Action Results",
            "Call Worker /bot/action-result", "Parse Continuation Response", "Has Continuation Chunks?",
            "Send Continuation Chunks", "Prepare Followup", "Call N8N Followup Webhook",
        }
        self.assertEqual(set(self.nodes), required)
        self.assertEqual(_targets(self.wf, "Telegram Chat & Callback Trigger"), ["Normalize Update"])
        self.assertEqual(_targets(self.wf, "Normalize Update"), ["Respond 200"])
        self.assertEqual(_targets(self.wf, "Respond 200"), ["Call Worker /bot/handle"])
        self.assertEqual(_targets(self.wf, "Call Worker /bot/handle"), ["Validate Worker Response"])
        self.assertEqual(_targets(self.wf, "Validate Worker Response"), ["Has Answer?"])
        self.assertEqual(_targets(self.wf, "Has Answer?", 0), ["Answer Callback Query"])
        self.assertEqual(_targets(self.wf, "Has Answer?", 1), ["Prepare Reply"])
        self.assertEqual(_targets(self.wf, "Answer Callback Query"), ["Prepare Reply"])
        self.assertEqual(_targets(self.wf, "Prepare Reply"), ["Has Reply Chunks?"])
        self.assertEqual(_targets(self.wf, "Has Reply Chunks?", 0), ["Send Reply Chunks"])
        self.assertEqual(_targets(self.wf, "Has Reply Chunks?", 1), ["Prepare Actions"])
        self.assertEqual(_targets(self.wf, "Send Reply Chunks"), ["Prepare Actions"])
        self.assertEqual(_targets(self.wf, "Prepare Actions"), ["Is Worker Action?"])
        self.assertEqual(_targets(self.wf, "Is Worker Action?", 0), ["Call Worker Action"])
        self.assertEqual(_targets(self.wf, "Is Worker Action?", 1), ["Call N8N Webhook Action"])
        self.assertEqual(_targets(self.wf, "Call Worker Action"), ["Build Action Results"])
        self.assertEqual(_targets(self.wf, "Call N8N Webhook Action"), ["Build Action Results"])
        self.assertEqual(_targets(self.wf, "Build Action Results"), ["Call Worker /bot/action-result"])
        self.assertEqual(_targets(self.wf, "Call Worker /bot/action-result"), ["Parse Continuation Response"])
        self.assertEqual(_targets(self.wf, "Parse Continuation Response"), ["Has Continuation Chunks?"])
        self.assertEqual(_targets(self.wf, "Has Continuation Chunks?", 0), ["Send Continuation Chunks"])
        self.assertEqual(_targets(self.wf, "Has Continuation Chunks?", 1), ["Prepare Followup"])
        self.assertEqual(_targets(self.wf, "Send Continuation Chunks"), ["Prepare Followup"])
        self.assertEqual(_targets(self.wf, "Prepare Followup"), ["Call N8N Followup Webhook"])
        self.assertEqual(_targets(self.wf, "Call N8N Followup Webhook"), [])
        # one-hop continuation: only one action-result node and follow-up never loops back
        self.assertEqual(sum(1 for n in self.wf["nodes"] if n["name"] == "Call Worker /bot/action-result"), 1)
        self.assertNotIn("Call Worker /bot/action-result", _targets(self.wf, "Call N8N Followup Webhook"))
        # every connection references an existing node
        for src, conn in self.wf["connections"].items():
            self.assertIn(src, self.nodes)
            for branch in conn.get("main", []):
                for edge in branch:
                    self.assertIn(edge["node"], self.nodes)

    def test_no_env_no_postgres_no_client_brands(self):
        raw = WF09.read_text(encoding="utf-8")
        self.assertNotIn("$env", raw)
        self.assertNotIn("process.env", raw)
        self.assertNotIn("n8n-nodes-base.postgres", raw)
        for bad in FORBIDDEN:
            self.assertNotIn(bad.lower(), raw.lower(), bad)
        # no raw bot token or Authorization header literal
        self.assertNotIn("bot[0-9]", raw)
        self.assertNotIn("Authorization", raw)
        self.assertIn("Service temporarily unavailable", raw)

    def test_telegram_gateway_retry_enabled_and_credentials_referenced(self):
        gateway_names = {"Answer Callback Query", "Send Reply Chunks", "Send Continuation Chunks"}
        gateway_nodes = [n for n in self.wf["nodes"] if n["name"] in gateway_names]
        self.assertEqual(len(gateway_nodes), 3)
        for n in gateway_nodes:
            self.assertEqual(n["type"], "n8n-nodes-base.httpRequest", n["name"])
            self.assertTrue(str(n["parameters"]["url"]).startswith("http://telegram_gateway:8100/internal/"), n["name"])
            self.assertIs(n["parameters"]["options"]["response"]["response"]["neverError"], False, n["name"])
            self.assertIsNot(n.get("retryOnFail"), True, n["name"])
            self.assertNotIn("maxTries", n, n["name"])
            self.assertEqual(n.get("onError"), "continueRegularOutput", n["name"])
            self.assertEqual(n["credentials"]["httpHeaderAuth"]["id"], "<WORKER_AUTH_CREDENTIAL_ID>")
        http_nodes = [n for n in self.wf["nodes"] if n["type"] == "n8n-nodes-base.httpRequest"]
        self.assertGreaterEqual(len(http_nodes), 5)
        auth_ids = {n["credentials"]["httpHeaderAuth"]["id"] for n in http_nodes}
        self.assertEqual(auth_ids, {"<WORKER_AUTH_CREDENTIAL_ID>", "<WEBHOOK_AUTH_CREDENTIAL_ID>"})

    def test_allowlist_and_continuation_guards_present(self):
        raw = WF09.read_text(encoding="utf-8")
        for path in WORKER_PATHS + WEBHOOK_PATHS:
            self.assertIn(path, raw, path)
        self.assertIn("safePath", raw)
        self.assertIn("ALLOWED", raw)
        self.assertIn("slice(0, 1)", raw)
        self.assertIn("http://worker:8000/bot/handle", raw)
        self.assertIn("http://worker:8000/bot/action-result", raw)
        self.assertIn("continuation_token", raw)
        self.assertIn("neverError", raw)
        self.assertIn("90000", raw)
        self.assertIn("45000", raw)
        self.assertIn("20000", raw)
        self.assertIn("timeout_ms", raw)
        # code nodes must return a flat item array (n8n Code node does not support nested outputs)
        for n in self.wf["nodes"]:
            code = (n.get("parameters") or {}).get("jsCode") or ""
            if code:
                self.assertNotIn("return [[", code, n["name"])

    def test_relay_js_nodes_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available")
        code_nodes = [n for n in self.wf["nodes"] if (n.get("parameters") or {}).get("jsCode")]
        self.assertEqual(len(code_nodes), 7)
        with tempfile.TemporaryDirectory() as tmp:
            for n in code_nodes:
                f = Path(tmp) / f"{n['id']}.js"
                f.write_text("(async function(){ return (async function () {\n" + n["parameters"]["jsCode"] + "\n}).call({helpers:{}}); }).call({});\n", encoding="utf-8")
                proc = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"{n['name']}: {proc.stderr[:300]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
