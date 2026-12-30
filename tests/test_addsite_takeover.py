"""Regression tests for /addsite existing-domain takeover protections.

Run inside the worker container:  python tests/test_addsite_takeover.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unittest
import uuid
from pathlib import Path

import psycopg2
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.app import app  # noqa: E402
from worker.bot import repo, state  # noqa: E402

WF01 = ROOT / "n8n-workflows" / "01_add_provision_site.json"


def _wf01_provision_query() -> str:
    data = json.loads(WF01.read_text(encoding="utf-8"))
    node = next(n for n in data["nodes"] if n["name"] == "Provision Site")
    return node["parameters"]["query"]


class AddsiteTakeoverTests(unittest.TestCase):
    _dedupe_keys: set[str] = set()
    _update_base = 9911000000000
    _update_counter = 0

    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        base = 7_000_000_000_000 + (uuid.uuid4().int % 100_000_000)
        cls.editor_tg = base
        cls.editor_chat = base + 10
        cls.approver_tg = base + 1
        cls.approver_chat = base + 11
        cls.chat_only_tg = base + 2
        cls.chat_only_chat = base + 12
        cls.existing_domain = f"addsite-takeover-{cls.suffix}.example"
        cls.new_domain = f"addsite-new-{cls.suffix}.example"
        cls.race_domain = f"addsite-race-{cls.suffix}.example"

        with cls.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id",
                (f"addsite-takeover-{cls.suffix}",),
            )
            cls.tenant = str(cur.fetchone()[0])

            def add_user(tg, chat, role, email):
                cur.execute(
                    """
                    INSERT INTO users (tenant_id, telegram_user_id, telegram_chat_id, email, role, is_active, is_platform_admin)
                    VALUES (%s, %s, %s, %s, %s, true, false)
                    RETURNING user_id
                    """,
                    (cls.tenant, tg, chat, email, role),
                )
                return str(cur.fetchone()[0])

            cls.editor_id = add_user(
                cls.editor_tg, cls.editor_chat, "editor", f"addsite-editor-{cls.suffix}@example.test"
            )
            cls.approver_id = add_user(
                cls.approver_tg, cls.approver_chat, "editor", f"addsite-approver-{cls.suffix}@example.test"
            )
            cls.chat_only_id = add_user(
                cls.chat_only_tg, cls.chat_only_chat, "editor", f"addsite-chat-only-{cls.suffix}@example.test"
            )
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'Original Niche', %s::jsonb, true)
                RETURNING site_id, alert_profile_id
                """,
                (
                    cls.tenant,
                    cls.existing_domain,
                    cls.editor_chat,
                    json.dumps({"pricing_path": "/pricing", "aliases": ["original-alias"]}),
                ),
            )
            row = cur.fetchone()
            cls.existing_id = str(row[0])
            cls.existing_alert_profile = row[1]
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s, %s, true, true)",
                (cls.approver_id, cls.existing_id),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s, %s, false, true)",
                (cls.chat_only_id, cls.existing_id),
            )

        cls.client = TestClient(app)
        cls.headers = {"Authorization": f"Bearer {os.environ.get('WORKER_TOKEN', '')}"}

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_dedupe()
        with cls.conn.cursor() as cur:
            chats = [cls.editor_chat, cls.approver_chat, cls.chat_only_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (cls.tenant,))
        cls.conn.close()

    @classmethod
    def _cleanup_dedupe(cls):
        if cls._dedupe_keys:
            with cls.conn.cursor() as cur:
                cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key = ANY(%s)", (list(cls._dedupe_keys),))
            cls._dedupe_keys.clear()

    def setUp(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            chats = [self.editor_chat, self.approver_chat, self.chat_only_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))
            cur.execute(
                "DELETE FROM sites WHERE tenant_id = %s AND site_id <> %s",
                (self.tenant, self.existing_id),
            )
            cur.execute(
                "DELETE FROM user_site_access WHERE user_id = %s AND site_id = %s",
                (self.editor_id, self.existing_id),
            )
            cur.execute(
                """
                UPDATE sites
                   SET platform_adapter = 'custom', niche = 'Original Niche',
                       market_json = %s::jsonb, monthly_post_quota = 7,
                       monthly_token_cap = 123456, is_active = true
                 WHERE site_id = %s
                """,
                (json.dumps({"pricing_path": "/pricing", "aliases": ["original-alias"]}), self.existing_id),
            )
            cur.execute(
                "DELETE FROM user_site_access WHERE user_id = %s AND site_id = %s",
                (self.approver_id, self.existing_id),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s, %s, true, true)",
                (self.approver_id, self.existing_id),
            )
            cur.execute(
                "DELETE FROM user_site_access WHERE user_id = %s AND site_id = %s",
                (self.chat_only_id, self.existing_id),
            )
            cur.execute(
                "INSERT INTO user_site_access (user_id, site_id, can_approve, can_chat) VALUES (%s, %s, false, true)",
                (self.chat_only_id, self.existing_id),
            )

    def tearDown(self):
        self._cleanup_dedupe()
        with self.conn.cursor() as cur:
            chats = [self.editor_chat, self.approver_chat, self.chat_only_chat]
            cur.execute("DELETE FROM bot_sessions WHERE chat_id = ANY(%s)", (chats,))
            cur.execute("DELETE FROM telegram_onboarding_state WHERE chat_id = ANY(%s)", (chats,))

    @classmethod
    def _next_update(cls) -> int:
        cls._update_counter += 1
        uid = cls._update_base + cls._update_counter
        cls._dedupe_keys.add(f"fx:{uid}")
        return uid

    def _msg(self, text: str, *, tg: int, chat: int) -> dict:
        uid = self._next_update()
        return {
            "update_id": uid,
            "source": "fixture",
            "message": {
                "message_id": uid % 1000000,
                "from": {"id": tg, "first_name": "Fixture"},
                "chat": {"id": chat, "type": "private"},
                "date": int(time.time()),
                "text": text,
            },
        }

    def _post_handle(self, payload: dict) -> dict:
        resp = self.client.post("/bot/handle", headers=self.headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        return resp.json()

    def _post_action(self, payload: dict) -> dict:
        self._dedupe_keys.add(f"act:{payload['action_id']}")
        resp = self.client.post("/bot/action-result", headers=self.headers, json=payload)
        self.assertEqual(resp.status_code, 200, resp.text[:500])
        return resp.json()

    @staticmethod
    def _text(resp: dict) -> str:
        return "\n".join(c.get("text", "") for c in resp.get("reply_chunks") or [])

    def _existing_site_row(self):
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT platform_adapter, niche, market_json, monthly_post_quota, monthly_token_cap
                  FROM sites WHERE site_id = %s
                """,
                (self.existing_id,),
            )
            return cur.fetchone()

    def _site_id_by_domain(self, domain: str) -> str | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT site_id FROM sites WHERE domain = %s AND tenant_id = %s", (domain, self.tenant))
            row = cur.fetchone()
            return str(row[0]) if row else None

    def _access_count(self, user_id: str, site_id: str) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM user_site_access WHERE user_id = %s AND site_id = %s",
                (user_id, site_id),
            )
            return int(cur.fetchone()[0])

    def _run_add_flow_to_action(self, tg: int, chat: int, domain: str, aliases: str = "new-alias"):
        steps = ["/addsite", domain, "Fixture niche", "EN", "default", "custom", aliases]
        last = None
        for text in steps:
            last = self._post_handle(self._msg(text, tg=tg, chat=chat))
        return last

    def test_editor_without_access_cannot_reprovision_existing_site(self):
        self._post_handle(self._msg("/addsite", tg=self.editor_tg, chat=self.editor_chat))
        resp = self._post_handle(
            self._msg(self.existing_domain, tg=self.editor_tg, chat=self.editor_chat)
        )
        text = self._text(resp)
        self.assertEqual(resp["actions"], [])
        self.assertIn("⛔", text)
        self.assertRegex(text, r"owner/admin|approval access|already registered")
        row = self._existing_site_row()
        self.assertEqual(row[0], "custom")
        self.assertEqual(row[1], "Original Niche")
        self.assertEqual(row[2].get("aliases"), ["original-alias"])
        self.assertEqual(row[2].get("pricing_path"), "/pricing")
        self.assertEqual(row[3], 7)
        self.assertEqual(row[4], 123456)
        self.assertEqual(self._access_count(self.editor_id, self.existing_id), 0)
        with self.conn.cursor() as cur:
            cur.execute("SELECT step FROM telegram_onboarding_state WHERE chat_id = %s", (self.editor_chat,))
            state_row = cur.fetchone()
        self.assertEqual(state_row[0], "domain")

    def test_editor_without_access_cannot_finish_onboarding_after_site_appears(self):
        steps = ["/addsite", self.race_domain, "Fixture niche", "EN", "default", "custom"]
        for text in steps:
            resp = self._post_handle(self._msg(text, tg=self.editor_tg, chat=self.editor_chat))
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'Race Original', %s::jsonb, true)
                RETURNING site_id
                """,
                (
                    self.tenant,
                    self.race_domain,
                    self.editor_chat,
                    json.dumps({"pricing_path": "/race", "aliases": ["race-original"]}),
                ),
            )
            race_id = str(cur.fetchone()[0])
        resp = self._post_handle(self._msg("hijack-alias", tg=self.editor_tg, chat=self.editor_chat))
        self.assertEqual(resp["actions"], [])
        self.assertIn("⛔", self._text(resp))
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT platform_adapter, niche, market_json FROM sites WHERE site_id = %s",
                (race_id,),
            )
            row = cur.fetchone()
        self.assertEqual(row[0], "custom")
        self.assertEqual(row[1], "Race Original")
        self.assertEqual(row[2].get("aliases"), ["race-original"])
        self.assertEqual(self._access_count(self.editor_id, race_id), 0)

    def test_action_result_does_not_grant_existing_site_access_to_unauthorized_user(self):
        action_id = uuid.uuid4().hex
        token = state.sign_continuation(
            {
                "kind": "provision_site",
                "action_id": action_id,
                "request_id": "req-addsite-takeover",
                "tenant_id": self.tenant,
                "user_id": self.editor_id,
                "chat_id": self.editor_chat,
                "telegram_user_id": self.editor_tg,
                "domain": self.existing_domain,
                "aliases": ["hijack-alias"],
                "platform_adapter": "custom",
                "site_existed": True,
                "existing_site_id": self.existing_id,
            }
        )
        resp = self._post_action(
            {
                "request_id": "req-addsite-takeover",
                "action_id": action_id,
                "update_id": 123,
                "continuation_token": token,
                "status": "ok",
                "http_status": 200,
                "response": {"site_id": self.existing_id, "domain": self.existing_domain},
            }
        )
        self.assertEqual(resp["actions"], [])
        self.assertIn("⛔", self._text(resp))
        self.assertEqual(self._access_count(self.editor_id, self.existing_id), 0)
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["original-alias"])
        self.assertEqual(row[1], "Original Niche")

    def test_new_domain_onboarding_and_action_result_still_work(self):
        done = self._run_add_flow_to_action(self.editor_tg, self.editor_chat, self.new_domain, "new-alias")
        self.assertEqual(len(done["actions"]), 1)
        action = done["actions"][0]
        self.assertEqual(action["path"], "/webhook/provision-site")
        self.assertEqual(action["body"]["domain"], self.new_domain)
        self.assertEqual(action["body"]["requester_user_id"], self.editor_id)

        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'New Niche', %s::jsonb, true)
                RETURNING site_id
                """,
                (
                    self.tenant,
                    self.new_domain,
                    self.editor_chat,
                    json.dumps({"pricing_path": "/new"}),
                ),
            )
            new_id = str(cur.fetchone()[0])

        cont = self._post_action(
            {
                "request_id": "req-addsite-new",
                "action_id": action["action_id"],
                "update_id": 456,
                "continuation_token": action["continuation_token"],
                "status": "ok",
                "http_status": 200,
                "response": {"site_id": new_id, "domain": self.new_domain},
            }
        )
        self.assertEqual(len(cont["actions"]), 1)
        self.assertEqual(cont["actions"][0]["path"], "/webhook/sync-site-brain")
        self.assertEqual(self._access_count(self.editor_id, new_id), 1)
        with self.conn.cursor() as cur:
            cur.execute("SELECT market_json FROM sites WHERE site_id = %s", (new_id,))
            market = cur.fetchone()[0]
        self.assertEqual(market.get("aliases"), ["new-alias"])
        self.assertEqual(market.get("pricing_path"), "/new")

    def test_approver_can_reprovision_existing_site(self):
        done = self._run_add_flow_to_action(self.approver_tg, self.approver_chat, self.existing_domain, "approved-alias")
        self.assertEqual(len(done["actions"]), 1)
        action = done["actions"][0]
        self.assertEqual(action["path"], "/webhook/provision-site")
        self.assertEqual(action["body"]["requester_user_id"], self.approver_id)

        cont = self._post_action(
            {
                "request_id": "req-addsite-reprovision",
                "action_id": action["action_id"],
                "update_id": 789,
                "continuation_token": action["continuation_token"],
                "status": "ok",
                "http_status": 200,
                "response": {"site_id": self.existing_id, "domain": self.existing_domain},
            }
        )
        self.assertEqual(len(cont["actions"]), 1)
        self.assertEqual(cont["actions"][0]["path"], "/webhook/sync-site-brain")
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["approved-alias"])

    def test_chat_only_user_cannot_edit_aliases_at_start_or_save(self):
        start = self._post_handle(
            self._msg(f"/editsite {self.existing_domain}", tg=self.chat_only_tg, chat=self.chat_only_chat)
        )
        self.assertIn("⛔", self._text(start))
        self.assertRegex(self._text(start), r"owner/admin|approval access")
        self.assertEqual(start["actions"], [])
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["original-alias"])
        self.assertEqual(row[2].get("pricing_path"), "/pricing")
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM telegram_onboarding_state WHERE chat_id = %s", (self.chat_only_chat,))
            self.assertEqual(cur.fetchone()[0], 0)

        repo.upsert_onboarding_state(
            self.chat_only_chat,
            "edit",
            "edit_aliases",
            {
                "tenant_id": self.tenant,
                "user_id": self.chat_only_id,
                "telegram_approval_chat_id": self.chat_only_chat,
                "telegram_user_id": self.chat_only_tg,
                "domain": self.existing_domain,
                "site_id": self.existing_id,
            },
            conn=self.conn,
        )
        save = self._post_handle(self._msg("chat-only-hijack", tg=self.chat_only_tg, chat=self.chat_only_chat))
        self.assertIn("⛔", self._text(save))
        self.assertRegex(self._text(save), r"owner/admin|approval access")
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["original-alias"])
        self.assertEqual(row[2].get("pricing_path"), "/pricing")
        with self.conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM telegram_onboarding_state WHERE chat_id = %s", (self.chat_only_chat,))
            self.assertEqual(cur.fetchone()[0], 0)

    def test_approver_can_edit_aliases(self):
        start = self._post_handle(
            self._msg(f"/editsite {self.existing_domain}", tg=self.approver_tg, chat=self.approver_chat)
        )
        self.assertIn("Edit Site", self._text(start))
        self.assertIn("aliases", self._text(start))
        save = self._post_handle(
            self._msg("approved-alias, second-alias", tg=self.approver_tg, chat=self.approver_chat)
        )
        self.assertIn("Updated aliases", self._text(save))
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["approved-alias", "second-alias"])
        self.assertEqual(row[2].get("pricing_path"), "/pricing")

    def test_alias_save_rechecks_permission_after_start(self):
        start = self._post_handle(
            self._msg(f"/editsite {self.existing_domain}", tg=self.approver_tg, chat=self.approver_chat)
        )
        self.assertIn("Edit Site", self._text(start))
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE user_site_access SET can_approve = false WHERE user_id = %s AND site_id = %s",
                (self.approver_id, self.existing_id),
            )
        save = self._post_handle(
            self._msg("revoked-alias", tg=self.approver_tg, chat=self.approver_chat)
        )
        self.assertIn("⛔", self._text(save))
        row = self._existing_site_row()
        self.assertEqual(row[2].get("aliases"), ["original-alias"])
        self.assertEqual(row[2].get("pricing_path"), "/pricing")

    def test_workflow_01_update_requires_existing_site_authorization(self):
        query = _wf01_provision_query()
        self.assertIn("requester_user_id", json.dumps(json.loads(WF01.read_text(encoding="utf-8"))))
        escaped = query.replace("%", "%%")
        sql = re.sub(r"\$(\d+)", lambda m: f"%(p{m.group(1)})s", escaped)

        def run(requester_id: str, niche: str):
            params = {
                "p1": self.tenant,
                "p2": self.existing_domain,
                "p3": "wordpress",
                "p4": niche,
                "p5": "",
                "p6": "",
                "p7": self.existing_alert_profile,
                "p8": "internal_review",
                "p9": self.editor_chat,
                "p10": 99,
                "p11": 999999,
                "p12": True,
                "p13": True,
                "p14": "msa",
                "p15": "",
                "p16": requester_id,
            }
            with self.conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchone()

        denied = run(self.editor_id, "Hijacked Niche")
        self.assertIsNone(denied[0])
        self.assertEqual(denied[-1], 0)
        row = self._existing_site_row()
        self.assertEqual(row[0], "custom")
        self.assertEqual(row[1], "Original Niche")
        self.assertEqual(row[3], 7)
        self.assertEqual(row[4], 123456)

        allowed = run(self.approver_id, "Approved Niche")
        self.assertEqual(str(allowed[0]), self.existing_id)
        self.assertEqual(allowed[-1], 1)
        row = self._existing_site_row()
        self.assertEqual(row[0], "wordpress")
        self.assertEqual(row[1], "Approved Niche")


if __name__ == "__main__":
    unittest.main(verbosity=2)
