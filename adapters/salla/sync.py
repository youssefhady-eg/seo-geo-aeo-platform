# --- adapters/salla/sync.py ---
from typing import Any
import httpx


def fetch_salla_products(oauth_token: str) -> list[dict[str, Any]]:
    """Fetches products from Salla Merchant API v2."""
    headers = {"Authorization": f"Bearer {oauth_token}", "Accept": "application/json"}
    items: list[dict[str, Any]] = []
    with httpx.Client(timeout=25.0, headers=headers) as client:
        resp = client.get("https://api.salla.dev/admin/v2/products", params={"per_page": 100})
        resp.raise_for_status()
        for p in resp.json().get("data", []):
            slug = p.get("sku") or str(p.get("id"))
            img = ((p.get("main_image") or {}).get("url")) if isinstance(p.get("main_image"), dict) else p.get("main_image")
            items.append({
                "external_id": f"salla_prod_{p['id']}",
                "asset_type": "product",
                "language": "ar",
                "url": (p.get("urls") or {}).get("customer") or p.get("url") or "",
                "slug": slug,
                "title": p.get("name"),
                "meta_title": ((p.get("seo") or {}).get("title")) or p.get("name"),
                "meta_description": ((p.get("seo") or {}).get("description")),
                "body_text": p.get("description") or "",
                "in_stock": (p.get("quantity") or 0) > 0,
                "featured_image_url": img,
                "featured_image_alt": p.get("name"),
            })
    return items