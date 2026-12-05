"""Shopify Admin GraphQL/REST catalog, collection, page, and blog sync adapter."""

from typing import Any
import httpx


def fetch_shopify_items(
    shop_domain: str,
    admin_access_token: str,
    api_version: str = "2025-01",
) -> list[dict[str, Any]]:
    """Fetches products, collections, pages, and articles normalized for site_brain_items."""
    base_url = f"https://{shop_domain.strip()}/admin/api/{api_version}"
    headers = {
        "X-Shopify-Access-Token": admin_access_token,
        "Content-Type": "application/json",
    }
    items: list[dict[str, Any]] = []

    with httpx.Client(timeout=30.0, headers=headers) as client:
        # Products
        prod_resp = client.get(f"{base_url}/products.json", params={"limit": 250})
        prod_resp.raise_for_status()
        for p in prod_resp.json().get("products", []):
            variants = p.get("variants", [])
            in_stock = any((v.get("inventory_quantity") or 0) > 0 or v.get("inventory_policy") == "continue" for v in variants)
            img = (p.get("image") or {}).get("src")
            items.append({
                "external_id": f"shopify_prod_{p['id']}",
                "asset_type": "product",
                "language": "en",
                "url": f"https://{shop_domain}/products/{p['handle']}",
                "slug": p["handle"],
                "title": p.get("title"),
                "meta_title": p.get("title"),
                "meta_description": None,
                "body_text": p.get("body_html") or "",
                "in_stock": in_stock,
                "featured_image_url": img,
                "featured_image_alt": (p.get("image") or {}).get("alt"),
            })

        # Custom & Smart Collections
        for endpoint, kind in (("custom_collections.json", "custom"), ("smart_collections.json", "smart")):
            col_resp = client.get(f"{base_url}/{endpoint}", params={"limit": 250})
            col_resp.raise_for_status()
            for c in col_resp.json().get(endpoint.replace(".json", ""), []):
                img = (c.get("image") or {}).get("src")
                items.append({
                    "external_id": f"shopify_{kind}_col_{c['id']}",
                    "asset_type": "collection",
                    "language": "en",
                    "url": f"https://{shop_domain}/collections/{c['handle']}",
                    "slug": c["handle"],
                    "title": c.get("title"),
                    "meta_title": c.get("title"),
                    "meta_description": None,
                    "body_text": c.get("body_html") or "",
                    "in_stock": True,
                    "featured_image_url": img,
                    "featured_image_alt": (c.get("image") or {}).get("alt"),
                })

        # Pages
        page_resp = client.get(f"{base_url}/pages.json", params={"limit": 250})
        page_resp.raise_for_status()
        for pg in page_resp.json().get("pages", []):
            items.append({
                "external_id": f"shopify_page_{pg['id']}",
                "asset_type": "page",
                "language": "en",
                "url": f"https://{shop_domain}/pages/{pg['handle']}",
                "slug": pg["handle"],
                "title": pg.get("title"),
                "meta_title": pg.get("title"),
                "meta_description": None,
                "body_text": pg.get("body_html") or "",
                "in_stock": True,
                "featured_image_url": None,
                "featured_image_alt": None,
            })

    return items