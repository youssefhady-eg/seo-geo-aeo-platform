"""Microsoft Clarity client-side onboarding, snippet generation & passive install verification.

No server-side Clarity API scraping and zero raw session/heatmap storage.
"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
from psycopg2.extras import RealDictCursor

from worker import provenance

log = logging.getLogger("worker.telemetry.clarity")

_PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9]{6,32}$")

CLARITY_CAVEATS = (
    "Proprietary Microsoft-hosted service: session recordings retained 30 days; "
    "heatmaps retained 9 months / 100k pageviews. Data Export API is aggregate-only "
    "(10 req/day, 1-3 day window) and is NOT scraped or ingested by this platform. "
    "Zero raw session recordings, heatmaps, or visitor PII are stored in Postgres. "
    "Legal review recommended before enabling on regulated/EEA traffic."
)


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


def validate_clarity_project_id(project_id: str | None) -> str | None:
    """Validate a public Clarity project ID (``^[a-zA-Z0-9]{6,32}$``)."""
    if project_id is None:
        return None
    clean = str(project_id).strip()
    if not clean:
        return None
    if not _PROJECT_ID_RE.match(clean):
        raise ValueError("clarity_project_id must match ^[a-zA-Z0-9]{6,32}$")
    return clean


def generate_clarity_snippet(project_id: str, *, consent_required: bool = True) -> str:
    """Return an installable Microsoft Clarity HTML snippet (consent-gated by default)."""
    pid = validate_clarity_project_id(project_id)
    if not pid:
        raise ValueError("clarity_project_id is required")
    consent_block = ""
    if consent_required:
        consent_block = (
            "<!-- Consent gate: keep false until your CMP obtains user approval, "
            "then call window.clarity('consent', true); -->\n"
            "<script>window.clarity=window.clarity||function(){(window.clarity.q=window.clarity.q||[]).push(arguments);};"
            "window.clarity('consent',false);</script>\n"
        )
    return (
        f"{consent_block}"
        "<script type=\"text/javascript\">\n"
        "  (function(c,l,a,r,i,t,y){\n"
        "    c[a]=c[a]||function(){(c[a].q=c[a].q||[]).push(arguments)};\n"
        "    t=l.createElement(r);t.async=1;t.src=\"https://www.clarity.ms/tag/\"+i;\n"
        "    y=l.getElementsByTagName(r)[0];y.parentNode.insertBefore(t,y);\n"
        f"  }})(window, document, \"clarity\", \"script\", \"{pid}\");\n"
        "</script>"
    )


def detect_clarity_in_html(html: str, project_id: str) -> bool:
    """Passively detect Clarity loader for ``project_id`` with exact delimiter boundaries."""
    raw = re.sub(r"<!--.*?-->", " ", str(html or ""), flags=re.S)
    pid = str(project_id or "").strip()
    if not raw or not _PROJECT_ID_RE.match(pid):
        return False
    esc = re.escape(pid)
    tag_re = re.compile(rf"clarity\.ms/tag/{esc}(?![a-zA-Z0-9])", re.I)
    if tag_re.search(raw):
        return True
    loader_re = re.compile(
        rf"""["']clarity["']\s*,\s*["']script["']\s*,\s*["']{esc}["']""",
        re.I,
    )
    return bool(loader_re.search(raw))


def record_clarity_check(
    site_id: str,
    tenant_id: str,
    *,
    installed: bool,
    conn: Any = None,
) -> str:
    """Persist passive Clarity install verification result and manage ``clarity_snippet_missing`` gap."""
    new_status = "verified" if installed else "missing_on_site"
    with _cursor(conn) as cur:
        if installed:
            cur.execute(
                """
                UPDATE site_telemetry_config
                   SET clarity_install_status = 'verified',
                       clarity_verified_at = NOW(),
                       updated_at = NOW()
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                """,
                (site_id, tenant_id),
            )
        else:
            cur.execute(
                """
                UPDATE site_telemetry_config
                   SET clarity_install_status = 'missing_on_site',
                       updated_at = NOW()
                 WHERE site_id = %s::uuid
                   AND tenant_id = %s::uuid
                """,
                (site_id, tenant_id),
            )
    if installed:
        provenance.resolve_data_gap(
            source_key="clarity",
            gap_code="clarity_snippet_missing",
            site_id=site_id,
            conn=conn,
        )
    else:
        provenance.upsert_data_gap(
            source_key="clarity",
            gap_code="clarity_snippet_missing",
            message="Microsoft Clarity snippet was not detected in scanned HTML.",
            severity="info",
            tenant_id=tenant_id,
            site_id=site_id,
            conn=conn,
        )
    return new_status


__all__ = [
    "CLARITY_CAVEATS",
    "detect_clarity_in_html",
    "generate_clarity_snippet",
    "record_clarity_check",
    "validate_clarity_project_id",
]
