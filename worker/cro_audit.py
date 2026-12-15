"""Automated UI/UX, Design, CTA & CRO Audit Engine (Headless Crawl4AI DOM telemetry + Multimodal Vision)."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
from typing import Any

import httpx

log = logging.getLogger("worker.cro_audit")

_DOM_TELEMETRY_JS = r"""
(() => {
  const vh = window.innerHeight || 900;
  const vw = window.innerWidth || 1440;
  const weakRe = /^(submit|click here|learn more|read more|more|send|go|ok|button|link|here)$/i;

  const ctaEls = Array.from(document.querySelectorAll('a, button, input[type="submit"], input[type="button"], [role="button"]'))
    .filter(el => {
      const s = window.getComputedStyle(el);
      if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      if (r.width < 20 || r.height < 16) return false;
      const cls = (String(el.className || '') + ' ' + String(el.id || '')).toLowerCase();
      const isBtn = el.tagName === 'BUTTON' || el.tagName === 'INPUT' || el.getAttribute('role') === 'button' || /btn|button|cta|primary|buy|cart|book|start|signup|trial|demo|order|checkout/.test(cls);
      return isBtn;
    });

  const ctas = ctaEls.slice(0, 40).map(el => {
    const r = el.getBoundingClientRect();
    const label = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    return {
      label: label.slice(0, 80),
      y: Math.round(r.top),
      width: Math.round(r.width),
      height: Math.round(r.height),
      above_fold: r.top >= 0 && r.top < vh,
      weak_label: !label || weakRe.test(label)
    };
  });

  const forms = Array.from(document.querySelectorAll('form'));
  const inputs = Array.from(document.querySelectorAll('form input:not([type="hidden"]):not([type="submit"]):not([type="button"]), form textarea, form select'));
  const missingAutocomplete = inputs.filter(i => !i.getAttribute('autocomplete')).length;

  const imgs = Array.from(document.querySelectorAll('img'));
  const brokenImages = imgs.filter(img => img.complete && img.naturalWidth === 0).map(img => (img.src || '').slice(0, 120)).slice(0, 10);

  const tapEls = Array.from(document.querySelectorAll('a, button, input, select, [role="button"]'));
  let smallTapTargets = 0;
  for (const el of tapEls.slice(0, 150)) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && (r.width < 44 || r.height < 44)) smallTapTargets++;
  }

  const bodyStyle = window.getComputedStyle(document.body);
  const bodyFontSizePx = parseFloat(bodyStyle.fontSize) || 16;
  const h1El = document.querySelector('h1');
  const h1Text = h1El ? (h1El.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 140) : '';
  const h1AboveFold = h1El ? (h1El.getBoundingClientRect().top < vh) : false;

  const htmlDir = (document.documentElement.getAttribute('dir') || document.body.getAttribute('dir') || '').toLowerCase();
  const bodyText = (document.body.innerText || '').slice(0, 20000);
  const arabicChars = (bodyText.match(/[\u0600-\u06FF]/g) || []).length;
  const latinChars = (bodyText.match(/[A-Za-z]/g) || []).length;
  const detectedLang = arabicChars > latinChars ? 'ar' : 'en';

  const lowText = bodyText.toLowerCase();
  const htmlAll = (document.documentElement.innerHTML || '').slice(0, 80000).toLowerCase();
  const trustMarkers = {
    has_reviews_or_ratings: /review|rating|testimonial|★|⭐|تقييم|آراء/.test(lowText),
    has_guarantee_or_returns: /guarantee|money-back|refund|return policy|warranty|ضمان|استرجاع/.test(lowText),
    has_payment_or_security_badges: /visa|mastercard|apple pay|mada|tabby|tamara|stripe|ssl|secure checkout|دفع آمن/.test(htmlAll),
    has_whatsapp_or_support: /wa\.me|whatsapp|intercom|crisp|tawk|zendesk|live chat|واتساب/.test(htmlAll)
  };

  const payload = {
    viewport: { width: vw, height: vh },
    horizontal_overflow: (document.documentElement.scrollWidth || 0) > vw + 2,
    scroll_width: document.documentElement.scrollWidth || 0,
    total_ctas: ctas.length,
    above_fold_ctas: ctas.filter(c => c.above_fold).length,
    weak_cta_labels: ctas.filter(c => c.weak_label).map(c => c.label || '(empty)').slice(0, 8),
    sample_ctas: ctas.slice(0, 10),
    form_count: forms.length,
    form_input_count: inputs.length,
    inputs_missing_autocomplete: missingAutocomplete,
    total_images: imgs.length,
    broken_image_count: brokenImages.length,
    broken_images: brokenImages,
    small_tap_targets: smallTapTargets,
    body_font_size_px: Math.round(bodyFontSizePx * 10) / 10,
    h1_text: h1Text,
    h1_above_fold: h1AboveFold,
    detected_lang: detectedLang,
    html_dir: htmlDir || 'ltr',
    rtl_mismatch: detectedLang === 'ar' && htmlDir !== 'rtl',
    trust_markers: trustMarkers
  };
  document.title = 'CRO_JSON:' + JSON.stringify(payload);
  return payload;
})();
"""


def _compress_screenshot_b64(raw_b64: str | None, max_width: int = 960, quality: int = 62) -> str | None:
    if not raw_b64:
        return None
    try:
        from PIL import Image

        raw_bytes = base64.b64decode(raw_b64)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgb = img.convert("RGB")
            if rgb.width > max_width:
                ratio = max_width / float(rgb.width)
                rgb = rgb.resize((max_width, max(1, int(rgb.height * ratio))), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=quality, optimize=True)
            return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        # Fallback: return original base64 if PIL isn't installed or fails
        return raw_b64 if len(raw_b64) < 350_000 else None


def _crawl_viewport(url: str, width: int, height: int) -> tuple[dict[str, Any], str | None]:
    c4_url = os.environ.get("CRAWL4AI_URL", "http://crawl4ai:11235").rstrip("/")
    c4_tok = os.environ.get("CRAWL4AI_API_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {c4_tok}"} if c4_tok else {}
    payload = {
        "urls": [url],
        "browser_config": {
            "type": "BrowserConfig",
            "params": {"viewport_width": width, "viewport_height": height, "headless": True},
        },
        "crawler_config": {
            "type": "CrawlerRunConfig",
            "params": {
                "screenshot": True,
                "cache_mode": "bypass",
                "js_code": [_DOM_TELEMETRY_JS],
                "page_timeout": 25000,
            },
        },
    }
    try:
        with httpx.Client(timeout=40.0, headers=headers) as client:
            resp = client.post(f"{c4_url}/crawl", json=payload)
            resp.raise_for_status()
            res = (resp.json().get("results") or [{}])[0]
    except Exception as exc:
        log.warning("Crawl4AI viewport %sx%s failed for %s: %s", width, height, url, exc)
        return {"error": type(exc).__name__}, None

    metrics: dict[str, Any] = {}
    # Extract telemetry from js_execution_result or title marker
    js_res = res.get("js_execution_result")
    if isinstance(js_res, dict) and isinstance(js_res.get("results"), list) and js_res["results"]:
        first = js_res["results"][0]
        if isinstance(first, dict) and "viewport" in first:
            metrics = first
    if not metrics:
        html_str = str(res.get("html") or "")
        m = re.search(r"<title[^>]*>CRO_JSON:(.*?)</title>", html_str, re.IGNORECASE | re.DOTALL)
        if m:
            try:
                metrics = json.loads(m.group(1))
            except Exception:
                pass
    if not metrics:
        metrics = _fallback_static_metrics(str(res.get("html") or ""), width, height)

    shot_b64 = _compress_screenshot_b64(res.get("screenshot"))
    return metrics, shot_b64


def _fallback_static_metrics(html: str, width: int, height: int) -> dict[str, Any]:
    low = html.lower()
    ctas = re.findall(r"<(?:button|a)[^>]*>(.*?)</(?:button|a)>", html, re.IGNORECASE | re.DOTALL)
    return {
        "viewport": {"width": width, "height": height},
        "horizontal_overflow": False,
        "total_ctas": min(len(ctas), 40),
        "above_fold_ctas": 1 if ctas else 0,
        "weak_cta_labels": [],
        "form_count": low.count("<form"),
        "form_input_count": low.count("<input"),
        "inputs_missing_autocomplete": 0,
        "broken_image_count": 0,
        "small_tap_targets": 0,
        "body_font_size_px": 16,
        "h1_above_fold": "<h1" in low,
        "rtl_mismatch": False,
        "trust_markers": {
            "has_reviews_or_ratings": any(k in low for k in ("review", "rating", "testimonial")),
            "has_guarantee_or_returns": any(k in low for k in ("guarantee", "refund", "warranty")),
            "has_payment_or_security_badges": any(k in low for k in ("visa", "mastercard", "stripe", "ssl")),
            "has_whatsapp_or_support": any(k in low for k in ("wa.me", "whatsapp", "intercom", "live chat")),
        },
        "telemetry_mode": "static_fallback",
    }


def _deterministic_scores(desktop: dict[str, Any], mobile: dict[str, Any]) -> tuple[dict[str, int], list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    cta_score = 85
    ux_score = 85
    mobile_score = 88
    trust_score = 55
    p0: list[dict[str, str]] = []
    p1: list[dict[str, str]] = []
    p2: list[dict[str, str]] = []

    if (desktop.get("above_fold_ctas") or 0) == 0:
        cta_score -= 30
        p0.append({"title": "No Above-the-Fold Primary CTA (Desktop)", "fix": "Place a high-contrast primary action button above the fold (y < 900px) with outcome-driven copy."})
    if (mobile.get("above_fold_ctas") or 0) == 0:
        cta_score -= 15
        mobile_score -= 15
        p1.append({"title": "Missing Above-the-Fold CTA on Mobile", "fix": "Ensure the hero CTA is visible within the initial 390x844 mobile viewport without scrolling."})
    weak = desktop.get("weak_cta_labels") or []
    if weak:
        cta_score -= min(20, len(weak) * 6)
        p1.append({"title": f"Generic CTA Labels ({', '.join(weak[:3])})", "fix": "Replace generic labels with value-driven action copy (e.g. 'Get Free Audit', 'Start 14-Day Trial')."})

    if mobile.get("horizontal_overflow"):
        mobile_score -= 30
        p0.append({"title": "Mobile Horizontal Overflow Detected", "fix": f"Fix elements exceeding {mobile.get('viewport', {}).get('width', 390)}px width (scrollWidth={mobile.get('scroll_width')})."})
    small_taps = int(mobile.get("small_tap_targets") or 0)
    if small_taps > 5:
        mobile_score -= min(25, small_taps)
        p1.append({"title": f"{small_taps} Undersized Mobile Tap Targets (<44x44px)", "fix": "Increase padding/min-height to >=44x44px on mobile buttons and links."})
    if (desktop.get("body_font_size_px") or 16) < 15 or (mobile.get("body_font_size_px") or 16) < 15:
        ux_score -= 12
        mobile_score -= 10
        p2.append({"title": "Small Body Typography (<15px)", "fix": "Raise base body font-size to 16px for scannability and mobile legibility."})
    if (desktop.get("broken_image_count") or 0) > 0:
        ux_score -= 20
        p0.append({"title": f"{desktop['broken_image_count']} Broken Images Detected", "fix": "Repair or remove broken <img> URLs returning naturalWidth=0."})
    if desktop.get("rtl_mismatch") or mobile.get("rtl_mismatch"):
        ux_score -= 20
        p0.append({"title": "Arabic Content Missing dir='rtl'", "fix": "Add dir='rtl' on <html> for Arabic pages to prevent inverted layout alignment."})
    if (desktop.get("inputs_missing_autocomplete") or 0) > 2:
        ux_score -= 8
        p2.append({"title": "Form Inputs Missing autocomplete Attributes", "fix": "Add standard HTML autocomplete attributes (name, email, tel) to reduce form friction."})

    tm = desktop.get("trust_markers") or {}
    if tm.get("has_reviews_or_ratings"):
        trust_score += 15
    else:
        p1.append({"title": "Missing Social Proof / Reviews", "fix": "Add verified client reviews, star ratings, or case-study metrics near the primary CTA."})
    if tm.get("has_guarantee_or_returns"):
        trust_score += 10
    if tm.get("has_payment_or_security_badges"):
        trust_score += 10
    if tm.get("has_whatsapp_or_support"):
        trust_score += 10
    else:
        p2.append({"title": "No Instant Support / WhatsApp Trigger", "fix": "Add a non-intrusive WhatsApp or live support CTA for high-intent buyers."})

    clamp = lambda v: max(0, min(100, int(round(v))))
    scores = {
        "cta_score": clamp(cta_score),
        "ux_score": clamp(ux_score),
        "mobile_score": clamp(mobile_score),
        "trust_score": clamp(trust_score),
    }
    scores["overall_score"] = clamp(
        scores["cta_score"] * 0.30 + scores["ux_score"] * 0.25 + scores["mobile_score"] * 0.25 + scores["trust_score"] * 0.20
    )
    return scores, p0, p1, p2


def _run_vision_critique(
    url: str,
    adapter: str,
    language: str,
    dom_metrics: dict[str, Any],
    desktop_b64: str | None,
    mobile_b64: str | None,
) -> dict[str, Any] | None:
    api_key = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    if not api_key or api_key.upper().startswith("CHANGE_ME"):
        return None
    base_url = (os.environ.get("LLM_API_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
    model = (os.environ.get("CRO_VISION_MODEL") or "google/gemini-2.0-flash-001").strip()

    content_parts: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Audit this landing page ({url}, platform={adapter}, language={language}) for UI/UX, visual hierarchy, CTA clarity, mobile friction, and conversion trust.\n"
                f"Deterministic DOM telemetry:\n{json.dumps(dom_metrics)[:3500]}\n\n"
                "Return ONLY valid JSON with keys:\n"
                '{ "overall_score": 0-100, "cta_score": 0-100, "ux_score": 0-100, "mobile_score": 0-100, "trust_score": 0-100, '
                '"executive_summary": "...", "p0_critical": [{"title":"...","fix":"..."}], "p1_high": [...], "p2_medium": [...] }'
            ),
        }
    ]
    if desktop_b64:
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{desktop_b64}"}})
    if mobile_b64:
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{mobile_b64}"}})

    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": "You are a Principal CRO & Product Design Auditor. Return strict JSON only."},
                        {"role": "user", "content": content_parts},
                    ],
                },
            )
            resp.raise_for_status()
            raw = resp.json()["choices"][0]["message"]["content"]
            cleaned = re.sub(r"^```json\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and "overall_score" in parsed:
                parsed["vision_model"] = model
                return parsed
    except Exception as exc:
        log.warning("Vision CRO critique skipped/failed for %s: %s", url, exc)
    return None


def audit_cro_ux(url: str, adapter: str = "custom", language: str = "en") -> dict[str, Any]:
    """Runs desktop+mobile headless DOM extraction and multimodal vision critique with graceful degradation."""
    target_url = url.strip()
    if not target_url.startswith(("http://", "https://")):
        target_url = f"https://{target_url}"

    desktop_metrics, desktop_b64 = _crawl_viewport(target_url, 1440, 900)
    mobile_metrics, mobile_b64 = _crawl_viewport(target_url, 390, 844)

    dom_metrics = {"desktop": desktop_metrics, "mobile": mobile_metrics}
    det_scores, p0, p1, p2 = _deterministic_scores(desktop_metrics, mobile_metrics)

    vision = _run_vision_critique(target_url, adapter, language, dom_metrics, desktop_b64, mobile_b64)
    if vision:
        scores = {
            "overall_score": int(vision.get("overall_score", det_scores["overall_score"])),
            "cta_score": int(vision.get("cta_score", det_scores["cta_score"])),
            "ux_score": int(vision.get("ux_score", det_scores["ux_score"])),
            "mobile_score": int(vision.get("mobile_score", det_scores["mobile_score"])),
            "trust_score": int(vision.get("trust_score", det_scores["trust_score"])),
        }
        p0 = vision.get("p0_critical") or p0
        p1 = vision.get("p1_high") or p1
        p2 = vision.get("p2_medium") or p2
        summary = vision.get("executive_summary") or ""
        vision_mode = f"multimodal ({vision.get('vision_model', 'vision')})"
    else:
        scores = det_scores
        summary = (
            f"Deterministic DOM & layout audit for {target_url} "
            f"(desktop CTAs above fold: {desktop_metrics.get('above_fold_ctas', 0)}, "
            f"mobile overflow: {mobile_metrics.get('horizontal_overflow', False)})."
        )
        vision_mode = "dom_only_fallback"

    def _fmt(items: list[dict[str, Any]]) -> str:
        if not items:
            return "- None"
        return "\n".join(f"- **{it.get('title', 'Issue')}**: {it.get('fix', '')}" for it in items[:5])

    action_plan_md = "\n".join([
        f"# CRO & UI/UX Audit — {target_url}",
        f"{summary}",
        "",
        f"Scores: Overall {scores['overall_score']}/100 | CTA {scores['cta_score']}/100 | UX {scores['ux_score']}/100 | Mobile {scores['mobile_score']}/100 | Trust {scores['trust_score']}/100",
        f"Mode: {vision_mode}",
        "",
        "## P0 Critical",
        _fmt(p0),
        "",
        "## P1 High",
        _fmt(p1),
        "",
        "## P2 Medium",
        _fmt(p2),
    ])

    return {
        "url": target_url,
        **scores,
        "vision_mode": vision_mode,
        "executive_summary": summary,
        "p0_critical": p0,
        "p1_high": p1,
        "p2_medium": p2,
        "dom_metrics": dom_metrics,
        "vision_findings": vision or {"mode": "dom_only_fallback"},
        "action_plan_md": action_plan_md,
    }
