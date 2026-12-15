"""Autonomous subdomain discovery (CT logs, SearXNG, first-party links/sitemap) & CMS fingerprinting."""
from __future__ import annotations

import logging
import os
import re
import socket
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

import httpx

log = logging.getLogger("worker.subdomains")

_NOISE_PREFIXES = {
    "mail", "smtp", "imap", "pop", "cpanel", "whm", "webmail",
    "ns1", "ns2", "ns3", "ns4", "autodiscover", "autoconfig",
    "_dmarc", "_domainkey", "staging", "dev", "test", "localhost",
    "ftp", "vpn",
}
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_ROBOTS_RE = re.compile(
    r'<meta[^>]+name=["\']robots["\'][^>]+content=["\']([^"\']*)["\']'
    r'|<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']robots["\']',
    re.IGNORECASE | re.DOTALL,
)
_WS_RE = re.compile(r"\s+")
_UA = "BoostRankBot/1.0 (+https://boostrank.net)"


def _normalize_root(domain: str) -> str:
    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://")
    clean = clean.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip(".")
    if clean.startswith("www."):
        clean = clean[4:]
    return clean


def _extract_subdomains_from_text(hosts: set[str], raw_host: str, root: str) -> None:
    for part in str(raw_host or "").splitlines():
        h = part.strip().lower().lstrip("*.").rstrip(".")
        if not h or h == root or h == f"www.{root}":
            continue
        if h.endswith("." + root) and _HOST_RE.match(h):
            hosts.add(h)


def _stage_a_crtsh(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _UA}) as client:
            resp = client.get(f"https://crt.sh/?q=%25.{root}&output=json")
            if resp.status_code == 200:
                rows = resp.json()
                if isinstance(rows, list):
                    for row in rows[:500]:
                        _extract_subdomains_from_text(found, row.get("name_value", ""), root)
                        _extract_subdomains_from_text(found, row.get("common_name", ""), root)
    except Exception as exc:
        log.info("Stage A (crt.sh) skipped/failed for %s: %s", root, type(exc).__name__)
    return found


def _stage_b_searxng(root: str) -> set[str]:
    found: set[str] = set()
    searx_url = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/")
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _UA}) as client:
            resp = client.get(
                f"{searx_url}/search",
                params={"q": f"site:{root} -site:www.{root}", "format": "json"},
            )
            if resp.status_code == 200:
                for r in resp.json().get("results", []):
                    host = (urlparse(str(r.get("url") or "")).hostname or "").lower()
                    _extract_subdomains_from_text(found, host, root)
    except Exception as exc:
        log.info("Stage B (SearXNG) skipped/failed for %s: %s", root, type(exc).__name__)
    return found


def _stage_c_first_party(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            try:
                home = client.get(f"https://{root}/")
                if home.status_code < 400:
                    for href in _HREF_RE.findall(home.text):
                        host = (urlparse(href).hostname or "").lower()
                        _extract_subdomains_from_text(found, host, root)
            except Exception:
                pass
            try:
                sm = client.get(f"https://{root}/sitemap.xml")
                if sm.status_code == 200 and "<loc>" in sm.text:
                    tree = ET.fromstring(sm.text)
                    for loc in tree.iter():
                        if loc.tag.endswith("loc") and loc.text:
                            host = (urlparse(loc.text.strip()).hostname or "").lower()
                            _extract_subdomains_from_text(found, host, root)
            except Exception:
                pass
    except Exception as exc:
        log.info("Stage C (first-party) failed for %s: %s", root, type(exc).__name__)
    return found


def _is_noise_subdomain(host: str, root: str) -> bool:
    sub = host[: -(len(root) + 1)]
    labels = [lbl for lbl in sub.split(".") if lbl]
    if not labels:
        return True
    return any(lbl in _NOISE_PREFIXES or lbl.startswith("_") for lbl in labels)


def _detect_adapter(client: httpx.Client, host: str, headers: dict[str, str], html: str) -> str:
    hdr_blob = " ".join(f"{k}:{v}" for k, v in headers.items()).lower()
    low_html = html[:60000].lower()

    if (
        "x-shopid" in hdr_blob
        or "myshopify.com" in hdr_blob
        or "myshopify.com" in low_html
        or "shopify.shop" in low_html
        or "cdn.shopify.com" in low_html
    ):
        return "shopify"
    if "salla.sa" in hdr_blob or "salla.sa" in low_html or "cdn.salla.sa" in low_html:
        return "salla"
    if "zid.store" in hdr_blob or "zid.sa" in hdr_blob or "zid.store" in low_html or "zid.sa" in low_html:
        return "zid"
    if "vondera" in hdr_blob or "vondera.app" in low_html or "vondera" in low_html:
        return "vondera"
    if "wp-content/" in low_html or "wp-includes/" in low_html or "x-pingback" in hdr_blob:
        return "wordpress"

    # Quick /wp-json/ probe for headless/stripped WordPress
    try:
        wp_resp = client.get(f"https://{host}/wp-json/", timeout=4.0)
        if wp_resp.status_code == 200 and "namespaces" in wp_resp.text[:500]:
            return "wordpress"
    except Exception:
        pass

    return "custom"


def _probe_host(host: str) -> dict[str, Any] | None:
    # Verify DNS resolution first
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return None

    try:
        with httpx.Client(timeout=6.0, follow_redirects=True, headers={"User-Agent": _UA}) as client:
            resp = client.get(f"https://{host}/")
            status = resp.status_code
            if status >= 500 or status == 404:
                return None
            html = resp.text if "html" in resp.headers.get("content-type", "").lower() else ""
            x_robots = resp.headers.get("x-robots-tag", "").lower()
            meta_m = _META_ROBOTS_RE.search(html[:20000])
            meta_robots = ((meta_m.group(1) or meta_m.group(2) or "") if meta_m else "").lower()
            indexable = ("noindex" not in x_robots) and ("noindex" not in meta_robots) and (200 <= status < 400)

            title_m = _TITLE_RE.search(html[:25000])
            title = _WS_RE.sub(" ", title_m.group(1)).strip()[:160] if title_m else host
            adapter = _detect_adapter(client, host, dict(resp.headers), html)

            return {
                "domain": host,
                "status_code": status,
                "indexable": indexable,
                "detected_adapter": adapter,
                "title": title,
            }
    except Exception:
        return None


def discover_subdomains(root_domain: str, max_candidates: int = 35) -> dict[str, Any]:
    """Runs Stages A-D and returns live subdomains with HTTP status, indexability, and CMS fingerprint."""
    root = _normalize_root(root_domain)
    if not root or not _HOST_RE.match(root):
        return {"root_domain": root, "subdomains": []}

    raw_hosts: set[str] = set()
    raw_hosts.update(_stage_a_crtsh(root))
    raw_hosts.update(_stage_b_searxng(root))
    raw_hosts.update(_stage_c_first_party(root))

    candidates = sorted(h for h in raw_hosts if not _is_noise_subdomain(h, root))[:max_candidates]
    results: list[dict[str, Any]] = []

    if candidates:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(_probe_host, h): h for h in candidates}
            for fut in as_completed(futures):
                info = fut.result()
                if info is not None:
                    results.append(info)

    results.sort(key=lambda r: (not r["indexable"], r["domain"]))
    return {"root_domain": root, "subdomains": results}
