"""Custom / headless / non-API site adapter (FreeCrawl + HTTP sitemap/page fallback & copy-ready package)."""
from __future__ import annotations

import hashlib
import os
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError
from adapters.custom.package_fallback import build_copy_ready_package
from adapters.custom.sync_freecrawl import crawl_custom_site

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']'
    r'|<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']description["\']',
    re.IGNORECASE | re.DOTALL,
)
_HREF_RE = re.compile(r'<a[^>]+href=["\']([^"\'#]+)["\']', re.IGNORECASE)
_TAG_RE = re.compile(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")
_SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".pdf", ".xml", ".json", ".zip")


def _clean_text(html: str) -> str:
    try:
        import trafilatura  # type: ignore

        extracted = trafilatura.extract(html, include_comments=False, include_tables=True)
        if extracted and len(extracted.strip()) >= 40:
            return extracted.strip()
    except Exception:
        pass
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", html)).strip()


def _slug_from_url(url: str, fallback: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return "home"
    slug = re.sub(r"[^a-z0-9\-_/]+", "-", path.lower()).strip("-/")
    return (slug.split("/")[-1] or fallback)[:80]


def _make_ext_id(url: str) -> str:
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    return f"custom_{digest}"


class CustomAdapter(Adapter):
    platform = "custom"
    capabilities = Capabilities(sync=True, publish=True)
    external_id_prefix = "custom_"

    def __init__(self, domain: str, credentials: dict[str, Any] | None = None) -> None:
        clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.domain = clean
        self.base_url = f"https://{clean}"
        self.credentials = credentials or {}

    def _discover_urls(self, client: httpx.Client, max_pages: int) -> list[str]:
        urls: list[str] = []
        seen: set[str] = set()

        def add(u: str) -> None:
            parsed = urlparse(u)
            if parsed.scheme not in ("http", "https"):
                return
            host = (parsed.hostname or "").lower().removeprefix("www.")
            own = self.domain.removeprefix("www.")
            if host != own:
                return
            if any(parsed.path.lower().endswith(ext) for ext in _SKIP_EXT):
                return
            norm = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/") or self.base_url
            if norm not in seen:
                seen.add(norm)
                urls.append(norm)

        add(self.base_url)

        # 1. Try sitemap.xml
        try:
            sm = client.get(f"{self.base_url}/sitemap.xml")
            if sm.status_code == 200 and "<loc>" in sm.text:
                root = ET.fromstring(sm.text)
                for loc in root.iter():
                    if loc.tag.endswith("loc") and loc.text:
                        add(loc.text.strip())
                        if len(urls) >= max_pages:
                            return urls
        except Exception:
            pass

        # 2. Fallback: extract internal links from homepage
        if len(urls) < max_pages:
            try:
                home = client.get(self.base_url)
                if home.status_code == 200:
                    for href in _HREF_RE.findall(home.text):
                        add(urljoin(self.base_url + "/", href.strip()))
                        if len(urls) >= max_pages:
                            break
            except Exception:
                pass

        return urls[:max_pages]

    def sync(self) -> list[ContentItem]:
        max_pages = int(self.credentials.get("max_pages") or 25)
        freecrawl_url = self.credentials.get("freecrawl_url") or os.environ.get("FREECRAWL_URL", "")
        if freecrawl_url:
            try:
                rows = crawl_custom_site(freecrawl_url, self.base_url, max_pages=max_pages)
                return [
                    ContentItem(
                        external_id=f"{self.external_id_prefix}{r['external_id'].removeprefix(self.external_id_prefix)}",
                        asset_type=r.get("asset_type", "page"),
                        language=r.get("language", "en"),
                        url=r["url"],
                        slug=r["slug"],
                        title=r.get("title"),
                        meta_title=r.get("meta_title"),
                        meta_description=r.get("meta_description"),
                        body_text=r.get("body_text") or "",
                        in_stock=bool(r.get("in_stock", True)),
                        featured_image_url=r.get("featured_image_url"),
                        featured_image_alt=r.get("featured_image_alt"),
                    )
                    for r in rows
                ]
            except Exception as exc:
                raise PlatformError(f"FreeCrawl sync failed for {self.domain}: {exc}") from exc

        headers = {"User-Agent": "BoostRankBot/1.0 (+https://boostrank.net)"}
        items: list[ContentItem] = []
        try:
            with httpx.Client(timeout=20.0, follow_redirects=True, headers=headers) as client:
                urls = self._discover_urls(client, max_pages=max_pages)
                for idx, u in enumerate(urls):
                    try:
                        resp = client.get(u)
                        if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
                            continue
                        html = resp.text
                    except Exception:
                        continue
                    title_m = _TITLE_RE.search(html)
                    title = _WS_RE.sub(" ", title_m.group(1)).strip() if title_m else self.domain
                    desc_m = _META_DESC_RE.search(html)
                    meta_desc = ((desc_m.group(1) or desc_m.group(2) or "").strip() if desc_m else None)
                    body_text = _clean_text(html)[:12000]
                    slug = _slug_from_url(u, f"page-{idx}")
                    is_blog = any(seg in urlparse(u).path.lower() for seg in ("/blog", "/post", "/article", "/guide"))
                    items.append(
                        ContentItem(
                            external_id=_make_ext_id(u),
                            asset_type="blog_post" if is_blog else "page",
                            language="ar" if re.search(r"[\u0600-\u06FF]", title or "") else "en",
                            url=u,
                            slug=slug,
                            title=title[:300] if title else None,
                            meta_title=title[:300] if title else None,
                            meta_description=meta_desc[:500] if meta_desc else None,
                            body_text=body_text,
                            in_stock=True,
                        )
                    )
        except Exception as exc:
            raise PlatformError(f"Custom HTTP sync failed for {self.domain}: {exc}") from exc

        if not items:
            raise PlatformError(f"Custom sync returned 0 HTML pages for {self.domain}")
        return items

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        slug = (draft.get("slug") or "draft").strip("/")
        package = build_copy_ready_package(draft)
        return {
            "external_id": f"custom_pkg_{slug}",
            "published_url": f"{self.base_url}/{slug}",
            "seo_meta_applied": True,
            "package": package,
        }
