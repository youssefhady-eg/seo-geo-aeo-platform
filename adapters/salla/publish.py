# --- adapters/salla/publish.py ---
from typing import Any
import httpx


def publish_salla_product_seo(
    oauth_token: str,
    product_id: str,
    slug: str,
    title: str,
    description_html: str,
    meta_title: str,
    meta_description: str,
) -> dict[str, Any]:
    """Updates Salla product SEO/description via API or returns copy-ready package fallback."""
    headers = {"Authorization": f"Bearer {oauth_token}", "Content-Type": "application/json"}
    payload = {
        "name": title,
        "description": description_html,
        "seo": {"title": meta_title, "description": meta_description},
    }
    try:
        with httpx.Client(timeout=20.0, headers=headers) as client:
            resp = client.put(f"https://api.salla.dev/admin/v2/products/{product_id}", json=payload)
            resp.raise_for_status()
            return {"status": "published", "product_id": product_id}
    except Exception as exc:
        return {
            "status": "copy_ready",
            "fallback_reason": str(exc),
            "copy_ready_package": {
                "slug": slug,
                "title": title,
                "meta_title": meta_title,
                "meta_description": meta_description,
                "body_html": description_html,
            },
        }