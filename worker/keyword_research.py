"""Autonomous open-source keyword discovery (Homepage context + Google Suggest + SearXNG + LLM ranking)."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
import urllib.request
from typing import Any

from worker.llm_orchestrator import complete as llm_complete

log = logging.getLogger("worker.keyword_research")

USER_AGENT = "Mozilla/5.0 (compatible; BoostRankBot/1.0; +https://boostrank.net)"


def _http_get_text(url: str, timeout: int = 8) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(250_000).decode("utf-8", errors="ignore")


def _extract_homepage_context(domain: str) -> str:
    clean = re.sub(r"^https?://", "", (domain or "").strip()).strip("/")
    if not clean:
        return ""
    try:
        html = _http_get_text(f"https://{clean}/", timeout=8)
    except Exception:
        return ""

    def _clean(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)).strip()

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    desc_m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', html, re.I | re.S)
    if not desc_m:
        desc_m = re.search(r'<meta[^>]+content=["\'](.*?)["\'][^>]+name=["\']description["\']', html, re.I | re.S)
    headings = [_clean(m) for m in re.findall(r"<h[12][^>]*>(.*?)</h[12]>", html, re.I | re.S)]
    headings = [h for h in headings if 3 <= len(h) <= 120][:8]

    parts = []
    if title_m:
        parts.append(f"Title: {_clean(title_m.group(1))}")
    if desc_m:
        parts.append(f"Meta Description: {_clean(desc_m.group(1))}")
    if headings:
        parts.append("Headings: " + " | ".join(headings))
    return "\n".join(parts)[:1200]


def _google_suggest(query: str, lang: str = "en") -> list[str]:
    hl = "ar" if lang == "ar" else "en"
    url = f"https://suggestqueries.google.com/complete/search?client=firefox&hl={hl}&q={urllib.parse.quote(query)}"
    try:
        raw = _http_get_text(url, timeout=6)
        data = json.loads(raw)
        if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
            return [str(x).strip() for x in data[1] if str(x).strip()]
    except Exception:
        pass
    return []


def _searxng_suggestions(query: str, lang: str = "en") -> list[str]:
    base = (os.environ.get("SEARXNG_URL") or "http://searxng:8080").rstrip("/")
    url = f"{base}/search?q={urllib.parse.quote(query)}&format=json&language={lang}"
    try:
        raw = _http_get_text(url, timeout=8)
        data = json.loads(raw)
        out: list[str] = []
        for s in data.get("suggestions") or []:
            if str(s).strip():
                out.append(str(s).strip())
        return out[:10]
    except Exception:
        return []


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^\w\u0600-\u06FF\s]+", " ", (text or "").lower())
    return {t for t in cleaned.split() if len(t) >= 2}


def _is_cannibalizing(candidate: str, existing_norm: list[tuple[str, set[str]]]) -> bool:
    c_low = candidate.lower().strip()
    c_toks = _norm_tokens(c_low)
    if not c_toks:
        return True
    for ex_low, ex_toks in existing_norm:
        if not ex_toks:
            continue
        if c_low == ex_low or c_low in ex_low or ex_low in c_low:
            return True
        inter = len(c_toks & ex_toks)
        union = len(c_toks | ex_toks)
        if union and (inter / union) >= 0.72:
            return True
    return False


def _parse_json_relaxed(raw: str) -> Any:
    cleaned = re.sub(r"^```json\s*", "", (raw or "").strip(), flags=re.I)
    cleaned = re.sub(r"```\s*$", "", cleaned).strip()
    return json.loads(cleaned)


def discover_keywords(
    *,
    domain: str,
    niche: str = "",
    language: str = "en",
    ar_dialect: str = "msa",
    site_id: str | None = None,
    existing_topics: list[str] | None = None,
    max_keywords: int = 3,
) -> dict[str, Any]:
    lang = "ar" if str(language).lower().startswith("ar") else "en"
    existing = [str(t).strip() for t in (existing_topics or []) if str(t).strip()]
    existing_norm = [(t.lower(), _norm_tokens(t)) for t in existing]

    homepage_ctx = _extract_homepage_context(domain)
    fallback_seed = (niche or domain.split(".")[0]).strip()

    # Step 1: Generate site-grounded high-intent seeds
    seeds: list[str] = []
    try:
        seed_resp = llm_complete(
            task="tier2_fast",
            site_id=site_id,
            workflow="wf07_keyword_discovery",
            temperature=0.3,
            max_tokens=500,
            json_mode=True,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are an SEO Keyword Strategist. Return ONLY strict JSON: "
                        '{"seeds": ["...", "..."]}. Generate 6 concise (2-5 word) high-intent search seeds '
                        "covering commercial, comparison, alternatives, and buyer pain-point queries for this specific product/site. "
                        "Match the requested language exactly. Avoid generic 1-word dictionary terms."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Domain: {domain}\nNiche: {niche or 'Unknown'}\n"
                        f"Language: {lang} (Arabic dialect if ar: {ar_dialect})\n"
                        f"Homepage context:\n{homepage_ctx or 'Unavailable'}\n"
                        f"Existing topics (avoid duplicates): {json.dumps(existing[:25], ensure_ascii=False)}"
                    ),
                },
            ],
        )
        parsed = _parse_json_relaxed(seed_resp.get("content", ""))
        raw_seeds = parsed.get("seeds") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        seeds = [str(s).strip() for s in raw_seeds if str(s).strip()][:6]
    except Exception as exc:
        log.warning("Seed generation fallback for %s: %s", domain, exc)

    if not seeds:
        seeds = [fallback_seed]

    # Step 2: Mine real search demand (Google Suggest + SearXNG)
    seen: set[str] = set()
    candidates: list[str] = []
    for seed in seeds:
        for phrase in [seed] + _google_suggest(seed, lang) + _searxng_suggestions(seed, lang):
            p = re.sub(r"\s+", " ", phrase).strip()
            key = p.lower()
            if len(p) < 6 or len(p) > 100 or key in seen:
                continue
            seen.add(key)
            if not _is_cannibalizing(p, existing_norm):
                candidates.append(p)

    # Step 3: Rank & select top non-cannibalizing commercial/AEO keywords
    selected: list[dict[str, Any]] = []
    if candidates:
        try:
            rank_resp = llm_complete(
                task="tier2_fast",
                site_id=site_id,
                workflow="wf07_keyword_discovery",
                temperature=0.2,
                max_tokens=900,
                json_mode=True,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a Principal SEO & AEO Strategist. Return ONLY strict JSON: "
                            '{"selected": [{"keyword": "...", "search_intent": "commercial|informational|transactional", '
                            '"why_selected": "...", "priority_score": 1-100}]}. '
                            f"Pick the top {max_keywords} highest-value, non-cannibalizing keywords strictly from the candidate list."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Domain: {domain}\nLanguage: {lang}\n"
                            f"Homepage context:\n{homepage_ctx or niche}\n"
                            f"Real search demand candidates:\n{json.dumps(candidates[:40], ensure_ascii=False)}"
                        ),
                    },
                ],
            )
            parsed = _parse_json_relaxed(rank_resp.get("content", ""))
            arr = parsed.get("selected") if isinstance(parsed, dict) else []
            if isinstance(arr, list):
                for item in arr[:max_keywords]:
                    if isinstance(item, dict) and str(item.get("keyword", "")).strip():
                        selected.append({
                            "keyword": str(item["keyword"]).strip()[:120],
                            "search_intent": str(item.get("search_intent") or "commercial")[:40],
                            "why_selected": str(item.get("why_selected") or "")[:200],
                            "priority_score": int(item.get("priority_score") or 80),
                        })
        except Exception as exc:
            log.warning("Keyword ranking fallback for %s: %s", domain, exc)

    if not selected:
        top_fallback = candidates[0] if candidates else seeds[0]
        selected = [{"keyword": top_fallback, "search_intent": "commercial", "why_selected": "top_demand_candidate", "priority_score": 75}]

    return {
        "domain": domain,
        "language": lang,
        "homepage_context_used": bool(homepage_ctx),
        "seeds": seeds,
        "raw_candidates_count": len(candidates),
        "selected_keywords": selected,
        "primary_keyword": selected[0]["keyword"],
    }
