"""Telegram long-polling relay tests."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.telegram_poller import TelegramPoller


class _Resp:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, updates, forward_status=200):
        self.updates = updates
        self.forward_status = forward_status
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers or {}, "timeout": timeout})
        if url.endswith("/getUpdates"):
            return _Resp(200, {"ok": True, "result": self.updates})
        if url.endswith("/deleteWebhook"):
            return _Resp(200, {"ok": True})
        return _Resp(self.forward_status, {"ok": self.forward_status == 200})

    def close(self):
        pass


class TelegramPollerTests(unittest.TestCase):
    def _poller(self, client):
        return TelegramPoller(
            token="unit-test-token",
            forward_url="http://n8n:5678/webhook/test",
            header_name="X-Webhook-Token",
            header_value="unit-test-secret",
            client=client,
        )

    def test_forwards_update_with_header_and_advances_offset(self):
        updates = [{"update_id": 100, "message": {"message_id": 1, "text": "hi"}}]
        client = _Client(updates)
        poller = self._poller(client)
        offset = poller.run_once(0)
        self.assertEqual(offset, 101)
        forward_calls = [c for c in client.calls if c["url"] == "http://n8n:5678/webhook/test"]
        self.assertEqual(len(forward_calls), 1)
        self.assertEqual(forward_calls[0]["headers"], {"X-Webhook-Token": "unit-test-secret"})
        self.assertEqual(forward_calls[0]["json"]["update_id"], 100)

    def test_does_not_advance_offset_when_forward_fails(self):
        updates = [{"update_id": 101, "message": {"message_id": 2, "text": "hi"}}]
        client = _Client(updates, forward_status=500)
        poller = self._poller(client)
        self.assertEqual(poller.run_once(0), 0)

    def test_delete_webhook_uses_bot_api(self):
        client = _Client([])
        poller = self._poller(client)
        self.assertTrue(poller.delete_webhook())
        self.assertTrue(client.calls[0]["url"].endswith("/deleteWebhook"))
        self.assertEqual(client.calls[0]["json"], {"drop_pending_updates": False})


if __name__ == "__main__":
    unittest.main(verbosity=2)
