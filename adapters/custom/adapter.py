"""Custom / headless / non-API site adapter (FreeCrawl + SSRF-safe HTTP sitemap/page fallback)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any
from urllib.parse import urljoin, urlparse

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError
from adapters.custom.package_fallback import build_copy_ready_package
from adapters.custom.sync_freecrawl import crawl_custom_site
from worker.safe_http import SafeResponse, SafeSession, SafeHTTPError
from worker.urls import apex_domain, normalize_domain, same_site_host

log = logging.getLogger("adapter.custom")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESC_RE = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']'
    r'|<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']description["\']',
    re.IGNORECASE | re.DOTALL,
)
_HREF_RE = re.compile(r'<a[^>]+href=["\']([^"\'#]+)["\']', re.IGNORECASE)
_HTML_LANG_RE = re.compile(r"<html\b[^>]*\blang\s*=\s*[\"']([A-Za-z-]+)[\"']", re.IGNORECASE)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z-]+)\s*=\s*["\']([^"\']*)["\']')
_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
_LOCALE_PATH_RE = re.compile(r"^/([a-z]{2})(?:[-_][a-z]{2})?(?=/|$)", re.IGNORECASE)
_TAG_RE = re.compile(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")
_SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".pdf", ".xml", ".json", ".zip")
_RETRY_BACKOFF_S = 1.0
_SITEMAP_DEPTH_LIMIT = 1
_MAX_CHILD_SITEMAPS = 25
_MAX_DISCOVERED_URLS = 5000
_PARTIAL_FAILURE_THRESHOLD = 0.10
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


def _extract_html_lang(html: str) -> str:
    m = _HTML_LANG_RE.search(html[:20000])
    if not m:
        return ""
    return m.group(1).strip().lower().split("-")[0][:2]


def _extract_hreflangs(html: str, base_url: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tag in _LINK_TAG_RE.findall(html[:120000]):
        attrs = {k.lower(): v.strip() for k, v in _ATTR_RE.findall(tag)}
        rel = (attrs.get("rel") or "").lower()
        if "alternate" not in rel or not attrs.get("hreflang") or not attrs.get("href"):
            continue
        lang = attrs["hreflang"].lower().split("-")[0][:2]
        out.setdefault(lang, urljoin(base_url, attrs["href"]))
    return out


def _extract_json_ld(html: str) -> list[Any]:
    blocks: list[Any] = []
    for raw in _LD_JSON_RE.findall(html):
        try:
            parsed = json.loads(raw.strip())
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            blocks.extend(parsed)
        elif isinstance(parsed, dict):
            blocks.append(parsed)
    return blocks


_ARCHIVE_PATH_RE = re.compile(r"/(category|tag|author)(/|$)|/page/\d+(/|$)", re.IGNORECASE)
_POST_TYPE_LD = {"blogposting", "article", "newsarticle", "liveblogposting"}


def _is_archive_url(url: str) -> bool:
    """True for taxonomy/archive URLs that must not be ingested as content pages."""
    path = urlparse(url).path or ""
    return bool(_ARCHIVE_PATH_RE.search(path))


def _collect_ld_types(blocks: list[Any]) -> set[str]:
    """Flattens @type values from JSON-LD blocks (handles @graph, lists and nested objects)."""
    types: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            t = node.get("@type")
            if isinstance(t, str):
                types.add(t.strip().lower())
            elif isinstance(t, list):
                for x in t:
                    if isinstance(x, str):
                        types.add(x.strip().lower())
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(blocks or [])
    return types


def _is_blog_index_path(path: str) -> bool:
    segments = [seg for seg in str(path or "").lower().strip("/").split("/") if seg]
    if not segments or segments[-1] not in ("blog", "articles"):
        return False
    if len(segments) == 1:
        return True
    return len(segments) == 2 and bool(re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", segments[0]))


def _classify_asset_type(url: str, json_ld_blocks: list[Any] | None = None, *, article_context: bool = False) -> str:
    """Grounded post-type classification: URL editorial segments OR JSON-LD post types.

    Bare blog/article indexes (/blog, /blog/, /en/blog, /articles) are pages, not posts.
    Flat permalinks (e.g. WordPress /%postname%/) carry BlogPosting/Article JSON-LD; using it
    prevents a resync from silently downgrading blog_post rows to page.
    """
    path = (urlparse(url).path or "").lower()
    if _is_blog_index_path(path):
        return "page"
    segments = [seg for seg in path.strip("/").split("/") if seg]
    if any(seg in ("blog", "post", "article", "articles", "guide") for seg in segments):
        return "blog_post"
    if article_context:
        return "blog_post"
    if _collect_ld_types(json_ld_blocks or []) & _POST_TYPE_LD:
        return "blog_post"
    return "page"


def _infer_language(html_lang: str, url: str, title: str, body_text: str) -> str:
    """<html lang> -> URL locale prefix -> body script ratio -> title script fallback."""
    if html_lang in ("ar", "en"):
        return html_lang
    path = urlparse(url).path or ""
    m = _LOCALE_PATH_RE.match(path)
    if m and m.group(1).lower() in ("ar", "en"):
        return m.group(1).lower()
    sample = (body_text or "")[:5000]
    ar = len(re.findall(r"[\u0600-\u06FF]", sample))
    la = len(re.findall(r"[A-Za-z]", sample))
    if ar or la:
        return "ar" if ar > la else "en"
    if re.search(r"[\u0600-\u06FF]", title or ""):
        return "ar"
    return "en"


def _paired_language_url(hreflangs: dict[str, str], own_lang: str) -> str | None:
    for lang, href in hreflangs.items():
        if lang in ("ar", "en") and lang != own_lang:
            return href
    return None


def _is_retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _fetch_with_retry(client: SafeSession, url: str) -> tuple[SafeResponse | None, str | None]:
    """SSRF-safe GET with one retry on transport errors, HTTP 429 or 5xx."""
    reason: str | None = None
    for attempt in range(2):
        try:
            resp = client.get(url)
            if not _is_retryable_status(resp.status_code):
                return resp, None
            reason = f"HTTP {resp.status_code}"
        except SafeHTTPError as exc:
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
    """Normalizes credentials prefix overrides into ('foo', 'bar/baz') form."""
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


_SITEMAP_STATUS_PRIORITY = ("ok", "soft_200_html", "parse_error", "fetch_error", "missing")


def _summarize_sitemap_status(statuses: list[str]) -> str:
    """Collapses per-sitemap attempt statuses into one health status for pruning safety."""
    for status in _SITEMAP_STATUS_PRIORITY:
        if status in statuses:
            return status
    return "missing"


class CustomAdapter(Adapter):
    platform = "custom"
    capabilities = Capabilities(sync=True, publish=True)
    external_id_prefix = "custom_"
    allow_delete_on_sync = True

    def __init__(self, domain: str, credentials: dict[str, Any] | None = None) -> None:
        clean = normalize_domain(domain, strip_www=False) or domain.strip().lower().rstrip("/")
        self.domain = clean
        self.base_url = f"https://{clean}"
        self.credentials = credentials or {}
        self.canonical_host = clean
        self._canonical_detected = False
        self._apex = apex_domain(clean)
        self.sitemap_status: str | None = None

    # -- canonical origin -------------------------------------------------
    def _canonical_origin(self) -> str:
        return f"https://{self.canonical_host}"

    def _detect_canonical_host(self, client: SafeSession) -> SafeResponse | None:
        """Follows the homepage redirects once and pins self.canonical_host to the final host."""
        home, err = _fetch_with_retry(client, self.base_url)
        if home is None:
            return None
        final_host = normalize_domain(home.url, strip_www=False)
        if final_host:
            self._canonical_detected = True
        if final_host and final_host != self.canonical_host:
            log.info("custom adapter: canonical host for %s is %s", self.domain, final_host)
            self.canonical_host = final_host
        return home

    def resolved_canonical_host(self) -> str | None:
        """Canonical host discovered from the homepage redirect chain (None when not detected)."""
        return self.canonical_host if self._canonical_detected else None

    def _collect_sitemap_urls(self, client: SafeSession, failures: list[str]) -> list[str]:
        """Robots.txt `Sitemap:` entries first (same-site only), else /sitemap.xml variants."""
        sitemaps: list[str] = []
        robots, err = _fetch_with_retry(client, f"{self._canonical_origin()}/robots.txt")
        if robots is not None and robots.status_code == 200:
            for line in robots.text.splitlines():
                m = re.match(r"^\s*sitemap\s*:\s*(\S+)", line, re.IGNORECASE)
                if not m:
                    continue
                candidate = m.group(1).strip()
                if not same_site_host(candidate, self.canonical_host):
                    failures.append(f"sitemap rejected (cross-host): {urlparse(candidate).hostname}")
                    continue
                if candidate not in sitemaps:
                    sitemaps.append(candidate)
        elif robots is not None and robots.status_code >= 400:
            failures.append(f"robots.txt HTTP {robots.status_code}")
        elif err:
            failures.append(f"robots.txt {err}")
        if not sitemaps:
            sitemaps = [f"{self._canonical_origin()}/sitemap.xml", f"{self._canonical_origin()}/sitemap_index.xml"]
        return sitemaps

    def _discover_urls(
        self,
        client: SafeSession,
        max_pages: int,
        failures: list[str] | None = None,
        homepage: SafeResponse | None = None,
    ) -> list[str]:
        failures = failures if failures is not None else []
        urls: list[str] = []
        seen_paths: set[str] = set()
        home_resp = homepage if homepage is not None else self._detect_canonical_host(client)
        origin_host = self.canonical_host

        def add(u: str) -> None:
            parsed = urlparse(u)
            if parsed.scheme not in ("http", "https"):
                return
            if not same_site_host(u, origin_host):
                return
            path = parsed.path.rstrip("/")
            if any(path.lower().endswith(ext) for ext in _SKIP_EXT):
                return
            if _is_archive_url(u):
                return
            if path in seen_paths:
                return
            seen_paths.add(path)
            urls.append(f"https://{origin_host}{path}")

        add(self.base_url)
        add(f"https://{origin_host}/")

        leaf_statuses: list[str] = []

        def consume_sitemap(sm_url: str, depth: int) -> None:
            if len(urls) >= _MAX_DISCOVERED_URLS:
                return
            if not same_site_host(sm_url, origin_host):
                failures.append(f"sitemap rejected (cross-host): {urlparse(sm_url).hostname}")
                leaf_statuses.append("fetch_error")
                return
            resp, err = _fetch_with_retry(client, sm_url)
            if resp is None:
                failures.append(f"sitemap {err}")
                leaf_statuses.append("fetch_error")
                return
            if resp.status_code >= 400:
                failures.append(f"sitemap HTTP {resp.status_code}")
                leaf_statuses.append("missing" if resp.status_code in (404, 410) else "fetch_error")
                return
            ctype = (resp.headers.get("content-type") or "").lower()
            body = resp.text or ""
            head = body[:200].lstrip().lower()
            if "text/html" in ctype or head.startswith("<!doctype html") or head.startswith("<html"):
                failures.append("sitemap soft-200 HTML")
                leaf_statuses.append("soft_200_html")
                return
            kind, locs = _parse_sitemap(body)
            if kind is None:
                failures.append("sitemap parse error")
                leaf_statuses.append("parse_error")
                return
            if kind == "sitemapindex":
                if depth >= _SITEMAP_DEPTH_LIMIT:
                    leaf_statuses.append("parse_error")
                    return
                before = len(leaf_statuses)
                for child in locs[:_MAX_CHILD_SITEMAPS]:
                    if not same_site_host(child, origin_host):
                        failures.append(f"child sitemap rejected (cross-host): {urlparse(child).hostname}")
                        leaf_statuses.append("fetch_error")
                        continue
                    consume_sitemap(child, depth + 1)
                if len(leaf_statuses) == before:
                    leaf_statuses.append("parse_error")
                return
            leaf_statuses.append("ok")
            for loc in locs:
                add(loc)
                if len(urls) >= _MAX_DISCOVERED_URLS:
                    return

        for sm_url in self._collect_sitemap_urls(client, failures):
            consume_sitemap(sm_url, 0)
            if len(urls) >= _MAX_DISCOVERED_URLS:
                break
        self.sitemap_status = _summarize_sitemap_status(leaf_statuses)

        # Fallback: extract internal links from the (already fetched) homepage.
        if len(urls) < max_pages:
            if home_resp is not None and home_resp.status_code == 200:
                base_for_links = home_resp.url if home_resp.url.endswith("/") else home_resp.url + "/"
                for href in _HREF_RE.findall(home_resp.text):
                    add(urljoin(base_for_links, href.strip()))
                    if len(urls) >= max_pages:
                        break
            elif home_resp is not None and home_resp.status_code >= 400:
                failures.append(f"homepage HTTP {home_resp.status_code}")
            elif home_resp is None:
                failures.append("homepage fetch failed")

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

        headers = {"User-Agent": "SEO-Audit-Bot/1.0"}
        items: list[ContentItem] = []
        failures: list[str] = []
        total = 0
        try:
            with SafeSession(timeout=20.0, headers=headers) as client:
                homepage = self._detect_canonical_host(client)
                urls = self._discover_urls(client, max_pages=max_pages, failures=failures, homepage=homepage)
                total = len(urls)
                for idx, u in enumerate(urls):
                    if _is_archive_url(u):
                        continue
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
                    html_lang = _extract_html_lang(html)
                    language = _infer_language(html_lang, u, title, body_text)
                    hreflangs = _extract_hreflangs(html, u)
                    paired = _paired_language_url(hreflangs, language)
                    json_ld_blocks = _extract_json_ld(html)
                    items.append(
                        ContentItem(
                            external_id=_make_ext_id(u),
                            asset_type=_classify_asset_type(u, json_ld_blocks),
                            language=language,
                            url=u,
                            slug=slug,
                            title=title[:300] if title else None,
                            meta_title=title[:300] if title else None,
                            meta_description=meta_desc[:500] if meta_desc else None,
                            body_text=body_text,
                            in_stock=True,
                            json_ld=json_ld_blocks or None,
                            paired_language_url=paired,
                        )
                    )
        except PlatformError:
            raise
        except Exception as exc:
            raise PlatformError(f"Custom HTTP sync failed for {self.domain}: {exc}") from exc

        if not items:
            summary = ", ".join(
                f"{count} x {reason}" for reason, count in Counter(failures).most_common()
            ) or "no URLs discovered"
            raise PlatformError(
                f"Custom sync returned 0 HTML pages for {self.domain} (0/{total} fetched: {summary})"
            )

        failed_pages = total - len(items)
        if total > 0 and failed_pages / total > _PARTIAL_FAILURE_THRESHOLD:
            summary = ", ".join(f"{count} x {reason}" for reason, count in Counter(failures).most_common())
            log.warning(
                "custom sync aborted for %s: %d/%d page fetches failed (>%.0f%%); existing Site Brain rows preserved",
                self.domain, failed_pages, total, _PARTIAL_FAILURE_THRESHOLD * 100,
            )
            raise PlatformError(
                f"Custom sync aborted for {self.domain}: {failed_pages}/{total} page fetches failed "
                f"(>10% threshold: {summary}). Existing Site Brain rows were not modified; retry the sync."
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