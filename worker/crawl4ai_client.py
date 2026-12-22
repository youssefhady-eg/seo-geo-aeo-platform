"""Small Crawl4AI client used for JavaScript-rendered fallback reads.

SEO/AEO checks deliberately keep the raw-HTML view (that is what non-JS AI crawlers
see), while site sync, pricing extraction and report evidence can also use the
browser-rendered DOM from the existing Crawl4AI service.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from adapters.shared.extractor_client import _resolve_public
from worker.urls import same_site_host

log = logging.getLogger("crawl4ai_client")

MAX_CRAWL4AI_RESPONSE_BYTES = 12 * 1024 * 1024
MAX_RENDERED_HTML_BYTES = 5 * 1024 * 1024
MAX_RENDERED_TEXT_CHARS = 200_000
_RETRYABLE_HTTP_STATUSES = {502, 503, 504}
_CHALLENGE_TITLE_RE = re.compile(
    r"just a moment|attention required|verify you are (?:a )?human|"
    r"checking your browser|access denied|ddos-guard|human verification|"
    r"please wait while|security check|captcha",
    re.I,
)
_CHALLENGE_HEADERS = frozenset({
    "cf-mitigated",
    "x-datadome",
    "x-datadome-cid",
    "x-perimeterx",
    "x-px-block",
    "x-sucuri-block",
    "x-iinfo",
    "x-amzn-waf-action",
})
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def html_to_text(html: str | None) -> str:
    """Extract visible-ish text from rendered HTML without executing more JS."""
    raw = str(html or "")
    if not raw:
        return ""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "template"]):
            tag.decompose()
        return " ".join(soup.get_text(" ", strip=True).split())
    except Exception:
        cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.I | re.S)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        return " ".join(cleaned.split())


def _is_challenge_page(headers: dict[str, Any], html: str) -> bool:
    for key in headers:
        if str(key or "").strip().lower() in _CHALLENGE_HEADERS:
            return True
    m = _TITLE_TAG_RE.search(html[:20_000])
    if m and _CHALLENGE_TITLE_RE.search(m.group(1) or ""):
        return True
    return False


def _cap_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def render_url(
    url: str,
    *,
    timeout: float = 15.0,
    wait_ms: int = 2500,
    viewport_width: int = 1440,
    viewport_height: int = 900,
    screenshot: bool = False,
    allowed_host: str | None = None,
    max_attempts: int = 1,
) -> dict[str, Any] | None:
    """Return the Crawl4AI-rendered HTML for one public URL, or None on any failure/block.

    Never raises: callers keep their raw-HTML fallback and record unverified data
    rather than failing the whole audit when the rendering service is down.
    """
    target = str(url or "").strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        _resolve_public(target)
    except ValueError:
        log.warning("Crawl4AI blocked non-public target URL")
        return None
    scope_host = str(allowed_host or parsed.hostname).strip().lower()
    if allowed_host and not same_site_host(target, allowed_host):
        log.warning("Crawl4AI blocked out-of-scope target URL")
        return None

    c4_url = os.environ.get("CRAWL4AI_URL", "http://crawl4ai:11235").rstrip("/")
    c4_tok = os.environ.get("CRAWL4AI_API_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {c4_tok}"} if c4_tok else {}

    # Never exceed caller's timeout (above a 3s floor); always reserve headroom below httpx timeout.
    eff_timeout = max(3.0, float(timeout))
    delay_s = min(max(0.0, float(wait_ms) / 1000.0), max(0.0, eff_timeout - 3.0))
    headroom = min(5.0, max(1.5, eff_timeout * 0.25))
    page_timeout_ms = max(1000, min(25000, int((eff_timeout - delay_s - headroom) * 1000)))
    client_timeout = httpx.Timeout(eff_timeout, connect=min(5.0, eff_timeout))

    payload = {
        "urls": [target],
        "browser_config": {
            "type": "BrowserConfig",
            "params": {
                "headless": True,
                "viewport_width": int(viewport_width),
                "viewport_height": int(viewport_height),
                "user_agent": _DESKTOP_UA,
            },
        },
        "crawler_config": {
            "type": "CrawlerRunConfig",
            "params": {
                "screenshot": bool(screenshot),
                "cache_mode": "bypass",
                "wait_until": "domcontentloaded",
                "delay_before_return_html": delay_s,
                "page_timeout": page_timeout_ms,
            },
        },
    }

    attempts = max(1, int(max_attempts))
    deadline = time.monotonic() + eff_timeout
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if attempt > 0 and remaining < 1.0:
            return None
        attempt_timeout = min(eff_timeout, max(1.0, remaining))
        attempt_client_timeout = httpx.Timeout(attempt_timeout, connect=min(5.0, attempt_timeout))
        try:
            with httpx.Client(timeout=attempt_client_timeout, headers=headers) as client:
                with client.stream("POST", f"{c4_url}/crawl", json=payload) as resp:
                    if resp.status_code in _RETRYABLE_HTTP_STATUSES:
                        log.warning("Crawl4AI HTTP %d (attempt %d/%d)", resp.status_code, attempt + 1, attempts)
                        if attempt + 1 < attempts and (deadline - time.monotonic()) > 2.0:
                            time.sleep(0.5)
                            continue
                        return None
                    if resp.status_code >= 400:
                        log.warning("Crawl4AI non-retryable HTTP %d", resp.status_code)
                        return None
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_CRAWL4AI_RESPONSE_BYTES:
                            log.warning("Crawl4AI response exceeded %d bytes", MAX_CRAWL4AI_RESPONSE_BYTES)
                            return None
            import json as _json

            data = _json.loads(bytes(buf).decode("utf-8", errors="replace"))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            log.warning("Crawl4AI connect failure: %s", type(exc).__name__)
            return None
        except httpx.TimeoutException as exc:
            log.warning("Crawl4AI timeout (attempt %d/%d): %s", attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts and (deadline - time.monotonic()) > 2.0:
                time.sleep(0.5)
                continue
            return None
        except Exception as exc:
            log.warning("Crawl4AI render failed: %s", type(exc).__name__)
            return None

        results = data.get("results") if isinstance(data, dict) else None
        result = results[0] if isinstance(results, list) and results else None
        if not isinstance(result, dict):
            return None
        if result.get("success") is False:
            return None

        raw_status = (
            result.get("redirected_status_code")
            if result.get("redirected_status_code") is not None
            else result.get("status_code")
        )
        status_code: int | None = None
        if raw_status is not None:
            try:
                status_code = int(raw_status)
            except (TypeError, ValueError):
                return None
            if not (200 <= status_code < 300):
                log.warning("Crawl4AI rejected upstream HTTP %d", status_code)
                return None

        final_url = str(result.get("redirected_url") or result.get("url") or target)
        try:
            _resolve_public(final_url)
        except ValueError:
            log.warning("Crawl4AI blocked non-public final_url")
            return None
        if not same_site_host(final_url, scope_host):
            log.warning("Crawl4AI blocked cross-host final_url")
            return None

        html = _cap_utf8(str(result.get("html") or ""), MAX_RENDERED_HTML_BYTES)
        if not html.strip():
            return None
        raw_headers = result.get("response_headers") or result.get("headers")
        resp_headers = raw_headers if isinstance(raw_headers, dict) else {}
        if _is_challenge_page(resp_headers, html):
            log.warning("Crawl4AI rejected challenge/interstitial page")
            return None

        return {
            "url": target,
            "final_url": final_url,
            "status_code": status_code,
            "success": True,
            "html": html,
            "text": html_to_text(html)[:MAX_RENDERED_TEXT_CHARS],
        }
    return None


__all__ = [
    "MAX_CRAWL4AI_RESPONSE_BYTES",
    "MAX_RENDERED_HTML_BYTES",
    "MAX_RENDERED_TEXT_CHARS",
    "html_to_text",
    "render_url",
]
