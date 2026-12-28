"""Deterministic AEO/GEO readiness audit (HTML-parser based) with live canonical + llms probes."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura

from adapters.shared.openaeo_site_check import detect_js_shell
from worker.safe_http import SafeHTTPError, safe_get
from worker.urls import canonical_url, normalize_domain, same_site_host
from worker.crawl4ai_client import html_to_text, render_url

_SKIP_TAGS = ("script", "style", "noscript", "svg", "template")

# Internal links that are worth sampling for JSON-LD / meta inspection.
_PRIORITY_LINK_RE = re.compile(
    r"/(pricing|plans?|products?|services?|solutions?|features?|vs|compare|comparisons?|switch|"
    r"tools?|integrations?|blog|blogs|guides?|learn|resources|faq|docs?)(/|$|-)|-vs-|-alternatives?(/|$)",
    re.IGNORECASE,
)
_SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".pdf", ".zip", ".xml")


class _RtlStructureParser(HTMLParser):
    """Collect html/body/main/article attrs and paragraph/list blocks for RTL checks."""

    def __init__(self) -> None:
        super().__init__()
        self.elements: dict[str, dict[str, str]] = {}
        self.text_parts: list[str] = []
        self.blocks: list[dict[str, Any]] = []
        self._blocks: list[dict[str, Any]] = []
        self._skip = 0

    @staticmethod
    def _protected(attrs: dict[str, str]) -> bool:
        return str(attrs.get("dir") or "").strip().lower() in ("ltr", "auto")

    def handle_starttag(self, tag, attrs):
        tag_low = str(tag or "").lower()
        a = {str(k).lower(): (v or "") for k, v in attrs}
        if tag_low in ("html", "body", "main", "article"):
            self.elements.setdefault(tag_low, a)
        if tag_low in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        if tag_low in ("p", "li", "blockquote", "td", "th"):
            block = {"tag": tag_low, "text": [], "protected": self._protected(a)}
            self.blocks.append(block)
            self._blocks.append(block)
        elif self._blocks and (tag_low == "bdi" or self._protected(a)):
            for block in self._blocks:
                block["protected"] = True
        elif tag_low == "bdi":
            # bdi outside p/li still marks the enclosing flow; ignore block scope.
            pass

    def handle_endtag(self, tag):
        tag_low = str(tag or "").lower()
        if tag_low in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if self._blocks and self._blocks[-1]["tag"] == tag_low:
            self._blocks.pop()

    def handle_data(self, data):
        if self._skip:
            return
        self.text_parts.append(data)
        for block in self._blocks:
            block["text"].append(data)


def check_rtl_direction(html: str) -> dict[str, Any]:
    """Pure informational RTL/bidi markup check (does not affect AEO surface scoring)."""
    parser = _RtlStructureParser()
    try:
        parser.feed(str(html or ""))
        parser.close()
    except Exception:
        pass
    text = " ".join(part for part in parser.text_parts if part)
    ar_chars = len(re.findall(r"[\u0600-\u06FF]", text))
    latin_chars = len(re.findall(r"[A-Za-z]", text))
    total = ar_chars + latin_chars
    arabic_ratio = (ar_chars / total) if total else 0.0
    arabic_heavy = arabic_ratio >= 0.40
    has_rtl = any(str(parser.elements.get(tag, {}).get("dir") or "").strip().lower() == "rtl"
                  for tag in ("html", "body", "main", "article"))
    elements = {}
    for tag in ("html", "body", "main", "article"):
        attrs = parser.elements.get(tag)
        elements[tag] = {
            "present": attrs is not None,
            "dir": str(attrs.get("dir") if attrs and attrs.get("dir") else "missing"),
            "lang": str(attrs.get("lang") if attrs and attrs.get("lang") else "missing"),
        }
    mixed_blocks = 0
    unprotected_mixed = 0
    for block in parser.blocks:
        block_text = " ".join(block.get("text") or [])
        has_ar = bool(re.search(r"[\u0600-\u06FF]", block_text))
        has_latin = bool(re.search(r"[A-Za-z]{2,}", block_text))
        if has_ar and has_latin:
            mixed_blocks += 1
            if not block.get("protected"):
                unprotected_mixed += 1
    flags = {
        "arabic_content_missing_rtl": bool(arabic_heavy and not has_rtl),
        "arabic_mixed_bidi_unprotected": bool(arabic_heavy and unprotected_mixed > 0),
    }
    return {
        "arabic_chars": ar_chars,
        "latin_chars": latin_chars,
        "arabic_ratio": round(arabic_ratio, 4),
        "arabic_heavy": arabic_heavy,
        "elements": elements,
        "mixed_blocks": mixed_blocks,
        "unprotected_mixed_blocks": unprotected_mixed,
        **flags,
        "flags": flags,
    }


class _SeoParser(HTMLParser):
    """Attribute-order-independent extraction of title/meta/canonical/robots/H1/hreflang/JSON-LD."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.meta_description = ""
        self.canonical: str | None = None
        self.robots = ""
        self.h1s: list[str] = []
        self.h2_count = 0
        self.hreflangs: list[str] = []
        self.jsonld_blocks: list[str] = []
        self.text_parts: list[str] = []
        self._skip = 0
        self._in_title, self._title_buf = False, []
        self._in_h1, self._h1_buf = False, []
        self._in_ld, self._ld_buf = False, []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {str(k).lower(): (v or "") for k, v in attrs}
        if tag in _SKIP_TAGS:
            self._skip += 1
            if tag == "script" and (a.get("type") or "").strip().lower() == "application/ld+json":
                self._in_ld, self._ld_buf = True, []
            return
        if tag == "title":
            self._in_title, self._title_buf = True, []
        elif tag == "meta":
            name = (a.get("name") or "").strip().lower()
            if name == "description" and not self.meta_description:
                self.meta_description = (a.get("content") or "").strip()
            if name in ("robots", "googlebot"):
                self.robots += " " + (a.get("content") or "").lower()
        elif tag == "link":
            rel = (a.get("rel") or "").lower().split()
            href = a.get("href") or ""
            if "canonical" in rel and href and not self.canonical:
                self.canonical = href.strip()
            if "alternate" in rel and a.get("hreflang") and href:
                self.hreflangs.append(a["hreflang"].strip().lower())
        elif tag == "h1":
            self._in_h1, self._h1_buf = True, []
        elif tag == "h2":
            self.h2_count += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            if tag == "script" and self._in_ld:
                self.jsonld_blocks.append("".join(self._ld_buf))
                self._in_ld = False
            return
        if tag == "title" and self._in_title:
            self.title = re.sub(r"\s+", " ", "".join(self._title_buf)).strip()
            self._in_title = False
        elif tag == "h1" and self._in_h1:
            self.h1s.append(re.sub(r"\s+", " ", "".join(self._h1_buf)).strip())
            self._in_h1 = False

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self._ld_buf.append(data)
        elif self._in_title:
            self._title_buf.append(data)
        elif self._in_h1:
            self._h1_buf.append(data)
        elif not self._skip:
            self.text_parts.append(data)


def _jsonld_types(blocks: list[str]) -> list[str]:
    types: set[str] = set()
    for blob in blocks:
        try:
            data = json.loads(blob)
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                t = item.get("@type")
                if isinstance(t, list):
                    types.update(map(str, t))
                elif t:
                    types.add(str(t))
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
    return sorted(types)


def analyze_html(url: str, html_text: str) -> dict[str, Any]:
    parser = _SeoParser()
    try:
        parser.feed(html_text or "")
    except Exception:
        pass

    title = parser.title
    meta_desc = parser.meta_description
    canonical = parser.canonical
    canonical_url_value = canonical.strip() if canonical else None
    hreflangs = sorted(set(parser.hreflangs))
    noindex = "noindex" in (parser.robots or "")
    h1_count = len(parser.h1s)
    h2_count = parser.h2_count
    schema_types = _jsonld_types(parser.jsonld_blocks)

    extracted = trafilatura.extract(html_text) or ""
    word_count = len(extracted.split())
    has_faq_schema = any(t.lower() == "faqpage" for t in schema_types)
    has_org_schema = any(t.lower() in ("organization", "localbusiness", "store") for t in schema_types)

    issues: list[str] = []
    score = 100
    if noindex:
        issues.append("CRITICAL: Homepage has noindex directive")
        score -= 40
    if not title:
        issues.append("Missing <title> tag")
        score -= 10
    if not meta_desc:
        issues.append("Missing meta description")
        score -= 10
    if not canonical_url_value:
        issues.append("Missing canonical link tag")
        score -= 5
    else:
        c_host = normalize_domain(canonical_url_value)
        u_host = normalize_domain(url)
        if c_host and u_host and c_host != u_host:
            issues.append(f"Cross-domain canonical points to {c_host}")
            score -= 10
    if h1_count != 1:
        issues.append(f"Expected 1 H1 tag, found {h1_count}")
        score -= 10
    if not schema_types:
        issues.append("No JSON-LD structured data found (hurts GEO/AEO)")
        score -= 15
    elif not has_org_schema:
        issues.append("Missing Organization/Store JSON-LD entity schema")
        score -= 5
    if word_count < 250:
        issues.append(f"Thin extracted content ({word_count} words)")
        score -= 10

    return {
        "url": url,
        "aeo_score": max(0, score),
        "word_count": word_count,
        "h1_count": h1_count,
        "h2_count": h2_count,
        "schema_types": schema_types,
        "has_faq_schema": has_faq_schema,
        "has_canonical": bool(canonical_url_value),
        "canonical_url": canonical_url_value,
        "hreflangs": hreflangs,
        "noindex": noindex,
        "issues": issues,
        "title": title,
        "meta_description": meta_desc,
        "h1": parser.h1s[0] if parser.h1s else "",
        "hreflang": hreflangs,
        "json_ld_types": schema_types,
    }


def _probe_llms_file(canonical_origin: str, filename: str, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Live probe of {canonical_origin}/{filename}. Transient failures are 'unverified', not 'missing'."""
    url = canonical_origin.rstrip("/") + "/" + filename
    out: dict[str, Any] = {
        "url": url, "final_url": url, "status": None, "present": False,
        "bytes": 0, "lines": 0, "unverified": False,
    }
    try:
        resp = safe_get(url, timeout=10.0, follow_redirects=True, max_redirects=3, transport=transport)
    except SafeHTTPError as exc:
        out.update(status="unverified", unverified=True, error=str(exc)[:200])
        return out
    status = resp.status_code
    if status == 429 or status >= 500:
        out.update(status="unverified", unverified=True, error=f"HTTP {status}")
        return out
    text = resp.text
    head = text.lstrip()[:64].lower()
    present = status == 200 and bool(text.strip()) and not head.startswith(("<!doctype", "<html", "<head"))
    out.update(
        status=status,
        final_url=resp.url,
        present=present,
        bytes=len(resp.content),
        lines=len(text.splitlines()) if present else 0,
    )
    return out


def _pick_sample_links(base_url: str, html: str, canonical_host: str, limit: int) -> list[str]:
    seen: set[str] = set()
    priority: list[str] = []
    others: list[str] = []
    for href in re.findall(r'<a[^>]+href=["\']([^"\'#]+)["\']', html or "", re.IGNORECASE):
        u = urljoin(base_url, href.strip())
        parsed = urlparse(u)
        if parsed.scheme not in ("http", "https") or not same_site_host(u, canonical_host):
            continue
        path = parsed.path.rstrip("/")
        if any(path.lower().endswith(ext) for ext in _SKIP_EXT):
            continue
        norm = f"https://{normalize_domain(u, strip_www=False)}{path}"
        if norm in seen or norm.rstrip("/") == canonical_url(base_url, canonical_host=canonical_host).rstrip("/"):
            continue
        seen.add(norm)
        (priority if _PRIORITY_LINK_RE.search(path) else others).append(norm)
    return (priority + others)[:limit]


def run_aeo_audit(
    domain: str,
    transport: httpx.BaseTransport | None = None,
    sample_pages: int = 3,
    render_fn: Callable[..., dict[str, Any] | None] | None = None,
    *,
    site_id: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Runs the live AEO audit and returns a unified, canonicalized payload."""
    from worker import provenance
    from worker.crawl4ai_client import render_url_with_status

    bare = normalize_domain(domain)
    allowed_hosts = {bare, f"www.{bare}"}
    requested_url = f"https://{domain.strip().lower().removeprefix('https://').removeprefix('http://').rstrip('/')}/"
    try:
        resp = safe_get(
            requested_url,
            timeout=20.0,
            headers={"User-Agent": "SiteBrain-AuditBot/1.0"},
            follow_redirects=True,
            max_redirects=3,
            transport=transport,
        )
    except SafeHTTPError as exc:
        if site_id:
            err_status = "timeout" if "timeout" in str(exc).lower() else "error"
            provenance.record_fetch(
                source_key="raw_html_probe", status=err_status, tenant_id=tenant_id, site_id=site_id,
                target_key=requested_url, reliability_label="unverified",
                error_code=type(exc).__name__, error_detail=str(exc),
            )
        if "Too many redirects" in str(exc):
            raise RuntimeError("Too many redirects") from exc
        raise RuntimeError(f"Homepage fetch failed: {exc}") from exc

    redirect_chain: list[dict[str, Any]] = []
    for hop in resp.history:
        hop_host = (urlparse(hop["to"]).hostname or "").lower()
        if urlparse(hop["to"]).scheme not in ("http", "https") or hop_host not in allowed_hosts:
            if site_id:
                provenance.record_fetch(
                    source_key="raw_html_probe", status="blocked", tenant_id=tenant_id, site_id=site_id,
                    target_key=requested_url, reliability_label="unverified", error_code="cross_host_redirect",
                )
            raise RuntimeError(f"Refusing cross-host redirect to {hop['to']}")
        redirect_chain.append({"from": hop["from"], "to": hop["to"], "status": hop["status"]})
    final_host = normalize_domain(resp.url, strip_www=False)
    if final_host not in allowed_hosts:
        if site_id:
            provenance.record_fetch(
                source_key="raw_html_probe", status="blocked", tenant_id=tenant_id, site_id=site_id,
                target_key=requested_url, reliability_label="unverified", error_code="cross_host_redirect",
            )
        raise RuntimeError(f"Refusing cross-host redirect to {resp.url}")
    if resp.status_code != 200:
        if site_id:
            st = "rate_limited" if resp.status_code == 429 else ("blocked" if resp.status_code in (401, 403, 451) else "error")
            provenance.record_fetch(
                source_key="raw_html_probe", status=st, tenant_id=tenant_id, site_id=site_id,
                target_key=resp.url, reliability_label="unverified", http_status=resp.status_code,
                error_code=f"http_{resp.status_code}",
            )
        raise RuntimeError(f"Homepage returned HTTP {resp.status_code}")

    if site_id:
        provenance.record_fetch(
            source_key="raw_html_probe", status="ok", tenant_id=tenant_id, site_id=site_id,
            target_key=resp.url, reliability_label="authoritative", http_status=200,
        )

    canonical_origin = {
        "requested_url": requested_url,
        "canonical_url": canonical_url(resp.url, canonical_host=final_host),
        "canonical_host": final_host,
        "redirect_hops": len(redirect_chain),
        "apex_redirects_to_www": (normalize_domain(domain) == bare and final_host == f"www.{bare}" and final_host != bare),
    }
    origin_base = f"https://{final_host}/"

    result = analyze_html(resp.url, resp.text)
    result["redirect_hops"] = len(redirect_chain)
    result["redirect_chain"] = redirect_chain
    links_html = resp.text
    raw_wc = int(result.get("word_count") or 0)
    raw_text = html_to_text(resp.text)
    js_shell_raw = detect_js_shell(resp.text, len(raw_text))
    should_render = raw_wc < 50 or bool(js_shell_raw.get("js_shell_suspected"))
    if should_render and not (transport is not None and render_fn is None):
        if render_fn is not None:
            rendered = render_fn(resp.url, timeout=15.0, max_attempts=1, allowed_host=final_host)
            render_meta = {"status": "ok" if rendered and rendered.get("html") else "unverified"}
        else:
            rendered, render_meta = render_url_with_status(resp.url, timeout=15.0, max_attempts=1, allowed_host=final_host)
        if site_id:
            r_status = str(render_meta.get("status") or "unverified")
            provenance.record_fetch(
                source_key="crawl4ai_render",
                status=r_status,
                tenant_id=tenant_id,
                site_id=site_id,
                target_key=resp.url,
                reliability_label=("proxy" if r_status == "ok" else "unverified"),
                http_status=render_meta.get("http_status"),
                error_code=render_meta.get("error_code"),
                latency_ms=int(render_meta.get("latency_ms") or 0),
            )
        if rendered and rendered.get("html"):
            rendered_analysis = analyze_html(str(rendered.get("final_url") or resp.url), rendered["html"])
            rendered_wc = int(rendered_analysis.get("word_count") or 0)
            result["rendered_analysis"] = {
                "url": rendered_analysis.get("url"),
                "word_count": rendered_wc,
                "h1_count": rendered_analysis.get("h1_count"),
                "schema_types": rendered_analysis.get("schema_types"),
                "title": rendered_analysis.get("title"),
                "meta_description": rendered_analysis.get("meta_description"),
                "canonical_url": rendered_analysis.get("canonical_url"),
                "issues": rendered_analysis.get("issues"),
            }
            result["js_shell_suspected"] = bool(
                js_shell_raw.get("js_shell_suspected")
                or (rendered_wc >= 150 and rendered_wc >= max(raw_wc * 3, raw_wc + 100))
            )
            links_html = rendered["html"]
    if len(redirect_chain) > 1:
        result["issues"].append(f"Multi-hop redirect chain ({len(redirect_chain)} hops) to {resp.url}")
        result["aeo_score"] = max(0, int(result["aeo_score"]) - 5)

    unverified: list[dict[str, Any]] = []
    result["canonical_origin"] = canonical_origin
    result["llms_txt"] = _probe_llms_file(origin_base, "llms.txt", transport=transport)
    result["llms_full_txt"] = _probe_llms_file(origin_base, "llms-full.txt", transport=transport)
    for key in ("llms_txt", "llms_full_txt"):
        if result[key].get("unverified"):
            unverified.append({"probe": key, "url": result[key]["url"], "error": result[key].get("error", "")})

    home_meta = {
        "url": resp.url,
        "title": result["title"],
        "meta_description": result["meta_description"],
        "canonical": result["canonical_url"],
        "h1": result["h1"],
        "hreflang": result["hreflangs"],
        "noindex": result["noindex"],
        "json_ld_types": result["schema_types"],
    }
    pages = [dict(home_meta, status=200)]
    for link in _pick_sample_links(resp.url, links_html, final_host, max(0, min(sample_pages, 5))):
        try:
            sub = safe_get(link, timeout=10.0, headers={"User-Agent": "SiteBrain-AuditBot/1.0"},
                           follow_redirects=True, max_redirects=2, transport=transport)
        except SafeHTTPError as exc:
            unverified.append({"probe": "sample_page", "url": link, "error": str(exc)[:160]})
            continue
        if sub.status_code == 429 or sub.status_code >= 500:
            unverified.append({"probe": "sample_page", "url": link, "error": f"HTTP {sub.status_code}"})
            continue
        if sub.status_code != 200 or not same_site_host(sub.url, final_host):
            continue
        parsed = analyze_html(sub.url, sub.text)
        pages.append({
            "url": sub.url,
            "status": 200,
            "title": parsed["title"],
            "meta_description": parsed["meta_description"],
            "canonical": parsed["canonical_url"],
            "h1": parsed["h1"],
            "hreflang": parsed["hreflangs"],
            "noindex": parsed["noindex"],
            "json_ld_types": parsed["schema_types"],
        })
    result["sample_pages_meta"] = {
        "url": resp.url,
        "title": home_meta["title"],
        "meta_description": home_meta["meta_description"],
        "canonical": home_meta["canonical"],
        "h1": home_meta["h1"],
        "hreflang": home_meta["hreflang"],
        "noindex": home_meta["noindex"],
        "json_ld_types": sorted({t for p in pages for t in p.get("json_ld_types", [])}),
        "pages": pages,
    }
    result["unverified_probes"] = unverified
    return result
