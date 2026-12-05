"""Lightweight FastAPI service + client helper for clean competitor article extraction (Trafilatura)."""

from typing import Optional
import httpx
import trafilatura
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, HttpUrl

app = FastAPI(title="SEO Content Extractor", version="1.0.0")

USER_AGENT = "Mozilla/5.0 (compatible; SEOSiteBrainBot/1.0; +https://example.com/bot)"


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


def extract_url_clean(url: str, max_chars: int = 12000) -> ExtractResponse:
    with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        resp = client.get(url)
        resp.raise_for_status()
        html = resp.text

    downloaded = trafilatura.bare_extraction(
        html,
        url=url,
        include_tables=True,
        include_links=True,
        favor_precision=True,
    )
    if not downloaded or not downloaded.get("text"):
        raise ValueError(f"No extractable main content at {url}")

    clean_text = downloaded["text"][:max_chars]
    return ExtractResponse(
        url=url,
        title=downloaded.get("title"),
        author=downloaded.get("author"),
        date=downloaded.get("date"),
        text=clean_text,
        word_count=len(clean_text.split()),
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/extract", response_model=ExtractResponse)
def extract_endpoint(req: ExtractRequest) -> ExtractResponse:
    try:
        return extract_url_clean(str(req.url), req.max_chars)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc