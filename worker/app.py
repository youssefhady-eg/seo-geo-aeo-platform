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
from worker import store
from worker.audit import run_aeo_audit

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

class PublishRequest(BaseModel):
    calendar_id: UUID


class RollbackRequest(BaseModel):
    snapshot_id: UUID


@app.post("/publish", dependencies=[Depends(require_token)])
def publish(req: PublishRequest) -> dict:
    calendar_id = str(req.calendar_id)
    item, err = store.claim_for_publish(calendar_id)
    if err == "not_found":
        raise HTTPException(404, "Calendar item not found")
    if err:
        raise HTTPException(409, f"Cannot publish item ({err})")
    site_id = str(item["site_id"])
    site = store.load_site(site_id)
    if site is None or not site["credentials"]:
        store.revert_publish_claim(calendar_id)
        raise HTTPException(409, "Site inactive or missing credentials")
    try:
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"])
        prior_snap = adapter.snapshot(item["published_external_id"]) if item.get("published_external_id") else None
        result = adapter.publish({
            "title": item["draft_title"],
            "slug": item["target_slug"],
            "body_html": item["draft_body_html"],
            "meta_title": item.get("draft_meta_title"),
            "meta_description": item.get("draft_meta_description"),
            "existing_external_id": item.get("published_external_id"),
        })
    except NotSupported as exc:
        store.revert_publish_claim(calendar_id)
        raise HTTPException(501, str(exc)) from exc
    except PlatformError as exc:
        store.revert_publish_claim(calendar_id)
        log.warning("publish failed for %s: %s", calendar_id, exc)
        raise HTTPException(502, str(exc)) from exc

    snap_payload = prior_snap or {
        "external_id": result["external_id"],
        "action_type": "create",
        "url": result["published_url"],
        "slug": item["target_slug"],
    }
    snapshot_id = store.save_snapshot(site_id, calendar_id, snap_payload)
    store.mark_published(calendar_id, result["external_id"], result["published_url"])
    return {
        "status": "published",
        "calendar_id": calendar_id,
        "external_id": result["external_id"],
        "published_url": result["published_url"],
        "snapshot_id": snapshot_id,
    }


@app.post("/rollback", dependencies=[Depends(require_token)])
def rollback(req: RollbackRequest) -> dict:
    snapshot_id = str(req.snapshot_id)
    snap, err = store.claim_snapshot_for_rollback(snapshot_id)
    if err == "not_found":
        raise HTTPException(404, "Snapshot not found")
    if err:
        raise HTTPException(409, f"Cannot roll back snapshot ({err})")
    site = store.load_site(str(snap["site_id"]))
    if site is None or not site["credentials"]:
        raise HTTPException(409, "Site inactive or missing credentials")
    try:
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"])
        adapter.undo(snap)
    except NotSupported as exc:
        raise HTTPException(501, str(exc)) from exc
    except PlatformError as exc:
        log.warning("rollback failed for %s: %s", snapshot_id, exc)
        raise HTTPException(502, str(exc)) from exc
    store.mark_rolled_back(snapshot_id, str(snap["calendar_id"]) if snap.get("calendar_id") else None)
    return {"status": "rolled_back", "snapshot_id": snapshot_id}

class AuditRequest(BaseModel):
    site_id: UUID


@app.post("/audit/aeo", dependencies=[Depends(require_token)])
def audit_aeo(req: AuditRequest) -> dict:
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    try:
        report = run_aeo_audit(site["domain"])
    except Exception as exc:
        log.warning("audit failed for site %s: %s", site_id, exc)
        raise HTTPException(502, f"Audit fetch failed: {type(exc).__name__}") from exc
    return {"site_id": site_id, "domain": site["domain"], **report}