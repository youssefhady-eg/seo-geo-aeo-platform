# Batch 11.1 — Hardening & Regression Test Specification

- **Status:** Approved for Implementation (with user decisions recorded in Section 3 & Section 9)
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Dirty working tree atop `HEAD` `399cda6` (`fix(bot,batch10.6): tighten conversational vs clarify_site boundary, track last_reply_meta, make meta replies coherent`)
- **Scope:** Hardening fixes and regression tests only. **Zero Phase B feature work.**

---

## 1. Executive Summary & Non-Goals

Phase A audited the dirty Batch 11 working tree (bounded tool-calling agent in `worker/bot/agent.py`, Crawl4AI JS-rendering fallback in `worker/crawl4ai_client.py`, and WF03 Telegram delivery fixes in `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json`). All 5 zero-context Goldfish reviewers returned `NOT READY`.

Batch 11.1 closes every blocking and critical major defect found in Phase A, restores dropped regression coverage from the deleted Batch 10.4–10.6 test files where the underlying behavior still applies, purges real client fixtures and destructive live-session `DELETE` statements from `tests/test_bot_batch10_2.py`, and makes the working tree safe to review and commit **before** any Phase B feature batch begins.

### Explicit Non-Goals (Out of Scope)

- **No `infra/docker-compose.yml` edits:** Docker network/egress isolation for `seo_crawl4ai` and raising `seo_worker` memory limits are deferred to a separate infrastructure spec.
- **No `db/migrations/*` edits:** Zero schema migrations are added in Batch 11.1. Separate `rendered_*` columns on `site_brain_items` belong in Phase B #1 with an approved migration. Tenant/user attribution for `site_id=None` LLM calls uses `llm_usage_logs.workflow_name` encoding (Section 4, WS-8) so no migration is required.
- **No `infra/.env` edits:** No secrets or environment files are modified or printed.
- **No tunnel repair:** The expired/rotated `trycloudflare.com` quick-tunnel DNS failure is out of scope for Batch 11.1.
- **No Phase B features:** No data provenance/quota tables, no backlink index, no GSC/SearXNG rank worker, no render queue, no Clarity/axe-core/RUM, and no GEO probe changes.
- **No pre-existing unrelated test debt fixes:** The 2 pre-existing `test_sync.py` adapter-contract failures, `test_audit.py` mock DNS issue (except adding `render_fn` / skipping live `render_url` when `transport` is passed), `test_ssrf_round3.py` exact-dict assertion, and `test_workflows.py` WF10/WF06/guide drift remain out of scope unless directly touched by Batch 11.1.

---

## 2. Problem Statement & Current State

### 2.1 Current Working Tree (atop `HEAD` `399cda6`)

- **13 tracked modified/deleted files:** `adapters/shared/openaeo_site_check.py`, `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json`, `tests/test_bot_batch10_2.py`, deleted `tests/test_bot_batch10_4.py` / `10_5.py` / `10_6.py`, `worker/app.py`, `worker/audit.py`, `worker/bot/composer.py`, `worker/bot/models.py`, `worker/bot/service.py`, `worker/bot/state.py`, `worker/llm_orchestrator.py`.
- **4 untracked files:** `worker/bot/agent.py`, `worker/crawl4ai_client.py`, `tests/test_bot_batch11_agent.py`, `tests/test_js_rendering.py`.

### 2.2 Live Runtime Constraints

| Constraint | Value / Detail |
|---|---|
| LLM endpoint | `LLM_API_BASE_URL` points to Google Gemini OpenAI-compatible API (`generativelanguage.googleapis.com/v1beta/openai`). `OPENROUTER_API_KEY` is empty; `LLM_API_KEY` is set. `LLM_PROFILES_JSON` maps `tier_bot_agent`, `tier2_fast`, `tier1_writer`, and `tier1_vision` to `gemini-3.5-flash-lite`. |
| `llm_usage_logs` schema (`db/migrations/012_llm_orchestrator.sql`) | Columns: `id`, `site_id` (nullable UUID FK), `workflow_name`, `task_profile`, `model_used`, `fallback_used`, `prompt_tokens`, `completion_tokens`, `estimated_cost_usd`, `latency_ms`, `status`, `created_at`. No `tenant_id` or `user_id` columns. |
| `bot_sessions` (`db/migrations/018_bot_state.sql`) | Keyed on `(chat_id, telegram_user_id)`; stores `mode`, `step`, `payload` (JSONB incl. `recent_turns` and `last_context_meta`), `last_site_id`, `last_site_at`, `updated_at`. |
| `telegram_onboarding_state` | Keyed on `chat_id` only (`mode`, `step`, `payload`, `updated_at`). |
| Timeouts & concurrency | WF02 `/sync`: `300s`. WF03 `/audit/aeo`: `90s` (`retryOnFail: true, maxTries: 2`, no batching). WF09 `/bot/handle`: `45s`. `/audit/openaeo` subprocess: `60s`. `seo_crawl4ai`: `MAX_CONCURRENT_TASKS=2`. `seo_worker`: `512M` RAM limit. |
| Validation baseline | 18 stdlib `unittest` suites: 253 tests, 63 skipped, 0 failures (but with major untested/tautological gaps). `node` harnesses: 29/29 pass. |

### 2.3 Phase A Blocking Defects Targeted by Batch 11.1

1. Unknown LLM tool name crashes `worker/bot/agent.py` with `AttributeError`.
2. Plaintext CMS/OAuth credentials typed during `/addsite` are stored in `bot_sessions.payload->'recent_turns'` and transmitted to external LLMs on the next free-text turn.
3. `worker/crawl4ai_client.py` has no SSRF/public-IP validation, no `final_url` same-site validation, no response byte cap, no non-2xx/challenge-page rejection, and a `page_timeout == httpx timeout` self-DoS retry bug.
4. `adapters/shared/openaeo_site_check.py:893` suppresses the raw-HTML pricing AEO problem whenever JS rendering finds prices (violating raw-HTML AEO preservation and inflating `aeo_surface_score` by +8). Also forces `CRAWL4AI_API_TOKEN` into `_SUBPROCESS_ENV_KEYS` and breaks the stdlib-only script contract.
5. `worker/app.py:_enrich_custom_sync_items` silently overwrites raw `site_brain_items` fields (`body_text`, `title`, `meta_description`, `json_ld`) with no provenance AND has an uncapped retry loop (up to 160 pages × 61s) when Crawl4AI fails or pages stay thin.
6. `worker/bot/composer.py` and `worker/bot/repo.py` mislabel Lighthouse **lab** CLS (and fallback `lab.inp_ms`) as **CrUX field** data, ignore `psi_status` / `crux_no_data`, use conflicting severity bands vs WF03, and return all-`None` CWV in `site_fact_summary` for `search_cwv_metrics` rows.
7. `worker/llm_orchestrator.py:_resolve_chain` injects `openrouter/free` into Google Gemini chains (confirmed: 5 live `error` rows in `llm_usage_logs`) and empties the chain if `LLM_FREE_MODEL` matches a Gemini model under `allow_free=False`.
8. `worker/bot/agent.py` passes `site_id=None` on every step (`cap=None` unlimited spend, invisible in `/status`) and does not enforce `TOTAL_BUDGET_SECONDS` (35s) inside `complete_with_tools`, while holding a Postgres transaction open across external LLM calls.
9. `viewer` RBAC accounts can invoke `/addsite`, `/editsite` (any tenant domain), `/sync`, `/cro`, `/report`, `add_sub`, and free-text LLM calls; `telegram_onboarding_state` lacks group-chat owner verification.
10. `worker/bot/agent.py` has zero code-level grounding checks on LLM prose while `site_fact_summary` omits actual measured prices, finding titles/severities, and `health_data`; `composer.render_chunks` strips `LRI`/`PDI` isolates emitted by `code_chip()`.
11. `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json` still has `n/ams` on `psiStatus !== 'ok'`, `N/Ams` on null `m.lcp`, unescaped `lab & field`, unsafe newline chunking, fragile `$input.all()` loop in `Expand Telegram Chunks`, missing `chat_id` guard, unbatched `/audit/aeo`, and substring `LIKE` tenant-unscoped `Load Active Sites`.
12. `tests/test_bot_batch10_2.py` hardcodes real client domains/aliases/live owner Telegram ID and executes `DELETE FROM bot_sessions` / `telegram_onboarding_state` for live `OWNER_CHAT=6473789279`. Deleting `test_bot_batch10_4/5/6.py` dropped all coverage of active `state.py` history, `site_pick` -> `run_agent`, `render_site_fact_card` (`health`/AR parity), and HTML/BiDi checks.

---

## 3. Locked User Decisions

These decisions are authoritative for Batch 11.1 and recorded here for durability:

1. **Site Brain:** Do **NOT** overwrite raw `body_text`, `title`, `meta_description`, or `json_ld` in Batch 11.1. Keep rendered evidence in audit responses only. Add separate rendered columns in Phase B #1 with an approved migration.
2. **`viewer` role:** Strictly read-only. Allow **ONLY** `/help`, `/sites`, `/health`, `/status`, `/queue`, `/pending`. **`/cancel` is REMOVED** from the viewer allowlist (mutates onboarding/session state). Block ALL callback actions (including `confirm_cancel` and `site_pick` for non-allowed commands), free-text LLM requests, `/cancel`, `/audit`, `/discover`, `/cro`, `/report`, `/optimize`, `/research`, `/sync`, `/addsite`, `/editsite`, `add_sub`, approvals, undo, reject, and draft actions. Tests must prove blocked viewer actions make **zero LLM calls** and perform **zero DB writes**.
3. **`site_id=None` LLM budget:** No unlimited (`cap=None`) path for ordinary bot traffic. Resolve active `site_id` when known; otherwise apply env-configurable positive-integer monthly fallback caps (`LLM_USER_FALLBACK_MONTHLY_CAP=100000`, `LLM_TENANT_FALLBACK_MONTHLY_CAP=500000`, `LLM_UNSCOPED_GLOBAL_MONTHLY_CAP=200000`), fail closed on DB/governance errors, encode `|t:<uuid>|u:<uuid>` in `llm_usage_logs.workflow_name` (`TEXT` in migration `012`) with UUID validation and `|` stripping, sum ALL `site_id IS NULL` rows for the global cap, and surface unscoped tokens + applicable fallback cap in `/status`.
4. **Legacy `compose_qa_reply` + `ActionPlanDraft`:** Keep for Batch 11.1 only to minimize the hardening diff; mark `# DEPRECATED` in code comments; add zero new production callers; ensure all production paths use the Batch 11.1 agent/grounded composer path; delete in a separate cleanup after 11.1 is green.
5. **`LLM_FREE_MODEL`:** Confirmed **NOT** a Gemini fallback model. Keep existing `.env` value unchanged. On non-OpenRouter endpoints, `_resolve_chain` must never inject `LLM_FREE_MODEL` or `openrouter/free`, and `allow_free=False` must not empty a Gemini chain. Test with the real Google base URL shape (`https://generativelanguage.googleapis.com/v1beta/openai`), and run one read-only tool-calling smoke check during rollout inspecting `llm_usage_logs` for model/status only.
6. **Crawl4AI security:** Implement Python-side SSRF/public-IP/redirect/final-host/challenge/byte-cap/time-budget protections in Batch 11.1. Do **NOT** touch `infra/docker-compose.yml` for network isolation in this batch; handle that in a separate infra spec.
7. **Tunnel failure:** Out of scope for Batch 11.1; do not block on it.

---

## 4. Proposed Changes (11 Workstreams)

### WS-1 — Agent Unknown-Tool Crash, Loop Hardening & Grounding Guardrails
**Files:** `worker/bot/agent.py`, `worker/bot/composer.py`

1. **Fix unknown-tool crash (`worker/bot/agent.py:395`):**
   - Change `return _tool_error("unknown_tool")` to `return _tool_error("unknown_tool"), None`.
2. **Catch tool execution exceptions (`worker/bot/agent.py:613`):**
   - Wrap `_execute_tool(...)` in `try/except Exception as exc:`; log `log.warning("agent tool %s failed: %s", name, type(exc).__name__)` (no secrets/payload dumps) and return `tool_result = _tool_error("tool_execution_failed")`, `short_response = None`.
3. **Fix tool-loop bounds & telemetry (`worker/bot/agent.py:20-25, 534-634`):**
   - Add `MAX_TOOL_CALLS_PER_STEP = 4` and `MAX_INPUT_CHARS = 2000`. Truncate `clean` to `MAX_INPUT_CHARS` before appending to `messages` (`agent.py:503`).
   - Only slice/execute up to `MAX_TOOL_CALLS_PER_STEP` tool calls per step; check `time.monotonic() >= deadline` inside the `for call in tool_calls:` loop.
   - Update `had_site_tool = True`, append to `requested_sections`, and update `prices_found` (only when `"prices"` was requested in that call) **only after** `_execute_tool` returns a dict with `tool_result.get("ok") is True` for `name == "get_site_data"` (never on `site_not_permitted`, `invalid_sections`, or `tool_execution_failed`).
   - If a later tool call short-circuits (`short_response is not None`), clear `locked_cards`, reset `had_site_tool = False`, and clear `requested_sections` before calling `finish_response(short_response)` so `telemetry["locked_facts_attached"]` and `telemetry["intent"]` stay accurate.
   - Set `fallback_used = True` on **every** path that returns `_outage_text(language)` (lines 564–566, 573–575, 633–634).
   - On the final step (`steps == MAX_STEPS`) after prior tool calls and remaining time `>= 2.0s`, pass `tool_choice="none"` (and omit `parallel_tool_calls`, per WS-7) so the LLM synthesizes a final text reply instead of looping into `_outage_text`. If `MAX_STEPS` or deadline is exhausted with no `locked_cards` and no LLM error, return a distinct localized step/time-limit message (`"لم أستطع إكمال الطلب في الوقت المحدد، جرّب سؤالاً أبسط أو أمر مباشر مثل /health."` / `"I couldn't finish this in time. Try a shorter question or a direct command like /health."`) with `telemetry["fallback_used"] = True` and `telemetry["fallback_reason"] = "budget_exhausted"`.
   - Remove unused `llm_failed` variable and unused `record_only` parameter on `finish_response`.
4. **Fix Markdown stripping (`worker/bot/agent.py:54`):**
   - Delete `value = re.sub(r"#{1,6}\s*", "", value)`. Line 53 (`_HEADING_RE`) already strips headings at line start; deleting line 54 preserves `#1`, `#root`, `#pricing`, and `C#`.
5. **Fix empty picker prompt (`worker/bot/agent.py:331-335`):**
   - Compute `prompt_html = _format_agent_html(prompt[:500], domains, allowed_commands)` and fall back to `"اختر موقعاً مسموحاً:"` / `"Choose a permitted site:"` if `not prompt_html.strip()`.
6. **Defensive `chosen_site` check & picker-loop prevention (`worker/bot/agent.py:517-525`):**
   - Validate `chosen_site` via `verified = _pick_site(permitted, str(chosen_site.get("site_id") or ""))` instead of trusting it raw. If `verified is None`, leave `active_site` as resolved from DB `active_last` (still RBAC-checked via `_pick_site`).
   - Omit `show_site_picker` from `_tool_definitions(include_picker=verified is None)` when a site was just picked.
7. **Expand `composer.site_fact_summary` (`worker/bot/composer.py:824-855`, `worker/bot/agent.py:293, 303-316`):**
   - New signature: `site_fact_summary(ctx, sections, lang="en", health_data=None) -> dict[str, Any]`.
   - Always include: `sections`, `js_shell_suspected`, `prices_found`, `findings_count`, `cwv` (from shared `_extract_cwv_snapshot`, WS-6), `cwv_lab`, `cwv_crux` (kept for compatibility), `telemetry_status`.
   - Conditionally include compact measured facts (bounded, no raw HTML blobs):
     - If `"prices"` in `requested`: `prices: [{"title": str(it.get("title") or "")[:80], "prices": [str(p) for p in (it.get("prices") or [])[:8]]} for it in (context.get("pricing_items") or [])[:6]]` (empty list when unreadable/absent).
     - If `"issues"` in `requested`: `findings: [{"severity": "P0"|"P1"|"P2", "title": str[:140]}][:8]`.
     - If `"health"` in `requested` and `isinstance(health_data, dict)`: pull from nested `h = health_data.get("health") if isinstance(health_data.get("health"), dict) else {}` and emit `health: {"unified_score": h.get("unified_score"), "unified_grade": h.get("unified_grade"), "coverage_pct": h.get("coverage_pct"), "blockers": [str(b)[:160] for b in (h.get("blockers") or [])[:6]]}`.
   - In `agent.py:293` (`if not fresh_sections:`): pass `health_data=correlate.compute_site_health(site_id=site_id) if "health" in requested else None` (never reference an unassigned variable). In `agent.py:308`: pass `health_data=health_data`.
8. **Deterministic prose grounding check (`worker/bot/agent.py:571-584`):**
   - Add `_guard_agent_framing(raw_text, *, language, locked_cards, requested_sections, prices_found, permitted) -> tuple[str, str | None]`, executed on raw stripped LLM `content` **before** `_format_agent_html(...)` (so `LRI`/`PDI` and `<code>` chips are never mangled or falsely matched).
   - Use strict currency-amount regex `_MONEY_CLAIM_RE` (currency symbol/code/Arabic currency adjacent to digits, e.g., `$100`, `199 EGP`, `500 جنيه`, `799 ريال`) rather than loose `"plan ... N"` wording in `composer._PRICE_RE` so benign prose like `"plan in 3 steps"` or `"checked 2 pricing pages"` is not falsely blocked.
   - Reuse `worker.bot.sanitize.fold_arabic` when matching Arabic aliases against `raw_text`.
   - Rules:
     - If `locked_cards` is non-empty AND `"prices"` in `requested_sections` AND `not prices_found` AND `_MONEY_CLAIM_RE.search(raw_text)`: drop framing, return `("", "ungrounded_price")`.
     - If `locked_cards` is empty AND `raw_text` references any permitted site's normalized domain or folded alias AND matches `_MONEY_CLAIM_RE` or `r"\b\d{1,3}(?:\.\d+)?\s*/\s*100\b"` or `r"(?<![A-Za-z0-9])P[012](?![A-Za-z0-9])"`: replace with localized deterministic notice:
       - AR: `"لا أستطيع ذكر أسعار أو درجات أو أولويات لموقع قبل جلب بياناته المقاسة. اطلب السؤال مرة أخرى أو استخدم /health أو /audit."`
       - EN: `"I can't state prices, scores, or priorities for a site without fetching its measured data first. Please ask again or run /health or /audit."`
       and return `(notice, "ungrounded_site_claim")`.
     - Pure educational SEO/GEO/AEO Q&A that does not cite a permitted site is never blocked.
   - Store non-`None` block reason in `telemetry["framing_blocked"]`.
9. **Arabic parity for `format_health_report` (`worker/bot/composer.py:135-170, 815-820`):**
   - New backwards-compatible signature: `format_health_report(result, *, lang="en", include_header=True) -> str`.
   - When `lang == "ar"`, render localized labels (`صحة الموقع`, `غير متحقق`, `جاهز`, `المقاييس الفرعية`, `الموانع المقاسة`, `موانع GEO`, `جاهزية البحث`, `آخر مزامنة`).
   - When `include_header=False`, omit the leading `<b>Site Health — ...</b>` line.
   - Inside `render_site_fact_card` (`composer.py:815-820`), call `format_health_report(health_data, lang=reply_language, include_header=False)` so the Arabic card has no duplicate domain header and no English leakage.

---

### WS-2 — Credential Leakage Prevention, Session/Tx Safety & Continuation Hardening
**Files:** `worker/bot/onboarding.py`, `worker/bot/service.py`, `worker/bot/state.py`, `worker/bot/agent.py`

1. **Tag onboarding responses (`worker/bot/onboarding.py:21-32, 318-339`):**
   - Add optional `telemetry: dict[str, Any] | None = None` to `_reply(...)`.
   - Default to `{"onboarding": True}` for every onboarding reply; pass `{"onboarding": True, "sensitive": True}` on steps `("credentials", "sub_credentials", "sub_confirm_custom")`.
2. **Never persist onboarding/credential turns in `recent_turns` (`worker/bot/service.py:153-233`):**
   - Capture `active_onboard` **before** dispatch and check it in `_handle_update_impl`.
   - Skip `state.append_recent_turn(...)` when ANY of the following is true:
     - `active_onboard` is True,
     - `tel.get("onboarding")` is True,
     - `tel.get("agent_mode") == "tool_loop"`,
     - `cmd` is in `("addsite", "editsite", "cancel")`,
     - `first_chunk.startswith("⛔ Unauthorized")`.
   - Also harden `agent.py:482-487` (`_finish`): never record raw locked fact cards (which contain scraped page titles/URLs/audit text, HTML-unescaped by `state.py:244`) under `role="assistant"`. Record `framing` only (when non-empty), or a compact deterministic marker when only a locked card was emitted (e.g., `"Locked fact card attached for {domain} ({sections})."`). This prevents both indirect prompt injection via `recent_turns` AND truncation of assistant framing behind a >600-char card prefix.
3. **Savepoint-guard best-effort `append_recent_turn` (`worker/bot/service.py:217-232`, `worker/bot/agent.py:416-426`):**
   - Add helper `state.safe_append_recent_turn(conn, chat_id, user_id, role, text, **kwargs) -> bool`. When `getattr(conn, "autocommit", False)` is False, wrap the entire `SAVEPOINT sp_recent_turn`, `append_recent_turn`, and `RELEASE SAVEPOINT sp_recent_turn` inside the outer `try:` block (non-nested calls only); on exception, wrap `ROLLBACK TO SAVEPOINT sp_recent_turn; RELEASE SAVEPOINT sp_recent_turn` in an inner `try/except Exception: pass` so an already-aborted or dropped connection does not mask the error or raise uncaught `InFailedSqlTransaction`.
4. **Group-chat onboarding ownership guard (`worker/bot/onboarding.py:109-152, 210-242, 362-408`):**
   - Add helper `_flow_owned_by_other(state_row: dict | None, telegram_user_id: int) -> bool`: returns `True` when `state_row` has `mode in ("add", "edit")`, `owner_tg = int((state_row.get("payload") or {}).get("telegram_user_id") or 0)` is non-zero, and `owner_tg != int(telegram_user_id)`.
   - Enforce `_flow_owned_by_other(repo.get_onboarding_state(chat_id, conn=conn), telegram_user_id)` in **every** onboarding entry point: `start_addsite`, `start_editsite`, `cancel` / `confirm_cancel` (returning denial BEFORE both `delete_onboarding_state` and `clear_session_mode`), `handle_text`, and `handle_callback` (`onb_plat`, `add_sub`, `sub_continue`, `sub_skip`). Return `"⛔ Another user has an active onboarding flow in this chat."` without modifying or deleting `telegram_onboarding_state`.
   - In `service.py:160-168`: non-owner text during another user's active group-chat onboarding continues to hit `onboarding.handle_text` and receives the denial without mutating state.
5. **Enforce `_PENDING_TTL_SECONDS` on `site_pick` (`worker/bot/service.py:79-90`):**
   - Require `session is not None and session.get("mode") == "site_picker" and _fresh_seconds(session.get("updated_at"), _PENDING_TTL_SECONDS)` before replaying a stored picker payload (`command` or `agent`/`qa`). If `session` is `None`, `mode != "site_picker"`, or expired (`> 300s`): clear mode if `site_picker` and reply `"⚠️ That site selection expired. Please send your request again."` (`answer_callback="Expired"`).
6. **HMAC continuation isolation & pre-verification dedupe fix (`worker/bot/state.py:400-405`, `worker/bot/service.py:266-283`):**
   - `_continuation_key()` secret precedence: `os.environ.get("BOT_CONTINUATION_SECRET") or os.environ.get("VAULT_KEY") or os.environ.get("WORKER_TOKEN")`. Preferring worker-only `BOT_CONTINUATION_SECRET` / `VAULT_KEY` isolates continuation signing from `n8n` (which holds `WORKER_TOKEN`).
   - In `handle_action_result` (`service.py:266-283`): call `state.verify_continuation(req.continuation_token)` and validate `token["action_id"] == str(req.action_id)` **before** calling `state.claim_dedupe(c, f"act:{req.action_id}")`. Invalid/forged tokens return the safe failure response immediately without poisoning `bot_dedupe` for 24h.

---

### WS-3 — Crawl4AI Python-Side SSRF, Redirect, Challenge, Byte-Cap & Timeout Protections
**File:** `worker/crawl4ai_client.py`

1. **Constants:**
   - `MAX_CRAWL4AI_RESPONSE_BYTES = 12 * 1024 * 1024` (12 MB raw JSON envelope cap)
   - `MAX_RENDERED_HTML_BYTES = 5 * 1024 * 1024` (5 MB HTML cap)
   - `MAX_RENDERED_TEXT_CHARS = 200_000`
   - `_RETRYABLE_HTTP_STATUSES = {502, 503, 504}`
   - `_CHALLENGE_TITLE_RE` matching `just a moment`, `attention required`, `verify you are human`, `verify you are a human`, `checking your browser`, `access denied`, `ddos-guard`, `human verification`, `please wait while`, `security check`, `captcha` (case-insensitive).
   - `_CHALLENGE_HEADERS = ("cf-mitigated", "x-datadome", "x-datadome-cid", "x-perimeterx", "x-px-block", "x-sucuri-block", "x-iinfo", "x-amzn-waf-action")`.
2. **Updated signature (backwards-compatible kwargs):**
   ```python
   def render_url(
       url: str,
       *,
       timeout: float = 15.0,
       wait_ms: int = 2500,
       viewport_width: int = 1440,
       viewport_height: int = 900,
       screenshot: bool = False,
       allowed_host: str | None = None,
       max_attempts: int = 1,
   ) -> dict[str, Any] | None:
   ```
3. **Pre-flight validation:**
   - Require `url` is a non-empty `http://` or `https://` URL with a hostname.
   - Validate via `adapters.shared.extractor_client._resolve_public(url)`; on `ValueError`, log warning and return `None` (never call Crawl4AI).
   - Determine `scope_host = allowed_host or initial_host`; if `allowed_host` is provided, verify `worker.urls.same_site_host(url, allowed_host)` before sending.
4. **Timeout math (fixes `page_timeout == httpx timeout` self-DoS without exceeding caller `timeout`):**
   - `eff_timeout = max(3.0, float(timeout))` (never exceeds caller's `timeout` above the 3s floor).
   - `delay_s = min(max(0.0, float(wait_ms) / 1000.0), max(0.0, eff_timeout - 3.0))`
   - `headroom = min(5.0, max(1.5, eff_timeout * 0.25))`
   - `page_timeout_ms = max(1000, min(25000, int((eff_timeout - delay_s - headroom) * 1000)))`
   - `client_timeout = httpx.Timeout(eff_timeout, connect=min(5.0, eff_timeout))`
5. **Streaming byte cap & retry policy:**
   - Pass `headers=headers` (carrying `Authorization: Bearer ...` when `CRAWL4AI_API_TOKEN` is set) to `httpx.Client(timeout=client_timeout, headers=headers)`.
   - Use `with client.stream("POST", f"{c4_url}/crawl", json=payload) as resp:` and check `resp.status_code` **before** reading the body stream:
     - If `resp.status_code in _RETRYABLE_HTTP_STATUSES`: log status and retry if `attempt + 1 < max_attempts`.
     - If `resp.status_code >= 400`: log status and return `None` immediately (never retry 4xx).
   - Accumulate streamed bytes up to `MAX_CRAWL4AI_RESPONSE_BYTES`; abort and return `None` if exceeded (never call `resp.json()` on unbounded bodies).
   - **Never** retry on `httpx.ConnectError`, `httpx.ConnectTimeout`, or HTTP 4xx (`400`, `401`, `403`, `404`, `422`).
   - Log `status_code` / `type(exc).__name__` on failure; never log `headers` or `CRAWL4AI_API_TOKEN`.
6. **Post-flight validation:**
   - Parse JSON and extract `result = (data.get("results") or [{}])[0]`. Reject if not a `dict` or if `result.get("success") is False`.
   - Select status explicitly (avoiding falsy `0` fallthrough):
     `raw_status = result.get("redirected_status_code") if result.get("redirected_status_code") is not None else result.get("status_code")`
     If `raw_status is not None`: parse `int(raw_status)` inside `try/except (TypeError, ValueError)` (reject on parse error) and require `200 <= status_code < 300`.
   - Validate `final_url = str(result.get("redirected_url") or result.get("url") or url)`:
     - Must pass `_resolve_public(final_url)` AND `same_site_host(final_url, scope_host)`. Otherwise reject and return `None`.
   - Extract response headers safely: `raw_headers = result.get("response_headers") or result.get("headers")`; `resp_headers = raw_headers if isinstance(raw_headers, dict) else {}`. Reject challenge pages if any lowercased key in `resp_headers` is in `_CHALLENGE_HEADERS` or if `<title>` in `html[:20_000]` matches `_CHALLENGE_TITLE_RE`.
   - Cap `html` to `MAX_RENDERED_HTML_BYTES` (UTF-8 safe decode) and `text = html_to_text(html)[:MAX_RENDERED_TEXT_CHARS]`.

---

### WS-4 — Raw-HTML AEO Pricing Preservation & Parent-Process OpenAEO Rendering
**Files:** `adapters/shared/openaeo_site_check.py`, `worker/app.py`, `worker/audit.py`

1. **`adapters/shared/openaeo_site_check.py`:**
   - Remove `_render_for_audit()` (lines 733–746) and both calls inside `check_site()` (lines 796–810, 882–892). Restores 100% standalone stdlib-only execution.
   - Restore line 893 to:
     ```python
     if p_status == 200 and not prices:
         problems.append(...)
     ```
     Raw-HTML pricing defects are **never** suppressed by JS rendering.
   - Add `\u061C` and `\u00AD` to `INVISIBLE_RE` (line 74) to maintain parity with `worker/urls.py`.
2. **`worker/app.py` (`/audit/openaeo`):**
   - Restore zero-secret `_SUBPROCESS_ENV_KEYS` (lines 618–621): `("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR")` (remove `CRAWL4AI_URL` and `CRAWL4AI_API_TOKEN`).
   - Add `_enrich_openaeo_report_with_render(report: dict[str, Any], domain: str, canonical_host: str | None) -> dict[str, Any]` (mutates and returns `report`) called **after** the subprocess exits and `report` JSON is loaded, with strict total wall-clock budget `25.0s` (`timeout=min(15.0, remaining)`, `max_attempts=1`, circuit-break if first call fails/returns `None`). Stage homepage and pricing rendered evidence locally; **if the 25s total budget is exhausted before all needed renders finish (or `time.monotonic() > deadline`), attach NO partial rendered evidence** — discard staged results and leave raw `report` untouched. Set `safe_host = canonical_host if (canonical_host and same_site_host(canonical_host, domain)) else domain` and pass `allowed_host=safe_host`:
     - Homepage: if `homepage.status == 200` and (`js_shell_suspected` or `raw_html_text_chars < 500`), render `homepage.final_url` (falling back to `f"https://{safe_host}/"`). Parse rendered HTML with `openaeo_site_check.parse_html` + `openaeo_site_check.extract_page_seo` and stage additive `rendered_homepage` (`status`, `final_url`, `text_chars`, `schema_types`, `canonical`, `title`, `meta_description`, `h1`).
     - Pricing page: if `pricing_page.status == 200` and (`not prices_in_raw_html` or `raw_html_text_chars < 500`) and remaining budget `>= 4.0s`, render `pricing_page.url or f"https://{safe_host}{pricing_page.get('path') or '/pricing'}"`. Parse via `openaeo_site_check.parse_html` + `openaeo_site_check.find_prices` and stage additive `rendered_text_chars`, `prices_in_rendered_html`, `rendered_schema_types`, `rendered_canonical`. **Never** mutate `report["problems"]`, `aeo_surface_score`, or `aeo_surface_breakdown`.
   - Before persisting `sites.canonical_host` (`app.py:671-678`), verify `same_site_host(canonical_host, domain)` so a cross-host redirect cannot poison `sites.canonical_host`.
   - Sanitize subprocess failure at `app.py:669`: log `(proc.stderr or proc.stdout)[:400]` server-side and raise `HTTPException(502, "OpenAEO site_check failed")` (no raw stderr echoed to Telegram).
3. **`worker/audit.py:250-315`:**
   - Import `detect_js_shell` from `adapters.shared.openaeo_site_check`.
   - Add optional keyword parameter `render_fn: Callable[..., dict[str, Any] | None] | None = None` to `run_aeo_audit`.
   - Skip live rendering when `transport is not None and render_fn is None` (prevents hermetic mock-transport tests from calling `http://crawl4ai:11235`).
   - Trigger rendering when `int(result.get("word_count") or 0) < 50` OR `detect_js_shell(resp.text, len(raw_text))["js_shell_suspected"]` is `True`, where `raw_text` is computed by extracting visible text from `resp.text` (reusing existing BeautifulSoup/tag stripping in `worker/audit.py`).
   - Pass `timeout=15.0, max_attempts=1, allowed_host=final_host` when calling `render_url` (or `render_fn`).
   - Set `result["js_shell_suspected"]` to `bool(js_shell_raw["js_shell_suspected"] or (rendered_wc >= 150 and rendered_wc >= max(raw_wc * 3, raw_wc + 100)))`. Do **not** blindly set `True` whenever raw `word_count < 50`.
   - Remove the duplicate `"word_count_rendered"` key from `result["rendered_analysis"]` (keep `"word_count"`).
   - Keep raw-HTML `aeo_score` and `issues` untouched.

---

### WS-5 — Remove Raw Site Brain Overwrite & `/sync` Render Retry Loop
**File:** `worker/app.py`

1. Delete `_enrich_custom_sync_items` (`app.py:109-154`) and its call at `app.py:173` (removes all private `custom_adapter._*` coupling, eliminates raw `site_brain_items` overwrite with JS-rendered DOM, and eliminates the up-to-160-page Crawl4AI retry loop inside WF02's 300s timeout).
2. Remove the now-unused `from worker.crawl4ai_client import render_url as render_js_url` alias or keep `render_url` imported directly for `_enrich_openaeo_report_with_render` (WS-4).
3. Return `"rendered_pages": 0` in the `/sync` JSON response for backwards compatibility with callers expecting that key.

---

### WS-6 — Lab vs CrUX CWV Provenance & Severity Unification
**Files:** `worker/bot/repo.py`, `worker/bot/composer.py`

1. **`worker/bot/repo.py:_weekly_cwv_rows` (lines 95–170):**
   - Extract `psi_status = str(cwv.get("psi_status") or "ok").strip().lower()`.
   - When `psi_status != "ok"`: set all `cwv_lab_* = None`, `cwv_performance_score = None`, `cwv_lcp_ms = None`, `cwv_cls = None` (do not emit lab values from failed/quota-exceeded PSI runs).
   - Respect `inp_status = str(crux.get("inp_status") or ("ok" if crux.get("inp_ms") is not None else "crux_no_data")).strip().lower()`. Set `cwv_crux_inp_ms = None` if `inp_status == "crux_no_data"`.
   - **Never** fall back `cwv_inp_ms` or `cwv_crux_inp_ms` to `lab.inp_ms`!
   - Return a row whenever `psi_status != "ok"` OR any of `(lab_lcp, lab_cls, lab_inp, lab_tbt, lab_ttfb, lab_perf, crux_lcp, crux_cls, crux_inp)` is non-`None`.
   - Set `"cwv_psi_status": psi_status`, `"cwv_crux_inp_status": inp_status`, `"cwv_has_split": True`.
   - Compute `"cwv_status"` as `"unverified"` when `psi_status != "ok"` and all CrUX values are `None`; when `psi_status != "ok"` and CrUX values exist, evaluate `_cwv_status(crux_lcp, crux_inp, crux_cls)` over CrUX only (with lab set to `None`); otherwise evaluate worst measured metric across Lab and CrUX.
2. **`worker/bot/composer.py`:**
   - Add pure helper `_extract_cwv_snapshot(context) -> dict[str, Any]` returning:
     ```python
     {
         "status": "ok" | "unverified",
         "psi_status": str,  # e.g. "ok", "quota_exceeded", "unverified"
         "source": str | None,  # e.g. "weekly_audit_reports", "search_cwv_metrics"
         "has_split": bool,
         "lab": {"perf": ..., "lcp_ms": ..., "inp_ms": ..., "cls": ..., "tbt_ms": ..., "ttfb_ms": ...},
         "crux": {"lcp_ms": ..., "inp_ms": ..., "cls": ..., "inp_status": str | None},
         "unsplit": {"lcp_ms": ..., "inp_ms": ..., "cls": ...},
     }
     ```
     - If row `cwv_status` is in `("unverified", "insufficient", "error", "failed", "quota_exceeded")` and no CrUX values exist, marks `status="unverified"` and empties `lab`.
     - Distinguishes split rows (`cwv_has_split` or any `cwv_lab_*`/`cwv_crux_*` non-`None`) from legacy unsplit `search_cwv_metrics` rows (stored in `"unsplit"`).
     - `lab["inp_ms"]` is retained strictly for informational display in `site_fact_summary` / `_render_cwv` and **never** generates a finding in `_cwv_findings`.
   - Update `_cwv_findings` (`composer.py:370-415`) to consume `_extract_cwv_snapshot`:
     - **Lab (Lighthouse):** LCP `>4000` `P0`, `>=2500` `P1`; CLS `>0.25` `P0`, `>=0.10` `P1`. Label: `"Lighthouse lab ..."` / `"قياس المختبر (Lighthouse) ..."`.
     - **Field (CrUX):** LCP `>4000` `P1`, `>=2500` `P2`; INP `>500` `P1`, `>=200` `P2` (only when `inp_status != "crux_no_data"`); CLS `>0.25` `P1`, `>=0.10` `P2`. Label: `"CrUX field ..."` / `"قياس الحقل (CrUX) ..."`. *(Aligns INP 360 ms to `P2`, matching WF03.)*
     - **Legacy unsplit (`search_cwv_metrics`):** Label neutrally `"Measured CWV ..."` / `"قياس CWV ..."` — **never** fabricate `"Lighthouse lab"` or `"CrUX field"`. Bands: LCP `>4000` `P0`/`>=2500` `P1`; INP `>500` `P1`/`>=200` `P2`; CLS `>0.25` `P1`/`>=0.10` `P2`.
   - Update `_render_cwv` (`composer.py:609-667`) to consume `_extract_cwv_snapshot`:
     - Renders `CWV unverified` when `status == "unverified"` (matching Telemetry).
     - Renders separate `Lab (Lighthouse)` and `Field (CrUX)` lines when `has_split` is True; renders neutral `Measured CWV` line when `has_split` is False.

---

### WS-7 — Fix `openrouter/free` Injection into Gemini Chains & Orchestrator Compat
**File:** `worker/llm_orchestrator.py`

1. Add helper `_is_openrouter_base(base_url: str) -> bool`: returns `"openrouter.ai" in str(base_url or "").lower()`.
2. Update `_resolve_chain(task: str, json_mode: bool = False, allow_free: bool = True, base_url: str | None = None) -> list[str]`:
   - Resolve `effective_base = base_url if base_url is not None else (os.environ.get("LLM_API_BASE_URL") or "https://openrouter.ai/api/v1")`.
   - `is_openrouter = _is_openrouter_base(effective_base)`.
   - If `not allow_free`:
     - Strip `"openrouter/free"` and any model containing `":free"` (and `free_model` only when `is_openrouter`).
     - If resulting chain is empty, raise `LLMOrchestratorError("No eligible models configured for tool calling")` (never silently return `[]` if an operator sets `LLM_FREE_MODEL=gemini-3.5-flash-lite`).
   - If `not is_openrouter`: return `base_chain` directly (never inject `openrouter/free` into Google Gemini or other non-OpenRouter endpoints).
   - If `is_openrouter` and `task not in ("tier1_vision", "tier_bot_agent")`: retain existing free-model append / `LLM_MODE=free` prose prepend logic.
3. Update `_MODEL_PRICING_PER_1M`: add `"gemini-3.5-flash-lite": (0.10, 0.40)` and `"gemini-2.5-flash-lite": (0.10, 0.40)`.
4. In `_execute_completion`:
   - Only include `tools`, `tool_choice` when `tool_mode and tools` (avoid HTTP 400 when `tools=[]`); only include `parallel_tool_calls` when `tool_mode and tools and tool_choice != "none"`.
   - Keep returned `result["content"]` as `""` when `raw_message_content is None` (preserving existing `test_complete_with_tools_success_and_message_serialization` assertion), while preserving `assistant_message["content"] = None` when `raw_message_content is None and tool_calls`.
   - Log up to `400` chars of 4xx upstream error body in `log.warning` (never log headers/keys), while keeping caller-facing `LLMOrchestratorError` sanitized.
   - Pass resolved `base_url` into `_resolve_chain(...)`.

---

### WS-8 — Bounded `site_id=None` LLM Governance, `/status` Attribution & Agent Deadline Enforcement
**Files:** `worker/llm_orchestrator.py`, `worker/bot/agent.py`, `worker/bot/repo.py`, `worker/bot/commands.py`, `worker/bot/service.py`, `worker/cro_audit.py`, `worker/app.py`

1. **Zero-migration actor attribution helper (`worker/llm_orchestrator.py`):**
   - Validate UUID inputs with strict regex (`_UUID_RE`) before embedding. Strip `|` from caller-supplied `workflow` names.
   - Add `_scoped_workflow_name(workflow: str, site_id: str | None, tenant_id: str | None, user_id: str | None) -> str`:
     - When `site_id` is set: return cleaned `workflow` unchanged (existing rows/queries untouched).
     - When `site_id` is `None`: return `f"{workflow}|t:{tid}|u:{uid}"` (omitting missing components; `f"{workflow}|unscoped"` if both are absent).
2. **Eliminate `cap=None` unlimited path (`worker/llm_orchestrator.py:74-118, 233-247`):**
   - Env-configurable monthly fallback caps (positive integers, safe defaults):
     - `LLM_USER_FALLBACK_MONTHLY_CAP` (default `100000`)
     - `LLM_TENANT_FALLBACK_MONTHLY_CAP` (default `500000`)
     - `LLM_UNSCOPED_GLOBAL_MONTHLY_CAP` (default `200000`)
   - Update `_get_site_llm_governance(site_id, *, tenant_id=None, user_id=None) -> tuple[str, int, int]`:
     - When `site_id` is set: query `sites` + `llm_usage_logs` as today; if `monthly_token_cap` is `NULL`, return `_safe_default_token_cap()` (never `None`).
     - When `site_id` is `None`: fail closed on DB errors (return `("free", cap, cap)`). Query `llm_usage_logs` for `site_id IS NULL AND created_at >= date_trunc('month', NOW())`, matching `workflow_name ~ ('[|]' || tag || '([|]|$)')` (anchored delimiter regex — avoids prefix collisions):
       - Collect applicable checks: `(user_cap, user_used)` if `user_id` is valid UUID, `(tenant_cap, tenant_used)` if `tenant_id` is valid UUID, or `(global_cap, global_used)` if neither is valid UUID.
       - If **any** applicable check has `used >= cap`, return that failing `("free", cap, used)` tuple so `_execute_completion` logs `status="budget_exceeded"` with the scoped `workflow_name` and raises `TokenCapExceededError("monthly_token_cap_exceeded")`.
       - If **all** checks pass, return the check with the smallest remaining headroom `(cap - used)` (ties prefer user check).
   - Note: `_get_site_llm_governance` keeps backwards compatibility for tests mocking it with 1 positional argument (`return_value=("free", None, 0)`) — if a mock returns `cap=None`, `_execute_completion` handles it cleanly without crashing.
3. **Pass `site_id`, `tenant_id`, `user_id`, and `timeout_sec`:**
   - Add optional keyword args `tenant_id: str | None = None`, `user_id: str | None = None`, `timeout_sec: float | None = None` to `complete()`, `complete_with_tools()`, and `_execute_completion()`.
   - In `agent.py:run_agent`:
     - Before each LLM step, compute `budget_site_id` in order: verified `chosen_site["site_id"]` -> most recent `get_site_data` permitted `site_id` -> `active_site["site_id"]` -> else `None`. *(Do NOT fall back to `permitted[0]` for a single-site user when no site is active/referenced, so unrelated general SEO Q&A is charged to the user/tenant fallback cap instead of starving automated WF03/WF06 site budgets.)*
     - Pass `site_id=budget_site_id`, `tenant_id=ctx.user.get("tenant_id")`, `user_id=ctx.user.get("user_id")`, `timeout_sec=max(1.0, deadline - time.monotonic())`.
     - Catch `TokenCapExceededError` separately from generic exceptions and return a clear localized quota message (`"⚠️ تم الوصول للحد الشهري لاستهلاك الذكاء الاصطناعي."` / `"⚠️ Monthly AI token budget reached."`) with `telemetry["fallback_used"] = True`, `telemetry["fallback_reason"] = "budget_exceeded"`.
   - In `worker/app.py:541` -> `worker/cro_audit.py:434, 453`: add optional `site_id: str | None = None` to `audit_cro_ux` and forward it to `_run_vision_critique(..., site_id=site_id)`.
4. **Enforce `timeout_sec` inside `_execute_completion` (`worker/llm_orchestrator.py:254-280`):**
   - If `timeout_sec is not None`, compute `call_deadline = t0 + max(0.0, float(timeout_sec))`.
   - On each model attempt in `chain`: check `remaining = call_deadline - time.monotonic()`; if `remaining < 1.0`, set `last_err = "deadline exceeded"` and `break`. Set `attempt_timeout = min(_TASK_TIMEOUT_SEC.get(task, 60.0), remaining)`.
   - Total `agent.run_agent` wall time now strictly stays `<= 35.0s` (< WF09's `45s` timeout).
5. **Include unscoped agent spend in `/status` (`worker/bot/repo.py:786-822`, `worker/bot/commands.py:324-336`):**
   - Update `repo.get_status_summary(user)` LLM query to join `users u ON u.user_id = %s::uuid AND u.is_active` and sum rows where:
     - `l.site_id IN (<permitted site_ids>)`, **OR**
     - `l.site_id IS NULL AND (l.workflow_name ~ ('[|]u:' || u.user_id::text || '([|]|$)') OR (u.role IN ('owner', 'admin') AND l.workflow_name ~ ('[|]t:' || u.tenant_id::text || '([|]|$)')) OR u.is_platform_admin)`.
   - Also compute `"unscoped_tokens"` (subset where `l.site_id IS NULL`) and `"fallback_token_cap"`: `LLM_TENANT_FALLBACK_MONTHLY_CAP` for `owner`/`admin`/`is_platform_admin`, `LLM_USER_FALLBACK_MONTHLY_CAP` for other roles.
   - In `commands._cmd_status`, add line: `f"Unscoped agent tokens: <b>{int(st.get('unscoped_tokens') or 0)}</b> / fallback cap <b>{int(st.get('fallback_token_cap') or 0)}</b>"`.
6. **Avoid holding Postgres locks across external LLM HTTP calls (`worker/bot/service.py:242-259`):**
   - When `own` is True in `handle_update`, commit immediately after `state.claim_dedupe(c, key)` returns `True` (so the dedupe claim is persisted and no row lock waits across the 10–35s LLM call). After `_handle_update_impl` finishes, call `state.mark_dedupe_done(c, key)` and commit.
   - On any unhandled exception inside `_handle_update_impl` when `own` is True: `c.rollback()`, then call `state.release_dedupe(c, key)` and `c.commit()` inside a `try/except Exception: pass` before re-raising — preventing `bot_dedupe` from getting stuck in `status='processing'` for 24h!

---

### WS-9 — Strictly Read-Only `viewer` RBAC & BiDi Isolate Preservation
**Files:** `worker/bot/commands.py`, `worker/bot/onboarding.py`, `worker/bot/service.py`, `worker/bot/agent.py`, `worker/bot/composer.py`, `worker/urls.py`

1. **Single role helper (placed in `worker/bot/repo.py` to avoid `commands.py` ↔ `onboarding.py` circular import):**
   ```python
   def is_viewer(user: dict[str, Any] | None) -> bool:
       u = user or {}
       return str(u.get("role") or "").strip().lower() == "viewer" and not bool(u.get("is_platform_admin"))
   ```
   - Import `is_viewer` in `commands.py`, `onboarding.py`, `service.py`, and `agent.py` (all already import `repo`).
   - `VIEWER_ALLOWED_COMMANDS = frozenset({"help", "sites", "health", "status", "queue", "pending"})` (**`/cancel` removed** — mutates onboarding/session state).
   - `VIEWER_DENY_HTML = "⛔ Read-only viewer accounts cannot run this action."`
2. **Enforce read-only `viewer` at every entry point (zero LLM calls, zero DB writes):**
   - `commands.dispatch`: if `is_viewer(ctx.user)` and `cmd not in VIEWER_ALLOWED_COMMANDS`, return `make_response(ctx.request_id, VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})`.
   - `commands.callback_action`: if `is_viewer(ctx.user)`, return `make_response(ctx.request_id, VIEWER_DENY_HTML, telemetry={"viewer_blocked": True})`.
   - `service._handle_callback`: if `is_viewer(user)` and NOT (`action == "site_pick"` with a fresh `site_picker` session whose `payload.get("command") in VIEWER_ALLOWED_COMMANDS`), return `make_response(request_id, VIEWER_DENY_HTML, answer_callback="Read-only", telemetry={"viewer_blocked": True})` with zero DB writes. (Blocks `confirm_cancel` and all other callbacks.)
   - `service._handle_update_dispatch` / `_handle_natural_text`: short-circuit blocked `viewer` slash commands and non-allowed free-text BEFORE any `clear_session_mode`, `onboarding`, or `append_recent_turn` DB write and **without calling `agent.run_agent`**. Allow `await_arg` only for a fresh session belonging to a `VIEWER_ALLOWED_COMMANDS` command.
   - `onboarding.py`: check `is_viewer(user)` in `start_addsite`, `start_editsite`, `cancel`, `handle_text`, and **all** actions of `handle_callback` (no `confirm_cancel` exception).
   - `onboarding.start_editsite` & `handle_text(edit_aliases)`: verify the target `site_id` is present in `repo.get_permitted_sites(user, conn=conn)` (also blocks unauthorized same-tenant `editor`s).
   - `agent._dispatch_site_command`: check `is_viewer(ctx.user)` and return `_tool_error("viewer_read_only")` defense-in-depth.
3. **BiDi / `render_chunks` isolate preservation (`worker/urls.py:8`, `adapters/shared/openaeo_site_check.py:74`, `worker/bot/composer.py:29-31`):**
   - Add `\u061C` (Arabic Letter Mark) and `\u00AD` (Soft Hyphen) to `INVISIBLE_CHARS_RE` (`worker/urls.py:8`) and `INVISIBLE_RE` (`openaeo_site_check.py:74`).
   - Update `composer.render_chunks(html_text, max_len=3900)`:
     - Inside `<code ...>...</code>`: strip **all** invisible characters (including `LRI` `\u2066` and `PDI` `\u2069`).
     - Outside `<code>...</code>`: strip all invisible characters **except** `LRI` (`\u2066`) and `PDI` (`\u2069`) so `code_chip()` LTR isolation survives into Telegram.
     - Then pass to `normalize_url_lines` and `chunk_html(..., max_len=max_len)`.

---

### WS-10 — WF03 Formatting, HTML Safety, `chat_id`, Batching & Tenant-Scoping Fixes
**Files:** `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json`, `worker/bot/commands.py`, `tests/test_batch2_integrity.py`

1. **`worker/bot/commands.py:462` (`_cmd_report`):**
   - Include `"site_id": str(site["site_id"])` and `"tenant_id": str(site.get("tenant_id") or ctx.user.get("tenant_id") or "")` in `/webhook/run-audit-report` body alongside `domain` and `chat_id`.
2. **WF03 `Load Active Sites` SQL (`n8n-workflows/03_weekly_audit_cwv_geo_aeo.json`):**
   - Bind 4 parameters: `[$json.body?.domain || $json.domain || '', String($json.body?.chat_id || ''), String($json.body?.site_id || ''), String($json.body?.tenant_id || '')]`.
   - Cast `chat_id` using `NULLIF(TRIM($2), '')::bigint` (handles whitespace safely).
   - Update `trigger_source` `CASE` to check `NULLIF(TRIM($1), '') IS NOT NULL OR NULLIF(TRIM($3), '') IS NOT NULL` (so `site_id`-only webhook triggers are labeled `'on_demand'`, not `'weekly'`).
   - Replace substring `LIKE '%' || LOWER(TRIM($1)) || '%'` with exact, cast-safe text matching (avoids Postgres `invalid input syntax for type uuid` on malformed input):
     ```sql
     AND (
       (NULLIF(TRIM($3), '') IS NOT NULL AND s.site_id::text = LOWER(TRIM($3))
         AND (NULLIF(TRIM($4), '') IS NULL OR s.tenant_id::text = LOWER(TRIM($4))))
       OR (NULLIF(TRIM($3), '') IS NULL AND NULLIF(TRIM($1), '') IS NOT NULL
         AND TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(s.domain), '^https?://', '', 'i'), '^www[.]', '', 'i')))
             = TRIM(TRAILING '/' FROM LOWER(REGEXP_REPLACE(REGEXP_REPLACE(TRIM($1), '^https?://', '', 'i'), '^www[.]', '', 'i')))
         AND (NULLIF(TRIM($4), '') IS NULL OR s.tenant_id::text = LOWER(TRIM($4))))
       OR (NULLIF(TRIM($3), '') IS NULL AND NULLIF(TRIM($1), '') IS NULL)
     )
     ```
   - Update `tests/test_batch2_integrity.py:296-297` to `PREPARE wf03_load(text, text, text, text) AS ...` and `EXECUTE wf03_load('', '', '', '')`.
3. **WF03 `Merge CWV & AEO Findings`:**
   - Gate `cls: psiStatus === 'ok' ? labCls : null` on the `out.push` payload (line 248).
4. **WF03 `Format & Chunk Technical Plan`:**
   - Use `fmtMs(m.lcp)` on `psiStatus === 'ok'` branch (fixes `N/Ams`).
   - Use `fmtMs(crux.inp_ms)` on `psiStatus !== 'ok'` branch (fixes `n/ams`).
   - Replace raw `lab & field` with `lab &amp; field` (valid Telegram HTML).
   - Separate Lab vs CrUX coverage checks in deterministic CWV enrichment using explicit source qualifiers:
     - `isLab = /\blab\b|lighthouse/i`, `isCrux = /\bcrux\b|\bfield\b/i`.
     - For a `det.code` starting with `lab_` (e.g., `lab_lcp_poor`), treat as covered only if an existing item matches `metricRe[det.metric]` AND `(isLab.test(t) || !isCrux.test(t))`; for `crux_*`, treat as covered only if an item matches `metricRe[det.metric]` AND `isCrux.test(t)`.
     - Similarly, in exact-value evidence enrichment, split `metricExact` into `lab_lcp`/`crux_lcp` and `lab_cls`/`crux_cls` so Lab evidence is attached only to non-CrUX items and CrUX evidence only to CrUX items (never overwriting CrUX evidence with Lab values).
   - Normalize inline `<b>`/`<i>` text with `escLine(s)` (collapsing `\r?\n` to spaces) and wrap **raw plain text** (before wrapping in `<b>`/`<i>` tags, never slicing mid-tag or mid-entity) so lines stay short and every chunk emitted at `<= 3800` chars is balanced HTML and strictly `<= 3900` chars even after `[Part X/Y]\n`.
5. **WF03 `Expand Telegram Chunks`:**
   - Filter valid upstream items: `const fmtAll = $('Format & Chunk Technical Plan').all().filter((it) => it && it.json && Object.keys(it.json).length > 0);` and fall back to `$input.all()` only if `fmtAll.length === 0`. (Ensures stubbed `{}` test contexts that return `[{ json: undefined }]` fall back cleanly to `$input.all()`.)
   - Skip any item where `!src.chat_id` (prevents Telegram `chat_id is empty` errors for cron sites without `telegram_approval_chat_id`).
6. **WF03 `Run Worker AEO/GEO Audit`:**
   - Add `options.batching = { batch: { batchSize: 1, batchInterval: 1000 } }` to serialize multi-site runs against `seo_crawl4ai` (`MAX_CONCURRENT_TASKS=2`).
7. **Placeholder & hygiene:** Preserve all 5 credential placeholder tokens (`<POSTGRES_CREDENTIAL_ID>`, `<TELEGRAM_CREDENTIAL_ID>`, `<WORKER_AUTH_CREDENTIAL_ID>`, `<WEBHOOK_AUTH_CREDENTIAL_ID>`, `<PAGESPEED_CREDENTIAL_ID>`) and omit top-level `id`.

---

### WS-11 — Test Hygiene, Synthetic Fixtures & Restored Batch 10.4–10.6 + Batch 11.1 Tests
**Files:** `tests/test_bot_batch10_2.py`, `tests/test_bot_batch11_agent.py`, `tests/test_js_rendering.py`, `tests/wf03_batch3_harness.mjs`, `tests/wf03_batch5_harness.mjs`, `tests/test_batch2_integrity.py`

#### 11.1 Synthetic Fixture Purge (`tests/test_bot_batch10_2.py`)
- Remove `OWNER_TG = 6473789279`, `OWNER_CHAT = 6473789279`, `LIVE_DOMAIN = "69r7r7a.shop"`, `"vondera.app"`, `"رحرحة"`, `"r7r7a"`, and real UUIDs (`0a8b1f6c-...`, `1304bd7b-...`).
- Create a synthetic `admin` fixture user/chat (e.g., `9901000000199` / `9901000000299`) and synthetic site/aliases in `setUpClass`, deleting only synthetic fixture IDs in `tearDown`/`tearDownClass`.
- Update `test_16_weekly_cwv_fallback` to use synthetic UUID/domain and assert the new WS-6 Lab-vs-CrUX behavior (`cwv_crux_inp_ms == 360`, `cwv_lab_cls == 0.0248`, `cwv_psi_status == "ok"`).
- Update `test_10_poisoned_llm_fallback` lines 468–469 to expect canonical `<b>P2</b> — INP 360 ms` (`assertRegex(..., r"<b>P2</b> — INP 360 ms")`) and NOT `P1` (`assertNotRegex(..., r"<b>P1</b> — INP 360 ms")`), aligned with WF03 per WS-6.
- Expand `test_15_static_guardrails` to scan `worker/*.py`, `worker/bot/*.py`, `tests/test_bot_batch10_2.py`, `tests/test_bot_batch11_agent.py`, and `tests/test_js_rendering.py` (allowlisting only `worker/subdomains.py` CMS storefront fingerprinting and the `FORBIDDEN` tuple definition lines).
- Remove unused imports (`Json`, `commands`, `onboarding`, `registry`, `strip_invisible`).

#### 11.2 Disposition of Deleted Batch 10.4–10.6 Tests (28 Total)

| Deleted Test(s) | Status | Action in Batch 11.1 |
|---|---|---|
| `10_4`: `test_01_identity_arabic_with_last_site`, `test_02_meta_complaint_explains_context`, `test_03_generic_unnamed_entity_clarifies`, `test_04_followup_prices_only_arabic`, `test_05_full_arabic_multi_topic`, `test_06_english_issues_only`, `test_08_llm_intent_failure_safe_fallback` | Partially superseded by agent tool loop | Covered by tightened, non-tautological `test_bot_batch11_agent.py` tests asserting actual prompt `messages`, `active_site`, `permitted_sites`, and tool JSON. |
| `10_4`: `test_07_dedupe_and_neutral_schema` | **Still applies** | **Restore** direct unit test of `composer._collect_findings` JS-shell dedup, neutral schema wording, and Lab-vs-CrUX separation. |
| `10_4`: `test_09_no_leftover_fixture_rows` | **Still applies** | **Restore** DB cleanliness assertion verifying 0 leftover fixture rows after test class. |
| `10_5`: `test_01_conversational_validator_contract`, `test_08_distinct_fallbacks_for_five_intents`, `test_12_terminology_guard_and_fallback` | Retired (`ConversationalValidator` / 5-intent enum removed) | Replaced by `_guard_agent_framing` prose guardrail tests (WS-1). |
| `10_5`: `test_02_capability_catalog_and_summary` | **Still applies** | **Restore** direct tests for `registry.capability_catalog()` (all 20 commands) and `registry.capability_summary("ar"/"en")`. |
| `10_5`: `test_03_recent_turns_state_preservation` | **Still applies** | **Restore** `state.append_recent_turn` / `get_recent_turns` (10-turn ring buffer, 600-char cap, TTL expiry, HTML/invisible stripping, invalid role, payload preservation, savepoint error isolation). |
| `10_5`: `test_04_identity_capabilities_followup`, `test_05_general_seo_qa_validation_and_fallback`, `test_06_meta_context_validation_and_buttons`, `test_09_general_seo_qa_active_last_site_precedence`, `test_10_clarify_and_followup_regressions`, `test_13_capabilities_followup_no_repeat` | Partially superseded by agent tool loop | Covered by real multi-turn history seeding & `messages` inspection in `test_bot_batch11_agent.py`. |
| `10_5`: `test_07_out_of_scope_and_cleanup` | **Still applies** | **Restore** cleanup & out-of-scope check in `test_bot_batch11_agent.py`. |
| `10_5`: `test_11_conversational_html_safety` | **Still applies** | **Restore** `<script>` escaping, `#1`/`#root` preservation, unpermitted-command non-chipping, URL-domain non-chipping, `LRI`/`PDI` outside `<code>`, zero invisible chars incl. `U+061C` inside `<code>`, balanced HTML `<= 3900` chars. |
| `10_6`: `test_01_four_turn_conversational_sequence` | Partially superseded | **Restore** multi-turn sequence asserting history passed into LLM on turn 2+ and `site_pick` -> `run_agent(chosen_site=..., record_user=False)`. |
| `10_6`: `test_02_meta_after_clarify_*`, `test_03_meta_after_site_reply_*`, `test_04_classifier_guard_*`, `test_05_clarify_site_*`, `test_06_last_reply_meta_*` | Retired (`last_reply_meta` / classifier enum removed) | Covered by `site_pick` TTL expiry, picker-loop prevention (`show_site_picker` omitted after `chosen_site`), and `test_02` history verification. |

#### 11.3 New Batch 11.1 Hardening Tests
- **`tests/test_bot_batch11_agent.py`:**
  - Unknown tool name returns `_tool_error("unknown_tool"), None` and does not crash.
  - `_execute_tool` raising an exception degrades cleanly to tool error.
  - Malformed JSON tool args, invalid `sections`, invalid `command`, `MAX_STEPS` exhaustion (`tool_choice="none"` final pass + budget-exhausted message), step-2 LLM failure preserving `locked_cards`, `seen_sections` dedup, rejected `get_site_data` NOT setting `intent="site_qa"`, `fallback_used=True` on all outage paths.
  - `site_pick:<id>` callback re-runs `run_agent(chosen_site=..., record_user=False)`, omits `show_site_picker` from tools, rejects expired picker (`>300s`), rejects unauthorized `site_id`.
  - Onboarding credential submission (valid & invalid format) is NOT written to `bot_sessions.payload->'recent_turns'`, and next free-text turn does NOT send credentials to LLM.
  - Group-chat onboarding ownership check blocks User B from mutating User A's active flow.
  - `handle_action_result` with invalid/forged continuation token does NOT poison `bot_dedupe`.
  - `viewer` RBAC: blocked from `/addsite`, `/editsite`, `/sync`, `/cro`, `/report`, `/optimize`, `/research`, `/audit`, `/discover`, `/draft`, `/approve`, `/reject`, `/undo`, `/cancel`, `add_sub`, `confirm_cancel`, and free-text LLM calls (0 LLM calls, 0 DB writes); allowed `/help`, `/sites`, `/health`, `/status`, `/queue`, `/pending`.
  - `_guard_agent_framing` blocks ungrounded prices when `prices_found=False` and blocks ungrounded site claims without `get_site_data`, while allowing pure educational SEO/GEO/AEO Q&A.
  - `render_site_fact_card` for all 5 sections (`prices`, `issues`, `cwv`, `telemetry`, `health`) in EN & AR (Arabic health card has no English header/labels) + `site_fact_summary` contents.
  - `llm_orchestrator`: non-OpenRouter (`generativelanguage.googleapis.com/v1beta/openai`) never injects `openrouter/free`; `allow_free=False` on OpenRouter chain strips `openrouter/free` and `:free`; `LLM_FREE_MODEL` matching Gemini model does NOT empty chain; `tools=[]` omits `tool_choice`/`parallel_tool_calls`; `content=None` preserved on tool-call `assistant_message`; `timeout_sec` enforces remaining budget; `site_id=None` enforces user/tenant fallback caps and encodes `|t:...|u:...` in `workflow_name`; `/status` includes unscoped spend & fallback cap.
  - Fix tautologies in existing `test_02` (seed real history & assert `messages`), `test_06` (drop explicit `active_last=` arg so DB lookup runs), `test_10` (assert `<code>{domain}</code>` and `LRI`/`PDI`), `test_12` (assert tool payload returned 20 commands), and remove unused `fake` var / imports.
- **`tests/test_js_rendering.py`:** (Update `_Client` mock to support `.stream()` as well as checking `headers`.)
  - `crawl4ai_client.render_url`: rejects non-http(s), rejects loopback/RFC1918/metadata SSRF via `_resolve_public`, rejects cross-host `final_url`, rejects `success=False` & HTTP 4xx/5xx, rejects Cloudflare challenge `<title>` / header, enforces `MAX_CRAWL4AI_RESPONSE_BYTES`, verifies `page_timeout < timeout`, does NOT retry on `ConnectError` or 401, forwards `Authorization: Bearer ...` header.
  - `openaeo_site_check.check_site`: preserves `"No prices found in the raw HTML..."` problem even when rendered prices exist (asserts standalone script has zero `worker` imports).
  - `worker/app.py`: `_SUBPROCESS_ENV_KEYS` contains neither `CRAWL4AI_URL` nor `CRAWL4AI_API_TOKEN`; `_enrich_openaeo_report_with_render` attaches additive `rendered_homepage` / `prices_in_rendered_html` without altering `problems` or `aeo_surface_score`; `/sync` does NOT overwrite raw `body_text`/`title`/`meta_description`/`json_ld` and returns `rendered_pages: 0`; `canonical_host` persistence rejects cross-host redirect.
  - `worker/audit.py`: skips live `render_url` when `transport` is passed without `render_fn`; tests `sample_pages > 0` link discovery from rendered HTML; static page `<50` words is NOT falsely marked `js_shell_suspected=True`; duplicate `word_count_rendered` removed.
- **`tests/wf03_batch3_harness.mjs` & `tests/wf03_batch5_harness.mjs`:**
  - Add synthetic `chat_id` to `vonderaSite` / `boostrankSite` fixture objects in `wf03_batch3_harness.mjs` (so the new `!src.chat_id` skip guard passes).
  - Simulate `Save Weekly Audit` returning `{ audit_id, plan_id }` only and verify `Expand Telegram Chunks` reads `$('Format & Chunk Technical Plan').all()`, preserves `chat_id` & `chunks`, and skips falsy `chat_id`.
  - Verify `Format & Chunk Technical Plan` emits zero `n/ams`, zero `N/Ams`, escapes `lab &amp; field`, separates Lab vs CrUX evidence, and keeps every chunk `<= 3900` chars.

---

## 5. Every File to Touch

| File | Workstream(s) | Change Summary |
|---|---|---|
| `worker/bot/agent.py` | WS-1, WS-2, WS-8, WS-9 | Unknown-tool tuple fix, exception catch, loop/deadline bounds, telemetry fixes, `#` strip fix, empty picker fallback, `chosen_site` guard, framing guard, `budget_site_id` + `timeout_sec`, safe assistant history, `viewer` defense-in-depth |
| `worker/bot/composer.py` | WS-1, WS-6, WS-9 | Shared `_extract_cwv_snapshot`, Lab-vs-CrUX + neutral unsplit CWV, expanded `site_fact_summary`, Arabic `format_health_report`, `render_chunks` `LRI`/`PDI` preservation, `# DEPRECATED` markers on legacy `_llm_plan`/`compose_qa_reply` |
| `worker/bot/models.py` | WS-11 / Deprecation | Mark `ActionBullet` and `ActionPlanDraft` `# DEPRECATED` (no new production callers) |
| `worker/bot/service.py` | WS-2, WS-8, WS-9 | Skip `recent_turns` for onboarding/credentials, savepoint wrapper, `site_pick` TTL, verify HMAC before `claim_dedupe`, commit `claim_dedupe` before LLM, `viewer` read-only short-circuit |
| `worker/bot/onboarding.py` | WS-2, WS-9 | Tag `telemetry={"onboarding": True}` / `"sensitive": True`, group-chat owner check, `viewer` block, `permitted_sites` check in `start_editsite`/`edit_aliases` |
| `worker/bot/state.py` | WS-2 | Worker-only continuation secret precedence (`BOT_CONTINUATION_SECRET` -> `VAULT_KEY` -> `WORKER_TOKEN`), `safe_append_recent_turn` savepoint helper |
| `worker/bot/repo.py` | WS-6, WS-8, WS-9 | Add `is_viewer` helper; fix `_weekly_cwv_rows` (`psi_status`, `crux_no_data`, no `lab.inp_ms` fallback, `cwv_has_split`); include unscoped agent usage in `get_status_summary` |
| `worker/bot/commands.py` | WS-8, WS-9, WS-10 | `is_viewer` + allowlist enforcement, display unscoped usage/fallback cap in `/status`, pass `site_id`/`tenant_id` in `/report` webhook body |
| `worker/llm_orchestrator.py` | WS-7, WS-8 | Stop injecting `openrouter/free` on non-OpenRouter endpoints, fix `allow_free=False` empty chain, `tools=[]` / `content=None` compat, Gemini pricing, `tenant_id`/`user_id`/`timeout_sec`, fallback monthly caps & `workflow_name` actor tagging |
| `worker/crawl4ai_client.py` | WS-3 | Pre/post-flight SSRF & `same_site_host`, `page_timeout` math, streaming byte cap, retry policy, HTTP status/challenge rejection |
| `adapters/shared/openaeo_site_check.py` | WS-4, WS-9 | Remove Crawl4AI import/calls (restore stdlib-only), restore raw-HTML pricing problem, sync `\u061C`/`\u00AD` in `INVISIBLE_RE` |
| `worker/app.py` | WS-4, WS-5, WS-8 | Remove `CRAWL4AI_*` from `_SUBPROCESS_ENV_KEYS`, add parent `_enrich_openaeo_report_with_render`, remove `_enrich_custom_sync_items`, validate `canonical_host` same-site, sanitize subprocess 502 error, pass `site_id` to `audit_cro_ux` |
| `worker/audit.py` | WS-4 | Optional `render_fn`, skip live render with mock `transport`, accurate `js_shell_suspected`, drop duplicate `word_count_rendered` |
| `worker/cro_audit.py` | WS-8 | Accept and forward `site_id` to `_run_vision_critique` |
| `worker/urls.py` | WS-9 | Add `\u061C` and `\u00AD` to `INVISIBLE_CHARS_RE` |
| `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json` | WS-10 | Exact `site_id`/`tenant_id`/domain `Load Active Sites`, gate `cls`, `fmtMs` on both branches, `lab &amp; field`, Lab/CrUX separation, safe chunking, `fmtAll` iteration + `chat_id` guard, batching |
| `tests/test_bot_batch10_2.py`, `tests/test_bot_batch11_agent.py`, `tests/test_js_rendering.py`, `tests/wf03_batch3_harness.mjs`, `tests/wf03_batch5_harness.mjs`, `tests/test_batch2_integrity.py` | WS-10, WS-11 | Purge real client fixtures & live `DELETE`s, restore dropped Batch 10.4–10.6 tests, add Batch 11.1 hardening tests, update `wf03_load` SQL test args |

**Explicitly untouched:** `infra/docker-compose.yml`, `infra/.env`, `cloudflared`, `db/migrations/*`.

---

## 6. Alternatives Rejected

| Alternative | Why Rejected |
|---|---|
| Add `db/migrations/019_*.sql` for `llm_usage_logs.tenant_id`/`user_id` | Guardrail #7 prohibits editing `db/migrations/*` or `infra/docker-compose.yml` without approval. Encoding `\|t:{tenant_id}\|u:{user_id}` into existing `workflow_name` provides bounded per-user/per-tenant caps and `/status` visibility immediately with zero migration. |
| Keep Crawl4AI inside `openaeo_site_check.py` subprocess and pass `CRAWL4AI_API_TOKEN` | Breaks subprocess secret isolation and stdlib-only design. Moving rendering to parent `worker/app.py` keeps `_SUBPROCESS_ENV_KEYS` strictly secret-free. |
| Keep `_enrich_custom_sync_items` with a smaller retry cap | Locked user decision prohibits overwriting raw `site_brain_items` fields without separate rendered columns (Phase B #1). |
| Allow `viewer` to run free-text LLM agent with read-only tools | Locked user decision requires `viewer` to be strictly read-only with zero LLM-spending actions. |
| Keep `format_health_report` English-only | Leaks English headings/labels inside Arabic `render_site_fact_card(sections=["health"], lang="ar")`. |
| Fix `infra/docker-compose.yml` network isolation in Batch 11.1 | Deferred to a dedicated infra spec per locked user decision. |

---

## 7. Verification Plan

After implementation approval (and before any commit/push):

1. **All 18 stdlib `unittest` suites** (read-only mount inside `infra-worker` container on `infra_seo_net` against `postgres:5432`): expect **0 failures**.
2. **All Node.js workflow harnesses:** `node tests/wf03_js_harness.mjs`, `node tests/wf03_batch3_harness.mjs`, `node tests/wf03_batch5_harness.mjs`, `node tests/wf09_relay_harness.mjs` — expect exit code `0`.
3. **Host `pytest` targeted checks:** `tests/test_js_rendering.py`, `tests/test_body_limits_and_crawl.py`, `tests/test_extractor.py`, `tests/test_publish_undo.py`, `tests/test_sanitize.py` — expect all pass.
4. **Static guardrails & secret scan:** zero real client domains/aliases/live chat IDs in dirty `worker/` or `tests/` (excluding allowlisted `worker/subdomains.py` CMS fingerprinting and `FORBIDDEN` tuple definition); zero secrets in `git diff`.
5. **DB cleanliness check:** verify 0 leftover synthetic rows in `bot_sessions`, `telegram_onboarding_state`, `bot_dedupe`, `tenants`, and `llm_usage_logs`.
6. **Live rollout verification (after user review & approval):**
   - Rebuild/recreate worker: `docker compose -f infra/docker-compose.yml up -d --build worker` (preserving `infra/.env` Gemini settings).
   - Sync WF03: `uv run python scripts/sync_n8n_workflows.py n8n-workflows/03_weekly_audit_cwv_geo_aeo.json` (preserving placeholder tokens).
   - Verify `seo_worker` `/health`, `seo_n8n` `/healthz`, and one read-only Gemini tool-calling smoke check (no Telegram send unless requested).

---

## 8. Risks, Rollout & Rollback Plan

- **Implementation order (small reversible batches):**
  1. WS-7 + WS-8 (`llm_orchestrator.py`, `cro_audit.py`)
  2. WS-3 + WS-4 + WS-5 (`crawl4ai_client.py`, `openaeo_site_check.py`, `app.py`, `audit.py`)
  3. WS-6 (`repo.py`, `composer.py`)
  4. WS-1 + WS-2 + WS-9 (`urls.py`, `state.py`, `onboarding.py`, `commands.py`, `service.py`, `agent.py`)
  5. WS-10 (`03_weekly_audit_cwv_geo_aeo.json`, `tests/test_batch2_integrity.py`)
  6. WS-11 (`tests/test_bot_batch10_2.py`, `tests/test_bot_batch11_agent.py`, `tests/test_js_rendering.py`, `tests/wf03_*.mjs`)
- **Key risks:**
  - *WF03 sync restarts `seo_n8n`:* brief interruption to active webhook requests; run during quiet window.
  - *`_continuation_key()` secret precedence change:* switching from `WORKER_TOKEN` to `VAULT_KEY` invalidates any in-flight HMAC continuation tokens minted immediately before rebuild (15-min TTL). Benign on rollout; users simply re-run `/audit` if in flight.
  - *`workflow_name` delimiter matching (`~ '[|]u:<uuid>([|]|$)'`):* strictly safe because UUIDs are fixed 36-char hex+hyphen strings validated by `_UUID_RE`, `|` is stripped from caller-supplied `workflow` names, and regex anchors require either `|` or end-of-string after each tag.
  - *`seo_worker` 512M RAM limit:* moving Crawl4AI rendering to parent `worker/app.py` removes `httpx`/`bs4` from child `openaeo_site_check.py` subprocesses, reducing RSS slightly compared to the dirty tree.
- **Rollback:** All changes are pure code/workflow edits with zero DB migrations. Revert modified files to `HEAD` (or previous Batch 11 backup), rebuild `seo_worker`, and re-sync WF03 if needed.

---

## 9. Open Questions — Resolved by User Approval

1. **`viewer` access:** **Resolved.** Strictly read-only allowlist: `/help`, `/sites`, `/health`, `/status`, `/queue`, `/pending`. `/cancel` and `confirm_cancel` are removed/blocked. Blocked actions must produce zero LLM calls and zero DB writes.
2. **Fallback cap defaults:** **Resolved.** Approved: `LLM_USER_FALLBACK_MONTHLY_CAP=100000`, `LLM_TENANT_FALLBACK_MONTHLY_CAP=500000`, `LLM_UNSCOPED_GLOBAL_MONTHLY_CAP=200000` (env-configurable positive ints, fail closed, global cap sums all `site_id IS NULL` rows, surfaced in `/status`).
3. **Legacy `compose_qa_reply` + `ActionPlanDraft`:** **Resolved.** Keep for Batch 11.1 only, marked `# DEPRECATED` with zero new production callers; retire in separate cleanup after 11.1 is green.
4. **`LLM_FREE_MODEL`:** **Resolved.** Confirmed NOT a Gemini fallback model. Keep `.env` unchanged; never inject `LLM_FREE_MODEL` or `openrouter/free` on non-OpenRouter endpoints; test with real Google base URL shape; run one read-only tool-calling smoke check during rollout inspecting `llm_usage_logs` for model/status only.
