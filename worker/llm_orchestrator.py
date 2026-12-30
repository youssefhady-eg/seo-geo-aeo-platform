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
    "tier_bot_agent": ["openai/gpt-4.1-mini", "openai/gpt-4o-mini", "google/gemini-2.5-flash-lite"],
}

_TASK_TIMEOUT_SEC: dict[str, float] = {
    "tier1_writer": 110.0,
    "tier1_vision": 110.0,
    "tier2_fast": 35.0,
    "tier_bot_agent": 20.0,
}

# Approximate blended $/1M tokens (input, output) for cost governance estimates
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-4.1-mini": (0.40, 1.60),
    "openai/gpt-4.1-nano": (0.10, 0.40),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "google/gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "openrouter/free": (0.0, 0.0),
}

_RETRYABLE_STATUSES = {429, 502, 503, 504}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _clean_uuid(value: str | None) -> str | None:
    raw = str(value or "").strip().lower()
    return raw if raw and _UUID_RE.match(raw) else None


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("Invalid integer for %s; using default %d", name, default)
        return default
    if val <= 0:
        log.warning("Non-positive value for %s; using default %d", name, default)
        return default
    return val


def _fallback_caps() -> tuple[int, int, int]:
    return (
        _env_positive_int("LLM_USER_FALLBACK_MONTHLY_CAP", 100000),
        _env_positive_int("LLM_TENANT_FALLBACK_MONTHLY_CAP", 500000),
        _env_positive_int("LLM_UNSCOPED_GLOBAL_MONTHLY_CAP", 200000),
    )


def _scoped_workflow_name(
    workflow: str,
    site_id: str | None,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> str:
    cleaned = str(workflow or "").replace("|", "_").strip() or "unknown"
    if site_id:
        return cleaned
    tid = _clean_uuid(tenant_id)
    uid = _clean_uuid(user_id)
    parts = [cleaned]
    if tid:
        parts.append(f"t:{tid}")
    if uid:
        parts.append(f"u:{uid}")
    if len(parts) == 1:
        parts.append("unscoped")
    return "|".join(parts)


def _is_openrouter_base(base_url: str) -> bool:
    return "openrouter.ai" in str(base_url or "").lower()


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


def _get_site_llm_governance(
    site_id: str | None,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> tuple[str, int, int]:
    """Returns (llm_tier, monthly_token_cap, current_month_tokens_used).

    Fails closed: no ``cap=None`` unlimited path for ordinary traffic. When ``site_id`` is
    omitted, enforces env-configurable monthly fallback caps keyed by validated actor UUIDs
    encoded in ``llm_usage_logs.workflow_name``.
    """
    user_cap, tenant_cap, global_cap = _fallback_caps()
    if not site_id:
        valid_uid = _clean_uuid(user_id)
        valid_tid = _clean_uuid(tenant_id)
        fail_cap = user_cap if valid_uid else (tenant_cap if valid_tid else global_cap)
        try:
            checks: list[tuple[int, int]] = []
            with store.transaction() as cur:
                if valid_uid:
                    cur.execute(
                        "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used "
                        "FROM llm_usage_logs "
                        "WHERE site_id IS NULL AND created_at >= date_trunc('month', NOW()) "
                        "AND workflow_name ~ ('[|]u:' || %s || '([|]|$)')",
                        (valid_uid,),
                    )
                    row = cur.fetchone()
                    checks.append((user_cap, int((row or {}).get("used") or 0)))
                if valid_tid:
                    cur.execute(
                        "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used "
                        "FROM llm_usage_logs "
                        "WHERE site_id IS NULL AND created_at >= date_trunc('month', NOW()) "
                        "AND workflow_name ~ ('[|]t:' || %s || '([|]|$)')",
                        (valid_tid,),
                    )
                    row = cur.fetchone()
                    checks.append((tenant_cap, int((row or {}).get("used") or 0)))
                if not checks:
                    cur.execute(
                        "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used "
                        "FROM llm_usage_logs "
                        "WHERE site_id IS NULL AND created_at >= date_trunc('month', NOW())",
                    )
                    row = cur.fetchone()
                    checks.append((global_cap, int((row or {}).get("used") or 0)))
            for cap_val, used_val in checks:
                if used_val >= cap_val:
                    return "free", cap_val, used_val
            # Return the tightest remaining headroom (ties preserve user-first ordering).
            best_cap, best_used = min(checks, key=lambda pair: pair[0] - pair[1])
            return "free", best_cap, best_used
        except Exception as exc:
            log.error("Could not check unscoped LLM fallback budget: %s — failing closed", type(exc).__name__)
            return "free", fail_cap, fail_cap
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
                safe_cap = _safe_default_token_cap()
                return "free", safe_cap, safe_cap
            cur.execute(
                "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS used "
                "FROM llm_usage_logs "
                "WHERE site_id = %s::uuid AND created_at >= date_trunc('month', NOW())",
                (site_id,),
            )
            used_row = cur.fetchone()
            cap_val = int(site_row["monthly_token_cap"]) if site_row["monthly_token_cap"] is not None else _safe_default_token_cap()
            return (
                str(site_row["llm_tier"] or "free"),
                cap_val,
                int(used_row["used"] or 0) if used_row else 0,
            )
    except Exception as exc:
        log.error("Could not check site LLM budget for %s: %s — failing closed with safe default cap", site_id, type(exc).__name__)
        safe_cap = _safe_default_token_cap()
        return "free", safe_cap, safe_cap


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


def _resolve_chain(
    task: str,
    json_mode: bool = False,
    allow_free: bool = True,
    base_url: str | None = None,
) -> list[str]:
    profiles = _load_profiles()
    base_chain = list(profiles.get(task) or profiles["tier2_fast"])
    llm_mode = (os.environ.get("LLM_MODE") or "free").strip().lower()
    free_model = (os.environ.get("LLM_FREE_MODEL") or "openrouter/free").strip()
    effective_base = (
        base_url if base_url is not None else (os.environ.get("LLM_API_BASE_URL") or "https://openrouter.ai/api/v1")
    )
    is_openrouter = _is_openrouter_base(effective_base)

    if not is_openrouter:
        # Never inject openrouter/free or LLM_FREE_MODEL onto non-OpenRouter endpoints (e.g. Gemini).
        if not allow_free:
            filtered = [m for m in base_chain if m != "openrouter/free" and ":free" not in m]
            if not filtered:
                raise LLMOrchestratorError("No eligible models configured for tool calling")
            return filtered
        return base_chain

    if not allow_free:
        filtered = [m for m in base_chain if m not in {free_model, "openrouter/free"} and ":free" not in m]
        if not filtered:
            raise LLMOrchestratorError("No eligible models configured for tool calling")
        return filtered

    if task in ("tier1_vision", "tier_bot_agent"):
        # Vision needs multimodality and tool calling needs reliable function-calling models;
        # a free text model is not a usable automatic fallback.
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


def _resolve_tenant_id_for_site(site_id: str | None, tenant_id: str | None = None) -> str | None:
    if tenant_id:
        return _clean_uuid(tenant_id)
    sid = _clean_uuid(site_id)
    if not sid:
        return None
    try:
        with store.transaction() as cur:
            cur.execute("SELECT tenant_id::text AS tenant_id FROM sites WHERE site_id = %s::uuid LIMIT 1", (sid,))
            row = cur.fetchone()
            return _clean_uuid(row["tenant_id"]) if row else None
    except Exception:
        return None


def _execute_completion(
    *,
    task: str,
    messages: list[dict[str, Any]],
    site_id: str | None,
    workflow: str,
    temperature: float,
    max_tokens: int,
    json_mode: bool,
    tool_mode: bool,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] = "auto",
    parallel_tool_calls: bool = False,
    tenant_id: str | None = None,
    user_id: str | None = None,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Shared governance, failover, HTTP, usage logging and response parsing loop."""
    api_key = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
    if not api_key or api_key.upper().startswith("CHANGE_ME"):
        raise LLMOrchestratorError("OPENROUTER_API_KEY / LLM_API_KEY is not configured")

    base_url = (os.environ.get("LLM_API_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/")
    if api_key.startswith("sk-or-") and "openrouter.ai" not in base_url:
        base_url = "https://openrouter.ai/api/v1"
    logged_workflow = _scoped_workflow_name(workflow, site_id, tenant_id, user_id)
    try:
        site_tier, cap, used = _get_site_llm_governance(site_id, tenant_id=tenant_id, user_id=user_id)
    except TypeError:
        site_tier, cap, used = _get_site_llm_governance(site_id)
    if cap is not None and used >= cap:
        _log_usage(
            site_id=site_id,
            workflow_name=logged_workflow,
            task_profile=task,
            model_used="budget_guard",
            fallback_used=False,
            prompt_tokens=0,
            completion_tokens=0,
            estimated_cost_usd=0.0,
            latency_ms=0,
            status="budget_exceeded",
        )
        if site_id:
            try:
                from worker import provenance

                tid = _resolve_tenant_id_for_site(site_id, tenant_id)
                if tid:
                    provenance.upsert_data_gap(
                        tenant_id=tid,
                        site_id=site_id,
                        source_key="llm_api",
                        gap_code="llm_budget_exceeded",
                        severity="warning",
                        message=f"Monthly LLM token cap exceeded for task {task}.",
                    )
            except Exception:
                pass
        raise TokenCapExceededError("monthly_token_cap_exceeded")

    chain = _resolve_chain(task, json_mode=json_mode, allow_free=not tool_mode, base_url=base_url)
    intended_primary = _intended_primary(task)
    last_err = "no models in chain"
    t0 = time.monotonic()
    call_deadline = (t0 + max(0.0, float(timeout_sec))) if timeout_sec is not None else None

    # A single-model profile still gets one immediate retry on transient upstream failures
    # (503/429/timeout) before surfacing an outage to the user.
    attempt_chain = list(chain)
    if len(attempt_chain) == 1:
        attempt_chain.append(attempt_chain[0])

    for idx, model in enumerate(attempt_chain):
        remaining = (call_deadline - time.monotonic()) if call_deadline is not None else None
        if remaining is not None and remaining < 1.0:
            last_err = "deadline exceeded"
            break
        # Telemetry must flag "answered by something other than the configured primary",
        # including a free-first downgrade at attempt 0.
        fallback_used = model != intended_primary
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode and not tool_mode and model != "openrouter/free":
            payload["response_format"] = {"type": "json_object"}
        if tool_mode and tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
            if tool_choice != "none":
                payload["parallel_tool_calls"] = bool(parallel_tool_calls)

        attempt_start = time.monotonic()
        base_timeout = _TASK_TIMEOUT_SEC.get(task, 60.0)
        attempt_timeout = min(base_timeout, remaining) if remaining is not None else base_timeout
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
                last_err = f"{model}: HTTP {resp.status_code}"
                log.warning("LLM error (%s): %s -> trying next model", last_err, (resp.text or "")[:400])
                continue

            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            raw_message_content = message.get("content")
            content = "" if raw_message_content is None else str(raw_message_content)
            finish_reason = str(choice.get("finish_reason") or "")

            tool_calls: list[dict[str, Any]] = []
            if tool_mode:
                raw_tool_calls = message.get("tool_calls")
                if isinstance(raw_tool_calls, list):
                    tool_calls = [dict(tc) for tc in raw_tool_calls if isinstance(tc, dict)]
                if not content.strip() and not tool_calls:
                    last_err = f"{model}: empty content and tool_calls"
                    log.warning("LLM empty content/tool_calls (%s) -> trying next model", model)
                    continue
            else:
                if not content.strip():
                    last_err = f"{model}: empty content"
                    log.warning("LLM empty content (%s) -> trying next model", model)
                    continue
                if json_mode:
                    content = _repair_json(content)

            usage_obj = data.get("usage") or {}
            prompt_tokens = int(usage_obj.get("prompt_tokens") or 0)
            completion_tokens = int(usage_obj.get("completion_tokens") or 0)
            total_tokens = int(usage_obj.get("total_tokens") or (prompt_tokens + completion_tokens))
            latency_ms = int((time.monotonic() - attempt_start) * 1000)
            est_cost = _estimate_cost_usd(model, prompt_tokens, completion_tokens)

            _log_usage(
                site_id=site_id,
                workflow_name=logged_workflow,
                task_profile=task,
                model_used=model,
                fallback_used=fallback_used,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                estimated_cost_usd=est_cost,
                latency_ms=latency_ms,
                status="ok",
            )
            if site_id:
                try:
                    from worker import provenance

                    provenance.resolve_data_gap(site_id=site_id, source_key="llm_api", gap_code="llm_budget_exceeded")
                except Exception:
                    pass
            if tool_mode:
                assistant_message: dict[str, Any] = dict(message) if isinstance(message, dict) else {}
                assistant_message["role"] = "assistant"
                assistant_message["content"] = None if (raw_message_content is None and tool_calls) else content
                if tool_calls:
                    assistant_message["tool_calls"] = tool_calls
                else:
                    assistant_message.pop("tool_calls", None)
                return {
                    "content": content,
                    "tool_calls": tool_calls,
                    "finish_reason": finish_reason,
                    "assistant_message": assistant_message,
                    "model_used": model,
                    "fallback_used": fallback_used,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "latency_ms": latency_ms,
                }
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
        workflow_name=logged_workflow,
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


def complete(
    *,
    task: str = "tier2_fast",
    messages: list[dict[str, Any]],
    site_id: str | None = None,
    workflow: str = "unknown",
    temperature: float = 0.3,
    max_tokens: int = 2000,
    json_mode: bool = False,
    tenant_id: str | None = None,
    user_id: str | None = None,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Executes an LLM completion with pre-flight budget governance, fallback failover, JSON repair & telemetry."""
    return _execute_completion(
        task=task,
        messages=messages,
        site_id=site_id,
        workflow=workflow,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=json_mode,
        tool_mode=False,
        tenant_id=tenant_id,
        user_id=user_id,
        timeout_sec=timeout_sec,
    )


def complete_with_tools(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    tool_choice: str | dict[str, Any] = "auto",
    task: str = "tier_bot_agent",
    workflow: str = "wf09_bot_agent",
    site_id: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 800,
    parallel_tool_calls: bool = False,
    tenant_id: str | None = None,
    user_id: str | None = None,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Executes a bounded tool-capable completion using the shared governance/failover loop."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    if not isinstance(tools, list):
        raise ValueError("tools must be a list")
    return _execute_completion(
        task=task,
        messages=messages,
        site_id=site_id,
        workflow=workflow,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=False,
        tool_mode=True,
        tools=tools,
        tool_choice=tool_choice,
        parallel_tool_calls=parallel_tool_calls,
        tenant_id=tenant_id,
        user_id=user_id,
        timeout_sec=timeout_sec,
    )
