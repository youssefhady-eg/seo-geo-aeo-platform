"""Vondera MCP publisher adapter with strict UncertainOutcome handling on post-send errors."""

from typing import Any
import httpx

from adapters.base import UncertainOutcome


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
    """Calls Vondera MCP tool to publish/update content.
    Raises UncertainOutcome on timeouts/transport errors after sending so callers never blindly retry and duplicate posts.
    Returns copy_ready package only on explicit 4xx/501/JSON-RPC unsupported rejections.
    """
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
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError) as exc:
        raise UncertainOutcome(f"Vondera MCP request timed out or dropped after send: {type(exc).__name__}") from exc
    except httpx.ConnectError as exc:
        return {
            "status": "copy_ready",
            "fallback_reason": f"connect_error: {exc}",
            "copy_ready_package": {
                "slug": slug,
                "title": title,
                "meta_title": meta_title or title,
                "meta_description": meta_description or "",
                "body_html": content_html,
            },
        }

    if resp.status_code >= 500:
        raise UncertainOutcome(f"Vondera MCP returned HTTP {resp.status_code}; verify site before retrying")
    if resp.status_code >= 400:
        return {
            "status": "copy_ready",
            "fallback_reason": f"http_{resp.status_code}: {resp.text[:240]}",
            "copy_ready_package": {
                "slug": slug,
                "title": title,
                "meta_title": meta_title or title,
                "meta_description": meta_description or "",
                "body_html": content_html,
            },
        }

    body = resp.json()
    if body.get("error"):
        return {
            "status": "copy_ready",
            "fallback_reason": str(body["error"])[:240],
            "copy_ready_package": {
                "slug": slug,
                "title": title,
                "meta_title": meta_title or title,
                "meta_description": meta_description or "",
                "body_html": content_html,
            },
        }
    result = body.get("result", {})
    return {
        "status": "published",
        "published_url": result.get("url"),
        "raw_result": result,
    }
