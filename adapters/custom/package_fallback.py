"""Copy-ready deliverable builder for custom or read-only target platforms."""

from typing import Any


def build_copy_ready_package(payload: dict[str, Any]) -> dict[str, Any]:
    """Builds a structured copy-ready deliverable when no direct write adapter is configured."""
    return {
        "status": "copy_ready",
        "deliverable": {
            "language": payload.get("language", "en"),
            "asset_type": payload.get("asset_type", "blog_post"),
            "slug": payload.get("slug"),
            "title": payload.get("title"),
            "meta_title": payload.get("meta_title"),
            "meta_description": payload.get("meta_description"),
            "json_ld": payload.get("json_ld"),
            "llms_txt_snippet": payload.get("llms_txt_snippet"),
            "body_html": payload.get("body_html"),
        },
    }