"""Zid Merchant API adapter implementing the worker Adapter contract."""
from __future__ import annotations

from typing import Any

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError
from adapters.zid.publish import publish_zid_or_fallback
from adapters.zid.sync import fetch_zid_products


class ZidAdapter(Adapter):
    platform = "zid"
    capabilities = Capabilities(sync=True, snapshot=False, publish=True, undo=False)
    external_id_prefix = "zid_"

    def __init__(self, domain: str, credentials: dict[str, Any]) -> None:
        manager_token = credentials.get("manager_token")
        access_token = credentials.get("access_token")
        if not manager_token or not access_token:
            raise PlatformError("Zid credentials need manager_token and access_token")
        self.domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.manager_token = str(manager_token)
        self.access_token = str(access_token)

    def sync(self) -> list[ContentItem]:
        try:
            rows = fetch_zid_products(self.manager_token, self.access_token)
        except Exception as exc:
            raise PlatformError(f"Zid sync failed: {type(exc).__name__}") from exc
        return [
            ContentItem(
                external_id=r["external_id"],
                asset_type=r.get("asset_type", "product"),
                language=r.get("language", "ar"),
                url=r.get("url") or f"https://{self.domain}/products/{r['slug']}",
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

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        slug = (draft.get("slug") or "draft").strip("/")
        res = publish_zid_or_fallback(
            slug=slug,
            title=draft["title"],
            body_html=draft["body_html"],
            meta_title=draft.get("meta_title") or draft["title"],
            meta_description=draft.get("meta_description") or "",
        )
        return {
            "external_id": f"zid_pkg_{slug}",
            "published_url": f"https://{self.domain}/{slug}",
            "seo_meta_applied": False,
            "package": res.get("copy_ready_package"),
        }
