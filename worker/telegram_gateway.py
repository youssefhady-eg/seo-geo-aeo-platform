"""Telegram gateway: polling, resilient sending, and durable outbox retries.

Runs as a small FastAPI service. It owns the bot token, polls Telegram without
requiring a public webhook/domain, forwards updates to n8n WF09 locally, and
provides authenticated local send/answer endpoints that n8n uses instead of
calling Telegram directly. Failed sends are persisted in telegram_outbox and
retried with backoff.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import psycopg2
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, ConfigDict

from worker.bot.sanitize import redact_json, redact_secrets
from worker.telegram_api import TelegramAPI, TelegramAPIError
from worker.telegram_poller import (
    DEFAULT_MAX_POISON_ATTEMPTS,
    OUTCOME_HOLD_CONFIG,
    OUTCOME_HOLD_TRANSIENT,
    OUTCOME_OK,
    OUTCOME_POISON,
    RelayTracker,
    backoff_delay,
    classify_forward_result,
)

log = logging.getLogger("worker.telegram_gateway")

POLL_TIMEOUT = max(1, int(os.environ.get("TELEGRAM_POLL_TIMEOUT", "30")))
OUTBOX_INTERVAL = max(1.0, float(os.environ.get("TELEGRAM_OUTBOX_INTERVAL", "5")))
OUTBOX_MAX_ATTEMPTS = max(1, int(os.environ.get("TELEGRAM_OUTBOX_MAX_ATTEMPTS", "10")))
INBOX_LEASE_SECONDS = 180
INBOX_INITIAL_DELAY_SECONDS = 30
INBOX_MAX_ATTEMPTS = max(1, int(os.environ.get("TELEGRAM_INBOX_MAX_ATTEMPTS", "5")))
INBOX_INTERVAL = max(1.0, float(os.environ.get("TELEGRAM_INBOX_INTERVAL", "5")))
MAX_POISON_ATTEMPTS = max(1, int(os.environ.get("TELEGRAM_MAX_POISON_ATTEMPTS", str(DEFAULT_MAX_POISON_ATTEMPTS))))

_stop_event = threading.Event()
_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "last_poll_at": None,
    "last_poll_ok": False,
    "last_error": None,
    "last_send_at": None,
    "last_forward_ok": False,
    "last_forward_error": None,
    "consecutive_forward_failures": 0,
    "updates_dead_lettered": 0,
    "dead_letters": [],
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _set_state(**kwargs: Any) -> None:
    with _state_lock:
        _state.update(kwargs)


def _get_state() -> dict[str, Any]:
    with _state_lock:
        return dict(_state)


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is not configured")
    return value


def _api() -> TelegramAPI:
    return TelegramAPI(_required_env("TELEGRAM_BOT_TOKEN"))


def _forward_url() -> str:
    return _required_env("TELEGRAM_UPDATE_FORWARD_URL")


def _forward_headers() -> dict[str, str]:
    name = _required_env("N8N_WEBHOOK_HEADER_NAME")
    value = _required_env("N8N_WEBHOOK_HEADER_VALUE")
    return {name: value, "Content-Type": "application/json"}


def _require_gateway_auth(authorization: str) -> None:
    token = os.environ.get("WORKER_TOKEN", "").strip()
    if len(token) < 24:
        raise HTTPException(503, "WORKER_TOKEN is missing or too short")
    if not hmac.compare_digest(str(authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


class _SendRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chat_id: int | str
    text: str
    parse_mode: str | None = "HTML"
    disable_web_page_preview: bool | None = True
    reply_markup: dict[str, Any] | None = None


class _AnswerCallbackRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    callback_query_id: str
    text: str | None = ""


def _db_connect():
    return psycopg2.connect("")


def _chat_id_int(chat_id: Any) -> int | None:
    match = re.fullmatch(r"-?\d+", str(chat_id or "").strip())
    return int(match.group(0)) if match else None


def _insert_outbox_row(
    kind: str,
    payload: dict[str, Any],
    chat_id: int | None = None,
    *,
    status: str = "pending",
    attempts: int = 0,
    last_error: str | None = None,
) -> str:
    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO telegram_outbox (kind, chat_id, payload, status, attempts, last_error) "
                "VALUES (%s, %s, %s::jsonb, %s, %s, %s) RETURNING id",
                (kind, chat_id, json.dumps(payload, ensure_ascii=False), status, int(attempts), last_error),
            )
            return str(cur.fetchone()["id"])


def _enqueue(kind: str, payload: dict[str, Any], chat_id: int | None = None) -> str:
    return _insert_outbox_row(kind, payload, chat_id)


def _inbox_record_incoming(update: dict[str, Any]) -> str:
    """Durably persist a redacted inbound update before forwarding it to n8n."""
    update_id = update.get("update_id")
    if not isinstance(update_id, int):
        raise ValueError("invalid update_id")
    payload = redact_json(update)
    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO telegram_inbox (source, update_id, payload, next_attempt_at) "
                "VALUES ('telegram', %s, %s::jsonb, NOW() + (%s * INTERVAL '1 second')) "
                "ON CONFLICT (source, update_id) DO NOTHING "
                "RETURNING id, status",
                (update_id, json.dumps(payload, ensure_ascii=False), INBOX_INITIAL_DELAY_SECONDS),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "SELECT id, status FROM telegram_inbox WHERE source = 'telegram' AND update_id = %s",
                    (update_id,),
                )
                row = cur.fetchone()
        conn.commit()
    return str((row or {}).get("status") or "pending")


def _inbox_mark_processing(update_id: int) -> None:
    with _db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE telegram_inbox SET status = 'processing', attempts = attempts + 1, "
                "next_attempt_at = NOW() + (%s * INTERVAL '1 second'), last_error = NULL "
                "WHERE source = 'telegram' AND update_id = %s AND status = 'pending'",
                (INBOX_LEASE_SECONDS, int(update_id)),
            )
        conn.commit()


def _inbox_mark_failure(
    update_id: int,
    outcome: str,
    error: str,
    *,
    poison_dead: bool = False,
    poison_attempts: int = 0,
    delay_seconds: float = 5.0,
) -> None:
    clean_error = redact_secrets(str(error or "forward failed"))[:500]
    with _db_connect() as conn:
        with conn.cursor() as cur:
            if poison_dead:
                cur.execute(
                    "UPDATE telegram_inbox SET status = 'failed', attempts = GREATEST(attempts, %s), "
                    "last_error = %s, processed_at = COALESCE(processed_at, NOW()), next_attempt_at = NOW() "
                    "WHERE source = 'telegram' AND update_id = %s AND status <> 'done'",
                    (int(poison_attempts or 0), clean_error, int(update_id)),
                )
            else:
                cur.execute(
                    "UPDATE telegram_inbox SET status = 'pending', last_error = %s, "
                    "next_attempt_at = NOW() + (%s * INTERVAL '1 second') "
                    "WHERE source = 'telegram' AND update_id = %s AND status IN ('pending', 'processing')",
                    (clean_error, max(0.0, float(delay_seconds)), int(update_id)),
                )
        conn.commit()


def _clean_nulls(value: Any) -> Any:
    """Remove None-valued keys Telegram rejects (e.g. url: null on an inline button)."""
    if isinstance(value, dict):
        return {k: _clean_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_clean_nulls(item) for item in value if item is not None]
    return value


def _send_message_payload(payload: dict[str, Any]) -> JSONResponse:
    payload = dict(payload)
    if "reply_markup" in payload:
        cleaned = _clean_nulls(payload.get("reply_markup"))
        if cleaned:
            payload["reply_markup"] = cleaned
        else:
            payload.pop("reply_markup", None)
    api = _api()
    try:
        data = api.send_message(payload)
        _set_state(last_send_at=_utc_now(), last_error=None)
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        return JSONResponse(
            status_code=200,
            content={"ok": True, "queued": False, "message_id": result.get("message_id")},
        )
    except TelegramAPIError as exc:
        chat_id_int = _chat_id_int(payload.get("chat_id"))
        error = redact_secrets(str(exc))[:500]
        if not getattr(exc, "retryable", True):
            try:
                outbox_id = _insert_outbox_row(
                    "message", payload, chat_id_int, status="failed", attempts=1, last_error=error,
                )
            except Exception as db_exc:
                log.warning("Telegram send rejected and failed-outbox insert failed: %s", type(db_exc).__name__)
                raise HTTPException(503, "Telegram delivery unavailable") from db_exc
            _set_state(last_error=error[:300])
            log.error(
                "telegram outbox row failed: outbox_id=%s kind=message attempts=1 error=%s",
                outbox_id, error[:300],
            )
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False, "queued": False, "retryable": False,
                    "status": getattr(exc, "status", None), "outbox_id": outbox_id, "error": error[:300],
                },
            )
        try:
            outbox_id = _insert_outbox_row("message", payload, chat_id_int)
        except Exception as db_exc:
            log.warning("Telegram send failed and outbox enqueue failed: %s", type(db_exc).__name__)
            raise HTTPException(503, "Telegram delivery unavailable") from db_exc
        _set_state(last_error=error[:300])
        return JSONResponse(
            status_code=202,
            content={
                "ok": False, "queued": True, "retryable": True,
                "outbox_id": outbox_id, "error": error[:300],
            },
        )


def _answer_callback_payload(payload: dict[str, Any]) -> JSONResponse:
    api = _api()
    try:
        api.answer_callback_query(payload)
        return JSONResponse(status_code=200, content={"ok": True, "queued": False})
    except TelegramAPIError as exc:
        error = redact_secrets(str(exc))[:500]
        if not getattr(exc, "retryable", True):
            try:
                outbox_id = _insert_outbox_row(
                    "answer_callback", payload, None, status="failed", attempts=1, last_error=error,
                )
            except Exception as db_exc:
                log.warning("Telegram callback rejected and failed-outbox insert failed: %s", type(db_exc).__name__)
                raise HTTPException(503, "Telegram delivery unavailable") from db_exc
            _set_state(last_error=error[:300])
            log.error(
                "telegram outbox row failed: outbox_id=%s kind=answer_callback attempts=1 error=%s",
                outbox_id, error[:300],
            )
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False, "queued": False, "retryable": False,
                    "status": getattr(exc, "status", None), "outbox_id": outbox_id, "error": error[:300],
                },
            )
        try:
            outbox_id = _insert_outbox_row("answer_callback", payload, None)
        except Exception as db_exc:
            log.warning("Telegram callback failed and outbox enqueue failed: %s", type(db_exc).__name__)
            raise HTTPException(503, "Telegram delivery unavailable") from db_exc
        _set_state(last_error=error[:300])
        return JSONResponse(
            status_code=202,
            content={
                "ok": False, "queued": True, "retryable": True,
                "outbox_id": outbox_id, "error": error[:300],
            },
        )


def _safe_poll_error(exc: Exception) -> str:
    """Sanitize poll/forward errors without ever returning a bot-token URL."""
    if isinstance(exc, TelegramAPIError):
        status = getattr(exc, "status", None)
        if status is not None:
            try:
                return f"Telegram API HTTP {int(status)}"
            except (TypeError, ValueError):
                return "Telegram API error"
        return type(exc).__name__
    return redact_secrets(type(exc).__name__)[:120]


def _safe_forward_error(outcome: str, status_code: int | None, error_name: str | None) -> str:
    if status_code is not None:
        try:
            return f"HTTP {int(status_code)}"
        except (TypeError, ValueError):
            pass
    if error_name:
        return redact_secrets(str(error_name))[:120]
    return redact_secrets(str(outcome or "forward failed"))[:120]


def _sync_tracker_state(tracker: RelayTracker) -> None:
    _set_state(
        last_forward_ok=tracker.last_forward_ok,
        last_forward_error=tracker.last_forward_error,
        consecutive_forward_failures=tracker.consecutive_forward_failures,
        updates_dead_lettered=tracker.updates_dead_lettered,
        dead_letters=[dict(item) for item in tracker.dead_letters],
    )


def _forward_update(update: dict[str, Any]) -> tuple[str, int | None, str | None]:
    body = json.dumps(update, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _forward_url(),
        data=body,
        headers=_forward_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            status = int(response.status)
            outcome = classify_forward_result(status)
            if outcome == OUTCOME_OK:
                return outcome, status, None
            return outcome, status, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        outcome = classify_forward_result(status)
        log.warning("n8n forward failed for update %s: HTTP %s (%s)", update.get("update_id"), status, outcome)
        return outcome, status, f"HTTP {status}"
    except Exception as exc:
        name = type(exc).__name__
        log.warning("n8n forward failed for update %s: %s", update.get("update_id"), name)
        return classify_forward_result(None, name), None, name


def _poll_loop() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.error("Telegram gateway polling disabled: TELEGRAM_BOT_TOKEN missing")
        return
    api = TelegramAPI(token)
    tracker = RelayTracker(max_poison_attempts=MAX_POISON_ATTEMPTS)
    _sync_tracker_state(tracker)
    try:
        api.delete_webhook()
    except Exception as exc:
        log.warning("Telegram deleteWebhook failed: %s", type(exc).__name__)
    offset = 0
    poll_failures = 0
    while not _stop_event.is_set():
        try:
            updates = api.get_updates(offset, poll_timeout=POLL_TIMEOUT)
            poll_failures = 0
            _set_state(last_poll_at=_utc_now(), last_poll_ok=True, last_error=None)
        except TelegramAPIError as exc:
            poll_failures += 1
            _set_state(last_poll_ok=False, last_error=_safe_poll_error(exc))
            if getattr(exc, "status", None) == 409 or "409" in str(exc):
                try:
                    api.delete_webhook()
                except Exception:
                    pass
            if _stop_event.wait(backoff_delay(poll_failures)):
                break
            continue
        except Exception as exc:
            poll_failures += 1
            _set_state(last_poll_ok=False, last_error=_safe_poll_error(exc))
            if _stop_event.wait(backoff_delay(poll_failures)):
                break
            continue

        for update in updates:
            if _stop_event.is_set():
                break
            update_id = update.get("update_id")
            if not isinstance(update_id, int) or update_id < offset:
                continue
            try:
                inbox_status = _inbox_record_incoming(update)
            except Exception as exc:
                log.warning("telegram inbox persist failed for update %s: %s", update_id, type(exc).__name__)
                tracker.record_forward_failure(OUTCOME_HOLD_TRANSIENT, None, type(exc).__name__)
                _sync_tracker_state(tracker)
                _stop_event.wait(backoff_delay(tracker.consecutive_forward_failures))
                hold = True
                break
            if inbox_status in ("done", "failed"):
                offset = update_id + 1
                continue
            hold = False
            while not _stop_event.is_set():
                outcome, status_code, error_name = _forward_update(update)
                if outcome == OUTCOME_OK:
                    try:
                        _inbox_mark_processing(update_id)
                    except Exception as exc:
                        log.warning("telegram inbox mark processing failed for update %s: %s", update_id, type(exc).__name__)
                    tracker.record_forward_ok()
                    _sync_tracker_state(tracker)
                    offset = update_id + 1
                    break
                tracker.record_forward_failure(outcome, status_code, error_name)
                _sync_tracker_state(tracker)
                safe_error = _safe_forward_error(outcome, status_code, error_name)
                if outcome == OUTCOME_POISON:
                    dead, attempts = tracker.record_poison_attempt(update_id, status_code, outcome)
                    _sync_tracker_state(tracker)
                    if dead:
                        try:
                            _inbox_mark_failure(
                                update_id, outcome, safe_error,
                                poison_dead=True, poison_attempts=attempts,
                            )
                        except Exception as exc:
                            log.warning("telegram inbox mark failed failed for update %s: %s", update_id, type(exc).__name__)
                        offset = update_id + 1
                        break
                    wait_for = backoff_delay(attempts)
                    try:
                        _inbox_mark_failure(update_id, outcome, safe_error, delay_seconds=wait_for)
                    except Exception as exc:
                        log.warning("telegram inbox mark retry failed for update %s: %s", update_id, type(exc).__name__)
                    if _stop_event.wait(wait_for):
                        hold = True
                        break
                    continue
                delay = backoff_delay(tracker.consecutive_forward_failures)
                try:
                    _inbox_mark_failure(update_id, outcome, safe_error, delay_seconds=delay)
                except Exception as exc:
                    log.warning("telegram inbox mark retry failed for update %s: %s", update_id, type(exc).__name__)
                _stop_event.wait(delay)
                hold = True
                break
            if hold or _stop_event.is_set():
                break


def _execute_outbox_row(row: dict[str, Any]) -> None:
    kind = str(row.get("kind") or "message")
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    api = _api()
    if kind == "answer_callback":
        api.answer_callback_query(payload)
    else:
        api.send_message(payload)


def _drain_outbox_once() -> None:
    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, kind, chat_id, payload, attempts
                  FROM telegram_outbox
                 WHERE status = 'pending' AND next_attempt_at <= NOW()
                 ORDER BY created_at
                 LIMIT 10
                FOR UPDATE SKIP LOCKED
                """
            )
            rows = [dict(row) for row in cur.fetchall()]
            for row in rows:
                attempts = int(row.get("attempts") or 0) + 1
                try:
                    _execute_outbox_row(row)
                    cur.execute(
                        "UPDATE telegram_outbox SET status = 'sent', attempts = %s, sent_at = NOW(), last_error = NULL WHERE id = %s",
                        (attempts, row["id"]),
                    )
                    _set_state(last_send_at=_utc_now(), last_error=None)
                except Exception as exc:
                    error = redact_secrets(str(exc))[:500]
                    non_retryable = isinstance(exc, TelegramAPIError) and not bool(getattr(exc, "retryable", True))
                    status = "failed" if non_retryable or attempts >= OUTBOX_MAX_ATTEMPTS else "pending"
                    delay = min(300, 5 * (2 ** min(attempts, 6)))
                    cur.execute(
                        "UPDATE telegram_outbox SET status = %s, attempts = %s, last_error = %s, "
                        "next_attempt_at = NOW() + (%s * INTERVAL '1 second') WHERE id = %s",
                        (status, attempts, error, delay, row["id"]),
                    )
                    _set_state(last_error=error[:300])
                    if status == "failed":
                        log.error(
                            "telegram outbox row failed: outbox_id=%s kind=%s attempts=%s error=%s",
                            row["id"], str(row.get("kind") or "message"), attempts, error[:300],
                        )
        conn.commit()


def _drain_inbox_once() -> None:
    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE telegram_inbox
                   SET status = 'failed',
                       last_error = 'max attempts exhausted (lease expired)',
                       processed_at = COALESCE(processed_at, NOW()),
                       next_attempt_at = NOW()
                 WHERE status IN ('pending', 'processing')
                   AND next_attempt_at <= NOW()
                   AND attempts >= %s
                RETURNING id, source, update_id, attempts
                """,
                (INBOX_MAX_ATTEMPTS,),
            )
            exhausted = [dict(row) for row in cur.fetchall()]
        conn.commit()
    for row in exhausted:
        log.error(
            "telegram inbox row failed: inbox_id=%s source=%s update_id=%s attempts=%s error=max attempts exhausted (lease expired)",
            row["id"], row.get("source"), row.get("update_id"), row.get("attempts"),
        )

    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, source, update_id, payload, attempts
                  FROM telegram_inbox
                 WHERE status IN ('pending', 'processing')
                   AND next_attempt_at <= NOW()
                   AND attempts < %s
                 ORDER BY created_at
                 LIMIT 10
                FOR UPDATE SKIP LOCKED
                """,
                (INBOX_MAX_ATTEMPTS,),
            )
            rows = [dict(row) for row in cur.fetchall()]
            for row in rows:
                cur.execute(
                    "UPDATE telegram_inbox SET status = 'processing', attempts = attempts + 1, "
                    "next_attempt_at = NOW() + (%s * INTERVAL '1 second'), last_error = NULL "
                    "WHERE id = %s",
                    (INBOX_LEASE_SECONDS, row["id"]),
                )
        conn.commit()

    for row in rows:
        attempts = int(row.get("attempts") or 0) + 1
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        outcome, status_code, error_name = _forward_update(payload)
        if outcome == OUTCOME_OK:
            continue
        error = _safe_forward_error(outcome, status_code, error_name)
        if attempts >= INBOX_MAX_ATTEMPTS:
            with _db_connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE telegram_inbox SET status = 'failed', attempts = %s, last_error = %s, "
                        "processed_at = COALESCE(processed_at, NOW()), next_attempt_at = NOW() "
                        "WHERE id = %s AND status IN ('pending', 'processing')",
                        (attempts, error, row["id"]),
                    )
                conn.commit()
            log.error(
                "telegram inbox row failed: inbox_id=%s source=%s update_id=%s attempts=%s error=%s",
                row["id"], row.get("source"), row.get("update_id"), attempts, error[:300],
            )
        else:
            delay = min(300, 5 * (2 ** min(attempts, 6)))
            with _db_connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE telegram_inbox SET status = 'pending', attempts = %s, last_error = %s, "
                        "next_attempt_at = NOW() + (%s * INTERVAL '1 second') WHERE id = %s "
                        "AND status IN ('pending', 'processing')",
                        (attempts, error, delay, row["id"]),
                    )
                conn.commit()


def _inbox_loop() -> None:
    while not _stop_event.is_set():
        try:
            _drain_inbox_once()
        except Exception as exc:
            log.warning("Telegram inbox drain failed: %s", type(exc).__name__)
        _stop_event.wait(INBOX_INTERVAL)


def _outbox_loop() -> None:
    while not _stop_event.is_set():
        try:
            _drain_outbox_once()
        except Exception as exc:
            log.warning("Telegram outbox drain failed: %s", type(exc).__name__)
        _stop_event.wait(OUTBOX_INTERVAL)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    _stop_event.clear()
    threads = [
        threading.Thread(target=_poll_loop, name="telegram-poll", daemon=True),
        threading.Thread(target=_inbox_loop, name="telegram-inbox", daemon=True),
        threading.Thread(target=_outbox_loop, name="telegram-outbox", daemon=True),
    ]
    for thread in threads:
        thread.start()
    yield
    _stop_event.set()


app = FastAPI(title="Telegram Gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)


@app.get("/health")
def health() -> dict[str, Any]:
    result = {"status": "ok", **_get_state()}
    try:
        with _db_connect() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT COUNT(*) FILTER (WHERE status = 'pending') AS pending, "
                    "COUNT(*) FILTER (WHERE status = 'failed') AS failed, "
                    "COUNT(*) FILTER (WHERE status = 'failed' AND "
                    "  (next_attempt_at >= NOW() - INTERVAL '1 hour' OR created_at >= NOW() - INTERVAL '1 hour')) AS failed_recent "
                    "FROM telegram_outbox"
                )
                row = cur.fetchone() or {}
                result["outbox_pending"] = int(row.get("pending") or 0)
                result["outbox_failed"] = int(row.get("failed") or 0)
                result["outbox_failed_recent"] = int(row.get("failed_recent") or 0)
                cur.execute(
                    "SELECT COUNT(*) FILTER (WHERE status = 'pending') AS inbox_pending, "
                    "COUNT(*) FILTER (WHERE status = 'processing') AS inbox_processing, "
                    "COUNT(*) FILTER (WHERE status = 'failed' AND COALESCE(processed_at, created_at) >= NOW() - INTERVAL '1 hour') AS inbox_failed_recent "
                    "FROM telegram_inbox"
                )
                irow = cur.fetchone() or {}
                result["inbox_pending"] = int(irow.get("inbox_pending") or 0)
                result["inbox_processing"] = int(irow.get("inbox_processing") or 0)
                result["inbox_failed_recent"] = int(irow.get("inbox_failed_recent") or 0)
    except Exception:
        result["outbox_pending"] = None
        result["outbox_failed"] = None
        result["outbox_failed_recent"] = None
        result["inbox_pending"] = None
        result["inbox_processing"] = None
        result["inbox_failed_recent"] = None
    return result


@app.post("/internal/send")
def internal_send(req: _SendRequest, authorization: str = Header(default="")) -> dict[str, Any]:
    _require_gateway_auth(authorization)
    payload = req.model_dump(exclude_none=True)
    if not str(payload.get("text") or "").strip():
        raise HTTPException(422, "text is required")
    return _send_message_payload(payload)


@app.post("/internal/answer-callback")
def internal_answer_callback(req: _AnswerCallbackRequest, authorization: str = Header(default="")) -> dict[str, Any]:
    _require_gateway_auth(authorization)
    payload = req.model_dump(exclude_none=True)
    return _answer_callback_payload(payload)
