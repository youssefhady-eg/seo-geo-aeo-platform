"""Internal content extractor with SSRF protection (global IPs only, redirect re-validation)."""
from __future__ import annotations

import hmac
import ipaddress
import os
import socket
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
        if not ip.is_global:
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


def extract_url_clean(
    url: str, max_chars: int = 12000, transport: httpx.BaseTransport | None = None
) -> ExtractResponse:
    current = url
    with httpx.Client(
        timeout=20.0, follow_redirects=False, headers={"User-Agent": USER_AGENT}, transport=transport
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            host, ip, port = _resolve_public(current)
            parsed = urlparse(current)
            # Connect to the vetted IP; keep the original Host header and TLS server name so
            # virtual hosting and certificate checks still work.
            default_port = 443 if parsed.scheme == "https" else 80
            resp = client.get(
                httpx.URL(current).copy_with(host=ip),
                headers={"Host": host if port == default_port else f"{host}:{port}"},
                extensions={"sni_hostname": host},
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise ValueError(f"Redirect HTTP {resp.status_code} without Location")
                current = urljoin(current, loc)
                continue
            resp.raise_for_status()
            if len(resp.content) > MAX_BYTES:
                raise ValueError("Response exceeds 5 MB limit")
            html = resp.text
            break
        else:
            raise ValueError("Too many redirects")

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


# --- Open-Source Crawlee (/crawl) & Free Autocomplete (/suggest) ---
import tempfile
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


async def crawl_site_clean(
    url: str, max_pages: int = 10, max_depth: int = 1, same_domain_only: bool = True
) -> CrawlResponse:
    from crawlee.configuration import Configuration
    from crawlee.crawlers import BeautifulSoupCrawler, BeautifulSoupCrawlingContext

    seed_host, _, _ = _resolve_public(url)
    pages: list[CrawledPage] = []

    with tempfile.TemporaryDirectory(prefix="crawlee_") as tmpdir:
        config = Configuration(storage_dir=tmpdir, purge_on_start=True)
        crawler = BeautifulSoupCrawler(
            configuration=config,
            max_requests_per_crawl=max_pages,
            max_crawl_depth=max_depth,
            use_session_pool=False,
        )

        @crawler.router.default_handler
        async def handle_page(context: BeautifulSoupCrawlingContext) -> None:
            cur_url = context.request.loaded_url or context.request.url
            try:
                _resolve_public(cur_url)
            except ValueError:
                return
            soup = context.soup
            title = soup.title.get_text(" ", strip=True) if soup.title else None
            meta_tag = soup.find("meta", attrs={"name": lambda v: v and v.lower() == "description"})
            meta_desc = meta_tag.get("content", "").strip() if meta_tag and meta_tag.get("content") else None
            h1_tag = soup.find("h1")
            h1 = h1_tag.get_text(" ", strip=True) if h1_tag else None
            text = soup.get_text(" ", strip=True)
            words = len(text.split()) if text else 0

            internal = 0
            external = 0
            for a in soup.find_all("a", href=True):
                href = urljoin(cur_url, a["href"])
                hp = urlparse(href)
                if hp.scheme not in ("http", "https"):
                    continue
                if hp.hostname == seed_host:
                    internal += 1
                else:
                    external += 1

            has_json_ld = bool(soup.find("script", attrs={"type": "application/ld+json"}))
            pages.append(
                CrawledPage(
                    url=cur_url,
                    title=title,
                    meta_description=meta_desc,
                    h1=h1,
                    word_count=words,
                    internal_links=internal,
                    external_links=external,
                    has_json_ld=has_json_ld,
                )
            )
            if max_depth > 0:
                await context.enqueue_links(strategy="same-hostname" if same_domain_only else "all")

        await crawler.run([url])

    return CrawlResponse(seed_url=url, pages_crawled=len(pages), pages=pages)


def fetch_suggestions(
    seed: str,
    language: str = "en",
    country: str = "us",
    include_bing: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> SuggestResponse:
    sources: dict[str, list[str]] = {"google": [], "bing": []}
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
        except Exception:
            pass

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
            except Exception:
                pass

    seen: set[str] = set()
    merged: list[str] = []
    for item in sources["google"] + sources["bing"]:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            merged.append(item)

    return SuggestResponse(
        seed=seed, language=language, country=country, suggestions=merged, sources=sources
    )


@app.post("/crawl", response_model=CrawlResponse, dependencies=[Depends(require_token)])
async def crawl_endpoint(req: CrawlRequest) -> CrawlResponse:
    try:
        return await crawl_site_clean(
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
