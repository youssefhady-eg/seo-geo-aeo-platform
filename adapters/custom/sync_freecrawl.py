"""FreeCrawl sync adapter for custom or non-API storefronts."""

from typing import Any
import httpx


def crawl_custom_site(freecrawl_url: str, target_url: str, max_pages: int = 100) -> list[dict[str, Any]]:
    """Calls self-hosted FreeCrawl service to index pages for custom/non-API sites."""
    with httpx.Client(timeout=60.0) as client:
        resp = client.post(
            f"{freecrawl_url.rstrip('/')}/crawl",
            json={"url": target_url, "max_pages": max_pages},
        )
        resp.raise_for_status()
        pages = resp.json().get("pages", [])

    normalized: list[dict[str, Any]] = []
    for idx, pg in enumerate(pages):
        u = pg.get("url") or target_url
        slug = u.rstrip("/").split("/")[-1] or f"page-{idx}"
        normalized.append({
            "external_id": f"fc_{idx}_{slug}",
            "asset_type": "page",
            "language": pg.get("lang", "en"),
            "url": u,
            "slug": slug,
            "title": pg.get("title"),
            "meta_title": pg.get("title"),
            "meta_description": pg.get("meta_description"),
            "body_text": pg.get("text") or "",
            "in_stock": True,
            "featured_image_url": pg.get("og_image"),
            "featured_image_alt": pg.get("title"),
        })
    return normalized