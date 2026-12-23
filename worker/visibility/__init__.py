"""Phase B #3 — Visibility & Rank Worker package (GSC authoritative + SearXNG proxy)."""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from worker.store import _norm_ar
from worker.urls import canonical_url, strip_invisible

GSC_SOURCE_KEY = "gsc_query_analytics"
SEARXNG_SOURCE_KEY = "searxng_visibility"
GSC_LABEL = "Google Search Console (Query-Level)"
GSC_RELIABILITY = "authoritative"
SEARXNG_LABEL = "SearXNG Visibility Proxy (NOT Google rank)"
SEARXNG_RELIABILITY = "proxy"

ALLOWED_ENGINES = frozenset({"yahoo", "bing", "brave"})
ALLOWED_SEARCH_TYPES = frozenset({"web", "image", "video", "news"})
ALLOWED_GRAINS = frozenset({"full", "compact"})
ALLOWED_TARGET_SOURCES = frozenset({"gsc", "content_calendar", "site_brain", "competitor_discovery", "manual"})
ALLOWED_QUERY_TYPES = frozenset({"branded", "non_branded"})
ALLOWED_BUCKETS = frozenset({"top_3", "top_10", "page_2", "beyond_20"})
ALLOWED_DEVICES = frozenset({"DESKTOP", "MOBILE", "TABLET", "ALL"})
ALLOWED_SNAPSHOT_STATUSES = frozenset({
    "ok", "cached", "partial", "blocked", "captcha", "rate_limited", "timeout", "error", "unverified",
})

ISO2_TO_ISO3: dict[str, str] = {
    "EG": "EGY", "SA": "SAU", "AE": "ARE", "KW": "KWT", "QA": "QAT",
    "BH": "BHR", "OM": "OMN", "JO": "JOR", "LB": "LBN", "MA": "MAR",
    "TN": "TUN", "DZ": "DZA", "IQ": "IRQ", "US": "USA", "GB": "GBR",
    "DE": "DEU", "FR": "FRA", "ES": "ESP", "IT": "ITA", "CA": "CAN",
    "AU": "AUS", "IN": "IND", "TR": "TUR",
}

_WS_RE = re.compile(r"\s+")
_ASCII_ALPHA3_RE = re.compile(r"^[A-Z]{3}$")


class VisibilityQuotaError(Exception):
    """Raised when the first quota slot of a visibility run is denied or in backoff."""

    def __init__(self, http_status: int, reason: str, *, source_key: str, backoff_until: str | None = None):
        super().__init__(reason)
        self.http_status = int(http_status)
        self.reason = str(reason)
        self.source_key = str(source_key)
        self.backoff_until = backoff_until


def _env_int(name: str, default: int, *, min_val: int = 1, max_val: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < min_val:
        return default
    if max_val is not None and val > max_val:
        return max_val
    return val


def _env_float(name: str, default: float, *, min_val: float = 0.0, max_val: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < min_val:
        return default
    if max_val is not None and val > max_val:
        return max_val
    return val


def visibility_config() -> dict[str, Any]:
    """Reads all env-overridable Phase B #3 defaults with safe bounds."""
    raw_engines = os.environ.get("SEARXNG_ENGINES", "yahoo,bing,brave")
    engines = [e.strip().lower() for e in raw_engines.split(",") if e.strip().lower() in ALLOWED_ENGINES]
    if not engines:
        engines = ["yahoo", "bing", "brave"]
    return {
        "gsc_lag_days": _env_int("GSC_LAG_DAYS", 2, min_val=1, max_val=7),
        "gsc_query_max_pages": _env_int("GSC_QUERY_MAX_PAGES", 4, min_val=1, max_val=20),
        "gsc_site_daily_cap": _env_int("GSC_SITE_DAILY_CAP", 20, min_val=1, max_val=200),
        "gsc_global_daily_cap": _env_int("GSC_GLOBAL_DAILY_CAP", 1200, min_val=1, max_val=10_000),
        "searxng_url": (os.environ.get("SEARXNG_URL") or "http://searxng:8080").strip().rstrip("/"),
        "searxng_engines": engines,
        "searxng_cache_ttl_seconds": _env_int("SEARXNG_CACHE_TTL_SECONDS", 14_400, min_val=300, max_val=86_400),
        "searxng_query_delay_sec": _env_float("SEARXNG_QUERY_DELAY_SEC", 2.0, min_val=0.5, max_val=30.0),
        "searxng_site_daily_cap": _env_int("SEARXNG_SITE_DAILY_CAP", 50, min_val=1, max_val=500),
        "searxng_global_daily_cap": _env_int("SEARXNG_GLOBAL_DAILY_CAP", 500, min_val=1, max_val=5_000),
        "searxng_max_queries_per_run": _env_int("SEARXNG_MAX_QUERIES_PER_RUN", 15, min_val=1, max_val=25),
        "max_targets_per_site": _env_int("VISIBILITY_MAX_TARGETS_PER_SITE", 100, min_val=10, max_val=500),
        "run_budget_sec": _env_float("VISIBILITY_RUN_BUDGET_SEC", 45.0, min_val=10.0, max_val=120.0),
    }


def normalize_query(text: str | None, *, max_len: int = 300) -> str:
    """Strips invisible chars, collapses whitespace, lowercases, and folds Arabic letters."""
    clean = _WS_RE.sub(" ", strip_invisible(text)).strip().lower()
    folded = _norm_ar(clean)
    return folded[: max(1, int(max_len))]


def normalize_country(value: str | None) -> str:
    """Normalizes ISO-2/ISO-3 country codes to uppercase 3-char ASCII or 'ZZZ'."""
    raw = strip_invisible(value).strip().upper()
    if _ASCII_ALPHA3_RE.match(raw):
        return raw
    if len(raw) == 2 and raw in ISO2_TO_ISO3:
        return ISO2_TO_ISO3[raw]
    return "ZZZ"


def normalize_device(value: str | None) -> str:
    raw = strip_invisible(value).strip().upper()
    return raw if raw in ALLOWED_DEVICES else "ALL"


def compute_query_hash(
    query_norm: str,
    locale: str = "en",
    country: str = "ZZZ",
    search_type: str = "web",
) -> str:
    raw = f"{query_norm}|{str(locale or 'en').strip().lower()}|{normalize_country(country)}|{str(search_type or 'web').strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_page_hash(page_url: str) -> str:
    norm = canonical_url(page_url) or str(page_url or "").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def classify_position_bucket(position: float) -> str:
    pos = float(position)
    if pos <= 3.0:
        return "top_3"
    if pos <= 10.0:
        return "top_10"
    if pos <= 20.0:
        return "page_2"
    return "beyond_20"


__all__ = [
    "ALLOWED_BUCKETS",
    "ALLOWED_DEVICES",
    "ALLOWED_ENGINES",
    "ALLOWED_GRAINS",
    "ALLOWED_QUERY_TYPES",
    "ALLOWED_SEARCH_TYPES",
    "ALLOWED_SNAPSHOT_STATUSES",
    "ALLOWED_TARGET_SOURCES",
    "GSC_LABEL",
    "GSC_RELIABILITY",
    "GSC_SOURCE_KEY",
    "ISO2_TO_ISO3",
    "SEARXNG_LABEL",
    "SEARXNG_RELIABILITY",
    "SEARXNG_SOURCE_KEY",
    "VisibilityQuotaError",
    "classify_position_bucket",
    "compute_page_hash",
    "compute_query_hash",
    "normalize_country",
    "normalize_device",
    "normalize_query",
    "visibility_config",
]
