"""Telegram-safe HTML formatting helpers (pure, no I/O)."""
from __future__ import annotations

import html
import re

from worker.bot.sanitize import strip_invisible

LRI = "\u2066"
PDI = "\u2069"

_LABEL_ONLY_RE = re.compile(r"^\s*(?:الرابط|Link|URL)\s*[:：]\s*$", re.I)
_LABEL_SUFFIX_RE = re.compile(r"(?:الرابط|Link|URL)\s*[:：]\s*$", re.I)
_TAG_TOKEN_RE = re.compile(
    r"\u2066[^\u2069]*\u2069"
    r"|<code\b[^>]*>.*?</code>"
    r"|<[^>]+>"
    r"|\n"
    r"|[^<\u2066\u2069\n]+"
    r"|.",
    re.S | re.I,
)
_TAG_NAME_RE = re.compile(r"<\s*(/)?\s*([A-Za-z][A-Za-z0-9]*)\b[^>]*?(/)?\s*>$", re.S)
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


def escape_html(value) -> str:
    """Escape text for Telegram HTML parse mode (preserves numeric zero)."""
    return html.escape("" if value is None else str(value), quote=True)


esc_html = escape_html


def code_chip(value) -> str:
    """LTR-isolated <code> chip guaranteed free of invisible/BiDi chars inside."""
    clean = strip_invisible("" if value is None else str(value)).replace("\n", " ").strip()
    return f"{LRI}<code>{escape_html(clean)}</code>{PDI}"


def _remove_unmatched_open_parens(line: str) -> str:
    stack: list[int] = []
    for idx, ch in enumerate(line):
        if ch == "(":
            stack.append(idx)
        elif ch == ")" and stack:
            stack.pop()
    if not stack:
        return line
    chars = list(line)
    for idx in sorted(stack, reverse=True):
        del chars[idx]
    out = "".join(chars)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([،,;:])", r"\1", out)
    out = re.sub(r"([،,;])\s*([،,;])", r"\1", out)
    return out.strip()


def _is_label_only(line: str) -> bool:
    return bool(_LABEL_ONLY_RE.match(strip_invisible(line)))


def _ends_with_label(line: str) -> bool:
    return bool(_LABEL_SUFFIX_RE.search(strip_invisible(line)))


def normalize_url_lines(text: str | None) -> str:
    """Fix dangling unmatched '(' and deduplicate repeated 'الرابط:' label lines."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    fixed = [_remove_unmatched_open_parens(line) for line in lines]
    kept: list[str] = []
    for line in fixed:
        label_only = _is_label_only(line)
        if label_only:
            prev = None
            for prev_line in reversed(kept):
                if strip_invisible(prev_line).strip():
                    prev = prev_line
                    break
            if prev is not None and (_is_label_only(prev) or _ends_with_label(prev)):
                continue
        kept.append(line)
    return "\n".join(kept)


def _tag_info(token: str):
    if not token.startswith("<") or not token.endswith(">"):
        return None
    m = _TAG_NAME_RE.match(token)
    if not m:
        return None
    closing = bool(m.group(1))
    name = m.group(2).lower()
    self_closing = bool(m.group(3)) or name in _VOID_TAGS
    return closing, name, self_closing


def _closing_overhead(open_tags: list[tuple[str, str]]) -> int:
    return sum(len(f"</{name}>") for name, _ in open_tags)


def _head(open_tags: list[tuple[str, str]]) -> str:
    return "".join(tok for _, tok in open_tags)


def _flush_chunk(chunks: list[str], chunk: str, open_tags: list[tuple[str, str]]) -> str:
    tail = "".join(f"</{name}>" for name, _ in reversed(open_tags))
    chunks.append(chunk + tail)
    return _head(open_tags)


def chunk_html(text: str | None, max_len: int = 3900) -> list[str]:
    """Split Telegram HTML into <=max_len chunks with balanced tags and isolates.

    Never splits a <code>...</code> element or an LRI...PDI isolate block. Open
    formatting tags (e.g. <b>) are closed at the end of a chunk and reopened at
    the start of the next one.
    """
    raw = str(text or "")
    if not raw:
        return []
    if max_len <= 0:
        raise ValueError("max_len must be positive")
    tokens = _TAG_TOKEN_RE.findall(raw)
    chunks: list[str] = []
    chunk = ""
    open_tags: list[tuple[str, str]] = []

    def current_head() -> str:
        return _head(open_tags)

    def start_next() -> None:
        nonlocal chunk
        chunk = current_head()

    def flush() -> None:
        nonlocal chunk
        if not chunk:
            return
        chunk = _flush_chunk(chunks, chunk, open_tags)

    def add_piece(piece: str) -> None:
        nonlocal chunk
        if not piece:
            return
        while piece:
            overhead = _closing_overhead(open_tags)
            avail = max_len - len(chunk) - overhead
            if avail <= 0:
                if chunk and chunk != current_head():
                    flush()
                    continue
                # Reopened head alone leaves no room: keep progress without looping.
                if not chunk:
                    chunk = piece[0]
                    piece = piece[1:]
                    continue
                # Head itself is too large for max_len; append one char and move on.
                chunk += piece[0]
                piece = piece[1:]
                flush()
                start_next()
                continue
            if len(piece) <= avail:
                chunk += piece
                return
            cut = avail
            space = piece.rfind(" ", 0, cut + 1)
            if space > 0:
                cut = space + 1
            chunk += piece[:cut]
            piece = piece[cut:]
            if piece:
                flush()
                start_next()

    for token in tokens:
        if token in (LRI, PDI) or token.startswith(LRI) or token.startswith("<code"):
            # Atomic isolate block or code element: never split.
            overhead = _closing_overhead(open_tags)
            if chunk and chunk != current_head() and len(chunk) + len(token) + overhead > max_len:
                flush()
            if chunk == current_head() and len(chunk) + len(token) + overhead > max_len and chunk:
                # If even a fresh chunk cannot fit, emit the atomic token alone to avoid splitting it.
                chunks.append(chunk + "".join(f"</{n}>" for n, _ in reversed(open_tags)))
                chunk = current_head()
            chunk += token
            continue

        info = _tag_info(token)
        if info is not None:
            closing, name, self_closing = info
            if closing:
                # Pop matching open tag if present, then append the closing tag.
                idx = None
                for pos in range(len(open_tags) - 1, -1, -1):
                    if open_tags[pos][0] == name:
                        idx = pos
                        break
                new_open = open_tags[:idx] if idx is not None else list(open_tags)
                overhead_after = _closing_overhead(new_open)
                if chunk and chunk != current_head() and len(chunk) + len(token) + overhead_after > max_len:
                    flush()
                chunk += token
                open_tags = new_open
            elif self_closing:
                overhead = _closing_overhead(open_tags)
                if chunk and chunk != current_head() and len(chunk) + len(token) + overhead > max_len:
                    flush()
                chunk += token
            else:
                overhead_after = _closing_overhead(open_tags) + len(f"</{name}>")
                if chunk and chunk != current_head() and len(chunk) + len(token) + overhead_after > max_len:
                    flush()
                chunk += token
                open_tags.append((name, token))
            continue

        if token == "\n":
            add_piece("\n")
        else:
            add_piece(token)

    if chunk:
        tail = "".join(f"</{name}>" for name, _ in reversed(open_tags))
        chunks.append(chunk + tail)
    return chunks


def format_usage(sig: str, desc: str, example: str) -> str:
    """Uniform neutral Usage/Example HTML block."""
    sig_clean = strip_invisible(str(sig or "")).strip()
    desc_clean = strip_invisible(str(desc or "")).strip()
    example_clean = strip_invisible(str(example or "")).strip()
    return (
        f"<b>Usage:</b> <code>{escape_html(sig_clean)}</code>\n"
        f"{escape_html(desc_clean)}\n"
        f"<b>Example:</b> <code>{escape_html(example_clean)}</code>"
    )


__all__ = [
    "LRI",
    "PDI",
    "chunk_html",
    "code_chip",
    "esc_html",
    "escape_html",
    "format_usage",
    "normalize_url_lines",
]
