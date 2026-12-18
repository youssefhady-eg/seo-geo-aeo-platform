"""Shopify Admin REST adapter implementing the worker Adapter contract."""
from __future__ import annotations

import re
from typing import Any

import httpx

from adapters.base import Adapter, Capabilities, ContentItem, NotSupported, PlatformError
from adapters.shopify.publish import publish_shopify_article
from adapters.shopify.sync import fetch_shopify_items


class ShopifyAdapter(Adapter):
    platform = "shopify"
    capabilities = Capabilities(sync=True, snapshot=True, publish=True, undo=True)
    external_id_prefix = "shopify_"

    def __init__(self, domain: str, credentials: dict[str, Any]) -> None:
        token = credentials.get("admin_access_token") or credentials.get("access_token")
        if not token:
            raise PlatformError("Shopify credentials need admin_access_token")
        clean_domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
        self.shop_domain = (credentials.get("shop_domain") or clean_domain).strip().lower()
        self.admin_access_token = str(token)
        self.blog_id = str(credentials.get("blog_id") or "").strip()
        self.api_version = str(credentials.get("api_version") or "2026-01").strip()

    def _headers(self) -> dict[str, str]:
        return {
            "X-Shopify-Access-Token": self.admin_access_token,
            "Content-Type": "application/json",
        }

    def _resolve_blog_id(self) -> str:
        if self.blog_id:
            return self.blog_id
        url = f"https://{self.shop_domain}/admin/api/{self.api_version}/blogs.json"
        try:
            with httpx.Client(timeout=20.0, headers=self._headers()) as client:
                resp = client.get(url, params={"limit": 5})
                resp.raise_for_status()
                blogs = resp.json().get("blogs", [])
                if not blogs:
                    raise PlatformError(f"Shopify store {self.shop_domain} has no blogs configured")
                self.blog_id = str(blogs[0]["id"])
                return self.blog_id
        except PlatformError:
            raise
        except Exception as exc:
            raise PlatformError(f"Shopify blog lookup failed: {type(exc).__name__}") from exc

    def sync(self) -> list[ContentItem]:
        try:
            rows = fetch_shopify_items(self.shop_domain, self.admin_access_token, self.api_version)
        except Exception as exc:
            raise PlatformError(f"Shopify sync failed: {type(exc).__name__}") from exc
        return [
            ContentItem(
                external_id=r["external_id"],
                asset_type=r.get("asset_type", "page"),
                language=r.get("language", "en"),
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

    def snapshot(self, external_id: str) -> dict[str, Any]:
        m = re.fullmatch(r"(?:shopify_article_)?(\d+)", str(external_id))
        if not m:
            raise NotSupported(f"shopify: snapshot only supports blog articles (got {external_id})")
        article_id = m.group(1)
        blog_id = self._resolve_blog_id()
        url = f"https://{self.shop_domain}/admin/api/{self.api_version}/blogs/{blog_id}/articles/{article_id}.json"
        try:
            with httpx.Client(timeout=20.0, headers=self._headers()) as client:
                resp = client.get(url)
                resp.raise_for_status()
                art = resp.json().get("article", {})
        except Exception as exc:
            raise PlatformError(f"Shopify snapshot failed: {type(exc).__name__}") from exc
        return {
            "external_id": f"shopify_article_{article_id}",
            "action_type": "update",
            "url": f"https://{self.shop_domain}/blogs/{blog_id}/{art.get('handle', '')}",
            "slug": art.get("handle", ""),
            "prior_title": art.get("title"),
            "prior_body_html": art.get("body_html"),
        }

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        blog_id = self._resolve_blog_id()
        try:
            ext_raw = str(draft.get("existing_external_id") or "")
            m_ext = re.fullmatch(r"(?:shopify_article_)?(\d+)", ext_raw)
            existing_article_id = m_ext.group(1) if m_ext else None
            res = publish_shopify_article(
                shop_domain=self.shop_domain,
                admin_access_token=self.admin_access_token,
                blog_id=blog_id,
                title=draft["title"],
                handle=draft["slug"],
                body_html=draft["body_html"],
                meta_title=draft.get("meta_title"),
                meta_description=draft.get("meta_description"),
                existing_article_id=existing_article_id,
                api_version=self.api_version,
            )
        except Exception as exc:
            raise PlatformError(f"Shopify publish failed: {type(exc).__name__}") from exc
        ext_id = res.get("external_id") or ""
        return {
            "external_id": f"shopify_article_{ext_id}" if ext_id and not ext_id.startswith("shopify_") else ext_id,
            "published_url": res["published_url"],
            "seo_meta_applied": bool(res.get("seo_meta_applied")),
        }

    def undo(self, snapshot: dict[str, Any]) -> None:
        m = re.fullmatch(r"(?:shopify_article_)?(\d+)", str(snapshot.get("external_id") or ""))
        if not m:
            raise NotSupported("shopify: undo only supports blog article snapshots")
        article_id = m.group(1)
        blog_id = self._resolve_blog_id()
        url = f"https://{self.shop_domain}/admin/api/{self.api_version}/blogs/{blog_id}/articles/{article_id}.json"
        try:
            with httpx.Client(timeout=20.0, headers=self._headers()) as client:
                if snapshot.get("action_type") == "create":
                    resp = client.delete(url)
                else:
                    resp = client.put(
                        url,
                        json={
                            "article": {
                                "title": snapshot.get("prior_title") or "",
                                "body_html": snapshot.get("prior_body_html") or "",
                            }
                        },
                    )
                resp.raise_for_status()
        except Exception as exc:
            raise PlatformError(f"Shopify undo failed: {type(exc).__name__}") from exc
