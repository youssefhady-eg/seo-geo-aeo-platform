"""WordPress adapter: sync, snapshot, publish, and undo over /wp-json/wp/v2."""
from __future__ import annotations

import html
import ipaddress
import os
import re
from typing import Any

import httpx

from adapters.base import Adapter, Capabilities, ContentItem, PlatformError, UncertainOutcome

PER_PAGE = 100
MAX_PAGES = 200
ARABIC = re.compile(r"[؀-ۿ]")
LATIN = re.compile(r"[A-Za-z]")
# Same shape workflow 01 enforces at provisioning: a bare DNS hostname, nothing else.
_HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def _base_url(domain: str) -> str:
    """The adapter holds CMS credentials and runs inside the worker, so it only talks https to a
    real hostname. A stored domain that is a URL, an IP literal or a name with a port would send
    Basic-auth credentials in clear text or aim the worker at an internal service.
    Local development can opt out with ALLOW_INSECURE_CMS_URLS=1."""
    if os.environ.get("ALLOW_INSECURE_CMS_URLS") == "1":
        return domain if domain.startswith(("http://", "https://")) else f"https://{domain}"
    host = domain.strip().lower()
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise PlatformError("WordPress domain must be a hostname, not an IP address")
    except ValueError:
        pass
    if not _HOSTNAME.match(host) or len(host) > 253:
        raise PlatformError("WordPress domain must be a plain hostname such as shop.example.com")
    return f"https://{host}"


def detect_language(text: str) -> str:
    visible = re.sub(r"<[^>]+>", " ", text)
    return "ar" if len(ARABIC.findall(visible)) > len(LATIN.findall(visible)) else "en"


def _rendered(row: dict[str, Any], key: str) -> str:
    return (row.get(key) or {}).get("rendered") or ""


def _parse_wp_id(external_id: str) -> tuple[str, int]:
    """Parses 'wp_posts_42' -> ('posts', 42). Defaults raw digits to 'posts'."""
    if external_id.isdigit():
        return "posts", int(external_id)
    match = re.fullmatch(r"wp_(posts|pages)_(\d+)", external_id)
    if not match:
        raise PlatformError(f"Invalid WordPress external_id: {external_id}")
    return match.group(1), int(match.group(2))


class WordPressAdapter(Adapter):
    platform = "wordpress"
    capabilities = Capabilities(sync=True, snapshot=True, publish=True, undo=True)
    external_id_prefix = "wp_"

    def __init__(self, domain: str, credentials: dict[str, Any], transport: httpx.BaseTransport | None = None):
        user, password = credentials.get("app_user"), credentials.get("app_password")
        if not user or not password:
            raise PlatformError("WordPress credentials need app_user and app_password")
        self._client_args: dict[str, Any] = {
            "base_url": _base_url(domain), "auth": (user, password), "timeout": 25.0,
            "follow_redirects": False, "transport": transport,
        }

    def _list(self, client: httpx.Client, endpoint: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page, total = 1, 1
        while page <= total:
            try:
                resp = client.get(
                    f"/wp-json/wp/v2/{endpoint}",
                    params={"per_page": PER_PAGE, "page": page, "status": "publish"},
                )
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

    @staticmethod
    def _send(client: httpx.Client, method: str, path: str, what: str, **kwargs: Any) -> httpx.Response:
        """All write-path HTTP goes through here so transport errors become PlatformError."""
        try:
            return client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise PlatformError(f"WordPress {what}: {type(exc).__name__}") from exc

    # Errors raised before any byte of the request reached the server: safe to treat as "not applied".
    _NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

    @classmethod
    def _send_write(cls, client: httpx.Client, method: str, path: str, what: str, **kwargs: Any) -> httpx.Response:
        """Like _send, for requests that change the site. Once the request may have been delivered,
        a transport error (read timeout, reset connection) means the outcome is unknown, not 'failed'."""
        try:
            return client.request(method, path, **kwargs)
        except cls._NOT_SENT as exc:
            raise PlatformError(f"WordPress {what}: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise UncertainOutcome(
                f"WordPress {what}: {type(exc).__name__} after the request was sent; it may have been applied"
            ) from exc

    @staticmethod
    def _json(resp: httpx.Response, what: str) -> Any:
        try:
            return resp.json()
        except ValueError as exc:
            raise PlatformError(f"WordPress {what}: response is not valid JSON") from exc

    def snapshot(self, external_id: str) -> dict[str, Any]:
        endpoint, post_id = _parse_wp_id(external_id)
        with httpx.Client(**self._client_args) as client:
            resp = self._send(client, "GET", f"/wp-json/wp/v2/{endpoint}/{post_id}", "snapshot",
                              params={"context": "edit"})
            if resp.status_code != 200:
                raise PlatformError(f"WordPress snapshot {external_id}: HTTP {resp.status_code}")
            row = self._json(resp, "snapshot")
        if not isinstance(row, dict):
            raise PlatformError("WordPress snapshot: unexpected response shape")
        return {
            "external_id": external_id,
            "action_type": "update",
            "url": row.get("link", ""),
            "slug": row.get("slug", ""),
            "prior_title": (row.get("title") or {}).get("raw") or _rendered(row, "title"),
            "prior_body_html": (row.get("content") or {}).get("raw") or _rendered(row, "content"),
            # publish() writes the excerpt, so snapshot it. SEO-plugin meta is not readable
            # through core REST unless the plugin registers it, so it is not restored on undo.
            "prior_meta_title": None,
            "prior_meta_description": (row.get("excerpt") or {}).get("raw"),
        }

    def publish(self, draft: dict[str, Any]) -> dict[str, Any]:
        slug = draft["slug"]
        payload: dict[str, Any] = {
            "title": draft["title"],
            "content": draft["body_html"],
            "status": "publish",
        }
        if draft.get("meta_description"):
            payload["excerpt"] = draft["meta_description"]
        meta: dict[str, str] = {}
        if draft.get("meta_title"):
            meta["_yoast_wpseo_title"] = draft["meta_title"]
        if draft.get("meta_description"):
            meta["_yoast_wpseo_metadesc"] = draft["meta_description"]
        if meta:
            payload["meta"] = meta

        existing_ext_id = draft.get("existing_external_id")
        with httpx.Client(**self._client_args) as client:
            if existing_ext_id:
                endpoint, post_id = _parse_wp_id(existing_ext_id)
                resp = self._send_write(client, "POST", f"/wp-json/wp/v2/{endpoint}/{post_id}", "publish", json=payload)
                action = "update"
            else:
                if slug:
                    payload["slug"] = slug
                    check = self._send(client, "GET", "/wp-json/wp/v2/posts", "slug check",
                                       params={"slug": slug, "status": "any"})
                    if check.status_code != 200:
                        raise PlatformError(f"WordPress slug check: HTTP {check.status_code}")
                    if self._json(check, "slug check"):
                        raise PlatformError(f"Slug '{slug}' already exists in WordPress; refusing to overwrite.")
                endpoint = "posts"
                resp = self._send_write(client, "POST", "/wp-json/wp/v2/posts", "publish", json=payload)
                action = "create"
            if resp.status_code >= 500 or resp.status_code == 408:
                # A gateway timeout (504) often means WordPress finished the write after the proxy gave up.
                raise UncertainOutcome(f"WordPress publish: HTTP {resp.status_code}; it may have been applied")
            if resp.status_code not in (200, 201):
                raise PlatformError(f"WordPress publish: HTTP {resp.status_code}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise UncertainOutcome("WordPress publish: success status but unreadable body; the post may be live") from exc
        if not isinstance(data, dict) or "id" not in data:
            raise UncertainOutcome("WordPress publish: success status but unexpected body; the post may be live")
        # WordPress silently drops meta keys that no plugin registered for REST writes,
        # so echo-check them instead of assuming the SEO title/description were saved.
        echoed = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        return {
            "external_id": f"wp_{endpoint}_{data['id']}",
            "published_url": data.get("link", ""),
            "action_type": action,
            "seo_meta_applied": all(echoed.get(k) == v for k, v in meta.items()) if meta else None,
        }

    def undo(self, snapshot: dict[str, Any]) -> None:
        external_id = snapshot.get("external_id")
        if not external_id:
            raise PlatformError("Snapshot is missing external_id")
        endpoint, post_id = _parse_wp_id(external_id)
        with httpx.Client(**self._client_args) as client:
            if snapshot.get("action_type") == "create":
                resp = self._send(client, "DELETE", f"/wp-json/wp/v2/{endpoint}/{post_id}", "undo")
            else:
                restore: dict[str, Any] = {
                    "title": snapshot.get("prior_title") or "",
                    "slug": snapshot.get("slug") or "",
                    "content": snapshot.get("prior_body_html") or "",
                }
                if snapshot.get("prior_meta_description") is not None:
                    restore["excerpt"] = snapshot["prior_meta_description"]
                resp = self._send(client, "POST", f"/wp-json/wp/v2/{endpoint}/{post_id}", "undo", json=restore)
            if resp.status_code not in (200, 204):
                raise PlatformError(f"WordPress undo {external_id}: HTTP {resp.status_code}")
