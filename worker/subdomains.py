"""Multi-source passive OSINT/DNS subdomain discovery, wildcard-safe common probe & CMS fingerprinting."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import socket
import uuid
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
    "api", "dashboard", "admin", "auth", "login", "sso",
    "cdn", "static", "assets", "img", "images", "media-cdn",
    "ws", "socket", "webhook", "webhooks", "internal",
    "metrics", "grafana", "kibana",
}

_COMMON_WEB_PREFIXES: tuple[str, ...] = (
    "blog", "shop", "store", "docs", "help", "support", "ar", "en",
    "app", "portal", "academy", "learn", "community", "forum", "news",
    "media", "events", "jobs", "careers", "status", "developers",
    "partners", "b2b", "wholesale", "catalog", "menu", "booking",
    "reservations", "courses", "lms", "hub", "tools", "ai", "labs",
    "pro", "vip", "cloud", "my", "account", "orders",
    "pay", "deals", "offers", "promo", "landing", "info", "about", "contact",
)

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_ROBOTS_RE = re.compile(
    r'<meta[^>]+name=["\']robots["\'][^>]+content=["\']([^"\']*)["\']'
    r'|<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']robots["\']',
    re.IGNORECASE | re.DOTALL,
)
_WS_RE = re.compile(r"\s+")
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _normalize_root(domain: str) -> str:
    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://")
    clean = clean.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip(".")
    if clean.startswith("www."):
        clean = clean[4:]
    return clean


def _add_host(hosts: set[str], raw_host: str, root: str) -> bool:
    """Extracts valid subdomains of `root`; returns True if a wildcard `*.root` was seen."""
    saw_wildcard = False
    for part in str(raw_host or "").splitlines():
        raw = part.strip().lower().rstrip(".")
        if raw == f"*.{root}":
            saw_wildcard = True
            continue
        h = raw.lstrip("*.")
        if not h or h == root or h == f"www.{root}":
            continue
        if h.endswith("." + root) and _HOST_RE.match(h):
            hosts.add(h)
    return saw_wildcard


def _source_crtsh(root: str) -> tuple[set[str], bool]:
    found: set[str] = set()
    saw_wildcard = False
    try:
        with httpx.Client(timeout=15.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(f"https://crt.sh/?q=%25.{root}&output=json")
            if resp.status_code == 200:
                rows = resp.json()
                if isinstance(rows, list):
                    for row in rows[:600]:
                        if _add_host(found, row.get("name_value", ""), root):
                            saw_wildcard = True
                        if _add_host(found, row.get("common_name", ""), root):
                            saw_wildcard = True
    except Exception as exc:
        log.info("Source crt.sh failed for %s: %s", root, type(exc).__name__)
    return found, saw_wildcard


def _source_certspotter(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(
                "https://api.certspotter.com/v1/issuances",
                params={"domain": root, "include_subdomains": "true", "expand": "dns_names"},
            )
            if resp.status_code == 200:
                rows = resp.json()
                if isinstance(rows, list):
                    for row in rows[:300]:
                        for dns_name in row.get("dns_names") or []:
                            _add_host(found, dns_name, root)
    except Exception as exc:
        log.info("Source CertSpotter failed for %s: %s", root, type(exc).__name__)
    return found


def _source_hackertarget(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(f"https://api.hackertarget.com/hostsearch/?q={root}")
            if resp.status_code == 200 and "error" not in resp.text[:60].lower() and "api count" not in resp.text[:60].lower():
                for line in resp.text.splitlines():
                    if "," in line:
                        _add_host(found, line.split(",", 1)[0], root)
    except Exception as exc:
        log.info("Source HackerTarget failed for %s: %s", root, type(exc).__name__)
    return found


def _source_otx(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(f"https://otx.alienvault.com/api/v1/indicators/domain/{root}/passive_dns")
            if resp.status_code == 200:
                for row in (resp.json().get("passive_dns") or [])[:500]:
                    _add_host(found, row.get("hostname", ""), root)
    except Exception as exc:
        log.info("Source OTX failed for %s: %s", root, type(exc).__name__)
    return found


def _source_wayback(root: str) -> set[str]:
    found: set[str] = set()
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(
                "https://web.archive.org/cdx/search/cdx",
                params={"url": f"*.{root}/*", "output": "json", "fl": "original", "collapse": "urlkey", "limit": "300"},
            )
            if resp.status_code == 200:
                rows = resp.json()
                if isinstance(rows, list) and len(rows) > 1:
                    for row in rows[1:]:
                        if isinstance(row, list) and row:
                            host = (urlparse(str(row[0])).hostname or "").lower()
                            _add_host(found, host, root)
    except Exception as exc:
        log.info("Source Wayback CDX failed for %s: %s", root, type(exc).__name__)
    return found


def _source_searxng_and_first_party(root: str) -> set[str]:
    found: set[str] = set()
    searx_url = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/")
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(
                f"{searx_url}/search",
                params={"q": f"site:{root} -site:www.{root}", "format": "json"},
            )
            if resp.status_code == 200:
                for r in resp.json().get("results", []):
                    host = (urlparse(str(r.get("url") or "")).hostname or "").lower()
                    _add_host(found, host, root)
    except Exception as exc:
        log.info("Source SearXNG failed for %s: %s", root, type(exc).__name__)

    try:
        with httpx.Client(timeout=8.0, follow_redirects=True, headers={"User-Agent": _BROWSER_UA}) as client:
            try:
                home = client.get(f"https://{root}/")
                if home.status_code < 400:
                    for href in _HREF_RE.findall(home.text):
                        host = (urlparse(href).hostname or "").lower()
                        _add_host(found, host, root)
            except Exception:
                pass
            try:
                sm = client.get(f"https://{root}/sitemap.xml")
                if sm.status_code == 200 and "<loc>" in sm.text:
                    tree = ET.fromstring(sm.text)
                    for loc in tree.iter():
                        if loc.tag.endswith("loc") and loc.text:
                            host = (urlparse(loc.text.strip()).hostname or "").lower()
                            _add_host(found, host, root)
            except Exception:
                pass
    except Exception as exc:
        log.info("Source first-party failed for %s: %s", root, type(exc).__name__)
    return found


def _is_noise_subdomain(host: str, root: str) -> bool:
    sub = host[: -(len(root) + 1)]
    labels = [lbl for lbl in sub.split(".") if lbl]
    if not labels:
        return True
    return any(lbl in _NOISE_PREFIXES or lbl.startswith("_") for lbl in labels)


def _dns_resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        return True
    except OSError:
        return False


def _response_signature(status_code: int, body: str) -> tuple[int, int, str]:
    normalized = _WS_RE.sub(" ", body[:4096]).strip()
    digest = hashlib.sha1(normalized.encode("utf-8", errors="ignore")).hexdigest()[:16]
    # Bucket length to 256-byte increments so tiny dynamic timestamps don't defeat wildcard matching
    return (status_code, len(body) // 256, digest)


def _check_wildcard_baseline(root: str) -> dict[str, Any] | None:
    canary = f"__canary_{uuid.uuid4().hex[:10]}__.{root}"
    if not _dns_resolves(canary):
        return None
    baseline: dict[str, Any] = {"canary": canary, "signature": None, "status_code": None}
    try:
        with httpx.Client(timeout=6.0, follow_redirects=True, headers={"User-Agent": _BROWSER_UA}) as client:
            resp = client.get(f"https://{canary}/")
            baseline["status_code"] = resp.status_code
            baseline["signature"] = _response_signature(resp.status_code, resp.text)
    except Exception:
        pass
    return baseline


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
    # Require explicit Vondera merchant storefront markers and never false-positive on *.vondera.app itself
    is_vondera_platform_host = host == "vondera.app" or host.endswith(".vondera.app")
    if not is_vondera_platform_host and (
        "x-vondera-store" in hdr_blob
        or "production.api.vondera.app" in low_html
        or "vondera-storefront" in low_html
        or "vondera-checkout" in low_html
        or "cdn.vondera.app/stores" in low_html
    ):
        return "vondera"
    if "wp-content/" in low_html or "wp-includes/" in low_html or "x-pingback" in hdr_blob:
        return "wordpress"

    try:
        wp_resp = client.get(f"https://{host}/wp-json/", timeout=4.0)
        if wp_resp.status_code == 200 and "namespaces" in wp_resp.text[:500]:
            return "wordpress"
    except Exception:
        pass

    return "custom"


def _probe_host(host: str, wildcard_baseline: dict[str, Any] | None = None, from_common_probe: bool = False) -> dict[str, Any] | None:
    if not _dns_resolves(host):
        return None

    try:
        with httpx.Client(timeout=6.0, follow_redirects=True, headers={"User-Agent": _BROWSER_UA}) as client:
            # Try HEAD first, always fall back to GET if HEAD is 403/405 or fails
            try:
                head_resp = client.head(f"https://{host}/", timeout=4.0)
                if head_resp.status_code in (404, 410) or head_resp.status_code >= 500:
                    if head_resp.status_code not in (403, 405):
                        return None
            except Exception:
                pass

            resp = client.get(f"https://{host}/")
            status = resp.status_code
            if status >= 500 or status == 404:
                return None

            if wildcard_baseline is not None:
                if from_common_probe and status != 200:
                    return None
                sig = _response_signature(status, resp.text)
                if wildcard_baseline.get("signature") is not None and sig == wildcard_baseline["signature"]:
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


def discover_subdomains(root_domain: str, max_candidates: int = 45) -> dict[str, Any]:
    """Runs multi-source passive OSINT + wildcard-safe common probe and CMS fingerprinting."""
    root = _normalize_root(root_domain)
    if not root or not _HOST_RE.match(root):
        return {"root_domain": root, "wildcard_dns": False, "wildcard_cert": False, "subdomains": []}

    passive_hosts: set[str] = set()
    wildcard_cert = False
    wildcard_baseline: dict[str, Any] | None = None

    with ThreadPoolExecutor(max_workers=8) as pool:
        f_crt = pool.submit(_source_crtsh, root)
        f_cs = pool.submit(_source_certspotter, root)
        f_ht = pool.submit(_source_hackertarget, root)
        f_otx = pool.submit(_source_otx, root)
        f_wb = pool.submit(_source_wayback, root)
        f_fp = pool.submit(_source_searxng_and_first_party, root)
        f_wc = pool.submit(_check_wildcard_baseline, root)

        crt_hosts, wildcard_cert = f_crt.result()
        passive_hosts.update(crt_hosts)
        for fut in (f_cs, f_ht, f_otx, f_wb, f_fp):
            passive_hosts.update(fut.result())
        wildcard_baseline = f_wc.result()

    # Common web subdomain DNS probe (bounded concurrency)
    common_candidates = [f"{p}.{root}" for p in _COMMON_WEB_PREFIXES if f"{p}.{root}" not in passive_hosts]
    common_live_dns: set[str] = set()
    if wildcard_baseline is None:
        with ThreadPoolExecutor(max_workers=16) as pool:
            fmap = {pool.submit(_dns_resolves, h): h for h in common_candidates}
            for fut in as_completed(fmap):
                if fut.result():
                    common_live_dns.add(fmap[fut])
    else:
        # When wildcard DNS is active, only HTTP-probe top common prefixes to compare against canary
        common_live_dns.update(common_candidates[:20])

    filtered_passive = [h for h in sorted(passive_hosts) if not _is_noise_subdomain(h, root)]
    probe_list: list[tuple[str, bool]] = [(h, False) for h in filtered_passive[:max_candidates]]
    seen = set(filtered_passive[:max_candidates])
    for h in sorted(common_live_dns):
        if h not in seen and not _is_noise_subdomain(h, root):
            probe_list.append((h, True))
            seen.add(h)
        if len(probe_list) >= max_candidates + 15:
            break

    results: list[dict[str, Any]] = []
    if probe_list:
        with ThreadPoolExecutor(max_workers=10) as pool:
            fmap = {pool.submit(_probe_host, h, wildcard_baseline, is_common): h for h, is_common in probe_list}
            for fut in as_completed(fmap):
                info = fut.result()
                if info is not None:
                    results.append(info)

    results.sort(key=lambda r: (not r["indexable"], r["domain"]))
    return {
        "root_domain": root,
        "wildcard_dns": wildcard_baseline is not None,
        "wildcard_cert": wildcard_cert,
        "subdomains": results,
    }
