"""Zid publisher adapter with copy-ready fallback when scoped writes are unsupported."""

from typing import Any


def publish_zid_or_fallback(
    slug: str,
    title: str,
    body_html: str,
    meta_title: str,
    meta_description: str,
) -> dict[str, Any]:
    """Returns copy-ready package when Zid blog/SEO fields require manual or scoped handoff."""
    return {
        "status": "copy_ready",
        "copy_ready_package": {
            "slug": slug,
            "title": title,
            "meta_title": meta_title,
            "meta_description": meta_description,
            "body_html": body_html,
        },
    }