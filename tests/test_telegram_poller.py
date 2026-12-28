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


class _SeqClient(_Client):
    def __init__(self, updates, *, poll_status=200, forward_statuses=None):
        super().__init__(updates)
        self.poll_status = poll_status
        self.forward_statuses = list(forward_statuses or [])

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers or {}, "timeout": timeout})
        if url.endswith("/getUpdates"):
            if self.poll_status != 200:
                return _Resp(self.poll_status, {"ok": False})
            return _Resp(200, {"ok": True, "result": self.updates})
        if url.endswith("/deleteWebhook"):
            return _Resp(200, {"ok": True})
        status = self.forward_statuses.pop(0) if self.forward_statuses else 200
        return _Resp(status, {"ok": status == 200})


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
        self.assertEqual(poller.next_backoff, 2.0)
        self.assertEqual(poller.run_once(0), 0)
        self.assertEqual(poller.next_backoff, 4.0)

    def test_delete_webhook_uses_bot_api(self):
        client = _Client([])
        poller = self._poller(client)
        self.assertTrue(poller.delete_webhook())
        self.assertTrue(client.calls[0]["url"].endswith("/deleteWebhook"))
        self.assertEqual(client.calls[0]["json"], {"drop_pending_updates": False})

    def test_409_conflict_deletes_webhook_and_sets_capped_backoff(self):
        client = _SeqClient([], poll_status=409)
        poller = self._poller(client)
        self.assertEqual(poller.run_once(0), 0)
        self.assertEqual(poller.next_backoff, 2.0)
        self.assertEqual(poller.run_once(0), 0)
        self.assertEqual(poller.next_backoff, 4.0)
        self.assertTrue(any(c["url"].endswith("/deleteWebhook") for c in client.calls))

    def test_poison_update_dead_letters_and_advances_after_max_attempts(self):
        updates = [{"update_id": 200, "message": {"text": "drop"}}, {"update_id": 210, "message": {"text": "next"}}]
        client = _SeqClient(updates, forward_statuses=[400, 400, 400, 200])
        poller = self._poller(client)
        self.assertEqual(poller.run_once(0), 0)
        self.assertEqual(poller.next_backoff, 2.0)
        self.assertEqual(poller.run_once(0), 0)
        self.assertEqual(poller.next_backoff, 4.0)
        self.assertEqual(poller.run_once(0), 211)
        self.assertEqual(poller.tracker.updates_dead_lettered, 1)
        self.assertEqual(poller.tracker.dead_letters, [{
            "update_id": 200, "status_code": 400, "attempts": 3, "reason": "poison_retryable",
        }])


if __name__ == "__main__":
    unittest.main(verbosity=2)
