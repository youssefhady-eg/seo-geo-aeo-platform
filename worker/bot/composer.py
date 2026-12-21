"""Deterministic Telegram HTML composers with Pydantic-validated LLM narrative only."""
from __future__ import annotations

import json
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


def render_chunks(html_text: str | None, max_len: int = 3900) -> list[str]:
    normalized = normalize_url_lines(strip_invisible(html_text or ""))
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
            f"formula <code>{escape_html(breakdown.get('formula_version') or 'openaeo_surface_v1')}</code>"
        )
        lines.append(f"Total deduction: <b>{escape_html(total)}</b>")
        comps = breakdown.get("components") or {}
        for key, label in (("problems", "Problems"), ("unverified_probes", "Unverified probes"), ("could_not_fetch", "Could not fetch")):
            comp = comps.get(key) or {}
            lines.append(
                f"• {label}: {int(comp.get('count') or 0)} × {int(comp.get('per_item') or 0)} "
                f"= {escape_html(comp.get('deduction', 0))} (cap {int(comp.get('cap') or 0)})"
            )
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
    )
    lines.append(
        f"llms-full.txt: present={bool(llms_full.get('present'))}, status={escape_html(llms_full.get('status'))}, "
        f"unverified={bool(llms_full.get('unverified'))}, penalty_applied={int(llms_full.get('penalty_applied') or 0)}"
    )
    js_shell = bool(r.get("js_shell_suspected"))
    if js_shell:
        reasons = r.get("js_shell_reasons") or []
        reason_text = "; ".join(str(x) for x in reasons[:4]) if isinstance(reasons, list) else str(reasons)
        lines.append(f"JS shell suspected: <b>true</b> — {escape_html(reason_text or 'raw HTML is a JavaScript shell')}")
        lines.append("Raw HTML does not expose rendered content; treat content/pricing as unverified, not absent.")
    return "\n".join(lines)


def format_health_report(result: dict[str, Any] | None) -> str:
    r = result if isinstance(result, dict) else {}
    dom = str(r.get("domain") or r.get("canonical_host") or "site")
    health = r.get("health") if isinstance(r.get("health"), dict) else {}
    lines = [f"<b>Site Health — {code_chip(dom)}</b>"]
    score = health.get("unified_score")
    grade = health.get("unified_grade") or _grade(score)
    if score is None:
        lines.append("Unified health: <b>unverified</b>")
    else:
        lines.append(f"Unified health: <b>{escape_html(score)}/100 (Grade {escape_html(grade)})</b> · coverage {escape_html(health.get('coverage_pct'))}%")
    subs = health.get("subscores") or {}
    if isinstance(subs, dict) and subs:
        lines.append(
            "Subscores: " + " · ".join(
                f"{escape_html(k)}={escape_html('unverified' if v is None else v)}" for k, v in subs.items()
            )
        )
    blockers = health.get("blockers") or []
    if blockers:
        lines.append("<b>Measured blockers</b>")
        for b in blockers[:10]:
            lines.append(f"• {escape_html(str(b)[:240])}")
    geo = r.get("geo_readiness") or {}
    if isinstance(geo, dict) and geo.get("blockers"):
        lines.append("GEO blockers: " + ", ".join(escape_html(str(x)) for x in geo.get("blockers", [])[:8]))
    sr = r.get("search_readiness") or {}
    if isinstance(sr, dict):
        lines.append(
            f"Search readiness: GSC={'ready' if sr.get('gsc_ready') else 'unverified'} · "
            f"GA4={'ready' if sr.get('ga4_ready') else 'unverified'} · "
            f"Bing={'ready' if sr.get('bing_ready') else 'unverified'}"
        )
    if r.get("latest_sync_at"):
        lines.append(f"Last Site Brain sync: <code>{escape_html(str(r.get('latest_sync_at'))[:19])}</code>")
    return "\n".join(lines)


def format_cro_report(payload: dict[str, Any] | None, domain: str | None = None) -> str:
    r = payload if isinstance(payload, dict) else {}
    dom = domain or str(r.get("domain") or "site")
    url = str(r.get("url") or r.get("url_canonical") or "")
    lines = [f"<b>CRO / UX Audit — {code_chip(dom)}</b>"]
    if url:
        lines.append(f"URL: {code_chip(url)}")
    status = str(r.get("audit_status") or ("ok" if r.get("overall_score") is not None else "unverified"))
    lines.append(f"Status: <b>{escape_html(status)}</b>")
    if r.get("overall_score") is not None:
        lines.append(
            f"Overall: <b>{escape_html(r.get('overall_score'))}/100</b> · "
            f"CTA {escape_html(r.get('cta_score'))} · UX {escape_html(r.get('ux_score'))} · "
            f"Mobile {escape_html(r.get('mobile_score'))} · Trust {escape_html(r.get('trust_score'))}"
        )
    findings = r.get("vision_findings")
    if isinstance(findings, list) and findings:
        lines.append("<b>Measured findings</b>")
        for item in findings[:8]:
            if isinstance(item, dict):
                text = item.get("issue") or item.get("finding") or item.get("message") or json.dumps(item, ensure_ascii=False)
            else:
                text = str(item)
            lines.append(f"• {escape_html(str(text)[:240])}")
    plan = str(r.get("action_plan_md") or "").strip()
    if plan:
        lines.append("<b>Action plan</b>")
        for line in plan.splitlines()[:12]:
            clean = line.strip().lstrip("-*•# ").strip()
            if clean:
                lines.append(f"• {escape_html(clean[:240])}")
    if r.get("error"):
        lines.append(f"Error: {escape_html(str(r.get('error'))[:240])}")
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


def _cwv_findings(context: dict[str, Any], reply_language: str = "en") -> tuple[list[dict[str, Any]], str]:
    rows = context.get("cwv_rows") or []
    findings: list[dict[str, Any]] = []
    verified = False
    ar = reply_language == "ar"
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("cwv_status") or "").lower()
        lcp, inp, cls = row.get("cwv_lcp_ms"), row.get("cwv_inp_ms"), row.get("cwv_cls")
        if status in ("unverified", "insufficient", "error", "failed") or (lcp is None and inp is None and cls is None):
            continue
        verified = True
        if lcp is not None:
            v = float(lcp)
            sev = "P0" if v > 4000 else ("P1" if v >= 2500 else "")
            if sev:
                val = int(v) if v.is_integer() else v
                findings.append({
                    "severity": sev,
                    "title": f"LCP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس المختبر (Lighthouse) LCP {val} ms." if ar else f"Lighthouse lab LCP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if inp is not None:
            v = float(inp)
            sev = "P0" if v > 500 else ("P1" if v >= 200 else "")
            if sev:
                val = int(v) if v.is_integer() else v
                findings.append({
                    "severity": sev,
                    "title": f"INP {val} ms exceeds the good threshold.",
                    "evidence": (f"قياس الحقل (CrUX) INP {val} ms." if ar else f"CrUX field INP {val} ms."),
                    "cause": "", "source": "cwv",
                })
        if cls is not None:
            v = float(cls)
            sev = "P0" if v > 0.25 else ("P1" if v >= 0.1 else "")
            if sev:
                findings.append({
                    "severity": sev,
                    "title": f"CLS {v} exceeds the good threshold.",
                    "evidence": (f"قياس الحقل (CrUX) CLS {v}." if ar else f"CrUX field CLS {v}."),
                    "cause": "", "source": "cwv",
                })
    return findings, verified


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
            label = escape_html(title[:100]) if title else ("صفحة الأسعار" if ar else "Pricing page")
            lines.append(f"• {label}: <b>{escape_html(' · '.join(str(p) for p in prices[:8]))}</b>")
            if url:
                lines.append(f"{'الرابط:' if ar else 'Link:'} {escape_html(url)}")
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
    rows = [r for r in (ctx.get("cwv_rows") or []) if isinstance(r, dict)]
    if not rows:
        lines.append("CWV غير متحقق: لا توجد قياسات متاحة." if ar else "CWV unverified: no measurements available.")
        return lines
    row = rows[0]
    lab_lcp = row.get("cwv_lab_lcp_ms")
    lab_inp = row.get("cwv_lab_inp_ms")
    lab_cls = row.get("cwv_lab_cls")
    lab_tbt = row.get("cwv_lab_tbt_ms")
    lab_ttfb = row.get("cwv_lab_ttfb_ms")
    lab_perf = row.get("cwv_lab_perf")
    crux_lcp = row.get("cwv_crux_lcp_ms")
    crux_inp = row.get("cwv_crux_inp_ms")
    crux_cls = row.get("cwv_crux_cls")
    has_lab_fields = any(v is not None for v in (lab_lcp, lab_inp, lab_cls, lab_tbt, lab_ttfb, lab_perf))
    has_crux_fields = any(v is not None for v in (crux_lcp, crux_inp, crux_cls))
    if not has_lab_fields and not has_crux_fields:
        # Rows from search_cwv_metrics have no lab/CrUX split; still label the source honestly.
        lcp, inp, cls = row.get("cwv_lcp_ms"), row.get("cwv_inp_ms"), row.get("cwv_cls")
        if lcp is None and inp is None and cls is None:
            lines.append("CWV غير متحقق: لا توجد قياسات متاحة." if ar else "CWV unverified: no measurements available.")
        else:
            parts = []
            if lcp is not None:
                parts.append(f"LCP {escape_html(lcp)} ms")
            if inp is not None:
                parts.append(f"INP {escape_html(inp)} ms")
            if cls is not None:
                parts.append(f"CLS {escape_html(cls)}")
            lines.append(("قياسات CWV: " if ar else "CWV measurements: ") + " · ".join(parts))
        return lines
    lab_parts = []
    if lab_perf is not None:
        lab_parts.append((f"الأداء {escape_html(lab_perf)}" if ar else f"Perf {escape_html(lab_perf)}"))
    if lab_lcp is not None:
        lab_parts.append(f"LCP {escape_html(lab_lcp)} ms")
    if lab_inp is not None:
        lab_parts.append(f"INP {escape_html(lab_inp)} ms")
    if lab_cls is not None:
        lab_parts.append(f"CLS {escape_html(lab_cls)}")
    if lab_tbt is not None:
        lab_parts.append(f"TBT {escape_html(lab_tbt)} ms")
    if lab_ttfb is not None:
        lab_parts.append(f"TTFB {escape_html(lab_ttfb)} ms")
    crux_parts = []
    if crux_lcp is not None:
        crux_parts.append(f"LCP {escape_html(crux_lcp)} ms")
    if crux_inp is not None:
        crux_parts.append(f"INP {escape_html(crux_inp)} ms")
    if crux_cls is not None:
        crux_parts.append(f"CLS {escape_html(crux_cls)}")
    lab_label = "المختبر (Lighthouse)" if ar else "Lab (Lighthouse)"
    field_label = "الحقل (CrUX)" if ar else "Field (CrUX)"
    lines.append(f"• {lab_label}: " + (" · ".join(lab_parts) if lab_parts else ("لا توجد بيانات مختبرية" if ar else "no lab data")))
    lines.append(f"• {field_label}: " + (" · ".join(crux_parts) if crux_parts else ("لا توجد بيانات CrUX حقلية" if ar else "no CrUX field data")))
    return lines


def _render_telemetry(telemetry: list[tuple[str, str]], reply_language: str) -> list[str]:
    ar = reply_language == "ar"
    lines = [f"<b>{'القياس غير المتحقق' if ar else 'Unverified Telemetry'}</b>"]
    for label, state in telemetry:
        state_text = ("متحقق" if state == "verified" else "غير متحقق") if ar else state
        lines.append(f"• {label}: <b>{state_text}</b>")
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
        lines.extend(_render_telemetry(telemetry, lang))
    if want_plan:
        lines.append("")
        lines.extend(_render_plan(site, findings, pricing_available, allow_llm, lang))
    return "\n".join(lines)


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
    "truncate_utf8",
]
