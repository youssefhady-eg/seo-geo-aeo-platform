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


def generate_llms_txt(domain: str, niche: str | None, items: list[ContentItem]) -> str:
    """Generates a clean llmstxt.org-compliant llms.txt grouped by asset type."""
    clean_domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    lines: list[str] = [f"# {clean_domain}"]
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
            if desc:
                lines.append(f"- [{title}]({it.url}): {desc[:180]}")
            else:
                lines.append(f"- [{title}]({it.url})")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def build_llms_txt_item(domain: str, niche: str | None, items: list[ContentItem]) -> ContentItem:
    clean_domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    body = generate_llms_txt(clean_domain, niche, items)
    return ContentItem(
        external_id="system_llms_txt",
        asset_type="page",
        language="en",
        url=f"https://{clean_domain}/llms.txt",
        slug="llms.txt",
        title=f"{clean_domain} llms.txt",
        meta_title=f"{clean_domain} llms.txt",
        meta_description=f"Auto-generated canonical llms.txt for {clean_domain}",
        body_text=body,
        in_stock=True,
    )
