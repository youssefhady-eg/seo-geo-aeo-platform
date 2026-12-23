"""Telegram HTML/BiDi formatters and zero-JS internal read-only HTML dashboard."""
from __future__ import annotations

import html
from typing import Any

from worker.bot.composer import render_chunks
from worker.bot.telegram_fmt import code_chip, escape_html

DASHBOARD_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _fmt_val(val: Any, fallback: str = "unverified") -> str:
    return fallback if val is None else str(val)


def format_unified_report_html(report: dict[str, Any], *, lang: str = "en") -> list[str]:
    """Render compact Telegram-safe HTML chunks (<=3900 chars, balanced tags, BiDi-safe)."""
    ar = str(lang or "en").strip().lower() == "ar"
    site = report.get("site") or {}
    dom = str(site.get("domain") or "site")
    sec = report.get("sections") or {}
    unv = "غير متحقق" if ar else "unverified"
    lines: list[str] = [
        f"<b>{'تقرير الموقع الموحّد' if ar else 'Unified Site Report'} — {code_chip(dom)}</b>",
        f"{'الحالة' if ar else 'Status'}: <b>{escape_html(report.get('overall_status'))}</b> · "
        f"{int(report.get('verified_sections_count') or 0)}/8 {'قسم متحقق' if ar else 'sections verified'} · "
        f"{'فجوات' if ar else 'gaps'}: <b>{int(report.get('open_gaps_count') or 0)}</b>",
    ]

    aud = (sec.get("audits") or {}).get("data") or {}
    aud_lbl = (sec.get("audits") or {}).get("reliability_label") or "unverified"
    lines.append(
        f"• <b>{'التدقيق والصحة' if ar else 'Health &amp; Audits'}</b> [{escape_html(aud_lbl)}]: "
        f"{escape_html(_fmt_val(aud.get('unified_score'), unv))}/100 · "
        f"AEO {escape_html(_fmt_val(aud.get('aeo_score'), unv))} · "
        f"P0={escape_html(_fmt_val(aud.get('p0_count'), unv))}"
    )

    cwv = (sec.get("cwv") or {}).get("data") or {}
    lab = cwv.get("lab") or {}
    crux = cwv.get("crux_field") or {}
    lines.append(
        f"• <b>CWV Lab (PSI)</b> [{escape_html(lab.get('reliability_label') or 'unverified')}]: "
        f"LCP {escape_html(_fmt_val(lab.get('lcp_ms'), unv))} ms · CLS {escape_html(_fmt_val(lab.get('cls'), unv))}"
    )
    lines.append(
        f"• <b>CWV Field (CrUX)</b> [{escape_html(crux.get('reliability_label') or 'unverified')}]: "
        f"LCP {escape_html(_fmt_val(crux.get('lcp_ms'), unv))} ms · INP {escape_html(_fmt_val(crux.get('inp_ms'), unv))} ms"
    )

    bl = (sec.get("backlinks") or {}).get("data") or {}
    bl_lbl = (sec.get("backlinks") or {}).get("reliability_label") or "unverified"
    lines.append(
        f"• <b>Boost&amp;Rank Authority</b> [{escape_html(bl_lbl)}]: "
        f"{escape_html(_fmt_val(bl.get('boostrank_authority'), unv))} "
        f"({escape_html(bl.get('authority_status') or 'insufficient_graph')})"
    )

    vis = (sec.get("visibility") or {}).get("data") or {}
    gsc = vis.get("gsc") or {}
    sx = vis.get("searxng_proxy") or {}
    lines.append(
        f"• <b>GSC</b> [{escape_html(gsc.get('reliability_label') or 'unverified')}]: "
        f"clicks {escape_html(_fmt_val(gsc.get('clicks'), unv))} · pos {escape_html(_fmt_val(gsc.get('weighted_position'), unv))}"
    )
    lines.append(
        f"• <b>SearXNG</b> [{escape_html(sx.get('reliability_label') or 'unverified')}]: "
        f"{escape_html(_fmt_val(sx.get('visibility_rate_pct'), unv))}% (not Google rank)"
    )

    rum_d = (sec.get("rum") or {}).get("data") or {}
    rum_m = rum_d.get("metrics") or {}
    lcp_r = (rum_m.get("LCP") or {}).get("p75")
    inp_r = (rum_m.get("INP") or {}).get("p75")
    lines.append(
        f"• <b>RUM p75</b> [{escape_html((sec.get('rum') or {}).get('reliability_label') or 'unverified')}]: "
        f"LCP {escape_html(_fmt_val(lcp_r, unv))} ms · INP {escape_html(_fmt_val(inp_r, unv))} ms"
    )

    geo = (sec.get("geo_probes") or {}).get("data") or {}
    nb = geo.get("non_branded") or {}
    lines.append(
        f"• <b>GEO Probe</b> [{escape_html((sec.get('geo_probes') or {}).get('reliability_label') or 'unverified')}]: "
        f"{escape_html(_fmt_val(nb.get('mention_rate_pct'), unv))}% mention (LLM proxy)"
    )
    return render_chunks("\n".join(lines), max_len=3900)


def format_alert_event_html(event: dict[str, Any], site: dict[str, Any], *, lang: str = "en") -> list[str]:
    """Render deterministic Telegram alert card (never sends to Telegram)."""
    ar = str(lang or "en").strip().lower() == "ar"
    dom = str(site.get("domain") or "site")
    sev = str(event.get("severity") or "warning").upper()
    metric = str(event.get("metric_key") or "")
    rel = str(event.get("data_reliability") or "unverified")
    obs = _fmt_val(event.get("observed_value"), "unverified")
    thr = _fmt_val(event.get("threshold"), "")
    summary = str(event.get("summary") or "")
    lines = [
        f"<b>[{'تنبيه' if ar else 'ALERT'} {escape_html(sev)}] — {code_chip(dom)}</b>",
        f"{'المقياس' if ar else 'Metric'}: {code_chip(metric)} [{escape_html(rel)}]",
        f"{'المرصود' if ar else 'Observed'}: <b>{escape_html(obs)}</b> · {'العتبة' if ar else 'Threshold'}: <b>{escape_html(thr)}</b>",
        escape_html(summary[:400]),
    ]
    return render_chunks("\n".join(lines), max_len=3900)


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def render_dashboard_html(
    report: dict[str, Any],
    active_alerts: list[dict[str, Any]] | None = None,
    *,
    lang: str = "en",
) -> str:
    """Minimal self-contained zero-JS internal HTML5 dashboard (inline CSS only, zero CDN/secrets)."""
    site = report.get("site") or {}
    dom = _esc(site.get("domain") or "site")
    ar = str(lang or "en").lower() == "ar"
    dir_attr = "rtl" if ar else "ltr"
    lang_attr = "ar" if ar else "en"
    alerts = active_alerts or []
    sections = report.get("sections") or {}

    cards_html: list[str] = []
    for key, sec in sections.items():
        if not isinstance(sec, dict):
            continue
        status = str(sec.get("status") or "unverified")
        rel = str(sec.get("reliability_label") or "unverified")
        badge_cls = "badge-auth" if rel == "authoritative" else ("badge-proxy" if rel == "proxy" else "badge-unv")
        data = sec.get("data") if isinstance(sec.get("data"), dict) else {}
        rows = []
        for dk, dv in data.items():
            if isinstance(dv, (dict, list)):
                compact = _esc(str(dv)[:180])
            else:
                compact = _esc("unverified" if dv is None else dv)
            rows.append(f"<tr><th>{_esc(dk)}</th><td>{compact}</td></tr>")
        cards_html.append(
            f"<section class=\"card\">"
            f"<h2>{_esc(key)} <span class=\"badge {badge_cls}\">{_esc(rel)}</span> "
            f"<span class=\"badge badge-status\">{_esc(status)}</span></h2>"
            f"<p class=\"caveat\">{_esc(sec.get('caveat') or '')}</p>"
            f"<table>{''.join(rows)}</table>"
            f"</section>"
        )

    alert_rows = "".join(
        f"<tr><td>{_esc(a.get('severity'))}</td><td>{_esc(a.get('status'))}</td>"
        f"<td><code>{_esc(a.get('metric_key'))}</code></td><td>{_esc(a.get('summary'))}</td></tr>"
        for a in alerts[:20]
    )
    alerts_heading = "التنبيهات النشطة" if ar else "Active Alerts"
    no_alerts_text = "لا توجد تنبيهات نشطة." if ar else "No active alerts."
    col_sev = "الخطورة" if ar else "Severity"
    col_status = "الحالة" if ar else "Status"
    col_metric = "المقياس" if ar else "Metric"
    col_summary = "الملخص" if ar else "Summary"
    alerts_html = (
        f"<section class=\"card\"><h2>{alerts_heading} ({len(alerts)})</h2>"
        f"<table><tr><th>{col_sev}</th><th>{col_status}</th><th>{col_metric}</th><th>{col_summary}</th></tr>{alert_rows}</table></section>"
        if alerts
        else f"<section class=\"card\"><h2>{alerts_heading} (0)</h2><p class=\"caveat\">{no_alerts_text}</p></section>"
    )

    page_title = "تقرير الموقع الموحّد" if ar else "Unified Site Report"
    lbl_ver = "الإصدار" if ar else "Version"
    lbl_status = "الحالة" if ar else "Status"
    lbl_verified = "المتحقق" if ar else "Verified"
    lbl_gaps = "الفجوات المفتوحة" if ar else "Open gaps"
    lbl_gen = "تاريخ الإنشاء" if ar else "Generated"

    return (
        f"<!DOCTYPE html><html lang=\"{lang_attr}\" dir=\"{dir_attr}\"><head>"
        f"<meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{page_title} — {dom}</title>"
        f"<style>"
        f"body{{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:1.5rem;background:#f7f8fa;color:#111827;}}"
        f"header{{margin-bottom:1.25rem;}}h1{{font-size:1.35rem;margin:0 0 .25rem 0;}}"
        f".meta{{color:#4b5563;font-size:.875rem;}}"
        f".grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:1rem;}}"
        f".card{{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:1rem;}}"
        f".card h2{{font-size:1rem;margin:0 0 .5rem 0;display:flex;gap:.4rem;flex-wrap:wrap;align-items:center;}}"
        f".caveat{{font-size:.78rem;color:#6b7280;margin:0 0 .6rem 0;}}"
        f".badge{{font-size:.7rem;padding:.15rem .45rem;border-radius:4px;font-weight:600;}}"
        f".badge-auth{{background:#dcfce7;color:#166534;}}.badge-proxy{{background:#fef3c7;color:#92400e;}}"
        f".badge-unv{{background:#f3f4f6;color:#374151;}}.badge-status{{background:#e0e7ff;color:#3730a3;}}"
        f"table{{width:100%;border-collapse:collapse;font-size:.82rem;}}"
        f"th,td{{text-align:left;padding:.25rem .35rem;border-top:1px solid #f3f4f6;vertical-align:top;word-break:break-word;}}"
        f"th{{color:#4b5563;width:42%;}}code{{background:#f3f4f6;padding:.05rem .25rem;border-radius:3px;}}"
        f"</style></head><body>"
        f"<header><h1>{page_title} — {dom}</h1>"
        f"<div class=\"meta\">{lbl_ver}: <code>{_esc(report.get('report_version'))}</code> · "
        f"{lbl_status}: <strong>{_esc(report.get('overall_status'))}</strong> · "
        f"{lbl_verified}: {_esc(report.get('verified_sections_count'))}/8 · "
        f"{lbl_gaps}: {_esc(report.get('open_gaps_count'))} · "
        f"{lbl_gen}: {_esc(report.get('generated_at'))}</div></header>"
        f"{alerts_html}"
        f"<div class=\"grid\">{''.join(cards_html)}</div>"
        f"</body></html>"
    )


__all__ = [
    "DASHBOARD_SECURITY_HEADERS",
    "format_alert_event_html",
    "format_unified_report_html",
    "render_dashboard_html",
]
