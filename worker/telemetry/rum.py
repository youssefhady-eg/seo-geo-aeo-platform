"""First-party cookieless Web Vitals RUM ingestion, config, snippet & p75 reporting.

Strictly separated from PSI Lab and CrUX Field metrics. Zero raw IPs stored or logged.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import logging
import math
import re
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import urlparse

import psycopg2
from psycopg2.extras import RealDictCursor

from worker.telemetry import telemetry_config
from worker.urls import same_site_host

log = logging.getLogger("worker.telemetry.rum")

MAX_RUM_BODY_BYTES = 4096
_MAX_RATE_BUCKETS = 10_000
_RATE_WINDOW_SEC = 60.0

VALID_METRICS = ("LCP", "INP", "CLS", "TTFB")
VALID_DEVICES = frozenset({"mobile", "desktop", "tablet"})
VALID_NAV_TYPES = frozenset({"navigate", "reload", "back-forward", "prerender", "unknown"})
VALID_CONN_TYPES = frozenset({"4g", "3g", "2g", "slow-2g", "unknown"})
METRIC_UPPER_BOUNDS: dict[str, float] = {
    "LCP": 60000.0,
    "INP": 30000.0,
    "CLS": 25.0,
    "TTFB": 60000.0,
}

RUM_LEGAL_CAVEAT = (
    "Cookieless, zero-PII first-party performance telemetry (LCP, INP, CLS, TTFB). "
    "Respects DNT/GPC signals; client IP is used only for salted in-memory rate limiting "
    "and is never stored or logged. Legal review recommended before deployment on regulated/EEA traffic."
)

_WRITE_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{24,64}$")
_BOT_UA_RE = re.compile(
    r"bot|crawl|spider|slurp|headlesschrome|lighthouse|pagespeed|phantomjs|playwright|puppeteer",
    re.I,
)
_ORIGIN_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")

# Minimal ISO-3166 alpha-2 -> alpha-3 map; unmapped / XX / T1 fall back to 'ZZZ'.
ISO2_TO_ISO3: dict[str, str] = {
    "AE": "ARE", "AR": "ARG", "AT": "AUT", "AU": "AUS", "BE": "BEL", "BG": "BGR",
    "BH": "BHR", "BR": "BRA", "CA": "CAN", "CH": "CHE", "CL": "CHL", "CN": "CHN",
    "CO": "COL", "CZ": "CZE", "DE": "DEU", "DK": "DNK", "DZ": "DZA", "EG": "EGY",
    "ES": "ESP", "FI": "FIN", "FR": "FRA", "GB": "GBR", "GR": "GRC", "HK": "HKG",
    "HU": "HUN", "ID": "IDN", "IE": "IRL", "IL": "ISR", "IN": "IND", "IQ": "IRQ",
    "IT": "ITA", "JO": "JOR", "JP": "JPN", "KE": "KEN", "KR": "KOR", "KW": "KWT",
    "LB": "LBN", "MA": "MAR", "MX": "MEX", "MY": "MYS", "NG": "NGA", "NL": "NLD",
    "NO": "NOR", "NZ": "NZL", "OM": "OMN", "PE": "PER", "PH": "PHL", "PK": "PAK",
    "PL": "POL", "PT": "PRT", "QA": "QAT", "RO": "ROU", "RU": "RUS", "SA": "SAU",
    "SE": "SWE", "SG": "SGP", "TH": "THA", "TN": "TUN", "TR": "TUR", "TW": "TWN",
    "UA": "UKR", "US": "USA", "VN": "VNM", "ZA": "ZAF",
}

_RATE_LOCK = threading.Lock()
_IP_SALT_DAY: str = ""
_IP_SALT: bytes = b""
_IP_BUCKETS: dict[str, deque[float]] = {}
_SITE_BUCKETS: dict[str, deque[float]] = {}


def _get_daily_salt() -> bytes:
    global _IP_SALT_DAY, _IP_SALT
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    with _RATE_LOCK:
        if _IP_SALT_DAY != today or not _IP_SALT:
            _IP_SALT_DAY = today
            _IP_SALT = secrets.token_bytes(32)
            _IP_BUCKETS.clear()
        return _IP_SALT


def _hash_ip(client_ip: str) -> str:
    salt = _get_daily_salt()
    return hashlib.sha256(salt + b":" + str(client_ip or "").encode("utf-8")).hexdigest()


def _check_sliding_rate(
    buckets: dict[str, deque[float]],
    key: str,
    limit: int,
    *,
    now_mono: float | None = None,
) -> bool:
    """Return True if allowed under ``limit`` events per 60s, else False."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    cutoff = now - _RATE_WINDOW_SEC
    with _RATE_LOCK:
        # Evict expired buckets when approaching hard RAM cap.
        if len(buckets) >= _MAX_RATE_BUCKETS and key not in buckets:
            expired = [k for k, dq in buckets.items() if not dq or dq[-1] < cutoff]
            for k in expired:
                buckets.pop(k, None)
            if len(buckets) >= _MAX_RATE_BUCKETS:
                # Drop oldest entry defensively so dict stays bounded.
                oldest_k = next(iter(buckets))
                buckets.pop(oldest_k, None)
        dq = buckets.get(key)
        if dq is None:
            dq = deque()
            buckets[key] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True


def reset_rate_limiters() -> None:
    """Clear in-memory RUM rate-limit buckets (for unit tests)."""
    with _RATE_LOCK:
        _IP_BUCKETS.clear()
        _SITE_BUCKETS.clear()


@contextmanager
def _cursor(conn: Any = None) -> Iterator[Any]:
    if conn is not None:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        return
    opened = psycopg2.connect("")
    try:
        with opened, opened.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
    finally:
        opened.close()


def _is_private_or_loopback(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(ip_str or "").strip())
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
    except ValueError:
        return True


def extract_client_ip(remote_host: str, headers: dict[str, str]) -> tuple[str, str]:
    """Return ``(client_ip, iso3_country)`` with trusted-proxy checks.

    ``CF-Connecting-IP`` and ``CF-IPCountry`` are ONLY trusted when
    ``RUM_TRUST_CF_HEADERS=true`` AND the immediate peer is loopback/RFC1918 proxy.
    """
    cfg = telemetry_config()
    norm_hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    peer = str(remote_host or "").strip()
    trusted_proxy = _is_private_or_loopback(peer)
    client_ip = peer or "0.0.0.0"
    country_raw = ""

    if trusted_proxy:
        if cfg["rum_trust_cf_headers"]:
            cf_ip = norm_hdrs.get("cf-connecting-ip", "").strip()
            if cf_ip:
                try:
                    ipaddress.ip_address(cf_ip)
                    client_ip = cf_ip
                except ValueError:
                    pass
            country_raw = norm_hdrs.get("cf-ipcountry", "").strip().upper()
        if client_ip == peer or not client_ip:
            xff = norm_hdrs.get("x-forwarded-for", "").strip()
            if xff:
                hops = [h.strip() for h in xff.split(",") if h.strip()]
                # Pick rightmost non-private hop (never blindly trust spoofable leftmost hop).
                for hop in reversed(hops):
                    if not _is_private_or_loopback(hop):
                        client_ip = hop
                        break

    iso3 = ISO2_TO_ISO3.get(country_raw, "ZZZ") if (len(country_raw) == 2 and country_raw not in ("XX", "T1")) else "ZZZ"
    return client_ip, iso3


def validate_allowed_origins(origins: list[str] | None) -> list[str]:
    """Validate ``rum_allowed_origins``: exact ``https://host[:port]`` or bare hostname; no ``*``/``null``."""
    if not origins:
        return []
    if len(origins) > 10:
        raise ValueError("rum_allowed_origins exceeds maximum of 10 entries")
    out: list[str] = []
    for raw in origins:
        val = str(raw or "").strip().lower()
        if not val or val == "null" or "*" in val:
            raise ValueError("rum_allowed_origins must not contain wildcards, empty values, or 'null'")
        if "://" in val:
            p = urlparse(val)
            if p.scheme not in ("https", "http") or not p.hostname or p.path not in ("", "/") or p.query or p.fragment:
                raise ValueError(f"invalid origin URL: {val}")
            host = p.hostname
            try:
                port = p.port
            except ValueError as exc:
                raise ValueError(f"invalid port in origin: {val}") from exc
            if port and not ((p.scheme == "https" and port == 443) or (p.scheme == "http" and port == 80)):
                norm = f"{p.scheme}://{host}:{port}"
            else:
                norm = f"{p.scheme}://{host}"
            if norm not in out:
                out.append(norm)
        else:
            if not _ORIGIN_HOST_RE.match(val):
                raise ValueError(f"invalid origin host: {val}")
            if val not in out:
                out.append(val)
    return out


def validate_origin(
    origin: str | None,
    referer: str | None,
    *,
    canonical_host: str,
    allowed_origins: list[str],
) -> str | None:
    """Validate request ``Origin`` (or ``Referer`` fallback).

    CRITICAL: if ``Origin`` header is explicitly present with value ``"null"``,
    reject immediately (return ``None``) before checking ``Referer``.
    Returns the exact origin string to echo in ``Access-Control-Allow-Origin`` (never ``*``).
    """
    orig_raw = str(origin).strip() if origin is not None else ""
    if orig_raw.lower() == "null":
        return None

    candidate = orig_raw
    if not candidate and referer:
        try:
            rp = urlparse(str(referer).strip())
            if rp.scheme in ("http", "https") and rp.hostname:
                try:
                    port = rp.port
                except ValueError:
                    port = None
                if port and not ((rp.scheme == "https" and port == 443) or (rp.scheme == "http" and port == 80)):
                    candidate = f"{rp.scheme}://{rp.hostname}:{port}"
                else:
                    candidate = f"{rp.scheme}://{rp.hostname}"
        except Exception:
            return None

    if not candidate or candidate.lower() == "null":
        return None
    try:
        p = urlparse(candidate)
    except Exception:
        return None
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        return None

    cand_low = candidate.lower().rstrip("/")
    cand_host = p.hostname.lower()
    if canonical_host and same_site_host(cand_low, canonical_host):
        return f"{p.scheme}://{p.netloc}"
    for allowed in allowed_origins or []:
        al = str(allowed or "").strip().lower().rstrip("/")
        if not al or al == "null" or "*" in al:
            continue
        if "://" in al:
            if cand_low == al:
                return f"{p.scheme}://{p.netloc}"
        else:
            if cand_host == al or same_site_host(cand_low, al):
                return f"{p.scheme}://{p.netloc}"
    return None


def _cors_headers(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Vary": "Origin",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
    }


def is_bot_user_agent(ua: str | None) -> bool:
    """Return True if the User-Agent matches common bots/crawlers/headless browsers."""
    raw = str(ua or "").strip()
    if not raw:
        return False
    return bool(_BOT_UA_RE.search(raw))


def sanitize_page_path(raw_path: str | None) -> str:
    """Strip scheme/host/query/fragment/control chars, require leading ``/``, cap at 255 chars."""
    raw = re.sub(r"[\x00-\x1f\x7f]+", "", str(raw_path or "/")).strip()
    if not raw:
        return "/"
    if "://" in raw:
        try:
            raw = urlparse(raw).path or "/"
        except Exception:
            return "/"
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw[:255]


def compute_metric_rating(metric_name: str, value: float) -> str:
    """Server-side Core Web Vitals rating (never trust client-supplied rating)."""
    m = str(metric_name or "").upper()
    v = float(value)
    if m == "LCP":
        return "good" if v <= 2500.0 else ("needs-improvement" if v <= 4000.0 else "poor")
    if m == "INP":
        return "good" if v <= 200.0 else ("needs-improvement" if v <= 500.0 else "poor")
    if m == "CLS":
        return "good" if v <= 0.1 else ("needs-improvement" if v <= 0.25 else "poor")
    if m == "TTFB":
        return "good" if v <= 800.0 else ("needs-improvement" if v <= 1800.0 else "poor")
    raise ValueError(f"unsupported metric: {metric_name}")


def generate_rum_snippet(
    write_key: str,
    *,
    collect_url: str,
    sample_rate: float = 1.0,
    consent_required: bool = False,
) -> str:
    """Return a minimal cookieless ``web-vitals`` v4 client snippet."""
    sr = max(0.001, min(1.0, float(sample_rate)))
    url_json = json.dumps(str(collect_url))
    key_json = json.dumps(str(write_key))
    consent_line = (
        "  if (window.__brRumConsent !== true) return;\n"
        if consent_required
        else ""
    )
    return (
        "<!-- First-party cookieless Web Vitals RUM (zero PII). Legal review recommended before EEA/regulated use. -->\n"
        "<script type=\"module\">\n"
        "  if (navigator.doNotTrack === '1' || navigator.globalPrivacyControl === true) { /* respect DNT/GPC */ }\n"
        f"  else if (Math.random() <= {sr:.3f}) {{\n"
        f"{consent_line}"
        "    import('https://unpkg.com/web-vitals@4/dist/web-vitals.attribution.js?module').catch(() =>\n"
        "      import('https://unpkg.com/web-vitals@4/dist/web-vitals.js?module')\n"
        "    ).then(({ onLCP, onINP, onCLS, onTTFB }) => {\n"
        "      const dev = window.innerWidth < 768 ? 'mobile' : (window.innerWidth < 1024 ? 'tablet' : 'desktop');\n"
        "      const send = (m) => {\n"
        f"        const body = JSON.stringify({{ site_key: {key_json}, metric: m.name, value: m.value, path: location.pathname, device: dev, nav: m.navigationType || 'unknown', conn: (navigator.connection && navigator.connection.effectiveType) || 'unknown' }});\n"
        f"        const ep = {url_json};\n"
        "        if (navigator.sendBeacon) navigator.sendBeacon(ep, new Blob([body], { type: 'text/plain' }));\n"
        "        else fetch(ep, { method: 'POST', body, keepalive: true, headers: { 'Content-Type': 'text/plain' } }).catch(() => {});\n"
        "      };\n"
        "      onLCP(send); onINP(send); onCLS(send); onTTFB(send);\n"
        "    }).catch(() => {});\n"
        "  }\n"
        "</script>"
    )


def check_preflight_origin(
    origin: str | None,
    *,
    client_ip: str = "",
    headers: dict[str, str] | None = None,
    conn: Any = None,
) -> tuple[int, dict[str, str]]:
    """Validate ``OPTIONS /rum/collect`` against active RUM-enabled sites' origins."""
    orig_raw = str(origin).strip() if origin is not None else ""
    if not orig_raw or orig_raw.lower() == "null":
        return 403, {}
    if client_ip:
        cfg = telemetry_config()
        eff_ip, _ = extract_client_ip(client_ip, headers or {})
        if not _check_sliding_rate(_IP_BUCKETS, _hash_ip(eff_ip), int(cfg["rum_ip_rate_limit_per_min"])):
            return 429, {"Retry-After": "60"}
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT s.domain, tc.rum_allowed_origins
              FROM site_telemetry_config tc
              JOIN sites s ON s.site_id = tc.site_id
             WHERE tc.rum_enabled = TRUE
               AND s.is_active = TRUE
            """
        )
        rows = cur.fetchall() or []
    for row in rows:
        allowed = row.get("rum_allowed_origins")
        allowed_list = allowed if isinstance(allowed, list) else []
        matched = validate_origin(
            orig_raw,
            None,
            canonical_host=str(row.get("domain") or ""),
            allowed_origins=allowed_list,
        )
        if matched:
            return 204, _cors_headers(matched)
    return 403, {}


def ingest_rum_beacon(
    raw_body: bytes,
    *,
    headers: dict[str, str],
    client_ip: str,
    conn: Any = None,
) -> tuple[int, dict[str, str], dict[str, Any] | None]:
    """Validate & store one first-party Web Vitals beacon.

    Returns ``(http_status, response_headers, json_error_body_or_none)``.
    Order: body cap -> DNT/GPC drop -> bot UA drop -> salted-IP rate limit (BEFORE DB)
    -> site_key lookup -> strict Origin/Referer + CORS -> per-site rate limit -> insert.
    """
    if len(raw_body) > MAX_RUM_BODY_BYTES:
        return 413, {}, {"detail": "payload too large"}

    norm_hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

    # Respect DNT / GPC silently (no DB write).
    if norm_hdrs.get("dnt", "").strip() == "1" or norm_hdrs.get("sec-gpc", "").strip() == "1":
        return 204, {}, None

    # Drop bots/crawlers/headless browsers silently (no DB write).
    if is_bot_user_agent(norm_hdrs.get("user-agent")):
        return 204, {}, None

    cfg = telemetry_config()
    eff_ip, country_iso3 = extract_client_ip(client_ip, norm_hdrs)
    ip_bucket = _hash_ip(eff_ip)
    if not _check_sliding_rate(_IP_BUCKETS, ip_bucket, int(cfg["rum_ip_rate_limit_per_min"])):
        return 429, {"Retry-After": "60"}, {"detail": "rate limit exceeded"}

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return 422, {}, {"detail": "invalid json"}
    if not isinstance(payload, dict):
        return 422, {}, {"detail": "payload must be a JSON object"}

    site_key = str(payload.get("site_key") or "").strip()
    if not _WRITE_KEY_RE.match(site_key):
        return 403, {}, {"detail": "forbidden"}

    opened_conn = None
    active_conn = conn
    try:
        if active_conn is None:
            opened_conn = psycopg2.connect("")
            active_conn = opened_conn
        with active_conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT tc.site_id::text, tc.tenant_id::text, tc.rum_sample_rate,
                       tc.rum_allowed_origins, s.domain
                  FROM site_telemetry_config tc
                  JOIN sites s ON s.site_id = tc.site_id
                 WHERE tc.rum_write_key = %s
                   AND tc.rum_enabled = TRUE
                   AND s.is_active = TRUE
                """,
                (site_key,),
            )
            site_row = cur.fetchone()

        if not site_row:
            return 403, {}, {"detail": "forbidden"}

        allowed_origins = site_row.get("rum_allowed_origins")
        allowed_list = allowed_origins if isinstance(allowed_origins, list) else []
        # Explicit Origin: null MUST be rejected before Referer fallback.
        raw_origin = norm_hdrs["origin"] if "origin" in norm_hdrs else None
        raw_referer = norm_hdrs.get("referer")
        matched_origin = validate_origin(
            raw_origin,
            raw_referer,
            canonical_host=str(site_row.get("domain") or ""),
            allowed_origins=allowed_list,
        )
        if not matched_origin:
            return 403, {}, {"detail": "origin not allowed"}

        cors = _cors_headers(matched_origin)
        site_id = str(site_row["site_id"])
        tenant_id = str(site_row["tenant_id"])

        if not _check_sliding_rate(_SITE_BUCKETS, site_id, int(cfg["rum_site_rate_limit_per_min"])):
            return 429, {**cors, "Retry-After": "60"}, {"detail": "site rate limit exceeded"}

        metric_name = str(payload.get("metric") or "").strip().upper()
        if metric_name not in METRIC_UPPER_BOUNDS:
            return 422, cors, {"detail": "invalid metric"}

        raw_val = payload.get("value")
        if isinstance(raw_val, bool) or raw_val is None:
            return 422, cors, {"detail": "invalid metric value"}
        try:
            metric_value = float(raw_val)
        except (TypeError, ValueError):
            return 422, cors, {"detail": "invalid metric value"}
        if not math.isfinite(metric_value) or metric_value < 0.0 or metric_value > METRIC_UPPER_BOUNDS[metric_name]:
            return 422, cors, {"detail": "metric value out of bounds"}

        device = str(payload.get("device") or "desktop").strip().lower()
        if device not in VALID_DEVICES:
            device = "desktop"
        nav_type = str(payload.get("nav") or "unknown").strip().lower()
        if nav_type not in VALID_NAV_TYPES:
            nav_type = "unknown"
        conn_type = str(payload.get("conn") or "unknown").strip().lower()
        if conn_type not in VALID_CONN_TYPES:
            conn_type = "unknown"

        page_path = sanitize_page_path(payload.get("path"))
        rating = compute_metric_rating(metric_name, metric_value)
        sample_rate = float(site_row.get("rum_sample_rate") or 1.0)

        with active_conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO rum_web_vitals_events (
                    tenant_id, site_id, page_path, metric_name, metric_value,
                    rating, device_class, country, nav_type, connection_type, sample_rate
                ) VALUES (
                    %s::uuid, %s::uuid, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    tenant_id,
                    site_id,
                    page_path,
                    metric_name,
                    metric_value,
                    rating,
                    device,
                    country_iso3,
                    nav_type,
                    conn_type,
                    sample_rate,
                ),
            )
        if opened_conn is not None:
            opened_conn.commit()
        return 204, cors, None
    finally:
        if opened_conn is not None:
            opened_conn.close()


def get_rum_summary(
    site_id: str,
    tenant_id: str,
    *,
    days: int = 28,
    device_class: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Compute exact ``PERCENTILE_CONT(0.75)`` p75 summary per metric (never merged with PSI/CrUX)."""
    cfg = telemetry_config()
    eff_days = max(1, min(90, int(days)))
    min_samples = int(cfg["rum_min_samples_for_p75"])
    clauses = [
        "site_id = %s::uuid",
        "tenant_id = %s::uuid",
        "recorded_at >= NOW() - make_interval(days => %s)",
    ]
    params: list[Any] = [site_id, tenant_id, eff_days]
    if device_class:
        dc = str(device_class).strip().lower()
        if dc not in VALID_DEVICES:
            raise ValueError(f"invalid device_class: {device_class}")
        clauses.append("device_class = %s")
        params.append(dc)
    where_sql = " AND ".join(clauses)

    metrics_out: dict[str, dict[str, Any]] = {
        m: {
            "count": 0,
            "p75": None,
            "rating": None,
            "sample_status": "no_data",
            "good_pct": None,
            "needs_improvement_pct": None,
            "poor_pct": None,
        }
        for m in VALID_METRICS
    }
    slowest_lcp: list[dict[str, Any]] = []
    total_events = 0

    with _cursor(conn) as cur:
        cur.execute(
            f"""
            SELECT metric_name,
                   COUNT(*)::int AS cnt,
                   PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY metric_value) AS p75,
                   COUNT(*) FILTER (WHERE rating = 'good')::int AS good_cnt,
                   COUNT(*) FILTER (WHERE rating = 'needs-improvement')::int AS ni_cnt,
                   COUNT(*) FILTER (WHERE rating = 'poor')::int AS poor_cnt
              FROM rum_web_vitals_events
             WHERE {where_sql}
             GROUP BY metric_name
            """,
            tuple(params),
        )
        for row in cur.fetchall() or []:
            m = str(row.get("metric_name") or "").upper()
            if m not in metrics_out:
                continue
            cnt = int(row.get("cnt") or 0)
            total_events += cnt
            p75 = round(float(row["p75"]), 3 if m == "CLS" else 1) if row.get("p75") is not None else None
            sample_status = "no_data" if cnt == 0 else ("low_sample" if cnt < min_samples else "sufficient")
            metrics_out[m] = {
                "count": cnt,
                "p75": p75,
                "rating": compute_metric_rating(m, p75) if p75 is not None else None,
                "sample_status": sample_status,
                "good_pct": round(100.0 * int(row.get("good_cnt") or 0) / cnt, 1) if cnt else None,
                "needs_improvement_pct": round(100.0 * int(row.get("ni_cnt") or 0) / cnt, 1) if cnt else None,
                "poor_pct": round(100.0 * int(row.get("poor_cnt") or 0) / cnt, 1) if cnt else None,
            }

        cur.execute(
            f"""
            SELECT page_path,
                   COUNT(*)::int AS cnt,
                   PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY metric_value) AS p75_lcp
              FROM rum_web_vitals_events
             WHERE {where_sql} AND metric_name = 'LCP'
             GROUP BY page_path
             ORDER BY p75_lcp DESC
             LIMIT 10
            """,
            tuple(params),
        )
        for row in cur.fetchall() or []:
            slowest_lcp.append({
                "page_path": row["page_path"],
                "count": int(row["cnt"] or 0),
                "p75_lcp": round(float(row["p75_lcp"]), 1) if row.get("p75_lcp") is not None else None,
            })

    return {
        "site_id": str(site_id),
        "source_key": "first_party_rum",
        "reliability": "authoritative",
        "days": eff_days,
        "device_class": device_class,
        "min_samples_for_p75": min_samples,
        "total_events": total_events,
        "metrics": metrics_out,
        "slowest_lcp_paths": slowest_lcp,
        "note": "First-party real-user field telemetry; strictly distinct from PSI Lab and CrUX Field.",
    }


def upsert_site_telemetry_config(
    site_id: str,
    tenant_id: str,
    *,
    clarity_enabled: bool | None = None,
    clarity_project_id: str | None = None,
    clarity_consent_required: bool | None = None,
    rum_enabled: bool | None = None,
    rum_sample_rate: float | None = None,
    rum_allowed_origins: list[str] | None = None,
    rum_consent_required: bool | None = None,
    rotate_rum_key: bool = False,
    conn: Any = None,
) -> dict[str, Any]:
    """Upsert per-site Clarity & RUM config; generate ``rum_write_key`` on first enable."""
    from worker.telemetry.clarity import validate_clarity_project_id

    clean_pid = validate_clarity_project_id(clarity_project_id) if clarity_project_id is not None else None
    clean_origins = validate_allowed_origins(rum_allowed_origins) if rum_allowed_origins is not None else None
    if rum_sample_rate is not None:
        sr = float(rum_sample_rate)
        if not math.isfinite(sr) or sr <= 0.0 or sr > 1.0:
            raise ValueError("rum_sample_rate must be in (0, 1]")

    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT clarity_enabled, clarity_project_id, clarity_consent_required,
                   clarity_install_status, clarity_verified_at,
                   rum_enabled, rum_write_key, rum_sample_rate,
                   rum_allowed_origins, rum_consent_required
              FROM site_telemetry_config
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid
            """,
            (site_id, tenant_id),
        )
        existing = cur.fetchone()

        eff_c_en = bool(existing["clarity_enabled"]) if existing else False
        if clarity_enabled is not None:
            eff_c_en = bool(clarity_enabled)
        eff_c_pid = existing["clarity_project_id"] if existing else None
        if clarity_project_id is not None:
            eff_c_pid = clean_pid
        eff_c_consent = bool(existing["clarity_consent_required"]) if existing else True
        if clarity_consent_required is not None:
            eff_c_consent = bool(clarity_consent_required)
        eff_c_status = str(existing["clarity_install_status"]) if existing else "not_configured"
        if not eff_c_pid:
            eff_c_status = "not_configured"
            eff_c_en = False
        elif eff_c_status == "not_configured" or (existing and eff_c_pid != existing.get("clarity_project_id")):
            eff_c_status = "pending_install"

        eff_r_en = bool(existing["rum_enabled"]) if existing else False
        if rum_enabled is not None:
            eff_r_en = bool(rum_enabled)
        eff_r_key = existing["rum_write_key"] if existing else None
        if (eff_r_en and not eff_r_key) or rotate_rum_key:
            eff_r_key = secrets.token_urlsafe(32)
        eff_r_sr = float(existing["rum_sample_rate"]) if existing else 1.0
        if rum_sample_rate is not None:
            eff_r_sr = float(rum_sample_rate)
        eff_r_origins = list(existing["rum_allowed_origins"] or []) if existing else []
        if clean_origins is not None:
            eff_r_origins = clean_origins
        eff_r_consent = bool(existing["rum_consent_required"]) if existing else False
        if rum_consent_required is not None:
            eff_r_consent = bool(rum_consent_required)

        cur.execute(
            """
            INSERT INTO site_telemetry_config (
                site_id, tenant_id,
                clarity_enabled, clarity_project_id, clarity_consent_required, clarity_install_status,
                rum_enabled, rum_write_key, rum_sample_rate, rum_allowed_origins, rum_consent_required
            ) VALUES (
                %s::uuid, %s::uuid,
                %s, %s, %s, %s,
                %s, %s, %s, %s::jsonb, %s
            )
            ON CONFLICT (site_id) DO UPDATE SET
                clarity_enabled = EXCLUDED.clarity_enabled,
                clarity_project_id = EXCLUDED.clarity_project_id,
                clarity_consent_required = EXCLUDED.clarity_consent_required,
                clarity_install_status = EXCLUDED.clarity_install_status,
                rum_enabled = EXCLUDED.rum_enabled,
                rum_write_key = EXCLUDED.rum_write_key,
                rum_sample_rate = EXCLUDED.rum_sample_rate,
                rum_allowed_origins = EXCLUDED.rum_allowed_origins,
                rum_consent_required = EXCLUDED.rum_consent_required,
                updated_at = NOW()
             WHERE site_telemetry_config.tenant_id = EXCLUDED.tenant_id
            RETURNING site_id::text, tenant_id::text,
                      clarity_enabled, clarity_project_id, clarity_consent_required,
                      clarity_install_status, clarity_verified_at,
                      rum_enabled, rum_write_key, rum_sample_rate,
                      rum_allowed_origins, rum_consent_required, updated_at
            """,
            (
                site_id,
                tenant_id,
                eff_c_en,
                eff_c_pid,
                eff_c_consent,
                eff_c_status,
                eff_r_en,
                eff_r_key,
                eff_r_sr,
                json.dumps(eff_r_origins),
                eff_r_consent,
            ),
        )
        row = dict(cur.fetchone() or {})
    if row.get("clarity_verified_at") is not None:
        row["clarity_verified_at"] = row["clarity_verified_at"].isoformat()
    if row.get("updated_at") is not None:
        row["updated_at"] = row["updated_at"].isoformat()
    row["rum_sample_rate"] = float(row.get("rum_sample_rate") or 1.0)
    return row


def get_site_telemetry_config(site_id: str, tenant_id: str, *, conn: Any = None) -> dict[str, Any]:
    """Read per-site telemetry config plus open Clarity/RUM gaps."""
    with _cursor(conn) as cur:
        cur.execute(
            """
            SELECT site_id::text, tenant_id::text,
                   clarity_enabled, clarity_project_id, clarity_consent_required,
                   clarity_install_status, clarity_verified_at,
                   rum_enabled, rum_write_key, rum_sample_rate,
                   rum_allowed_origins, rum_consent_required, updated_at
              FROM site_telemetry_config
             WHERE site_id = %s::uuid AND tenant_id = %s::uuid
            """,
            (site_id, tenant_id),
        )
        row = cur.fetchone()
        cur.execute(
            """
            SELECT source_key, gap_code, severity, message, status, last_seen_at
              FROM data_gaps
             WHERE site_id = %s::uuid
               AND tenant_id = %s::uuid
               AND source_key IN ('clarity', 'first_party_rum')
               AND status = 'open'
             ORDER BY last_seen_at DESC
             LIMIT 10
            """,
            (site_id, tenant_id),
        )
        gaps = []
        for g in cur.fetchall() or []:
            gd = dict(g)
            if gd.get("last_seen_at") is not None:
                gd["last_seen_at"] = gd["last_seen_at"].isoformat()
            gaps.append(gd)

    if not row:
        return {
            "site_id": str(site_id),
            "tenant_id": str(tenant_id),
            "clarity_enabled": False,
            "clarity_project_id": None,
            "clarity_consent_required": True,
            "clarity_install_status": "not_configured",
            "clarity_verified_at": None,
            "rum_enabled": False,
            "rum_write_key": None,
            "rum_sample_rate": 1.0,
            "rum_allowed_origins": [],
            "rum_consent_required": False,
            "open_gaps": gaps,
        }
    out = dict(row)
    if out.get("clarity_verified_at") is not None:
        out["clarity_verified_at"] = out["clarity_verified_at"].isoformat()
    if out.get("updated_at") is not None:
        out["updated_at"] = out["updated_at"].isoformat()
    out["rum_sample_rate"] = float(out.get("rum_sample_rate") or 1.0)
    out["open_gaps"] = gaps
    return out


__all__ = [
    "ISO2_TO_ISO3",
    "MAX_RUM_BODY_BYTES",
    "METRIC_UPPER_BOUNDS",
    "RUM_LEGAL_CAVEAT",
    "VALID_METRICS",
    "check_preflight_origin",
    "compute_metric_rating",
    "extract_client_ip",
    "generate_rum_snippet",
    "get_rum_summary",
    "get_site_telemetry_config",
    "ingest_rum_beacon",
    "is_bot_user_agent",
    "reset_rate_limiters",
    "sanitize_page_path",
    "upsert_site_telemetry_config",
    "validate_allowed_origins",
    "validate_origin",
]
