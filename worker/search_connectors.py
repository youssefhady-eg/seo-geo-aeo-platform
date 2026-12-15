"""Env-guarded Google Search Console & Bing Webmaster API metrics connector."""
from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any

import httpx

from worker import store

log = logging.getLogger("worker.search_connectors")


def _is_set(val: str | None) -> bool:
    s = (val or "").strip()
    return bool(s) and not s.upper().startswith("CHANGE_ME")


def _get_gsc_access_token() -> str | None:
    cid = os.environ.get("GOOGLE_CLIENT_ID")
    csec = os.environ.get("GOOGLE_CLIENT_SECRET")
    rtok = os.environ.get("GOOGLE_REFRESH_TOKEN")
    if not (_is_set(cid) and _is_set(csec) and _is_set(rtok)):
        return None
    resp = httpx.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
            "grant_type": "refresh_token",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    return resp.json().get("access_token")


def sync_gsc_metrics(site_id: str, gsc_property: str | None, days: int = 28) -> dict[str, Any]:
    if not _is_set(gsc_property):
        log.info("GSC sync skipped for %s: gsc_property unset", site_id)
        return {"status": "skipped", "reason": "gsc_property_unset"}
    try:
        token = _get_gsc_access_token()
    except Exception as exc:
        log.warning("GSC OAuth refresh failed for %s: %s", site_id, exc)
        return {"status": "skipped", "reason": f"oauth_error:{type(exc).__name__}"}
    if not token:
        log.info("GSC sync skipped for %s: GOOGLE_* OAuth env vars unset", site_id)
        return {"status": "skipped", "reason": "google_oauth_env_unset"}

    end = dt.date.today() - dt.timedelta(days=2)
    start = end - dt.timedelta(days=days)
    prop = str(gsc_property).strip()
    from urllib.parse import quote

    url = f"https://www.googleapis.com/webmasters/v3/sites/{quote(prop, safe='')}/searchAnalytics/query"
    try:
        resp = httpx.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json={"startDate": start.isoformat(), "endDate": end.isoformat(), "dimensions": ["page"], "rowLimit": 250},
            timeout=25.0,
        )
        resp.raise_for_status()
        rows = resp.json().get("rows", [])
    except Exception as exc:
        log.warning("GSC query failed for %s: %s", site_id, exc)
        return {"status": "error", "reason": type(exc).__name__}

    inserted = _upsert_metrics(
        site_id,
        "gsc",
        end,
        [
            {
                "url": (r.get("keys") or [""])[0],
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr": round(float(r.get("ctr", 0.0)), 4),
                "position": round(float(r.get("position", 0.0)), 2),
                "index_status": "indexed",
            }
            for r in rows
            if r.get("keys")
        ],
    )
    return {"status": "ok", "rows_synced": inserted}


def sync_bing_metrics(site_id: str, domain: str) -> dict[str, Any]:
    api_key = os.environ.get("BING_WEBMASTER_API_KEY")
    if not _is_set(api_key):
        log.info("Bing Webmaster sync skipped for %s: BING_WEBMASTER_API_KEY unset", site_id)
        return {"status": "skipped", "reason": "bing_api_key_unset"}

    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    site_url = f"https://{clean}/"
    try:
        resp = httpx.get(
            "https://ssl.bing.com/webmaster/api.svc/json/GetPageStats",
            params={"apikey": api_key, "siteUrl": site_url},
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json().get("d") or []
    except Exception as exc:
        log.warning("Bing Webmaster query failed for %s: %s", site_id, exc)
        return {"status": "error", "reason": type(exc).__name__}

    today = dt.date.today()
    inserted = _upsert_metrics(
        site_id,
        "bing",
        today,
        [
            {
                "url": r.get("Query") or site_url,
                "clicks": int(r.get("Clicks", 0)),
                "impressions": int(r.get("Impressions", 0)),
                "ctr": round(float(r.get("Clicks", 0)) / max(1, int(r.get("Impressions", 0))), 4),
                "position": round(float(r.get("AvgImpressionPosition", 0.0)), 2),
                "index_status": "indexed",
            }
            for r in data[:250]
            if isinstance(r, dict)
        ],
    )
    return {"status": "ok", "rows_synced": inserted}


def _upsert_metrics(site_id: str, source: str, metric_date: dt.date, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    with store.transaction() as cur:
        for r in rows:
            cur.execute(
                "INSERT INTO search_performance_metrics "
                "(site_id, source, url, metric_date, clicks, impressions, ctr, position, index_status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (site_id, source, url, metric_date) DO UPDATE SET "
                "clicks = EXCLUDED.clicks, impressions = EXCLUDED.impressions, ctr = EXCLUDED.ctr, "
                "position = EXCLUDED.position, index_status = EXCLUDED.index_status, synced_at = NOW()",
                (
                    site_id,
                    source,
                    r["url"],
                    metric_date,
                    r["clicks"],
                    r["impressions"],
                    r["ctr"],
                    r["position"],
                    r.get("index_status"),
                ),
            )
    return len(rows)
