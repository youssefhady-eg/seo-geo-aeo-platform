"""Live HTTP crawler & WAF/Cloudflare access checks for search and AI bots.

Design rules (Batch 2):
- Retries once with a short backoff on transient failures.
- Compares against a normal browser baseline; a bot-only block is only reported when the
  browser loads the page fine.
- A single 429 or timeout is NOT a confirmed WAF block: unless the block is verified across
  retries or comes from an explicit challenge header, the bot is reported as
  ``status="unverified"`` / ``blocked=False``.
- Honors alert_profiles.rules_json (check_ai_bots, check_training_bots, watched/monitored
  bots, ignored bots, alert cooldown) instead of only ``check_training_bots``.
"""
from __future__ import annotations

import time
from typing import Any

from worker.safe_http import SafeHTTPError, SafeSession

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SEARCH_AI_BOTS: dict[str, str] = {
    "Googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Bingbot": "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
    "OAI-SearchBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot",
    "PerplexityBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
    "ClaudeBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
}

TRAINING_BOTS: dict[str, str] = {
    "GPTBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; GPTBot/1.2; +https://openai.com/gptbot",
    "ClaudeBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
}

_CHALLENGE_HEADERS = ("cf-mitigated", "x-datadome", "x-perimeterx", "x-px-block", "x-sucuri-block", "x-iinfo", "x-amzn-waf-action")
_BLOCK_STATUSES = (401, 403, 406)
_DEFAULT_COOLDOWN_HOURS = 24


def _challenge_header(headers: Any) -> str | None:
    lowered = {str(k).lower(): str(v).lower() for k, v in dict(headers).items()}
    for key in _CHALLENGE_HEADERS:
        if key in lowered:
            return key
    return None


def _resolve_bots(rules: dict[str, Any] | None, include_training_bots: bool) -> tuple[dict[str, str], bool]:
    """Applies alert_profiles.rules_json to the bot roster. Returns (bots, enabled)."""
    rules = rules or {}
    if rules.get("check_ai_bots") is False or rules.get("check_ai_bot_access") is False:
        return {}, False
    include_training = bool(rules.get("check_training_bots", include_training_bots))
    bots = dict(SEARCH_AI_BOTS)
    if include_training:
        bots.update(TRAINING_BOTS)
    watched = rules.get("watched_bots") or rules.get("monitored_bots") or rules.get("alert_bots") or rules.get("bot_names")
    if isinstance(watched, (list, tuple)) and watched:
        wanted = {str(w).strip().lower() for w in watched}
        bots = {k: v for k, v in bots.items() if k.lower() in wanted}
    ignored = rules.get("ignored_bots") or []
    if isinstance(ignored, (list, tuple)):
        skip = {str(w).strip().lower() for w in ignored}
        bots = {k: v for k, v in bots.items() if k.lower() not in skip}
    return bots, True


def check_bot_access(
    domain: str,
    include_training_bots: bool = False,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Probes live homepage HTTP responses per bot UA with retries, a browser baseline and rules."""
    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    url = f"https://{clean}/"
    rules = rules or {}
    bots, enabled = _resolve_bots(rules, include_training_bots)
    cooldown_hours = int(rules.get("alert_cooldown_hours") or _DEFAULT_COOLDOWN_HOURS)

    base: dict[str, Any] = {
        "domain": clean,
        "url": url,
        "bots": {},
        "blocked_search_bots": [],
        "unverified_bots": [],
        "has_edge_block": False,
        "rules_applied": {
            "enabled": enabled,
            "check_training_bots": bool(rules.get("check_training_bots", include_training_bots)),
            "watched_bots": rules.get("watched_bots") or rules.get("monitored_bots") or rules.get("alert_bots"),
            "ignored_bots": rules.get("ignored_bots"),
            "alert_cooldown_hours": cooldown_hours,
        },
    }
    if not enabled or not bots:
        base["skipped"] = True
        base["reason"] = "rules_disable_ai_bot_checks" if not enabled else "no_watched_bots"
        return base

    unverified: list[str] = []
    blocked_search: list[str] = []

    with SafeSession(timeout=12.0) as client:
        # 1) Browser baseline: a bot-only block only counts when a normal browser loads the page.
        baseline: dict[str, Any] = {"status_code": None, "challenge_header": None, "ok": False}
        try:
            b_resp = client.get(url, headers={"User-Agent": BROWSER_UA})
            b_hdr = _challenge_header(b_resp.headers)
            baseline = {
                "status_code": b_resp.status_code,
                "challenge_header": b_hdr,
                "ok": b_resp.status_code == 200 and b_hdr is None,
            }
        except SafeHTTPError as exc:
            baseline["error"] = type(exc).__name__
        base["baseline"] = baseline

        for bot_name, ua in bots.items():
            entry: dict[str, Any] = {"status_code": None, "blocked": False, "status": "unverified", "attempts": 0}
            for attempt in range(2):
                entry["attempts"] = attempt + 1
                try:
                    resp = client.get(url, headers={"User-Agent": ua})
                except SafeHTTPError as exc:
                    entry["error"] = type(exc).__name__
                    if attempt == 0:
                        time.sleep(0.6)
                        continue
                    break  # transient failure persisted: unverified, never a confirmed block
                status = resp.status_code
                hdr = _challenge_header(resp.headers)
                entry["status_code"] = status
                entry["server"] = (resp.headers.get("server") or "")[:60]
                if hdr is not None:
                    entry.update(blocked=True, status="blocked", evidence=f"header:{hdr}")
                    break
                if status in _BLOCK_STATUSES:
                    entry["blocked_status"] = status
                    if attempt == 0:
                        time.sleep(0.6)
                        continue  # verify across retries before calling it a block
                    entry.update(blocked=True, status="blocked", evidence="status_persistent")
                    break
                if status == 429:
                    entry["rate_limited"] = True
                    if attempt == 0:
                        time.sleep(0.6)
                        continue
                    entry.update(blocked=False, status="unverified", evidence="rate_limited")
                    break
                if status >= 500:
                    if attempt == 0:
                        time.sleep(0.6)
                        continue
                    entry.update(blocked=False, status="unverified", evidence=f"http_{status}")
                    break
                entry.update(blocked=False, status="ok")
                break

            if entry["status"] == "unverified":
                unverified.append(bot_name)
            if entry["blocked"]:
                if not baseline.get("ok", False):
                    # Browser baseline is also blocked/unreachable -> not a bot-specific WAF block.
                    entry["blocked_by_baseline"] = True
                    entry["blocked"] = False
                    entry["status"] = "unverified"
                    unverified.append(bot_name)
                elif bot_name in SEARCH_AI_BOTS:
                    blocked_search.append(bot_name)
            base["bots"][bot_name] = entry

    base["blocked_search_bots"] = blocked_search
    base["unverified_bots"] = unverified
    base["has_edge_block"] = len(blocked_search) > 0
    return base
