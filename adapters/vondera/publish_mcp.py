"""Vondera MCP publisher adapter with copy-ready fallback when write fails or is unsupported."""

from typing import Any
import httpx


def publish_via_vondera_mcp(
    mcp_endpoint: str,
    mcp_token: str,
    site_id: str,
    slug: str,
    title: str,
    content_html: str,
    meta_title: str | None = None,
    meta_description: str | None = None,
) -> dict[str, Any]:
    """Calls Vondera MCP tool to publish/update content; returns fallback package on failure."""
    headers = {
        "Authorization": f"Bearer {mcp_token}",
        "Content-Type": "application/json",
    }
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": f"pub_{site_id}_{slug}",
        "method": "tools/call",
        "params": {
            "name": "publish_seo_content",
            "arguments": {
                "siteId": site_id,
                "slug": slug,
                "title": title,
                "html": content_html,
                "metaTitle": meta_title or title,
                "metaDescription": meta_description or "",
            },
        },
    }
    try:
        with httpx.Client(timeout=25.0, headers=headers) as client:
            resp = client.post(mcp_endpoint, json=rpc_payload)
            resp.raise_for_status()
            body = resp.json()
            if body.get("error"):
                raise RuntimeError(str(body["error"]))
            result = body.get("result", {})
            return {
                "status": "published",
                "published_url": result.get("url"),
                "raw_result": result,
            }
    except Exception as exc:
        return {
            "status": "copy_ready",
            "fallback_reason": str(exc),
            "copy_ready_package": {
                "slug": slug,
                "title": title,
                "meta_title": meta_title or title,
                "meta_description": meta_description or "",
                "body_html": content_html,
            },
        }