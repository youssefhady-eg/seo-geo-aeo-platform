"""Internal worker API called by n8n. Not exposed through Caddy."""
from __future__ import annotations

import hmac
import logging
import os
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from adapters.base import NotSupported, PlatformError
from adapters.registry import get_adapter
from worker import store

log = logging.getLogger("worker")
app = FastAPI(title="SEO Worker", docs_url=None, redoc_url=None, openapi_url=None)


def require_token(authorization: str = Header(default="")) -> None:
    token = os.environ.get("WORKER_TOKEN", "")
    if len(token) < 24:
        raise HTTPException(503, "WORKER_TOKEN is missing or shorter than 24 characters")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


class SyncRequest(BaseModel):
    site_id: UUID


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/sync", dependencies=[Depends(require_token)])
def sync(req: SyncRequest) -> dict:
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    if not site["credentials"]:
        raise HTTPException(409, "Site has no stored credentials")
    try:
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"])
        items = adapter.sync()
    except NotSupported as exc:
        raise HTTPException(501, str(exc)) from exc
    except PlatformError as exc:
        log.warning("sync failed for site %s: %s", site_id, exc)
        raise HTTPException(502, str(exc)) from exc
    return {"site_id": site_id, **store.save_items(site_id, adapter.external_id_prefix, items)}
