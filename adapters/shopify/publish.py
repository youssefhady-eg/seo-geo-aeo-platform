"""Shopify Admin REST publisher adapter with slug/ID idempotency and SEO metafields."""

from typing import Any
import httpx


def find_existing_article_id(
    shop_domain: str,
    admin_access_token: str,
    blog_id: str,
    handle: str,
    api_version: str = "2026-01",
) -> str | None:
    """Checks existing articles in target blog by handle before creating to ensure idempotency."""
    url = f"https://{shop_domain.strip()}/admin/api/{api_version}/blogs/{blog_id}/articles.json"
    headers = {"X-Shopify-Access-Token": admin_access_token}
    with httpx.Client(timeout=20.0, headers=headers) as client:
        resp = client.get(url, params={"handle": handle, "limit": 5})
        resp.raise_for_status()
        articles = resp.json().get("articles", [])
        if articles:
            return str(articles[0]["id"])
    return None


def publish_shopify_article(
    shop_domain: str,
    admin_access_token: str,
    blog_id: str,
    title: str,
    handle: str,
    body_html: str,
    summary_html: str | None = None,
    meta_title: str | None = None,
    meta_description: str | None = None,
    existing_article_id: str | None = None,
    tags: str | None = None,
    image_src: str | None = None,
    image_alt: str | None = None,
    api_version: str = "2026-01",
) -> dict[str, Any]:
    """Creates or updates a Shopify blog article idempotently and applies SEO metafields."""
    headers = {
        "X-Shopify-Access-Token": admin_access_token,
        "Content-Type": "application/json",
    }
    article_payload: dict[str, Any] = {
        "title": title,
        "handle": handle,
        "body_html": body_html,
        "published": True,
    }
    if summary_html:
        article_payload["summary_html"] = summary_html
    if tags:
        article_payload["tags"] = tags
    if image_src:
        article_payload["image"] = {"src": image_src, "alt": image_alt or title}

    metafields: list[dict[str, str]] = []
    if meta_title:
        metafields.append({
            "namespace": "global",
            "key": "title_tag",
            "value": meta_title[:70],
            "type": "single_line_text_field",
        })
    if meta_description:
        metafields.append({
            "namespace": "global",
            "key": "description_tag",
            "value": meta_description[:320],
            "type": "single_line_text_field",
        })
    if metafields:
        article_payload["metafields"] = metafields

    existing_id = str(existing_article_id).strip() if existing_article_id else None
    if not existing_id:
        existing_id = find_existing_article_id(shop_domain, admin_access_token, blog_id, handle, api_version)

    with httpx.Client(timeout=25.0, headers=headers) as client:
        if existing_id:
            resp = client.put(
                f"https://{shop_domain.strip()}/admin/api/{api_version}/blogs/{blog_id}/articles/{existing_id}.json",
                json={"article": article_payload},
            )
        else:
            resp = client.post(
                f"https://{shop_domain.strip()}/admin/api/{api_version}/blogs/{blog_id}/articles.json",
                json={"article": article_payload},
            )
        resp.raise_for_status()
        art = resp.json().get("article", {})
        blog = client.get(f"https://{shop_domain.strip()}/admin/api/{api_version}/blogs/{blog_id}.json")
        blog.raise_for_status()
        blog_handle = blog.json()["blog"]["handle"]

    return {
        "status": "published",
        "external_id": str(art.get("id", existing_id or "")),
        "published_url": f"https://{shop_domain.strip()}/blogs/{blog_handle}/{art.get('handle', handle)}",
        "seo_meta_applied": bool(metafields),
    }
