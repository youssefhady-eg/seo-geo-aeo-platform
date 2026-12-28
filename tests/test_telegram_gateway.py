"""Telegram gateway/API failover and outbox tests."""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import telegram_api, telegram_gateway


class _FakeResponse:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class _FakeConnection:
    def __init__(self, host, ip, *, timeout):
        self.ip = ip
        self.timeout = timeout

    def request(self, method, path, body=None, headers=None):
        self.request_args = (method, path, body, headers)

    def getresponse(self):
        if self.ip == "192.0.2.1":
            raise OSError("unreachable")
        return _FakeResponse({"ok": True, "result": {"message_id": 7}})

    def close(self):
        pass


class TelegramGatewayTests(unittest.TestCase):
    def test_api_failover_tries_next_ip(self):
        with mock.patch.object(telegram_api, "candidate_ips", return_value=["192.0.2.1", "192.0.2.2"]), \
             mock.patch.object(telegram_api, "_IPHTTPSConnection", _FakeConnection):
            result = telegram_api.TelegramAPI("unit-test-token").call("getMe")
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["message_id"], 7)

    def test_gateway_auth_requires_worker_bearer(self):
        with mock.patch.dict(os.environ, {"WORKER_TOKEN": "x" * 32}, clear=False):
            with self.assertRaises(Exception) as wrong:
                telegram_gateway._require_gateway_auth("Bearer wrong")
            self.assertEqual(getattr(wrong.exception, "status_code", None), 401)
            telegram_gateway._require_gateway_auth("Bearer " + "x" * 32)

    def test_reply_markup_nulls_are_removed(self):
        payload = {
            "chat_id": 123,
            "text": "fixture",
            "reply_markup": {
                "inline_keyboard": [[{"text": "Open", "callback_data": "x", "url": None}]]
            },
        }
        cleaned = telegram_gateway._clean_nulls(payload["reply_markup"])
        button = cleaned["inline_keyboard"][0][0]
        self.assertNotIn("url", button)
        self.assertEqual(button["callback_data"], "x")

    def test_outbox_enqueue_creates_pending_row(self):
        chat_id = 9911000000999
        outbox_id = telegram_gateway._enqueue("message", {"chat_id": chat_id, "text": "fixture"}, chat_id)
        conn = psycopg2.connect("")
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT status, payload FROM telegram_outbox WHERE id = %s", (outbox_id,))
                row = cur.fetchone()
                self.assertEqual(row[0], "pending")
                self.assertEqual(row[1]["text"], "fixture")
                cur.execute("DELETE FROM telegram_outbox WHERE id = %s", (outbox_id,))
            conn.commit()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
