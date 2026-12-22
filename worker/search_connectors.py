"""Per-site OAuth guarded GSC, GA4 & Bing Webmaster metrics connector (daily grain).

Batch 3:
- GSC: daily rows via dimensions ["date", "page"], full pagination with startRow, property resolution
  through the Sites API, explicit error statuses.
- GA4: daily rows via dimensions ["date", "pagePath", "hostName"], hostName filtered to the site's
  apex/www host, sessions/pageviews stored in their own columns (clicks/impressions/position NULL).
- Bing: daily rows, canonicalized URLs.
- Global OAuth fallback is disabled unless ALLOW_GLOBAL_GOOGLE_FALLBACK=true AND the resolved
  property host matches the site's canonical/apex host.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any
from urllib.parse import quote

import httpx

from worker import provenance, store
from worker.urls import canonical_url, normalize_domain

log = logging.getLogger("worker.search_connectors")

GSC_ROW_LIMIT = 25000
GSC_MAX_PAGES = 20
GA4_PAGE_SIZE = 10000
GA4_MAX_PAGES = 10

_GOOGLE_KEYS = (
    ("google_client_id", "GOOGLE_CLIENT_ID"),
    ("google_client_secret", "GOOGLE_CLIENT_SECRET"),
    ("google_refresh_token", "GOOGLE_REFRESH_TOKEN"),
)


def _is_set(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.upper().startswith("CHANGE_ME")


def _truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def allow_global_google_fallback() -> bool:
    """Global GOOGLE_* env fallback is opt-in and host-checked (P1-1)."""
    return _truthy(os.environ.get("ALLOW_GLOBAL_GOOGLE_FALLBACK", "false"))


def resolve_google_credentials(
    credentials: dict[str, Any] | None, site_host: str | None = None
) -> tuple[dict[str, str] | None, str, str | None]:
    """Returns (creds, source, error_reason). source is 'site' | 'global' | 'none'.

    Per-site vault credentials always win. Global GOOGLE_* env vars are only used when
    ALLOW_GLOBAL_GOOGLE_FALLBACK=true AND a site host is known (callers additionally verify the
    resolved GSC property host matches this host before syncing).
    """
    creds = credentials or {}
    per_site = {k: str(creds.get(k) or "") for k, _ in _GOOGLE_KEYS}
    if all(_is_set(v) for v in per_site.values()):
        return per_site, "site", None
    if not allow_global_google_fallback():
        return None, "none", "google_oauth_unset"
    if not site_host or not normalize_domain(site_host):
        return None, "none", "global_fallback_host_unknown"
    glob = {k: os.environ.get(env) or "" for k, env in _GOOGLE_KEYS}
    if not all(_is_set(v) for v in glob.values()):
        return None, "none", "global_google_oauth_unset"
    return glob, "global", None


def google_token(
    credentials: dict[str, Any] | None = None, site_host: str | None = None
) -> tuple[str | None, str, str | None]:
    """Exchanges the refresh token for an access token. Returns (token, source, error_reason)."""
    creds, source, err = resolve_google_credentials(credentials, site_host)
    if not creds:
        return None, "none", err
    try:
        resp = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": creds["google_client_id"],
                "client_secret": creds["google_client_secret"],
                "refresh_token": creds["google_refresh_token"],
                "grant_type": "refresh_token",
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        return resp.json().get("access_token"), source, None
    except Exception as exc:
        log.warning("Google OAuth refresh failed (%s creds): %s", source, type(exc).__name__)
        return None, source, f"oauth_error:{type(exc).__name__}"


def _get_google_access_token(credentials: dict[str, Any] | None = None, site_host: str | None = None) -> str | None:
    """Backwards-compatible helper returning only the token."""
    token, _, _ = google_token(credentials, site_host)
    return token


def _property_host(prop: str | None) -> str:
    """Host of a GSC property: `sc-domain:example.com` or `https://www.example.com/` -> apex host."""
    p = str(prop or "").strip()
    if p.startswith("sc-domain:"):
        return normalize_domain(p.split(":", 1)[1])
    return normalize_domain(p)


def resolve_gsc_property(token: str, gsc_property: str | None, site_host: str) -> tuple[str | None, str]:
    """Picks the GSC property matching the site host. Returns (property, how)."""
    wanted = normalize_domain(site_host)
    configured = str(gsc_property or "").strip()
    if configured and _property_host(configured) == wanted:
        return configured, "configured"
    try:
        resp = httpx.get(
            "https://www.googleapis.com/webmasters/v3/sites",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20.0,
        )
        resp.raise_for_status()
        entries = [str(e.get("siteUrl") or "") for e in (resp.json().get("siteEntries") or [])]
    except Exception as exc:
        log.warning("GSC Sites API list failed: %s", type(exc).__name__)
        return (configured or None), f"sites_api_error:{type(exc).__name__}"
    matches = [e for e in entries if _property_host(e) == wanted]
    if not matches:
        return None, "no_matching_property"
    matches.sort(key=lambda e: (not e.startswith("sc-domain:"), len(e)))
    return matches[0], "sites_api"


def _record_connector_outcome(
    *,
    source_key: str,
    status: str,
    site_id: str,
    tenant_id: str | None = None,
    target_key: str = "",
    error_code: str | None = None,
    error_detail: str | None = None,
    rows_affected: int = 0,
    gap_code: str | None = None,
    gap_severity: str = "warning",
    gap_message: str | None = None,
    resolve_gaps: tuple[str, ...] = (),
) -> None:
    if not provenance._clean_uuid(site_id):
        return
    fid = provenance.record_fetch(
        source_key=source_key,
        status=status,
        tenant_id=tenant_id,
        site_id=site_id,
        target_key=target_key,
        error_code=error_code,
        error_detail=error_detail,
        rows_affected=rows_affected,
    )
    if status == "ok":
        for gc in resolve_gaps:
            provenance.resolve_data_gap(site_id=site_id, source_key=source_key, gap_code=gc)
    elif tenant_id and gap_code:
        provenance.upsert_data_gap(
            tenant_id=tenant_id,
            site_id=site_id,
            source_key=source_key,
            gap_code=gap_code,
            severity=gap_severity,
            message=gap_message or error_detail or gap_code,
            last_fetch_id=fid,
        )


def sync_gsc_metrics(
    site_id: str,
    gsc_property: str | None,
    days: int = 28,
    credentials: dict[str, Any] | None = None,
    domain: str | None = None,
    canonical_host: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Syncs daily GSC rows (date, page) with full startRow pagination."""
    site_host = normalize_domain(canonical_host or domain or "")
    token, source, err = google_token(credentials, site_host or None)
    if not token:
        reason = err or "google_oauth_unset"
        log.info("GSC sync skipped for %s: %s", site_id, reason)
        _record_connector_outcome(
            source_key="gsc", status="skipped", site_id=site_id, tenant_id=tenant_id,
            target_key=site_host, error_code=reason, gap_code="gsc_oauth_unset",
            gap_severity="info", gap_message=f"GSC sync skipped ({reason}).",
        )
        return {"status": "skipped", "reason": reason}

    prop, how = resolve_gsc_property(token, gsc_property, site_host) if site_host else (str(gsc_property or "").strip() or None, "configured")
    if not prop:
        reason = f"gsc_property_{how}"
        _record_connector_outcome(
            source_key="gsc", status="skipped", site_id=site_id, tenant_id=tenant_id,
            target_key=site_host, error_code=reason, gap_code="gsc_property_unset",
            gap_severity="info", gap_message=f"GSC property unavailable ({how}).",
        )
        return {"status": "skipped", "reason": reason, "credential_source": source}
    if source == "global":
        if not site_host or _property_host(prop) != site_host:
            log.warning("GSC global fallback denied for %s: property %s host does not match %s", site_id, prop, site_host)
            _record_connector_outcome(
                source_key="gsc", status="skipped", site_id=site_id, tenant_id=tenant_id,
                target_key=site_host, error_code="global_fallback_property_mismatch",
                gap_code="gsc_property_unset", gap_severity="info",
                gap_message="GSC global fallback denied: property host mismatch.",
            )
            return {"status": "skipped", "reason": "global_fallback_property_mismatch", "property": prop, "credential_source": source}

    end = dt.date.today() - dt.timedelta(days=2)
    start = end - dt.timedelta(days=days)
    url = f"https://www.googleapis.com/webmasters/v3/sites/{quote(prop, safe='')}/searchAnalytics/query"
    rows: list[dict[str, Any]] = []
    pages = 0
    start_row = 0
    try:
        while pages < GSC_MAX_PAGES:
            payload = {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "dimensions": ["date", "page"],
                "rowLimit": GSC_ROW_LIMIT,
                "startRow": start_row,
            }
            resp = httpx.post(url, headers={"Authorization": f"Bearer {token}"}, json=payload, timeout=30.0)
            resp.raise_for_status()
            batch = resp.json().get("rows") or []
            pages += 1
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < GSC_ROW_LIMIT:
                break
            start_row += len(batch)
    except Exception as exc:
        safe_detail = provenance.sanitize_error_detail(str(exc), max_len=200)
        reason = f"gsc_query:{type(exc).__name__}"
        log.warning("GSC query failed for %s: %s", site_id, safe_detail or type(exc).__name__)
        _record_connector_outcome(
            source_key="gsc", status="error", site_id=site_id, tenant_id=tenant_id,
            target_key=prop, error_code=reason, error_detail=safe_detail,
            gap_code="gsc_query_error", gap_severity="warning",
            gap_message=f"GSC query failed ({reason}).",
        )
        return {"status": "error", "reason": reason, "detail": safe_detail,
                "property": prop, "credential_source": source}

    parsed: list[dict[str, Any]] = []
    for r in rows:
        keys = r.get("keys") or []
        if len(keys) < 2:
            continue
        try:
            metric_date = dt.date.fromisoformat(str(keys[0])[:10])
        except ValueError:
            continue
        page_url = str(keys[1])
        parsed.append({
            "metric_date": metric_date,
            "url": canonical_url(page_url, canonical_host=canonical_host or domain) or page_url,
            "grain": "daily",
            "clicks": int(r.get("clicks", 0)),
            "impressions": int(r.get("impressions", 0)),
            "ctr": round(float(r.get("ctr", 0.0)), 4),
            "position": round(float(r.get("position", 0.0)), 2),
            "sessions": None,
            "pageviews": None,
            "index_status": "indexed",
        })
    inserted = _upsert_metrics(site_id, "gsc", parsed)
    _record_connector_outcome(
        source_key="gsc", status="ok", site_id=site_id, tenant_id=tenant_id,
        target_key=prop, rows_affected=inserted,
        resolve_gaps=("gsc_oauth_unset", "gsc_property_unset", "gsc_query_error"),
    )
    return {"status": "ok", "rows_synced": inserted, "days": days, "property": prop,
            "property_resolution": how, "pages_fetched": pages, "credential_source": source}


def sync_ga4_metrics(
    site_id: str,
    ga4_property_id: str | None,
    days: int = 28,
    credentials: dict[str, Any] | None = None,
    domain: str | None = None,
    canonical_host: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Syncs daily GA4 rows (date, pagePath, hostName), filtered to the site's own host."""
    if not _is_set(ga4_property_id):
        log.info("GA4 sync skipped for %s: ga4_property_id unset", site_id)
        _record_connector_outcome(
            source_key="ga4", status="skipped", site_id=site_id, tenant_id=tenant_id,
            target_key=normalize_domain(canonical_host or domain or ""), error_code="ga4_property_unset",
            gap_code="ga4_property_unset", gap_severity="info",
            gap_message="GA4 property ID is not configured.",
        )
        return {"status": "skipped", "reason": "ga4_property_unset"}
    site_host = normalize_domain(canonical_host or domain or "")
    if not site_host:
        _record_connector_outcome(
            source_key="ga4", status="skipped", site_id=site_id, tenant_id=tenant_id,
            error_code="site_host_unknown", gap_code="ga4_property_unset",
            gap_severity="info", gap_message="GA4 sync skipped: site host unknown.",
        )
        return {"status": "skipped", "reason": "site_host_unknown"}
    token, source, err = google_token(credentials, site_host)
    if not token:
        reason = err or "google_oauth_unset"
        log.info("GA4 sync skipped for %s: %s", site_id, reason)
        _record_connector_outcome(
            source_key="ga4", status="skipped", site_id=site_id, tenant_id=tenant_id,
            target_key=site_host, error_code=reason, gap_code="ga4_oauth_unset",
            gap_severity="info", gap_message=f"GA4 sync skipped ({reason}).",
        )
        return {"status": "skipped", "reason": reason}

    prop = str(ga4_property_id).strip().removeprefix("properties/")
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{quote(prop, safe='')}:runReport"
    rows: list[dict[str, Any]] = []
    pages = 0
    offset = 0
    try:
        while pages < GA4_MAX_PAGES:
            body = {
                "dateRanges": [{"startDate": start.isoformat(), "endDate": end.isoformat()}],
                "dimensions": [{"name": "date"}, {"name": "pagePath"}, {"name": "hostName"}],
                "metrics": [{"name": "sessions"}, {"name": "screenPageViews"}],
                "limit": GA4_PAGE_SIZE,
                "offset": offset,
            }
            resp = httpx.post(url, headers={"Authorization": f"Bearer {token}"}, json=body, timeout=30.0)
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("rows") or []
            pages += 1
            if not batch:
                break
            rows.extend(batch)
            offset += len(batch)
            row_count = int(data.get("rowCount") or 0)
            if len(batch) < GA4_PAGE_SIZE or (row_count and offset >= row_count):
                break
    except Exception as exc:
        safe_detail = provenance.sanitize_error_detail(str(exc), max_len=200)
        reason = f"ga4_query:{type(exc).__name__}"
        log.warning("GA4 query failed for %s: %s", site_id, safe_detail or type(exc).__name__)
        _record_connector_outcome(
            source_key="ga4", status="error", site_id=site_id, tenant_id=tenant_id,
            target_key=prop, error_code=reason, error_detail=safe_detail,
            gap_code="ga4_query_error", gap_severity="warning",
            gap_message=f"GA4 query failed ({reason}).",
        )
        return {"status": "error", "reason": reason, "detail": safe_detail,
                "credential_source": source}

    parsed: list[dict[str, Any]] = []
    foreign_hosts: set[str] = set()
    for r in rows:
        dims = r.get("dimensionValues") or []
        mets = r.get("metricValues") or []
        if len(dims) < 3:
            continue
        raw_date = str(dims[0].get("value") or "")
        path = str(dims[1].get("value") or "/") or "/"
        host = str(dims[2].get("value") or "").lower()
        if normalize_domain(host) != site_host:
            foreign_hosts.add(host)
            continue
        try:
            metric_date = dt.date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:8]))
        except (ValueError, IndexError):
            continue
        sessions = float(mets[0].get("value", 0)) if len(mets) > 0 else 0.0
        views = float(mets[1].get("value", 0)) if len(mets) > 1 else 0.0
        parsed.append({
            "metric_date": metric_date,
            "url": canonical_url(f"https://{host}{path}", canonical_host=canonical_host or domain),
            "grain": "daily",
            "clicks": None,
            "impressions": None,
            "ctr": None,
            "position": None,
            "sessions": sessions,
            "pageviews": views,
            "index_status": "ga4",
        })
    inserted = _upsert_metrics(site_id, "ga4", parsed)
    _record_connector_outcome(
        source_key="ga4", status="ok", site_id=site_id, tenant_id=tenant_id,
        target_key=prop, rows_affected=inserted,
        resolve_gaps=("ga4_property_unset", "ga4_oauth_unset", "ga4_query_error"),
    )
    return {"status": "ok", "rows_synced": inserted, "days": days, "pages_fetched": pages,
            "skipped_foreign_hosts": sorted(foreign_hosts)[:10], "credential_source": source}


def sync_bing_metrics(
    site_id: str,
    domain: str,
    canonical_host: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    api_key = os.environ.get("BING_WEBMASTER_API_KEY")
    host = normalize_domain(canonical_host or domain)
    if not _is_set(api_key):
        log.info("Bing Webmaster sync skipped for %s: BING_WEBMASTER_API_KEY unset", site_id)
        _record_connector_outcome(
            source_key="bing_webmaster", status="skipped", site_id=site_id, tenant_id=tenant_id,
            target_key=host, error_code="bing_api_key_unset",
            gap_code="bing_api_key_unset", gap_severity="info",
            gap_message="Bing Webmaster API key is not configured.",
        )
        return {"status": "skipped", "reason": "bing_api_key_unset"}

    site_url = f"https://{host}/"
    try:
        resp = httpx.get(
            "https://ssl.bing.com/webmaster/api.svc/json/GetPageStats",
            params={"apikey": api_key, "siteUrl": site_url},
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json().get("d") or []
    except Exception as exc:
        safe_detail = provenance.sanitize_error_detail(str(exc), max_len=200)
        reason = f"bing_query:{type(exc).__name__}"
        log.warning("Bing Webmaster query failed for %s: %s", site_id, safe_detail or type(exc).__name__)
        _record_connector_outcome(
            source_key="bing_webmaster", status="error", site_id=site_id, tenant_id=tenant_id,
            target_key=site_url, error_code=reason, error_detail=safe_detail,
            gap_code="bing_query_error", gap_severity="warning",
            gap_message=f"Bing Webmaster query failed ({reason}).",
        )
        return {"status": "error", "reason": reason, "detail": safe_detail}

    today = dt.date.today()
    parsed: list[dict[str, Any]] = []
    for r in data[:250]:
        if not isinstance(r, dict):
            continue
        raw_url = str(r.get("Query") or r.get("Page") or site_url)
        if "://" in raw_url or raw_url.startswith("/"):
            url_value = canonical_url(raw_url, canonical_host=canonical_host or None)
        else:
            url_value = raw_url
        metric_date = today
        if r.get("Date"):
            try:
                metric_date = dt.date.fromisoformat(str(r["Date"])[:10])
            except ValueError:
                metric_date = today
        clicks = int(r.get("Clicks", 0))
        impressions = int(r.get("Impressions", 0))
        parsed.append({
            "metric_date": metric_date,
            "url": url_value,
            "grain": "daily",
            "clicks": clicks,
            "impressions": impressions,
            "ctr": round(clicks / max(1, impressions), 4),
            "position": round(float(r.get("AvgImpressionPosition", 0.0)), 2),
            "sessions": None,
            "pageviews": None,
            "index_status": "indexed",
        })
    inserted = _upsert_metrics(site_id, "bing", parsed)
    _record_connector_outcome(
        source_key="bing_webmaster", status="ok", site_id=site_id, tenant_id=tenant_id,
        target_key=site_url, rows_affected=inserted,
        resolve_gaps=("bing_api_key_unset", "bing_query_error"),
    )
    return {"status": "ok", "rows_synced": inserted}


def _upsert_metrics(
    site_id: str,
    source: str,
    metric_date_or_rows: Any,
    rows: list[dict[str, Any]] | None = None,
) -> int:
    """Upserts daily metric rows. Accepts `_upsert_metrics(site_id, source, rows)` or the legacy
    `_upsert_metrics(site_id, source, default_metric_date, rows)` form."""
    if rows is None:
        default_date: dt.date | None = None
        metric_rows = metric_date_or_rows if isinstance(metric_date_or_rows, list) else []
    else:
        default_date = metric_date_or_rows if isinstance(metric_date_or_rows, dt.date) else None
        metric_rows = rows
    if not metric_rows:
        return 0
    with store.transaction() as cur:
        for r in metric_rows:
            metric_date = r.get("metric_date") or default_date or dt.date.today()
            clicks = r.get("clicks")
            impressions = r.get("impressions")
            position = r.get("position")
            weight = None
            if position is not None and impressions is not None and float(impressions) > 0:
                weight = float(position) * float(impressions)
            cur.execute(
                "INSERT INTO search_performance_metrics "
                "(site_id, source, url, metric_date, grain, clicks, impressions, ctr, position, "
                " sessions, pageviews, avg_position_weight, index_status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (site_id, source, url, metric_date) DO UPDATE SET "
                "grain = EXCLUDED.grain, clicks = EXCLUDED.clicks, impressions = EXCLUDED.impressions, "
                "ctr = EXCLUDED.ctr, position = EXCLUDED.position, sessions = EXCLUDED.sessions, "
                "pageviews = EXCLUDED.pageviews, avg_position_weight = EXCLUDED.avg_position_weight, "
                "index_status = EXCLUDED.index_status, synced_at = NOW()",
                (
                    site_id, source, r["url"], metric_date, r.get("grain") or "daily",
                    clicks, impressions, r.get("ctr"), position,
                    r.get("sessions"), r.get("pageviews"), weight, r.get("index_status"),
                ),
            )
    return len(metric_rows)
