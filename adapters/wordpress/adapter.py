"""WordPress adapter: posts and pages over /wp-json/wp/v2 with an application password."""
from __future__ import annotations

import html
import re
from typing import Any

import httpx

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError

PER_PAGE = 100
MAX_PAGES = 200  # safety stop: 20,000 items per type
ARABIC = re.compile(r"[؀-ۿ]")
LATIN = re.compile(r"[A-Za-z]")


def detect_language(text: str) -> str:
    visible = re.sub(r"<[^>]+>", " ", text)
    return "ar" if len(ARABIC.findall(visible)) > len(LATIN.findall(visible)) else "en"


def _rendered(row: dict[str, Any], key: str) -> str:
    return (row.get(key) or {}).get("rendered") or ""


class WordPressAdapter(Adapter):
    platform = "wordpress"
    capabilities = Capabilities(sync=True)
    external_id_prefix = "wp_"

    def __init__(self, domain: str, credentials: dict[str, Any], transport: httpx.BaseTransport | None = None):
        user, password = credentials.get("app_user"), credentials.get("app_password")
        if not user or not password:
            raise PlatformError("WordPress credentials need app_user and app_password")
        # The password is only ever sent over HTTPS to the registered domain; redirects are not followed.
        self._client_args: dict[str, Any] = {
            "base_url": f"https://{domain}", "auth": (user, password), "timeout": 25.0,
            "follow_redirects": False, "transport": transport,
        }

    def _list(self, client: httpx.Client, endpoint: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page, total = 1, 1
        while page <= total:
            try:
                resp = client.get(f"/wp-json/wp/v2/{endpoint}",
                                  params={"per_page": PER_PAGE, "page": page, "status": "publish"})
            except httpx.HTTPError as exc:
                raise PlatformError(f"WordPress {endpoint}: {type(exc).__name__}") from exc
            if resp.status_code != 200:
                raise PlatformError(f"WordPress {endpoint} page {page}: HTTP {resp.status_code}")
            try:
                batch = resp.json()
                total = int(resp.headers.get("X-WP-TotalPages", "1"))
            except ValueError as exc:
                raise PlatformError(f"WordPress {endpoint}: response is not valid JSON") from exc
            if not isinstance(batch, list):
                raise PlatformError(f"WordPress {endpoint}: unexpected response shape")
            if total > MAX_PAGES:
                raise PlatformError(f"WordPress {endpoint}: more than {MAX_PAGES} pages")
            rows.extend(batch)
            page += 1
        return rows

    def sync(self) -> list[ContentItem]:
        items: list[ContentItem] = []
        with httpx.Client(**self._client_args) as client:
            for endpoint, asset_type in (("posts", "blog_post"), ("pages", "page")):
                for row in self._list(client, endpoint):
                    title = html.unescape(_rendered(row, "title"))
                    body = _rendered(row, "content")
                    yoast = row.get("yoast_head_json") or {}
                    items.append(ContentItem(
                        external_id=f"wp_{endpoint}_{row['id']}",
                        asset_type=asset_type,
                        language=detect_language(f"{title} {body}"),
                        url=row["link"],
                        slug=row["slug"],
                        title=title,
                        meta_title=yoast.get("title") or title,
                        meta_description=yoast.get("description"),
                        body_text=body,
                    ))
        return items
