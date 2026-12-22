"""Shared URL canonicalization helpers (multi-tenant; no site/brand/country rules)."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse, urlunparse

# Bidirectional / zero-width / format characters stripped from inbound text/domains.
INVISIBLE_CHARS_RE = re.compile(r"[\u00AD\u061C\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]")


def strip_invisible(value: str | None) -> str:
    """Removes Unicode format/BiDi/zero-width characters (copy-paste pollution)."""
    return INVISIBLE_CHARS_RE.sub("", str(value or ""))


def normalize_domain(value: str, strip_www: bool = True) -> str:
    """Returns the bare lowercase host (scheme, path, query, fragment and trailing dot stripped)."""
    raw = strip_invisible(value).strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "//" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().strip(".")
    while host.endswith("."):
        host = host[:-1]
    if strip_www and host.startswith("www."):
        host = host[4:]
    return host


def apex_domain(value: str) -> str:
    """Host without a leading `www.` (anything else, e.g. subdomains, is preserved)."""
    return normalize_domain(value, strip_www=True)


def same_site_host(candidate_url: str, canonical_host: str) -> bool:
    """True only when the candidate belongs to canonical_host or its apex/www equivalent.

    Relative paths (``/pricing``) are accepted when a canonical host is known. Any other
    subdomain or external host is rejected.
    """
    raw = (candidate_url or "").strip()
    canon = normalize_domain(canonical_host, strip_www=False)
    if not raw or not canon:
        return False
    if raw.startswith("/") and not raw.startswith("//"):
        return True
    host = normalize_domain(raw, strip_www=False)
    if not host:
        return False
    if host == canon:
        return True
    return apex_domain(host) == apex_domain(canon)


def canonical_url(
    url: str,
    canonical_host: str | None = None,
    trailing_slash: str = "strip",
) -> str:
    """Canonicalizes a URL: https scheme, lowercase host, no default port, no fragment.

    - ``canonical_host`` (when given) is forced as the host (keeps ``www.`` if that is canonical).
    - Relative paths are resolved against ``canonical_host``.
    - ``trailing_slash``: "strip" (default; root keeps ``/``), "ensure", or "keep".
    """
    raw = strip_invisible(url).strip()
    if not raw:
        return ""
    canon = normalize_domain(canonical_host, strip_www=False) if canonical_host else ""

    if raw.startswith("//"):
        # Protocol-relative URL keeps its own host (never silently joins to the canonical host).
        raw = "https:" + raw
    if "://" not in raw:
        if raw.startswith("/"):
            if not canon:
                return raw
            parsed = urlparse(f"https://{canon}{raw}")
        else:
            # Bare host or host/path (e.g. "example.com" or "example.com/pricing").
            parsed = urlparse("https://" + raw)
    else:
        parsed = urlparse(raw)

    host = canon or (parsed.hostname or "").lower().strip(".")
    if not host:
        return raw
    if canon and not same_site_host(f"https://{parsed.hostname or ''}", canon):
        # Explicit canonical host wins, but do not rewrite an unrelated external host.
        if parsed.hostname and apex_domain(parsed.hostname) != apex_domain(canon):
            host = (parsed.hostname or "").lower().strip(".")

    path = parsed.path or "/"
    if trailing_slash == "strip":
        path = path.rstrip("/") or "/"
    elif trailing_slash == "ensure":
        path = path.rstrip("/") + "/" if path != "/" else "/"

    netloc = host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and not ((parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"

    return urlunparse(("https", netloc, path, "", parsed.query, ""))


def join_url(base_url: str, href: str) -> str:
    """Resolves a possibly-relative href against a base URL."""
    return urljoin(base_url, (href or "").strip())
