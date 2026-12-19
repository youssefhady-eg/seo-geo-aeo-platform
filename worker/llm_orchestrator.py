"""Centralized multi-tenant LLM Model Orchestrator with tier routing, fallback chains, budget governance & telemetry."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

import httpx

from worker import store

log = logging.getLogger("worker.llm_orchestrator")

# Default task profiles (overridable via LLM_PROFILES_JSON env var)
DEFAULT_PROFILES: dict[str, list[str]] = {
    "tier1_writer": ["openai/gpt-4.1-mini", "openai/gpt-4o-mini", "google/gemini-2.5-flash-lite", "openrouter/free"],
    "tier1_vision": ["openai/gpt-4.1-mini", "openai/gpt-4o-mini", "google/gemini-2.5-flash-lite"],
    "tier2_fast": ["openai/gpt-4.1-nano", "google/gemini-2.5-flash-lite", "openai/gpt-4o-mini", "openrouter/free"],
}

_TASK_TIMEOUT_SEC: dict[str, float] = {
    "tier1_writer": 110.0,
    "tier1_vision": 110.0,
    "tier2_fast": 35.0,
}

# Approximate blended $/1M tokens (input, output) for cost governance estimates
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-4.1-mini": (0.40, 1.60),
    "openai/gpt-4.1-nano": (0.10, 0.40),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "google/gemini-2.5-flash-lite": (0.10, 0.40),
    "openrouter/free": (0.0, 0.0),
}

_RETRYABLE_STATUSES = {429, 502, 503, 504}


class TokenCapExceededError(Exception):
    """Raised when a site has exceeded its monthly_token_cap."""


class LLMOrchestratorError(Exception):
    """Raised when all models in the fallback chain fail."""


def _load_profiles() -> dict[str, list[str]]:
    profiles = {k: list(v) for k, v in DEFAULT_PROFILES.items()}
    raw = (os.environ.get("LLM_PROFILES_JSON") or "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                for k, v in override.items():
                    if isinstance(v, list) and v:
                        profiles[str(k)] = [str(m) for m in v]
        except Exception as exc:
            log.warning("Invalid LLM_PROFILES_JSON ignored: %s", exc)
    return profiles


def _estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    if ":free" in model or model == "openrouter/free":
        return 0.0
    in_rate, out_rate = _MODEL_PRICING_PER_1M.get(model, (0.25, 0.75))
    return round((prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0, 6)


def _safe_default_token_cap() -> int:
    """Fail-closed monthly token cap used whenever governance cannot be verified."""
    raw = os.environ.get("LLM_SAFE_DEFAULT_CAP", "200000")
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        cap = 200000
    return cap if cap > 0 else 200000


def _get_site_llm_governance(site_id: str | None) -> tuple[str, int | None, int]:
    """Returns (llm_tier, monthly_token_cap, current_month_tokens_used).

    Fails closed: if the governance query errors or the site row is missing, the caller still gets
    a finite safe default cap instead of ``cap=None`` (which would mean unlimited spend).
    """
    if not site_id:
        return "free", None, 0
    try:
        with store.transaction() as cur:
            cur.execute(
                "SELECT COALESCE(llm_tier, 'free') AS llm_tier, monthly_token_cap "
                "FROM sites WHERE site_id = %s::uuid",
                (site_id,),
            )
            site_row = cur.fetchone()
            if not site_row:
                log.error("LLM governance: unknown site %s — failing closed with safe default cap", site_id)
                return "free", _safe_default_token_cap(), 0
            cur.execute(
                "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used "
                "FROM llm_usage_logs "
                "WHERE site_id = %s::uuid AND created_at >= date_trunc('month', NOW())",
                (site_id,),
            )
            used_row = cur.fetchone()
            return (
                str(site_row["llm_tier"] or "free"),
                int(site_row["monthly_token_cap"]) if site_row["monthly_token_cap"] is not None else None,
                int(used_row["used"] or 0) if used_row else 0,
            )
    except Exception as exc:
        log.error("Could not check site LLM budget for %s: %s — failing closed with safe default cap", site_id, exc)
        return "free", _safe_default_token_cap(), 0


def _log_usage(
    *,
    site_id: str | None,
    workflow_name: str,
    task_profile: str,
    model_used: str,
    fallback_used: bool,
    prompt_tokens: int,
    completion_tokens: int,
    estimated_cost_usd: float,
    latency_ms: int,
    status: str,
) -> None:
    try:
        with store.transaction() as cur:
            cur.execute(
                "INSERT INTO llm_usage_logs "
                "(site_id, workflow_name, task_profile, model_used, fallback_used, "
                "prompt_tokens, completion_tokens, estimated_cost_usd, latency_ms, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    site_id,
                    workflow_name,
                    task_profile,
                    model_used,
                    fallback_used,
                    prompt_tokens,
                    completion_tokens,
                    estimated_cost_usd,
                    latency_ms,
                    status,
                ),
            )
            if site_id and (prompt_tokens + completion_tokens) > 0:
                cur.execute(
                    "UPDATE sites SET tokens_used_current_month = tokens_used_current_month + %s "
                    "WHERE site_id = %s::uuid",
                    (prompt_tokens + completion_tokens, site_id),
                )
    except Exception as exc:
        log.warning("Failed to persist llm_usage_logs row: %s", exc)


def _repair_json(raw: str) -> str:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    # Try direct parse first (and strict=False for unescaped control chars/newlines)
    for strict in (True, False):
        try:
            obj = json.loads(cleaned, strict=strict)
            return json.dumps(obj, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    # Extract outermost {...} or [...]
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
    if m:
        candidate = m.group(1)
        for strict in (True, False):
            try:
                obj = json.loads(candidate, strict=strict)
                return json.dumps(obj, ensure_ascii=False)
            except json.JSONDecodeError:
                pass
    raise ValueError("LLM output is not valid JSON")


def _resolve_chain(task: str, json_mode: bool = False) -> list[str]:
    profiles = _load_profiles()
    base_chain = list(profiles.get(task) or profiles["tier2_fast"])
    llm_mode = (os.environ.get("LLM_MODE") or "free").strip().lower()
    free_model = (os.environ.get("LLM_FREE_MODEL") or "openrouter/free").strip()

    if task == "tier1_vision":
        # Vision needs a multimodal model; a free text model is not a usable fallback.
        return base_chain

    # Keep the free model as the last-resort safety net, never ahead of a paid primary.
    chain = [m for m in base_chain if m != free_model]
    if free_model:
        chain.append(free_model)

    # Free-first is an explicit deployment mode (LLM_MODE=free) and only for prose calls;
    # structured JSON calls stay on the reliable primary to avoid failover latency.
    if llm_mode == "free" and not json_mode:
        return [free_model] + [m for m in chain if m != free_model]
    return chain


def _intended_primary(task: str) -> str:
    """First-choice model configured for this task, regardless of free-first mode."""
    profiles = _load_profiles()
    return (profiles.get(task) or profiles["tier2_fast"])[0]


def complete(
    *,
    task: str = "tier2_fast",
    messages: list[dict[str, Any]],
    site_id: str | None = None,
    workflow: str = "unknown",
    temperature: float = 0.3,
    max_tokens: int = 2000,
    json_mode: bool = False,
) -> dict[str, Any]:
    """Executes an LLM completion with pre-flight budget governance, fallback failover, JSON repair & telemetry."""
    api_key = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    if not api_key or api_key.upper().startswith("CHANGE_ME"):
        raise LLMOrchestratorError("OPENROUTER_API_KEY / LLM_API_KEY is not configured")

    base_url = (os.environ.get("LLM_API_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
    if api_key.startswith("sk-or-") and "openrouter.ai" not in base_url:
        base_url = "https://openrouter.ai/api/v1"
    site_tier, cap, used = _get_site_llm_governance(site_id)
    if cap is not None and used >= cap:
        _log_usage(
            site_id=site_id,
            workflow_name=workflow,
            task_profile=task,
            model_used="budget_guard",
            fallback_used=False,
            prompt_tokens=0,
            completion_tokens=0,
            estimated_cost_usd=0.0,
            latency_ms=0,
            status="budget_exceeded",
        )
        raise TokenCapExceededError("monthly_token_cap_exceeded")

    chain = _resolve_chain(task, json_mode=json_mode)
    intended_primary = _intended_primary(task)
    last_err = "no models in chain"
    t0 = time.monotonic()

    for idx, model in enumerate(chain):
        # Telemetry must flag "answered by something other than the configured primary",
        # including a free-first downgrade at attempt 0.
        fallback_used = model != intended_primary
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode and model != "openrouter/free":
            payload["response_format"] = {"type": "json_object"}

        attempt_start = time.monotonic()
        attempt_timeout = _TASK_TIMEOUT_SEC.get(task, 60.0)
        try:
            with httpx.Client(timeout=attempt_timeout) as client:
                resp = client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
            if resp.status_code in _RETRYABLE_STATUSES:
                last_err = f"{model}: HTTP {resp.status_code}"
                log.warning("LLM failover triggered (%s) -> trying next model", last_err)
                continue
            if resp.status_code >= 400:
                last_err = f"{model}: HTTP {resp.status_code} {resp.text[:160]}"
                log.warning("LLM error (%s) -> trying next model", last_err)
                continue

            data = resp.json()
            raw_content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            if not raw_content:
                last_err = f"{model}: empty content"
                log.warning("LLM empty content (%s) -> trying next model", model)
                continue
            content = _repair_json(raw_content) if json_mode else raw_content

            usage_obj = data.get("usage") or {}
            prompt_tokens = int(usage_obj.get("prompt_tokens") or 0)
            completion_tokens = int(usage_obj.get("completion_tokens") or 0)
            total_tokens = int(usage_obj.get("total_tokens") or (prompt_tokens + completion_tokens))
            latency_ms = int((time.monotonic() - attempt_start) * 1000)
            est_cost = _estimate_cost_usd(model, prompt_tokens, completion_tokens)

            _log_usage(
                site_id=site_id,
                workflow_name=workflow,
                task_profile=task,
                model_used=model,
                fallback_used=fallback_used,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated_cost_usd=est_cost,
                latency_ms=latency_ms,
                status="ok",
            )
            return {
                "content": content,
                "model_used": model,
                "fallback_used": fallback_used,
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "estimated_cost_usd": est_cost,
                    "latency_ms": latency_ms,
                },
            }
        except (httpx.TimeoutException, httpx.HTTPError, ValueError, json.JSONDecodeError) as exc:
            last_err = f"{model}: {type(exc).__name__}: {exc}"
            log.warning("LLM attempt failed (%s) -> trying next model", last_err)
            continue

    total_ms = int((time.monotonic() - t0) * 1000)
    _log_usage(
        site_id=site_id,
        workflow_name=workflow,
        task_profile=task,
        model_used=chain[-1] if chain else "none",
        fallback_used=(chain[-1] != intended_primary) if chain else False,
        prompt_tokens=0,
        completion_tokens=0,
        estimated_cost_usd=0.0,
        latency_ms=total_ms,
        status="error",
    )
    raise LLMOrchestratorError(f"All models failed: {last_err}")
