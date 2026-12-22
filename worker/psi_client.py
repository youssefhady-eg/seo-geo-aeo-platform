"""Cached, quota-guarded, concurrency-bounded PageSpeed Insights v5 proxy.

Preserves strict Lab (Lighthouse) vs Field (CrUX) separation and returns the
exact PSI v5 JSON envelope shape expected by WF03 ``Merge CWV & AEO Findings``.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from adapters.shared.extractor_client import _resolve_public
from worker import provenance
from worker.urls import canonical_url, same_site_host

log = logging.getLogger("worker.psi_client")

_PSI_ENDPOINT = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
_STRATEGIES = frozenset({"mobile", "desktop"})
_CRUX_METRIC_KEYS = (
    "LARGEST_CONTENTFUL_PAINT_MS",
    "CUMULATIVE_LAYOUT_SHIFT_SCORE",
    "INTERACTION_TO_NEXT_PAINT",
)
_LAB_AUDIT_KEYS = (
    "largest-contentful-paint",
    "cumulative-layout-shift",
    "interaction-to-next-paint",
    "server-response-time",
    "total-blocking-time",
    "largest-contentful-paint-element",
)

_SEM_LOCK = threading.Lock()
_SEM_LIMIT: int | None = None
_SEM: threading.Semaphore | None = None


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
        return val if val > 0 else default
    except (TypeError, ValueError):
        log.warning("Invalid integer for %s; using default %d", name, default)
        return default


def _api_key() -> str:
    raw = str(os.environ.get("PAGESPEED_API_KEY") or "").strip()
    if not raw or raw.upper().startswith("CHANGE_ME"):
        return ""
    return raw


def _config() -> dict[str, Any]:
    key = _api_key()
    return {
        "api_key": key,
        "cache_ttl": _env_positive_int("PSI_CACHE_TTL_SECONDS", 86_400),
        "site_daily_cap": _env_positive_int("PSI_SITE_DAILY_CAP", 10),
        "global_daily_cap": _env_positive_int("PSI_GLOBAL_DAILY_CAP", 25_000 if key else 25),
        "max_concurrent": _env_positive_int("PSI_MAX_CONCURRENT", 2),
    }


def _get_semaphore(limit: int) -> threading.Semaphore:
    global _SEM_LIMIT, _SEM
    with _SEM_LOCK:
        if _SEM is None or _SEM_LIMIT != limit:
            _SEM_LIMIT = limit
            _SEM = threading.Semaphore(limit)
        return _SEM


def _validate_target(url: str, domain: str, strategy: str, device: str, locale: str) -> str | None:
    if strategy not in _STRATEGIES or device not in _STRATEGIES or device != strategy:
        return None
    if not _LOCALE_RE.match(locale):
        return None
    raw = str(url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 80, 443):
        return None
    try:
        _resolve_public(raw)
    except ValueError:
        return None
    if not same_site_host(raw, domain):
        return None
    return canonical_url(raw) or raw


def compact_psi_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Compacts PSI v5 JSON down to the exact keys consumed by WF03 (< 8 KB)."""
    lh_raw = raw.get("lighthouseResult") if isinstance(raw.get("lighthouseResult"), dict) else {}
    cats = lh_raw.get("categories") if isinstance(lh_raw.get("categories"), dict) else {}
    perf_cat = cats.get("performance") if isinstance(cats.get("performance"), dict) else {}
    audits_raw = lh_raw.get("audits") if isinstance(lh_raw.get("audits"), dict) else {}

    audits_out: dict[str, Any] = {}
    for key in _LAB_AUDIT_KEYS:
        a = audits_raw.get(key)
        if not isinstance(a, dict):
            continue
        if key == "largest-contentful-paint-element":
            details = a.get("details") if isinstance(a.get("details"), dict) else {}
            compact_items: list[dict[str, Any]] = []
            for row in (details.get("items") or [])[:2]:
                if not isinstance(row, dict):
                    continue
                inner_out: list[dict[str, Any]] = []
                for it in (row.get("items") or [])[:2]:
                    if not isinstance(it, dict):
                        continue
                    node = it.get("node") if isinstance(it.get("node"), dict) else {}
                    inner_out.append({
                        "node": {
                            "selector": str(node.get("selector") or "")[:160],
                            "snippet": str(node.get("snippet") or "")[:160],
                            "nodeLabel": str(node.get("nodeLabel") or "")[:160],
                        }
                    })
                if inner_out:
                    compact_items.append({"items": inner_out})
            if compact_items:
                audits_out[key] = {"details": {"items": compact_items}}
        else:
            audits_out[key] = {"numericValue": a.get("numericValue")}

    crux_raw = raw.get("loadingExperience") if isinstance(raw.get("loadingExperience"), dict) else {}
    metrics_raw = crux_raw.get("metrics") if isinstance(crux_raw.get("metrics"), dict) else {}
    metrics_out: dict[str, Any] = {}
    for mk in _CRUX_METRIC_KEYS:
        m = metrics_raw.get(mk)
        if isinstance(m, dict) and m.get("percentile") is not None:
            metrics_out[mk] = {"percentile": m.get("percentile")}

    return {
        "lighthouseResult": {
            "categories": {"performance": {"score": perf_cat.get("score")}},
            "audits": audits_out,
        },
        "loadingExperience": {
            "overall_category": crux_raw.get("overall_category"),
            "metrics": metrics_out,
        },
    }


def _parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    raw = str(header_value).strip()
    if raw.isdigit():
        return max(0, min(86_400, int(raw)))
    return None


def check_psi(
    *,
    site_id: str,
    tenant_id: str,
    domain: str,
    url: str,
    strategy: str = "mobile",
    device: str = "mobile",
    locale: str = "en",
    force_refresh: bool = False,
    transport: httpx.BaseTransport | None = None,
    now_fn: Callable[[], dt.datetime] | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Runs or serves cached PSI v5 check with atomic quota/backoff and concurrency guards."""
    cfg = _config()
    now_dt = now_fn() if callable(now_fn) else dt.datetime.now(dt.timezone.utc)
    strat = str(strategy or "mobile").strip().lower()
    dev = str(device or "mobile").strip().lower()
    loc = str(locale or "en").strip()

    norm_url = _validate_target(url, domain, strat, dev, loc)
    if norm_url is None:
        return {
            "error": {"code": 400, "message": "invalid_target"},
            "provenance": {"cache_hit": False, "psi_status": "unverified"},
        }

    cache_key = provenance.compute_cache_key(
        tenant_id, site_id, "psi_lighthouse", norm_url, strategy=strat, device=dev, locale=loc
    )
    if not force_refresh:
        cached = provenance.get_cached_fetch(cache_key, conn=conn)
        if cached and isinstance(cached.get("cached_payload"), dict):
            return {
                **cached["cached_payload"],
                "provenance": {
                    "cache_hit": True,
                    "fetched_at": str(cached.get("fetched_at") or ""),
                    "expires_at": str(cached.get("expires_at") or ""),
                    "psi_status": "ok",
                },
            }

    sem = _get_semaphore(cfg["max_concurrent"])
    acquired = sem.acquire(timeout=15.0)
    if not acquired:
        fid = provenance.record_fetch(
            source_key="psi_lighthouse",
            status="unverified",
            tenant_id=tenant_id,
            site_id=site_id,
            target_key=norm_url,
            cache_key=cache_key,
            reliability_label="unverified",
            error_code="psi_busy",
            conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tenant_id,
            site_id=site_id,
            source_key="psi_lighthouse",
            gap_code="psi_unverified",
            severity="warning",
            message="PageSpeed Insights concurrency limit busy (psi_busy)",
            last_fetch_id=fid,
            conn=conn,
        )
        return {
            "error": {"code": 503, "message": "psi_busy"},
            "provenance": {"cache_hit": False, "psi_status": "unverified"},
        }

    t0 = time.monotonic()
    try:
        slot = provenance.reserve_quota_slot(
            "psi_lighthouse",
            tenant_id=tenant_id,
            site_id=site_id,
            global_daily_limit=cfg["global_daily_cap"],
            site_daily_limit=cfg["site_daily_cap"],
            now=now_dt,
            conn=conn,
        )
        if not slot.get("allowed"):
            reason = str(slot.get("reason") or "quota_check_failed")
            is_quota = reason == "quota_exceeded"
            code = 429 if is_quota else 503
            fetch_status = "rate_limited" if is_quota else "unverified"
            fid = provenance.record_fetch(
                source_key="psi_lighthouse",
                status=fetch_status,
                tenant_id=tenant_id,
                site_id=site_id,
                target_key=norm_url,
                cache_key=cache_key,
                reliability_label="unverified",
                error_code=reason,
                conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tenant_id,
                site_id=site_id,
                source_key="psi_lighthouse",
                gap_code=("psi_quota_exceeded" if is_quota else "psi_unverified"),
                severity="warning",
                message=f"PageSpeed Insights skipped ({reason})",
                last_fetch_id=fid,
                conn=conn,
            )
            return {
                "error": {"code": code, "message": f"psi_{reason}"},
                "provenance": {
                    "cache_hit": False,
                    "psi_status": reason,
                    "backoff_until": slot.get("backoff_until"),
                },
            }

        params: dict[str, str] = {"url": norm_url, "strategy": strat, "locale": loc}
        if cfg["api_key"]:
            params["key"] = cfg["api_key"]
        with httpx.Client(timeout=45.0, transport=transport) as client:
            resp = client.get(_PSI_ENDPOINT, params=params)
        latency_ms = int((time.monotonic() - t0) * 1000)

        if resp.status_code == 200:
            raw_json = resp.json()
            if not isinstance(raw_json, dict):
                raise ValueError("PSI returned non-object JSON")
            compacted = compact_psi_payload(raw_json)
            fid = provenance.record_fetch(
                source_key="psi_lighthouse",
                status="ok",
                tenant_id=tenant_id,
                site_id=site_id,
                target_key=norm_url,
                cache_key=cache_key,
                reliability_label="authoritative",
                http_status=200,
                latency_ms=latency_ms,
                cached_payload=compacted,
                ttl_seconds=cfg["cache_ttl"],
                meta={"strategy": strat, "device": dev, "locale": loc},
                conn=conn,
            )
            provenance.resolve_data_gap(site_id=site_id, source_key="psi_lighthouse", gap_code="psi_quota_exceeded", conn=conn)
            provenance.resolve_data_gap(site_id=site_id, source_key="psi_lighthouse", gap_code="psi_unverified", conn=conn)

            metrics = (compacted.get("loadingExperience") or {}).get("metrics") or {}
            has_any_crux = any(
                isinstance(metrics.get(k), dict) and metrics[k].get("percentile") is not None
                for k in _CRUX_METRIC_KEYS
            )
            has_inp = (
                isinstance(metrics.get("INTERACTION_TO_NEXT_PAINT"), dict)
                and metrics["INTERACTION_TO_NEXT_PAINT"].get("percentile") is not None
            )
            if has_any_crux:
                provenance.record_fetch(
                    source_key="crux_field",
                    status="ok",
                    tenant_id=tenant_id,
                    site_id=site_id,
                    target_key=norm_url,
                    reliability_label="authoritative",
                    http_status=200,
                    latency_ms=0,
                    meta={"strategy": strat, "has_inp": has_inp},
                    conn=conn,
                )
                provenance.resolve_data_gap(site_id=site_id, source_key="crux_field", gap_code="crux_no_data", conn=conn)
                if not has_inp:
                    provenance.upsert_data_gap(
                        tenant_id=tenant_id,
                        site_id=site_id,
                        source_key="crux_field",
                        gap_code="crux_inp_no_data",
                        severity="info",
                        message="CrUX field INP has no data for this origin/URL (unmeasured, not zero).",
                        last_fetch_id=fid,
                        conn=conn,
                    )
                else:
                    provenance.resolve_data_gap(site_id=site_id, source_key="crux_field", gap_code="crux_inp_no_data", conn=conn)
            else:
                crux_fid = provenance.record_fetch(
                    source_key="crux_field",
                    status="unverified",
                    tenant_id=tenant_id,
                    site_id=site_id,
                    target_key=norm_url,
                    reliability_label="unverified",
                    error_code="crux_no_data",
                    conn=conn,
                )
                provenance.upsert_data_gap(
                    tenant_id=tenant_id,
                    site_id=site_id,
                    source_key="crux_field",
                    gap_code="crux_no_data",
                    severity="info",
                    message="CrUX field data unavailable for this origin/URL (low traffic; unmeasured, not zero).",
                    last_fetch_id=crux_fid,
                    conn=conn,
                )

            provenance.record_quota_outcome(
                "psi_lighthouse",
                status="ok",
                tenant_id=tenant_id,
                site_id=site_id,
                now=now_dt,
                conn=conn,
            )
            return {
                **compacted,
                "provenance": {
                    "cache_hit": False,
                    "psi_status": "ok",
                    "fetched_at": now_dt.isoformat(),
                },
            }

        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            fid = provenance.record_fetch(
                source_key="psi_lighthouse",
                status="rate_limited",
                tenant_id=tenant_id,
                site_id=site_id,
                target_key=norm_url,
                cache_key=cache_key,
                reliability_label="unverified",
                http_status=429,
                error_code="http_429",
                error_detail="Quota exceeded",
                latency_ms=latency_ms,
                conn=conn,
            )
            provenance.record_quota_outcome(
                "psi_lighthouse",
                status="rate_limited",
                tenant_id=tenant_id,
                site_id=site_id,
                error_code="http_429",
                retry_after_sec=retry_after,
                now=now_dt,
                conn=conn,
            )
            provenance.upsert_data_gap(
                tenant_id=tenant_id,
                site_id=site_id,
                source_key="psi_lighthouse",
                gap_code="psi_quota_exceeded",
                severity="warning",
                message="PageSpeed Insights returned HTTP 429 (quota exceeded); backoff applied.",
                last_fetch_id=fid,
                conn=conn,
            )
            return {
                "error": {"code": 429, "message": "Quota exceeded"},
                "provenance": {"cache_hit": False, "psi_status": "quota_exceeded"},
            }

        safe_err = provenance.sanitize_error_detail(f"HTTP {resp.status_code}")
        fid = provenance.record_fetch(
            source_key="psi_lighthouse",
            status="error",
            tenant_id=tenant_id,
            site_id=site_id,
            target_key=norm_url,
            cache_key=cache_key,
            reliability_label="unverified",
            http_status=resp.status_code,
            error_code=f"http_{resp.status_code}",
            error_detail=safe_err,
            latency_ms=latency_ms,
            conn=conn,
        )
        provenance.record_quota_outcome(
            "psi_lighthouse",
            status="error",
            tenant_id=tenant_id,
            site_id=site_id,
            error_code=f"http_{resp.status_code}",
            now=now_dt,
            conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tenant_id,
            site_id=site_id,
            source_key="psi_lighthouse",
            gap_code="psi_unverified",
            severity="warning",
            message=f"PageSpeed Insights failed ({safe_err}).",
            last_fetch_id=fid,
            conn=conn,
        )
        return {
            "error": {"code": int(resp.status_code), "message": safe_err},
            "provenance": {"cache_hit": False, "psi_status": "unverified"},
        }
    except httpx.TimeoutException as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        safe_err = provenance.sanitize_error_detail(type(exc).__name__)
        fid = provenance.record_fetch(
            source_key="psi_lighthouse",
            status="timeout",
            tenant_id=tenant_id,
            site_id=site_id,
            target_key=norm_url,
            cache_key=cache_key,
            reliability_label="unverified",
            error_code="timeout",
            error_detail=safe_err,
            latency_ms=latency_ms,
            conn=conn,
        )
        provenance.record_quota_outcome(
            "psi_lighthouse",
            status="timeout",
            tenant_id=tenant_id,
            site_id=site_id,
            error_code="timeout",
            now=now_dt,
            conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tenant_id,
            site_id=site_id,
            source_key="psi_lighthouse",
            gap_code="psi_unverified",
            severity="warning",
            message=f"PageSpeed Insights timed out ({safe_err}).",
            last_fetch_id=fid,
            conn=conn,
        )
        return {
            "error": {"code": 504, "message": safe_err},
            "provenance": {"cache_hit": False, "psi_status": "unverified"},
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        safe_err = provenance.sanitize_error_detail(f"{type(exc).__name__}: {exc}")
        fid = provenance.record_fetch(
            source_key="psi_lighthouse",
            status="error",
            tenant_id=tenant_id,
            site_id=site_id,
            target_key=norm_url,
            cache_key=cache_key,
            reliability_label="unverified",
            error_code=type(exc).__name__,
            error_detail=safe_err,
            latency_ms=latency_ms,
            conn=conn,
        )
        provenance.record_quota_outcome(
            "psi_lighthouse",
            status="error",
            tenant_id=tenant_id,
            site_id=site_id,
            error_code=type(exc).__name__,
            now=now_dt,
            conn=conn,
        )
        provenance.upsert_data_gap(
            tenant_id=tenant_id,
            site_id=site_id,
            source_key="psi_lighthouse",
            gap_code="psi_unverified",
            severity="warning",
            message=f"PageSpeed Insights error ({type(exc).__name__}).",
            last_fetch_id=fid,
            conn=conn,
        )
        return {
            "error": {"code": 502, "message": safe_err},
            "provenance": {"cache_hit": False, "psi_status": "unverified"},
        }
    finally:
        sem.release()


__all__ = ["check_psi", "compact_psi_payload"]
