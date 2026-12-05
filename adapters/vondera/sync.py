"""Vondera Storefront API sync adapter (production.api.vondera.app)."""

from typing import Any
import httpx

VONDERA_API_BASE = "https://production.api.vondera.app"


def fetch_vondera_catalog(store_domain: str, api_key: str) -> list[dict[str, Any]]:
    """Fetches products and store entries from Vondera Storefront API."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "x-store-domain": store_domain,
        "Content-Type": "application/json",
    }
    items: list[dict[str, Any]] = []
    with httpx.Client(timeout=25.0, headers=headers) as client:
        resp = client.get(f"{VONDERA_API_BASE}/storefront/products", params={"limit": 200})
        resp.raise_for_status()
        data = resp.json()
        products = data.get("data") if isinstance(data, dict) else data
        if isinstance(products, list):
            for p in products:
                slug = p.get("slug") or str(p.get("id", ""))
                stock = p.get("stock")
                in_stock = True if stock is None else (int(stock) > 0)
                items.append({
                    "external_id": f"vondera_prod_{p.get('id', slug)}",
                    "asset_type": "product",
                    "language": "ar",
                    "url": p.get("url") or f"https://{store_domain}/products/{slug}",
                    "slug": slug,
                    "title": p.get("name") or p.get("title"),
                    "meta_title": p.get("metaTitle") or p.get("name"),
                    "meta_description": p.get("metaDescription"),
                    "body_text": p.get("description") or "",
                    "in_stock": in_stock,
                    "featured_image_url": p.get("image") or p.get("thumbnail"),
                    "featured_image_alt": p.get("name"),
                })
    return items