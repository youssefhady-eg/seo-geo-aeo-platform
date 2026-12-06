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
    token = os.environ.get("WORKER_TOKEN", "")
    if len(token) < 24:
        raise HTTPException(503, "WORKER_TOKEN is missing or shorter than 24 characters")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


def _validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Only http/https URLs with a hostname are allowed")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host: {host}") from exc
    if not infos:
        raise ValueError(f"No IP addresses resolved for {host}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError(f"Refusing non-public IP address ({ip}) for {host}")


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
            _validate_public_url(current)
            resp = client.get(current)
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

    downloaded = trafilatura.bare_extraction(
        html, url=current, include_tables=True, include_links=True, favor_precision=True
    )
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