"""Deterministic AEO/GEO readiness audit for a site's homepage."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx
import trafilatura


def analyze_html(url: str, html_text: str) -> dict[str, Any]:
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    meta_desc = re.search(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
        html_text, re.I | re.S,
    )
    canonical = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'](.*?)["\']', html_text, re.I)
    canonical_url = canonical.group(1).strip() if canonical else None
    hreflangs = sorted(set(
        m.lower() for m in re.findall(
            r'<link[^>]+rel=["\']alternate["\'][^>]+hreflang=["\']([a-zA-Z0-9_-]+)["\']',
            html_text, re.I,
        )
    ))
    noindex = bool(re.search(r'<meta[^>]+name=["\']robots["\'][^>]+content=["\'][^"\']*noindex', html_text, re.I))
    h1_count = len(re.findall(r"<h1\b", html_text, re.I))
    h2_count = len(re.findall(r"<h2\b", html_text, re.I))

    ld_blocks = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text, re.I | re.S,
    )
    schema_types: list[str] = []
    for raw in ld_blocks:
        try:
            data = json.loads(raw.strip())
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if isinstance(obj, dict) and "@type" in obj:
                    t = obj["@type"]
                    schema_types.extend(t if isinstance(t, list) else [str(t)])
        except ValueError:
            continue

    extracted = trafilatura.extract(html_text) or ""
    word_count = len(extracted.split())
    has_faq_schema = any(t.lower() == "faqpage" for t in schema_types)
    has_org_schema = any(t.lower() in ("organization", "localbusiness", "store") for t in schema_types)

    issues: list[str] = []
    score = 100
    if noindex:
        issues.append("CRITICAL: Homepage has noindex directive")
        score -= 40
    if not title_match or not title_match.group(1).strip():
        issues.append("Missing <title> tag")
        score -= 10
    if not meta_desc or not meta_desc.group(1).strip():
        issues.append("Missing meta description")
        score -= 10
    if not canonical_url:
        issues.append("Missing canonical link tag")
        score -= 5
    else:
        c_host = (urlparse(canonical_url).hostname or "").lower().removeprefix("www.")
        u_host = (urlparse(url).hostname or "").lower().removeprefix("www.")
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
        "schema_types": sorted(set(schema_types)),
        "has_faq_schema": has_faq_schema,
        "has_canonical": bool(canonical_url),
        "canonical_url": canonical_url,
        "hreflangs": hreflangs,
        "noindex": noindex,
        "issues": issues,
    }


from urllib.parse import urljoin, urlparse


def run_aeo_audit(domain: str, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    bare = domain.lower().removeprefix("www.")
    allowed_hosts = {bare, f"www.{bare}"}
    url = f"https://{domain}"
    redirect_chain: list[dict[str, Any]] = []
    with httpx.Client(timeout=20.0, follow_redirects=False, transport=transport) as client:
        for _ in range(4):
            resp = client.get(url, headers={"User-Agent": "BoostRank-AuditBot/1.0"})
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise RuntimeError(f"Redirect HTTP {resp.status_code} without Location header")
                next_url = urljoin(url, loc)
                parsed = urlparse(next_url)
                if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in allowed_hosts:
                    raise RuntimeError(f"Refusing cross-host redirect to {next_url}")
                redirect_chain.append({"from": url, "to": next_url, "status": resp.status_code})
                url = next_url
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Homepage returned HTTP {resp.status_code}")
            result = analyze_html(url, resp.text)
            result["redirect_hops"] = len(redirect_chain)
            result["redirect_chain"] = redirect_chain
            if len(redirect_chain) > 1:
                result["issues"].append(f"Multi-hop redirect chain ({len(redirect_chain)} hops) to {url}")
                result["aeo_score"] = max(0, int(result["aeo_score"]) - 5)
            return result
    raise RuntimeError("Too many redirects")