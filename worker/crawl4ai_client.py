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
MAX_JS_CODE_BYTES = 1 * 1024 * 1024
MAX_JS_RESULT_BYTES = 512 * 1024
_SCROLL_LAZY_JS = (
    "(async () => {"
    " const steps = 4;"
    " const maxH = () => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0);"
    " for (let i = 1; i <= steps; i++) {"
    "   const y = Math.floor(maxH() * (i / steps));"
    "   window.scrollTo(0, y);"
    "   await new Promise(r => setTimeout(r, 400));"
    " }"
    " window.scrollTo(0, 0);"
    " return {scrolled: true, steps: steps};"
    "})();"
)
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


def is_challenge_page(headers: dict[str, Any], html: str) -> bool:
    """Public wrapper detecting WAF/CAPTCHA challenge interstitials (never bypassed)."""
    return _is_challenge_page(headers, html)


def _cap_utf8(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def render_url_with_status(
    url: str,
    *,
    timeout: float = 15.0,
    wait_ms: int = 2500,
    viewport_width: int = 1440,
    viewport_height: int = 900,
    screenshot: bool = False,
    allowed_host: str | None = None,
    max_attempts: int = 1,
    scroll_lazy: bool = False,
    js_code: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return ``(rendered_dict_or_none, status_meta)`` for one public URL.

    ``status_meta`` carries ``{status, http_status, error_code, latency_ms}`` where
    ``status`` is one of ``ok``, ``captcha``, ``blocked``, ``rate_limited``,
    ``timeout``, ``error``, or ``unverified``. Never raises.
    """
    t0 = time.monotonic()

    def _meta(status: str, http_status: int | None = None, error_code: str | None = None) -> dict[str, Any]:
        return {
            "status": status,
            "http_status": http_status,
            "error_code": error_code,
            "latency_ms": max(0, int((time.monotonic() - t0) * 1000)),
        }

    target = str(url or "").strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None, _meta("blocked", error_code="invalid_url")
    try:
        _resolve_public(target)
    except ValueError:
        log.warning("Crawl4AI blocked non-public target URL")
        return None, _meta("blocked", error_code="ssrf_blocked")
    scope_host = str(allowed_host or parsed.hostname).strip().lower()
    if allowed_host and not same_site_host(target, allowed_host):
        log.warning("Crawl4AI blocked out-of-scope target URL")
        return None, _meta("blocked", error_code="out_of_scope")

    c4_url = os.environ.get("CRAWL4AI_URL", "http://crawl4ai:11235").rstrip("/")
    c4_tok = os.environ.get("CRAWL4AI_API_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {c4_tok}"} if c4_tok else {}

    # Never exceed caller's timeout (above a 3s floor); always reserve headroom below httpx timeout.
    eff_timeout = max(3.0, float(timeout))
    delay_s = min(max(0.0, float(wait_ms) / 1000.0), max(0.0, eff_timeout - 3.0))
    headroom = min(5.0, max(1.5, eff_timeout * 0.25))
    page_timeout_ms = max(1000, min(25000, int((eff_timeout - delay_s - headroom) * 1000)))

    crawler_params: dict[str, Any] = {
        "screenshot": bool(screenshot),
        "cache_mode": "bypass",
        "wait_until": "domcontentloaded",
        "delay_before_return_html": delay_s,
        "page_timeout": page_timeout_ms,
    }
    js_list: list[str] = []
    if scroll_lazy:
        js_list.append(_SCROLL_LAZY_JS)
    if js_code:
        js_str = str(js_code)
        if len(js_str.encode("utf-8", errors="ignore")) > MAX_JS_CODE_BYTES:
            return None, _meta("error", error_code="js_code_too_large")
        js_list.append(js_str)
    if len(js_list) == 1:
        crawler_params["js_code"] = js_list[0]
    elif len(js_list) > 1:
        crawler_params["js_code"] = js_list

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
            "params": crawler_params,
        },
    }

    attempts = max(1, int(max_attempts))
    deadline = time.monotonic() + eff_timeout
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if attempt > 0 and remaining < 1.0:
            return None, _meta("timeout", error_code="budget_exhausted")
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
                        return None, _meta("error", http_status=resp.status_code, error_code=f"http_{resp.status_code}")
                    if resp.status_code == 429:
                        log.warning("Crawl4AI HTTP 429")
                        return None, _meta("rate_limited", http_status=429, error_code="http_429")
                    if resp.status_code in (401, 403, 451):
                        log.warning("Crawl4AI blocked HTTP %d", resp.status_code)
                        return None, _meta("blocked", http_status=resp.status_code, error_code=f"http_{resp.status_code}")
                    if resp.status_code >= 400:
                        log.warning("Crawl4AI non-retryable HTTP %d", resp.status_code)
                        return None, _meta("error", http_status=resp.status_code, error_code=f"http_{resp.status_code}")
                    buf = bytearray()
                    for chunk in resp.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_CRAWL4AI_RESPONSE_BYTES:
                            log.warning("Crawl4AI response exceeded %d bytes", MAX_CRAWL4AI_RESPONSE_BYTES)
                            return None, _meta("error", error_code="byte_cap_exceeded")
            import json as _json

            data = _json.loads(bytes(buf).decode("utf-8", errors="replace"))
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            log.warning("Crawl4AI connect failure: %s", type(exc).__name__)
            return None, _meta("unverified", error_code=type(exc).__name__)
        except httpx.TimeoutException as exc:
            log.warning("Crawl4AI timeout (attempt %d/%d): %s", attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts and (deadline - time.monotonic()) > 2.0:
                time.sleep(0.5)
                continue
            return None, _meta("timeout", error_code=type(exc).__name__)
        except Exception as exc:
            log.warning("Crawl4AI render failed: %s", type(exc).__name__)
            return None, _meta("error", error_code=type(exc).__name__)

        results = data.get("results") if isinstance(data, dict) else None
        result = results[0] if isinstance(results, list) and results else None
        if not isinstance(result, dict):
            return None, _meta("unverified", error_code="empty_result")
        if result.get("success") is False:
            return None, _meta("error", error_code="render_unsuccessful")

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
                return None, _meta("unverified", error_code="invalid_status")
            if status_code == 429:
                log.warning("Crawl4AI rejected upstream HTTP 429")
                return None, _meta("rate_limited", http_status=429, error_code="upstream_429")
            if status_code in (401, 403, 451):
                log.warning("Crawl4AI rejected upstream HTTP %d", status_code)
                return None, _meta("blocked", http_status=status_code, error_code=f"upstream_{status_code}")
            if not (200 <= status_code < 300):
                log.warning("Crawl4AI rejected upstream HTTP %d", status_code)
                return None, _meta("error", http_status=status_code, error_code=f"upstream_{status_code}")

        final_url = str(result.get("redirected_url") or result.get("url") or target)
        try:
            _resolve_public(final_url)
        except ValueError:
            log.warning("Crawl4AI blocked non-public final_url")
            return None, _meta("blocked", http_status=status_code, error_code="ssrf_redirect")
        if not same_site_host(final_url, scope_host):
            log.warning("Crawl4AI blocked cross-host final_url")
            return None, _meta("blocked", http_status=status_code, error_code="cross_host_redirect")

        html = _cap_utf8(str(result.get("html") or ""), MAX_RENDERED_HTML_BYTES)
        if not html.strip():
            return None, _meta("unverified", http_status=status_code, error_code="empty_html")
        raw_headers = result.get("response_headers") or result.get("headers")
        resp_headers = raw_headers if isinstance(raw_headers, dict) else {}
        if _is_challenge_page(resp_headers, html):
            log.warning("Crawl4AI rejected challenge/interstitial page")
            return None, _meta("captcha", http_status=status_code, error_code="challenge_page")

        js_exec_result: Any = None
        js_result_err: str | None = None
        if "js_execution_result" in result and result.get("js_execution_result") is not None:
            import json as _json_res

            raw_js_res = result.get("js_execution_result")
            try:
                serialized = (
                    raw_js_res
                    if isinstance(raw_js_res, str)
                    else _json_res.dumps(raw_js_res, ensure_ascii=False)
                )
                if len(serialized.encode("utf-8", errors="ignore")) > MAX_JS_RESULT_BYTES:
                    js_exec_result = None
                    js_result_err = "js_result_too_large"
                else:
                    js_exec_result = raw_js_res
            except Exception:
                js_exec_result = None

        rendered_out: dict[str, Any] = {
            "url": target,
            "final_url": final_url,
            "status_code": status_code,
            "success": True,
            "html": html,
            "text": html_to_text(html)[:MAX_RENDERED_TEXT_CHARS],
        }
        if js_list:
            rendered_out["js_execution_result"] = js_exec_result
        return rendered_out, _meta("ok", http_status=status_code, error_code=js_result_err)
    return None, _meta("unverified", error_code="exhausted")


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
    scroll_lazy: bool = False,
    js_code: str | None = None,
) -> dict[str, Any] | None:
    """Return the Crawl4AI-rendered HTML for one public URL, or None on any failure/block."""
    rendered, _ = render_url_with_status(
        url,
        timeout=timeout,
        wait_ms=wait_ms,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        screenshot=screenshot,
        allowed_host=allowed_host,
        max_attempts=max_attempts,
        scroll_lazy=scroll_lazy,
        js_code=js_code,
    )
    return rendered


__all__ = [
    "MAX_CRAWL4AI_RESPONSE_BYTES",
    "MAX_JS_CODE_BYTES",
    "MAX_JS_RESULT_BYTES",
    "MAX_RENDERED_HTML_BYTES",
    "MAX_RENDERED_TEXT_CHARS",
    "html_to_text",
    "is_challenge_page",
    "render_url",
    "render_url_with_status",
]
