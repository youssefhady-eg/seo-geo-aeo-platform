"""Canonical llms.txt generator for Site Brain synced sites."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from adapters.base import ContentItem

_SECTION_LABELS = {
    "page": "Core Pages",
    "blog_post": "Guides & Articles",
    "product": "Products",
    "collection": "Collections",
}
_SECTION_ORDER = ("page", "blog_post", "collection", "product")


def _canonical_host(domain: str, canonical_host: str | None = None) -> str:
    raw = (canonical_host or domain or "").strip().lower()
    raw = raw.removeprefix("https://").removeprefix("http://").rstrip("/")
    host = raw.split("/", 1)[0].strip(".")
    return host or raw


def _link(url: str, host: str) -> str:
    """Rewrites a stored URL onto the canonical origin so generated links do not redirect."""
    clean = (url or "").strip()
    if not clean:
        return f"https://{host}/"
    if clean.startswith("//"):
        clean = "https:" + clean
    if "://" not in clean:
        path = clean if clean.startswith("/") else "/" + clean
        return f"https://{host}{path}"
    scheme, _, rest = clean.partition("://")
    host_part, sep, path = rest.partition("/")
    path = "/" + path if sep else "/"
    return f"https://{host}{path}"


def generate_llms_txt(
    domain: str, niche: str | None, items: list[ContentItem], canonical_host: str | None = None
) -> str:
    """Generates a clean llmstxt.org-compliant llms.txt grouped by asset type.

    ``canonical_host`` (e.g. ``www.example.com`` when apex redirects there) is used for the
    title, canonical llms.txt URL and every listed link so the generated file never points at
    redirecting apex URLs.
    """
    host = _canonical_host(domain, canonical_host)
    lines: list[str] = [f"# {host}"]
    if niche and niche.strip():
        lines.append(f"> {niche.strip()}")
    lines.append("")

    grouped: dict[str, list[ContentItem]] = defaultdict(list)
    for item in items:
        if item.slug == "llms.txt" or item.url.rstrip("/").endswith("/llms.txt"):
            continue
        grouped[item.asset_type or "page"].append(item)

    for asset_type in _SECTION_ORDER:
        bucket = grouped.get(asset_type, [])
        if not bucket:
            continue
        lines.append(f"## {_SECTION_LABELS.get(asset_type, asset_type.title())}")
        for it in bucket[:30]:
            title = (it.title or it.slug or it.url).replace("\n", " ").strip()
            desc = (it.meta_description or "").replace("\n", " ").strip()
            link = _link(it.url, host)
            if desc:
                lines.append(f"- [{title}]({link}): {desc[:180]}")
            else:
                lines.append(f"- [{title}]({link})")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def build_llms_txt_item(
    domain: str, niche: str | None, items: list[ContentItem], canonical_host: str | None = None
) -> ContentItem:
    host = _canonical_host(domain, canonical_host)
    body = generate_llms_txt(domain, niche, items, canonical_host=canonical_host)
    return ContentItem(
        external_id="system_llms_txt",
        asset_type="page",
        language="en",
        url=f"https://{host}/llms.txt",
        slug="llms.txt",
        title=f"{host} llms.txt",
        meta_title=f"{host} llms.txt",
        meta_description=f"Auto-generated canonical llms.txt for {host}",
        body_text=body,
        in_stock=True,
    )
