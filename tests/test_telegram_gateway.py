"""Telegram gateway/API failover and outbox tests."""
from __future__ import annotations

import json
import logging
import os
import random
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import psycopg2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker import telegram_api, telegram_gateway


class _StopEvent:
    def __init__(self, stop_after_waits=None):
        self._set = False
        self.waits = []
        self.stop_after_waits = stop_after_waits

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def wait(self, delay):
        self.waits.append(float(delay))
        if self.stop_after_waits is not None and len(self.waits) >= self.stop_after_waits:
            self._set = True
        return self._set


class _GatewayFakeAPI:
    def __init__(self, batches, event, *, raise_conflict=False):
        self.batches = list(batches)
        self.event = event
        self.raise_conflict = raise_conflict
        self.offset_calls = []
        self.delete_calls = 0

    def delete_webhook(self):
        self.delete_calls += 1
        return {"ok": True}

    def get_updates(self, offset, *, poll_timeout=30):
        self.offset_calls.append(int(offset))
        if self.raise_conflict:
            token = "123456789:" + ("B" * 35)
            raise telegram_api.TelegramAPIError(
                f"https://api.telegram.org/bot{token}/getUpdates HTTP 409 Conflict",
                status=409,
            )
        if self.batches:
            return self.batches.pop(0)
        self.event.set()
        return []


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

    def test_chat_id_int_rejects_double_negative_and_accepts_ints(self):
        self.assertIsNone(telegram_gateway._chat_id_int("--123"))
        self.assertEqual(telegram_gateway._chat_id_int("-100123456"), -100123456)
        self.assertEqual(telegram_gateway._chat_id_int("123"), 123)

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


class TelegramPollRetryTests(unittest.TestCase):
    def _run_poll(self, batches, forward_results, *, event=None, api=None):
        token = "123456789:" + ("B" * 35)
        event = event or _StopEvent()
        api = api or _GatewayFakeAPI(batches, event)
        forwarded = []

        def fake_forward(update):
            forwarded.append(int(update.get("update_id")))
            if callable(forward_results):
                return forward_results(update)
            return forward_results.pop(0)

        telegram_gateway._set_state(
            last_forward_ok=False,
            last_forward_error=None,
            consecutive_forward_failures=0,
            updates_dead_lettered=0,
            dead_letters=[],
        )
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": token}, clear=False), \
             mock.patch.object(telegram_gateway, "TelegramAPI", lambda _token: api), \
             mock.patch.object(telegram_gateway, "_forward_update", side_effect=fake_forward), \
             mock.patch.object(telegram_gateway, "_stop_event", event), \
             mock.patch.object(telegram_gateway, "_inbox_record_incoming", return_value="pending", create=True), \
             mock.patch.object(telegram_gateway, "_inbox_mark_processing", return_value=None, create=True), \
             mock.patch.object(telegram_gateway, "_inbox_mark_failure", return_value=None, create=True):
            telegram_gateway._poll_loop()
        return api, event, forwarded

    def test_status_classification_and_backoff_sequence(self):
        from worker.telegram_poller import backoff_delay, classify_forward_result

        self.assertEqual(classify_forward_result(200), "ok")
        for status in (400, 413, 415, 422):
            self.assertEqual(classify_forward_result(status), "poison_retryable")
        for status in (401, 403, 404):
            self.assertEqual(classify_forward_result(status), "hold_config")
        for status in (408, 429, 500, 502, 503, 504):
            self.assertEqual(classify_forward_result(status), "hold_transient")
        self.assertEqual(classify_forward_result(None, "TimeoutError"), "hold_transient")
        self.assertEqual([backoff_delay(i) for i in range(1, 8)], [2, 4, 8, 16, 30, 60, 60])

    def test_failed_forward_backs_off_exponentially_and_holds_offset(self):
        event = _StopEvent(stop_after_waits=7)
        for status in (500, 401, 403, 404):
            with self.subTest(status=status):
                event = _StopEvent(stop_after_waits=7)
                api, ev, forwarded = self._run_poll(
                    [[{"update_id": 100, "message": {"message_id": 1, "text": "fixture"}}]] * 7,
                    lambda _u, s=status: ("hold_config" if s in (401, 403, 404) else "hold_transient", s, f"HTTP {s}"),
                    event=event,
                )
                self.assertEqual(ev.waits[:7], [2.0, 4.0, 8.0, 16.0, 30.0, 60.0, 60.0])
                self.assertTrue(all(o == 0 for o in api.offset_calls))
                self.assertTrue(all(uid == 100 for uid in forwarded))
        with self.subTest(status="timeout"):
            event = _StopEvent(stop_after_waits=7)
            api, ev, forwarded = self._run_poll(
                [[{"update_id": 100}]] * 7,
                lambda _u: ("hold_transient", None, "TimeoutError"),
                event=event,
            )
            self.assertEqual(ev.waits[:7], [2.0, 4.0, 8.0, 16.0, 30.0, 60.0, 60.0])
            self.assertTrue(all(o == 0 for o in api.offset_calls))

    def test_poison_update_dead_letters_metadata_and_advances_to_next(self):
        event = _StopEvent()
        api, ev, forwarded = self._run_poll(
            [[{"update_id": 100, "message": {"text": "SECRET_SHOULD_NOT_BE_STORED"}},
              {"update_id": 101, "message": {"text": "next"}}]],
            [("poison_retryable", 400, "HTTP 400")] * 3 + [("ok", 200, None)],
            event=event,
        )
        self.assertEqual(forwarded, [100, 100, 100, 101])
        self.assertEqual(ev.waits, [2.0, 4.0])
        state = telegram_gateway._get_state()
        self.assertEqual(state["updates_dead_lettered"], 1)
        self.assertEqual(state["dead_letters"], [{
            "update_id": 100, "status_code": 400, "attempts": 3, "reason": "poison_retryable",
        }])
        self.assertNotIn("SECRET_SHOULD_NOT_BE_STORED", json.dumps(state))
        self.assertEqual(api.offset_calls[-1], 102)

    def test_partial_batch_holds_after_failed_update_without_sending_later(self):
        event = _StopEvent()
        api, ev, forwarded = self._run_poll(
            [[{"update_id": 100}, {"update_id": 101}, {"update_id": 102}]],
            [("ok", 200, None), ("hold_transient", 500, "HTTP 500")],
            event=event,
        )
        self.assertEqual(forwarded, [100, 101])
        self.assertEqual(ev.waits, [2.0])
        self.assertEqual(api.offset_calls, [0, 101])

    def test_successful_get_updates_does_not_clear_forward_failure(self):
        event = _StopEvent()
        self._run_poll(
            [[{"update_id": 100}], []],
            [("hold_transient", 500, "HTTP 500")],
            event=event,
        )
        state = telegram_gateway._get_state()
        self.assertFalse(state["last_forward_ok"])
        self.assertEqual(state["last_forward_error"], "HTTP 500")
        self.assertGreaterEqual(state["consecutive_forward_failures"], 1)

    def test_409_calls_delete_webhook_and_backs_off_capped(self):
        event = _StopEvent(stop_after_waits=7)
        api = _GatewayFakeAPI([], event, raise_conflict=True)
        _api, ev, _forwarded = self._run_poll([], None, event=event, api=api)
        self.assertGreaterEqual(api.delete_calls, 8)  # initial delete + 7 conflict retries
        self.assertEqual(ev.waits, [2.0, 4.0, 8.0, 16.0, 30.0, 60.0, 60.0])
        self.assertTrue(all(o == 0 for o in api.offset_calls))

    def test_health_fields_and_token_not_in_error_state(self):
        event = _StopEvent(stop_after_waits=1)
        api = _GatewayFakeAPI([], event, raise_conflict=True)
        self._run_poll([], None, event=event, api=api)
        state = telegram_gateway._get_state()
        for key in ("last_forward_ok", "last_forward_error", "consecutive_forward_failures", "updates_dead_lettered"):
            self.assertIn(key, state)
        token = "123456789:" + ("B" * 35)
        self.assertNotIn(token, str(state.get("last_error") or ""))
        with mock.patch.object(telegram_gateway, "_db_connect", side_effect=RuntimeError("db")):
            health = telegram_gateway.health()
        for key in ("last_forward_ok", "last_forward_error", "consecutive_forward_failures", "updates_dead_lettered"):
            self.assertIn(key, health)
        self.assertNotIn(token, json.dumps(health))


class TelegramOutboxIntegrityTests(unittest.TestCase):
    def _row(self, outbox_id):
        conn = psycopg2.connect("")
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status, attempts, last_error FROM telegram_outbox WHERE id = %s",
                    (outbox_id,),
                )
                return cur.fetchone()
        finally:
            conn.close()

    def _cleanup(self, *outbox_ids):
        conn = psycopg2.connect("")
        try:
            with conn.cursor() as cur:
                for outbox_id in outbox_ids:
                    if outbox_id:
                        cur.execute("DELETE FROM telegram_outbox WHERE id = %s", (outbox_id,))
            conn.commit()
        finally:
            conn.close()

    def test_api_non_retryable_statuses_and_retryable_statuses(self):
        class _Resp:
            def __init__(self, status):
                self.status = status
                self._payload = {"ok": False, "description": "fixture failure"}

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

        class _Conn:
            def __init__(self, host, ip, *, timeout):
                self.status = current_status

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return _Resp(self.status)

            def close(self):
                pass

        for status in (400, 401, 403, 404):
            current_status = status
            with self.subTest(status=status), \
                 mock.patch.object(telegram_api, "candidate_ips", return_value=["192.0.2.1"]), \
                 mock.patch.object(telegram_api, "_IPHTTPSConnection", _Conn):
                with self.assertRaises(telegram_api.TelegramAPIError) as caught:
                    telegram_api.TelegramAPI("unit-test-token").call("getMe")
                self.assertIs(caught.exception.retryable, False)
                self.assertEqual(caught.exception.status, status)
        for status in (429, 500, 502, 503, 504):
            current_status = status
            with self.subTest(status=status), \
                 mock.patch.object(telegram_api, "candidate_ips", return_value=["192.0.2.1"]), \
                 mock.patch.object(telegram_api, "_IPHTTPSConnection", _Conn):
                with self.assertRaises(telegram_api.TelegramAPIError) as caught:
                    telegram_api.TelegramAPI("unit-test-token").call("getMe")
                self.assertIs(caught.exception.retryable, True)

    def test_nonretryable_send_returns_502_and_records_failed_outbox(self):
        secret = "123456789:" + ("B" * 35)

        class _API:
            def send_message(self, payload):
                raise telegram_api.TelegramAPIError(f"HTTP 400 Bad Request https://api.telegram.org/bot{secret}/x", status=400, retryable=False)

        outbox_id = None
        try:
            with mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                resp = telegram_gateway._send_message_payload({"chat_id": 123, "text": "fixture-body"})
            self.assertEqual(getattr(resp, "status_code", None), 502)
            body = json.loads(resp.body)
            outbox_id = body.get("outbox_id")
            self.assertIs(body.get("ok"), False)
            self.assertIs(body.get("queued"), False)
            self.assertIs(body.get("retryable"), False)
            self.assertEqual(body.get("status"), 400)
            self.assertTrue(outbox_id)
            self.assertNotIn(secret, json.dumps(body))
            row = self._row(outbox_id)
            self.assertEqual(row[0], "failed")
            self.assertEqual(row[1], 1)
            self.assertNotIn(secret, row[2] or "")
        finally:
            self._cleanup(outbox_id)

    def test_nonretryable_callback_returns_502_and_records_failed_outbox(self):
        class _API:
            def answer_callback_query(self, payload):
                raise telegram_api.TelegramAPIError("HTTP 404 Not Found", status=404, retryable=False)

        outbox_id = None
        try:
            with mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                resp = telegram_gateway._answer_callback_payload({"callback_query_id": "cb-fixture", "text": ""})
            self.assertEqual(getattr(resp, "status_code", None), 502)
            body = json.loads(resp.body)
            outbox_id = body.get("outbox_id")
            self.assertIs(body.get("ok"), False)
            self.assertIs(body.get("queued"), False)
            self.assertIs(body.get("retryable"), False)
            self.assertEqual(body.get("status"), 404)
            row = self._row(outbox_id)
            self.assertEqual(row[0], "failed")
            self.assertEqual(row[1], 1)
        finally:
            self._cleanup(outbox_id)

    def test_retryable_send_returns_202_and_queues_pending_outbox(self):
        class _API:
            def send_message(self, payload):
                raise telegram_api.TelegramAPIError("HTTP 503 transient", status=503, retryable=True)

        outbox_id = None
        try:
            with mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                resp = telegram_gateway._send_message_payload({"chat_id": 123, "text": "fixture-body"})
            self.assertEqual(getattr(resp, "status_code", None), 202)
            body = json.loads(resp.body)
            outbox_id = body.get("outbox_id")
            self.assertIs(body.get("ok"), False)
            self.assertIs(body.get("queued"), True)
            self.assertIs(body.get("retryable"), True)
            self.assertTrue(outbox_id)
            row = self._row(outbox_id)
            self.assertEqual(row[0], "pending")
            self.assertEqual(row[1], 0)
        finally:
            self._cleanup(outbox_id)

    def test_retryable_send_returns_503_when_outbox_enqueue_fails(self):
        from fastapi import HTTPException

        class _API:
            def send_message(self, payload):
                raise telegram_api.TelegramAPIError("timeout", retryable=True)

        with mock.patch.object(telegram_gateway, "_api", return_value=_API()), \
             mock.patch.object(telegram_gateway, "_insert_outbox_row", side_effect=RuntimeError("db down")):
            with self.assertRaises(HTTPException) as caught:
                telegram_gateway._send_message_payload({"chat_id": 123, "text": "fixture-body"})
        self.assertEqual(caught.exception.status_code, 503)

    def test_drain_marks_nonretryable_error_failed_immediately_with_redaction(self):
        secret = "sk-" + ("A" * 24)
        outbox_id = None
        try:
            outbox_id = telegram_gateway._insert_outbox_row(
                "message", {"chat_id": 123, "text": "fixture-body"}, 123
            )

            class _API:
                def send_message(self, payload):
                    raise telegram_api.TelegramAPIError(f"HTTP 400 bad key {secret}", status=400, retryable=False)

            with self.assertLogs("worker.telegram_gateway", level="ERROR") as logs, \
                 mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                telegram_gateway._drain_outbox_once()
            row = self._row(outbox_id)
            self.assertEqual(row[0], "failed")
            self.assertEqual(row[1], 1)
            self.assertNotIn(secret, row[2] or "")
            state = telegram_gateway._get_state()
            self.assertNotIn(secret, str(state.get("last_error") or ""))
            joined = "\n".join(logs.output)
            self.assertNotIn("fixture-body", joined)
            self.assertNotIn("chat_id", joined)
        finally:
            self._cleanup(outbox_id)

    def test_drain_retryable_error_backs_off_until_max_attempts(self):
        outbox_id = None
        try:
            outbox_id = telegram_gateway._insert_outbox_row(
                "message", {"chat_id": 456, "text": "fixture-body"}, 456
            )

            class _API:
                def send_message(self, payload):
                    raise telegram_api.TelegramAPIError("HTTP 503 transient", status=503, retryable=True)

            with mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                telegram_gateway._drain_outbox_once()
            row = self._row(outbox_id)
            self.assertEqual(row[0], "pending")
            self.assertEqual(row[1], 1)
            conn = psycopg2.connect("")
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE telegram_outbox SET attempts = %s, next_attempt_at = NOW() - INTERVAL '1 second' WHERE id = %s",
                        (telegram_gateway.OUTBOX_MAX_ATTEMPTS - 1, outbox_id),
                    )
                conn.commit()
            finally:
                conn.close()
            with self.assertLogs("worker.telegram_gateway", level="ERROR") as logs, \
                 mock.patch.object(telegram_gateway, "_api", return_value=_API()):
                telegram_gateway._drain_outbox_once()
            row = self._row(outbox_id)
            self.assertEqual(row[0], "failed")
            self.assertEqual(row[1], telegram_gateway.OUTBOX_MAX_ATTEMPTS)
            joined = "\n".join(logs.output)
            self.assertNotIn("fixture-body", joined)
            self.assertNotIn("456", joined)
        finally:
            self._cleanup(outbox_id)

    def test_health_includes_recent_failed_outbox_without_payload(self):
        outbox_id = None
        try:
            outbox_id = telegram_gateway._insert_outbox_row(
                "message", {"chat_id": 789, "text": "health-fixture-body"}, 789,
                status="failed", attempts=1, last_error="HTTP 400 <REDACTED>",
            )
            health = telegram_gateway.health()
            self.assertIn("outbox_failed", health)
            self.assertIn("outbox_failed_recent", health)
            self.assertGreaterEqual(int(health["outbox_failed_recent"]), 1)
            dumped = json.dumps(health)
            self.assertNotIn("health-fixture-body", dumped)
            self.assertNotIn("789", dumped)
        finally:
            self._cleanup(outbox_id)


class TelegramInboxTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect("")
        self.conn.autocommit = True
        self.ids = []
        self.base = 991100000300000 + random.randint(0, 100000)
        self._seq = 0
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM telegram_inbox WHERE update_id >= %s AND update_id < %s", (self.base, self.base + 100000))
            cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key LIKE 'tg:9911000003%%'")

    def tearDown(self):
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM telegram_inbox WHERE update_id >= %s AND update_id < %s", (self.base, self.base + 100000))
            cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key LIKE 'tg:9911000003%%'")
        self.conn.close()

    def _next_uid(self):
        self._seq += 1
        uid = self.base + self._seq
        self.ids.append(uid)
        return uid

    def _insert_inbox(self, uid, *, status="pending", attempts=0, payload=None, next_attempt_delta="-10 minutes", processed_delta=None):
        payload = {} if payload is None else payload
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts, next_attempt_at, processed_at) "
                "VALUES ('telegram', %s, %s::jsonb, %s, %s, NOW() + (%s)::interval, "
                "CASE WHEN %s::text IS NULL THEN NULL ELSE NOW() + (%s)::interval END) "
                "ON CONFLICT (source, update_id) DO UPDATE SET status=EXCLUDED.status, attempts=EXCLUDED.attempts, "
                "payload=EXCLUDED.payload, next_attempt_at=EXCLUDED.next_attempt_at, processed_at=EXCLUDED.processed_at",
                (uid, json.dumps(payload), status, attempts, next_attempt_delta, processed_delta, processed_delta),
            )

    def _row(self, uid):
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT status, attempts, payload, last_error, processed_at, next_attempt_at, created_at "
                "FROM telegram_inbox WHERE source='telegram' AND update_id=%s",
                (uid,),
            )
            return cur.fetchone()

    def _poll(self, batches, forward_fn, *, event=None, api=None):
        token = "123456789:" + ("B" * 35)
        event = event or _StopEvent()
        api = api or _GatewayFakeAPI(batches, event)
        forwarded = []

        def fake_forward(update):
            forwarded.append(int(update.get("update_id")))
            return forward_fn(update)

        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": token}, clear=False), \
             mock.patch.object(telegram_gateway, "TelegramAPI", lambda _token: api), \
             mock.patch.object(telegram_gateway, "_forward_update", side_effect=fake_forward), \
             mock.patch.object(telegram_gateway, "_stop_event", event):
            telegram_gateway._poll_loop()
        return api, event, forwarded

    def test_poll_persists_redacted_pending_before_forward_and_marks_processing(self):
        uid = self._next_uid()
        secret = "sk-" + ("A" * 24)
        update = {"update_id": uid, "message": {"message_id": 1, "chat": {"id": 42}, "text": "hello " + secret}}
        seen = []

        def forward(u):
            row = self._row(uid)
            seen.append(row)
            return ("ok", 200, None)

        api, ev, forwarded = self._poll([[update]], forward)
        self.assertEqual(forwarded, [uid])
        self.assertEqual(seen[0][0], "pending")
        self.assertNotIn(secret, json.dumps(seen[0][2]))
        self.assertIn("hello", json.dumps(seen[0][2]))
        row = self._row(uid)
        self.assertEqual(row[0], "processing")
        self.assertEqual(row[1], 1)
        self.assertGreater(row[5].isoformat(), row[6].isoformat())
        self.assertGreaterEqual(api.offset_calls[-1], uid + 1)

    def test_poll_processing_update_does_not_clobber_done(self):
        uid = self._next_uid()
        update = {"update_id": uid, "message": {"message_id": 1, "chat": {"id": 42}, "text": "fast"}}

        def forward(u):
            with self.conn.cursor() as cur:
                cur.execute("UPDATE telegram_inbox SET status='done', processed_at=NOW(), payload='{}'::jsonb WHERE source='telegram' AND update_id=%s", (uid,))
            return ("ok", 200, None)

        self._poll([[update]], forward)
        row = self._row(uid)
        self.assertEqual(row[0], "done")
        self.assertEqual(row[2], {})

    def test_poll_skips_existing_done_and_failed_rows_and_advances_offset(self):
        done_uid, failed_uid = self._next_uid(), self._next_uid()
        self._insert_inbox(done_uid, status="done", attempts=1)
        self._insert_inbox(failed_uid, status="failed", attempts=5)
        calls = []
        api, ev, forwarded = self._poll(
            [[{"update_id": done_uid}, {"update_id": failed_uid}]],
            lambda u: (calls.append(u) or ("ok", 200, None)),
        )
        self.assertEqual(forwarded, [])
        self.assertEqual(calls, [])
        self.assertGreaterEqual(api.offset_calls[-1], failed_uid + 1)

    def test_poll_transient_failure_keeps_pending_redacts_error_and_holds_offset(self):
        uid = self._next_uid()
        secret = "sk-" + ("B" * 24)
        event = _StopEvent(stop_after_waits=1)
        api, ev, forwarded = self._poll(
            [[{"update_id": uid, "message": {"text": "fixture"}}]],
            lambda u: ("hold_transient", 500, "HTTP 500 " + secret),
            event=event,
        )
        self.assertEqual(forwarded, [uid])
        self.assertTrue(all(o == 0 for o in api.offset_calls))
        self.assertEqual(ev.waits, [2.0])
        row = self._row(uid)
        self.assertEqual(row[0], "pending")
        self.assertIsNotNone(row[3])
        self.assertNotIn(secret, row[3])
        self.assertGreater(row[5], row[6])

    def test_poll_poison_exhaustion_marks_failed_and_advances(self):
        uid = self._next_uid()
        secret = "sk-" + ("C" * 24)
        event = _StopEvent()
        with mock.patch.object(telegram_gateway, "MAX_POISON_ATTEMPTS", 2):
            api, ev, forwarded = self._poll(
                [[{"update_id": uid, "message": {"text": "bad"}}], []],
                lambda u: ("poison_retryable", 400, "HTTP 400 " + secret),
                event=event,
            )
        self.assertEqual(forwarded, [uid, uid])
        self.assertEqual(ev.waits, [2.0])
        row = self._row(uid)
        self.assertEqual(row[0], "failed")
        self.assertIsNotNone(row[3])
        self.assertNotIn(secret, row[3])
        self.assertGreaterEqual(api.offset_calls[-1], uid + 1)

    def test_drain_inbox_claims_due_rows_forwards_redacted_payload_and_fails_exhausted(self):
        uid_ok, uid_proc, uid_max = self._next_uid(), self._next_uid(), self._next_uid()
        self._insert_inbox(uid_ok, status="pending", attempts=0, payload={"update_id": uid_ok, "message": {"text": "fixture-body"}})
        self._insert_inbox(uid_proc, status="processing", attempts=1, payload={"update_id": uid_proc}, next_attempt_delta="-2 minutes")
        self._insert_inbox(uid_max, status="processing", attempts=telegram_gateway.INBOX_MAX_ATTEMPTS - 1,
                           payload={"update_id": uid_max, "message": {"text": "fixture-secret-body"}}, next_attempt_delta="-2 minutes")
        forwarded = []

        def fake_forward(update):
            forwarded.append(update)
            if int(update.get("update_id")) == uid_max:
                return ("hold_transient", 500, "HTTP 500")
            return ("ok", 200, None)

        with mock.patch.object(telegram_gateway, "_forward_update", side_effect=fake_forward), \
             self.assertLogs("worker.telegram_gateway", level="ERROR") as logs:
            telegram_gateway._drain_inbox_once()
        self.assertEqual(sorted(int(u["update_id"]) for u in forwarded), sorted([uid_ok, uid_proc, uid_max]))
        self.assertEqual(self._row(uid_ok)[1], 1)
        self.assertEqual(self._row(uid_proc)[1], 2)
        self.assertEqual(self._row(uid_max)[0], "failed")
        self.assertEqual(self._row(uid_max)[1], telegram_gateway.INBOX_MAX_ATTEMPTS)
        joined = "\n".join(logs.output)
        self.assertIn("inbox", joined.lower())
        self.assertNotIn("fixture-secret-body", joined)

    def test_health_exposes_inbox_counts_without_payload_or_chat_id(self):
        uid_p, uid_r, uid_f = self._next_uid(), self._next_uid(), self._next_uid()
        self._insert_inbox(uid_p, status="pending", payload={"text": "fixture-health-body", "chat_id": 789})
        self._insert_inbox(uid_r, status="processing", attempts=1, payload={"text": "fixture-health-body"})
        self._insert_inbox(uid_f, status="failed", attempts=5, payload={"text": "fixture-health-body"})
        health = telegram_gateway.health()
        for key in ("inbox_pending", "inbox_processing", "inbox_failed_recent"):
            self.assertIn(key, health)
        self.assertGreaterEqual(int(health["inbox_pending"]), 1)
        self.assertGreaterEqual(int(health["inbox_processing"]), 1)
        self.assertGreaterEqual(int(health["inbox_failed_recent"]), 1)
        dumped = json.dumps(health)
        self.assertNotIn("fixture-health-body", dumped)
        self.assertNotIn("789", dumped)

    def test_seo_app_has_no_inbox_privilege(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='seo_app')")
            exists = cur.fetchone()[0]
            if not exists:
                self.skipTest("seo_app role not present in this database")
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cur.execute("SELECT has_table_privilege('seo_app', 'public.telegram_inbox', %s)", (priv,))
                self.assertFalse(cur.fetchone()[0], priv)
                cur.execute("SELECT has_table_privilege('seo_worker', 'public.telegram_inbox', %s)", (priv,))
                self.assertTrue(cur.fetchone()[0], priv)

    def test_drain_sweeps_overdue_exhausted_rows_without_forwarding(self):
        uid = self._next_uid()
        self._insert_inbox(
            uid, status="processing", attempts=telegram_gateway.INBOX_MAX_ATTEMPTS,
            payload={"update_id": uid, "message": {"text": "fixture-exhausted-body"}},
            next_attempt_delta="-10 minutes",
        )
        with mock.patch.object(telegram_gateway, "_forward_update") as forward, \
             self.assertLogs("worker.telegram_gateway", level="ERROR") as logs:
            telegram_gateway._drain_inbox_once()
        forward.assert_not_called()
        row = self._row(uid)
        self.assertEqual(row[0], "failed")
        self.assertEqual(row[3], "max attempts exhausted (lease expired)")
        self.assertIsNotNone(row[4])
        joined = "\n".join(logs.output)
        self.assertIn("inbox", joined.lower())
        self.assertIn("max attempts exhausted", joined)
        self.assertNotIn("fixture-exhausted-body", joined)

    def test_record_incoming_sets_initial_delay_and_immediate_drain_skips_it(self):
        uid = self._next_uid()
        status = telegram_gateway._inbox_record_incoming(
            {"update_id": uid, "message": {"text": "fresh-body"}}
        )
        self.assertEqual(status, "pending")
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT next_attempt_at > NOW() + INTERVAL '10 seconds' FROM telegram_inbox "
                "WHERE source='telegram' AND update_id=%s",
                (uid,),
            )
            self.assertTrue(cur.fetchone()[0])
        with mock.patch.object(telegram_gateway, "_forward_update") as forward:
            telegram_gateway._drain_inbox_once()
        forward.assert_not_called()
        row = self._row(uid)
        self.assertEqual(row[0], "pending")
        self.assertEqual(row[1], 0)

    def test_drain_failure_does_not_overwrite_row_marked_done_in_flight(self):
        uid = self._next_uid()
        self._insert_inbox(uid, status="pending", attempts=0, payload={"update_id": uid})

        def fake_forward(payload):
            with self.conn.cursor() as cur:
                cur.execute(
                    "UPDATE telegram_inbox SET status='done', processed_at=NOW(), payload='{}'::jsonb "
                    "WHERE source='telegram' AND update_id=%s",
                    (uid,),
                )
            return ("hold_transient", None, "TimeoutError")

        with mock.patch.object(telegram_gateway, "_forward_update", side_effect=fake_forward):
            telegram_gateway._drain_inbox_once()
        row = self._row(uid)
        self.assertEqual(row[0], "done")
        self.assertEqual(row[2], {})
        self.assertIsNone(row[3])
        self.assertIsNotNone(row[4])

    def test_claim_dedupe_reclaims_stale_processing_but_not_fresh_or_done(self):
        from worker.bot import state
        for suffix in ("stale", "fresh", "done"):
            key = f"tg:9911000003{suffix}"
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key=%s", (key,))
            if suffix == "stale":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO bot_dedupe (dedupe_key, status, received_at, expires_at) "
                        "VALUES (%s, 'processing', NOW() - interval '200 seconds', NOW() + interval '24 hours')",
                        (key,),
                    )
                self.assertTrue(state.claim_dedupe(self.conn, key))
            elif suffix == "fresh":
                with self.conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO bot_dedupe (dedupe_key, status, received_at, expires_at) "
                        "VALUES (%s, 'processing', NOW() - interval '10 seconds', NOW() + interval '24 hours')",
                        (key,),
                    )
                self.assertFalse(state.claim_dedupe(self.conn, key))
            else:
                with self.conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO bot_dedupe (dedupe_key, status, received_at, expires_at) "
                        "VALUES (%s, 'done', NOW() - interval '200 seconds', NOW() + interval '24 hours')",
                        (key,),
                    )
                self.assertFalse(state.claim_dedupe(self.conn, key))
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key=%s", (key,))


class TelegramInboxServiceTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect("")
        self.conn.autocommit = True
        self.base = 991100000400000 + random.randint(0, 100000)
        self._seq = 0

    def tearDown(self):
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM telegram_inbox WHERE update_id >= %s AND update_id < %s", (self.base, self.base + 100000))
            cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key LIKE 'tg:9911000004%%'")
        self.conn.close()

    def _next_uid(self):
        self._seq += 1
        return self.base + self._seq

    def _insert_inbox(self, uid, *, status="pending", attempts=1):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO telegram_inbox (source, update_id, payload, status, attempts) "
                "VALUES ('telegram', %s, %s::jsonb, %s, %s)",
                (uid, json.dumps({"update_id": uid, "message": {"text": "fixture"}}), status, attempts),
            )

    def _row(self, uid):
        with self.conn.cursor() as cur:
            cur.execute("SELECT status, payload, last_error, processed_at, attempts FROM telegram_inbox WHERE source='telegram' AND update_id=%s", (uid,))
            return cur.fetchone()

    def test_handle_update_marks_inbox_done_and_scrubs_payload(self):
        from worker.bot import service
        from worker.bot.models import BotHandleRequest
        uid = self._next_uid()
        self._insert_inbox(uid, status="pending", attempts=1)
        with mock.patch.object(service, "_handle_update_impl", return_value=service.BotResponse(request_id="r1")) as impl:
            resp = service.handle_update(BotHandleRequest(update_id=uid, source="telegram"), conn=self.conn)
        self.assertEqual(resp.request_id, "r1")
        impl.assert_called_once()
        row = self._row(uid)
        self.assertEqual(row[0], "done")
        self.assertEqual(row[1], {})
        self.assertIsNone(row[2])
        self.assertIsNotNone(row[3])
        with self.conn.cursor() as cur:
            cur.execute("SELECT status FROM bot_dedupe WHERE dedupe_key=%s", (f"tg:{uid}",))
            self.assertEqual((cur.fetchone() or [None])[0], "done")

    def test_handle_update_skips_already_done_inbox(self):
        from worker.bot import service
        from worker.bot.models import BotHandleRequest
        uid = self._next_uid()
        self._insert_inbox(uid, status="done", attempts=1)
        with mock.patch.object(service, "_handle_update_impl") as impl:
            service.handle_update(BotHandleRequest(update_id=uid, source="telegram"), conn=self.conn)
        impl.assert_not_called()

    def test_handle_update_exception_releases_dedupe_and_marks_inbox_retry_or_failed(self):
        from worker.bot import service, state
        from worker.bot.models import BotHandleRequest
        secret = "sk-" + ("D" * 24)
        uid = self._next_uid()
        self._insert_inbox(uid, status="pending", attempts=1)
        with mock.patch.object(service, "_handle_update_impl", side_effect=RuntimeError("boom " + secret)):
            with self.assertRaises(RuntimeError):
                service.handle_update(BotHandleRequest(update_id=uid, source="telegram"), conn=self.conn)
        row = self._row(uid)
        self.assertEqual(row[0], "pending")
        self.assertIsNotNone(row[2])
        self.assertNotIn(secret, row[2])
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM bot_dedupe WHERE dedupe_key=%s", (f"tg:{uid}",))
            self.assertIsNone(cur.fetchone())

        uid2 = self._next_uid()
        self._insert_inbox(uid2, status="pending", attempts=state.INBOX_MAX_ATTEMPTS)
        with mock.patch.object(service, "_handle_update_impl", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                service.handle_update(BotHandleRequest(update_id=uid2, source="telegram"), conn=self.conn)
        row2 = self._row(uid2)
        self.assertEqual(row2[0], "failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
