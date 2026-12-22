"""Autonomous regional competitor & demand-verified keyword research."""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any

import httpx

from worker import store
from worker.llm_orchestrator import complete as llm_complete

log = logging.getLogger("worker.keyword_research")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

_BLOCKED_HOSTS: set[str] = {
    "facebook.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "youtube.com",
    "tiktok.com",
    "wikipedia.org",
    "wikiversity.org",
    "wikibooks.org",
    "github.com",
    "stackoverflow.com",
    "reddit.com",
    "pinterest.com",
    "quora.com",
    "imdb.com",
    "rottentomatoes.com",
    "netflix.com",
    "play.google.com",
    "apps.apple.com",
    "myanimelist.net",
    "translate.google.com",
    "tripadvisor.com",
    "zhihu.com",
    "baidu.com",
    "amazon.com",
    "ebay.com",
    "google.com",
    "bing.com",
    "yahoo.com",
    "brave.com",
}

_STOPWORDS: set[str] = {
    "the", "and", "for", "with", "that", "this", "from", "your", "you", "are",
    "best", "top", "guide", "complete", "how", "what", "why", "into", "more",
    "online", "store", "stores", "platform", "platforms", "software", "tool", "tools",
    "في", "من", "على", "إلى", "عن", "مع", "أفضل", "دليل", "الشامل", "متجر", "متاجر", "منصة", "منصات",
}


def _clean_host(domain: str) -> str:
    host = re.sub(r"^https?://", "", (domain or "").strip().lower()).split("/")[0]
    return host.removeprefix("www.")


def _http_get_text(url: str, timeout: float = 8.0, allow_private: bool = False) -> str:
    """SSRF-safe GET. allow_private is only for the configured internal SearXNG service."""
    from worker.safe_http import safe_get

    resp = safe_get(
        url,
        timeout=timeout,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        },
        allow_private=allow_private,
    )
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=None, response=None)  # type: ignore[arg-type]
    return resp.text[:250_000]


def _extract_homepage_context(domain: str) -> str:
    clean = _clean_host(domain)
    if not clean:
        return ""
    try:
        html = _http_get_text(f"https://{clean}/", timeout=8.0)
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


def _load_site_context(
    site_id: str | None,
    domain: str,
    niche: str,
    ar_dialect: str,
) -> dict[str, Any]:
    homepage_ctx = _extract_homepage_context(domain)
    brain_rows: list[dict[str, str]] = []
    calendar_keywords: list[str] = []
    glossary_terms: list[str] = []

    if site_id:
        try:
            with store.transaction() as cur:
                cur.execute(
                    "SELECT title, meta_description, LEFT(COALESCE(body_text, ''), 300) AS excerpt "
                    "FROM site_brain_items "
                    "WHERE site_id = %s::uuid AND COALESCE(slug, '') <> 'llms.txt' "
                    "ORDER BY last_synced_at DESC LIMIT 20",
                    (site_id,),
                )
                for r in cur.fetchall() or []:
                    brain_rows.append(
                        {
                            "title": str(r.get("title") or "").strip(),
                            "meta_description": str(r.get("meta_description") or "").strip(),
                            "excerpt": str(r.get("excerpt") or "").strip(),
                        }
                    )

                cur.execute(
                    "SELECT DISTINCT TRIM(target_keyword) AS kw "
                    "FROM content_calendar "
                    "WHERE site_id = %s::uuid AND target_keyword IS NOT NULL AND TRIM(target_keyword) <> ''",
                    (site_id,),
                )
                calendar_keywords = [str(r["kw"]).strip() for r in (cur.fetchall() or []) if r.get("kw")]

                try:
                    cur.execute(
                        "SELECT term, definition FROM store_glossary WHERE site_id = %s::uuid LIMIT 20",
                        (site_id,),
                    )
                    for r in cur.fetchall() or []:
                        t = str(r.get("term") or "").strip()
                        if t:
                            glossary_terms.append(t)
                except Exception:
                    pass
        except Exception as exc:
            log.warning("Could not load site context from DB for %s: %s", domain, exc)

    brain_summary_parts = [
        f"- {r['title']}: {r['meta_description'] or r['excerpt'][:140]}"
        for r in brain_rows
        if r.get("title")
    ]
    brain_summary = "\n".join(brain_summary_parts)[:1800]

    combined_text = " ".join([niche or "", homepage_ctx, brain_summary]).lower()
    dialect_low = (ar_dialect or "").strip().lower()

    if (
        re.search(r"\b(egypt|egyptian|egp|cairo|bosta|paymob|fawry)\b", combined_text)
        or re.search(r"مصر|جنيه|فوري|بوسطة", combined_text)
        or dialect_low == "egyptian"
    ):
        market_geo, market_label = "eg", "Egypt & MENA"
    elif (
        re.search(r"\b(saudi|ksa|sar|riyadh|mada)\b", combined_text)
        or re.search(r"السعودية|ريال|مدى", combined_text)
        or dialect_low == "gulf"
    ):
        market_geo, market_label = "sa", "Saudi Arabia & GCC"
    elif re.search(r"\b(uae|dubai|aed)\b", combined_text) or re.search(r"الإمارات|دبي|درهم", combined_text):
        market_geo, market_label = "ae", "UAE & GCC"
    else:
        market_geo, market_label = "us", "Global"

    return {
        "homepage_ctx": homepage_ctx,
        "brain_rows": brain_rows,
        "brain_titles": [r["title"] for r in brain_rows if r.get("title")],
        "brain_summary": brain_summary,
        "calendar_keywords": calendar_keywords,
        "glossary_terms": glossary_terms,
        "market_geo": market_geo,
        "market_label": market_label,
    }


def _searxng_search(
    query: str,
    lang: str = "en",
    engines: str = "yahoo,brave,bing",
    *,
    site_id: str | None = None,
    tenant_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    base = (os.environ.get("SEARXNG_URL") or "http://searxng:8080").rstrip("/")
    params = urllib.parse.urlencode(
        {
            "q": query,
            "format": "json",
            "language": lang,
            "engines": engines,
        }
    )
    url = f"{base}/search?{params}"
    try:
        raw = _http_get_text(url, timeout=8.0, allow_private=True)
        data = json.loads(raw)
        results = [r for r in (data.get("results") or []) if isinstance(r, dict)]
        suggestions = [str(s).strip() for s in (data.get("suggestions") or []) if str(s).strip()][:10]
        if site_id and tenant_id:
            try:
                from worker import provenance

                provenance.record_fetch(
                    source_key="searxng_serp",
                    status="ok",
                    tenant_id=tenant_id,
                    site_id=site_id,
                    target_key=query[:160],
                    reliability_label="proxy",
                    rows_affected=len(results),
                )
                provenance.resolve_data_gap(site_id=site_id, source_key="searxng_serp", gap_code="searxng_probe_failed")
            except Exception:
                pass
        return results, suggestions
    except Exception as exc:
        if site_id and tenant_id:
            try:
                from worker import provenance

                is_timeout = "timeout" in type(exc).__name__.lower()
                fid = provenance.record_fetch(
                    source_key="searxng_serp",
                    status=("timeout" if is_timeout else "error"),
                    tenant_id=tenant_id,
                    site_id=site_id,
                    target_key=query[:160],
                    reliability_label="unverified",
                    error_code=type(exc).__name__,
                    error_detail=provenance.sanitize_error_detail(str(exc)),
                )
                provenance.upsert_data_gap(
                    tenant_id=tenant_id,
                    site_id=site_id,
                    source_key="searxng_serp",
                    gap_code="searxng_probe_failed",
                    severity="warning",
                    message=f"SearXNG search probe failed ({type(exc).__name__}).",
                    last_fetch_id=fid,
                )
            except Exception:
                pass
        return [], []


def _google_suggest(query: str, lang: str = "en", gl: str = "us") -> list[str]:
    hl = "ar" if lang == "ar" else "en"
    q = urllib.parse.quote(query)
    url = f"https://suggestqueries.google.com/complete/search?client=firefox&hl={hl}&gl={gl}&q={q}"
    try:
        raw = _http_get_text(url, timeout=5.0)
        data = json.loads(raw)
        if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
            return [str(x).strip() for x in data[1] if str(x).strip()]
    except Exception:
        pass
    return []


def _is_blocked_host(host: str, own_domain: str) -> bool:
    h = host.lower().removeprefix("www.")
    own = _clean_host(own_domain)
    if not h or "." not in h:
        return True
    if own and (h == own or h.endswith("." + own)):
        return True
    return any(h == b or h.endswith("." + b) for b in _BLOCKED_HOSTS)


def _filter_serp_results(
    results: list[dict[str, Any]],
    own_domain: str,
    relevance_tokens: set[str],
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for r in results:
        raw_url = str(r.get("url") or "").strip()
        if not raw_url or raw_url.startswith("http:///"):
            continue
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        host = parsed.hostname.lower().removeprefix("www.")
        if _is_blocked_host(host, own_domain):
            continue
        if re.search(r"/(login|signin|signup|register|cart|checkout|account|wp-admin)(/|$|\?)", parsed.path.lower()):
            continue

        title = str(r.get("title") or "").strip()
        content = str(r.get("content") or "").strip()
        blob = f"{title} {content} {raw_url}".lower()
        if relevance_tokens and not any(tok in blob for tok in relevance_tokens):
            continue

        filtered.append(
            {
                "url": raw_url,
                "title": title,
                "snippet": content,
                "domain": host,
            }
        )
    return filtered


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^\w\u0600-\u06FF\s]+", " ", (text or "").lower())
    return {t for t in cleaned.split() if len(t) >= 2}


def _relevance_tokens(phrases: list[str]) -> set[str]:
    toks: set[str] = set()
    for p in phrases:
        for t in _norm_tokens(p):
            if len(t) >= 3 and t not in _STOPWORDS:
                toks.add(t)
    return toks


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
    cleaned = re.sub(r"^```(?:json)?\s*", "", (raw or "").strip(), flags=re.I)
    cleaned = re.sub(r"```\s*$", "", cleaned).strip()
    return json.loads(cleaned)


def discover_keywords(
    *,
    domain: str,
    niche: str = "",
    language: str = "en",
    ar_dialect: str = "msa",
    site_id: str | None = None,
    tenant_id: str | None = None,
    existing_topics: list[str] | None = None,
    topic_hint: str = "",
    max_keywords: int = 3,
) -> dict[str, Any]:
    lang = "ar" if str(language).lower().startswith("ar") else "en"
    clean_domain = _clean_host(domain)
    own_brand = clean_domain.split(".")[0] if clean_domain else ""
    topic_hint_clean = re.sub(r"\s+", " ", (topic_hint or "").strip())[:120]

    ctx = _load_site_context(site_id, domain, niche, ar_dialect)
    homepage_ctx = ctx["homepage_ctx"]
    market_geo = ctx["market_geo"]
    market_label = ctx["market_label"]

    existing_merged: list[str] = []
    seen_ex: set[str] = set()
    for t in list(existing_topics or []) + ctx["calendar_keywords"]:
        ts = str(t).strip()
        if not ts or ts.lower().endswith("llms.txt") or ts.lower() in seen_ex:
            continue
        seen_ex.add(ts.lower())
        existing_merged.append(ts)
    existing_norm = [(t.lower(), _norm_tokens(t)) for t in existing_merged]

    fallback_seed = (topic_hint_clean or niche or own_brand or clean_domain).strip()

    # Stage 1: Concurrent initial SERP + Google Suggest probes for market & competitor grounding
    base_probe = topic_hint_clean or (niche.strip() if niche.strip() else own_brand)
    if market_label != "Global" and market_geo != "us" and market_label.split()[0].lower() not in base_probe.lower():
        cat_probe = f"{base_probe} {market_label.split()[0]}"
    else:
        cat_probe = base_probe

    probe_serp_queries = [cat_probe]
    if lang == "ar" and own_brand:
        probe_serp_queries.append(f"بديل {own_brand}")
    elif own_brand:
        probe_serp_queries.append(f"{own_brand} alternatives")

    suggest_probes = (
        [f"{own_brand} ", f"بديل {own_brand}"] if (lang == "ar" and own_brand)
        else ([f"{own_brand} vs ", f"{own_brand} alternatives"] if own_brand else [])
    )
    suggest_probes.append(cat_probe)

    initial_serp_snippets: list[str] = []
    initial_suggests: list[str] = []

    with ThreadPoolExecutor(max_workers=8) as pool:
        serp_futs = [pool.submit(_searxng_search, q, lang, site_id=site_id, tenant_id=tenant_id) for q in probe_serp_queries]
        sug_futs = [pool.submit(_google_suggest, q, lang, market_geo) for q in suggest_probes]

        for fut in as_completed(serp_futs):
            res_list, s_list = fut.result()
            initial_suggests.extend(s_list)
            for r in res_list[:8]:
                title = str(r.get("title") or "").strip()
                snippet = str(r.get("content") or "").strip()[:160]
                if title:
                    initial_serp_snippets.append(f"- {title}: {snippet}")

        for fut in as_completed(sug_futs):
            initial_suggests.extend(fut.result())

    core_category = base_probe
    competitors: list[str] = []
    seeds: list[str] = []

    try:
        hint_rule = (
            f"FOCUS RULE: The user explicitly requested topic_hint='{topic_hint_clean}'. "
            "At least 5 of the 8 seeds MUST directly target this topic_hint and its commercial/comparison angles."
            if topic_hint_clean
            else ""
        )
        seed_resp = llm_complete(
            task="tier1_writer",
            site_id=site_id,
            workflow="wf07_keyword_discovery",
            temperature=0.25,
            max_tokens=800,
            json_mode=True,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a Principal SEO & Market Intelligence Strategist. Return ONLY strict JSON:\n"
                        '{"core_category": "2-4 word product category in target language", '
                        '"competitors": ["4-8 direct regional & global competitor brand names in this exact category & market"], '
                        '"seeds": ["8 concise (2-6 word) high-intent search queries in target language"]}.\n'
                        "Rules:\n"
                        "1. Prioritize REAL local/regional direct competitors operating in the target market alongside global incumbents.\n"
                        "2. Seeds must cover regional competitor comparisons/alternatives, category 'best X in <market>' queries, pricing/ROI queries, and buyer pain-point queries.\n"
                        "3. Match the requested language & regional market strictly. Avoid generic 1-word terms and do NOT duplicate existing topics.\n"
                        f"{hint_rule}"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Current year: {datetime.now(timezone.utc).year} (NEVER use outdated years like 2024 or 2025)\n"
                        f"Domain: {domain}\nMarket: {market_label} (gl={market_geo})\n"
                        f"Language: {lang} (Arabic dialect if ar: {ar_dialect})\n"
                        f"Niche: {niche or 'Unknown'}\n"
                        f"Topic hint: {topic_hint_clean or 'None'}\n"
                        f"Homepage context:\n{homepage_ctx or 'Unavailable'}\n"
                        f"Site Brain pages:\n{ctx['brain_summary'] or 'Unavailable'}\n"
                        f"Glossary terms: {', '.join(ctx['glossary_terms'][:15]) or 'None'}\n"
                        f"Live SERP signals:\n" + ("\n".join(initial_serp_snippets[:12]) or "None") + "\n"
                        f"Autocomplete signals: {json.dumps(list(dict.fromkeys(initial_suggests))[:15], ensure_ascii=False)}\n"
                        f"Existing topics (DO NOT duplicate): {json.dumps(existing_merged[:35], ensure_ascii=False)}"
                    ),
                },
            ],
        )
        parsed = _parse_json_relaxed(seed_resp.get("content", ""))
        if isinstance(parsed, dict):
            if str(parsed.get("core_category") or "").strip():
                core_category = str(parsed["core_category"]).strip()[:80]
            raw_comps = parsed.get("competitors") or []
            if isinstance(raw_comps, list):
                competitors = [
                    str(c).strip()
                    for c in raw_comps
                    if str(c).strip() and str(c).strip().lower() != own_brand
                ][:8]
            raw_seeds = parsed.get("seeds") or []
            if isinstance(raw_seeds, list):
                seeds = [str(s).strip() for s in raw_seeds if str(s).strip()][:8]
    except Exception as exc:
        log.warning("Stage 1 competitor/seed discovery fallback for %s: %s", domain, exc)

    if not seeds:
        seeds = [fallback_seed]

    # Stage 2: Concurrent Real Demand Verification (Google Suggest + SearXNG suggestions)
    comp_probes: list[str] = []
    for comp in competitors[:3]:
        if lang == "ar":
            comp_probes.extend([f"بديل {comp}", f"مقارنة {comp}"])
        else:
            comp_probes.extend([f"{comp} vs", f"{comp} alternatives"])

    expansion_probes = list(dict.fromkeys(seeds + comp_probes[:4]))
    candidate_map: dict[str, tuple[str, str]] = {}  # lower -> (phrase, demand_source)

    def _add_candidate(phrase: str, source: str) -> None:
        p = re.sub(r"\s+", " ", phrase).strip()
        if len(p) < 6 or len(p) > 100:
            return
        k = p.lower()
        # Priority: topic_hint > google_suggest > searxng_suggest > competitor_seed
        prio = {"topic_hint": 4, "google_suggest": 3, "searxng_suggest": 2, "competitor_seed": 1}
        if k in candidate_map and prio.get(candidate_map[k][1], 0) >= prio.get(source, 0):
            return
        if not _is_cannibalizing(p, existing_norm):
            candidate_map[k] = (p, source)

    if topic_hint_clean:
        _add_candidate(topic_hint_clean, "topic_hint")
    for s in seeds:
        _add_candidate(s, "competitor_seed")
    for s in initial_suggests:
        _add_candidate(s, "google_suggest")

    with ThreadPoolExecutor(max_workers=8) as pool:
        gs_futs = {pool.submit(_google_suggest, p, lang, market_geo): p for p in expansion_probes}
        sx_futs = {pool.submit(_searxng_search, p, lang, site_id=site_id, tenant_id=tenant_id): p for p in seeds[:4]}

        for fut in as_completed(gs_futs):
            for s in fut.result():
                _add_candidate(s, "google_suggest")

        for fut in as_completed(sx_futs):
            _, sx_sug = fut.result()
            for s in sx_sug:
                _add_candidate(s, "searxng_suggest")

    candidates_with_src = [
        {"keyword": val[0], "demand_source": val[1]}
        for val in candidate_map.values()
    ]

    # Stage 3: Keyword Ranking + Domain-Diverse Competitor SERP Harvesting
    selected: list[dict[str, Any]] = []
    if candidates_with_src:
        try:
            rank_resp = llm_complete(
                task="tier1_writer",
                site_id=site_id,
                workflow="wf07_keyword_discovery",
                temperature=0.2,
                max_tokens=900,
                json_mode=True,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a Principal SEO & AEO Strategist. Return ONLY strict JSON:\n"
                            '{"selected": [{"keyword": "...", "search_intent": "commercial|informational|transactional", '
                            '"why_selected": "...", "priority_score": 85, "target_competitors": ["..."], '
                            '"serp_query": "non-self-branded 3-6 word search query to find 3rd-party comparison/guide articles"}]}.\n'
                            f"Pick the top {max_keywords} highest-value, non-cannibalizing keywords strictly from the candidate list. "
                            "Prioritize verified autocomplete demand (google_suggest / searxng_suggest) and regional competitor gaps."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Current year: {datetime.now(timezone.utc).year} (NEVER use outdated years like 2024 or 2025)\n"
                            f"Domain: {domain}\nMarket: {market_label}\nLanguage: {lang}\n"
                            f"Detected regional competitors: {json.dumps(competitors, ensure_ascii=False)}\n"
                            f"Homepage context:\n{homepage_ctx or niche}\n"
                            f"Real search demand candidates:\n{json.dumps(candidates_with_src[:45], ensure_ascii=False)}"
                        ),
                    },
                ],
            )
            parsed = _parse_json_relaxed(rank_resp.get("content", ""))
            arr = parsed.get("selected") if isinstance(parsed, dict) else []
            if isinstance(arr, list):
                for item in arr[:max_keywords]:
                    if isinstance(item, dict) and str(item.get("keyword", "")).strip():
                        kw = str(item["keyword"]).strip()[:120]
                        src = candidate_map.get(kw.lower(), (kw, "llm_refined"))[1]
                        t_comps = item.get("target_competitors")
                        selected.append(
                            {
                                "keyword": kw,
                                "search_intent": str(item.get("search_intent") or "commercial")[:40],
                                "why_selected": str(item.get("why_selected") or "")[:200],
                                "priority_score": int(item.get("priority_score") or 80),
                                "demand_source": src,
                                "target_competitors": [str(c).strip() for c in t_comps[:5]] if isinstance(t_comps, list) else competitors[:3],
                                "serp_query": str(item.get("serp_query") or "").strip()[:100],
                            }
                        )
        except Exception as exc:
            log.warning("Keyword ranking fallback for %s: %s", domain, exc)

    if not selected:
        top_cand = candidates_with_src[0] if candidates_with_src else {"keyword": seeds[0], "demand_source": "competitor_seed"}
        selected = [
            {
                "keyword": top_cand["keyword"],
                "search_intent": "commercial",
                "why_selected": "top_demand_candidate",
                "priority_score": 75,
                "demand_source": top_cand["demand_source"],
                "target_competitors": competitors[:3],
                "serp_query": "",
            }
        ]

    primary_kw = selected[0]["keyword"]
    raw_serp_q = selected[0].get("serp_query") or ""
    if not raw_serp_q:
        if own_brand and own_brand in primary_kw.lower() and competitors:
            raw_serp_q = f"{core_category} {' '.join(competitors[:2])}"
        else:
            raw_serp_q = primary_kw

    comp_query = (
        f"{' '.join(competitors[:3])} {core_category}".strip()
        if competitors
        else cat_probe
    )
    serp_queries = list(dict.fromkeys([q for q in [raw_serp_q, comp_query, primary_kw] if q.strip()]))[:3]

    rel_tokens = _relevance_tokens([core_category, primary_kw, niche] + competitors + seeds[:3])
    harvested_by_host: dict[str, dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(_searxng_search, q, lang, site_id=site_id, tenant_id=tenant_id): q for q in serp_queries}
        for fut in as_completed(futs):
            matched_q = futs[fut]
            res_list, _ = fut.result()
            for r in _filter_serp_results(res_list, clean_domain, rel_tokens):
                host = r["domain"]
                if host not in harvested_by_host:
                    harvested_by_host[host] = {**r, "matched_query": matched_q}

    competitor_urls = list(harvested_by_host.values())[:4]

    # Rule 5: map each selected keyword to an existing Site Brain page (refresh vs new_page).
    if site_id and selected:
        try:
            from worker import correlate

            mapping = correlate.map_keywords(
                site_id=site_id, keywords=[str(item.get("keyword") or "") for item in selected]
            )
            by_kw = {str(m.get("keyword") or ""): m for m in (mapping or {}).get("results", [])}
            for item in selected:
                m = by_kw.get(str(item.get("keyword") or ""))
                if m:
                    item["page_match"] = {
                        "action": m.get("action"),
                        "target_url": m.get("target_url"),
                        "score": m.get("score"),
                        "reason": m.get("reason"),
                        "suggested_hub": m.get("suggested_hub"),
                        "top_matches": (m.get("matches") or [])[:3],
                    }
        except Exception as exc:
            log.warning("Keyword->page mapping skipped for %s: %s", domain, exc)

    return {
        "domain": domain,
        "language": lang,
        "market_geo": market_geo,
        "market_label": market_label,
        "homepage_context_used": bool(homepage_ctx),
        "site_brain_pages_used": len(ctx["brain_titles"]),
        "detected_competitors": competitors,
        "seeds": seeds,
        "raw_candidates_count": len(candidate_map),
        "selected_keywords": selected,
        "primary_keyword": primary_kw,
        "serp_research_query": serp_queries[0] if serp_queries else primary_kw,
        "competitor_urls": competitor_urls,
    }
