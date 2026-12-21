"""Postgres state helpers for bot sessions, dedupe, onboarding precedence and HMAC continuations."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import time
from datetime import datetime, timezone

from psycopg2.extras import Json, RealDictCursor

BOT_MODES = ("idle", "await_arg", "site_picker")
_CONTINUATION_DOMAIN = b"seo-worker-bot-continuation-v1"


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def claim_dedupe(conn, key: str, ttl_hours: int = 24) -> bool:
    """Atomically claim a dedupe key; expired keys can be reclaimed."""
    key = str(key or "").strip()
    if not key:
        return False
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO bot_dedupe (dedupe_key, status, received_at, expires_at)
            VALUES (%s, 'processing', NOW(), NOW() + make_interval(hours => %s))
            ON CONFLICT (dedupe_key) DO UPDATE
               SET status = 'processing',
                   received_at = NOW(),
                   expires_at = EXCLUDED.expires_at
             WHERE bot_dedupe.expires_at <= NOW()
            RETURNING dedupe_key
            """,
            (key, int(ttl_hours)),
        )
        return cur.fetchone() is not None


def mark_dedupe_done(conn, key: str) -> bool:
    with _cursor(conn) as cur:
        cur.execute(
            "UPDATE bot_dedupe SET status = 'done' WHERE dedupe_key = %s",
            (str(key or ""),),
        )
        return cur.rowcount > 0


def release_dedupe(conn, key: str) -> bool:
    with _cursor(conn) as cur:
        cur.execute("DELETE FROM bot_dedupe WHERE dedupe_key = %s", (str(key or ""),))
        return cur.rowcount > 0


def get_session(conn, chat_id: int, telegram_user_id: int) -> dict | None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT chat_id, telegram_user_id, mode, step, payload,
                   last_site_id::text AS last_site_id, last_site_at, updated_at
              FROM bot_sessions
             WHERE chat_id = %s AND telegram_user_id = %s
            """,
            (int(chat_id), int(telegram_user_id)),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def set_session_mode(
    conn,
    chat_id: int,
    telegram_user_id: int,
    mode: str,
    step: str | None = None,
    payload: dict | None = None,
    expected_mode: str | None = None,
) -> bool:
    """Set mode/step/payload, optionally guarded by expected_mode; preserves last_site."""
    if mode not in BOT_MODES:
        raise ValueError(f"invalid bot session mode: {mode!r}")
    if payload is not None and not isinstance(payload, dict):
        raise TypeError("payload must be a dict or None")
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO bot_sessions (chat_id, telegram_user_id, mode, step, payload, updated_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
               SET mode = EXCLUDED.mode,
                   step = EXCLUDED.step,
                   payload = EXCLUDED.payload
                       || CASE
                           WHEN NOT (EXCLUDED.payload ? 'last_context_meta') AND bot_sessions.payload ? 'last_context_meta'
                               THEN jsonb_build_object('last_context_meta', bot_sessions.payload->'last_context_meta')
                           ELSE '{}'::jsonb
                       END
                       || CASE
                           WHEN NOT (EXCLUDED.payload ? 'recent_turns') AND bot_sessions.payload ? 'recent_turns'
                               THEN jsonb_build_object('recent_turns', bot_sessions.payload->'recent_turns')
                           ELSE '{}'::jsonb
                       END
                       || CASE
                           WHEN NOT (EXCLUDED.payload ? 'last_reply_meta') AND bot_sessions.payload ? 'last_reply_meta'
                               THEN jsonb_build_object('last_reply_meta', bot_sessions.payload->'last_reply_meta')
                           ELSE '{}'::jsonb
                       END,
                   updated_at = NOW()
             WHERE (%s::text IS NULL OR bot_sessions.mode = %s)
            RETURNING chat_id
            """,
            (
                int(chat_id), int(telegram_user_id), mode, step, Json(payload or {}),
                expected_mode, expected_mode,
            ),
        )
        return cur.fetchone() is not None


def clear_session_mode(conn, chat_id: int, telegram_user_id: int) -> bool:
    with _cursor(conn) as cur:
        cur.execute(
            """
            UPDATE bot_sessions
               SET mode = 'idle', step = NULL,
                   payload = CASE
                       WHEN jsonb_typeof(payload) <> 'object' THEN '{}'::jsonb
                       ELSE (CASE WHEN payload ? 'last_context_meta'
                                  THEN jsonb_build_object('last_context_meta', payload->'last_context_meta')
                                  ELSE '{}'::jsonb END)
                            || (CASE WHEN payload ? 'recent_turns'
                                     THEN jsonb_build_object('recent_turns', payload->'recent_turns')
                                     ELSE '{}'::jsonb END)
                            || (CASE WHEN payload ? 'last_reply_meta'
                                     THEN jsonb_build_object('last_reply_meta', payload->'last_reply_meta')
                                     ELSE '{}'::jsonb END)
                   END,
                   updated_at = NOW()
             WHERE chat_id = %s AND telegram_user_id = %s
            """,
            (int(chat_id), int(telegram_user_id)),
        )
        return cur.rowcount > 0


def touch_last_site(conn, chat_id: int, telegram_user_id: int, site_id) -> bool:
    if not site_id:
        return False
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at, updated_at)
            VALUES (%s, %s, %s::uuid, NOW(), NOW())
            ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
               SET last_site_id = EXCLUDED.last_site_id,
                   last_site_at = EXCLUDED.last_site_at,
                   updated_at = NOW()
            RETURNING chat_id
            """,
            (int(chat_id), int(telegram_user_id), str(site_id)),
        )
        return cur.fetchone() is not None


def record_site_context(
    conn,
    chat_id: int,
    telegram_user_id: int,
    site_id,
    domain: str,
    reason: str,
) -> bool:
    """Touch last_site and persist lightweight last_context_meta in payload, preserving other keys."""
    if not site_id:
        return False
    meta = {
        "site_id": str(site_id),
        "domain": str(domain or ""),
        "reason": str(reason or "command"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    with _cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO bot_sessions (chat_id, telegram_user_id, last_site_id, last_site_at, payload, updated_at)
            VALUES (%s, %s, %s::uuid, NOW(), %s, NOW())
            ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
               SET last_site_id = EXCLUDED.last_site_id,
                   last_site_at = EXCLUDED.last_site_at,
                   payload = jsonb_set(
                       CASE WHEN jsonb_typeof(bot_sessions.payload) = 'object'
                            THEN bot_sessions.payload ELSE '{}'::jsonb END,
                       '{last_context_meta}',
                       EXCLUDED.payload->'last_context_meta',
                       true
                   ),
                   updated_at = NOW()
            RETURNING chat_id
            """,
            (int(chat_id), int(telegram_user_id), str(site_id), Json({"last_context_meta": meta})),
        )
        return cur.fetchone() is not None


def get_last_context_meta(conn, chat_id: int, telegram_user_id: int) -> dict | None:
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT payload->'last_context_meta' AS meta
              FROM bot_sessions
             WHERE chat_id = %s AND telegram_user_id = %s
            """,
            (int(chat_id), int(telegram_user_id)),
        )
        row = cur.fetchone()
    meta = row.get("meta") if row else None
    return meta if isinstance(meta, dict) else None


_RECENT_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _parse_recent_ts(value) -> datetime | None:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _clean_recent_text(text, max_chars: int) -> str:
    from worker.bot.sanitize import strip_invisible
    value = _RECENT_HTML_TAG_RE.sub("", "" if text is None else str(text))
    value = html.unescape(value)
    value = strip_invisible(value)
    value = " ".join(value.split())
    limit = max(0, int(max_chars or 0))
    if limit and len(value) > limit:
        value = value[:limit].rstrip()
    return value


def _filter_recent_turns(turns, ttl_minutes: int = 15, max_turns: int = 6) -> list[dict]:
    if not isinstance(turns, list):
        return []
    now = datetime.now(timezone.utc)
    ttl_seconds = max(0, int(ttl_minutes)) * 60
    fresh: list[dict] = []
    for item in turns:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        ts = item.get("ts")
        dt = _parse_recent_ts(ts)
        if dt is None:
            continue
        age = (now - dt).total_seconds()
        if age > ttl_seconds or age < -300:
            continue
        intent = item.get("intent")
        fresh.append({
            "role": role,
            "text": text,
            "intent": str(intent) if isinstance(intent, str) and intent else None,
            "ts": str(ts),
        })
    cap = max(0, int(max_turns or 0))
    return fresh[-cap:] if cap else []


def get_recent_turns(conn, chat_id: int, user_id: int, ttl_minutes: int = 15) -> list[dict]:
    """Return fresh recent conversational turns stored in bot_sessions.payload."""
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
    payload = row.get("payload") if row else None
    if not isinstance(payload, dict):
        return []
    return _filter_recent_turns(payload.get("recent_turns"), ttl_minutes=ttl_minutes, max_turns=6)


def append_recent_turn(
    conn,
    chat_id: int,
    user_id: int,
    role: str,
    text: str,
    intent: str | None = None,
    max_turns: int = 6,
    max_chars: int = 400,
    ttl_minutes: int = 15,
) -> bool:
    """Append one sanitized conversational turn while preserving all other payload keys/state."""
    role = str(role or "").strip().lower()
    if role not in ("user", "assistant"):
        raise ValueError(f"invalid recent turn role: {role!r}")
    cleaned = _clean_recent_text(text, max_chars)
    if not cleaned:
        return False
    now_iso = datetime.now(timezone.utc).isoformat()
    turn = {"role": role, "text": cleaned, "intent": str(intent) if intent else None, "ts": now_iso}
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s FOR UPDATE",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
        existing_payload = row.get("payload") if row and isinstance(row.get("payload"), dict) else {}
        turns = _filter_recent_turns(existing_payload.get("recent_turns"), ttl_minutes=ttl_minutes, max_turns=max_turns)
        turns.append(turn)
        cap = max(0, int(max_turns or 0))
        if cap:
            turns = turns[-cap:]
        new_payload = dict(existing_payload)
        new_payload["recent_turns"] = turns
        if row:
            cur.execute(
                """
                UPDATE bot_sessions
                   SET payload = CASE WHEN jsonb_typeof(payload) = 'object' THEN payload ELSE '{}'::jsonb END
                                 || jsonb_build_object('recent_turns', %s::jsonb)
                 WHERE chat_id = %s AND telegram_user_id = %s
                """,
                (json.dumps(turns, ensure_ascii=False), int(chat_id), int(user_id)),
            )
        else:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
                   SET payload = CASE WHEN jsonb_typeof(bot_sessions.payload) = 'object'
                                      THEN bot_sessions.payload ELSE '{}'::jsonb END
                                 || jsonb_build_object('recent_turns', EXCLUDED.payload->'recent_turns')
                """,
                (int(chat_id), int(user_id), Json(new_payload)),
            )
    return True


def get_last_reply_meta(conn, chat_id: int, user_id: int) -> dict | None:
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
    payload = row.get("payload") if row else None
    meta = payload.get("last_reply_meta") if isinstance(payload, dict) else None
    return dict(meta) if isinstance(meta, dict) else None


def record_reply_meta(
    conn,
    chat_id: int,
    user_id: int,
    intent: str,
    reason: str | None = None,
    domain: str | None = None,
    site_id: str | None = None,
    updated_at: str | None = None,
) -> bool:
    """Store metadata for the latest handled reply without touching site context or pending modes."""
    meta = {
        "intent": str(intent or "out_of_scope"),
        "reason": str(reason) if reason else None,
        "domain": str(domain) if domain else None,
        "site_id": str(site_id) if site_id else None,
        "updated_at": str(updated_at or datetime.now(timezone.utc).isoformat()),
    }
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s FOR UPDATE",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                """
                UPDATE bot_sessions
                   SET payload = CASE WHEN jsonb_typeof(payload) = 'object' THEN payload ELSE '{}'::jsonb END
                                 || jsonb_build_object('last_reply_meta', %s::jsonb)
                 WHERE chat_id = %s AND telegram_user_id = %s
                """,
                (json.dumps(meta, ensure_ascii=False), int(chat_id), int(user_id)),
            )
        else:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, jsonb_build_object('last_reply_meta', %s::jsonb))
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
                   SET payload = CASE WHEN jsonb_typeof(bot_sessions.payload) = 'object'
                                      THEN bot_sessions.payload ELSE '{}'::jsonb END
                                 || jsonb_build_object('last_reply_meta', EXCLUDED.payload->'last_reply_meta')
                """,
                (int(chat_id), int(user_id), json.dumps(meta, ensure_ascii=False)),
            )
    return True


def get_active_last_site(
    conn,
    chat_id: int,
    telegram_user_id: int,
    ttl_minutes: int = 15,
) -> str | None:
    """Return last_site_id when fresh (TTL) and the site is still active; else None."""
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT b.last_site_id::text AS last_site_id
              FROM bot_sessions b
              JOIN sites s ON s.site_id = b.last_site_id
             WHERE b.chat_id = %s
               AND b.telegram_user_id = %s
               AND b.last_site_at IS NOT NULL
               AND b.last_site_at >= NOW() - make_interval(mins => %s)
               AND s.is_active IS TRUE
             LIMIT 1
            """,
            (int(chat_id), int(telegram_user_id), int(ttl_minutes)),
        )
        row = cur.fetchone()
        return row["last_site_id"] if row else None


def has_active_onboarding(conn, chat_id: int) -> bool:
    """True when telegram_onboarding_state has an active addsite/editsite flow."""
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT 1
              FROM telegram_onboarding_state
             WHERE chat_id = %s AND mode IN ('add', 'edit')
             LIMIT 1
            """,
            (int(chat_id),),
        )
        return cur.fetchone() is not None


def _continuation_key() -> bytes:
    secret = os.environ.get("WORKER_TOKEN") or os.environ.get("VAULT_KEY")
    if not secret:
        raise RuntimeError("continuation signing requires WORKER_TOKEN or VAULT_KEY")
    return hmac.new(secret.encode("utf-8"), _CONTINUATION_DOMAIN, hashlib.sha256).digest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def sign_continuation(payload: dict, ttl_minutes: int = 15) -> str:
    """Sign a continuation payload with domain-separated HMAC-SHA256."""
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    body = dict(payload)
    body["exp"] = int(time.time()) + int(ttl_minutes * 60)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    body_b64 = _b64encode(raw)
    sig = hmac.new(_continuation_key(), body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64encode(sig)}"


def verify_continuation(token: str) -> dict | None:
    """Return the payload for a valid unexpired token; None for invalid/tampered/expired."""
    key = _continuation_key()
    try:
        if not isinstance(token, str) or token.count(".") != 1:
            return None
        body_b64, sig_b64 = token.split(".", 1)
        expected = hmac.new(key, body_b64.encode("ascii"), hashlib.sha256).digest()
        given = _b64decode(sig_b64)
        if not hmac.compare_digest(expected, given):
            return None
        payload = json.loads(_b64decode(body_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = payload.get("exp")
        if not isinstance(exp, int) or exp <= int(time.time()):
            return None
        return payload
    except Exception:
        return None


__all__ = [
    "BOT_MODES",
    "append_recent_turn",
    "claim_dedupe",
    "clear_session_mode",
    "get_active_last_site",
    "get_last_context_meta",
    "get_last_reply_meta",
    "get_recent_turns",
    "get_session",
    "has_active_onboarding",
    "mark_dedupe_done",
    "record_reply_meta",
    "record_site_context",
    "release_dedupe",
    "set_session_mode",
    "sign_continuation",
    "touch_last_site",
    "verify_continuation",
]
