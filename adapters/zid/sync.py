"""Zid Merchant API catalog sync adapter."""

from typing import Any
import httpx


def fetch_zid_products(manager_token: str, access_token: str) -> list[dict[str, Any]]:
    """Fetches products from Zid Merchant API."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "X-Manager-Token": manager_token,
        "Accept": "application/json",
    }
    items: list[dict[str, Any]] = []
    with httpx.Client(timeout=25.0, headers=headers) as client:
        resp = client.get("https://api.zid.sa/v1/products/", params={"page_size": 100})
        resp.raise_for_status()
        for p in resp.json().get("products", []):
            slug = p.get("slug") or str(p.get("id"))
            items.append({
                "external_id": f"zid_prod_{p['id']}",
                "asset_type": "product",
                "language": "ar",
                "url": p.get("html_url") or "",
                "slug": slug,
                "title": p.get("name"),
                "meta_title": p.get("name"),
                "meta_description": p.get("short_description"),
                "body_text": p.get("description") or "",
                "in_stock": bool(p.get("is_in_stock", True)),
                "featured_image_url": (p.get("images") or [{}])[0].get("image_url") if p.get("images") else None,
                "featured_image_alt": p.get("name"),
            })
    return items