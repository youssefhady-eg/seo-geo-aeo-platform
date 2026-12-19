"""Live HTTP crawler & WAF/Cloudflare 403 access checks for search and AI bots."""
from __future__ import annotations

from typing import Any

from worker.safe_http import SafeHTTPError, SafeSession

SEARCH_AI_BOTS: dict[str, str] = {
    "Googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Bingbot": "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
    "OAI-SearchBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot",
    "PerplexityBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
}

TRAINING_BOTS: dict[str, str] = {
    "GPTBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; GPTBot/1.2; +https://openai.com/gptbot",
    "ClaudeBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
}


def check_bot_access(domain: str, include_training_bots: bool = False) -> dict[str, Any]:
    """Probes live homepage HTTP status codes per bot UA to detect WAF/Cloudflare 403 blocks."""
    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    url = f"https://{clean}/"
    bots = dict(SEARCH_AI_BOTS)
    if include_training_bots:
        bots.update(TRAINING_BOTS)

    results: dict[str, Any] = {}
    blocked: list[str] = []

    with SafeSession(timeout=12.0) as client:
        for bot_name, ua in bots.items():
            try:
                resp = client.get(url, headers={"User-Agent": ua})
                status = resp.status_code
                waf_hint = resp.headers.get("server", "")
                is_blocked = status in (401, 403, 406, 429, 503)
                results[bot_name] = {
                    "status_code": status,
                    "blocked": is_blocked,
                    "server": waf_hint[:60],
                }
                if is_blocked and bot_name in SEARCH_AI_BOTS:
                    blocked.append(f"{bot_name} (HTTP {status})")
            except SafeHTTPError as exc:
                results[bot_name] = {"status_code": None, "blocked": True, "error": type(exc).__name__}
                if bot_name in SEARCH_AI_BOTS:
                    blocked.append(f"{bot_name} ({type(exc).__name__})")
            except Exception as exc:
                results[bot_name] = {"status_code": None, "blocked": True, "error": type(exc).__name__}
                if bot_name in SEARCH_AI_BOTS:
                    blocked.append(f"{bot_name} ({type(exc).__name__})")

    return {
        "domain": clean,
        "url": url,
        "bots": results,
        "blocked_search_bots": blocked,
        "has_edge_block": len(blocked) > 0,
    }