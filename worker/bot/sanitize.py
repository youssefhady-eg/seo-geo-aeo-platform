"""Text/domain normalization and shared secret-redaction helpers for the Telegram bot.

This module is the single source of truth for redacting credentials before bot
text is persisted, summarized, stored as memory, or sent to an LLM.
"""
from __future__ import annotations

import os
import re

from worker.urls import INVISIBLE_CHARS_RE, normalize_domain, strip_invisible

INVISIBLE_RE = INVISIBLE_CHARS_RE

_REDACTED = "[REDACTED]"
_RUNTIME_SECRET_MIN_LEN = 12
_SECRET_ENV_NAME_RE = re.compile(
    r"(?i)(?:(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PWD|API_?KEY|APIKEY|"
    r"ACCESS_?KEY|ACCESS_?TOKEN|REFRESH_?TOKEN|PRIVATE_?KEY|VAULT_?KEY|"
    r"ENCRYPTION_?KEY|CLIENT_?SECRET|WEBHOOK_?SECRET|WEBHOOK_?HEADER_?VALUE|"
    r"AUTH)(?:$|_)|^PGPASSWORD$)"
)

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_URL_CREDENTIAL_RE = re.compile(
    r"(?i)\b((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|https?)://[^/\s:@]*:)([^/\s@]+)(@)"
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(authorization|cookie|x-api-key)\b(\s*:\s*)([^\r\n]+)"
)
_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:password|passwd|pwd|passcode|secret|api_key|apikey|token|'
    r'access_token|refresh_token|worker_token|vault_key|bot_token|client_secret|'
    r'authorization|cookie|x-api-key|webhook_secret|db_pass|db_password)"\s*:\s*")([^"]+)(")'
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|passcode|secret|api[_-]?key|apikey|token|"
    r"access[_-]?token|refresh[_-]?token|worker[_-]?token|vault[_-]?key|"
    r"bot[_-]?token|client[_-]?secret|webhook[_-]?secret|db[_-]?pass|db[_-]?password)\b"
    r"(\s*[:=]\s*)([\"']?)([^\s\"'&,;]+)"
)
_NATURAL_SECRET_RE = re.compile(
    r"(?i)\b((?:my|the|our)?\s*(?:password|passwd|pwd|passcode|api\s*key|"
    r"access\s*token|secret)\s+(?:is|was)\s+)([^\s,.;]+)"
)
_ARABIC_NATURAL_SECRET_RE = re.compile(
    r"((?:كلمة\s*(?:السر|المرور)|باسورد)\s*(?:هي|هو|=|:)\s*)([^\s،,.;]+)"
)
_TOKEN_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.I),
    re.compile(r"(?<!\d)\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bsk-(?:or-v1-|ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bshp(?:at|ss|ca|pa)_[A-Fa-f0-9]{20,}\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b", re.I),
)


def _runtime_secret_values(extra_secrets=None) -> list[str]:
    """Return known secret env values and explicit extras, longest first.

    Reads os.environ at call time (never cached) so tests and rotated secrets
    take effect immediately. Values shorter than 12 chars are ignored.
    """
    values: list[str] = []
    for name, value in os.environ.items():
        if not isinstance(value, str) or len(value) < _RUNTIME_SECRET_MIN_LEN:
            continue
        if value == _REDACTED:
            continue
        if _SECRET_ENV_NAME_RE.search(name or ""):
            values.append(value)
    if extra_secrets is not None:
        items = [extra_secrets] if isinstance(extra_secrets, str) else list(extra_secrets)
        for item in items:
            if isinstance(item, str) and len(item) >= _RUNTIME_SECRET_MIN_LEN and item != _REDACTED:
                values.append(item)
    # Longest first prevents a shorter secret from partially masking a longer one.
    return sorted(set(values), key=len, reverse=True)


def redact_secrets(text: str, extra_secrets=None) -> str:
    """Redact credentials from text while keeping surrounding prose readable."""
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    out = text
    for value in _runtime_secret_values(extra_secrets):
        if value and value in out:
            out = out.replace(value, _REDACTED)

    out = _PEM_BLOCK_RE.sub(_REDACTED, out)
    out = _PEM_BEGIN_RE.sub(_REDACTED, out)
    out = _URL_CREDENTIAL_RE.sub(lambda m: m.group(1) + _REDACTED + m.group(3), out)
    out = _HEADER_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + _REDACTED, out)
    out = _JSON_SECRET_RE.sub(lambda m: m.group(1) + _REDACTED + m.group(3), out)
    out = _KV_SECRET_RE.sub(
        lambda m: m.group(1) + m.group(2) + m.group(3) + _REDACTED,
        out,
    )
    out = _NATURAL_SECRET_RE.sub(lambda m: m.group(1) + _REDACTED, out)
    out = _ARABIC_NATURAL_SECRET_RE.sub(lambda m: m.group(1) + _REDACTED, out)
    for pattern in _TOKEN_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def contains_secret(text: str, extra_secrets=None) -> bool:
    """Return True if redaction would change text (secret-like content present)."""
    if not isinstance(text, str) or not text:
        return False
    return redact_secrets(text, extra_secrets) != text

_ARABIC_DIACRITICS_RE = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
_TATWEEL_RE = re.compile(r"\u0640")
_ARABIC_FOLD_TABLE = str.maketrans({
    "\u0623": "\u0627",  # alef with hamza above -> alef
    "\u0625": "\u0627",  # alef with hamza below -> alef
    "\u0622": "\u0627",  # alef with madda -> alef
    "\u0629": "\u0647",  # teh marbuta -> heh
    "\u0649": "\u064A",  # alef maksura -> yeh
})
_BOT_MENTION_RE = re.compile(r"^(/[A-Za-z0-9_]+)@[A-Za-z0-9_]+(?=\s|$)")
_SPLIT_ALIASES_RE = re.compile(r"[,\n\r،;]+")
_WHITESPACE_RE = re.compile(r"\s+")
_NON_WORD_RE = re.compile(r"[^\w\s]+|_+", re.UNICODE)


def strip_bot_mention(text: str | None) -> str:
    """Strip invisible chars and a leading ``/command@botname`` mention."""
    value = strip_invisible(text or "").strip()
    return _BOT_MENTION_RE.sub(r"\1", value)


def fold_arabic(text: str | None) -> str:
    """Fold Arabic hamza/alef forms, teh marbuta, alef maksura and remove diacritics/tatweel."""
    value = strip_invisible(text or "")
    value = _ARABIC_DIACRITICS_RE.sub("", value)
    value = _TATWEEL_RE.sub("", value)
    return value.translate(_ARABIC_FOLD_TABLE)


def normalize_alias_text(value: str | None) -> str:
    """Case/punctuation/space/Arabic-folded key used for alias matching."""
    folded = fold_arabic(value).lower()
    folded = _NON_WORD_RE.sub(" ", folded)
    return _WHITESPACE_RE.sub(" ", folded).strip()


def clean_aliases(raw_list, max_count: int = 20, max_len: int = 60) -> list[str]:
    """Clean, de-duplicate and cap site aliases while preserving first display form.

    Accepts an iterable of strings or one comma/newline-separated string. Invisible
    characters are stripped, whitespace is collapsed, overlong entries are dropped,
    and duplicates are detected with normalize_alias_text().
    """
    if raw_list is None:
        return []
    if isinstance(raw_list, str):
        items = _SPLIT_ALIASES_RE.split(raw_list)
    else:
        try:
            items = list(raw_list)
        except TypeError:
            return []
    if max_count <= 0:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        value = strip_invisible(str(item or "")).strip().strip("\"'")
        value = _WHITESPACE_RE.sub(" ", value)
        if not value or len(value) > max_len:
            continue
        key = normalize_alias_text(value)
        if not key or key in seen:
            continue
        seen.add(key)
        cleaned.append(value)
        if len(cleaned) >= max_count:
            break
    return cleaned


def redact_json(value):
    """Recursively redact secret strings in JSON-like dicts/lists; leave ints/bools/nulls intact."""
    if isinstance(value, dict):
        return {redact_secrets(str(k)): redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_json(item) for item in value)
    if isinstance(value, str):
        return redact_secrets(value)
    return value


__all__ = [
    "INVISIBLE_RE",
    "clean_aliases",
    "contains_secret",
    "fold_arabic",
    "normalize_alias_text",
    "normalize_domain",
    "redact_json",
    "redact_secrets",
    "strip_bot_mention",
    "strip_invisible",
]
