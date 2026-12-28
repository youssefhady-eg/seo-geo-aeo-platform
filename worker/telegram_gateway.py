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
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import psycopg2
from fastapi import FastAPI, Header, HTTPException
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, ConfigDict

from worker.telegram_api import TelegramAPI, TelegramAPIError

log = logging.getLogger("worker.telegram_gateway")

POLL_TIMEOUT = max(1, int(os.environ.get("TELEGRAM_POLL_TIMEOUT", "30")))
OUTBOX_INTERVAL = max(1.0, float(os.environ.get("TELEGRAM_OUTBOX_INTERVAL", "5")))
OUTBOX_MAX_ATTEMPTS = max(1, int(os.environ.get("TELEGRAM_OUTBOX_MAX_ATTEMPTS", "10")))

_stop_event = threading.Event()
_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "last_poll_at": None,
    "last_poll_ok": False,
    "last_error": None,
    "last_send_at": None,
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


def _enqueue(kind: str, payload: dict[str, Any], chat_id: int | None = None) -> str:
    with _db_connect() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO telegram_outbox (kind, chat_id, payload) VALUES (%s, %s, %s::jsonb) RETURNING id",
                (kind, chat_id, json.dumps(payload, ensure_ascii=False)),
            )
            return str(cur.fetchone()["id"])


def _clean_nulls(value: Any) -> Any:
    """Remove None-valued keys Telegram rejects (e.g. url: null on an inline button)."""
    if isinstance(value, dict):
        return {k: _clean_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_clean_nulls(item) for item in value if item is not None]
    return value


def _send_message_payload(payload: dict[str, Any]) -> dict[str, Any]:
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
        return {"ok": True, "queued": False, "message_id": result.get("message_id")}
    except TelegramAPIError as exc:
        chat_id = payload.get("chat_id")
        try:
            chat_id_int = int(chat_id) if str(chat_id or "").lstrip("-").isdigit() else None
            outbox_id = _enqueue("message", payload, chat_id_int)
            _set_state(last_error=str(exc)[:300])
            return {"ok": True, "queued": True, "outbox_id": outbox_id, "error": str(exc)[:200]}
        except Exception as db_exc:
            log.warning("Telegram send failed and outbox enqueue failed: %s", type(db_exc).__name__)
            raise HTTPException(503, "Telegram delivery unavailable") from db_exc


def _answer_callback_payload(payload: dict[str, Any]) -> dict[str, Any]:
    api = _api()
    try:
        api.answer_callback_query(payload)
        return {"ok": True, "queued": False}
    except TelegramAPIError as exc:
        try:
            outbox_id = _enqueue("answer_callback", payload, None)
            _set_state(last_error=str(exc)[:300])
            return {"ok": True, "queued": True, "outbox_id": outbox_id, "error": str(exc)[:200]}
        except Exception as db_exc:
            log.warning("Telegram callback answer failed and outbox enqueue failed: %s", type(db_exc).__name__)
            raise HTTPException(503, "Telegram delivery unavailable") from db_exc


def _forward_update(update: dict[str, Any]) -> bool:
    body = json.dumps(update, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _forward_url(),
        data=body,
        headers=_forward_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return 200 <= int(response.status) < 300
    except Exception as exc:
        log.warning("n8n forward failed for update %s: %s", update.get("update_id"), type(exc).__name__)
        return False


def _poll_loop() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.error("Telegram gateway polling disabled: TELEGRAM_BOT_TOKEN missing")
        return
    api = TelegramAPI(token)
    try:
        api.delete_webhook()
    except Exception as exc:
        log.warning("Telegram deleteWebhook failed: %s", type(exc).__name__)
    offset = 0
    while not _stop_event.is_set():
        try:
            updates = api.get_updates(offset, poll_timeout=POLL_TIMEOUT)
            _set_state(last_poll_at=_utc_now(), last_poll_ok=True, last_error=None)
            for update in updates:
                update_id = update.get("update_id")
                if not isinstance(update_id, int) or update_id < offset:
                    continue
                if not _forward_update(update):
                    _set_state(last_poll_ok=False, last_error="n8n forward failed")
                    break
                offset = update_id + 1
        except TelegramAPIError as exc:
            _set_state(last_poll_ok=False, last_error=str(exc)[:300])
            if "409" in str(exc):
                try:
                    api.delete_webhook()
                except Exception:
                    pass
            _stop_event.wait(3.0)
        except Exception as exc:
            _set_state(last_poll_ok=False, last_error=type(exc).__name__)
            _stop_event.wait(3.0)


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
                    status = "failed" if attempts >= OUTBOX_MAX_ATTEMPTS else "pending"
                    delay = min(300, 5 * (2 ** min(attempts, 6)))
                    cur.execute(
                        "UPDATE telegram_outbox SET status = %s, attempts = %s, last_error = %s, "
                        "next_attempt_at = NOW() + (%s * INTERVAL '1 second') WHERE id = %s",
                        (status, attempts, str(exc)[:500], delay, row["id"]),
                    )
                    _set_state(last_error=str(exc)[:300])
        conn.commit()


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
                    "COUNT(*) FILTER (WHERE status = 'failed') AS failed FROM telegram_outbox"
                )
                row = cur.fetchone() or {}
                result["outbox_pending"] = int(row.get("pending") or 0)
                result["outbox_failed"] = int(row.get("failed") or 0)
    except Exception:
        result["outbox_pending"] = None
        result["outbox_failed"] = None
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
