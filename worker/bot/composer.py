"""Deterministic Telegram HTML composers with Pydantic-validated LLM narrative only."""
from __future__ import annotations

import json
import html
import re
from typing import Any

from pydantic import ValidationError

from worker.bot import repo
from worker.bot.models import ActionBullet, ActionPlanDraft
from worker.bot.sanitize import strip_invisible
from worker.bot.telegram_fmt import LRI, PDI, chunk_html, code_chip, escape_html, normalize_url_lines

_PLAN_LEAK_RE = re.compile(r"(?:الدليل|السبب\s+المحتمل|Evidence|Likely\s+cause)\s*[:：]?", re.I)
_PRICE_RE = re.compile(
    r"(?:[$€£¥₹]|"
    r"\b(?:USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD)\b|"
    r"جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل)"
    r"\s*\d[\d,.\s]*|"
    r"\d[\d,.\s]*\s*(?:جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل|"
    r"USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD|[$€£¥₹])|"
    r"\b(?:price|pricing|cost|costs?|fee|fees?|plan|package|سعر|أسعار|اسعار|باقة|باقات)\b"
    r"[^\n]{0,40}\d[\d,.]*",
    re.I,
)


_CODE_SEGMENT_RE = re.compile(r"(<code\b[^>]*>.*?</code>)", re.I | re.S)
_INVISIBLE_EXCEPT_ISOLATES_RE = re.compile(r"[\u00AD\u061C\u200B-\u200F\u202A-\u202E\u2060-\u2065\u206A-\u206F\uFEFF]")


def _esc_text(value: Any, max_len: int | None = None) -> str:
    """Unescape pre-encoded DB/API text once, slice safely, then escape for Telegram HTML."""
    text = html.unescape("" if value is None else str(value))
    if max_len is not None:
        text = text[:max_len]
    return escape_html(text)


def _soft_200_html_label(signal: Any) -> str:
    if not isinstance(signal, dict):
        return ""
    if bool(signal.get("present")) or bool(signal.get("unverified")):
        return ""
    return ", soft-200 HTML" if str(signal.get("status")).strip() == "200" else ""


def render_chunks(html_text: str | None, max_len: int = 3900) -> list[str]:
    """Strip all invisible chars inside <code>, preserve LRI/PDI isolates outside <code>."""
    raw = str(html_text or "")
    parts = _CODE_SEGMENT_RE.split(raw)
    cleaned: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Inside <code>...</code>: strip ALL invisible chars including LRI/PDI.
            cleaned.append(strip_invisible(part))
        else:
            # Outside <code>: keep LRI (\u2066) / PDI (\u2069) emitted by code_chip().
            cleaned.append(_INVISIBLE_EXCEPT_ISOLATES_RE.sub("", part))
    normalized = normalize_url_lines("".join(cleaned))
    return chunk_html(normalized, max_len=max_len)


def truncate_utf8(text: str, max_bytes: int = 64) -> str:
    raw = str(text or "")
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def make_cro_opt_callback(domain: str, target: str | None = None) -> str:
    target = target or "/"
    return truncate_utf8(f"cro_opt:{strip_invisible(domain)}:{strip_invisible(target)}", 64)


def make_add_sub_callback(subdomain: str, adapter: str, root_domain: str) -> str:
    return truncate_utf8(
        f"add_sub:{strip_invisible(subdomain)}:{strip_invisible(adapter or 'custom')}:{strip_invisible(root_domain)}",
        64,
    )


def _grade(score: float | None) -> str:
    if score is None:
        return "unverified"
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def format_audit_report(report: dict[str, Any] | None, domain: str | None = None) -> str:
    r = report if isinstance(report, dict) else {}
    dom = domain or str(r.get("domain") or "site")
    breakdown = r.get("aeo_surface_breakdown")
    if not isinstance(breakdown, dict):
        from worker import correlate
        breakdown = correlate.openaeo_surface_breakdown(r)
    score = breakdown.get("score")
    grade = breakdown.get("grade") or _grade(score)
    unverified = bool(breakdown.get("unverified")) or score is None
    lines = [f"<b>Surface AEO Audit — {code_chip(dom)}</b>"]
    if unverified:
        reason = "probe failed"
        for key in ("error", "detail", "timed_out", "timeout"):
            if r.get(key):
                reason = str(r.get(key))[:180]
                break
        home = r.get("homepage") if isinstance(r.get("homepage"), dict) else {}
        status = home.get("status")
        if status is not None and not (isinstance(status, int) and 200 <= status < 300):
            reason = f"homepage status {status}"
        elif reason == "probe failed" and home.get("raw_html_text_chars") == 0:
            reason = "0 raw HTML characters with no crawler fetches"
        lines.append(f"Surface AEO: <b>unverified (probe failed)</b> — {escape_html(reason)}")
        lines.append("Deductions suppressed while the homepage probe is unverified.")
    else:
        total = breakdown.get("total_deduction")
        lines.append(
            f"Surface AEO: <b>{escape_html(score)}/100 (Grade {escape_html(grade)})</b> — "
            f"formula <code>{escape_html(breakdown.get('formula_version') or 'openaeo_surface_v2')}</code>"
        )
        lines.append(f"Total deduction: <b>{escape_html(total)}</b>")
        categories = breakdown.get("categories") or {}
        if isinstance(categories, dict) and categories:
            lines.append("<b>Weighted categories</b>")
            category_labels = (
                ("content_availability", "Content availability"),
                ("structured_data", "Structured data"),
                ("canonical_indexability", "Canonical / indexability"),
                ("geo_discovery", "GEO discovery"),
                ("rendering_fallback", "Rendering fallback"),
                ("measurement_reliability", "Measurement reliability"),
            )
            for key, label in category_labels:
                cat = categories.get(key) or {}
                if not cat:
                    continue
                lines.append(
                    f"• {label}: {escape_html(cat.get('score', 0))}/{escape_html(cat.get('weight', 0))} "
                    f"(deduction {escape_html(cat.get('deduction', 0))})"
                )
            all_findings = breakdown.get("findings") or []
            if all_findings:
                lines.append("<b>Weighted findings</b>")
                for idx, finding in enumerate(all_findings[:12], 1):
                    if not isinstance(finding, dict):
                        continue
                    msg = _neutralize_schema_text(str(finding.get("message") or ""))[:220]
                    lines.append(
                        f"{idx}. [{escape_html(str(finding.get('severity') or ''))}] {escape_html(msg)} "
                        f"(-{escape_html(finding.get('deduction', 0))})"
                    )
        else:
            comps = breakdown.get("components") or {}
            for key, label in (("problems", "Problems"), ("unverified_probes", "Unverified probes"), ("could_not_fetch", "Could not fetch")):
                comp = comps.get(key) or {}
                lines.append(
                    f"• {label}: {int(comp.get('count') or 0)} × {int(comp.get('per_item') or 0)} "
                    f"= {escape_html(comp.get('deduction', 0))} (cap {int(comp.get('cap') or 0)})"
                )
        comps = breakdown.get("components") or {}
        problems = (comps.get("problems") or {}).get("items") or []
        if problems:
            lines.append("<b>Measured problems</b>")
            for idx, item in enumerate(problems[:10], 1):
                raw = item.get("item") if isinstance(item, dict) else item
                if isinstance(raw, dict):
                    raw = raw.get("message") or raw.get("title") or json.dumps(raw, ensure_ascii=False)
                lines.append(f"{idx}. {escape_html(_neutralize_schema_text(str(raw))[:240])}")
    signals = breakdown.get("signals") or {}
    llms = signals.get("llms_txt") or {}
    llms_full = signals.get("llms_full_txt") or {}
    lines.append(
        f"llms.txt: present={bool(llms.get('present'))}, status={escape_html(llms.get('status'))}, "
        f"unverified={bool(llms.get('unverified'))}, penalty_applied={int(llms.get('penalty_applied') or 0)}"
        f"{_soft_200_html_label(llms)}"
    )
    lines.append(
        f"llms-full.txt: present={bool(llms_full.get('present'))}, status={escape_html(llms_full.get('status'))}, "
        f"unverified={bool(llms_full.get('unverified'))}, penalty_applied={int(llms_full.get('penalty_applied') or 0)}"
        f"{_soft_200_html_label(llms_full)}"
    )
    js_shell = bool(r.get("js_shell_suspected"))
    if js_shell:
        reasons = r.get("js_shell_reasons") or []
        reason_text = "; ".join(str(x) for x in reasons[:4]) if isinstance(reasons, list) else str(reasons)
        lines.append(f"JS shell suspected: <b>true</b> — {escape_html(reason_text or 'raw HTML is a JavaScript shell')}")
        lines.append("Raw HTML does not expose rendered content; treat content/pricing as unverified, not absent.")
    return "\n".join(lines)


def format_health_report(
    result: dict[str, Any] | None,
    *,
    lang: str = "en",
    include_header: bool = True,
) -> str:
    r = result if isinstance(result, dict) else {}
    ar = str(lang or "en").strip().lower() == "ar"
    dom = str(r.get("domain") or r.get("canonical_host") or "site")
    health = r.get("health") if isinstance(r.get("health"), dict) else {}
    lines: list[str] = []
    if include_header:
        title = "صحة الموقع" if ar else "Site Health"
        lines.append(f"<b>{title} — {code_chip(dom)}</b>")
    score = health.get("unified_score")
    grade = health.get("unified_grade") or _grade(score)
    unv = "غير متحقق" if ar else "unverified"
    ready_word = "جاهز" if ar else "ready"
    if score is None:
        lines.append(f"{'الصحة الموحّدة' if ar else 'Unified health'}: <b>{unv}</b>")
    else:
        cov_label = "التغطية" if ar else "coverage"
        grade_label = "التقدير" if ar else "Grade"
        lines.append(
            f"{'الصحة الموحّدة' if ar else 'Unified health'}: "
            f"<b>{escape_html(score)}/100 ({grade_label} {escape_html(grade)})</b> · "
            f"{cov_label} {escape_html(health.get('coverage_pct'))}%"
        )
    subs = health.get("subscores") or {}
    if isinstance(subs, dict) and subs:
        lines.append(
            (f"{'المقاييس الفرعية' if ar else 'Subscores'}: ") + " · ".join(
                f"{escape_html(k)}={escape_html(unv if v is None else v)}" for k, v in subs.items()
            )
        )
    blockers = health.get("blockers") or []
    if blockers:
        lines.append(f"<b>{'الموانع المقاسة' if ar else 'Measured blockers'}</b>")
        for b in blockers[:10]:
            lines.append(f"• {escape_html(str(b)[:240])}")
    geo = r.get("geo_readiness") or {}
    if isinstance(geo, dict) and geo.get("blockers"):
        lines.append(
            f"{'موانع GEO' if ar else 'GEO blockers'}: "
            + ", ".join(escape_html(str(x)) for x in geo.get("blockers", [])[:8])
        )
    sr = r.get("search_readiness") or {}
    if isinstance(sr, dict):
        lines.append(
            f"{'جاهزية البحث' if ar else 'Search readiness'}: "
            f"GSC={ready_word if sr.get('gsc_ready') else unv} · "
            f"GA4={ready_word if sr.get('ga4_ready') else unv} · "
            f"Bing={ready_word if sr.get('bing_ready') else unv}"
        )
    if r.get("latest_sync_at"):
        lines.append(
            f"{'آخر مزامنة' if ar else 'Last Site Brain sync'}: "
            f"<code>{escape_html(str(r.get('latest_sync_at'))[:19])}</code>"
        )
    prov = r.get("provenance") if isinstance(r.get("provenance"), dict) else {}
    open_gaps = prov.get("open_gaps") if isinstance(prov.get("open_gaps"), list) else []
    if open_gaps:
        gap_codes = ", ".join(escape_html(str(g.get("gap_code") or "")[:60]) for g in open_gaps[:6] if isinstance(g, dict))
        if gap_codes:
            lines.append(f"{'فجوات البيانات المفتوحة' if ar else 'Open data gaps'} ({len(open_gaps)}): {gap_codes}")
    bl = r.get("backlink_summary") if isinstance(r.get("backlink_summary"), dict) else {}
    bl_score = bl.get("boostrank_authority")
    bl_refs = int(bl.get("referring_domains") or 0)
    bl_status = escape_html(str(bl.get("authority_status") or "insufficient_graph"))
    if bl and (bl_refs > 0 or bl_score is not None):
        if bl_score is None:
            if ar:
                lines.append(f"موثوقية Boost&amp;Rank [proxy]: <b>{unv}</b> ({bl_status}، {bl_refs} نطاق محيل)")
            else:
                lines.append(f"Boost&amp;Rank Authority [proxy]: <b>{unv}</b> ({bl_status}, {bl_refs} ref domains)")
        else:
            if ar:
                lines.append(f"موثوقية Boost&amp;Rank [proxy]: <b>{escape_html(bl_score)}/100</b> ({bl_status}، {bl_refs} نطاق محيل)")
            else:
                lines.append(f"Boost&amp;Rank Authority [proxy]: <b>{escape_html(bl_score)}/100</b> ({bl_status}, {bl_refs} ref domains)")
    vis = r.get("visibility_summary") if isinstance(r.get("visibility_summary"), dict) else {}
    vg = vis.get("gsc") if isinstance(vis.get("gsc"), dict) else {}
    vs = vis.get("searxng_proxy") if isinstance(vis.get("searxng_proxy"), dict) else {}
    if int(vg.get("queries_count") or 0) > 0:
        q_cnt = int(vg.get("queries_count") or 0)
        avg_pos = escape_html(vg.get("weighted_position")) if vg.get("weighted_position") is not None else unv
        top10 = int(vg.get("top_10_count") or 0)
        if ar:
            lines.append(f"ظهور GSC [authoritative]: <b>{q_cnt}</b> كلمة · متوسط ترتيب <b>{avg_pos}</b> · {top10} ضمن أول 10")
        else:
            lines.append(f"GSC Visibility [authoritative]: <b>{q_cnt}</b> queries · avg pos <b>{avg_pos}</b> · {top10} top-10 (lag ~2d)")
    if int(vs.get("proxy_snapshots") or 0) > 0:
        vis_pct = escape_html(vs.get("visibility_rate_pct")) if vs.get("visibility_rate_pct") is not None else unv
        found_c = int(vs.get("site_found_count") or 0)
        chk_c = int(vs.get("proxy_snapshots") or 0)
        if ar:
            lines.append(f"ظهور SearXNG [proxy، ليس ترتيب جوجل]: <b>{vis_pct}%</b> ({found_c}/{chk_c} كلمة)")
        else:
            lines.append(f"SearXNG Visibility [proxy, not Google rank]: <b>{vis_pct}%</b> ({found_c}/{chk_c} queries)")
    tel = r.get("telemetry_summary") if isinstance(r.get("telemetry_summary"), dict) else {}
    tr = tel.get("rum") if isinstance(tel.get("rum"), dict) else {}
    if int(tr.get("total_events") or 0) > 0:
        lcp_s = f"{escape_html(tr.get('lcp_p75'))}ms" if tr.get("lcp_p75") is not None else unv
        inp_s = f"{escape_html(tr.get('inp_p75'))}ms" if tr.get("inp_p75") is not None else unv
        cls_s = escape_html(tr.get("cls_p75")) if tr.get("cls_p75") is not None else unv
        n_ev = int(tr.get("total_events") or 0)
        low_note_en = ", low sample" if tr.get("sample_status") == "low_sample" else ""
        low_note_ar = "، عينة محدودة" if tr.get("sample_status") == "low_sample" else ""
        if ar:
            lines.append(f"RUM [authoritative، قياس مباشر]: LCP p75 <b>{lcp_s}</b> · INP p75 <b>{inp_s}</b> · CLS p75 <b>{cls_s}</b> ({n_ev} عينة{low_note_ar})")
        else:
            lines.append(f"RUM [authoritative, first-party]: LCP p75 <b>{lcp_s}</b> · INP p75 <b>{inp_s}</b> · CLS p75 <b>{cls_s}</b> ({n_ev} samples{low_note_en})")
    ta = tel.get("accessibility") if isinstance(tel.get("accessibility"), dict) else {}
    if int(ta.get("ok_audits") or 0) > 0:
        crit_n = int(ta.get("critical_total") or 0)
        ser_n = int(ta.get("serious_total") or 0)
        if ar:
            lines.append(f"إتاحة الوصول [proxy، فحص آلي جزئي]: <b>{crit_n}</b> حرج · <b>{ser_n}</b> مهم")
        else:
            lines.append(f"Accessibility [proxy, partial axe-core]: <b>{crit_n}</b> critical · <b>{ser_n}</b> serious")
    gp = r.get("geo_probe_summary") if isinstance(r.get("geo_probe_summary"), dict) else {}
    if int(gp.get("valid_probes") or 0) > 0:
        gp_n = int(gp.get("valid_probes") or 0)
        gp_m = escape_html(gp.get("mention_rate_pct")) if gp.get("mention_rate_pct") is not None else unv
        gp_c = escape_html(gp.get("citation_rate_pct")) if gp.get("citation_rate_pct") is not None else unv
        if ar:
            lines.append(f"فحص GEO [proxy، بمساعدة LLM]: <b>{gp_m}%</b> ذُكر · <b>{gp_c}%</b> استُشهد به ({gp_n} كلمة)")
        else:
            lines.append(f"GEO Probe [proxy, LLM-assisted]: <b>{gp_m}%</b> mentioned · <b>{gp_c}%</b> cited ({gp_n} queries)")
    al = r.get("alerts_summary") if isinstance(r.get("alerts_summary"), dict) else {}
    if int(al.get("active_total") or 0) > 0:
        al_open = int(al.get("open_count") or 0)
        al_crit = int(al.get("critical_open_count") or 0)
        if ar:
            lines.append(f"التنبيهات النشطة: <b>{al_open}</b> مفتوح ({al_crit} حرج)")
        else:
            lines.append(f"Active Alerts: <b>{al_open}</b> open ({al_crit} critical)")
    return "\n".join(lines)


def _trim_display_text(text: Any, max_len: int = 240) -> str:
    """Trim display prose to max_len on a clean word boundary, appending an ellipsis."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if max_len <= 0 or len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,;:.-")
    if not cut:
        cut = clean[: max_len - 1].rstrip()
    return cut + "…"


def _strip_cro_markdown_line(line: str) -> str:
    clean = str(line or "").strip()
    clean = re.sub(r"^#{1,6}\s*", "", clean).strip()
    clean = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", clean).strip()
    return clean


def _cro_inline_markdown_to_html(text: Any) -> str:
    """Convert balanced **bold** spans to <b> safely; drop stray markers and escape all raw HTML."""
    raw = str(text or "")
    parts: list[str] = []
    last = 0
    for match in re.finditer(r"\*\*(.+?)\*\*", raw):
        parts.append(escape_html(raw[last:match.start()]))
        parts.append(f"<b>{escape_html(match.group(1))}</b>")
        last = match.end()
    parts.append(escape_html(raw[last:]))
    return "".join(parts).replace("**", "").strip()


def _cro_telemetry_mode(payload: dict[str, Any]) -> str:
    candidates: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            candidates.append(value.strip())

    _add(payload.get("telemetry_mode"))
    dom = payload.get("dom_metrics")
    if isinstance(dom, dict):
        for viewport in ("desktop", "mobile"):
            entry = dom.get(viewport)
            if isinstance(entry, dict):
                _add(entry.get("telemetry_mode"))
    for candidate in candidates:
        if candidate.lower() != "unknown":
            return candidate
    return candidates[0] if candidates else ""


def format_cro_report(payload: dict[str, Any] | None, domain: str | None = None) -> str:
    r = payload if isinstance(payload, dict) else {}
    dom = domain or str(r.get("domain") or "site")
    url = str(r.get("url") or r.get("url_canonical") or "")
    lines = [f"<b>CRO / UX Audit — {code_chip(dom)}</b>"]
    if url:
        lines.append(f"URL: {code_chip(url)}")
    status = str(r.get("audit_status") or ("ok" if r.get("overall_score") is not None else "unverified"))
    lines.append(f"Status: <b>{escape_html(status)}</b>")
    score_keys = ("overall_score", "cta_score", "ux_score", "mobile_score", "trust_score")
    shows_all_scores = all(r.get(key) is not None for key in score_keys)
    if r.get("overall_score") is not None:
        lines.append(
            f"Overall: <b>{escape_html(r.get('overall_score'))}/100</b> · "
            f"CTA {escape_html(r.get('cta_score'))} · UX {escape_html(r.get('ux_score'))} · "
            f"Mobile {escape_html(r.get('mobile_score'))} · Trust {escape_html(r.get('trust_score'))}"
        )
    telemetry_mode = _cro_telemetry_mode(r)
    findings = r.get("vision_findings")
    if isinstance(findings, list) and findings:
        lines.append("<b>Measured findings</b>")
        for item in findings[:8]:
            if isinstance(item, dict):
                text = item.get("issue") or item.get("finding") or item.get("message") or json.dumps(item, ensure_ascii=False)
            else:
                text = str(item)
            lines.append(f"• {escape_html(_trim_display_text(text, 240))}")
    plan = str(r.get("action_plan_md") or "").strip()
    mode_rendered = False
    if plan:
        lines.append("<b>Action plan</b>")
        for line in plan.splitlines()[:12]:
            clean = _strip_cro_markdown_line(line)
            if not clean:
                continue
            if shows_all_scores and re.match(r"^scores\s*:\s*overall\b", clean, re.I):
                continue
            if re.match(r"^mode\s*:", clean, re.I):
                mode_rendered = True
                if telemetry_mode and telemetry_mode.lower() not in clean.lower():
                    head, _, tail = clean.partition(":")
                    tail = tail.strip()
                    clean = f"{head.strip()}: {tail} · telemetry: {telemetry_mode}" if tail else f"{head.strip()}: {telemetry_mode}"
            rendered = _cro_inline_markdown_to_html(_trim_display_text(clean, 240))
            if rendered:
                lines.append(f"• {rendered}")
    if not mode_rendered:
        mode_val = str(r.get("vision_mode") or "").strip()
        if mode_val or telemetry_mode:
            parts = [mode_val] if mode_val else []
            if telemetry_mode and telemetry_mode.lower() not in mode_val.lower():
                parts.append(f"telemetry: {telemetry_mode}")
            if parts:
                lines.append(f"Mode: {_cro_inline_markdown_to_html(_trim_display_text(' · '.join(parts), 240))}")
    if r.get("error"):
        lines.append(f"Error: {escape_html(_trim_display_text(r.get('error'), 240))}")
    return "\n".join(lines)


def format_discover_report(payload: dict[str, Any] | None, domain: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    r = payload if isinstance(payload, dict) else {}
    root = str(r.get("root_domain") or domain or "domain")
    lines = [f"<b>Subdomain Discovery — {code_chip(root)}</b>"]
    lines.append(f"Wildcard DNS: <b>{'yes' if r.get('wildcard_dns') else 'no'}</b> · Wildcard cert: <b>{'yes' if r.get('wildcard_cert') else 'no'}</b>")
    subs = r.get("subdomains") or []
    buttons: list[tuple[str, str]] = []
    if not isinstance(subs, list) or not subs:
        lines.append("No live subdomains found.")
        return "\n".join(lines), buttons
    lines.append(f"Found <b>{len(subs)}</b> subdomain(s):")
    for item in subs[:15]:
        if not isinstance(item, dict):
            continue
        sub = str(item.get("domain") or "").strip()
        if not sub:
            continue
        adapter = str(item.get("detected_adapter") or "custom")
        status = item.get("status_code")
        indexable = "indexable" if item.get("indexable") else "not indexable"
        title = str(item.get("title") or "")[:100]
        lines.append(f"• {code_chip(sub)} — status {escape_html(status)} · {escape_html(adapter)} · {escape_html(indexable)}" + (f" — {escape_html(title)}" if title else ""))
        if len(buttons) < 8:
            buttons.append((f"Add {sub}", make_add_sub_callback(sub, adapter, root)))
    return "\n".join(lines), buttons


_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def detect_language(text: str | None) -> str:
    return "ar" if _ARABIC_RE.search(str(text or "")) else "en"


def _neutralize_schema_text(text: str | None) -> str:
    value = str(text or "")
    value = re.sub(
        r"\(?\s*Organization\s*/\s*SoftwareApplication\s*\)?",
        "Organization or another appropriate schema for the site type",
        value,
        flags=re.I,
    )
    value = re.sub(r"\bSoftwareApplication\b", "another appropriate schema", value, flags=re.I)
    return value


def _localize_issue_title(text: str | None, reply_language: str) -> str:
    raw = _neutralize_schema_text(text)
    if reply_language != "ar":
        return raw
    low = raw.lower()
    m = re.search(r"raw html has only\s+(\d+)\s+characters?", low)
    if m:
        return f"HTML الخام للصفحة الرئيسية يحتوي على {m.group(1)} حرفاً فقط من النص. الزوار الذين لا يشغلون JavaScript يرون صفحة شبه فارغة."
    if "javascript shell" in low or "js shell" in low or "raw_html_text_chars" in low:
        m = re.search(r"(\d+)", raw)
        if m:
            return f"الموقع يعتمد على هيكل JavaScript: HTML الخام يحتوي على {m.group(1)} حرفاً فقط من النص."
        return "الموقع يعتمد على هيكل JavaScript: محتوى HTML الخام غير كافٍ للقراءة."
    if "json-ld" in low or "schema" in low:
        return "لا توجد بيانات JSON-LD منظمة على الصفحة الرئيسية (Organization أو مخطط مناسب لنوع الموقع)."
    if "canonical tag" in low:
        return "لا توجد علامة canonical على الصفحة الرئيسية."
    if "sitemap" in low:
        return "لم يتم العثور على sitemap (تم فحص robots.txt و /sitemap.xml)."
    m = re.search(r"\blcp\s+([\d.]+)\s*ms", low)
    if m:
        return f"زمن LCP {m.group(1)} ms يتجاوز الحد الجيد."
    m = re.search(r"\binp\s+([\d.]+)\s*ms", low)
    if m:
        return f"زمن INP {m.group(1)} ms يتجاوز الحد الجيد."
    m = re.search(r"\bcls\s+([\d.]+)", low)
    if m:
        return f"قيمة CLS {m.group(1)} تتجاوز الحد الجيد."
    return raw


def _is_js_shell_finding(finding: dict[str, Any]) -> bool:
    low = f"{finding.get('title', '')} {finding.get('evidence', '')}".lower()
    if finding.get("source") == "js_shell":
        return True
    if "raw_html_text_chars" in low or "javascript shell" in low or "js shell" in low:
        return True
    return "raw html" in low and any(k in low for k in ("only", "almost empty", "characters"))


def _snapshot_problems(context: dict[str, Any]) -> list[dict[str, Any]]:
    summary = context.get("latest_summary") or {}
    breakdown = context.get("aeo_surface_breakdown") or summary.get("aeo_surface_breakdown") or {}
    if not isinstance(breakdown, dict) or not breakdown.get("components"):
        payload = context.get("latest_payload") or {}
        if isinstance(payload, dict) and payload:
            from worker import correlate
            breakdown = correlate.openaeo_surface_breakdown(payload)
    out: list[dict[str, Any]] = []
    items = ((breakdown.get("components") or {}).get("problems") or {}).get("items") or []
    for item in items:
        raw = item.get("item") if isinstance(item, dict) else item
        if isinstance(raw, dict):
            text = str(raw.get("message") or raw.get("title") or raw.get("error") or raw)
        else:
            text = str(raw or "")
        text = _neutralize_schema_text(text.strip())
        if not text:
            continue
        low = text.lower()
        if "homepage" in low and ("returned" in low or "unreachable" in low or "error" in low):
            sev = "P0"
        elif "raw html" in low or "almost empty" in low or "javascript" in low or "js shell" in low:
            sev = "P1"
        elif "json-ld" in low or "schema" in low:
            sev = "P1"
        else:
            sev = "P2"
        out.append({"severity": sev, "title": text, "evidence": "", "cause": "", "source": "aeo"})
    return out


def _plan_findings(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(plan, dict):
        return []
    plan_json = plan.get("plan_json")
    if isinstance(plan_json, str):
        try:
            plan_json = json.loads(plan_json)
        except Exception:
            plan_json = {}
    if not isinstance(plan_json, dict):
        return []
    raw_items: list[Any] = []
    for key in ("findings", "issues", "items"):
        val = plan_json.get(key)
        if isinstance(val, list):
            raw_items.extend(val)
    for sev_key, sev in (("p0", "P0"), ("p1", "P1"), ("p2", "P2")):
        val = plan_json.get(sev_key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    item = dict(item)
                    item.setdefault("severity", sev)
                raw_items.append(item)
    out = []
    for item in raw_items:
        if isinstance(item, str):
            title, sev, evidence, cause = item, "P2", "", ""
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("message") or item.get("issue") or item.get("finding") or "").strip()
            sev_raw = str(item.get("severity") or item.get("priority") or "P2").upper()
            sev = "P0" if "P0" in sev_raw else ("P1" if "P1" in sev_raw else "P2")
            evidence = _neutralize_schema_text(str(item.get("evidence") or "").strip())
            cause = str(item.get("cause") or item.get("likely_cause") or "").strip()
        else:
            continue
        title = _neutralize_schema_text(title)
        if not title:
            continue
        out.append({"severity": sev, "title": title, "evidence": evidence, "cause": cause, "source": "plan"})
    return out


def _extract_cwv_snapshot(context: dict[str, Any]) -> dict[str, Any]:
    rows = [r for r in (context.get("cwv_rows") or []) if isinstance(r, dict)]
    if not rows:
        return {
            "status": "unverified",
            "psi_status": "unverified",
            "source": None,
            "has_split": False,
            "lab": {"perf": None, "lcp_ms": None, "inp_ms": None, "cls": None, "tbt_ms": None, "ttfb_ms": None},
            "crux": {"lcp_ms": None, "inp_ms": None, "cls": None, "inp_status": None},
            "unsplit": {"lcp_ms": None, "inp_ms": None, "cls": None},
        }
    row = rows[0]
    row_status = str(row.get("cwv_status") or "").strip().lower()
    psi_status = str(row.get("cwv_psi_status") or ("ok" if row_status not in ("unverified", "insufficient", "error", "failed", "quota_exceeded") else row_status)).strip().lower()
    source = str(row.get("cwv_source") or "").strip() or None
    lab = {
        "perf": row.get("cwv_lab_perf"),
        "lcp_ms": row.get("cwv_lab_lcp_ms"),
        "inp_ms": row.get("cwv_lab_inp_ms"),
        "cls": row.get("cwv_lab_cls"),
        "tbt_ms": row.get("cwv_lab_tbt_ms"),
        "ttfb_ms": row.get("cwv_lab_ttfb_ms"),
    }
    inp_status = row.get("cwv_crux_inp_status")
    crux_inp = None if str(inp_status or "").strip().lower() == "crux_no_data" else row.get("cwv_crux_inp_ms")
    crux = {
        "lcp_ms": row.get("cwv_crux_lcp_ms"),
        "inp_ms": crux_inp,
        "cls": row.get("cwv_crux_cls"),
        "inp_status": str(inp_status).strip().lower() if inp_status is not None else None,
    }
    has_split = bool(row.get("cwv_has_split")) or any(
        v is not None for v in (*lab.values(), crux["lcp_ms"], crux["inp_ms"], crux["cls"])
    )
    unsplit = {
        "lcp_ms": row.get("cwv_lcp_ms"),
        "inp_ms": row.get("cwv_inp_ms"),
        "cls": row.get("cwv_cls"),
    }
    has_crux = any(v is not None for v in (crux["lcp_ms"], crux["inp_ms"], crux["cls"]))
    if psi_status != "ok":
        # Never emit Lighthouse lab metrics from a failed/quota-exceeded PSI run even if CrUX exists.
        lab = {k: None for k in lab}
    if row_status in ("unverified", "insufficient", "error", "failed", "quota_exceeded") and not has_crux:
        lab = {k: None for k in lab}
        unsplit = {"lcp_ms": None, "inp_ms": None, "cls": None}
        status = "unverified"
    elif has_split:
        status = "ok" if (any(v is not None for v in lab.values()) or has_crux) else "unverified"
    else:
        status = "ok" if any(v is not None for v in unsplit.values()) else "unverified"
    return {
        "status": status,
        "psi_status": psi_status,
        "source": source,
        "has_split": has_split,
        "lab": lab,
        "crux": crux,
        "unsplit": unsplit,
    }


def _fmt_ms_val(value: Any) -> Any:
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return value


def _cwv_findings(context: dict[str, Any], reply_language: str = "en") -> tuple[list[dict[str, Any]], bool]:
    snap = _extract_cwv_snapshot(context)
    if snap["status"] != "ok":
        return [], False
    ar = reply_language == "ar"
    findings: list[dict[str, Any]] = []
    if snap["has_split"]:
        lab = snap["lab"]
        if lab["lcp_ms"] is not None:
            v = float(lab["lcp_ms"])
            sev = "P0" if v > 4000 else ("P1" if v >= 2500 else "")
            if sev:
                val = _fmt_ms_val(v)
                findings.append({
                    "severity": sev,
                    "title": f"LCP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس المختبر (Lighthouse) LCP {val} ms." if ar else f"Lighthouse lab LCP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if lab["cls"] is not None:
            v = float(lab["cls"])
            sev = "P0" if v > 0.25 else ("P1" if v >= 0.1 else "")
            if sev:
                findings.append({
                    "severity": sev,
                    "title": f"CLS {v} exceeds the good threshold.",
                    "evidence": (f"قياس المختبر (Lighthouse) CLS {v}." if ar else f"Lighthouse lab CLS {v}."),
                    "cause": "", "source": "cwv",
                })
        # Note: lab["inp_ms"] is intentionally informational only and never creates a finding.
        crux = snap["crux"]
        if crux["lcp_ms"] is not None:
            v = float(crux["lcp_ms"])
            sev = "P1" if v > 4000 else ("P2" if v >= 2500 else "")
            if sev:
                val = _fmt_ms_val(v)
                findings.append({
                    "severity": sev,
                    "title": f"LCP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس الحقل (CrUX) LCP {val} ms." if ar else f"CrUX field LCP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if crux["inp_ms"] is not None and crux["inp_status"] != "crux_no_data":
            v = float(crux["inp_ms"])
            sev = "P1" if v > 500 else ("P2" if v >= 200 else "")
            if sev:
                val = _fmt_ms_val(v)
                findings.append({
                    "severity": sev,
                    "title": f"INP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس الحقل (CrUX) INP {val} ms." if ar else f"CrUX field INP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if crux["cls"] is not None:
            v = float(crux["cls"])
            sev = "P1" if v > 0.25 else ("P2" if v >= 0.1 else "")
            if sev:
                findings.append({
                    "severity": sev,
                    "title": f"CLS {v} exceeds the good threshold.",
                    "evidence": (f"قياس الحقل (CrUX) CLS {v}." if ar else f"CrUX field CLS {v}."),
                    "cause": "", "source": "cwv",
                })
    else:
        unsplit = snap["unsplit"]
        if unsplit["lcp_ms"] is not None:
            v = float(unsplit["lcp_ms"])
            sev = "P0" if v > 4000 else ("P1" if v >= 2500 else "")
            if sev:
                val = _fmt_ms_val(v)
                findings.append({
                    "severity": sev,
                    "title": f"LCP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس CWV LCP {val} ms." if ar else f"Measured CWV LCP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if unsplit["inp_ms"] is not None:
            v = float(unsplit["inp_ms"])
            sev = "P1" if v > 500 else ("P2" if v >= 200 else "")
            if sev:
                val = _fmt_ms_val(v)
                findings.append({
                    "severity": sev,
                    "title": f"INP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس CWV INP {val} ms." if ar else f"Measured CWV INP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if unsplit["cls"] is not None:
            v = float(unsplit["cls"])
            sev = "P1" if v > 0.25 else ("P2" if v >= 0.1 else "")
            if sev:
                findings.append({
                    "severity": sev,
                    "title": f"CLS {v} exceeds the good threshold.",
                    "evidence": (f"قياس CWV CLS {v}." if ar else f"Measured CWV CLS {v}."),
                    "cause": "", "source": "cwv",
                })
    return findings, True


def _collect_findings(context: dict[str, Any], reply_language: str = "en") -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    raw_findings = _snapshot_problems(context) + _plan_findings(context.get("latest_plan"))
    cwv, cwv_verified = _cwv_findings(context, reply_language)
    raw_findings += cwv
    js_shell_findings = [f for f in raw_findings if _is_js_shell_finding(f)]
    findings = [f for f in raw_findings if not _is_js_shell_finding(f)]
    if js_shell_findings:
        kept = dict(js_shell_findings[0])
        kept["severity"] = "P1"
        findings.append(kept)
    elif context.get("js_shell_suspected"):
        chars = context.get("raw_html_text_chars")
        findings.append({
            "severity": "P1",
            "title": f"JavaScript shell: raw HTML contains only {chars if chars is not None else 'very few'} characters.",
            "evidence": f"raw_html_text_chars={chars}" if chars is not None else "",
            "cause": "", "source": "js_shell",
        })
    order = {"P0": 0, "P1": 1, "P2": 2}
    seen: set[tuple[str, str]] = set()
    clean: list[dict[str, Any]] = []
    for f in findings:
        key = (f["severity"], re.sub(r"\s+", " ", _neutralize_schema_text(f["title"])).strip().lower())
        if key in seen:
            continue
        seen.add(key)
        clean.append(f)
    clean.sort(key=lambda f: (order.get(f["severity"], 9), f["title"].lower()))
    for idx, f in enumerate(clean, 1):
        f["finding_id"] = f"f{idx}"
    telemetry = []
    sp = context.get("search_perf") or {}
    geo = context.get("geo_counts") or {}
    cro = context.get("latest_cro") or {}
    telemetry.append(("GSC", "verified" if any((r or {}).get("rows", 0) for r in sp.values() if isinstance(r, dict) and r.get("source") == "gsc") else "unverified"))
    telemetry.append(("GEO", "verified" if int(geo.get("ok_checks") or geo.get("checks_30d") or 0) > 0 else "unverified"))
    telemetry.append(("CRO", "verified" if cro.get("overall_score") is not None and str(cro.get("audit_status") or "ok") == "ok" else "unverified"))
    telemetry.append(("CWV", "verified" if cwv_verified else "unverified"))
    return clean[:12], telemetry


def _sanitize_action_text(text: str, pricing_available: bool, reply_language: str = "en") -> str:
    value = strip_invisible(text or "")
    value = re.sub(r"<[^>]+>", "", value)
    value = _PLAN_LEAK_RE.sub("", value)
    value = re.sub(r"(?<![A-Za-z0-9])P[012](?![A-Za-z0-9])", "", value)
    value = re.sub(r"[🔴🟠🟡🔵*_`#]", "", value)
    value = re.sub(r"https?://\S+|www\.\S+", "", value, flags=re.I)
    value = _PRICE_RE.sub("", value)
    value = re.sub(r"[$€£¥₹]|\b(?:USD|EUR|GBP|EGP|SAR|AED|QAR|KWD|BHD|OMR|JOD|ILS|TRY|CAD|AUD)\b|جنيه|ج\.م|ريال|درهم|دينار|دولار|يورو|ليرة|شيكل", "", value)
    value = re.sub(r"\s+", " ", value).strip(" -–—:؛،.")
    if value:
        return value[:280]
    return "راجع وأصلح المشكلة المقاسة." if reply_language == "ar" else "Review and fix the measured issue."


def _deterministic_plan(findings: list[dict[str, Any]], pricing_available: bool, reply_language: str = "en") -> ActionPlanDraft:
    ar = reply_language == "ar"
    bullets: list[ActionBullet] = []
    if not findings:
        action = "حافظ على فحوصات SEO التقنية الحالية وأعد التشغيل بعد التغييرات." if ar else "Maintain current technical SEO checks and re-run after changes."
        bullets.append(ActionBullet(finding_id="general", action=action, pricing_available=pricing_available))
    else:
        for f in findings[:8]:
            title = _localize_issue_title(f["title"], reply_language)
            prefix = "عالج المشكلة المقاسة: " if ar else "Resolve the measured issue: "
            action = _sanitize_action_text(f"{prefix}{title}", pricing_available, reply_language)
            try:
                bullets.append(ActionBullet(finding_id=f["finding_id"], action=action, pricing_available=pricing_available))
            except ValidationError:
                fallback = "راجع وأصلح المشكلة المقاسة." if ar else "Review and fix the measured issue."
                bullets.append(ActionBullet(finding_id=f["finding_id"], action=fallback, pricing_available=pricing_available))
    intro = "تم إنشاء خطة العمل من بيانات الموقع المقاسة." if ar else "Action plan generated from measured site data."
    return ActionPlanDraft(intro=intro, bullets=bullets, pricing_available=pricing_available)


# DEPRECATED (Batch 11.1): kept temporarily for legacy test_10_poisoned_llm_fallback;
# do not add new production callers; remove in post-11.1 cleanup.
def _llm_plan(site: dict[str, Any], findings: list[dict[str, Any]], pricing_available: bool, reply_language: str = "en") -> ActionPlanDraft | None:
    if not findings:
        return None
    try:
        from worker import llm_orchestrator
        language_name = "Arabic" if reply_language == "ar" else "English"
        lines = [f"{f['finding_id']}: [{f['severity']}] {_localize_issue_title(f['title'], reply_language)}" for f in findings[:8]]
        messages = [
            {"role": "system", "content": (
                "Return strict JSON only: {\"intro\": string|null, \"bullets\": [{\"finding_id\": string, \"action\": string}]}. "
                f"Reply language: {reply_language}. Write the intro and every action ONLY in {language_name}. "
                "Use only the provided finding_id values. Do not include evidence labels, cause labels, severity markers, "
                "prices, HTML, markdown or URLs."
            )},
            {"role": "user", "content": "Findings:\n" + "\n".join(lines)},
        ]
        result = llm_orchestrator.complete(
            task="tier2_fast",
            workflow="wf09_bot",
            site_id=str(site.get("site_id") or "") or None,
            messages=messages,
            temperature=0.2,
            max_tokens=700,
            json_mode=True,
        )
        content = result.get("content") if isinstance(result, dict) else ""
        if isinstance(content, str):
            text = content.strip()
            if text.startswith("```"):
                text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S | re.I)
            parsed = json.loads(text)
        else:
            parsed = content
        if not isinstance(parsed, dict):
            return None
        parsed["pricing_available"] = bool(pricing_available)
        draft = ActionPlanDraft.model_validate(parsed)
        valid_ids = {f["finding_id"] for f in findings}
        if any(b.finding_id not in valid_ids for b in draft.bullets):
            return None
        if not draft.bullets:
            return None
        texts = [draft.intro or ""] + [b.action for b in draft.bullets]
        if reply_language == "ar":
            if not any(_ARABIC_RE.search(t or "") for t in texts):
                return None
        elif any(_ARABIC_RE.search(t or "") for t in texts):
            return None
        return draft
    except Exception:
        return None


def _render_prices(ctx: dict[str, Any], site: dict[str, Any], reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    pricing_items = ctx.get("pricing_items") or []
    js_shell = bool(ctx.get("js_shell_suspected"))
    adapter = str(site.get("platform_adapter") or "custom")
    has_creds = bool(site.get("has_site_credentials"))
    lines = [f"<b>{'الأسعار' if ar else 'Prices'}</b>"]
    if pricing_items:
        for item in pricing_items[:6]:
            prices = item.get("prices") or []
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            label = _esc_text(title, 100) if title else ("صفحة الأسعار" if ar else "Pricing page")
            lines.append(f"• {label}: <b>{escape_html(' · '.join(str(p) for p in prices[:8]))}</b>")
            if url:
                lines.append(f"{'الرابط:' if ar else 'Link:'} {escape_html(url)}")
            snip = str(item.get("snippet") or "").strip()
            if snip:
                lines.append(f"{'السياق' if ar else 'Context'}: {_esc_text(snip, 140)}")
    elif js_shell:
        if ar:
            lines.append(
                "الأسعار غير مقروءة في HTML الخام (يُرجّح أن الموقع تطبيق JavaScript) — "
                "غير متحقق منها، وعدم ظهورها لا يعني أن الموقع بلا أسعار."
            )
        else:
            lines.append(
                "Prices are not readable in raw HTML (JavaScript shell suspected) — not verified; "
                "this does not mean the site has no prices."
            )
    elif adapter == "custom" and not has_creds:
        if ar:
            lines.append(
                "الأسعار غير مقروءة في HTML الخام (مهايئ مخصص بدون بيانات اعتماد محفوظة) — "
                "غير متحقق منها، وعدم ظهورها لا يعني أن الموقع بلا أسعار."
            )
        else:
            lines.append(
                "Prices are not readable in raw HTML (custom adapter without stored credentials) — not verified; "
                "this does not mean the site has no prices."
            )
    else:
        lines.append("الأسعار غير متاحة في البيانات المجمّعة حالياً." if ar else "Pricing is not available in crawled data.")
    rendered_pricing = ctx.get("rendered_pricing_items") or []
    if not pricing_items and rendered_pricing:
        first_r = rendered_pricing[0] if isinstance(rendered_pricing[0], dict) else {}
        snippet = str(first_r.get("price_snippet") or " · ".join(str(p) for p in (first_r.get("prices") or [])[:8])).strip()
        if snippet:
            if ar:
                lines.append(
                    f"المحتوى بعد JavaScript [proxy] (HTML الخام ما زال غير مقروء لمحركات الذكاء الاصطناعي بدون JS): "
                    f"{_esc_text(snippet, 200)}"
                )
            else:
                lines.append(
                    f"Rendered DOM [proxy] (raw HTML still unreadable to non-JS AI crawlers): "
                    f"{_esc_text(snippet, 200)}"
                )
    return lines


def _render_issues(findings: list[dict[str, Any]], reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    lines = [f"<b>{'المشاكل المقاسة (P0/P1/P2)' if ar else 'Measured Issues (P0/P1/P2)'}</b>"]
    if findings:
        for f in findings:
            title = _localize_issue_title(f["title"], reply_language)
            line = f"• <b>{f['severity']}</b> — {escape_html(title)}"
            if f.get("evidence"):
                label = "الدليل:" if ar else "Evidence:"
                line += f"\n  <i>{label} {escape_html(f['evidence'])}</i>"
            if f.get("cause"):
                label = "السبب المحتمل:" if ar else "Likely cause:"
                line += f"\n  <i>{label} {escape_html(f['cause'])}</i>"
            lines.append(line)
    else:
        lines.append("لا توجد مشاكل P0/P1/P2 مقاسة في البيانات الحالية." if ar else "No measured P0/P1/P2 issues in the current data.")
    return lines


def _render_cwv(ctx: dict[str, Any], reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    lines = [f"<b>{'مؤشرات الويب الأساسية (CWV)' if ar else 'Core Web Vitals (CWV)'}</b>"]
    snap = _extract_cwv_snapshot(ctx)
    if snap["status"] != "ok":
        lines.append("CWV غير متحقق: لا توجد قياسات متاحة." if ar else "CWV unverified: no measurements available.")
        return lines
    if not snap["has_split"]:
        unsplit = snap["unsplit"]
        parts = []
        if unsplit["lcp_ms"] is not None:
            parts.append(f"LCP {escape_html(unsplit['lcp_ms'])} ms")
        if unsplit["inp_ms"] is not None:
            parts.append(f"INP {escape_html(unsplit['inp_ms'])} ms")
        if unsplit["cls"] is not None:
            parts.append(f"CLS {escape_html(unsplit['cls'])}")
        lines.append(("قياس CWV: " if ar else "Measured CWV: ") + " · ".join(parts))
        return lines
    lab = snap["lab"]
    crux = snap["crux"]
    lab_parts = []
    if lab["perf"] is not None:
        lab_parts.append((f"الأداء {escape_html(lab['perf'])}" if ar else f"Perf {escape_html(lab['perf'])}"))
    if lab["lcp_ms"] is not None:
        lab_parts.append(f"LCP {escape_html(lab['lcp_ms'])} ms")
    if lab["inp_ms"] is not None:
        lab_parts.append(f"INP {escape_html(lab['inp_ms'])} ms")
    if lab["cls"] is not None:
        lab_parts.append(f"CLS {escape_html(lab['cls'])}")
    if lab["tbt_ms"] is not None:
        lab_parts.append(f"TBT {escape_html(lab['tbt_ms'])} ms")
    if lab["ttfb_ms"] is not None:
        lab_parts.append(f"TTFB {escape_html(lab['ttfb_ms'])} ms")
    crux_parts = []
    if crux["lcp_ms"] is not None:
        crux_parts.append(f"LCP {escape_html(crux['lcp_ms'])} ms")
    if crux["inp_ms"] is not None:
        crux_parts.append(f"INP {escape_html(crux['inp_ms'])} ms")
    if crux["cls"] is not None:
        crux_parts.append(f"CLS {escape_html(crux['cls'])}")
    lab_label = "المختبر (Lighthouse)" if ar else "Lab (Lighthouse)"
    field_label = "الحقل (CrUX)" if ar else "Field (CrUX)"
    lines.append(f"• {lab_label}: " + (" · ".join(lab_parts) if lab_parts else ("لا توجد بيانات مختبرية" if ar else "no lab data")))
    lines.append(f"• {field_label}: " + (" · ".join(crux_parts) if crux_parts else ("لا توجد بيانات CrUX حقلية" if ar else "no CrUX field data")))
    return lines


def _render_telemetry(
    telemetry: list[tuple[str, str]],
    reply_language: str,
    provenance: dict[str, Any] | None = None,
) -> list[str]:
    ar = reply_language == "ar"
    lines = [f"<b>{'القياس غير المتحقق' if ar else 'Unverified Telemetry'}</b>"]
    for label, state in telemetry:
        state_text = ("متحقق" if state == "verified" else "غير متحقق") if ar else state
        lines.append(f"• {label}: <b>{state_text}</b>")
    if isinstance(provenance, dict):
        latest = provenance.get("latest_fetches") if isinstance(provenance.get("latest_fetches"), dict) else {}
        if latest:
            tags = [
                f"{escape_html(k)}={escape_html(str(v.get('reliability_label') or 'unverified'))}"
                for k, v in list(latest.items())[:8]
                if isinstance(v, dict)
            ]
            if tags:
                lines.append(f"{'موثوقية المصادر' if ar else 'Source reliability'}: " + " · ".join(tags))
        open_gaps = provenance.get("open_gaps") if isinstance(provenance.get("open_gaps"), list) else []
        for g in open_gaps[:6]:
            if not isinstance(g, dict):
                continue
            src = escape_html(str(g.get("source_key") or ""))
            code = escape_html(str(g.get("gap_code") or ""))
            lines.append(f"• [{src}] {code}")
    return lines


def _render_plan(site: dict[str, Any], findings: list[dict[str, Any]], pricing_available: bool, allow_llm: bool, reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    lines = [f"<b>{'خطة العمل' if ar else 'Action Plan'}</b>"]
    draft = _llm_plan(site, findings, pricing_available, reply_language=reply_language) if allow_llm else None
    if draft is None:
        draft = _deterministic_plan(findings, pricing_available, reply_language=reply_language)
    if draft.intro:
        lines.append(escape_html(draft.intro))
    for bullet in draft.bullets:
        lines.append(f"• {escape_html(bullet.action)}")
    return lines


def _render_js_shell_line(ctx: dict[str, Any], reply_language: str) -> str:
    ar = reply_language == "ar"
    reasons = ctx.get("js_shell_reasons") or []
    reason_text = "; ".join(str(x) for x in reasons[:3]) if isinstance(reasons, list) else str(reasons)
    raw_chars = ctx.get("raw_html_text_chars")
    if ar:
        return (
            f"يُشتبه أن الصفحة تعتمد على JavaScript: <b>نعم</b> — عدد أحرف HTML الخام={escape_html(raw_chars)}"
            + (f" ({escape_html(reason_text)})" if reason_text else "")
        )
    return (
        f"JS shell suspected: <b>true</b> — raw HTML text chars={escape_html(raw_chars)}"
        + (f" ({escape_html(reason_text)})" if reason_text else "")
    )


# DEPRECATED (Batch 11.1): kept temporarily for legacy test_10_poisoned_llm_fallback;
# do not add new production callers; remove in post-11.1 cleanup.
def compose_qa_reply(
    site: dict[str, Any],
    question: str = "",
    context: dict[str, Any] | None = None,
    *,
    allow_llm: bool = True,
    reply_language: str | None = None,
    topics: list[str] | None = None,
    last_site_notice_domain: str | None = None,
) -> str:
    site = site or {}
    site_id = str(site.get("site_id") or "")
    ctx = context if isinstance(context, dict) and context else (repo.get_site_context(site_id) if site_id else {})
    if ctx.get("site"):
        merged = dict(site)
        merged.update(ctx.get("site") or {})
        site = merged
    dom = str(site.get("domain") or "site")
    lang = reply_language if reply_language in ("ar", "en") else detect_language(question)
    ar = lang == "ar"
    requested = [str(t) for t in (topics or ["full"]) if str(t) in ("prices", "issues", "plan", "telemetry", "cwv", "full")]
    if not requested:
        requested = ["full"]
    full = "full" in requested
    want_prices = full or "prices" in requested
    want_issues = full or "issues" in requested or "plan" in requested
    want_cwv = full or "cwv" in requested
    want_telemetry = full or "telemetry" in requested
    want_plan = full or "plan" in requested

    pricing_items = ctx.get("pricing_items") or []
    pricing_available = bool(pricing_items)
    js_shell = bool(ctx.get("js_shell_suspected"))
    findings, telemetry = _collect_findings(ctx, reply_language=lang)

    lines: list[str] = []
    if last_site_notice_domain:
        chip = code_chip(last_site_notice_domain)
        if ar:
            lines.append(f"ℹ️ تم استخدام آخر موقع نشط: {chip} — اذكر موقعاً آخر أو استخدم <code>/sites</code> للتبديل.")
        else:
            lines.append(f"ℹ️ Using the last active site: {chip} — mention another site or use <code>/sites</code> to switch.")
        lines.append("")
    title = "استعلام الموقع" if ar else "Site Brain Q&amp;A"
    lines.append(f"<b>{title} — {code_chip(dom)}</b>")
    if full and js_shell:
        lines.append(_render_js_shell_line(ctx, lang))
    if want_prices:
        lines.append("")
        lines.extend(_render_prices(ctx, site, lang))
    if want_issues:
        lines.append("")
        lines.extend(_render_issues(findings, lang))
    if want_cwv:
        lines.append("")
        lines.extend(_render_cwv(ctx, lang))
    if want_telemetry:
        lines.append("")
        lines.extend(_render_telemetry(telemetry, lang, provenance=ctx.get("provenance")))
    if want_plan:
        lines.append("")
        lines.extend(_render_plan(site, findings, pricing_available, allow_llm, lang))
    return "\n".join(lines)


_FACT_SECTION_ORDER = ("prices", "issues", "cwv", "telemetry", "health")
_FACT_SECTION_ALL = ("prices", "issues", "cwv", "telemetry", "health", "cro")


def _normalize_fact_sections(sections) -> list[str]:
    if isinstance(sections, str):
        sections = [sections]
    raw = [str(x or "").strip().lower() for x in (sections or [])]
    if "full" in raw or not raw:
        return list(_FACT_SECTION_ORDER)
    return [name for name in _FACT_SECTION_ALL if name in raw]


def _cro_card_facts(cro: Any) -> dict[str, Any]:
    data = cro if isinstance(cro, dict) else {}
    dom = data.get("dom_metrics") if isinstance(data.get("dom_metrics"), dict) else {}
    desktop = dom.get("desktop") if isinstance(dom.get("desktop"), dict) else {}
    mobile = dom.get("mobile") if isinstance(dom.get("mobile"), dict) else {}

    def _first(key: str) -> Any:
        value = desktop.get(key)
        if value is None or value == "":
            value = mobile.get(key)
        return value

    created_at = data.get("created_at")
    if hasattr(created_at, "astimezone"):
        try:
            from datetime import timezone
            ts = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            ts = str(created_at)
    else:
        ts = str(created_at or "")
    findings: list[dict[str, str]] = []
    vf = data.get("vision_findings")
    if isinstance(vf, dict):
        for sev, key in (("P0", "p0_critical"), ("P1", "p1_high"), ("P2", "p2_medium")):
            for item in (vf.get(key) or [])[:3]:
                if isinstance(item, dict):
                    title = str(item.get("title") or item.get("issue") or item.get("finding") or "").strip()
                    fix = str(item.get("fix") or "").strip()
                else:
                    title, fix = str(item).strip(), ""
                if title:
                    findings.append({"severity": sev, "title": title[:140], "fix": fix[:200]})
    elif isinstance(vf, list):
        for item in vf[:3]:
            if isinstance(item, dict):
                title = str(item.get("title") or item.get("issue") or item.get("finding") or "").strip()
                if title:
                    findings.append({"severity": str(item.get("severity") or "P2")[:4], "title": title[:140], "fix": ""})
    return {
        "created_at": ts,
        "overall_score": data.get("overall_score"),
        "cta_score": data.get("cta_score"),
        "ux_score": data.get("ux_score"),
        "mobile_score": data.get("mobile_score"),
        "trust_score": data.get("trust_score"),
        "telemetry_mode": str(_first("telemetry_mode") or "unknown"),
        "h1_text": str(_first("h1_text") or ""),
        "images_missing_alt": _first("images_missing_alt"),
        "findings": findings[:3],
    }


def _render_cro(context: dict[str, Any], reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    cro = context.get("cro_audit") if isinstance(context.get("cro_audit"), dict) else None
    header = "تدقيق CRO / UX" if ar else "CRO / UX Audit"
    if not cro:
        return [
            f"<b>{header}</b>",
            "مش مقاس — لا يوجد تقرير CRO / UX محفوظ لهذا الموقع."
            if ar
            else "CRO / UX Audit: not measured — no stored CRO/UX audit for this site.",
        ]
    facts = _cro_card_facts(cro)
    lines = [f"<b>{header}</b>", f"Measured at: {escape_html(facts['created_at'])}" if not ar else f"وقت القياس: {escape_html(facts['created_at'])}"]
    lines.append(
        f"Overall: <b>{escape_html(facts['overall_score'])}/100</b> · CTA {escape_html(facts['cta_score'])} · "
        f"UX {escape_html(facts['ux_score'])} · Mobile {escape_html(facts['mobile_score'])} · "
        f"Trust {escape_html(facts['trust_score'])}"
    )
    lines.append(
        f"Telemetry: {escape_html(facts['telemetry_mode'])} · H1: {_esc_text(facts['h1_text'] or 'missing')} · "
        f"Images missing alt: {escape_html(facts['images_missing_alt'])}"
    )
    if facts["findings"]:
        for item in facts["findings"][:3]:
            line = f"• {escape_html(item['severity'])} — {_esc_text(item['title'])}"
            if item.get("fix"):
                line += f": {_esc_text(item['fix'])}"
            lines.append(line)
    return lines


def render_site_fact_card(
    ctx: dict[str, Any],
    sections: list[str] | tuple[str, ...] | str,
    lang: str = "en",
    health_data: dict[str, Any] | None = None,
) -> str:
    """Render a locked deterministic site fact card from measured context only (no LLM facts)."""
    context = ctx if isinstance(ctx, dict) else {}
    site = context.get("site") if isinstance(context.get("site"), dict) else {}
    if not site and context.get("domain"):
        site = context
    reply_language = lang if lang in ("ar", "en") else "en"
    ar = reply_language == "ar"
    dom = str(site.get("domain") or context.get("domain") or "site")
    requested = _normalize_fact_sections(sections)
    findings, telemetry = _collect_findings(context, reply_language=reply_language)
    title = "استعلام الموقع" if ar else "Site Brain Q&amp;A"
    lines: list[str] = [f"<b>{title} — {code_chip(dom)}</b>"]
    if "prices" in requested:
        lines.append("")
        lines.extend(_render_prices(context, site, reply_language))
    if "issues" in requested:
        lines.append("")
        lines.extend(_render_issues(findings, reply_language))
    if "cwv" in requested:
        lines.append("")
        lines.extend(_render_cwv(context, reply_language))
    if "telemetry" in requested:
        lines.append("")
        lines.extend(_render_telemetry(telemetry, reply_language, provenance=context.get("provenance")))
    if "cro" in requested:
        lines.append("")
        lines.extend(_render_cro(context, reply_language))
    if "health" in requested:
        lines.append("")
        if isinstance(health_data, dict) and health_data:
            merged_h = dict(health_data)
            if not merged_h.get("backlink_summary") and isinstance(context.get("backlink_summary"), dict):
                merged_h["backlink_summary"] = context["backlink_summary"]
            if not merged_h.get("visibility_summary") and isinstance(context.get("visibility_summary"), dict):
                merged_h["visibility_summary"] = context["visibility_summary"]
            if not merged_h.get("telemetry_summary") and isinstance(context.get("telemetry_summary"), dict):
                merged_h["telemetry_summary"] = context["telemetry_summary"]
            if not merged_h.get("geo_probe_summary") and isinstance(context.get("geo_probe_summary"), dict):
                merged_h["geo_probe_summary"] = context["geo_probe_summary"]
            if not merged_h.get("alerts_summary") and isinstance(context.get("alerts_summary"), dict):
                merged_h["alerts_summary"] = context["alerts_summary"]
            lines.append(format_health_report(merged_h, lang=reply_language, include_header=False))
        else:
            fallback_h: dict[str, Any] = {"domain": dom, "health": {}}
            if isinstance(context.get("backlink_summary"), dict) and context["backlink_summary"]:
                fallback_h["backlink_summary"] = context["backlink_summary"]
            if isinstance(context.get("visibility_summary"), dict) and context["visibility_summary"]:
                fallback_h["visibility_summary"] = context["visibility_summary"]
            if isinstance(context.get("telemetry_summary"), dict) and context["telemetry_summary"]:
                fallback_h["telemetry_summary"] = context["telemetry_summary"]
            if isinstance(context.get("geo_probe_summary"), dict) and context["geo_probe_summary"]:
                fallback_h["geo_probe_summary"] = context["geo_probe_summary"]
            if isinstance(context.get("alerts_summary"), dict) and context["alerts_summary"]:
                fallback_h["alerts_summary"] = context["alerts_summary"]
            lines.append(format_health_report(fallback_h, lang=reply_language, include_header=False))
    return "\n".join(lines)


def site_fact_summary(
    ctx: dict[str, Any],
    sections: list[str] | tuple[str, ...] | str,
    lang: str = "en",
    health_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compact structured summary of the measured context returned alongside a fact card."""
    context = ctx if isinstance(ctx, dict) else {}
    reply_language = lang if lang in ("ar", "en") else "en"
    requested = _normalize_fact_sections(sections)
    findings, telemetry = _collect_findings(context, reply_language=reply_language)
    snap = _extract_cwv_snapshot(context)
    summary: dict[str, Any] = {
        "sections": requested,
        "js_shell_suspected": bool(context.get("js_shell_suspected")),
        "prices_found": bool(context.get("pricing_items")),
        "findings_count": len(findings),
        "cwv": snap,
        "cwv_lab": {
            "lcp_ms": snap["lab"]["lcp_ms"],
            "inp_ms": snap["lab"]["inp_ms"],
            "cls": snap["lab"]["cls"],
            "perf": snap["lab"]["perf"],
        },
        "cwv_crux": {
            "lcp_ms": snap["crux"]["lcp_ms"],
            "inp_ms": snap["crux"]["inp_ms"],
            "cls": snap["crux"]["cls"],
        },
        "telemetry_status": {str(label): str(state) for label, state in telemetry},
    }
    prov = context.get("provenance") if isinstance(context.get("provenance"), dict) else {}
    open_gaps = prov.get("open_gaps") if isinstance(prov.get("open_gaps"), list) else []
    latest_fetches = prov.get("latest_fetches") if isinstance(prov.get("latest_fetches"), dict) else {}
    summary["provenance"] = {
        "open_gaps_count": len(open_gaps),
        "sources": {
            str(k): str(v.get("reliability_label") or "unverified")
            for k, v in latest_fetches.items()
            if isinstance(v, dict)
        },
        "rendered_prices_found": bool(context.get("rendered_pricing_items")),
    }
    bl_sum = context.get("backlink_summary") if isinstance(context.get("backlink_summary"), dict) else {}
    if bl_sum:
        summary["backlinks"] = dict(bl_sum)
    vis_sum = context.get("visibility_summary") if isinstance(context.get("visibility_summary"), dict) else {}
    if vis_sum:
        summary["visibility"] = dict(vis_sum)
    tel_sum = context.get("telemetry_summary") if isinstance(context.get("telemetry_summary"), dict) else {}
    if tel_sum:
        summary["telemetry"] = dict(tel_sum)
    gp_sum = context.get("geo_probe_summary") if isinstance(context.get("geo_probe_summary"), dict) else {}
    if gp_sum:
        summary["geo_probes"] = dict(gp_sum)
    al_sum = context.get("alerts_summary") if isinstance(context.get("alerts_summary"), dict) else {}
    if al_sum:
        summary["alerts"] = dict(al_sum)
    if "prices" in requested:
        summary["prices"] = [
            {
                "title": str(it.get("title") or "")[:80],
                "prices": [str(p) for p in (it.get("prices") or [])[:8]],
            }
            for it in (context.get("pricing_items") or [])[:6]
            if isinstance(it, dict)
        ]
        if not summary["prices_found"]:
            summary["prices_note"] = (
                "No pricing page matched URL/slug/title/meta terms in indexed raw HTML; "
                "prices may still exist in JS, images, or unmatched pages."
            )
    if "issues" in requested:
        summary["findings"] = [
            {"severity": str(f.get("severity") or "P2"), "title": str(f.get("title") or "")[:140]}
            for f in findings[:8]
            if isinstance(f, dict)
        ]
    if "health" in requested and isinstance(health_data, dict):
        h = health_data.get("health") if isinstance(health_data.get("health"), dict) else {}
        summary["health"] = {
            "unified_score": h.get("unified_score"),
            "unified_grade": h.get("unified_grade"),
            "coverage_pct": h.get("coverage_pct"),
            "blockers": [str(b)[:160] for b in (h.get("blockers") or [])[:6]],
        }
    if "cro" in requested:
        cro = context.get("cro_audit") if isinstance(context.get("cro_audit"), dict) else None
        if cro:
            facts = _cro_card_facts(cro)
            summary["cro"] = {"available": True, **facts}
        else:
            summary["cro"] = {"available": False, "status": "not_measured"}
    return summary


__all__ = [
    "compose_qa_reply",
    "detect_language",
    "format_audit_report",
    "format_cro_report",
    "format_discover_report",
    "format_health_report",
    "make_add_sub_callback",
    "make_cro_opt_callback",
    "render_chunks",
    "render_site_fact_card",
    "site_fact_summary",
    "truncate_utf8",
]
