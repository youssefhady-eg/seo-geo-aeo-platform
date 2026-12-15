"""JSON-LD validation and deduplication gate for SEO/GEO/AEO structured data."""
from __future__ import annotations

import json
import re
from typing import Any

_JSONLD_SCRIPT_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

SUPPORTED_TYPES = {
    "Organization",
    "Article",
    "BlogPosting",
    "NewsArticle",
    "FAQPage",
    "Product",
    "BreadcrumbList",
    "WebPage",
    "WebSite",
}

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "Organization": ("name",),
    "Article": ("headline",),
    "BlogPosting": ("headline",),
    "NewsArticle": ("headline",),
    "FAQPage": ("mainEntity",),
    "Product": ("name",),
    "BreadcrumbList": ("itemListElement",),
}


def _extract_types(node: Any) -> list[str]:
    if not isinstance(node, dict):
        return []
    t = node.get("@type")
    if isinstance(t, str):
        return [t]
    if isinstance(t, list):
        return [str(x) for x in t if isinstance(x, str)]
    return []


def _flatten_blocks(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []
    if raw is None:
        return [], errors
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return [], errors
        try:
            raw = json.loads(s)
        except json.JSONDecodeError as exc:
            return [], [f"Invalid JSON-LD syntax: {exc.msg} (pos {exc.pos})"]
    blocks: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                blocks.append(item)
            else:
                errors.append("JSON-LD array item must be an object")
    elif isinstance(raw, dict):
        if "@graph" in raw and isinstance(raw["@graph"], list):
            ctx = raw.get("@context", "https://schema.org")
            for item in raw["@graph"]:
                if isinstance(item, dict):
                    merged = {"@context": ctx, **item} if "@context" not in item else item
                    blocks.append(merged)
        else:
            blocks.append(raw)
    else:
        errors.append("JSON-LD payload must be a JSON object or array")
    return blocks, errors


def extract_existing_types(existing_html: str | None = None, existing_json_ld: Any = None) -> set[str]:
    types: set[str] = set()
    if existing_html:
        for match in _JSONLD_SCRIPT_RE.findall(existing_html):
            blks, _ = _flatten_blocks(match)
            for b in blks:
                types.update(_extract_types(b))
    if existing_json_ld:
        blks, _ = _flatten_blocks(existing_json_ld)
        for b in blks:
            types.update(_extract_types(b))
    return types


def validate_and_deduplicate_json_ld(
    json_ld: Any,
    *,
    existing_html: str | None = None,
    existing_json_ld: Any = None,
) -> dict[str, Any]:
    """Validates JSON-LD blocks and strips duplicates against self and target page."""
    blocks, errors = _flatten_blocks(json_ld)
    warnings: list[str] = []
    stripped_duplicates: list[str] = []
    existing_types = extract_existing_types(existing_html, existing_json_ld)
    seen_types: set[str] = set()
    valid_blocks: list[dict[str, Any]] = []

    for idx, block in enumerate(blocks):
        if "@context" not in block:
            block = {"@context": "https://schema.org", **block}
            warnings.append(f"Block #{idx + 1}: injected missing @context https://schema.org")
        types = _extract_types(block)
        if not types:
            errors.append(f"Block #{idx + 1}: missing @type")
            continue

        primary_type = types[0]
        if primary_type not in SUPPORTED_TYPES:
            warnings.append(f"Block #{idx + 1}: uncommon @type '{primary_type}'")

        missing = [f for f in REQUIRED_FIELDS.get(primary_type, ()) if not block.get(f)]
        if missing:
            errors.append(f"Block #{idx + 1} ({primary_type}): missing required fields {', '.join(missing)}")
            continue

        if primary_type in existing_types:
            stripped_duplicates.append(f"{primary_type} (already emitted by target page)")
            continue
        if primary_type in seen_types:
            stripped_duplicates.append(f"{primary_type} (duplicate in payload)")
            continue

        seen_types.add(primary_type)
        valid_blocks.append(block)

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "stripped_duplicates": stripped_duplicates,
        "cleaned_json_ld": valid_blocks if len(valid_blocks) != 1 else valid_blocks[0],
        "kept_types": sorted(seen_types),
    }
