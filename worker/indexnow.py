"""Non-blocking IndexNow auto-ping helper."""
from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlparse

import httpx

log = logging.getLogger("worker.indexnow")
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"


def ping_indexnow(published_url: str, indexnow_key: str | None = None) -> dict[str, Any]:
    """Fires an IndexNow ping for a published URL. Never raises."""
    key = (indexnow_key or os.environ.get("INDEXNOW_KEY") or "").strip()
    if not key:
        return {"status": "skipped", "reason": "indexnow_key not configured"}
    parsed = urlparse(published_url)
    host = parsed.hostname
    if not host or parsed.scheme not in ("http", "https"):
        return {"status": "skipped", "reason": "invalid published_url"}

    payload = {
        "host": host,
        "key": key,
        "keyLocation": f"https://{host}/{key}.txt",
        "urlList": [published_url],
    }
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(INDEXNOW_ENDPOINT, json=payload)
        log.info("IndexNow ping for %s -> HTTP %s", published_url, resp.status_code)
        return {"status": "sent" if resp.status_code in (200, 202) else "error", "http_status": resp.status_code}
    except Exception as exc:
        log.warning("IndexNow ping failed for %s: %s", published_url, exc)
        return {"status": "failed", "reason": type(exc).__name__}
