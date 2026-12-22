"""Pure-Python URL normalization, registrable apex extraction, and HTML link parsing."""
from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from worker.provenance import sanitize_target_key
from worker.urls import normalize_domain, strip_invisible

# Bundled multi-label public suffix table (zero network calls, deterministic).
MULTI_LABEL_SUFFIXES: frozenset[str] = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk",
    "com.eg", "net.eg", "org.eg", "edu.eg", "gov.eg",
    "com.sa", "net.sa", "org.sa", "edu.sa", "gov.sa",
    "com.ae", "net.ae", "org.ae", "ac.ae", "gov.ae", "co.ae",
    "com.au", "net.au", "org.au",
    "co.jp", "ne.jp", "or.jp",
    "com.br", "net.br",
    "com.tr",
    "co.in", "net.in", "org.in",
    "co.nz", "co.za", "com.mx", "com.ar", "com.sg", "com.hk", "com.my", "com.pk", "com.ng", "co.ke",
})

_TRACKING_PARAM_EXACT = frozenset({"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "ref"})
_CCTLD_COUNTRY = frozenset({
    "eg": "EG", "sa": "SA", "ae": "AE", "uk": "GB", "us": "US", "de": "DE", "fr": "FR",
    "es": "ES", "it": "IT", "nl": "NL", "tr": "TR", "in": "IN", "pk": "PK", "jp": "JP",
    "au": "AU", "nz": "NZ", "br": "BR", "mx": "MX", "ar": "AR", "za": "ZA", "ng": "NG",
    "ke": "KE", "sg": "SG", "hk": "HK", "my": "MY", "kw": "KW", "qa": "QA", "bh": "BH",
    "om": "OM", "jo": "JO", "lb": "LB", "ma": "MA", "tn": "TN", "dz": "DZ", "ca": "CA",
})
_LANG_TAG_RE = re.compile(r"^\s*([a-zA-Z]{2,3})(?:[-_]([a-zA-Z]{2}))?")


def extract_apex_domain(host_or_url: str) -> str:
    """Returns the registrable apex domain using the bundled multi-label ccTLD table."""
    host = normalize_domain(str(host_or_url or ""), strip_www=True)
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    tail2 = f"{parts[-2]}.{parts[-1]}"
    if tail2 in MULTI_LABEL_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return tail2


def normalize_backlink_url(url: str) -> str:
    """Lowercases scheme/host/path, strips fragments and tracking params, sanitizes up to 1024 chars."""
    raw = strip_invisible(url).strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parsed.port
    except ValueError:
        return ""
    netloc = host
    if port and not ((parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"
    path = (parsed.path or "/").lower()
    if path != "/":
        path = path.rstrip("/") or "/"
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAM_EXACT)
    ]
    cleaned = urlunparse(("https", netloc, path, "", urlencode(filtered_qs), ""))
    return sanitize_target_key(cleaned, max_len=1024)


def compute_url_hash(norm_url: str) -> str:
    return hashlib.sha256(str(norm_url).encode("utf-8")).hexdigest()


def compute_edge_key(target_site_id: str, source_url: str, target_url: str) -> str:
    ns = normalize_backlink_url(source_url) or str(source_url).strip()
    nt = normalize_backlink_url(target_url) or str(target_url).strip()
    payload = f"{str(target_site_id).strip().lower()}|{ns}|{nt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _extract_lang_country(
    html_lang: str | None, content_language: str | None, source_apex: str
) -> tuple[str | None, str | None]:
    lang: str | None = None
    country: str | None = None
    for raw in (html_lang, (content_language or "").split(",", 1)[0]):
        if not raw:
            continue
        m = _LANG_TAG_RE.match(str(raw))
        if m:
            if lang is None:
                lang = m.group(1).lower()[:16]
            if country is None and m.group(2):
                country = m.group(2).upper()[:8]
            break
    if country is None and source_apex and "." in source_apex:
        tld = source_apex.rsplit(".", 1)[-1].lower()
        country = _CCTLD_COUNTRY.get(tld)
    return lang, country


def parse_links(
    html: str,
    source_url: str,
    target_apex: str,
    *,
    content_language: str | None = None,
) -> list[dict[str, Any]]:
    """Extracts external ``<a href>`` backlink candidates targeting ``target_apex``."""
    raw_html = str(html or "")
    norm_source = normalize_backlink_url(source_url)
    wanted_apex = extract_apex_domain(target_apex)
    source_apex = extract_apex_domain(norm_source)
    source_host = normalize_domain(norm_source, strip_www=False)
    if not raw_html or not norm_source or not wanted_apex or not source_apex:
        return []
    # Internal same-apex links are never backlinks.
    if source_apex == wanted_apex:
        return []

    soup = BeautifulSoup(raw_html, "html.parser")
    html_tag = soup.find("html")
    html_lang = str(html_tag.get("lang") or "") if html_tag else ""
    src_lang, src_country = _extract_lang_country(html_lang, content_language, source_apex)

    out: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        abs_url = urljoin(source_url, href)
        norm_target = normalize_backlink_url(abs_url)
        if not norm_target:
            continue
        t_apex = extract_apex_domain(norm_target)
        if t_apex != wanted_apex:
            continue
        if norm_target in seen_targets:
            continue
        seen_targets.add(norm_target)

        anchor = " ".join(a.get_text(" ", strip=True).split())
        if not anchor:
            img = a.find("img", alt=True)
            if img:
                anchor = " ".join(str(img.get("alt") or "").split())
        anchor = strip_invisible(anchor)[:300]

        rel_raw = a.get("rel")
        if isinstance(rel_raw, list):
            rel_tokens = {str(t).strip().lower() for t in rel_raw}
        else:
            rel_tokens = {t.strip().lower() for t in str(rel_raw or "").split()}
        rel_nofollow = "nofollow" in rel_tokens
        rel_sponsored = "sponsored" in rel_tokens
        rel_ugc = "ugc" in rel_tokens
        if rel_sponsored:
            link_type = "sponsored"
        elif rel_ugc:
            link_type = "ugc"
        elif rel_nofollow:
            link_type = "nofollow"
        else:
            link_type = "dofollow"

        out.append({
            "source_url": norm_source,
            "source_host": source_host[:255],
            "source_apex_domain": source_apex[:255],
            "target_url": norm_target,
            "target_host": normalize_domain(norm_target, strip_www=False)[:255],
            "anchor_text": anchor,
            "rel_nofollow": rel_nofollow,
            "rel_sponsored": rel_sponsored,
            "rel_ugc": rel_ugc,
            "link_type": link_type,
            "source_language": src_lang,
            "source_country": src_country,
        })
    return out


__all__ = [
    "MULTI_LABEL_SUFFIXES",
    "compute_edge_key",
    "compute_url_hash",
    "extract_apex_domain",
    "normalize_backlink_url",
    "parse_links",
]
