"""Deterministic post-validation for LLM GEO probe output & grounded citations."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from worker import provenance
from worker.backlinks.parser import extract_apex_domain
from worker.urls import canonical_url, strip_invisible
from worker.visibility import normalize_query

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_VALID_SENTIMENTS = frozenset({"positive", "neutral", "negative", "mixed", "unknown"})


def _clean_prose(text: str | None, max_len: int) -> str:
    s = strip_invisible(str(text or ""))
    s = _HTML_TAG_RE.sub(" ", s)
    s = _CTRL_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s[: max(1, int(max_len))]


def _canon_http_url(raw_url: str | None) -> str:
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    norm = canonical_url(raw) or raw
    p2 = urlparse(norm)
    if p2.scheme not in ("http", "https") or not p2.hostname:
        return ""
    return provenance.sanitize_target_key(norm, max_len=1024)


def match_brand_tokens(
    text: str | None,
    *,
    domain: str,
    market_json: dict[str, Any] | None,
) -> bool:
    """Full-text zero-hardcoding brand-token match (avoids 300-char truncation)."""
    raw = str(text or "")
    if not raw:
        return False
    norm = normalize_query(raw, max_len=max(2000, len(raw)))
    if not norm:
        return False
    tokens: set[str] = set()
    host_norm = str(domain or "").strip().lower().removeprefix("www.")
    if host_norm:
        host_stem = normalize_query(host_norm.split(".", 1)[0], max_len=100)
        if len(host_stem) >= 3:
            tokens.add(host_stem)
    apex = extract_apex_domain(domain or "")
    if apex:
        stem = normalize_query(apex.split(".", 1)[0], max_len=100)
        if len(stem) >= 3 and stem != "example":
            tokens.add(stem)
    mj = market_json if isinstance(market_json, dict) else {}
    for raw_alias in (mj.get("aliases") or []):
        tok = normalize_query(str(raw_alias or ""), max_len=100)
        if len(tok) >= 3:
            tokens.add(tok)
    if mj.get("brand_name"):
        tok = normalize_query(str(mj.get("brand_name") or ""), max_len=100)
        if len(tok) >= 3:
            tokens.add(tok)
    for tok in tokens:
        if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", norm):
            return True
    return False


def _ground_claim_snippet(raw_claim: str | None, candidate_title: str, candidate_snippet: str) -> str:
    cleaned = _clean_prose(raw_claim, 300)
    if not cleaned:
        return ""
    # Full title+snippet haystack (no 300-char truncation!)
    haystack_raw = f"{candidate_title} {candidate_snippet}"
    norm_hay = normalize_query(haystack_raw, max_len=max(2000, len(haystack_raw)))
    norm_claim = normalize_query(cleaned, max_len=max(300, len(cleaned)))
    if not norm_claim or len(norm_claim) < 4 or not norm_hay or norm_claim not in norm_hay:
        return ""
    return cleaned


def validate_probe_response(
    raw_json: str | dict[str, Any],
    *,
    candidates: list[dict[str, Any]],
    domain: str,
    market_json: dict[str, Any] | None,
    query_type: str = "non_branded",
) -> dict[str, Any]:
    """Deterministically validate LLM JSON output against exact SearXNG candidate URLs."""
    parsed: Any = raw_json
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except Exception:
            parsed = None
    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "error_code": "invalid_llm_json",
            "answer_summary": "",
            "brand_mentioned": False,
            "target_cited": False,
            "mention_sentiment": "unknown",
            "mention_position": None,
            "valid_citations": [],
            "rejected_citations_count": 0,
            "competitor_domains_cited": [],
        }

    cand_map: dict[int, dict[str, Any]] = {}
    candidate_apexes: set[str] = set()
    cand_text_parts: list[str] = []
    for c in candidates:
        if not isinstance(c, dict):
            continue
        raw_rank = c.get("result_rank")
        if isinstance(raw_rank, bool):
            continue
        try:
            rank = int(raw_rank or 0)
        except (TypeError, ValueError):
            continue
        if rank < 1 or rank > 20:
            continue
        canon_u = _canon_http_url(c.get("result_url"))
        if not canon_u:
            continue
        host = str(c.get("result_host") or urlparse(canon_u).hostname or "").strip().lower()[:255]
        apex = str(c.get("result_apex_domain") or extract_apex_domain(host) or "").strip().lower()[:255]
        is_target = bool(c.get("is_target_site"))
        title = _clean_prose(c.get("result_title"), 300)
        snip = str(c.get("result_snippet") or "")
        cand_map[rank] = {
            "candidate_rank": rank,
            "cited_url": canon_u,
            "cited_host": host,
            "cited_apex_domain": apex,
            "is_target_site": is_target,
            "source_title": title,
            "raw_title": str(c.get("result_title") or ""),
            "raw_snippet": snip,
        }
        if not is_target and apex:
            norm_apex = extract_apex_domain(apex) or apex
            candidate_apexes.add(norm_apex)
        cand_text_parts.append(f"{c.get('result_title') or ''} {snip}")

    raw_cites = parsed.get("citations")
    cite_list = raw_cites[:20] if isinstance(raw_cites, list) else []
    valid_citations: list[dict[str, Any]] = []
    rejected_count = 0
    seen_urls: set[str] = set()

    for item in cite_list:
        if not isinstance(item, dict):
            rejected_count += 1
            continue
        cid = item.get("candidate_id")
        # Strict int check rejects Python booleans (True == 1, False == 0).
        if type(cid) is not int or cid not in cand_map:
            rejected_count += 1
            continue
        cand = cand_map[cid]
        raw_item_url = item.get("url")
        if not isinstance(raw_item_url, str) or not raw_item_url.strip():
            rejected_count += 1
            continue
        canon_item_url = _canon_http_url(raw_item_url)
        if not canon_item_url or canon_item_url != cand["cited_url"]:
            rejected_count += 1
            continue
        if canon_item_url in seen_urls:
            rejected_count += 1
            continue
        seen_urls.add(canon_item_url)
        grounded_claim = _ground_claim_snippet(item.get("claim_snippet"), cand["raw_title"], cand["raw_snippet"])
        valid_citations.append({
            "citation_index": len(valid_citations) + 1,
            "candidate_rank": cand["candidate_rank"],
            "cited_url": cand["cited_url"],
            "cited_host": cand["cited_host"],
            "cited_apex_domain": cand["cited_apex_domain"],
            "is_target_site": cand["is_target_site"],
            "source_title": cand["source_title"],
            "claim_snippet": grounded_claim,
        })

    answer_summary = _clean_prose(parsed.get("answer_summary"), 2000)
    target_cited = any(c["is_target_site"] for c in valid_citations)

    # Strict boolean check (avoids truthy strings like "false").
    llm_brand_mentioned = parsed.get("brand_mentioned") is True
    summary_has_brand = match_brand_tokens(answer_summary, domain=domain, market_json=market_json)
    if target_cited:
        brand_mentioned = True
    elif query_type == "branded":
        brand_mentioned = bool(llm_brand_mentioned and summary_has_brand)
    else:
        cands_have_brand = match_brand_tokens(" ".join(cand_text_parts), domain=domain, market_json=market_json)
        brand_mentioned = bool(llm_brand_mentioned and summary_has_brand and cands_have_brand)

    raw_sent = str(parsed.get("mention_sentiment") or "unknown").strip().lower()
    mention_sentiment = raw_sent if raw_sent in _VALID_SENTIMENTS else "unknown"

    raw_pos = parsed.get("mention_position")
    mention_position = raw_pos if (brand_mentioned and type(raw_pos) is int and 1 <= raw_pos <= 20) else None

    raw_comps = parsed.get("competitor_domains")
    comps_out: list[str] = []
    seen_comps: set[str] = set()
    if isinstance(raw_comps, list):
        for rc in raw_comps:
            apex = extract_apex_domain(str(rc or "").strip().lower())
            if apex and apex in candidate_apexes and apex not in seen_comps:
                seen_comps.add(apex)
                comps_out.append(apex)
                if len(comps_out) >= 10:
                    break

    return {
        "ok": True,
        "error_code": None,
        "answer_summary": answer_summary,
        "brand_mentioned": brand_mentioned,
        "target_cited": target_cited,
        "mention_sentiment": mention_sentiment,
        "mention_position": mention_position,
        "valid_citations": valid_citations,
        "rejected_citations_count": rejected_count,
        "competitor_domains_cited": comps_out,
    }


__all__ = ["match_brand_tokens", "validate_probe_response"]
