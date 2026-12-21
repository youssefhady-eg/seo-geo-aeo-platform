"""Batch 9.2 tests: WF09 command usage prompts invariants, zero env, retry policy, JS syntax.

Run inside the worker container:  python tests/test_batch9_2_usage.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF09 = ROOT / "n8n-workflows" / "09_telegram_site_brain_chat.json"
USAGE_COMMANDS = (
    "discover", "cro", "health", "report", "audit", "approve", "reject",
    "draft", "optimize", "sync", "research", "undo", "editsite",
)
NO_ARG_COMMANDS = ("help", "sites", "addsite", "cancel", "queue", "pending", "status")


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
class UsageCatalogTests(unittest.TestCase):
    def setUp(self):
        self.d = _wf()
        self.nodes = {n["name"]: n for n in self.d["nodes"]}
        self.pc = _node(self.d, "Prepare Command")["parameters"]["jsCode"]
        self.onb = _node(self.d, "Process Onboarding Step")["parameters"]["jsCode"]

    def test_all_twenty_commands_accounted_for(self):
        self.assertEqual(len(set(USAGE_COMMANDS) | set(NO_ARG_COMMANDS)), 20)
        self.assertEqual(set(USAGE_COMMANDS) & set(NO_ARG_COMMANDS), set())

    def test_usage_helper_and_format(self):
        self.assertIn("const usageReply = (sig, desc, example) => `<b>Usage:</b> <code>${sig}</code>\\n${desc}\\n<b>Example:</b> <code>${example}</code>`;", self.pc)
        for cmd in ("health", "discover", "cro", "report", "audit", "approve", "reject", "draft", "optimize", "sync", "research", "undo"):
            self.assertIn(f"usageReply('/{cmd} ", self.pc, cmd)
        self.assertRegex(self.onb, r"<b>Usage:</b> <code>/editsite &lt;domain&gt;</code>")
        self.assertIn("<b>Example:</b> <code>/editsite example.com</code>", self.onb)

    def test_health_and_undo_have_prepare_branches(self):
        self.assertIn("} else if (cmd === 'health') {", self.pc)
        self.assertIn("} else if (cmd === 'undo') {", self.pc)
        self.assertIn("usageReply('/health &lt;domain&gt;', 'Get unified SEO/GEO/CWV health score and blockers.', '/health example.com')", self.pc)
        self.assertIn("usageReply('/undo &lt;snapshot_id | domain [slug]&gt;', 'Roll back a published post.', '/undo example.com')", self.pc)

    def test_sync_and_research_require_domain(self):
        for cmd, webhook in (("sync", "sync-site-brain"), ("research", "research-calendar")):
            i = self.pc.index(f"}} else if (cmd === '{cmd}') {{")
            j = self.pc.index("} else if (cmd ===", i + 10)
            block = self.pc[i:j]
            self.assertIn("if (!dom) {", block, cmd)
            self.assertIn("usageReply(", block, cmd)
            self.assertIn(webhook, block, cmd)
            # webhook must only be set inside the else branch (after the !dom guard)
            self.assertLess(block.index("if (!dom) {"), block.index(webhook), cmd)

    def test_help_consistent_with_real_signatures(self):
        help_block = self.pc[self.pc.index("if (cmd === 'help')"):self.pc.index("} else if (cmd === 'sites')")]
        for needle in (
            "<code>/health &lt;domain&gt;</code>",
            "<code>/sync &lt;domain&gt;</code>",
            "<code>/research &lt;domain&gt; [topic|ar|en]</code>",
            "<code>/approve &lt;calendar_id&gt; [version]</code>",
            "<code>/queue [domain]</code>",
            "<code>/pending [domain]</code>",
            "<code>/editsite &lt;domain&gt;</code>",
            "<code>/undo &lt;snapshot_id | domain [slug]&gt;</code>",
        ):
            self.assertIn(needle, help_block, needle)
        for bad in ("/sync [domain]", "/research [domain]", "[ver]"):
            self.assertNotIn(bad, help_block, bad)

    def test_no_client_domains_hardcoded_in_wf09(self):
        blob = WF09.read_text(encoding="utf-8")
        for dom in ("boostrank.net", "vondera.app", "69r7r7a.shop", "wp_sandbox"):
            self.assertEqual(blob.count(dom), 0, f"client domain {dom} found in WF09")
        self.assertIn("example.com", self.pc)  # neutral example used

    def test_unknown_only_for_unregistered(self):
        self.assertIn("directReply = `Unknown command <code>/${cmd}</code>. Send <code>/help</code> to see available commands.`;", self.pc)
        # only fallback branch may contain Unknown command
        self.assertEqual(self.pc.count("Unknown command"), 1)

    def test_usage_text_has_no_invisibles_in_code_and_no_b64_marks(self):
        # Static sweep over usageReply/help snippets: no invisible char escapes inside <code> chips.
        for js in (self.pc, self.onb):
            self.assertIsNone(re.search(r"<code>[^<`]{0,60}\\\\u20(?:0[bB-fF]|2[0-9a-fA-F]|66|69)", js))

    def test_zero_env_references(self):
        for n in self.d["nodes"]:
            blob = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
            for needle in ("$env", "process.env", "env["):
                self.assertNotIn(needle, blob, f"{n['name']} contains {needle}")

    def test_retry_policy_only_send_onboarding_reply(self):
        telegram_nodes = [n for n in self.d["nodes"] if n["type"].endswith(".telegram")]
        self.assertEqual([n["name"] for n in telegram_nodes if n.get("retryOnFail")], ["Send Onboarding Reply"])
        so = self.nodes["Send Onboarding Reply"]
        self.assertEqual(int(so.get("maxTries")), 2)
        self.assertEqual(int(so.get("waitBetweenTries")), 2000)
        self.assertGreaterEqual(len(telegram_nodes), 20)


@unittest.skipUnless(_wf09_is_legacy(), _WF09_LEGACY_SKIP_REASON)
class Wf09JsNodeSyntaxTests(unittest.TestCase):
    def test_all_wf09_js_nodes_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available in worker container (host runs full node --check sweep)")
        d = _wf()
        code_nodes = [n for n in d["nodes"] if (n.get("parameters") or {}).get("jsCode")]
        self.assertGreaterEqual(len(code_nodes), 20)
        with tempfile.TemporaryDirectory() as tmp:
            for n in code_nodes:
                f = Path(tmp) / f"{n['id']}.js"
                f.write_text("(async function(){ return (async function () {\n" + n["parameters"]["jsCode"] + "\n}).call({helpers:{}}); }).call({});\n", encoding="utf-8")
                proc = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"{n['name']}: {proc.stderr[:300]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
