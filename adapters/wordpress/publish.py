# --- adapters/wordpress/publish.py ---
from typing import Any
import httpx


def publish_wp_post(
    wp_base_url: str,
    app_user: str,
    app_password: str,
    title: str,
    slug: str,
    content_html: str,
    meta_title: str | None = None,
    meta_description: str | None = None,
    allow_update_post_id: int | None = None,
) -> dict[str, Any]:
    """Creates or updates a WordPress post idempotently by slug."""
    base = wp_base_url.rstrip("/")
    auth = (app_user, app_password)
    payload: dict[str, Any] = {
        "title": title,
        "slug": slug,
        "content": content_html,
        "status": "publish",
        "meta": {
            "rank_math_title": meta_title or title,
            "rank_math_description": meta_description or "",
        },
    }
    with httpx.Client(timeout=25.0, auth=auth) as client:
        existing = client.get(f"{base}/wp-json/wp/v2/posts", params={"slug": slug, "status": "any"})
        existing.raise_for_status()
        matches = existing.json()
        if matches:
            post_id = matches[0]["id"]
            if post_id != allow_update_post_id:
                raise ValueError(f"Slug '{slug}' already belongs to post {post_id}; refusing to overwrite it.")
            res = client.post(f"{base}/wp-json/wp/v2/posts/{post_id}", json=payload)
        else:
            res = client.post(f"{base}/wp-json/wp/v2/posts", json=payload)
        res.raise_for_status()
        data = res.json()
    return {
        "status": "published",
        "external_id": str(data.get("id")),
        "published_url": data.get("link"),
    }