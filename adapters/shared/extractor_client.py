"""Internal content extractor with SSRF protection (global IPs only, redirect re-validation)."""
from __future__ import annotations

import hmac
import ipaddress
import os
import socket
import time
from collections import deque
from urllib.robotparser import RobotFileParser
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, HttpUrl

app = FastAPI(title="SEO Content Extractor", docs_url=None, redoc_url=None, openapi_url=None)

USER_AGENT = "Mozilla/5.0 (compatible; SEOSiteBrainBot/1.0)"
MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3


def require_token(authorization: str = Header(default="")) -> None:
    # Deliberately NOT WORKER_TOKEN: this service parses untrusted pages, so its token must not
    # be usable against the worker's /publish and /rollback.
    token = os.environ.get("EXTRACTOR_TOKEN", "")
    if len(token) < 24:
        raise HTTPException(503, "EXTRACTOR_TOKEN is missing or shorter than 24 characters")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


def _ip_ok(ip: str, port: int) -> bool:
    """The single place that decides whether an address may be contacted (tests patch this)."""
    return ipaddress.ip_address(ip).is_global


def _resolve_public(url: str) -> tuple[str, str, int]:
    """Validates the URL and returns (hostname, vetted_ip, port).

    The caller must connect to the returned IP, not re-resolve the hostname: otherwise a DNS
    answer that changes between this check and the fetch (DNS rebinding) bypasses the check."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http/https URLs with a hostname are allowed")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host: {host}") from exc
    if not infos:
        raise ValueError(f"No IP addresses resolved for {host}")
    vetted: list[str] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not _ip_ok(str(ip), port):
            raise ValueError(f"Refusing non-public IP address ({ip}) for {host}")
        vetted.append(str(ip))
    return host, vetted[0], port


def _validate_public_url(url: str) -> None:
    _resolve_public(url)


class ExtractRequest(BaseModel):
    url: HttpUrl
    max_chars: int = 12000


class ExtractResponse(BaseModel):
    url: str
    title: Optional[str]
    author: Optional[str]
    date: Optional[str]
    text: str
    word_count: int


def _fetch_public_html(
    url: str, transport: httpx.BaseTransport | None = None, client: httpx.Client | None = None
) -> tuple[str, str]:
    """GETs a page, following redirects by hand. Every hop is resolved, checked and connected to by
    its vetted IP, so a redirect or DNS answer can never lead to a non-public address.
    Returns (final_url, html)."""
    own = client is None
    client = client or httpx.Client(
        timeout=20.0, follow_redirects=False, headers={"User-Agent": USER_AGENT}, transport=transport
    )
    try:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            host, ip, port = _resolve_public(current)
            parsed = urlparse(current)
            # Connect to the vetted IP; keep the original Host header and TLS server name so
            # virtual hosting and certificate checks still work.
            default_port = 443 if parsed.scheme == "https" else 80
            # Stream the body and stop as soon as the DECODED size passes the cap. Reading it all first
            # (resp.content) let a ~1 MB gzip response expand to over 1 GB before the size check ran.
            with client.stream(
                "GET",
                httpx.URL(current).copy_with(host=ip),
                headers={"Host": host if port == default_port else f"{host}:{port}"},
                extensions={"sni_hostname": host},
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise ValueError(f"Redirect HTTP {resp.status_code} without Location")
                    current = urljoin(current, loc)
                    continue
                resp.raise_for_status()
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_BYTES and "content-encoding" not in resp.headers:
                    raise ValueError("Response exceeds 5 MB limit")
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ValueError("Response exceeds 5 MB limit")
                    chunks.append(chunk)
                return current, b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
        raise ValueError("Too many redirects")
    finally:
        if own:
            client.close()


def extract_url_clean(
    url: str, max_chars: int = 12000, transport: httpx.BaseTransport | None = None
) -> ExtractResponse:
    current, html = _fetch_public_html(url, transport)

    extracted = trafilatura.bare_extraction(
        html, url=current, include_tables=True, include_links=True, favor_precision=True
    )
    # trafilatura >= 2.0 returns a Document object; older versions returned a dict.
    downloaded = extracted.as_dict() if hasattr(extracted, "as_dict") else extracted
    if not downloaded or not downloaded.get("text"):
        raise ValueError(f"No extractable main content at {current}")

    clean_text = downloaded["text"][:max_chars]
    return ExtractResponse(
        url=current,
        title=downloaded.get("title"),
        author=downloaded.get("author"),
        date=downloaded.get("date"),
        text=clean_text,
        word_count=len(clean_text.split()),
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/extract", response_model=ExtractResponse, dependencies=[Depends(require_token)])
def extract_endpoint(req: ExtractRequest) -> ExtractResponse:
    try:
        return extract_url_clean(str(req.url), req.max_chars)
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc


# --- Guarded crawler (/crawl; Crawlee is NOT used) & free autocomplete (/suggest) ---
from pydantic import Field


class CrawlRequest(BaseModel):
    url: HttpUrl
    max_pages: int = Field(default=10, ge=1, le=30)
    max_depth: int = Field(default=1, ge=0, le=2)
    same_domain_only: bool = True


class CrawledPage(BaseModel):
    url: str
    title: Optional[str] = None
    meta_description: Optional[str] = None
    h1: Optional[str] = None
    word_count: int = 0
    internal_links: int = 0
    external_links: int = 0
    has_json_ld: bool = False


class CrawlResponse(BaseModel):
    seed_url: str
    pages_crawled: int
    pages: list[CrawledPage]
    skipped: int = 0   # pages not fetched: blocked by robots.txt, non-public address, or fetch error
    timed_out: bool = False   # the crawl hit its time budget and returned what it had


class SuggestRequest(BaseModel):
    seed: str = Field(min_length=1, max_length=200)
    language: str = Field(default="en", min_length=2, max_length=5)
    country: str = Field(default="us", min_length=2, max_length=5)
    include_bing: bool = True


class SuggestResponse(BaseModel):
    seed: str
    language: str
    country: str
    suggestions: list[str]
    sources: dict[str, list[str]]
    errors: dict[str, str] = Field(default_factory=dict)   # engine -> why it returned nothing


def crawl_site_clean(
    url: str,
    max_pages: int = 10,
    max_depth: int = 1,
    same_domain_only: bool = True,
    transport: httpx.BaseTransport | None = None,
    delay: float = 0.2,
    max_seconds: float = 90.0,
) -> CrawlResponse:
    """Small breadth-first crawl built on the same guarded fetch as /extract.

    Crawlee's default client resolves DNS and follows redirects itself, so a public page could send
    it to an internal address before any check ran. Here every request (and every redirect hop) goes
    through _fetch_public_html, and robots.txt is honoured.
    """
    from bs4 import BeautifulSoup

    seed_host, _, _ = _resolve_public(url)
    robots_by_host: dict[str, RobotFileParser] = {}

    def allowed(target: str) -> bool:
        """robots.txt is per host: a page on another host must be checked against that host's file."""
        pu = urlparse(target)
        origin = f"{pu.scheme}://{pu.netloc}"
        if origin not in robots_by_host:
            parser = RobotFileParser()
            try:
                _, robots_txt = _fetch_public_html(f"{origin}/robots.txt", transport)
                parser.parse(robots_txt.splitlines())
            except Exception:
                parser.parse([])   # no readable robots.txt: nothing is disallowed
            robots_by_host[origin] = parser
        return robots_by_host[origin].can_fetch(USER_AGENT, target)

    started = time.monotonic()
    timed_out = False

    def key(u: str) -> str:
        return u.split("#")[0].rstrip("/")

    queue: deque[tuple[str, int]] = deque([(url, 0)])
    seen = {key(url)}
    pages: list[CrawledPage] = []
    skipped = 0
    with httpx.Client(timeout=20.0, follow_redirects=False, headers={"User-Agent": USER_AGENT}, transport=transport) as client:
        while queue and len(pages) < max_pages:
            if time.monotonic() - started >= max_seconds:
                timed_out = True   # worst case is pages x redirects x 20 s; bound the total instead
                break
            cur, depth = queue.popleft()
            if not allowed(cur):
                skipped += 1
                continue
            try:
                final, html = _fetch_public_html(cur, client=client)
            except Exception:
                skipped += 1
                continue
            soup = BeautifulSoup(html, "html.parser")
            meta_tag = soup.find("meta", attrs={"name": lambda v: v and v.lower() == "description"})
            h1_tag = soup.find("h1")
            text = soup.get_text(" ", strip=True)
            internal = external = 0
            for a_tag in soup.find_all("a", href=True):
                href = urljoin(final, a_tag["href"])
                hp = urlparse(href)
                if hp.scheme not in ("http", "https") or not hp.hostname:
                    continue
                same_host = hp.hostname == seed_host
                internal, external = internal + same_host, external + (not same_host)
                if depth < max_depth and key(href) not in seen and (same_host or not same_domain_only):
                    seen.add(key(href))
                    queue.append((href.split("#")[0], depth + 1))
            pages.append(CrawledPage(
                url=final,
                title=soup.title.get_text(" ", strip=True) if soup.title else None,
                meta_description=(meta_tag.get("content") or "").strip() or None if meta_tag else None,
                h1=h1_tag.get_text(" ", strip=True) if h1_tag else None,
                word_count=len(text.split()) if text else 0,
                internal_links=internal,
                external_links=external,
                has_json_ld=bool(soup.find("script", attrs={"type": "application/ld+json"})),
            ))
            if delay and queue:
                time.sleep(delay)
    return CrawlResponse(seed_url=url, pages_crawled=len(pages), pages=pages, skipped=skipped, timed_out=timed_out)


def fetch_suggestions(
    seed: str,
    language: str = "en",
    country: str = "us",
    include_bing: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> SuggestResponse:
    # Both endpoints are unofficial and unauthenticated: they can change or rate-limit without notice.
    sources: dict[str, list[str]] = {"google": [], "bing": []}
    errors: dict[str, str] = {}
    with httpx.Client(timeout=10.0, headers={"User-Agent": USER_AGENT}, transport=transport) as client:
        try:
            g = client.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "firefox", "hl": language, "gl": country, "q": seed},
            )
            if g.status_code == 200:
                data = g.json()
                if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                    sources["google"] = [str(x).strip() for x in data[1] if str(x).strip()]
            else:
                errors["google"] = f"HTTP {g.status_code}"
        except Exception as exc:
            errors["google"] = type(exc).__name__

        if include_bing:
            try:
                b = client.get(
                    "https://api.bing.com/osjson.aspx",
                    params={"query": seed, "market": f"{language}-{country}"},
                )
                if b.status_code == 200:
                    data = b.json()
                    if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                        sources["bing"] = [str(x).strip() for x in data[1] if str(x).strip()]
                else:
                    errors["bing"] = f"HTTP {b.status_code}"
            except Exception as exc:
                errors["bing"] = type(exc).__name__

    seen: set[str] = set()
    merged: list[str] = []
    for item in sources["google"] + sources["bing"]:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            merged.append(item)

    return SuggestResponse(
        seed=seed, language=language, country=country, suggestions=merged, sources=sources, errors=errors
    )


@app.post("/crawl", response_model=CrawlResponse, dependencies=[Depends(require_token)])
def crawl_endpoint(req: CrawlRequest) -> CrawlResponse:
    try:
        return crawl_site_clean(
            str(req.url),
            max_pages=req.max_pages,
            max_depth=req.max_depth,
            same_domain_only=req.same_domain_only,
        )
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/suggest", response_model=SuggestResponse, dependencies=[Depends(require_token)])
def suggest_endpoint(req: SuggestRequest) -> SuggestResponse:
    return fetch_suggestions(
        req.seed, language=req.language, country=req.country, include_bing=req.include_bing
    )
