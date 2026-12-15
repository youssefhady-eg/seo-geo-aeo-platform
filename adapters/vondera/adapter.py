"""Vondera Storefront + MCP adapter implementing the worker Adapter contract."""
from __future__ import annotations

from typing import Any

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError
from adapters.custom.package_fallback import build_copy_ready_package
from adapters.vondera.publish_mcp import publish_via_vondera_mcp
from adapters.vondera.sync import fetch_vondera_catalog


class VonderaAdapter(Adapter):
    platform = "vondera"
    capabilities = Capabilities(sync=True, snapshot=False, publish=True, undo=False)
    external_id_prefix = "vondera_"

    def __init__(self, domain: str, credentials: dict[str, Any]) -> None:
        api_key = credentials.get("api_key") or credentials.get("access_token")
        if not api_key:
            raise PlatformError("Vondera credentials need api_key")
        self.domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.api_key = str(api_key)
        self.mcp_endpoint = str(credentials.get("mcp_endpoint") or "").strip()
        self.mcp_token = str(credentials.get("mcp_token") or "").strip()

    def sync(self) -> list[ContentItem]:
        try:
            rows = fetch_vondera_catalog(self.domain, self.api_key)
        except Exception as exc:
            raise PlatformError(f"Vondera sync failed: {type(exc).__name__}") from exc
        return [
            ContentItem(
                external_id=r["external_id"],
                asset_type=r.get("asset_type", "product"),
                language=r.get("language", "ar"),
                url=r["url"],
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
        if self.mcp_endpoint and self.mcp_token:
            res = publish_via_vondera_mcp(
                mcp_endpoint=self.mcp_endpoint,
                mcp_token=self.mcp_token,
                site_id=self.domain,
                slug=slug,
                title=draft["title"],
                content_html=draft["body_html"],
                meta_title=draft.get("meta_title"),
                meta_description=draft.get("meta_description"),
            )
            return {
                "external_id": f"vondera_mcp_{slug}",
                "published_url": res.get("published_url") or f"https://{self.domain}/{slug}",
                "seo_meta_applied": res.get("status") == "published",
                "package": res.get("copy_ready_package"),
            }
        pkg = build_copy_ready_package(draft)
        return {
            "external_id": f"vondera_pkg_{slug}",
            "published_url": f"https://{self.domain}/{slug}",
            "seo_meta_applied": False,
            "package": pkg,
        }
