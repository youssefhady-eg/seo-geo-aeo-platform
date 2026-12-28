"""Internal worker API called by n8n. Not exposed through Caddy."""
from __future__ import annotations

import hmac
import logging
import os
from urllib.parse import urlparse
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from adapters.base import NotSupported, PlatformError, UncertainOutcome
from adapters.registry import ADAPTERS, get_adapter
from worker import correlate, provenance, psi_client, store
from worker.bot import service as bot_service
from worker.bot.models import BotActionResultRequest, BotHandleRequest, BotResponse
from worker.bot_check import check_bot_access
from worker.cro_audit import audit_cro_ux
from worker.indexnow import ping_indexnow
from worker.llm_orchestrator import LLMOrchestratorError, TokenCapExceededError, complete as llm_complete
from worker.llms_txt import build_llms_txt_item
from worker.sanitize import sanitize_html
from worker.schema_gate import validate_and_deduplicate_json_ld
from worker.search_connectors import sync_bing_metrics, sync_ga4_metrics, sync_gsc_metrics
from worker.subdomains import discover_subdomains
from worker.urls import canonical_url, normalize_domain, same_site_host, strip_invisible
from worker.audit import run_aeo_audit
from worker.crawl4ai_client import render_url
from worker.keyword_research import discover_keywords
from typing import Any, Literal

log = logging.getLogger("worker")
app = FastAPI(title="SEO Worker", docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
def _check_required_schema_on_startup() -> None:
    """Warn (never fail) when an existing database has not applied the latest migrations."""
    try:
        missing = store.missing_required_tables()
    except Exception as exc:
        log.warning("Schema check skipped: %s", type(exc).__name__)
        return
    if missing:
        log.warning(
            "Database schema upgrade required; missing tables: %s. Run scripts/apply_migrations.py.",
            ", ".join(missing),
        )


def require_token(authorization: str = Header(default="")) -> None:
    token = os.environ.get("WORKER_TOKEN", "")
    if len(token) < 24:
        raise HTTPException(503, "WORKER_TOKEN is missing or shorter than 24 characters")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Unauthorized")


class SyncRequest(BaseModel):
    site_id: UUID
    force_prune: bool = False


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "adapters": {
            name: {
                "sync": cls.capabilities.sync,
                "snapshot": cls.capabilities.snapshot,
                "publish": cls.capabilities.publish,
                "undo": cls.capabilities.undo,
            }
            for name, cls in ADAPTERS.items()
        },
    }


def _unsupported_response(exc: NotSupported) -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "unsupported", "reason": str(exc)})


class SchemaValidationRequest(BaseModel):
    json_ld: Any
    existing_html: str | None = None
    existing_json_ld: Any = None


@app.post("/validate-schema", dependencies=[Depends(require_token)])
def validate_schema(req: SchemaValidationRequest) -> dict:
    return validate_and_deduplicate_json_ld(
        req.json_ld,
        existing_html=req.existing_html,
        existing_json_ld=req.existing_json_ld,
    )


class SnapshotRequest(BaseModel):
    site_id: UUID
    external_id: str


@app.post("/snapshot", dependencies=[Depends(require_token)])
def snapshot(req: SnapshotRequest) -> Any:
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    if not site["credentials"] and site["platform_adapter"] != "custom":
        raise HTTPException(409, "Site has no stored credentials")
    try:
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"] or {})
        snap = adapter.snapshot(req.external_id)
    except NotSupported as exc:
        return _unsupported_response(exc)
    except PlatformError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"status": "ok", "site_id": site_id, "snapshot": snap}


@app.post("/sync", dependencies=[Depends(require_token)])
def sync(req: SyncRequest) -> dict:
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    if not site["credentials"] and site["platform_adapter"] != "custom":
        raise HTTPException(409, "Site has no stored credentials")
    try:
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"] or {})
        items = adapter.sync()
    except NotSupported as exc:
        return _unsupported_response(exc)
    except PlatformError as exc:
        log.warning("sync failed for site %s: %s", site_id, exc)
        raise HTTPException(502, str(exc)) from exc
    # Batch 11.1: never overwrite raw site_brain_items with JS-rendered DOM.
    rendered_pages = 0
    prefix = adapter.external_id_prefix
    adapter_allow_delete = bool(getattr(adapter, "allow_delete_on_sync", True))
    sitemap_status = getattr(adapter, "sitemap_status", None)
    existing_count = store.count_synced_items(site_id, prefix)
    allow_prune, prune_reason = store.prune_guard(
        existing_count, len(items), sitemap_status, bool(req.force_prune)
    )
    prune_skipped = not allow_prune
    saved = store.save_items(
        site_id,
        prefix,
        items,
        allow_delete=(adapter_allow_delete and allow_prune),
        content_source=("raw_html" if site.get("platform_adapter") == "custom" else "cms_api"),
    )
    resolved_host = None
    getter = getattr(adapter, "resolved_canonical_host", None)
    if callable(getter):
        resolved_host = getter()
    resolved_host = resolved_host or site.get("canonical_host")
    if resolved_host and resolved_host != (site.get("canonical_host") or ""):
        try:
            store.set_canonical_host(site_id, resolved_host)
        except Exception:
            log.exception("could not persist canonical_host during /sync for site %s", site_id)
    llms_item = build_llms_txt_item(site["domain"], site.get("niche"), items, canonical_host=resolved_host)
    llms_chars = store.save_llms_txt(site_id, llms_item)
    return {
        "site_id": site_id,
        **saved,
        "prune_skipped": prune_skipped,
        "prune_reason": (prune_reason if prune_skipped else None),
        "llms_txt_chars": llms_chars,
        "canonical_host": resolved_host,
        "rendered_pages": rendered_pages,
    }

class PublishRequest(BaseModel):
    calendar_id: UUID
    telegram_user_id: int
    draft_version: int


class RollbackRequest(BaseModel):
    snapshot_id: UUID
    telegram_user_id: int


_CLAIM_ERRORS = {"not_found": 404, "forbidden": 403}


def _claim_error(err: str, what: str) -> HTTPException:
    if err in _CLAIM_ERRORS:
        return HTTPException(_CLAIM_ERRORS[err], {"not_found": f"{what} not found",
                                                  "forbidden": "Not authorized for this site"}[err])
    return HTTPException(409, f"Cannot {what} ({err})")


@app.post("/publish", dependencies=[Depends(require_token)])
def publish(req: PublishRequest) -> dict:
    calendar_id = str(req.calendar_id)
    item, err = store.claim_for_publish(calendar_id, req.telegram_user_id, req.draft_version)
    if err:
        raise _claim_error(err, "publish item")
    site_id = str(item["site_id"])
    prior_snap = None
    try:
        site = store.load_site(site_id)
        if site is None or (not site["credentials"] and site["platform_adapter"] != "custom"):
            store.revert_publish_claim(calendar_id)
            raise HTTPException(409, "Site inactive or missing credentials")
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"] or {})
        if item.get("published_external_id"):
            try:
                prior_snap = adapter.snapshot(item["published_external_id"])
            except NotSupported:
                prior_snap = None
        schema_report = None
        cleaned_json_ld = item.get("draft_json_ld")
        if cleaned_json_ld:
            schema_report = validate_and_deduplicate_json_ld(
                cleaned_json_ld,
                existing_html=(prior_snap or {}).get("prior_body_html"),
            )
            cleaned_json_ld = schema_report.get("cleaned_json_ld")
        result = adapter.publish({
            "title": item["draft_title"],
            "slug": item["target_slug"],
            "body_html": sanitize_html(item["draft_body_html"]),
            "meta_title": item.get("draft_meta_title"),
            "meta_description": item.get("draft_meta_description"),
            "json_ld": cleaned_json_ld,
            "existing_external_id": item.get("published_external_id"),
        })
    except HTTPException:
        raise
    except NotSupported as exc:
        store.revert_publish_claim(calendar_id)
        return _unsupported_response(exc)
    except UncertainOutcome as exc:
        # The write may have landed. Reverting to awaiting_approval would invite a retry that is
        # refused by the slug check (create) or loses the original for undo (update). A human checks.
        log.error("publish outcome unknown for %s: %s", calendar_id, exc)
        if prior_snap is not None:
            try:
                store.save_snapshot(site_id, calendar_id, prior_snap)  # keep the original for a manual undo
            except Exception:
                log.exception("could not save prior snapshot for %s", calendar_id)
        try:
            store.mark_needs_review(calendar_id)
        except Exception:
            log.critical("could not mark %s needs_review", calendar_id, exc_info=True)
        raise HTTPException(502, f"{exc}. Item flagged needs_review: check the site before retrying.") from exc
    except PlatformError as exc:
        # The request was rejected or never sent, so nothing was applied. Safe to retry.
        store.revert_publish_claim(calendar_id)
        log.warning("publish failed for %s: %s", calendar_id, exc)
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        store.revert_publish_claim(calendar_id)
        log.exception("unexpected publish failure for %s", calendar_id)
        raise HTTPException(502, f"Unexpected publish failure: {type(exc).__name__}") from exc

    is_copy_ready = bool(result.get("package"))
    # The post is live (or packaged copy_ready) from here on. Never revert the claim: a retry could duplicate it.
    snap_payload = prior_snap or {
        "external_id": result["external_id"],
        "action_type": "create",
        "url": result["published_url"],
        "slug": item["target_slug"],
    }
    try:
        if is_copy_ready:
            snapshot_id = None
            store.mark_copy_ready(calendar_id, result.get("external_id"), result.get("published_url"))
        else:
            snapshot_id = store.save_snapshot(site_id, calendar_id, snap_payload)
            store.mark_published(calendar_id, result["external_id"], result["published_url"])
    except Exception as exc:
        log.critical("PUBLISHED %s as %s but could not save state", calendar_id, result.get("published_url"), exc_info=True)
        try:
            store.mark_needs_review(calendar_id)
        except Exception:
            log.critical("could not mark %s needs_review either", calendar_id, exc_info=True)
        raise HTTPException(500, f"Published to {result.get('published_url')} but state was not saved; "
                                 "item flagged needs_review") from exc
    # 301 Redirect Guard if an update changed an existing slug
    redirect_301 = None
    if prior_snap and prior_snap.get("slug") and prior_snap["slug"] != item["target_slug"]:
        redirect_301 = {
            "status_code": 301,
            "from_slug": prior_snap["slug"],
            "to_slug": item["target_slug"],
            "from_url": prior_snap.get("url") or f"https://{site['domain']}/{prior_snap['slug']}",
            "to_url": result["published_url"],
            "applied_via_adapter": False,
        }
        log.info("301 redirect required for %s: %s -> %s", site["domain"], redirect_301["from_url"], redirect_301["to_url"])

    # Non-blocking IndexNow auto-ping (only for live publishes, never copy-ready packages)
    indexnow_result = {"status": "skipped", "reason": "copy_ready_package"}
    if not result.get("package"):
        indexnow_key = (site.get("credentials") or {}).get("indexnow_key")
        indexnow_result = ping_indexnow(result["published_url"], indexnow_key=indexnow_key)

    is_copy_ready = bool(result.get("package"))
    copy_ready_summary = None
    if is_copy_ready:
        pkg = result.get("package") or {}
        copy_ready_summary = {
            "title": pkg.get("title") or item.get("draft_title") or "",
            "slug": pkg.get("slug") or item.get("target_slug") or "",
            "meta_title": pkg.get("meta_title") or "",
            "meta_description": pkg.get("meta_description") or "",
            "html_chars": len(str(pkg.get("body_html") or item.get("draft_body_html") or "")),
        }

    return {
        "status": "published",
        "delivery_mode": "copy_ready" if is_copy_ready else "live",
        "copy_ready_summary": copy_ready_summary,
        "calendar_id": calendar_id,
        "external_id": result["external_id"],
        "published_url": result["published_url"],
        "snapshot_id": snapshot_id,
        "seo_meta_applied": result.get("seo_meta_applied"),
        "schema_gate": schema_report,
        "redirect_301": redirect_301,
        "indexnow": indexnow_result,
    }


@app.post("/rollback", dependencies=[Depends(require_token)])
@app.post("/undo", dependencies=[Depends(require_token)])
def rollback(req: RollbackRequest) -> Any:
    snapshot_id = str(req.snapshot_id)
    snap, err = store.claim_snapshot_for_rollback(snapshot_id, req.telegram_user_id)
    if err:
        raise _claim_error(err, "roll back snapshot")
    try:
        site = store.load_site(str(snap["site_id"]))
        if site is None or not site["credentials"]:
            raise HTTPException(409, "Site inactive or missing credentials")
        adapter = get_adapter(site["platform_adapter"], site["domain"], site["credentials"])
        adapter.undo(snap)
    except HTTPException:
        store.release_rollback_claim(snapshot_id)
        raise
    except NotSupported as exc:
        store.release_rollback_claim(snapshot_id)
        return _unsupported_response(exc)
    except PlatformError as exc:
        store.release_rollback_claim(snapshot_id)
        log.warning("rollback failed for %s: %s", snapshot_id, exc)
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        store.release_rollback_claim(snapshot_id)
        log.exception("unexpected rollback failure for %s", snapshot_id)
        raise HTTPException(502, f"Unexpected rollback failure: {type(exc).__name__}") from exc
    store.mark_rolled_back(str(snap["calendar_id"]) if snap.get("calendar_id") else None)
    return {"status": "rolled_back", "snapshot_id": snapshot_id}


@app.post("/bot/handle", response_model=BotResponse, dependencies=[Depends(require_token)])
def bot_handle(req: BotHandleRequest) -> BotResponse:
    return bot_service.handle_update(req)


@app.post("/bot/action-result", response_model=BotResponse, dependencies=[Depends(require_token)])
def bot_action_result(req: BotActionResultRequest) -> BotResponse:
    return bot_service.handle_action_result(req)


def _outbox_failed_recent_24h() -> int:
    try:
        with store.transaction() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM telegram_outbox "
                "WHERE status = 'failed' AND created_at >= NOW() - INTERVAL '24 hours'"
            )
            row = cur.fetchone() or {}
            return int(row.get("n") or 0)
    except Exception as exc:
        log.warning("outbox failed-recent count failed during /reconcile: %s", type(exc).__name__)
        return 0


def _reconcile_telegram_inbox() -> dict[str, int]:
    try:
        with store.transaction() as cur:
            cur.execute(
                """
                WITH scrubbed AS (
                    UPDATE telegram_inbox
                       SET payload = '{}'::jsonb
                     WHERE status = 'done' AND payload <> '{}'::jsonb
                    RETURNING id
                ), pruned AS (
                    DELETE FROM telegram_inbox
                     WHERE status = 'done'
                       AND COALESCE(processed_at, created_at) < NOW() - INTERVAL '7 days'
                    RETURNING id
                )
                SELECT
                    (SELECT COUNT(*) FROM pruned)::int AS pruned_done,
                    (SELECT COUNT(*) FROM scrubbed)::int AS scrubbed_done,
                    (SELECT COUNT(*) FROM telegram_inbox
                      WHERE status = 'failed'
                        AND COALESCE(processed_at, created_at) >= NOW() - INTERVAL '24 hours')::int AS failed_recent,
                    (SELECT COUNT(*) FROM telegram_inbox
                      WHERE status IN ('pending', 'processing')
                        AND next_attempt_at < NOW() - INTERVAL '5 minutes')::int AS stale
                """
            )
            row = cur.fetchone() or {}
            return {
                "telegram_inbox_failed_recent": int(row.get("failed_recent") or 0),
                "telegram_inbox_stale": int(row.get("stale") or 0),
                "pruned_done": int(row.get("pruned_done") or 0),
            }
    except Exception as exc:
        log.warning("telegram inbox reconcile failed during /reconcile: %s", type(exc).__name__)
        return {"telegram_inbox_failed_recent": 0, "telegram_inbox_stale": 0, "pruned_done": 0}


@app.post("/reconcile", dependencies=[Depends(require_token)])
def reconcile() -> dict:
    """Run from a scheduled n8n workflow: flags stuck 'publishing' rows, requeues stuck 'drafting' rows."""
    stale = store.reconcile_stale()
    try:
        pruned: dict[str, Any] = provenance.prune_expired_records()
    except Exception as exc:
        log.warning("provenance prune failed during /reconcile: %s", type(exc).__name__)
        pruned = {"error": type(exc).__name__}
    outbox_failed_recent = _outbox_failed_recent_24h()
    inbox = _reconcile_telegram_inbox()
    return {
        **stale,
        "provenance_pruned": pruned,
        "telegram_outbox_failed_recent": outbox_failed_recent,
        "outbox_failed_recent": outbox_failed_recent,
        "telegram_inbox_failed_recent": inbox["telegram_inbox_failed_recent"],
        "telegram_inbox_stale": inbox["telegram_inbox_stale"],
        "pruned_done": inbox["pruned_done"],
    }


class PsiCheckRequest(BaseModel):
    site_id: UUID
    url: str
    strategy: Literal["mobile", "desktop"] = "mobile"
    device: Literal["mobile", "desktop"] = "mobile"
    locale: str = "en"
    force_refresh: bool = False


@app.post("/provenance/psi", dependencies=[Depends(require_token)])
def provenance_psi(req: PsiCheckRequest) -> dict:
    """Cached, quota-guarded PSI v5 proxy for WF03. Always returns HTTP 200 envelope JSON."""
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    return psi_client.check_psi(
        site_id=site_id,
        tenant_id=str(site.get("tenant_id") or ""),
        domain=site["domain"],
        url=req.url,
        strategy=req.strategy,
        device=req.device,
        locale=req.locale,
        force_refresh=req.force_refresh,
    )


@app.get("/provenance/site/{site_id}", dependencies=[Depends(require_token)])
def provenance_site_summary(site_id: UUID) -> dict:
    sid = str(site_id)
    site = store.load_site(sid)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    return provenance.get_site_provenance_summary(sid, tenant_id=site.get("tenant_id"))


class AuditRequest(BaseModel):
    site_id: UUID
    include_training_bots: bool = False
    sample_pages: int = Field(default=3, ge=0, le=5)
    rules: dict[str, Any] | None = None


@app.post("/audit/aeo", dependencies=[Depends(require_token)])
def audit_aeo(req: AuditRequest) -> dict:
    """Unified, canonicalized audit payload used by WF 03.

    Contains canonical_origin, live llms_txt / llms_full_txt probes, sample_pages_meta,
    ai_bot_checks and unverified_probes. Persists sites.canonical_host when newly discovered.
    """
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    try:
        report = run_aeo_audit(
            site["domain"],
            sample_pages=req.sample_pages,
            site_id=site_id,
            tenant_id=site.get("tenant_id"),
        )
    except Exception as exc:
        log.warning("audit failed for site %s: %s", site_id, exc)
        raise HTTPException(502, f"Audit fetch failed: {type(exc).__name__}") from exc
    canonical_host = (report.get("canonical_origin") or {}).get("canonical_host") or ""
    if canonical_host and canonical_host != (site.get("canonical_host") or ""):
        try:
            store.set_canonical_host(site_id, canonical_host)
        except Exception:
            log.exception("could not persist canonical_host for site %s", site_id)
    try:
        ai_bot_checks = check_bot_access(
            site["domain"], include_training_bots=req.include_training_bots, rules=req.rules
        )
    except Exception as exc:
        log.warning("bot check failed for site %s: %s", site_id, exc)
        ai_bot_checks = {"error": type(exc).__name__, "bots": {}, "blocked_search_bots": [], "unverified_bots": []}
    unverified = list(report.get("unverified_probes") or [])
    for name in ai_bot_checks.get("unverified_bots") or []:
        unverified.append({"probe": f"ai_bot:{name}", "url": ai_bot_checks.get("url"), "error": "transient"})
    result = {
        "site_id": site_id,
        "domain": site["domain"],
        **report,
        "ai_bot_checks": ai_bot_checks,
        "unverified_probes": unverified,
    }
    try:
        correlate.save_audit_snapshot(site_id, "live_aeo", result, correlate.compact_aeo_summary(result))
    except Exception:
        log.exception("could not persist live_aeo snapshot for site %s", site_id)
    return result


class BotCheckRequest(BaseModel):
    domain: str
    include_training_bots: bool = False
    rules: dict[str, Any] | None = None


@app.post("/audit/bot-access", dependencies=[Depends(require_token)])
def audit_bot_access(req: BotCheckRequest) -> dict:
    """Edge/WAF bot access check. Honors alert_profiles.rules_json passed as `rules`."""
    return check_bot_access(req.domain, include_training_bots=req.include_training_bots, rules=req.rules)


class LLMCompleteRequest(BaseModel):
    task: str = "tier2_fast"
    site_id: str | None = None
    workflow: str = "unknown"
    messages: list[dict[str, Any]]
    temperature: float = 0.3
    max_tokens: int = 2000
    json_mode: bool = False


@app.post("/llm/complete", dependencies=[Depends(require_token)])
def llm_complete_route(req: LLMCompleteRequest) -> Any:
    try:
        return llm_complete(
            task=req.task,
            messages=req.messages,
            site_id=req.site_id,
            workflow=req.workflow,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            json_mode=req.json_mode,
        )
    except TokenCapExceededError:
        return JSONResponse(status_code=429, content={"error": "monthly_token_cap_exceeded"})
    except LLMOrchestratorError as exc:
        raise HTTPException(502, str(exc)) from exc


class CroUxAuditRequest(BaseModel):
    domain: str
    url: str | None = None
    refresh: bool = False


_CRO_AUDIT_CACHE_TTL_SECONDS = 1800


def _cro_target_url(site: dict[str, Any], raw_url: str | None) -> str:
    """Resolves the CRO target to a canonical same-site URL; HTTP 400 for cross-host targets."""
    canonical_host = normalize_domain(site.get("canonical_host") or site.get("domain") or "", strip_www=False)
    if not canonical_host:
        raise HTTPException(400, "Site has no valid domain or canonical host")
    raw = (raw_url or "").strip()
    if not raw:
        return canonical_url(f"https://{canonical_host}/", canonical_host=canonical_host)
    if raw.startswith("//") or raw.lower().startswith(("javascript:", "data:", "file:")):
        raise HTTPException(400, "Only http(s) URLs or relative paths are allowed")
    if raw.startswith(("http://", "https://")):
        candidate = raw
    elif raw.startswith("/"):
        candidate = f"https://{canonical_host}{raw}"
    else:
        first_segment = raw.split("/", 1)[0]
        if "." in first_segment or ":" in first_segment or first_segment.lower() == "localhost":
            candidate = f"https://{raw}"
        else:
            candidate = f"https://{canonical_host}/{raw}"
    parsed_host = urlparse(candidate).hostname or ""
    if not parsed_host or not same_site_host(candidate, canonical_host):
        raise HTTPException(400, f"Target URL host is outside the site scope ({canonical_host})")
    return canonical_url(candidate, canonical_host=canonical_host)


@app.post("/audit/cro-ux", dependencies=[Depends(require_token)])
def audit_cro_ux_route(req: CroUxAuditRequest) -> dict:
    site = store.load_site_by_domain(req.domain)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    canonical_host = normalize_domain(site.get("canonical_host") or site["domain"] or "", strip_www=False)
    target_url = _cro_target_url(site, req.url)
    if not req.refresh:
        cached = store.get_latest_cro_ux_audit(
            str(site["site_id"]),
            target_url,
            max_age_seconds=_CRO_AUDIT_CACHE_TTL_SECONDS,
        )
        if cached is not None:
            cached["site_id"] = str(site["site_id"])
            cached["domain"] = site["domain"]
            return cached
    lang = "ar" if (site.get("ar_enabled") and not site.get("en_enabled")) else "en"
    report = audit_cro_ux(
        target_url,
        adapter=site.get("platform_adapter") or "custom",
        language=lang,
        site_id=str(site["site_id"]),
    )
    report["url"] = canonical_url(report.get("url") or target_url, canonical_host=canonical_host)
    status = str(report.get("audit_status") or "ok")
    audit_id = None
    if status == "ok":
        audit_id = store.save_cro_ux_audit(str(site["site_id"]), report)
    else:
        log.warning("CRO audit for %s/%s failed (%s); not persisted as a valid audit", site["domain"], target_url, report.get("error"))
    return {
        "audit_id": audit_id,
        "audit_status": status,
        "site_id": str(site["site_id"]),
        "domain": site["domain"],
        "cached": False,
        **report,
    }


class DiscoverSubdomainsRequest(BaseModel):
    domain: str


@app.post("/discover-subdomains", dependencies=[Depends(require_token)])
def discover_subdomains_route(req: DiscoverSubdomainsRequest) -> dict:
    return discover_subdomains(req.domain)


class SearchMetricsSyncRequest(BaseModel):
    site_id: UUID


@app.post("/sync/search-metrics", dependencies=[Depends(require_token)])
def sync_search_metrics(req: SearchMetricsSyncRequest) -> dict:
    site_id = str(req.site_id)
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    creds = site.get("credentials") or {}
    canonical_host = site.get("canonical_host") or None
    tenant_id = site.get("tenant_id")
    return {
        "site_id": site_id,
        "domain": site["domain"],
        "gsc": sync_gsc_metrics(site_id, site.get("gsc_property"), credentials=creds,
                               domain=site["domain"], canonical_host=canonical_host, tenant_id=tenant_id),
        "ga4": sync_ga4_metrics(site_id, site.get("ga4_property_id"), credentials=creds,
                               domain=site["domain"], canonical_host=canonical_host, tenant_id=tenant_id),
        "bing": sync_bing_metrics(site_id, site["domain"], canonical_host=canonical_host, tenant_id=tenant_id),
    }

class CredentialsRequest(BaseModel):
    site_id: UUID
    credentials: dict[str, Any]
    has_cms_write: bool = False
    has_gsc_read: bool = False
    has_ga4_read: bool = False


@app.post("/credentials", dependencies=[Depends(require_token)])
def store_credentials(req: CredentialsRequest) -> dict:
    try:
        ok = store.save_credentials(
            str(req.site_id), req.credentials, req.has_cms_write, req.has_gsc_read, req.has_ga4_read
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Unknown or inactive site")
    return {"site_id": str(req.site_id), "credentials_stored": True}


class OpenAEORequest(BaseModel):
    domain: str
    pricing: str | None = None
    crawl: int = Field(default=0, ge=0, le=20)
    market: dict[str, Any] | None = None


# What the subprocess is allowed to see. It must not inherit VAULT_KEY, PG*, WORKER_TOKEN or CRAWL4AI_*.
_SUBPROCESS_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _enrich_openaeo_report_with_render(
    report: dict[str, Any],
    domain: str,
    canonical_host: str | None,
    *,
    site_id: str | None = None,
    total_budget_sec: float = 25.0,
    render_fn=None,
) -> dict[str, Any]:
    """Attach additive Crawl4AI rendered evidence inside a strict 25s parent budget.

    Never mutates raw ``problems``, ``aeo_surface_score``, or ``aeo_surface_breakdown``.
    If the total budget is exhausted before all needed renders finish, attaches NO
    partial rendered evidence so raw findings remain intact. When ``site_id`` is known
    and renders finish within budget, best-effort persists ``rendered_*`` via UPDATE-only
    ``store.save_rendered_fields(..., rendered_json_ld=None)``.
    """
    import time as _time
    from adapters.shared.openaeo_site_check import extract_page_seo, find_prices, parse_html

    deadline = _time.monotonic() + max(0.0, float(total_budget_sec))
    safe_host = canonical_host if (canonical_host and same_site_host(canonical_host, domain)) else domain
    fn = render_fn or render_url

    hp = report.get("homepage") if isinstance(report.get("homepage"), dict) else {}
    pp = report.get("pricing_page") if isinstance(report.get("pricing_page"), dict) else {}
    need_home = hp.get("status") == 200 and (
        bool(report.get("js_shell_suspected")) or int(hp.get("raw_html_text_chars") or 0) < 500
    )
    need_pricing = pp.get("status") == 200 and (
        not (pp.get("prices_in_raw_html") or []) or int(pp.get("raw_html_text_chars") or 0) < 500
    )
    if not need_home and not need_pricing:
        return report

    staged_home: dict[str, Any] | None = None
    staged_home_persist: dict[str, Any] | None = None
    staged_pricing: dict[str, Any] | None = None
    staged_pricing_persist: dict[str, Any] | None = None

    if need_home:
        remaining = deadline - _time.monotonic()
        if remaining < 4.0:
            return report
        home_url = str(hp.get("final_url") or f"https://{safe_host}/")
        rendered = fn(home_url, timeout=min(15.0, remaining), max_attempts=1, allowed_host=safe_host)
        if _time.monotonic() > deadline:
            return report
        if not rendered or not rendered.get("html"):
            # Circuit-break: do not spend extra time on pricing render when Crawl4AI failed.
            return report
        rtext, rschema, rcanon = parse_html(rendered["html"])
        rseo = extract_page_seo(rendered["html"])
        staged_home = {
            "status": rendered.get("status_code") or 200,
            "final_url": rendered.get("final_url") or home_url,
            "text_chars": len(rtext),
            "schema_types": rschema,
            "canonical": rcanon,
            "title": rseo.get("title") or "",
            "meta_description": rseo.get("meta_description") or "",
            "h1": rseo.get("h1") or "",
        }
        staged_home_persist = {
            "url": staged_home["final_url"],
            "rendered_body_text": rtext,
            "rendered_title": staged_home["title"],
            "rendered_meta_description": staged_home["meta_description"],
        }

    if need_pricing:
        remaining = deadline - _time.monotonic()
        if remaining < 4.0:
            return report
        pricing_url = str(pp.get("url") or f"https://{safe_host}{pp.get('path') or '/pricing'}")
        rendered_p = fn(pricing_url, timeout=min(15.0, remaining), max_attempts=1, allowed_host=safe_host)
        if _time.monotonic() > deadline:
            return report
        if rendered_p and rendered_p.get("html"):
            rp_text, rp_schema, rp_canon = parse_html(rendered_p["html"])
            rp_seo = extract_page_seo(rendered_p["html"])
            staged_pricing = {
                "rendered_text_chars": len(rp_text),
                "prices_in_rendered_html": find_prices(rp_text),
                "rendered_schema_types": rp_schema,
                "rendered_canonical": rp_canon,
            }
            staged_pricing_persist = {
                "url": str(rendered_p.get("final_url") or pricing_url),
                "rendered_body_text": rp_text,
                "rendered_title": rp_seo.get("title") or "",
                "rendered_meta_description": rp_seo.get("meta_description") or "",
            }

    if staged_home is not None:
        report["rendered_homepage"] = staged_home
    if staged_pricing is not None and isinstance(report.get("pricing_page"), dict):
        report["pricing_page"].update(staged_pricing)
    if site_id:
        for item in (staged_home_persist, staged_pricing_persist):
            if not item:
                continue
            try:
                store.save_rendered_fields(
                    site_id,
                    item["url"],
                    rendered_body_text=item["rendered_body_text"],
                    rendered_title=item["rendered_title"],
                    rendered_meta_description=item["rendered_meta_description"],
                    rendered_json_ld=None,
                )
            except Exception as exc:
                log.warning("save_rendered_fields skipped for site %s: %s", site_id, type(exc).__name__)
    return report


@app.post("/audit/openaeo", dependencies=[Depends(require_token)])
def audit_openaeo(req: OpenAEORequest) -> dict:
    import json as _json
    import os as _os
    import subprocess as _sp
    import sys as _sys
    import tempfile as _tf
    from pathlib import Path as _Path
    from adapters.shared.extractor_client import _resolve_public
    from adapters.shared.openaeo_site_check import valid_domain, valid_pricing_path

    # A bare hostname only: a port, credentials or path here would change which host gets fetched.
    domain = strip_invisible(req.domain).strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not valid_domain(domain):
        raise HTTPException(422, "domain must be a plain hostname such as example.com")
    if req.pricing is not None and not valid_pricing_path(req.pricing):
        raise HTTPException(422, "pricing must be a path that starts with /, such as /pricing")
    try:
        _resolve_public(f"https://{domain}")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    market = dict(req.market or {})
    pricing = req.pricing or market.get("pricing_path")
    if pricing is not None and not valid_pricing_path(pricing):
        raise HTTPException(422, "market.pricing_path must be a path that starts with /, such as /pricing")
    if market.get("pricing_path") and not valid_pricing_path(str(market["pricing_path"])):
        raise HTTPException(422, "market.pricing_path must be a path that starts with /, such as /pricing")

    script = _Path(__file__).resolve().parent.parent / "adapters" / "shared" / "openaeo_site_check.py"
    env = {k: _os.environ[k] for k in _SUBPROCESS_ENV_KEYS if k in _os.environ}
    with _tf.TemporaryDirectory(prefix="openaeo_") as tmpdir:
        out_file = _Path(tmpdir) / "report.json"
        cmd = [_sys.executable, str(script), domain, "--out", str(out_file)]
        if pricing:
            cmd.extend(["--pricing", pricing])
        if market:
            cmd.extend(["--market", _json.dumps(market)])
        if req.crawl > 0:
            cmd.extend(["--crawl", str(req.crawl)])
        try:
            proc = _sp.run(cmd, capture_output=True, text=True, timeout=60, env=env)
        except _sp.TimeoutExpired as exc:
            raise HTTPException(504, "OpenAEO site_check timed out after 60 seconds; try again with crawl=0") from exc
        if proc.returncode != 0 or not out_file.exists():
            log.warning("OpenAEO site_check failed for %s: %s", domain, (proc.stderr or proc.stdout).strip()[:400])
            raise HTTPException(502, "OpenAEO site_check failed")
        report = _json.loads(out_file.read_text(encoding="utf-8"))
    canonical_host = str((report.get("canonical_origin") or {}).get("canonical_host") or "").strip().lower()
    if canonical_host and not same_site_host(canonical_host, domain):
        log.warning("Ignoring cross-host canonical_host %s from /audit/openaeo for %s", canonical_host, domain)
        canonical_host = ""
    real_site = None
    try:
        # Resolve DB-verified site before render enrichment so rendered_* updates stay UPDATE-only.
        real_site = correlate.resolve_site_ref(domain=domain)
    except Exception:
        log.exception("could not resolve site ref during /audit/openaeo for %s", domain)
    _enrich_openaeo_report_with_render(
        report,
        domain,
        canonical_host or None,
        site_id=(str(real_site["site_id"]) if real_site is not None else None),
    )
    summary = correlate.compact_openaeo_summary(report)
    if canonical_host:
        try:
            site = store.load_site_by_domain(domain)
            if site is not None and canonical_host != (site.get("canonical_host") or ""):
                store.set_canonical_host(str(site["site_id"]), canonical_host)
        except Exception:
            log.exception("could not persist canonical_host from /audit/openaeo for %s", domain)
    try:
        if real_site is not None:
            snapshot_site_id = str(real_site["site_id"])
            # Append-only snapshot; never overwrites technical_seo_plans / weekly_audit_reports.
            correlate.save_audit_snapshot(snapshot_site_id, "live_openaeo", report, summary)
            health = correlate.compute_site_health(site_id=snapshot_site_id) or {}
            h = health.get("health") or {}
            report["aeo_surface_score"] = summary.get("aeo_surface_score")
            report["unified_score"] = h.get("unified_score")
            report["unified_grade"] = h.get("unified_grade")
            report["subscores"] = h.get("subscores")
            report["coverage_pct"] = h.get("coverage_pct")
            report["blockers"] = h.get("blockers")
    except Exception:
        log.exception("could not persist snapshot/health from /audit/openaeo for %s", domain)
    if "aeo_surface_score" not in report:
        report["aeo_surface_score"] = summary.get("aeo_surface_score")
    if "aeo_surface_breakdown" not in report:
        report["aeo_surface_breakdown"] = summary.get("aeo_surface_breakdown")
    if "js_shell_suspected" not in report:
        report["js_shell_suspected"] = bool(summary.get("js_shell_suspected"))
    if "js_shell_reasons" not in report:
        report["js_shell_reasons"] = list(summary.get("js_shell_reasons") or [])
    return report


class KeywordResearchRequest(BaseModel):
    domain: str
    niche: str = ""
    language: str = "en"
    ar_dialect: str = "msa"
    site_id: str | None = None
    existing_topics: list[str] = Field(default_factory=list)
    topic_hint: str = ""
    max_keywords: int = 3


@app.post("/research/keywords", dependencies=[Depends(require_token)])
def research_keywords_route(req: KeywordResearchRequest) -> dict:
    tenant_id = None
    if req.site_id:
        try:
            site = store.load_site(req.site_id)
            if site is not None:
                tenant_id = site.get("tenant_id")
        except Exception:
            tenant_id = None
    return discover_keywords(
        domain=req.domain,
        niche=req.niche,
        language=req.language,
        ar_dialect=req.ar_dialect,
        site_id=req.site_id,
        tenant_id=tenant_id,
        existing_topics=req.existing_topics,
        topic_hint=req.topic_hint,
        max_keywords=req.max_keywords,
    )


class SiteHealthRequest(BaseModel):
    site_id: UUID | None = None
    domain: str | None = None


@app.post("/site/health", dependencies=[Depends(require_token)])
def site_health(req: SiteHealthRequest) -> dict:
    if not req.site_id and not (req.domain or "").strip():
        raise HTTPException(422, "site_id or domain is required")
    result = correlate.compute_site_health(
        site_id=str(req.site_id) if req.site_id else None, domain=req.domain
    )
    if result is None:
        raise HTTPException(404, "Unknown or inactive site")
    return result


@app.get("/site/audit/latest", dependencies=[Depends(require_token)])
def site_audit_latest(site_id: str | None = None, domain: str | None = None) -> dict:
    if not site_id and not (domain or "").strip():
        raise HTTPException(422, "site_id or domain query parameter is required")
    result = correlate.latest_audit_snapshots(site_id=site_id, domain=domain)
    if result is None:
        raise HTTPException(404, "Unknown or inactive site")
    return result


class KeywordMapRequest(BaseModel):
    site_id: UUID | None = None
    domain: str | None = None
    keywords: list[str] = Field(default_factory=list)


@app.post("/keywords/map-existing", dependencies=[Depends(require_token)])
def keywords_map_existing(req: KeywordMapRequest) -> dict:
    if not req.site_id and not (req.domain or "").strip():
        raise HTTPException(422, "site_id or domain is required")
    if not req.keywords:
        raise HTTPException(422, "keywords must contain at least one keyword")
    result = correlate.map_keywords(
        site_id=str(req.site_id) if req.site_id else None,
        domain=req.domain,
        keywords=req.keywords,
    )
    if result is None:
        raise HTTPException(404, "Unknown or inactive site")
    return result


# --- Phase B #2: Focused First-Party Backlink Index endpoints (excluded from ALLOWED_WORKER_PATHS) ---

_BACKLINK_SORT_MAP: dict[str, str] = {
    "last_seen_at": "last_seen_at",
    "first_seen_at": "first_seen_at",
    "anchor_text": "anchor_text",
}
_BACKLINK_ALLOWED_STATUS = frozenset({"active", "lost", "broken_target", "blocked", "unverified"})
_BACKLINK_ALLOWED_LINK_TYPES = frozenset({"dofollow", "nofollow", "sponsored", "ugc", "redirect"})


class BacklinkSeedRequest(BaseModel):
    site_id: UUID
    sources: list[str] = Field(default_factory=lambda: ["site_brain", "gsc", "searxng", "sitemap"])
    extra_urls: list[str] = Field(default_factory=list, max_length=50)


class BacklinkCrawlRunRequest(BaseModel):
    site_id: UUID
    max_pages: int = Field(default=25, ge=1, le=100)


class BacklinkVerifyRunRequest(BaseModel):
    site_id: UUID
    limit: int = Field(default=50, ge=1, le=100)


class BacklinkAuthorityRecomputeRequest(BaseModel):
    site_id: UUID
    edges_path: str | None = None


def _load_backlink_site(site_id: str) -> dict[str, Any]:
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    site["site_id"] = site_id
    return site


@app.get("/backlinks/site/{site_id}/summary", dependencies=[Depends(require_token)])
def backlinks_site_summary(site_id: UUID) -> dict:
    from worker.backlinks import AUTHORITY_LABEL, RELIABILITY_LABEL

    sid = str(site_id)
    site = _load_backlink_site(sid)
    tid = str(site["tenant_id"])
    with store.transaction() as cur:
        cur.execute(
            """
            SELECT domain, boostrank_authority, authority_status, referring_domains,
                   dofollow_referring_domains, active_backlinks, lost_backlinks,
                   broken_target_links, graph_nodes, graph_edges, cc_snapshot_id, computed_at
              FROM domain_metrics
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid AND is_target_site = TRUE
             LIMIT 1
            """,
            (sid, tid),
        )
        dm = cur.fetchone()
        cur.execute(
            """
            SELECT link_source_id::text AS link_source_id, source_type, snapshot_id, status,
                   urls_processed, edges_discovered, started_at, completed_at
              FROM link_sources
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid
             ORDER BY started_at DESC
             LIMIT 1
            """,
            (sid, tid),
        )
        lc = cur.fetchone()
    prov = provenance.get_site_provenance_summary(sid, tenant_id=tid)
    bl_gaps = [g for g in (prov.get("open_gaps") or []) if g.get("source_key") in ("first_party_backlinks", "common_crawl_backlinks", "focused_backlink_crawler")]
    row = dict(dm) if dm else {}
    return {
        "site_id": sid,
        "domain": site["domain"],
        "label": AUTHORITY_LABEL,
        "reliability": RELIABILITY_LABEL,
        "boostrank_authority": float(row["boostrank_authority"]) if row.get("boostrank_authority") is not None else None,
        "authority_status": str(row.get("authority_status") or "insufficient_graph"),
        "referring_domains": int(row.get("referring_domains") or 0),
        "dofollow_referring_domains": int(row.get("dofollow_referring_domains") or 0),
        "active_backlinks": int(row.get("active_backlinks") or 0),
        "lost_backlinks": int(row.get("lost_backlinks") or 0),
        "broken_target_links": int(row.get("broken_target_links") or 0),
        "graph_nodes": int(row.get("graph_nodes") or 0),
        "graph_edges": int(row.get("graph_edges") or 0),
        "cc_snapshot_id": row.get("cc_snapshot_id"),
        "computed_at": row["computed_at"].isoformat() if row.get("computed_at") else None,
        "latest_crawl": (
            {
                **dict(lc),
                "started_at": lc["started_at"].isoformat() if lc.get("started_at") else None,
                "completed_at": lc["completed_at"].isoformat() if lc.get("completed_at") else None,
            }
            if lc
            else None
        ),
        "open_gaps": bl_gaps,
    }


@app.get("/backlinks/site/{site_id}/edges", dependencies=[Depends(require_token)])
def backlinks_site_edges(
    site_id: UUID,
    status: str | None = None,
    link_type: str | None = None,
    source_apex: str | None = None,
    sort: str = "last_seen_at",
    order: str = "desc",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.backlinks import AUTHORITY_LABEL, RELIABILITY_LABEL

    if sort not in _BACKLINK_SORT_MAP:
        raise HTTPException(422, f"Invalid sort key; allowed: {sorted(_BACKLINK_SORT_MAP)}")
    order_sql = "ASC" if str(order).lower() == "asc" else ("DESC" if str(order).lower() == "desc" else "")
    if not order_sql:
        raise HTTPException(422, "Invalid order; must be asc or desc")
    if status and status not in _BACKLINK_ALLOWED_STATUS:
        raise HTTPException(422, "Invalid status filter")
    if link_type and link_type not in _BACKLINK_ALLOWED_LINK_TYPES:
        raise HTTPException(422, "Invalid link_type filter")

    sid = str(site_id)
    site = _load_backlink_site(sid)
    tid = str(site["tenant_id"])
    clauses = ["target_site_id = %s::uuid", "tenant_id = %s::uuid"]
    params: list[Any] = [sid, tid]
    if status:
        clauses.append("status = %s")
        params.append(status)
    if link_type:
        clauses.append("link_type = %s")
        params.append(link_type)
    if source_apex:
        clauses.append("source_apex_domain = %s")
        params.append(normalize_domain(source_apex))
    where_sql = " AND ".join(clauses)
    col_sql = _BACKLINK_SORT_MAP[sort]

    with store.transaction() as cur:
        cur.execute(f"SELECT COUNT(*) AS total FROM backlink_edges WHERE {where_sql}", tuple(params))
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            f"""
            SELECT edge_id::text AS edge_id, source_url, source_host, source_apex_domain,
                   target_url, anchor_text, rel_nofollow, rel_sponsored, rel_ugc, link_type,
                   status, http_status, target_http_status, redirect_target_url,
                   discovery_source, discovery_snapshot, source_language, source_country,
                   is_js_rendered, first_seen_at, last_seen_at, last_verified_at, lost_at
              FROM backlink_edges
             WHERE {where_sql}
             ORDER BY {col_sql} {order_sql}, edge_id DESC
             LIMIT %s OFFSET %s
            """,
            (*params, int(limit), int(offset)),
        )
        items = []
        for r in cur.fetchall():
            d = dict(r)
            for ts_key in ("first_seen_at", "last_seen_at", "last_verified_at", "lost_at"):
                if d.get(ts_key) is not None and hasattr(d[ts_key], "isoformat"):
                    d[ts_key] = d[ts_key].isoformat()
            items.append(d)
    return {
        "items": items,
        "total": total,
        "limit": int(limit),
        "offset": int(offset),
        "label": AUTHORITY_LABEL,
        "reliability": RELIABILITY_LABEL,
    }


@app.get("/backlinks/site/{site_id}/domains", dependencies=[Depends(require_token)])
def backlinks_site_domains(
    site_id: UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.backlinks import AUTHORITY_LABEL, RELIABILITY_LABEL

    sid = str(site_id)
    site = _load_backlink_site(sid)
    tid = str(site["tenant_id"])
    with store.transaction() as cur:
        cur.execute(
            "SELECT COUNT(*) AS total FROM domain_metrics WHERE site_id = %s::uuid AND tenant_id = %s::uuid",
            (sid, tid),
        )
        total = int((cur.fetchone() or {}).get("total") or 0)
        cur.execute(
            """
            SELECT domain, is_target_site, boostrank_authority, authority_status,
                   referring_domains, dofollow_referring_domains, active_backlinks,
                   lost_backlinks, broken_target_links, computed_at
              FROM domain_metrics
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid
             ORDER BY boostrank_authority DESC NULLS LAST, referring_domains DESC, domain ASC
             LIMIT %s OFFSET %s
            """,
            (sid, tid, int(limit), int(offset)),
        )
        items = []
        for r in cur.fetchall():
            d = dict(r)
            if d.get("boostrank_authority") is not None:
                d["boostrank_authority"] = float(d["boostrank_authority"])
            if d.get("computed_at") is not None and hasattr(d["computed_at"], "isoformat"):
                d["computed_at"] = d["computed_at"].isoformat()
            items.append(d)
    return {
        "items": items,
        "total": total,
        "limit": int(limit),
        "offset": int(offset),
        "label": AUTHORITY_LABEL,
        "reliability": RELIABILITY_LABEL,
    }


@app.post("/backlinks/seed", dependencies=[Depends(require_token)])
def backlinks_seed(req: BacklinkSeedRequest) -> dict:
    from worker.backlinks import frontier

    bad_sources = [s for s in req.sources if str(s).strip().lower() not in frontier.ALLOWED_SEED_SOURCES]
    if bad_sources:
        raise HTTPException(422, f"Invalid seed source(s): {bad_sources}")
    sid = str(req.site_id)
    site = _load_backlink_site(sid)
    tid = str(site["tenant_id"])

    if req.extra_urls:
        for raw_u in req.extra_urls:
            if not frontier._is_valid_public_seed(str(raw_u), validate_public=True):
                raise HTTPException(400, "extra_urls contains an invalid or non-public URL")

    urls_by_source, rejected_collect = frontier.collect_seed_urls(
        site, req.sources, extra_urls=req.extra_urls
    )
    res = frontier.seed_frontier(tid, sid, urls_by_source, validate_public=True)
    return {
        "site_id": sid,
        "seeded": res["seeded"],
        "skipped": res["skipped"],
        "rejected": res["rejected"] + rejected_collect,
        "by_source": res["by_source"],
    }


@app.post("/backlinks/crawl/run", dependencies=[Depends(require_token)])
def backlinks_crawl_run(req: BacklinkCrawlRunRequest) -> dict:
    from worker.backlinks import crawler

    site = _load_backlink_site(str(req.site_id))
    return crawler.run_crawl(site, max_pages=req.max_pages)


@app.post("/backlinks/verify/run", dependencies=[Depends(require_token)])
def backlinks_verify_run(req: BacklinkVerifyRunRequest) -> dict:
    from worker.backlinks import verifier

    site = _load_backlink_site(str(req.site_id))
    return verifier.run_verification(site, limit=req.limit)


@app.post("/backlinks/authority/recompute", dependencies=[Depends(require_token)])
def backlinks_authority_recompute(req: BacklinkAuthorityRecomputeRequest) -> dict:
    from worker.backlinks import authority

    sid = str(req.site_id)
    site = _load_backlink_site(sid)
    if req.edges_path:
        try:
            authority.validate_edges_path(req.edges_path, sid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return authority.recompute_site_authority(site, edges_path=req.edges_path)


# --- Phase B #3: Visibility & Rank Worker (excluded from Telegram ALLOWED_WORKER_PATHS) ---


class VisibilityTargetsSeedRequest(BaseModel):
    site_id: UUID
    sources: list[str] = Field(default_factory=lambda: ["gsc", "content_calendar", "site_brain"])
    extra_queries: list[str] = Field(default_factory=list, max_length=25)
    locale: str | None = Field(default=None, max_length=16)
    country: str | None = Field(default=None, min_length=2, max_length=3)


class VisibilityGscSyncRequest(BaseModel):
    site_id: UUID
    days: int = Field(default=7, ge=1, le=90)
    dimension_grain: Literal["full", "compact"] = "full"
    search_type: Literal["web", "image", "video", "news"] = "web"


class VisibilitySearxngRunRequest(BaseModel):
    site_id: UUID
    limit: int = Field(default=15, ge=1, le=25)
    engines: list[str] | None = Field(default=None, max_length=5)
    force_refresh: bool = False


def _load_visibility_site(site_id: str) -> dict[str, Any]:
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    return site


@app.get("/visibility/site/{site_id}/summary", dependencies=[Depends(require_token)])
def visibility_site_summary(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    dimension_grain: str = Query(default="full"),
    search_type: str = Query(default="web"),
) -> dict:
    from worker.visibility import reporting

    sid = str(site_id)
    site = _load_visibility_site(sid)
    try:
        return reporting.get_visibility_summary(
            sid, str(site["tenant_id"]), days=days, dimension_grain=dimension_grain, search_type=search_type
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/visibility/site/{site_id}/gsc-queries", dependencies=[Depends(require_token)])
def visibility_site_gsc_queries(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    dimension_grain: str = Query(default="full"),
    bucket: str | None = None,
    device: str | None = None,
    country: str | None = None,
    search_type: str | None = None,
    sort: str = "impressions",
    order: str = "desc",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.visibility import reporting

    sid = str(site_id)
    site = _load_visibility_site(sid)
    try:
        return reporting.list_gsc_queries(
            sid,
            str(site["tenant_id"]),
            days=days,
            dimension_grain=dimension_grain,
            bucket=bucket,
            device=device,
            country=country,
            search_type=search_type,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/visibility/site/{site_id}/serp-snapshots", dependencies=[Depends(require_token)])
def visibility_site_serp_snapshots(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    status: str | None = None,
    query_type: str | None = None,
    include_rankings: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.visibility import reporting

    sid = str(site_id)
    site = _load_visibility_site(sid)
    try:
        return reporting.list_serp_snapshots(
            sid,
            str(site["tenant_id"]),
            days=days,
            status=status,
            query_type=query_type,
            include_rankings=include_rankings,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/visibility/site/{site_id}/targets", dependencies=[Depends(require_token)])
def visibility_site_targets(
    site_id: UUID,
    is_active: bool | None = None,
    query_source: str | None = None,
    query_type: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.visibility import reporting

    sid = str(site_id)
    site = _load_visibility_site(sid)
    try:
        return reporting.list_visibility_targets(
            sid,
            str(site["tenant_id"]),
            is_active=is_active,
            query_source=query_source,
            query_type=query_type,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/visibility/targets/seed", dependencies=[Depends(require_token)])
def visibility_targets_seed(req: VisibilityTargetsSeedRequest) -> dict:
    from worker.visibility import targets

    sid = str(req.site_id)
    site = _load_visibility_site(sid)
    try:
        return targets.seed_visibility_targets(
            sid,
            site,
            sources=req.sources,
            extra_queries=req.extra_queries,
            locale=req.locale,
            country=req.country,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/visibility/gsc/sync", dependencies=[Depends(require_token)])
def visibility_gsc_sync(req: VisibilityGscSyncRequest) -> dict:
    from worker.visibility import VisibilityQuotaError, gsc_queries

    sid = str(req.site_id)
    site = _load_visibility_site(sid)
    try:
        return gsc_queries.sync_gsc_query_positions(
            sid,
            site,
            days=req.days,
            dimension_grain=req.dimension_grain,
            search_type=req.search_type,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except VisibilityQuotaError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "status": "denied",
                "reason": exc.reason,
                "source_key": exc.source_key,
                "backoff_until": exc.backoff_until,
                "reliability": "unverified",
            },
        )


@app.post("/visibility/searxng/run", dependencies=[Depends(require_token)])
def visibility_searxng_run(req: VisibilitySearxngRunRequest) -> dict:
    from worker.visibility import VisibilityQuotaError, searxng_runner

    sid = str(req.site_id)
    site = _load_visibility_site(sid)
    try:
        return searxng_runner.run_searxng_visibility(
            sid,
            site,
            limit=req.limit,
            engines=req.engines,
            force_refresh=req.force_refresh,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except VisibilityQuotaError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "status": "denied",
                "reason": exc.reason,
                "source_key": exc.source_key,
                "backoff_until": exc.backoff_until,
                "reliability": "unverified",
            },
        )


# --- Phase B #4: JS Rendering Scale, Accessibility, Clarity & First-Party RUM ---
# All internal routes below are excluded from worker/bot/models.py:ALLOWED_WORKER_PATHS.
# Only POST/OPTIONS /rum/collect are public (keyed by rum_write_key + strict exact-origin CORS).


def _load_b4_site(site_id: str) -> dict[str, Any]:
    site = store.load_site(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    site["site_id"] = site_id
    return site


class RenderQueueSeedRequest(BaseModel):
    site_id: UUID
    sources: list[str] = Field(default_factory=lambda: ["sync_thin"])
    extra_urls: list[str] = Field(default_factory=list, max_length=50)


class RenderQueueRunRequest(BaseModel):
    site_id: UUID
    limit: int = Field(default=10, ge=1, le=25)
    scroll_lazy: bool = True


class AccessibilityAuditRequest(BaseModel):
    site_id: UUID
    url: str


class TelemetryConfigRequest(BaseModel):
    clarity_enabled: bool | None = None
    clarity_project_id: str | None = None
    clarity_consent_required: bool | None = None
    rum_enabled: bool | None = None
    rum_sample_rate: float | None = Field(default=None, gt=0.0, le=1.0)
    rum_allowed_origins: list[str] | None = Field(default=None, max_length=10)
    rum_consent_required: bool | None = None
    rotate_rum_key: bool = False


@app.post("/rendering/queue/seed", dependencies=[Depends(require_token)])
def rendering_queue_seed(req: RenderQueueSeedRequest) -> dict:
    from worker.rendering import queue

    sid = str(req.site_id)
    site = _load_b4_site(sid)
    try:
        return queue.seed_render_queue(sid, site, sources=req.sources, extra_urls=req.extra_urls)
    except ValueError as exc:
        msg = str(exc)
        code = 422 if "unsupported seed source" in msg or "extra_urls" in msg else 400
        raise HTTPException(code, msg) from exc


@app.post("/rendering/queue/run", dependencies=[Depends(require_token)])
def rendering_queue_run(req: RenderQueueRunRequest) -> dict:
    from worker.rendering import RenderingQuotaError, runner

    sid = str(req.site_id)
    site = _load_b4_site(sid)
    try:
        return runner.run_render_batch(sid, site, limit=req.limit, scroll_lazy=req.scroll_lazy)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RenderingQuotaError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "status": "denied",
                "reason": exc.reason,
                "source_key": exc.source_key,
                "backoff_until": exc.backoff_until,
                "reliability": "unverified",
            },
        )


@app.get("/rendering/site/{site_id}/summary", dependencies=[Depends(require_token)])
def rendering_site_summary(site_id: UUID) -> dict:
    from worker.rendering import queue

    sid = str(site_id)
    site = _load_b4_site(sid)
    return queue.get_render_summary(sid, str(site["tenant_id"]))


@app.get("/rendering/site/{site_id}/queue", dependencies=[Depends(require_token)])
def rendering_site_queue(
    site_id: UUID,
    status: str | None = None,
    source_kind: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.rendering import queue

    sid = str(site_id)
    site = _load_b4_site(sid)
    try:
        return queue.list_render_queue(
            sid,
            str(site["tenant_id"]),
            status=status,
            source_kind=source_kind,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/accessibility/audit", dependencies=[Depends(require_token)])
def accessibility_audit_route(req: AccessibilityAuditRequest) -> dict:
    from worker.rendering import RenderingQuotaError, accessibility

    sid = str(req.site_id)
    site = _load_b4_site(sid)
    try:
        return accessibility.run_accessibility_audit(sid, site, req.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RenderingQuotaError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "status": "denied",
                "reason": exc.reason,
                "source_key": exc.source_key,
                "backoff_until": exc.backoff_until,
                "reliability": "unverified",
            },
        )


@app.get("/accessibility/site/{site_id}/summary", dependencies=[Depends(require_token)])
def accessibility_site_summary(
    site_id: UUID,
    days: int = Query(default=30, ge=1, le=90),
) -> dict:
    from worker.rendering import accessibility

    sid = str(site_id)
    site = _load_b4_site(sid)
    return accessibility.get_accessibility_summary(sid, str(site["tenant_id"]), days=days)


@app.get("/accessibility/site/{site_id}/audits", dependencies=[Depends(require_token)])
def accessibility_site_audits(
    site_id: UUID,
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.rendering import accessibility

    sid = str(site_id)
    site = _load_b4_site(sid)
    try:
        return accessibility.list_accessibility_audits(
            sid,
            str(site["tenant_id"]),
            status=status,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/telemetry/site/{site_id}/config", dependencies=[Depends(require_token)])
def telemetry_site_config_upsert(site_id: UUID, req: TelemetryConfigRequest) -> dict:
    from worker.telemetry import rum

    sid = str(site_id)
    site = _load_b4_site(sid)
    try:
        return rum.upsert_site_telemetry_config(
            sid,
            str(site["tenant_id"]),
            clarity_enabled=req.clarity_enabled,
            clarity_project_id=req.clarity_project_id,
            clarity_consent_required=req.clarity_consent_required,
            rum_enabled=req.rum_enabled,
            rum_sample_rate=req.rum_sample_rate,
            rum_allowed_origins=req.rum_allowed_origins,
            rum_consent_required=req.rum_consent_required,
            rotate_rum_key=req.rotate_rum_key,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/telemetry/site/{site_id}/config", dependencies=[Depends(require_token)])
def telemetry_site_config_get(site_id: UUID) -> dict:
    from worker.telemetry import rum

    sid = str(site_id)
    site = _load_b4_site(sid)
    return rum.get_site_telemetry_config(sid, str(site["tenant_id"]))


@app.get("/telemetry/site/{site_id}/snippets", dependencies=[Depends(require_token)])
def telemetry_site_snippets(site_id: UUID) -> dict:
    from worker.telemetry import clarity, rum

    sid = str(site_id)
    site = _load_b4_site(sid)
    cfg = rum.get_site_telemetry_config(sid, str(site["tenant_id"]))
    clarity_snippet = (
        clarity.generate_clarity_snippet(
            cfg["clarity_project_id"],
            consent_required=bool(cfg.get("clarity_consent_required", True)),
        )
        if cfg.get("clarity_project_id")
        else None
    )
    collect_base = os.environ.get("RUM_COLLECT_URL", "").strip()
    if not collect_base:
        pub_host = os.environ.get("N8N_HOST", "").strip()
        collect_base = f"https://{pub_host}/rum/collect" if pub_host else "/rum/collect"
    rum_snippet = (
        rum.generate_rum_snippet(
            cfg["rum_write_key"],
            collect_url=collect_base,
            sample_rate=float(cfg.get("rum_sample_rate") or 1.0),
            consent_required=bool(cfg.get("rum_consent_required", False)),
        )
        if cfg.get("rum_write_key")
        else None
    )
    return {
        "site_id": sid,
        "clarity": {
            "enabled": bool(cfg.get("clarity_enabled")),
            "install_status": cfg.get("clarity_install_status"),
            "consent_required": bool(cfg.get("clarity_consent_required", True)),
            "snippet": clarity_snippet,
            "caveats": clarity.CLARITY_CAVEATS,
        },
        "rum": {
            "enabled": bool(cfg.get("rum_enabled")),
            "sample_rate": float(cfg.get("rum_sample_rate") or 1.0),
            "consent_required": bool(cfg.get("rum_consent_required", False)),
            "collect_url": collect_base,
            "snippet": rum_snippet,
            "caveats": rum.RUM_LEGAL_CAVEAT,
        },
    }


@app.options("/rum/collect")
def rum_collect_options(request: Request) -> Response:
    from worker.telemetry import rum

    origin = request.headers.get("origin")
    hdrs = {k: v for k, v in request.headers.items()}
    peer = request.client.host if request.client else ""
    status_code, cors_headers = rum.check_preflight_origin(origin, client_ip=peer, headers=hdrs)
    return Response(status_code=status_code, headers=cors_headers)


@app.post("/rum/collect")
async def rum_collect_post(request: Request) -> Response:
    from starlette.concurrency import run_in_threadpool

    from worker.telemetry import rum

    # Streaming body cap: never trust Content-Length alone (chunked bypass).
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > rum.MAX_RUM_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "payload too large"})

    hdrs = {k: v for k, v in request.headers.items()}
    peer = request.client.host if request.client else ""
    status_code, resp_headers, err_body = await run_in_threadpool(
        rum.ingest_rum_beacon,
        bytes(buf),
        headers=hdrs,
        client_ip=peer,
    )
    if err_body is not None:
        return JSONResponse(status_code=status_code, content=err_body, headers=resp_headers)
    return Response(status_code=status_code, headers=resp_headers)


@app.get("/rum/site/{site_id}/summary", dependencies=[Depends(require_token)])
def rum_site_summary(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    device_class: str | None = None,
) -> dict:
    from worker.telemetry import rum

    sid = str(site_id)
    site = _load_b4_site(sid)
    try:
        return rum.get_rum_summary(
            sid,
            str(site["tenant_id"]),
            days=days,
            device_class=device_class,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# --- Phase B #5: LLM-Assisted GEO Citation Probes (excluded from ALLOWED_WORKER_PATHS) ---


class GeoProbeRunRequest(BaseModel):
    site_id: UUID
    limit: int = Field(default=5, ge=1, le=10)
    query_type: Literal["branded", "non_branded"] | None = None
    device_class: Literal["desktop", "mobile", "tablet"] = "desktop"
    reuse_serp_snapshot: bool = True
    force_refresh: bool = False


@app.post("/geo/probes/run", dependencies=[Depends(require_token)])
def geo_probes_run(req: GeoProbeRunRequest) -> dict:
    from worker.geo import GeoProbeQuotaError, runner

    sid = str(req.site_id)
    site = _load_b4_site(sid)
    try:
        return runner.run_geo_probes(
            sid,
            site,
            limit=req.limit,
            query_type=req.query_type,
            device_class=req.device_class,
            reuse_serp_snapshot=req.reuse_serp_snapshot,
            force_refresh=req.force_refresh,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except GeoProbeQuotaError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "status": "denied",
                "reason": exc.reason,
                "source_key": exc.source_key,
                "backoff_until": exc.backoff_until,
                "reliability": "unverified",
            },
        )


@app.get("/geo/probes/site/{site_id}/summary", dependencies=[Depends(require_token)])
def geo_probes_site_summary(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
) -> dict:
    from worker.geo import reporting

    sid = str(site_id)
    site = _load_b4_site(sid)
    return reporting.get_geo_probe_summary(sid, str(site["tenant_id"]), days=days)


@app.get("/geo/probes/site/{site_id}/runs", dependencies=[Depends(require_token)])
def geo_probes_site_runs(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    status: str | None = None,
    query_type: Literal["branded", "non_branded"] | None = None,
    include_citations: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.geo import reporting

    sid = str(site_id)
    site = _load_b4_site(sid)
    try:
        return reporting.list_geo_probe_runs(
            sid,
            str(site["tenant_id"]),
            days=days,
            status=status,
            query_type=query_type,
            include_citations=include_citations,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/geo/probes/site/{site_id}/citations", dependencies=[Depends(require_token)])
def geo_probes_site_citations(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    target_only: bool = False,
    domain: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from worker.geo import reporting

    sid = str(site_id)
    site = _load_b4_site(sid)
    return reporting.list_geo_citations(
        sid,
        str(site["tenant_id"]),
        days=days,
        target_only=target_only,
        domain=domain,
        limit=limit,
        offset=offset,
    )


# --- Phase B #6: Unified Reporting, Internal Dashboard & Deterministic Alerts ---
# Strictly internal (excluded from ALLOWED_WORKER_PATHS, Caddyfile, and unauthenticated GET /health).


def _authorize_b6(
    *,
    target_tenant_id: str | None = None,
    site_id: str | None = None,
    x_tenant_id: str | None = None,
    x_actor_user_id: str | None = None,
    mutating: bool = False,
    require_admin_scope: bool = False,
    require_approved_queue_access: bool = False,
) -> dict[str, Any]:
    from worker.reporting import repo as b6_repo

    try:
        return b6_repo.authorize_b6_actor(
            target_tenant_id=target_tenant_id,
            site_id=site_id,
            header_tenant_id=x_tenant_id,
            actor_user_id=x_actor_user_id,
            mutating=mutating,
            require_admin_scope=require_admin_scope,
            require_approved_queue_access=require_approved_queue_access,
        )
    except b6_repo.AuthorizationError as exc:
        raise HTTPException(exc.http_status, exc.detail) from exc


def _clean_tenant_header(x_tenant_id: str | None) -> str | None:
    if x_tenant_id is None or str(x_tenant_id).strip() == "":
        return None
    from worker.reporting import repo as b6_repo

    clean_tid = b6_repo.clean_uuid(x_tenant_id)
    if not clean_tid:
        raise HTTPException(422, "Invalid X-Tenant-Id header")
    return clean_tid


def _load_b6_site(site_id: str, x_tenant_id: str | None = None) -> dict[str, Any]:
    from worker.reporting import repo as b6_repo

    site = b6_repo.load_site_meta(site_id)
    if site is None:
        raise HTTPException(404, "Unknown or inactive site")
    clean_tid = _clean_tenant_header(x_tenant_id)
    if clean_tid and clean_tid != str(site["tenant_id"]).lower():
        raise HTTPException(404, "Unknown or inactive site")
    return site


class ReportSnapshotRequest(BaseModel):
    snapshot_kind: Literal["daily", "weekly", "manual"] = "daily"
    days: int = Field(default=28, ge=1, le=90)


class ReportSubscriptionRequest(BaseModel):
    enabled: bool = False
    require_approval: bool = True
    telegram_chat_id: int | None = None
    cadence: Literal["daily", "weekly", "alerts_only"] = "weekly"
    min_alert_severity: Literal["info", "warning", "critical"] = "warning"
    quiet_hours_start: int | None = Field(default=None, ge=0, le=23)
    quiet_hours_end: int | None = Field(default=None, ge=0, le=23)
    max_alerts_per_day: int = Field(default=5, ge=1, le=50)
    language: Literal["en", "ar"] = "en"


class AlertRuleCreateRequest(BaseModel):
    scope: Literal["site", "tenant"] = "site"
    site_id: UUID | None = None
    tenant_id: UUID | None = None
    rule_code: str
    name: str
    metric_key: str
    comparator: str
    threshold: float
    window_days: int = Field(default=7, ge=1, le=90)
    severity: Literal["info", "warning", "critical"] = "warning"
    cooldown_minutes: int = Field(default=1440, ge=15, le=43200)
    allow_unverified: bool = False
    enabled: bool = True
    notify_telegram: bool = False


class AlertRulePatchRequest(BaseModel):
    name: str | None = None
    comparator: str | None = None
    threshold: float | None = None
    window_days: int | None = Field(default=None, ge=1, le=90)
    severity: Literal["info", "warning", "critical"] | None = None
    cooldown_minutes: int | None = Field(default=None, ge=15, le=43200)
    allow_unverified: bool | None = None
    enabled: bool | None = None
    notify_telegram: bool | None = None


class AlertSeedDefaultsRequest(BaseModel):
    site_id: UUID


class AlertEvaluateRequest(BaseModel):
    site_id: UUID
    dry_run: bool = True
    take_snapshot: bool = False


class AlertEventNoteRequest(BaseModel):
    note: str | None = Field(default=None, max_length=300)


class AlertEventSnoozeRequest(BaseModel):
    minutes: int = Field(default=60, ge=15, le=10080)


class AlertDeliveryMarkSentRequest(BaseModel):
    status: Literal["sent", "failed"]
    error_code: str | None = Field(default=None, max_length=100)


@app.get("/reports/site/{site_id}/latest", dependencies=[Depends(require_token)])
def reports_site_latest(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    format: Literal["json", "telegram_preview"] = "json",
    lang: Literal["en", "ar"] = "en",
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.reporting import aggregator, formatters

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        report = aggregator.build_site_report(sid, tenant_id=site["tenant_id"], days=days)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    if not report:
        raise HTTPException(404, "Unknown or inactive site")
    if format == "telegram_preview":
        chunks = formatters.format_unified_report_html(report, lang=lang)
        return {
            "site_id": sid,
            "lang": lang,
            "overall_status": report["overall_status"],
            "chunk_count": len(chunks),
            "chunks": chunks,
        }
    return report


@app.get("/reports/site/{site_id}/history", dependencies=[Depends(require_token)])
def reports_site_history(
    site_id: UUID,
    days: int = Query(default=90, ge=1, le=365),
    metric_key: str | None = None,
    snapshot_kind: Literal["daily", "weekly", "manual"] | None = None,
    window_days: int = Query(default=7, ge=1, le=90),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.reporting import aggregator, repo as b6_repo

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        if metric_key:
            series = b6_repo.list_trend_points(
                sid, site["tenant_id"], metric_key, days=days, limit=limit, offset=offset
            )
            series["trend"] = aggregator.compute_trend_delta(
                sid, site["tenant_id"], metric_key, window_days=window_days
            )
            return series
        return b6_repo.list_report_snapshots(
            sid, site["tenant_id"], days=days, snapshot_kind=snapshot_kind, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/reports/site/{site_id}/snapshot", dependencies=[Depends(require_token)])
def reports_site_snapshot(
    site_id: UUID,
    req: ReportSnapshotRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.reporting import aggregator

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    try:
        return aggregator.create_site_snapshot(
            sid, tenant_id=site["tenant_id"], snapshot_kind=req.snapshot_kind, days=req.days
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/reports/site/{site_id}/dashboard.html", dependencies=[Depends(require_token)])
def reports_site_dashboard_html(
    site_id: UUID,
    days: int = Query(default=28, ge=1, le=90),
    lang: Literal["en", "ar"] = "en",
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> Response:
    from worker.alerts import evaluator
    from worker.reporting import aggregator, formatters

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        report = aggregator.build_site_report(sid, tenant_id=site["tenant_id"], days=days)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    if not report:
        raise HTTPException(404, "Unknown or inactive site")
    all_items = evaluator.list_site_alerts(sid, site["tenant_id"], limit=50).get("items") or []
    active = [a for a in all_items if a.get("status") in ("open", "acknowledged", "snoozed")][:20]
    html_body = formatters.render_dashboard_html(report, active_alerts=active, lang=lang)
    return Response(
        content=html_body,
        media_type="text/html; charset=utf-8",
        headers=dict(formatters.DASHBOARD_SECURITY_HEADERS),
    )


@app.get("/reports/site/{site_id}/subscription", dependencies=[Depends(require_token)])
def reports_site_subscription_get(
    site_id: UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.reporting import repo as b6_repo

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    return b6_repo.get_site_subscription(sid, site["tenant_id"])


@app.put("/reports/site/{site_id}/subscription", dependencies=[Depends(require_token)])
def reports_site_subscription_put(
    site_id: UUID,
    req: ReportSubscriptionRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.reporting import repo as b6_repo

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    try:
        return b6_repo.upsert_site_subscription(
            sid,
            site["tenant_id"],
            enabled=req.enabled,
            require_approval=req.require_approval,
            telegram_chat_id=req.telegram_chat_id,
            cadence=req.cadence,
            min_alert_severity=req.min_alert_severity,
            quiet_hours_start=req.quiet_hours_start,
            quiet_hours_end=req.quiet_hours_end,
            max_alerts_per_day=req.max_alerts_per_day,
            language=req.language,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/alerts/site/{site_id}", dependencies=[Depends(require_token)])
def alerts_site_list(
    site_id: UUID,
    status: str | None = None,
    severity: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import evaluator

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        return evaluator.list_site_alerts(
            sid, site["tenant_id"], status=status, severity=severity, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/alerts/rules", dependencies=[Depends(require_token)])
def alerts_rules_list(
    site_id: UUID | None = None,
    tenant_id: UUID | None = None,
    enabled: bool | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import rules

    sid = str(site_id) if site_id else None
    tid = str(tenant_id) if tenant_id else None
    if not sid and not tid and not x_tenant_id:
        raise HTTPException(422, "At least one of site_id, tenant_id, or X-Tenant-Id is required")
    if sid:
        site = _load_b6_site(sid, x_tenant_id)
        if tid and tid.lower() != str(site["tenant_id"]).lower():
            raise HTTPException(404, "Resource not found")
        eff_tid = str(site["tenant_id"])
    else:
        eff_tid = tid or x_tenant_id
    auth = _authorize_b6(
        target_tenant_id=eff_tid,
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        return rules.list_alert_rules(
            tenant_id=auth["tenant_id"], site_id=sid, enabled=enabled, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/alerts/rules", status_code=201, dependencies=[Depends(require_token)])
def alerts_rules_create(
    req: AlertRuleCreateRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import rules

    sid = str(req.site_id) if req.site_id else None
    body_tid = str(req.tenant_id) if req.tenant_id else None
    if x_tenant_id and body_tid and x_tenant_id.strip().lower() != body_tid.strip().lower():
        raise HTTPException(404, "Resource not found")
    if req.scope == "site":
        if not sid:
            raise HTTPException(422, "site_id is required when scope='site'")
        site = _load_b6_site(sid, x_tenant_id)
        if body_tid and body_tid.lower() != str(site["tenant_id"]).lower():
            raise HTTPException(404, "Resource not found")
        eff_tid = str(site["tenant_id"])
    else:
        if sid:
            raise HTTPException(422, "site_id must be null when scope='tenant'")
        eff_tid = body_tid or x_tenant_id
        if not eff_tid:
            raise HTTPException(422, "tenant_id or X-Tenant-Id is required when scope='tenant'")

    auth = _authorize_b6(
        target_tenant_id=eff_tid,
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
        require_admin_scope=(req.scope == "tenant"),
    )
    try:
        return rules.create_alert_rule(
            tenant_id=auth["tenant_id"],
            scope=req.scope,
            site_id=sid,
            rule_code=req.rule_code,
            name=req.name,
            metric_key=req.metric_key,
            comparator=req.comparator,
            threshold=req.threshold,
            window_days=req.window_days,
            severity=req.severity,
            cooldown_minutes=req.cooldown_minutes,
            allow_unverified=req.allow_unverified,
            enabled=req.enabled,
            notify_telegram=req.notify_telegram,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except rules.DuplicateRuleError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.patch("/alerts/rules/{rule_id}", dependencies=[Depends(require_token)])
def alerts_rules_patch(
    rule_id: UUID,
    req: AlertRulePatchRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import rules

    clean_tid = _clean_tenant_header(x_tenant_id)
    existing = rules.get_alert_rule(str(rule_id), tenant_id=clean_tid)
    if not existing:
        raise HTTPException(404, "Alert rule not found")
    _authorize_b6(
        target_tenant_id=existing["tenant_id"],
        site_id=existing.get("site_id"),
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
        require_admin_scope=(existing["scope"] == "tenant"),
    )
    try:
        updated = rules.update_alert_rule(
            str(rule_id),
            tenant_id=existing["tenant_id"],
            name=req.name,
            comparator=req.comparator,
            threshold=req.threshold,
            window_days=req.window_days,
            severity=req.severity,
            cooldown_minutes=req.cooldown_minutes,
            allow_unverified=req.allow_unverified,
            enabled=req.enabled,
            notify_telegram=req.notify_telegram,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Alert rule not found")
    return updated


@app.delete("/alerts/rules/{rule_id}", dependencies=[Depends(require_token)])
def alerts_rules_delete(
    rule_id: UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import rules

    clean_tid = _clean_tenant_header(x_tenant_id)
    existing = rules.get_alert_rule(str(rule_id), tenant_id=clean_tid)
    if not existing:
        raise HTTPException(404, "Alert rule not found")
    _authorize_b6(
        target_tenant_id=existing["tenant_id"],
        site_id=existing.get("site_id"),
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
        require_admin_scope=(existing["scope"] == "tenant"),
    )
    rules.delete_alert_rule(str(rule_id), tenant_id=existing["tenant_id"])
    return {"deleted": True, "rule_id": str(rule_id)}


@app.post("/alerts/rules/seed-defaults", dependencies=[Depends(require_token)])
def alerts_rules_seed_defaults(
    req: AlertSeedDefaultsRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import rules

    sid = str(req.site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    return rules.seed_default_rules(sid, site["tenant_id"])


@app.post("/alerts/evaluate", dependencies=[Depends(require_token)])
def alerts_evaluate(
    req: AlertEvaluateRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import evaluator

    sid = str(req.site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    return evaluator.evaluate_site_alerts(
        sid, tenant_id=site["tenant_id"], dry_run=req.dry_run, take_snapshot=req.take_snapshot
    )


@app.post("/alerts/events/{event_id}/ack", dependencies=[Depends(require_token)])
def alerts_event_ack(
    event_id: UUID,
    req: AlertEventNoteRequest | None = None,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import evaluator

    clean_tid = _clean_tenant_header(x_tenant_id)
    ev = evaluator.get_alert_event(str(event_id), tenant_id=clean_tid)
    if not ev:
        raise HTTPException(404, "Alert event not found")
    auth = _authorize_b6(
        target_tenant_id=ev["tenant_id"],
        site_id=ev["site_id"],
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    try:
        updated = evaluator.ack_alert_event(
            str(event_id), tenant_id=ev["tenant_id"], actor_user_id=auth["user_id"]
        )
    except evaluator.ConflictStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Alert event not found")
    return updated


@app.post("/alerts/events/{event_id}/resolve", dependencies=[Depends(require_token)])
def alerts_event_resolve(
    event_id: UUID,
    req: AlertEventNoteRequest | None = None,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import evaluator

    clean_tid = _clean_tenant_header(x_tenant_id)
    ev = evaluator.get_alert_event(str(event_id), tenant_id=clean_tid)
    if not ev:
        raise HTTPException(404, "Alert event not found")
    _authorize_b6(
        target_tenant_id=ev["tenant_id"],
        site_id=ev["site_id"],
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    try:
        updated = evaluator.resolve_alert_event(
            str(event_id), note=(req.note if req else None), tenant_id=ev["tenant_id"]
        )
    except evaluator.ConflictStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Alert event not found")
    return updated


@app.post("/alerts/events/{event_id}/snooze", dependencies=[Depends(require_token)])
def alerts_event_snooze(
    event_id: UUID,
    req: AlertEventSnoozeRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import evaluator

    clean_tid = _clean_tenant_header(x_tenant_id)
    ev = evaluator.get_alert_event(str(event_id), tenant_id=clean_tid)
    if not ev:
        raise HTTPException(404, "Alert event not found")
    _authorize_b6(
        target_tenant_id=ev["tenant_id"],
        site_id=ev["site_id"],
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
    )
    try:
        updated = evaluator.snooze_alert_event(
            str(event_id), minutes=req.minutes, tenant_id=ev["tenant_id"]
        )
    except evaluator.ConflictStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Alert event not found")
    return updated


@app.get("/alerts/site/{site_id}/deliveries", dependencies=[Depends(require_token)])
def alerts_site_deliveries(
    site_id: UUID,
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import delivery

    sid = str(site_id)
    site = _load_b6_site(sid, x_tenant_id)
    _authorize_b6(
        target_tenant_id=site["tenant_id"],
        site_id=sid,
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
    )
    try:
        return delivery.list_site_deliveries(
            sid, site["tenant_id"], status=status, limit=limit, offset=offset
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/alerts/deliveries/{delivery_id}/approve", dependencies=[Depends(require_token)])
def alerts_delivery_approve(
    delivery_id: UUID,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import delivery

    clean_tid = _clean_tenant_header(x_tenant_id)
    existing = delivery.get_delivery(str(delivery_id), tenant_id=clean_tid)
    if not existing:
        raise HTTPException(404, "Delivery not found")
    auth = _authorize_b6(
        target_tenant_id=existing["tenant_id"],
        site_id=existing["site_id"],
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
        require_admin_scope=True,
    )
    try:
        updated = delivery.approve_delivery(
            str(delivery_id), tenant_id=existing["tenant_id"], actor_user_id=auth["user_id"]
        )
    except delivery.DeliveryStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Delivery not found")
    return updated


@app.get("/alerts/deliveries/approved", dependencies=[Depends(require_token)])
def alerts_deliveries_approved(
    limit: int = Query(default=20, ge=1, le=100),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import delivery

    auth = _authorize_b6(
        x_tenant_id=x_tenant_id,
        x_actor_user_id=x_actor_user_id,
        require_approved_queue_access=True,
    )
    return delivery.list_approved_deliveries(tenant_id=auth["tenant_id"], limit=limit)


@app.post("/alerts/deliveries/{delivery_id}/mark-sent", dependencies=[Depends(require_token)])
def alerts_delivery_mark_sent(
    delivery_id: UUID,
    req: AlertDeliveryMarkSentRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_actor_user_id: str | None = Header(default=None, alias="X-Actor-User-Id"),
) -> dict:
    from worker.alerts import delivery

    clean_tid = _clean_tenant_header(x_tenant_id)
    existing = delivery.get_delivery(str(delivery_id), tenant_id=clean_tid)
    if not existing:
        raise HTTPException(404, "Delivery not found")
    _authorize_b6(
        target_tenant_id=existing["tenant_id"],
        site_id=existing["site_id"],
        x_tenant_id=clean_tid,
        x_actor_user_id=x_actor_user_id,
        mutating=True,
        require_admin_scope=True,
    )
    try:
        updated = delivery.mark_delivery_sent(
            str(delivery_id),
            status=req.status,
            error_code=req.error_code,
            tenant_id=existing["tenant_id"],
        )
    except delivery.DeliveryStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not updated:
        raise HTTPException(404, "Delivery not found")
    return updated
