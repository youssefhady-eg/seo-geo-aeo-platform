"""Salla Merchant API v2 adapter implementing the worker Adapter contract."""
from __future__ import annotations

import re
from typing import Any

import httpx

from adapters.base import Adapter, Capabilities, ContentItem, NotSupported, PlatformError
from adapters.custom.package_fallback import build_copy_ready_package
from adapters.salla.publish import publish_salla_product_seo
from adapters.salla.sync import fetch_salla_products


class SallaAdapter(Adapter):
    platform = "salla"
    capabilities = Capabilities(sync=True, snapshot=True, publish=True, undo=True)
    external_id_prefix = "salla_"

    def __init__(self, domain: str, credentials: dict[str, Any]) -> None:
        token = credentials.get("oauth_token") or credentials.get("access_token")
        if not token:
            raise PlatformError("Salla credentials need oauth_token")
        self.domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.oauth_token = str(token)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.oauth_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def sync(self) -> list[ContentItem]:
        try:
            rows = fetch_salla_products(self.oauth_token)
        except Exception as exc:
            raise PlatformError(f"Salla sync failed: {type(exc).__name__}") from exc
        return [
            ContentItem(
                external_id=r["external_id"],
                asset_type=r.get("asset_type", "product"),
                language=r.get("language", "ar"),
                url=r.get("url") or f"https://{self.domain}/p/{r['slug']}",
                slug=r["slug"],
                title=r.get("title"),
                meta_title=r.get("meta_title"),
                meta_description=r.get("meta_description"),
                body_text=r.get("body_text") or "",
                in_stock=bool(r.get("in_stock", True)),
                featured_image_url=r.get("featured_image_url"),
                featured_image_alt=r.get("featured_image_alt"),
            )
            for r in rows
        ]

    def snapshot(self, external_id: str) -> dict[str, Any]:
        m = re.fullmatch(r"(?:salla_prod_)?(\d+)", str(external_id))
        if not m:
            raise NotSupported(f"salla: snapshot only supports products (got {external_id})")
        product_id = m.group(1)
        try:
            with httpx.Client(timeout=20.0, headers=self._headers()) as client:
                resp = client.get(f"https://api.salla.dev/admin/v2/products/{product_id}")
                resp.raise_for_status()
                p = resp.json().get("data", {})
        except Exception as exc:
            raise PlatformError(f"Salla snapshot failed: {type(exc).__name__}") from exc
        seo = p.get("seo") or {}
        return {
            "external_id": f"salla_prod_{product_id}",
            "action_type": "update",
            "url": (p.get("urls") or {}).get("customer") or f"https://{self.domain}/p/{product_id}",
            "slug": p.get("sku") or product_id,
            "prior_title": p.get("name"),
            "prior_meta_title": seo.get("title"),
            "prior_meta_description": seo.get("description"),
            "prior_body_html": p.get("description"),
        }

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        slug = (draft.get("slug") or "draft").strip("/")
        existing_id = str(draft.get("existing_external_id") or "")
        m = re.fullmatch(r"(?:salla_prod_)?(\d+)", existing_id)
        if m:
            product_id = m.group(1)
            res = publish_salla_product_seo(
                oauth_token=self.oauth_token,
                product_id=product_id,
                slug=slug,
                title=draft["title"],
                description_html=draft["body_html"],
                meta_title=draft.get("meta_title") or draft["title"],
                meta_description=draft.get("meta_description") or "",
            )
            return {
                "external_id": f"salla_prod_{product_id}",
                "published_url": f"https://{self.domain}/p/{product_id}",
                "seo_meta_applied": res.get("status") == "published",
                "package": res.get("copy_ready_package"),
            }
        pkg = build_copy_ready_package(draft)
        return {
            "external_id": f"salla_pkg_{slug}",
            "published_url": f"https://{self.domain}/{slug}",
            "seo_meta_applied": False,
            "package": pkg,
        }

    def undo(self, snapshot: dict[str, Any]) -> None:
        m = re.fullmatch(r"(?:salla_prod_)?(\d+)", str(snapshot.get("external_id") or ""))
        if not m or snapshot.get("action_type") == "create":
            raise NotSupported("salla: undo only supports product update snapshots")
        product_id = m.group(1)
        payload = {
            "name": snapshot.get("prior_title") or "",
            "description": snapshot.get("prior_body_html") or "",
            "seo": {
                "title": snapshot.get("prior_meta_title") or "",
                "description": snapshot.get("prior_meta_description") or "",
            },
        }
        try:
            with httpx.Client(timeout=20.0, headers=self._headers()) as client:
                resp = client.put(f"https://api.salla.dev/admin/v2/products/{product_id}", json=payload)
                resp.raise_for_status()
        except Exception as exc:
            raise PlatformError(f"Salla undo failed: {type(exc).__name__}") from exc
