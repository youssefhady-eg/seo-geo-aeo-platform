# --- adapters/wordpress/sync.py ---
from typing import Any
import httpx


def fetch_wp_posts_and_pages(wp_base_url: str, app_user: str, app_password: str) -> list[dict[str, Any]]:
    """Fetches WordPress posts and pages via /wp-json/wp/v2/."""
    base = wp_base_url.rstrip("/")
    auth = (app_user, app_password)
    out: list[dict[str, Any]] = []
    with httpx.Client(timeout=25.0, auth=auth) as client:
        for endpoint, asset_type in (("posts", "blog_post"), ("pages", "page")):
            resp = client.get(f"{base}/wp-json/wp/v2/{endpoint}", params={"per_page": 100, "status": "publish"})
            resp.raise_for_status()
            for row in resp.json():
                out.append({
                    "external_id": f"wp_{endpoint}_{row['id']}",
                    "asset_type": asset_type,
                    "language": "en",
                    "url": row.get("link"),
                    "slug": row.get("slug"),
                    "title": (row.get("title") or {}).get("rendered"),
                    "meta_title": (row.get("yoast_head_json") or {}).get("title") or (row.get("title") or {}).get("rendered"),
                    "meta_description": (row.get("yoast_head_json") or {}).get("description"),
                    "body_text": (row.get("content") or {}).get("rendered") or "",
                    "in_stock": True,
                    "featured_image_url": None,
                    "featured_image_alt": None,
                })
    return out