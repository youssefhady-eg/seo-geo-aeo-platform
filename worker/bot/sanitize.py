"""Text/domain normalization helpers for the Telegram bot (pure, no I/O)."""
from __future__ import annotations

import re

from worker.urls import INVISIBLE_CHARS_RE, normalize_domain, strip_invisible

INVISIBLE_RE = INVISIBLE_CHARS_RE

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


__all__ = [
    "INVISIBLE_RE",
    "clean_aliases",
    "fold_arabic",
    "normalize_alias_text",
    "normalize_domain",
    "strip_bot_mention",
    "strip_invisible",
]
