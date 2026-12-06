"""Allowlist HTML sanitizer for LLM-generated bodies. Applied at publish time as defense in depth."""
from __future__ import annotations

import nh3

ALLOWED_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "blockquote", "pre", "code",
    "ul", "ol", "li", "strong", "b", "em", "i", "u", "a", "img", "figure", "figcaption",
    "table", "thead", "tbody", "tr", "th", "td", "div", "span",
}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "width", "height"},
    "th": {"colspan", "rowspan"},
    "td": {"colspan", "rowspan"},
    "*": {"dir", "lang"},  # dir/lang matter for Arabic (RTL) content
}


def sanitize_html(html: str) -> str:
    """Strips scripts, event handlers, iframes, forms, styles and non-http(s)/mailto URLs."""
    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
    )
