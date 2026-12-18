"""Custom / headless / non-API site adapter (FreeCrawl + HTTP sitemap/page fallback & copy-ready package)."""
from __future__ import annotations

import hashlib
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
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
_RETRY_BACKOFF_S = 1.0
_SITEMAP_DEPTH_LIMIT = 1
_MAX_CHILD_SITEMAPS = 25
_MAX_DISCOVERED_URLS = 5000
_LOCALE_TIER_OFFSET = 10
_MID_DEPTH_TIER = 4
_TIER_1_SEGMENTS = frozenset({
    "pricing", "plans", "products", "services", "solutions", "features",
    "vs", "compare", "switch", "tools", "categories", "collections",
})
_TIER_2_SEGMENTS = frozenset({
    "blog", "blogs", "articles", "news", "guides", "resources", "case-studies", "learn",
})
_TIER_3_SEGMENTS = frozenset({
    "integrations", "apps", "plugins", "extensions", "ecosystem", "partners",
})
_TIER_5_SEGMENTS = frozenset({
    "help", "support", "docs", "faq", "kb", "privacy", "terms", "refund", "cookie", "cookies",
    "login", "signin", "signup", "sign-up", "register", "logout", "account", "delete-account",
    "unsubscribe", "legal", "changelog",
})
_LOCALE_MIRROR_RE = re.compile(r"^/([a-z]{2})(?:-[a-z]{2})?(?=/|$)")
# ISO 639-1 codes; guards the 2-letter locale regex from route slugs such as /vs.
_LOCALE_CODES = frozenset({
    "af", "am", "ar", "az", "be", "bg", "bn", "ca", "cs", "cy", "da", "de", "el", "en", "es",
    "et", "eu", "fa", "fi", "fr", "ga", "gl", "gu", "he", "hi", "hr", "hu", "hy", "id", "is",
    "it", "ja", "ka", "kk", "km", "kn", "ko", "lt", "lv", "mk", "ml", "mr", "ms", "my", "ne",
    "nl", "no", "pa", "pl", "pt", "ro", "ru", "si", "sk", "sl", "so", "sq", "sr", "sv", "sw",
    "ta", "te", "th", "tl", "tr", "uk", "ur", "uz", "vi", "zh",
})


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


def _is_retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _fetch_with_retry(client: httpx.Client, url: str) -> tuple[httpx.Response | None, str | None]:
    """GETs url, retrying once on transport errors, HTTP 429 or 5xx.

    Returns (response, None) for any non-retryable response, or (None, reason)
    when the request still failed after the retry.
    """
    reason: str | None = None
    for attempt in range(2):
        try:
            resp = client.get(url)
            if not _is_retryable_status(resp.status_code):
                return resp, None
            reason = f"HTTP {resp.status_code}"
        except httpx.TransportError as exc:
            reason = type(exc).__name__
        except Exception as exc:
            return None, type(exc).__name__
        if attempt == 0:
            time.sleep(_RETRY_BACKOFF_S)
    return None, reason


def _parse_sitemap(text: str) -> tuple[str | None, list[str]]:
    """Returns ("sitemapindex" | "urlset", [locs]) or (None, []) for invalid XML."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None, []
    kind = "sitemapindex" if root.tag.rsplit("}", 1)[-1].lower() == "sitemapindex" else "urlset"
    locs = [
        el.text.strip()
        for el in root.iter()
        if el.tag.rsplit("}", 1)[-1].lower() == "loc" and el.text and el.text.strip()
    ]
    return kind, locs


def _as_prefix_list(value: Any) -> tuple[str, ...]:
    """Normalizes credentials prefix overrides into ('/foo', '/bar/baz') form."""
    if not value:
        return ()
    items = value.split(",") if isinstance(value, str) else list(value) if isinstance(value, (list, tuple, set)) else []
    return tuple(item for item in (str(v).strip().strip("/").lower() for v in items) if item)


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        candidate = f"/{prefix}"
        if path == candidate or path.startswith(candidate + "/"):
            return True
    return False


def _url_priority_tier(
    url: str,
    include_locale_mirrors_first: bool = False,
    priority_prefixes: tuple[str, ...] = (),
    deprioritize_prefixes: tuple[str, ...] = (),
) -> int:
    """Sort key (lower = fetched first) for sitemap URL selection.

    Tier 0 root/core (depth <= 1, excluding legal/utility), 1 commercial hubs
    (/pricing, /products, /vs, /tools...), 2 editorial (/blog, /news...),
    3 ecosystem (/integrations, /apps...), 4 other mid-depth pages,
    5 support/docs/legal/utility. Locale mirrors (/en/..., /fr-ca/...) get a +10 tier
    offset so primary-language pages are fetched first unless
    include_locale_mirrors_first is set. Per-site overrides:
    credentials["priority_prefixes"] -> tier 1, credentials["deprioritize_prefixes"] -> tier 5.
    """
    path = (urlparse(url).path or "/").lower()
    offset = 0
    mirror = _LOCALE_MIRROR_RE.match(path)
    if mirror and mirror.group(1) in _LOCALE_CODES:
        if not include_locale_mirrors_first:
            offset = _LOCALE_TIER_OFFSET
        path = path[mirror.end():] or "/"
    path = path.rstrip("/") or "/"

    if _matches_prefix(path, deprioritize_prefixes):
        tier = 5
    elif _matches_prefix(path, priority_prefixes):
        tier = 1
    else:
        segments = [s for s in path.split("/") if s]
        first = segments[0] if segments else ""
        if first in _TIER_1_SEGMENTS:
            tier = 1
        elif first in _TIER_2_SEGMENTS:
            tier = 2
        elif first in _TIER_3_SEGMENTS:
            tier = 3
        elif first in _TIER_5_SEGMENTS:
            tier = 5
        elif len(segments) <= 1:
            tier = 0
        else:
            tier = _MID_DEPTH_TIER
    return tier + offset


class CustomAdapter(Adapter):
    platform = "custom"
    capabilities = Capabilities(sync=True, publish=True)
    external_id_prefix = "custom_"

    def __init__(self, domain: str, credentials: dict[str, Any] | None = None) -> None:
        clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.domain = clean
        self.base_url = f"https://{clean}"
        self.credentials = credentials or {}

    def _collect_sitemap_urls(self, client: httpx.Client, failures: list[str]) -> list[str]:
        """Robots.txt `Sitemap:` entries first, else /sitemap.xml and /sitemap_index.xml."""
        sitemaps: list[str] = []
        robots, err = _fetch_with_retry(client, f"{self.base_url}/robots.txt")
        if robots is not None and robots.status_code == 200:
            for line in robots.text.splitlines():
                m = re.match(r"^\s*sitemap\s*:\s*(\S+)", line, re.IGNORECASE)
                if m and m.group(1) not in sitemaps:
                    sitemaps.append(m.group(1))
        elif robots is not None and robots.status_code >= 400:
            failures.append(f"robots.txt HTTP {robots.status_code}")
        elif err:
            failures.append(f"robots.txt {err}")
        if not sitemaps:
            sitemaps = [f"{self.base_url}/sitemap.xml", f"{self.base_url}/sitemap_index.xml"]
        return sitemaps

    def _discover_urls(
        self, client: httpx.Client, max_pages: int, failures: list[str] | None = None
    ) -> list[str]:
        failures = failures if failures is not None else []
        urls: list[str] = []
        seen_paths: set[str] = set()
        own = self.domain.removeprefix("www.")

        def add(u: str) -> None:
            parsed = urlparse(u)
            if parsed.scheme not in ("http", "https"):
                return
            # Normalize www.<apex> to <apex> so apex and www never dedupe/duplicate separately.
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if host != own:
                return
            path = parsed.path.rstrip("/")
            if any(path.lower().endswith(ext) for ext in _SKIP_EXT):
                return
            if path in seen_paths:
                return
            seen_paths.add(path)
            urls.append(f"{parsed.scheme}://{own}{path}")

        add(self.base_url)

        def consume_sitemap(sm_url: str, depth: int) -> None:
            if len(urls) >= _MAX_DISCOVERED_URLS:
                return
            resp, err = _fetch_with_retry(client, sm_url)
            if resp is None:
                failures.append(f"sitemap {err}")
                return
            if resp.status_code >= 400:
                failures.append(f"sitemap HTTP {resp.status_code}")
                return
            kind, locs = _parse_sitemap(resp.text)
            if kind is None:
                failures.append("sitemap parse error")
                return
            if kind == "sitemapindex":
                if depth >= _SITEMAP_DEPTH_LIMIT:
                    return
                for child in locs[:_MAX_CHILD_SITEMAPS]:
                    consume_sitemap(child, depth + 1)
                return
            for loc in locs:
                add(loc)
                if len(urls) >= _MAX_DISCOVERED_URLS:
                    return

        for sm_url in self._collect_sitemap_urls(client, failures):
            consume_sitemap(sm_url, 0)
            if len(urls) >= _MAX_DISCOVERED_URLS:
                break

        # Fallback: extract internal links from homepage
        if len(urls) < max_pages:
            home, err = _fetch_with_retry(client, self.base_url)
            if home is not None and home.status_code == 200:
                for href in _HREF_RE.findall(home.text):
                    add(urljoin(self.base_url + "/", href.strip()))
                    if len(urls) >= max_pages:
                        break
            elif home is not None and home.status_code >= 400:
                failures.append(f"homepage HTTP {home.status_code}")
            elif err:
                failures.append(f"homepage {err}")

        include_locale_mirrors_first = bool(self.credentials.get("include_locale_mirrors_first"))
        priority_prefixes = _as_prefix_list(self.credentials.get("priority_prefixes"))
        deprioritize_prefixes = _as_prefix_list(self.credentials.get("deprioritize_prefixes"))
        urls.sort(
            key=lambda u: _url_priority_tier(
                u, include_locale_mirrors_first, priority_prefixes, deprioritize_prefixes
            )
        )
        return urls[:max_pages]

    def sync(self) -> list[ContentItem]:
        max_pages = int(self.credentials.get("max_pages") or 160)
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
        failures: list[str] = []
        total = 0
        try:
            with httpx.Client(timeout=20.0, follow_redirects=True, headers=headers) as client:
                urls = self._discover_urls(client, max_pages=max_pages, failures=failures)
                total = len(urls)
                for idx, u in enumerate(urls):
                    resp, err = _fetch_with_retry(client, u)
                    if resp is None:
                        failures.append(err or "FetchError")
                        continue
                    if resp.status_code >= 400:
                        failures.append(f"HTTP {resp.status_code}")
                        continue
                    content_type = resp.headers.get("content-type", "")
                    if "text/html" not in content_type:
                        failures.append(f"non-html {content_type.split(';')[0].strip() or 'unknown'}")
                        continue
                    html = resp.text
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
            summary = ", ".join(
                f"{count} x {reason}" for reason, count in Counter(failures).most_common()
            ) or "no URLs discovered"
            raise PlatformError(
                f"Custom sync returned 0 HTML pages for {self.domain} (0/{total} fetched: {summary})"
            )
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
