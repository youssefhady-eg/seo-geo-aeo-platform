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

import psycopg2
from worker.bot.sanitize import contains_secret, redact_secrets

BOT_MODES = ("idle", "await_arg", "site_picker")
_CONTINUATION_DOMAIN = b"seo-worker-bot-continuation-v1"
RECENT_TURNS_TTL_MINUTES = 1440
RECENT_TURNS_MAX = 20
SUMMARY_KEEP_RECENT = 8
SUMMARY_MAX_CHARS = 1500
MEMORY_LIMIT = 20
MEMORY_KEY_MAX = 80
MEMORY_VALUE_MAX = 500
_MEMORY_UUID_ZERO = "00000000-0000-0000-0000-000000000000"
INBOX_MAX_ATTEMPTS = max(1, int(os.environ.get("TELEGRAM_INBOX_MAX_ATTEMPTS", "5")))
SENT_CARDS_KEY = "sent_cards"
SENT_CARDS_TTL_SECONDS = 900


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def claim_dedupe(conn, key: str, ttl_hours: int = 24, *, stale_processing_seconds: int = 180) -> bool:
    """Atomically claim a dedupe key; expired keys and stale processing leases can be reclaimed."""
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
                OR (
                    bot_dedupe.status = 'processing'
                    AND bot_dedupe.received_at <= NOW() - (%s * INTERVAL '1 second')
                )
            RETURNING dedupe_key
            """,
            (key, int(ttl_hours), int(stale_processing_seconds)),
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


def _inbox_savepoint_rollback(conn, name: str) -> None:
    try:
        with _cursor(conn) as cur:
            cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
            cur.execute(f"RELEASE SAVEPOINT {name}")
    except Exception:
        pass


def _inbox_use_savepoint(conn) -> bool:
    return not bool(getattr(conn, "autocommit", False))


def get_inbox_status(conn, source: str, update_id: int) -> str | None:
    """Return telegram_inbox status or None when the row/table is absent."""
    src = str(source or "telegram")
    uid = int(update_id)
    use_sp = _inbox_use_savepoint(conn)
    try:
        with _cursor(conn) as cur:
            if use_sp:
                cur.execute("SAVEPOINT sp_inbox_status")
            try:
                cur.execute(
                    "SELECT status FROM telegram_inbox WHERE source = %s AND update_id = %s",
                    (src, uid),
                )
                row = cur.fetchone()
            except psycopg2.errors.UndefinedTable:
                if use_sp:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_inbox_status")
                    cur.execute("RELEASE SAVEPOINT sp_inbox_status")
                return None
            if use_sp:
                cur.execute("RELEASE SAVEPOINT sp_inbox_status")
        return str(row["status"]) if row else None
    except psycopg2.errors.UndefinedTable:
        _inbox_savepoint_rollback(conn, "sp_inbox_status")
        return None


def mark_inbox_done(conn, source: str, update_id: int) -> bool:
    """Mark a processed inbox row done, clear its error, and scrub its payload."""
    src = str(source or "telegram")
    uid = int(update_id)
    use_sp = _inbox_use_savepoint(conn)
    try:
        with _cursor(conn) as cur:
            if use_sp:
                cur.execute("SAVEPOINT sp_inbox_done")
            try:
                cur.execute(
                    "UPDATE telegram_inbox SET status = 'done', processed_at = NOW(), "
                    "last_error = NULL, payload = '{}'::jsonb "
                    "WHERE source = %s AND update_id = %s",
                    (src, uid),
                )
                changed = cur.rowcount > 0
            except psycopg2.errors.UndefinedTable:
                if use_sp:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_inbox_done")
                    cur.execute("RELEASE SAVEPOINT sp_inbox_done")
                return False
            if use_sp:
                cur.execute("RELEASE SAVEPOINT sp_inbox_done")
        return changed
    except psycopg2.errors.UndefinedTable:
        _inbox_savepoint_rollback(conn, "sp_inbox_done")
        return False


def mark_inbox_retry_or_failed(
    conn,
    source: str,
    update_id: int,
    error: str,
    *,
    max_attempts: int | None = None,
) -> str | None:
    """Move a failed inbox row back to pending, or to failed once attempts are exhausted."""
    src = str(source or "telegram")
    uid = int(update_id)
    limit = INBOX_MAX_ATTEMPTS if max_attempts is None else max(1, int(max_attempts))
    clean_error = redact_secrets(str(error or "inbox processing failed"))[:500]
    use_sp = _inbox_use_savepoint(conn)
    try:
        with _cursor(conn) as cur:
            if use_sp:
                cur.execute("SAVEPOINT sp_inbox_retry")
            try:
                cur.execute(
                    """
                    UPDATE telegram_inbox
                       SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'pending' END,
                           last_error = %s,
                           processed_at = CASE WHEN attempts >= %s THEN COALESCE(processed_at, NOW()) ELSE NULL END,
                           next_attempt_at = CASE WHEN attempts >= %s THEN NOW() ELSE NOW() + INTERVAL '5 seconds' END
                     WHERE source = %s AND update_id = %s
                    RETURNING status
                    """,
                    (limit, clean_error, limit, limit, src, uid),
                )
                row = cur.fetchone()
            except psycopg2.errors.UndefinedTable:
                if use_sp:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_inbox_retry")
                    cur.execute("RELEASE SAVEPOINT sp_inbox_retry")
                return None
            if use_sp:
                cur.execute("RELEASE SAVEPOINT sp_inbox_retry")
        return str(row["status"]) if row else None
    except psycopg2.errors.UndefinedTable:
        _inbox_savepoint_rollback(conn, "sp_inbox_retry")
        return None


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
                           WHEN NOT (EXCLUDED.payload ? 'conversation_summary') AND bot_sessions.payload ? 'conversation_summary'
                               THEN jsonb_build_object('conversation_summary', bot_sessions.payload->'conversation_summary')
                           ELSE '{}'::jsonb
                       END
                       || CASE
                           WHEN NOT (EXCLUDED.payload ? 'conversation_summary_updated_at') AND bot_sessions.payload ? 'conversation_summary_updated_at'
                               THEN jsonb_build_object('conversation_summary_updated_at', bot_sessions.payload->'conversation_summary_updated_at')
                           ELSE '{}'::jsonb
                       END
                       || CASE
                           WHEN NOT (EXCLUDED.payload ? 'sent_cards') AND bot_sessions.payload ? 'sent_cards'
                               THEN jsonb_build_object('sent_cards', bot_sessions.payload->'sent_cards')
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
                            || (CASE WHEN payload ? 'conversation_summary'
                                     THEN jsonb_build_object('conversation_summary', payload->'conversation_summary')
                                     ELSE '{}'::jsonb END)
                            || (CASE WHEN payload ? 'conversation_summary_updated_at'
                                     THEN jsonb_build_object('conversation_summary_updated_at', payload->'conversation_summary_updated_at')
                                     ELSE '{}'::jsonb END)
                            || (CASE WHEN payload ? 'sent_cards'
                                     THEN jsonb_build_object('sent_cards', payload->'sent_cards')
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


def _fresh_sent_cards(raw, ttl_seconds: int = SENT_CARDS_TTL_SECONDS) -> dict:
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    ttl = max(0, int(ttl_seconds))
    fresh: dict = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        try:
            at = float(value.get("at") or 0)
        except (TypeError, ValueError):
            continue
        card_hash = str(value.get("hash") or "").strip()[:32]
        if card_hash and now - at <= ttl:
            fresh[str(key)] = {"hash": card_hash, "at": at}
    return fresh


def get_sent_cards(conn, chat_id: int, telegram_user_id: int, ttl_seconds: int = SENT_CARDS_TTL_SECONDS) -> dict:
    """Return fresh cross-turn sent-card hashes from bot_sessions.payload (zero migration)."""
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s",
            (int(chat_id), int(telegram_user_id)),
        )
        row = cur.fetchone()
    payload = row.get("payload") if row else None
    raw = payload.get(SENT_CARDS_KEY) if isinstance(payload, dict) else None
    return _fresh_sent_cards(raw, ttl_seconds=ttl_seconds)


def remember_sent_card(
    conn,
    chat_id: int,
    telegram_user_id: int,
    site_id,
    section: str,
    card_hash: str,
    ttl_seconds: int = SENT_CARDS_TTL_SECONDS,
) -> bool:
    """Persist one freshly sent (site_id, section) card hash in bot_sessions.payload."""
    key = f"{str(site_id or '').strip()}:{str(section or '').strip().lower()}"
    h = str(card_hash or "").strip()[:32]
    if not key or key.endswith(":") or not h:
        return False
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s FOR UPDATE",
            (int(chat_id), int(telegram_user_id)),
        )
        row = cur.fetchone()
        payload = row.get("payload") if row and isinstance(row.get("payload"), dict) else {}
        cards = _fresh_sent_cards(payload.get(SENT_CARDS_KEY), ttl_seconds=ttl_seconds)
        cards[key] = {"hash": h, "at": time.time()}
        if len(cards) > 64:
            cards = dict(sorted(cards.items(), key=lambda kv: kv[1]["at"])[-64:])
        if row:
            cur.execute(
                """
                UPDATE bot_sessions
                   SET payload = jsonb_set(
                       CASE WHEN jsonb_typeof(payload) = 'object' THEN payload ELSE '{}'::jsonb END,
                       '{sent_cards}', %s::jsonb, true
                   )
                 WHERE chat_id = %s AND telegram_user_id = %s
                """,
                (json.dumps(cards, ensure_ascii=False), int(chat_id), int(telegram_user_id)),
            )
        else:
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
                   SET payload = jsonb_set(
                       CASE WHEN jsonb_typeof(bot_sessions.payload) = 'object'
                            THEN bot_sessions.payload ELSE '{}'::jsonb END,
                       '{sent_cards}', EXCLUDED.payload->'sent_cards', true
                   )
                """,
                (int(chat_id), int(telegram_user_id), Json({SENT_CARDS_KEY: cards})),
            )
    return True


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
    value = redact_secrets(value)
    limit = max(0, int(max_chars or 0))
    if limit and len(value) > limit:
        value = value[:limit].rstrip()
    return value


def _filter_recent_turns(turns, ttl_minutes: int = RECENT_TURNS_TTL_MINUTES, max_turns: int = RECENT_TURNS_MAX) -> list[dict]:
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
            "text": redact_secrets(text),
            "intent": str(intent) if isinstance(intent, str) and intent else None,
            "ts": str(ts),
        })
    cap = max(0, int(max_turns or 0))
    return fresh[-cap:] if cap else []


def get_recent_turns(
    conn,
    chat_id: int,
    user_id: int,
    ttl_minutes: int = RECENT_TURNS_TTL_MINUTES,
    max_turns: int = RECENT_TURNS_MAX,
) -> list[dict]:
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
    return _filter_recent_turns(payload.get("recent_turns"), ttl_minutes=ttl_minutes, max_turns=max_turns)


def append_recent_turn(
    conn,
    chat_id: int,
    user_id: int,
    role: str,
    text: str,
    intent: str | None = None,
    max_turns: int = RECENT_TURNS_MAX,
    max_chars: int = 1200,
    ttl_minutes: int = RECENT_TURNS_TTL_MINUTES,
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


def safe_append_recent_turn(conn, chat_id: int, user_id: int, role: str, text: str, **kwargs) -> bool:
    """Savepoint-guarded wrapper around append_recent_turn so failures never abort outer tx."""
    use_sp = not bool(getattr(conn, "autocommit", False))
    try:
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("SAVEPOINT sp_recent_turn")
        ok = append_recent_turn(conn, chat_id, user_id, role, text, **kwargs)
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("RELEASE SAVEPOINT sp_recent_turn")
        return bool(ok)
    except Exception:
        if use_sp:
            try:
                with _cursor(conn) as cur:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_recent_turn")
                    cur.execute("RELEASE SAVEPOINT sp_recent_turn")
            except Exception:
                pass
        return False


def _merge_summary_lines(prev_lines: list[str], older_lines: list[str]) -> list[str]:
    if not prev_lines:
        return list(older_lines)
    if not older_lines:
        return list(prev_lines)
    max_overlap = min(len(prev_lines), len(older_lines))
    for k in range(max_overlap, 0, -1):
        if prev_lines[-k:] == older_lines[:k]:
            return prev_lines + older_lines[k:]
    # If prev_lines was left-trimmed by max_chars while older_lines still spans it, avoid duplication.
    plen = len(prev_lines)
    if plen <= len(older_lines):
        for idx in range(len(older_lines) - plen, -1, -1):
            if older_lines[idx:idx + plen] == prev_lines:
                return list(older_lines)
    return prev_lines + older_lines


def _cap_summary_lines(lines: list[str], max_chars: int) -> str:
    limit = max(0, int(max_chars or 0))
    if not lines or limit <= 0:
        return ""
    kept: list[str] = []
    total = 0
    for raw_line in reversed(lines):
        line = str(raw_line or "").strip()
        if not line:
            continue
        if not kept and len(line) > limit:
            kept.append(line[:limit].rstrip())
            break
        needed = len(line) + (1 if kept else 0)
        if total + needed > limit:
            break
        kept.append(line)
        total += needed
    kept.reverse()
    return "\n".join(kept)


def refresh_conversation_summary(
    conn,
    chat_id: int,
    user_id: int,
    keep_recent: int = SUMMARY_KEEP_RECENT,
    max_chars: int = SUMMARY_MAX_CHARS,
) -> bool:
    """Deterministically refresh rolling conversation_summary from turns older than keep_recent."""
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s FOR UPDATE",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
        existing_payload = row.get("payload") if row and isinstance(row.get("payload"), dict) else {}
        turns = _filter_recent_turns(
            existing_payload.get("recent_turns"),
            ttl_minutes=RECENT_TURNS_TTL_MINUTES,
            max_turns=RECENT_TURNS_MAX,
        )
        keep = max(0, int(keep_recent))
        older = turns[:-keep] if keep else list(turns)
        if not older:
            return False
        older_lines: list[str] = []
        for item in older:
            role = str(item.get("role") or "").strip()
            turn_text = " ".join(str(item.get("text") or "").split())
            if role in ("user", "assistant") and turn_text:
                older_lines.append(f"{role}: {turn_text}")
        if not older_lines:
            return False
        prev_raw = existing_payload.get("conversation_summary")
        prev_lines = [ln.strip() for ln in redact_secrets(prev_raw).splitlines() if ln.strip()] if isinstance(prev_raw, str) else []
        merged = _merge_summary_lines(prev_lines, older_lines)
        summary = _cap_summary_lines(merged, max_chars)
        summary = redact_secrets(summary)
        if not summary:
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        if row:
            cur.execute(
                """
                UPDATE bot_sessions
                   SET payload = CASE WHEN jsonb_typeof(payload) = 'object' THEN payload ELSE '{}'::jsonb END
                                 || jsonb_build_object(
                                     'conversation_summary', to_jsonb(%s::text),
                                     'conversation_summary_updated_at', to_jsonb(%s::text)
                                 )
                 WHERE chat_id = %s AND telegram_user_id = %s
                """,
                (summary, now_iso, int(chat_id), int(user_id)),
            )
        else:
            new_payload = dict(existing_payload)
            new_payload["conversation_summary"] = summary
            new_payload["conversation_summary_updated_at"] = now_iso
            cur.execute(
                """
                INSERT INTO bot_sessions (chat_id, telegram_user_id, payload)
                VALUES (%s, %s, %s)
                ON CONFLICT (chat_id, telegram_user_id) DO UPDATE
                   SET payload = CASE WHEN jsonb_typeof(bot_sessions.payload) = 'object'
                                      THEN bot_sessions.payload ELSE '{}'::jsonb END
                                 || jsonb_build_object(
                                     'conversation_summary', EXCLUDED.payload->'conversation_summary',
                                     'conversation_summary_updated_at', EXCLUDED.payload->'conversation_summary_updated_at'
                                 )
                """,
                (int(chat_id), int(user_id), Json(new_payload)),
            )
    return True


def safe_refresh_conversation_summary(conn, chat_id: int, user_id: int, **kwargs) -> bool:
    """Savepoint-guarded wrapper around refresh_conversation_summary so failures never abort outer tx."""
    use_sp = not bool(getattr(conn, "autocommit", False))
    try:
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("SAVEPOINT sp_conv_summary")
        ok = refresh_conversation_summary(conn, chat_id, user_id, **kwargs)
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("RELEASE SAVEPOINT sp_conv_summary")
        return bool(ok)
    except Exception:
        if use_sp:
            try:
                with _cursor(conn) as cur:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_conv_summary")
                    cur.execute("RELEASE SAVEPOINT sp_conv_summary")
            except Exception:
                pass
        return False


def get_conversation_summary(conn, chat_id: int, user_id: int) -> str:
    """Return stored rolling conversation summary from bot_sessions.payload, or empty string."""
    with _cursor(conn) as cur:
        cur.execute(
            "SELECT payload->>'conversation_summary' AS summary FROM bot_sessions WHERE chat_id = %s AND telegram_user_id = %s",
            (int(chat_id), int(user_id)),
        )
        row = cur.fetchone()
    summary = row.get("summary") if row else None
    return redact_secrets(summary.strip()) if isinstance(summary, str) else ""


def _safe_memory_read(conn, fn, default):
    """Run a memory read under a savepoint so a missing table never aborts the caller transaction."""
    use_sp = not bool(getattr(conn, "autocommit", False))
    try:
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("SAVEPOINT sp_memory_read")
        result = fn()
        if use_sp:
            with _cursor(conn) as cur:
                cur.execute("RELEASE SAVEPOINT sp_memory_read")
        return result
    except psycopg2.errors.UndefinedTable:
        if use_sp:
            try:
                with _cursor(conn) as cur:
                    cur.execute("ROLLBACK TO SAVEPOINT sp_memory_read")
                    cur.execute("RELEASE SAVEPOINT sp_memory_read")
            except psycopg2.Error:
                pass
        return default


def safe_get_conversation_summary(conn, chat_id: int, user_id: int) -> str:
    return _safe_memory_read(
        conn, lambda: get_conversation_summary(conn, chat_id, user_id), "",
    )


def safe_get_bot_memories(conn, tenant_id: str, user_id: str, **kwargs) -> list[dict]:
    return _safe_memory_read(
        conn, lambda: get_bot_memories(conn, tenant_id, user_id, **kwargs), [],
    )


_MEMORY_KEY_SEP_RE = re.compile(r"[^\w]+|_+", re.UNICODE)
_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|pass|passcode|secret|secrets|token|tokens|"
    r"api_?key|apikey|access_?token|refresh_?token|auth_?token|bearer_?token|"
    r"bot_?token|oauth_?token|private_?key|client_?secret|app_?password|vault_?key|"
    r"encryption_?key|webhook_?secret|webhook_?header_?value|credentials?|auth|"
    r"authorization|cookie|x_?api_?key|db_?pass|db_?password)(?:$|_)|"
    r"(?:^|_)(?:كلمة_?(?:السر|المرور)|باسورد|مفتاح_?(?:api|خاص|سري)|رمز_?سري)(?:$|_)",
    re.I,
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:or-v1-|ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bshp(?:at|ss|ca|pa)_[A-Fa-f0-9]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I),
    re.compile(
        r"\b(?:password|passwd|api_?key|access_?token|refresh_?token|client_?secret|"
        r"app_?password|private_?key|secret_?key)\s*[:=]\s*\S{4,}",
        re.I,
    ),
    re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|https?)://[^/\s:@]+:[^/\s@]+@", re.I),
)


def _normalize_memory_key(value: str) -> str:
    from worker.bot.sanitize import strip_invisible
    cleaned = strip_invisible("" if value is None else str(value)).lower()
    cleaned = _MEMORY_KEY_SEP_RE.sub("_", cleaned).strip("_")
    if len(cleaned) > MEMORY_KEY_MAX:
        cleaned = cleaned[:MEMORY_KEY_MAX].strip("_")
    if not cleaned:
        raise ValueError("memory key cannot be empty")
    return cleaned


def _looks_like_secret(key: str, value: str) -> bool:
    if key and _SECRET_KEY_RE.search(key):
        return True
    for pat in _SECRET_VALUE_PATTERNS:
        if pat.search(value):
            return True
    return False


def _normalize_memory_value(value: str, *, key: str = "") -> str:
    from worker.bot.sanitize import strip_invisible
    cleaned = strip_invisible("" if value is None else str(value))
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > MEMORY_VALUE_MAX:
        cleaned = cleaned[:MEMORY_VALUE_MAX].rstrip()
    if not cleaned:
        raise ValueError("memory value cannot be empty")
    if _looks_like_secret(key, cleaned) or contains_secret(cleaned):
        raise ValueError("cannot store secrets, tokens, or passwords in memory")
    return cleaned


def remember_bot_memory(
    conn,
    tenant_id: str,
    user_id: str,
    key: str,
    value: str,
    site_id: str | None = None,
    source: str = "user",
) -> dict:
    """Upsert a tenant+user-scoped durable memory fact (user-level or site-scoped)."""
    tid = str(tenant_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not uid:
        raise ValueError("tenant_id and user_id are required")
    src = str(source or "user").strip().lower()
    if src not in ("user", "agent"):
        raise ValueError(f"invalid memory source: {source!r}")
    norm_key = _normalize_memory_key(key)
    norm_val = _normalize_memory_value(value, key=norm_key)
    sid = str(site_id or "").strip() or None
    sql = f"""
        INSERT INTO bot_memories (tenant_id, user_id, site_id, memory_key, memory_value, source, created_at, updated_at)
        VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, %s, NOW(), NOW())
        ON CONFLICT (tenant_id, user_id, COALESCE(site_id, '{_MEMORY_UUID_ZERO}'::uuid), memory_key)
        DO UPDATE
           SET memory_value = EXCLUDED.memory_value,
               source = EXCLUDED.source,
               updated_at = NOW()
        RETURNING id::text AS id, memory_key AS key, memory_value AS value,
                  site_id::text AS site_id, source, updated_at
    """
    with _cursor(conn) as cur:
        cur.execute(sql, (tid, uid, sid, norm_key, norm_val, src))
        row = cur.fetchone()
    updated = row.get("updated_at") if row else None
    return {
        "id": str(row.get("id") or "") if row else "",
        "key": str(row.get("key") or norm_key) if row else norm_key,
        "value": str(row.get("value") or norm_val) if row else norm_val,
        "site_id": row.get("site_id") if row else sid,
        "source": str(row.get("source") or src) if row else src,
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else str(updated or ""),
    }


def get_bot_memories(
    conn,
    tenant_id: str,
    user_id: str,
    site_id: str | None = None,
    limit: int = MEMORY_LIMIT,
    *,
    include_all_sites: bool = False,
) -> list[dict]:
    """Return durable tenant+user-scoped memory facts ordered by updated_at DESC."""
    tid = str(tenant_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not uid:
        return []
    sid = str(site_id or "").strip() or None
    cap = max(1, min(int(limit or MEMORY_LIMIT), 100))
    with _cursor(conn) as cur:
        if include_all_sites:
            cur.execute(
                """
                SELECT memory_key AS key, memory_value AS value,
                       site_id::text AS site_id, updated_at
                  FROM bot_memories
                 WHERE tenant_id = %s::uuid
                   AND user_id = %s::uuid
                 ORDER BY updated_at DESC, id DESC
                 LIMIT %s
                """,
                (tid, uid, cap),
            )
        elif sid is not None:
            cur.execute(
                """
                SELECT memory_key AS key, memory_value AS value,
                       site_id::text AS site_id, updated_at
                  FROM bot_memories
                 WHERE tenant_id = %s::uuid
                   AND user_id = %s::uuid
                   AND (site_id IS NULL OR site_id = %s::uuid)
                 ORDER BY updated_at DESC, id DESC
                 LIMIT %s
                """,
                (tid, uid, sid, cap),
            )
        else:
            cur.execute(
                """
                SELECT memory_key AS key, memory_value AS value,
                       site_id::text AS site_id, updated_at
                  FROM bot_memories
                 WHERE tenant_id = %s::uuid
                   AND user_id = %s::uuid
                   AND site_id IS NULL
                 ORDER BY updated_at DESC, id DESC
                 LIMIT %s
                """,
                (tid, uid, cap),
            )
        rows = cur.fetchall() or []
    out: list[dict] = []
    for row in rows:
        updated = row.get("updated_at")
        out.append({
            "key": str(row.get("key") or ""),
            "value": redact_secrets(str(row.get("value") or "")),
            "site_id": row.get("site_id"),
            "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else str(updated or ""),
        })
    return out


def forget_bot_memory(
    conn,
    tenant_id: str,
    user_id: str,
    key: str,
    site_id: str | None = None,
) -> bool:
    """Delete a tenant+user-scoped memory key (user-level or site-scoped); return True if deleted."""
    tid = str(tenant_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not uid:
        return False
    try:
        norm_key = _normalize_memory_key(key)
    except ValueError:
        return False
    sid = str(site_id or "").strip() or None
    with _cursor(conn) as cur:
        if sid is not None:
            cur.execute(
                """
                DELETE FROM bot_memories
                 WHERE tenant_id = %s::uuid
                   AND user_id = %s::uuid
                   AND site_id = %s::uuid
                   AND memory_key = %s
                """,
                (tid, uid, sid, norm_key),
            )
        else:
            cur.execute(
                """
                DELETE FROM bot_memories
                 WHERE tenant_id = %s::uuid
                   AND user_id = %s::uuid
                   AND site_id IS NULL
                   AND memory_key = %s
                """,
                (tid, uid, norm_key),
            )
        return cur.rowcount > 0


def clear_bot_memories(conn, tenant_id: str, user_id: str) -> int:
    """Delete all durable memory rows for this tenant+user; return count deleted."""
    tid = str(tenant_id or "").strip()
    uid = str(user_id or "").strip()
    if not tid or not uid:
        return 0
    with _cursor(conn) as cur:
        cur.execute(
            """
            DELETE FROM bot_memories
             WHERE tenant_id = %s::uuid
               AND user_id = %s::uuid
            """,
            (tid, uid),
        )
        return int(cur.rowcount or 0)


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
    secret = (
        os.environ.get("BOT_CONTINUATION_SECRET")
        or os.environ.get("VAULT_KEY")
        or os.environ.get("WORKER_TOKEN")
    )
    if not secret:
        raise RuntimeError("continuation signing requires BOT_CONTINUATION_SECRET, VAULT_KEY, or WORKER_TOKEN")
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
    "MEMORY_KEY_MAX",
    "MEMORY_LIMIT",
    "MEMORY_VALUE_MAX",
    "RECENT_TURNS_MAX",
    "RECENT_TURNS_TTL_MINUTES",
    "SUMMARY_KEEP_RECENT",
    "SUMMARY_MAX_CHARS",
    "INBOX_MAX_ATTEMPTS",
    "append_recent_turn",
    "claim_dedupe",
    "_inbox_savepoint_rollback",
    "get_inbox_status",
    "mark_inbox_done",
    "mark_inbox_retry_or_failed",
    "clear_bot_memories",
    "clear_session_mode",
    "forget_bot_memory",
    "get_active_last_site",
    "get_bot_memories",
    "get_conversation_summary",
    "get_last_context_meta",
    "get_recent_turns",
    "get_session",
    "has_active_onboarding",
    "mark_dedupe_done",
    "record_site_context",
    "refresh_conversation_summary",
    "release_dedupe",
    "remember_bot_memory",
    "safe_append_recent_turn",
    "safe_get_bot_memories",
    "safe_get_conversation_summary",
    "safe_refresh_conversation_summary",
    "set_session_mode",
    "sign_continuation",
    "touch_last_site",
    "verify_continuation",
]