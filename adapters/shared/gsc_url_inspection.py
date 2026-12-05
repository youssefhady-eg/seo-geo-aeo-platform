"""GSC URL Inspection API (Day 3/7 index verification) and IndexNow submission helper."""

from typing import Any
import httpx

GSC_INSPECT_ENDPOINT = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"


def inspect_url_gsc(
    access_token: str,
    site_url: str,
    inspection_url: str,
    language_code: str = "en-US",
) -> dict[str, Any]:
    """Calls official GSC URL Inspection API (2,000 req/day quota per property)."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "inspectionUrl": inspection_url,
        "siteUrl": site_url,
        "languageCode": language_code,
    }
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(GSC_INSPECT_ENDPOINT, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    result = data.get("inspectionResult", {}).get("indexStatusResult", {})
    verdict = result.get("verdict", "VERDICT_UNSPECIFIED")
    coverage = result.get("coverageState", "UNKNOWN")
    is_indexed = verdict == "PASS" or "Indexed" in coverage
    return {
        "url": inspection_url,
        "is_indexed": is_indexed,
        "verdict": verdict,
        "coverage_state": coverage,
        "last_crawl_time": result.get("lastCrawlTime"),
        "google_canonical": result.get("googleCanonical"),
    }


def submit_indexnow(
    host: str,
    indexnow_key: str,
    url_list: list[str],
    key_location: str | None = None,
) -> int:
    """Notifies Bing, Yandex, and IndexNow-participating engines of published/updated URLs."""
    payload: dict[str, Any] = {
        "host": host,
        "key": indexnow_key,
        "urlList": url_list,
    }
    if key_location:
        payload["keyLocation"] = key_location

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(INDEXNOW_ENDPOINT, json=payload)
        resp.raise_for_status()
        return resp.status_code