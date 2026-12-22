# Phase B #1 — Data Provenance & Quota Layer Specification

- **Status:** Approved — Implementing Phase B #1
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Clean `main` at `HEAD` `7363195` (`feat(bot,batch11.1): add bounded tool-calling agent, JS rendering fallback, and hardening fixes`)
- **Prior Spec:** [batch-11.1-hardening.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost&Rank/seo-geo-aeo-platform/docs/designs/batch-11.1-hardening.md)
- **Scope:** Design specification for the centralized data provenance registry, fetch/quota/backoff/cache layer, PSI/CrUX caching proxy, additive Site Brain `rendered_*` columns, and read-only provenance surfacing in reports and `/status`. **Zero Phase B #2–#7 features.**
- **Referenced Hard Guardrails:**
  - **Guardrail #5:** Do NOT mutate existing live client rows in Postgres. Never delete real `tg:*` dedupe rows.
  - **Guardrail #7:** Do NOT edit `infra/docker-compose.yml`, `infra/.env`, `cloudflared`, or `db/migrations/*` unless explicitly approved for that batch.

---

## 1. Executive Summary & Non-Goals

Phase B #1 establishes a single, multi-tenant **Data Provenance & Quota Layer** in PostgreSQL (`seo_brain`) and `worker/` so every external or derived signal across the platform carries explicit reliability classification (`authoritative`, `proxy`, `unverified`), fetch status, quota/backoff state, timestamps, blocked/CAPTCHA tracking, and retention bounds.

It also adds **separate, non-destructive `rendered_*` columns** to `site_brain_items` so JavaScript-rendered evidence can be stored alongside raw HTML without ever overwriting raw `body_text`, `title`, `meta_description`, or `json_ld` — fulfilling the deferral locked in Batch 11.1.

### 1.1 Explicit Non-Goals (Out of Scope for Phase B #1)

- **No backlink crawler or Common Crawl link graph** (Phase B #2). Only the `first_party_backlinks` catalog row is seeded in `data_sources`.
- **No full GSC query-level rank worker or OpenSERP** (Phase B #3). Existing daily GSC/GA4/Bing syncs only gain fetch/gap tracking.
- **No bulk/queued Crawl4AI rendering scale or auto-scroll hooks** (Phase B #4).
- **No Microsoft Clarity onboarding, `axe-core` accessibility runner, or `web-vitals` RUM endpoint** (Phase B #5). Only `clarity` and `first_party_rum` catalog rows are seeded in `data_sources`.
- **No GEO probe redesign** (Phase B #6).
- **No paid external data APIs** (only the existing LLM API is permitted as a paid external dependency) and **no heavyweight self-hosted platforms** (no Redis, GrowthBook, PostHog, OpenReplay, Perplexica/Ollama, or Lighthouse farms).
- **No live client row mutation** in the migration or validation tests.

---

## 2. Current State Audit (at `HEAD` `7363195`)

| Area | Current State in Repo | Provenance / Quota Gap |
|---|---|---|
| `db/schema.sql` + migrations `001`–`018` | 27 tables in `seo_brain`. `schema_migration_markers` tracks `014_legacy_28d_marked`. `llm_usage_logs` (migration `012`) tracks LLM tokens/costs/fallbacks. `site_audit_snapshots` (migration `016`) stores append-only audit JSON. | No unified registry of data sources, no fetch audit table, no quota/backoff table, no structured `data_gaps` table. |
| `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json` (`PageSpeed Insights v5 Check`) | Calls `https://www.googleapis.com/pagespeedonline/v5/runPagespeed?...&strategy=mobile` directly from `seo_n8n` using `PAGESPEED_API_KEY`. | Zero caching by URL/strategy/device/locale, zero 429 exponential backoff, zero concurrency cap, zero per-site quota tracking. `PAGESPEED_API_KEY` is only passed to `seo_n8n` (`infra/docker-compose.yml:74`), not `seo_worker`. |
| `worker/search_connectors.py` | `sync_gsc_metrics`, `sync_ga4_metrics`, `sync_bing_metrics` return status dicts to `/sync/search-metrics` caller only. Raw `exc` is logged/returned in `google_token` (`:97`), `resolve_gsc_property` (`:130`), `sync_gsc_metrics` (`:188`), `sync_ga4_metrics` (`:268`), and `sync_bing_metrics` (`:327-328`, which passes `?apikey=...` as a query parameter). | Sync skips/errors/rate limits are never persisted as structured fetch/gap records; raw `str(exc)` can leak API keys, tokens, or credentials into logs or responses. |
| `worker/crawl4ai_client.py` | `render_url(...)` returns `dict | None` with SSRF, redirect, byte-cap, status, and challenge protections (Batch 11.1). | Binary `None` return loses whether a failure was `captcha`, `blocked`, `timeout`, `ssrf_blocked`, `byte_cap_exceeded`, or `error`; nothing persisted in Postgres. |
| `worker/keyword_research.py` | `_searxng_search` catches all exceptions and returns `([], [])`. | Silent failure drops `searxng_serp` timeout/error provenance and creates no `data_gap`. |
| `worker/store.py` (`site_brain_items`) | Only raw columns exist: `title`, `meta_title`, `meta_description`, `body_text`, `json_ld`, `search_text`, `search_text_norm`. `load_site()` omits `tenant_id` (`store.py:66`). | Cannot store rendered DOM evidence beside raw HTML without overwriting raw fields. Callers using `store.load_site()` must perform extra queries to get `tenant_id`. |
| `worker/llm_orchestrator.py` | Logs every attempt/budget block to `llm_usage_logs`. | Does not surface per-site `llm_budget_exceeded` in a unified `data_gaps` table. |
| `worker/bot/repo.py`, `composer.py`, `commands.py` | `/status` shows calendar counts, stuck jobs, monthly LLM calls/tokens/fallbacks/cost, and unscoped agent tokens/fallback cap. `_render_prices` shows raw HTML pricing or JS-shell warning. | Zero visibility into source quotas, PSI cache/backoff state, blocked/CAPTCHA events, open `data_gaps`, or separate rendered-DOM `[proxy]` pricing evidence. |

---

## 3. Database Migration Specification (`db/migrations/019_data_provenance_quota.sql`)

> [!IMPORTANT]
> Requires explicit user approval before creating `db/migrations/019_data_provenance_quota.sql` or adding the initdb mount to `infra/docker-compose.yml` (Hard Guardrail #7).

### 3.1 Safety & Idempotency Rules
- Wrap role grants and conditional alters in idempotent `DO $$ ... END $$;` blocks; use `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`.
- **Zero `UPDATE` on existing live `site_brain_items` rows.** In PostgreSQL 16, `ADD COLUMN content_source TEXT NOT NULL DEFAULT 'raw_html'` is a metadata-only operation that does not rewrite live rows (respects Hard Guardrail #5).
- Record `'019_data_provenance_quota'` in `schema_migration_markers` with `ON CONFLICT (name) DO NOTHING`.

### 3.2 Exact DDL

```sql
-- Phase B #1: Centralized Data Provenance, Quotas, Data Gaps & Site Brain Rendered Columns
-- Idempotent; additive only; zero mutation of existing live client rows.

-- 1. Canonical registry of data sources and reliability classifications
CREATE TABLE IF NOT EXISTS data_sources (
    source_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    reliability_class TEXT NOT NULL
        CHECK (reliability_class IN ('authoritative', 'proxy', 'unverified')),
    cost_class TEXT NOT NULL
        CHECK (cost_class IN ('first_party', 'self_hosted', 'free_proprietary', 'paid_llm')),
    default_ttl_seconds INT NOT NULL DEFAULT 86400 CHECK (default_ttl_seconds >= 0),
    retention_days INT NOT NULL DEFAULT 90 CHECK (retention_days > 0),
    daily_quota_limit BIGINT NULL CHECK (daily_quota_limit IS NULL OR daily_quota_limit > 0),
    notes TEXT NOT NULL DEFAULT '',
    caveat_text TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO data_sources (
    source_key, display_name, reliability_class, cost_class,
    default_ttl_seconds, retention_days, daily_quota_limit, notes, caveat_text
) VALUES
    ('gsc', 'Google Search Console', 'authoritative', 'free_proprietary', 86400, 180, NULL,
     'Authoritative Google search clicks, impressions, CTR, and position.', 'Requires per-site OAuth or approved host-matched global fallback.'),
    ('ga4', 'Google Analytics 4', 'authoritative', 'free_proprietary', 86400, 180, NULL,
     'Authoritative site sessions and pageviews filtered by site host.', 'Requires per-site OAuth and ga4_property_id.'),
    ('bing_webmaster', 'Bing Webmaster Tools', 'authoritative', 'free_proprietary', 86400, 180, NULL,
     'Authoritative Bing search stats.', 'Requires BING_WEBMASTER_API_KEY.'),
    ('psi_lighthouse', 'PageSpeed Insights (Lighthouse Lab)', 'authoritative', 'free_proprietary', 86400, 90, 25000,
     'Lab performance score, LCP, CLS, TBT, TTFB.', 'Synthetic lab run; never conflate with CrUX field data. Daily cap is 25,000 keyed / 25 unkeyed.'),
    ('crux_field', 'Chrome UX Report (CrUX Field)', 'authoritative', 'free_proprietary', 86400, 90, 25000,
     'Real-user field LCP, INP, CLS percentiles.', 'Low-traffic origins return crux_no_data (unmeasured, not zero).'),
    ('cms_api', 'CMS Native API Adapter', 'authoritative', 'first_party', 3600, 180, NULL,
     'Direct CMS content sync (WordPress/Shopify/Salla/Zid/Vondera).', 'Requires valid per-site API credentials.'),
    ('raw_html_probe', 'Raw HTML HTTP Probe', 'authoritative', 'first_party', 3600, 90, NULL,
     'Non-JS HTTP fetch representing what non-JS AI crawlers see.', 'JS-shell pages appear thin/empty; raw findings remain authoritative for non-JS AEO.'),
    ('crawl4ai_render', 'Crawl4AI Headless Browser Render', 'proxy', 'self_hosted', 21600, 30, NULL,
     'Rendered DOM evidence for JS-heavy pages and CRO/UX audits.', 'Headless browser view does NOT change what non-JS AI crawlers see in raw HTML.'),
    ('searxng_serp', 'SearXNG Metasearch Proxy', 'proxy', 'self_hosted', 14400, 30, NULL,
     'Self-hosted metasearch for competitor discovery and GEO visibility proxies.', 'Merged engine ordering is NOT true Google rank.'),
    ('llm_api', 'LLM Orchestrator API', 'proxy', 'paid_llm', 0, 180, NULL,
     'Paid external LLM calls tracked in llm_usage_logs.', 'LLM outputs are prose/proxies; never authoritative for measured site metrics.'),
    ('clarity', 'Microsoft Clarity (Phase B #5 stub)', 'proxy', 'free_proprietary', 86400, 30, 10,
     'Planned heatmaps/session replay integration.', 'Aggregate-only Data Export API (10 req/day, 1-3 day window).'),
    ('first_party_rum', 'First-Party Web Vitals RUM (Phase B #5 stub)', 'authoritative', 'first_party', 0, 90, NULL,
     'Planned first-party web-vitals p75 collection.', 'Not yet active in Phase B #1.'),
    ('first_party_backlinks', 'First-Party Backlink Graph (Phase B #2 stub)', 'proxy', 'first_party', 86400, 180, NULL,
     'Planned Boost&Rank authority index.', 'Not Ahrefs DR; report coverage and freshness limits.')
ON CONFLICT (source_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    reliability_class = EXCLUDED.reliability_class,
    cost_class = EXCLUDED.cost_class,
    default_ttl_seconds = EXCLUDED.default_ttl_seconds,
    retention_days = EXCLUDED.retention_days,
    daily_quota_limit = EXCLUDED.daily_quota_limit,
    notes = EXCLUDED.notes,
    caveat_text = EXCLUDED.caveat_text,
    updated_at = NOW();
```

```sql
-- 2. Fetch history & compact response cache (tenant/site scoped)
CREATE TABLE IF NOT EXISTS source_fetches (
    fetch_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL REFERENCES data_sources(source_key),
    target_key TEXT NOT NULL DEFAULT '',
    cache_key TEXT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'ok', 'cached', 'skipped', 'rate_limited', 'blocked',
        'captcha', 'timeout', 'error', 'unverified'
    )),
    reliability_label TEXT NOT NULL
        CHECK (reliability_label IN ('authoritative', 'proxy', 'unverified')),
    http_status INT NULL,
    error_code TEXT NULL,
    error_detail TEXT NULL,
    latency_ms INT NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    rows_affected INT NOT NULL DEFAULT 0 CHECK (rows_affected >= 0),
    cached_payload JSONB NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NULL,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    CHECK (status IN ('ok', 'cached') OR reliability_label = 'unverified'),
    CHECK (length(target_key) <= 512),
    CHECK (error_detail IS NULL OR length(error_detail) <= 300)
);

CREATE INDEX IF NOT EXISTS idx_source_fetches_cache_lookup
    ON source_fetches (cache_key, fetched_at DESC)
    WHERE cache_key IS NOT NULL AND status = 'ok' AND cached_payload IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_source_fetches_site_source_at
    ON source_fetches (site_id, source_key, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_source_fetches_tenant_status_at
    ON source_fetches (tenant_id, status, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_source_fetches_expires_at
    ON source_fetches (expires_at)
    WHERE expires_at IS NOT NULL;

-- 3. Quota windows & exponential backoff state
CREATE TABLE IF NOT EXISTS source_quotas (
    quota_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_type TEXT NOT NULL CHECK (scope_type IN ('global', 'tenant', 'site')),
    scope_id TEXT NOT NULL,
    tenant_id UUID NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL REFERENCES data_sources(source_key),
    window_kind TEXT NOT NULL CHECK (window_kind IN ('hourly', 'daily', 'monthly')),
    window_start TIMESTAMPTZ NOT NULL,
    used_count BIGINT NOT NULL DEFAULT 0 CHECK (used_count >= 0),
    limit_count BIGINT NULL CHECK (limit_count IS NULL OR limit_count > 0),
    blocked_count INT NOT NULL DEFAULT 0 CHECK (blocked_count >= 0),
    rate_limited_count INT NOT NULL DEFAULT 0 CHECK (rate_limited_count >= 0),
    consecutive_failures INT NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    backoff_until TIMESTAMPTZ NULL,
    last_status TEXT NULL,
    last_error_code TEXT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (scope_type, scope_id, source_key, window_kind, window_start),
    CHECK (
        (scope_type = 'global' AND scope_id = 'global' AND tenant_id IS NULL AND site_id IS NULL)
        OR (scope_type = 'tenant' AND tenant_id IS NOT NULL AND site_id IS NULL AND scope_id = tenant_id::text)
        OR (scope_type = 'site' AND tenant_id IS NOT NULL AND site_id IS NOT NULL AND scope_id = site_id::text)
    )
);

CREATE INDEX IF NOT EXISTS idx_source_quotas_site_source
    ON source_quotas (site_id, source_key, window_start DESC);
CREATE INDEX IF NOT EXISTS idx_source_quotas_backoff
    ON source_quotas (source_key, backoff_until)
    WHERE backoff_until IS NOT NULL;

-- 4. Canonical per-site data gaps (deduped by site_id, source_key, gap_code)
CREATE TABLE IF NOT EXISTS data_gaps (
    gap_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL REFERENCES data_sources(source_key),
    gap_code TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning' CHECK (severity IN ('info', 'warning', 'critical')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    message TEXT NOT NULL,
    last_fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ NULL,
    occurrences INT NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    UNIQUE (site_id, source_key, gap_code),
    CHECK (length(message) <= 500)
);

CREATE INDEX IF NOT EXISTS idx_data_gaps_site_open
    ON data_gaps (site_id, status, severity, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_data_gaps_tenant_open
    ON data_gaps (tenant_id, status, last_seen_at DESC);

-- 5. Additive Site Brain rendered columns (metadata-only; zero rewrite of raw columns)
ALTER TABLE site_brain_items
    ADD COLUMN IF NOT EXISTS rendered_body_text TEXT,
    ADD COLUMN IF NOT EXISTS rendered_title TEXT,
    ADD COLUMN IF NOT EXISTS rendered_meta_description TEXT,
    ADD COLUMN IF NOT EXISTS rendered_json_ld JSONB,
    ADD COLUMN IF NOT EXISTS content_source TEXT NOT NULL DEFAULT 'raw_html',
    ADD COLUMN IF NOT EXISTS rendered_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'site_brain_items_content_source_check'
    ) THEN
        ALTER TABLE site_brain_items
            ADD CONSTRAINT site_brain_items_content_source_check
            CHECK (content_source IN ('raw_html', 'raw_and_rendered', 'cms_api'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_site_brain_rendered_at
    ON site_brain_items (site_id, rendered_at DESC)
    WHERE rendered_at IS NOT NULL;

-- 6. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE data_sources, source_fetches, source_quotas, data_gaps FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE data_sources, source_fetches, source_quotas, data_gaps TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE data_sources, source_fetches, source_quotas, data_gaps TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE data_sources, source_fetches, source_quotas, data_gaps FROM seo_app;
    END IF;
END $$;

-- 7. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('019_data_provenance_quota')
ON CONFLICT (name) DO NOTHING;
```

### 3.3 Compose Mount (Requires User Approval)
In `infra/docker-compose.yml`:
- Under `postgres.volumes`: add `../db/migrations/019_data_provenance_quota.sql:/docker-entrypoint-initdb.d/22_mig_019_data_provenance_quota.sql:ro`.
- Under `worker.environment`: add `PAGESPEED_API_KEY: ${PAGESPEED_API_KEY:-}` (reuses the existing `.env` variable already passed to `seo_n8n`; zero edits to `infra/.env`).

---

## 4. Proposed Architecture (6 Workstreams)

### WS-1 — Core Provenance, Quota, Backoff & Sanitization Module (`worker/provenance.py`)

**Responsibilities:** Single entry point for secret-safe logging, reliability labeling, caching, atomic quota reservation & backoff enforcement, data-gap lifecycle, RBAC-scoped summaries, and retention pruning. All `conn=None` parameters accept an optional **`psycopg2` connection** (matching `worker/bot/repo.py:_cursor(conn)`); when `None`, the helper opens and closes its own pooled connection.

**Public API:**
- `MAX_CACHE_PAYLOAD_BYTES = 262_144` (256 KB hard cap on `cached_payload`).
- `SOURCE_RELIABILITY_DEFAULTS: dict[str, str]` mirroring `data_sources.reliability_class` (fallback `"unverified"` for unknown sources).
- `sanitize_target_key(value: str | None, max_len: int = 512) -> str`: parses URLs, strips query parameters whose lowercased name is in `{"key", "apikey", "api_key", "token", "access_token", "secret", "client_secret", "refresh_token", "password", "auth", "sig", "signature"}`, strips URL userinfo, and truncates to `max_len`.
- `sanitize_error_detail(text: str | None, max_len: int = 300) -> str`: redacts `apikey`, `key`, `api_key`, `access_token`, `refresh_token`, `client_secret`, `token`, `x-api-key` (both `=` and `:` separators, plus URL-encoded `%3D`/`%3A`), and `Authorization: Bearer ...`, then truncates to `max_len`.
- `compute_cache_key(tenant_id: str | None, site_id: str | None, source_key: str, target_url: str, *, strategy: str = "", device: str = "", locale: str = "") -> str`: returns `sha256` hex digest of canonicalized JSON `[tenant_id, site_id, source_key, normalized_url, strategy.lower(), device.lower(), locale.lower()]`. Scoping by `(tenant_id, site_id)` guarantees zero cross-tenant cache reads or timing leakage. *(Per Approved Decision #3, `device` is included in the canonical cache key; `check_psi` also rejects `device != strategy`.)*
- `get_cached_fetch(cache_key: str, *, conn=None) -> dict[str, Any] | None`: queries `source_fetches` where `cache_key = %s AND status = 'ok' AND cached_payload IS NOT NULL AND expires_at > NOW()` ordered by `fetched_at DESC LIMIT 1`. On cache hit, performs a best-effort in-place counter bump on the cached row (`UPDATE source_fetches SET meta = jsonb_set(meta, '{cache_hits}', to_jsonb(COALESCE((meta->>'cache_hits')::int, 0) + 1)) WHERE fetch_id = %s`) and **does NOT insert a duplicate `source_fetches` row**.
- `record_fetch(*, source_key: str, status: str, tenant_id: str | None = None, site_id: str | None = None, target_key: str = "", cache_key: str | None = None, reliability_label: str | None = None, http_status: int | None = None, error_code: str | None = None, error_detail: str | None = None, latency_ms: int = 0, rows_affected: int = 0, cached_payload: dict[str, Any] | None = None, ttl_seconds: int | None = None, meta: dict[str, Any] | None = None, conn=None) -> str | None`:
  - Best-effort: catches DB errors and logs `type(exc).__name__` only (never fails the caller's primary audit/sync).
  - Enforces reliability invariant: if `status not in ("ok", "cached")`, forces `reliability_label = "unverified"`.
  - Drops `cached_payload` (setting it to `None` and recording `meta["cache_dropped"] = "payload_too_large"`) if JSON-encoded size exceeds `MAX_CACHE_PAYLOAD_BYTES`.
  - Sets `expires_at = NOW() + make_interval(secs => ttl_seconds)` when `ttl_seconds > 0` and `status == "ok"`.
  - Sanitizes `target_key` and `error_detail` before insert.
- `utc_day_window_start(now: datetime | None = None) -> datetime`: returns UTC midnight `YYYY-MM-DDT00:00:00+00:00`.
- `reserve_quota_slot(source_key: str, *, tenant_id: str | None = None, site_id: str | None = None, global_daily_limit: int | None = None, site_daily_limit: int | None = None, now: datetime | None = None, conn=None) -> dict[str, Any]`:
  - **Eliminates TOCTOU races** by atomically checking backoff and reserving `used_count += 1` in a **single PostgreSQL transaction** for `global` (`scope_id = 'global'`) and, when both `tenant_id` and `site_id` are provided, `site` (`scope_id = str(site_id)`):
    1. `INSERT ... INTO source_quotas (...) VALUES (..., 0, ...) ON CONFLICT (...) DO NOTHING` to ensure rows exist.
    2. Conditional atomic update:
       `UPDATE source_quotas SET used_count = used_count + 1, limit_count = COALESCE(%s, limit_count), updated_at = NOW() WHERE ... AND (backoff_until IS NULL OR backoff_until <= %s) AND (%s IS NULL OR used_count < %s) RETURNING used_count, limit_count`.
    3. If `global` succeeds but `site` fails (backoff or site quota exceeded), **`ROLLBACK`** the transaction so the `global` slot is NOT consumed, then read the failing row to return exact `reason` (`"backoff"` | `"quota_exceeded"`), `scope` (`"global"` | `"site"`), `backoff_until`, `used`, and `limit`.
  - Returns `{"allowed": bool, "reason": "backoff" | "quota_exceeded" | "quota_check_failed" | None, "scope": "global" | "site" | None, "backoff_until": str | None, "used": int, "limit": int | None}`.
  - Fails closed (`allowed=False, reason="quota_check_failed"`) on DB error when `source_key == "psi_lighthouse"` (protects external quota); fails open for internal/telemetry checks.
- `record_quota_outcome(source_key: str, *, status: str, tenant_id: str | None = None, site_id: str | None = None, error_code: str | None = None, retry_after_sec: int | None = None, now: datetime | None = None, conn=None) -> None`:
  - Updates **both** `global` (`scope_id = 'global'`) and `site` (`scope_id = str(site_id)`, when `tenant_id` & `site_id` are provided) rows for the current UTC daily window.
  - **Does NOT increment `used_count`** (already atomically incremented by `reserve_quota_slot`).
  - Increments `rate_limited_count` on `status == "rate_limited"`, `blocked_count` on `status in ("blocked", "captcha")`.
  - Deterministic exponential backoff:
    - `rate_limited`: `consecutive_failures += 1`; `delay = min(86400, max(int(retry_after_sec or 0), 300 * (2 ** min(failures - 1, 6))))` (5m → 10m → 20m → 40m → 80m → 160m → 320m, capped at 24h).
    - `timeout` / `error`: `consecutive_failures += 1`; if `consecutive_failures >= 2`, `delay = min(3600, 120 * (2 ** min(failures - 2, 4)))` (2m → 4m → 8m → 16m → 32m, capped at 1h).
    - `ok`: resets `consecutive_failures = 0`, `backoff_until = NULL`.
    - `cached` / `skipped`: no-op.
- `upsert_data_gap(*, tenant_id: str, site_id: str, source_key: str, gap_code: str, message: str, severity: str = "warning", last_fetch_id: str | None = None, conn=None) -> None`
- `resolve_data_gap(*, site_id: str, source_key: str, gap_code: str, conn=None) -> bool`
- `get_site_provenance_summary(site_id: str, *, tenant_id: str | None = None, conn=None) -> dict[str, Any]`:
  - Scopes queries by `site_id` (and `tenant_id` when supplied for defense-in-depth).
  - Returns `{"open_gaps": [...], "latest_fetches": {source_key: {status, reliability_label, fetched_at, error_code}}, "rendered_items_count": int}`.
- `get_status_provenance_summary(user: dict[str, Any], conn=None) -> dict[str, Any]`:
  - RBAC-scoped using the **database `users` row** (`user_id` lookup): restricts `source_fetches`/`data_gaps` to permitted sites/tenant (`u.is_platform_admin` OR same tenant `owner`/`admin` OR `user_site_access.can_chat`).
  - Gates `psi_global_used` / `psi_global_limit` strictly on the **DB `u.is_platform_admin` column** (never on a caller-supplied dict flag); non-admins receive `psi_global_used=None, psi_global_limit=None`.
  - Exact return shape:
    `{"open_gaps_count": int, "blocked_or_429_24h": int, "psi_state": "ok" | "cooling_down" | "quota_exceeded", "psi_global_used": int | None, "psi_global_limit": int | None}`.
- `prune_expired_records(*, batch_limit: int = 5000, conn=None) -> dict[str, int]`:
  - Bounded `UPDATE source_fetches SET cached_payload = NULL` (limit `batch_limit` via `ctid`) where `cached_payload IS NOT NULL AND expires_at < NOW() - INTERVAL '1 day'`.
  - Deletes `source_fetches` older than `data_sources.retention_days` (in bounded batches via `ctid` subquery so Postgres locks stay brief).
  - Deletes resolved `data_gaps` older than 90 days.
  - Deletes `source_quotas` daily windows older than 90 days.
  - Wired into existing `POST /reconcile` (WF 10 every 10 minutes), wrapped in `try/except` so a prune error never fails reconciliation, returning `{**stale, "provenance_pruned": pruned}`.

---

### WS-2 — PSI/CrUX Cache, Backoff & Concurrency Proxy (`worker/psi_client.py` + `POST /provenance/psi` + WF03)

**Env Configuration (all optional with safe defaults):**
- `PAGESPEED_API_KEY` (already in `infra/.env`; requires Compose passthrough to `worker`).
- `PSI_CACHE_TTL_SECONDS` (default `86400`, positive int).
- `PSI_SITE_DAILY_CAP` (default `10`, positive int).
- `PSI_GLOBAL_DAILY_CAP` (default `25000` when `PAGESPEED_API_KEY` is set, else `25`, positive int).
- `PSI_MAX_CONCURRENT` (default `2`, positive int, enforced via `threading.Semaphore`).

**`worker/psi_client.py:check_psi(...)`:**
```python
def check_psi(
    *,
    site_id: str,
    tenant_id: str,
    domain: str,
    url: str,
    strategy: str = "mobile",
    device: str = "mobile",
    locale: str = "en",
    force_refresh: bool = False,
    transport: httpx.BaseTransport | None = None,
    now_fn=None,
) -> dict[str, Any]:
```
1. **Validation & SSRF guard:** validate `strategy` in `("mobile", "desktop")`, `device` in `("mobile", "desktop")` with `device == strategy`, `locale` matching `^[a-z]{2}(?:-[A-Z]{2})?$`. Canonicalize `url`; reject userinfo (`user:pass@`) and non-standard ports (only `None`, `80`, `443` allowed); import `from adapters.shared.extractor_client import _resolve_public` and enforce `_resolve_public(url)` plus `same_site_host(url, domain)`. On failure, return WF03-compatible unverified envelope (`error={"code": 400, "message": "invalid_target"}`).
2. **Cache lookup (before quota & HTTP):** compute `cache_key` using `(tenant_id, site_id, "psi_lighthouse", url, strategy, device, locale)`. When `not force_refresh`, call `get_cached_fetch(cache_key)`. On hit:
   - Do **NOT** insert a new `source_fetches` row; `get_cached_fetch` best-effort increments `meta.cache_hits` on the cached row.
   - Return immediately with zero Google API call and zero quota decrement, attaching `provenance={"cache_hit": True, "fetched_at": ..., "expires_at": ..., "psi_status": "ok"}`.
3. **Atomic quota & backoff reservation:** call `reserve_quota_slot("psi_lighthouse", tenant_id=tenant_id, site_id=site_id, global_daily_limit=..., site_daily_limit=...)`. When `not allowed`:
   - Map `error.code`: **`429` ONLY when `reason == "quota_exceeded"`**; **`503` when `reason in ("backoff", "quota_check_failed")`** (so WF03 labels backoff/DB failures `unverified`, not `quota_exceeded`).
   - Return WF03-compatible unverified envelope: `{"error": {"code": 429 if reason == "quota_exceeded" else 503, "message": f"psi_{reason}"}, "provenance": {"cache_hit": False, "psi_status": reason, "backoff_until": check["backoff_until"]}}`.
   - Record `source_fetches` with `status=("rate_limited" if reason == "quota_exceeded" else "unverified")`, `reliability_label="unverified"`, `error_code=reason`.
   - When `reason == "quota_exceeded"`, upsert `data_gaps(source_key="psi_lighthouse", gap_code="psi_quota_exceeded", severity="warning")`; when `reason in ("backoff", "quota_check_failed")`, upsert `data_gaps(source_key="psi_lighthouse", gap_code="psi_unverified", severity="warning")`.
4. **Bounded outbound call:** acquire `_PSI_SEMAPHORE` (`timeout=15.0`); if acquisition times out, return unverified envelope (`error={"code": 503, "message": "psi_busy"}`). Call `GET https://www.googleapis.com/pagespeedonline/v5/runPagespeed` with params `url`, `strategy`, `locale`, plus `key` if configured (`timeout=45.0`). Never log the full URL or API key.
5. **Compaction (< 8 KB):** extract ONLY the keys consumed by WF03 `Merge CWV & AEO Findings`:
   - `lighthouseResult.categories.performance.score`
   - `lighthouseResult.audits` subset: `largest-contentful-paint`, `cumulative-layout-shift`, `interaction-to-next-paint`, `server-response-time`, `total-blocking-time`, `largest-contentful-paint-element`
   - `loadingExperience.overall_category` & `loadingExperience.metrics` (`LARGEST_CONTENTFUL_PAINT_MS`, `CUMULATIVE_LAYOUT_SHIFT_SCORE`, `INTERACTION_TO_NEXT_PAINT`)
6. **Provenance persistence:**
   - On HTTP 200:
     - Record `psi_lighthouse` (`status="ok"`, `reliability_label="authoritative"`, `cached_payload=compacted`, `ttl_seconds=PSI_CACHE_TTL_SECONDS`).
     - Resolve `psi_quota_exceeded` and `psi_unverified` gaps.
     - Determine CrUX presence from `loadingExperience.metrics`:
       - If **any** CrUX metric (`LARGEST_CONTENTFUL_PAINT_MS`, `CUMULATIVE_LAYOUT_SHIFT_SCORE`, `INTERACTION_TO_NEXT_PAINT`) has a non-`None` `percentile`: record `crux_field` (`status="ok"`, `reliability_label="authoritative"`), resolve `crux_no_data`.
       - Separately, if `INTERACTION_TO_NEXT_PAINT.percentile is None`: upsert `data_gaps(source_key="crux_field", gap_code="crux_inp_no_data", severity="info")`; else resolve `crux_inp_no_data`.
       - If **no** CrUX metric has a non-`None` `percentile`: record `crux_field` (`status="unverified"`, `reliability_label="unverified"`, `error_code="crux_no_data"`), upsert `data_gaps(source_key="crux_field", gap_code="crux_no_data", severity="info")`.
     - Call `record_quota_outcome(status="ok")` (resets `consecutive_failures=0`, `backoff_until=NULL` without double-incrementing `used_count`).
   - On HTTP 429: extract `Retry-After` header (if numeric seconds), record `source_fetches(status="rate_limited", http_status=429)`, call `record_quota_outcome(status="rate_limited", retry_after_sec=...)`, upsert `psi_quota_exceeded`, return `{"error": {"code": 429, "message": "Quota exceeded"}, "provenance": ...}`.
   - On timeout / 5xx / other error: sanitize error detail, record `source_fetches(status="timeout" | "error")`, call `record_quota_outcome(...)`, upsert `psi_unverified`, return `{"error": {"code": http_status or 502, "message": safe_err}, "provenance": ...}`.

**New Worker Endpoints (`worker/app.py`, `require_token` auth, NOT in `worker/bot/models.py:ALLOWED_WORKER_PATHS`):**
- `POST /provenance/psi` — body `{site_id: UUID, url: str, strategy: "mobile"|"desktop"="mobile", device: "mobile"|"desktop"="mobile", locale: str="en", force_refresh: bool=False}`. Loads site (404 if unknown/inactive), calls `psi_client.check_psi(...)`, and **always returns HTTP 200 JSON** envelope (errors carried inside `body.error` so WF03 `neverError: true` merges deterministically). Because it is omitted from `ALLOWED_WORKER_PATHS`, Telegram bot commands and `agent.py` **cannot** trigger live PSI calls.
- `GET /provenance/site/{site_id}` — loads site (404 if unknown/inactive), returns `provenance.get_site_provenance_summary(site_id, tenant_id=site.get("tenant_id"))`.

**WF03 Node Update (`n8n-workflows/03_weekly_audit_cwv_geo_aeo.json`):**
Exact changes to `PageSpeed Insights v5 Check`:
- `method`: `"POST"`
- `url`: `"http://worker:8000/provenance/psi"`
- `sendBody`: `true`, `specifyBody`: `"json"`
- `jsonBody`: `={{ JSON.stringify({ site_id: $('Load Active Sites').item.json.site_id, url: $('Run Worker AEO/GEO Audit').item.json?.canonical_origin?.canonical_url || ('https://' + $('Load Active Sites').item.json.domain + '/'), strategy: 'mobile', device: 'mobile', locale: 'en' }) }}`
- `authentication`: `"genericCredentialType"`, `genericAuthType`: `"httpHeaderAuth"`
- `credentials`: replace `httpQueryAuth` (`<PAGESPEED_CREDENTIAL_ID>`) with `httpHeaderAuth` (`<WORKER_AUTH_CREDENTIAL_ID>`)
- Preserve `onError: "continueRegularOutput"`, `options.timeout: 60000`, `options.response.response.neverError: true`.
- Because `check_psi` returns the exact PSI v5 JSON envelope shape (`lighthouseResult`, `loadingExperience`, or `error`), `Merge CWV & AEO Findings` requires **zero breaking changes** and preserves strict Lab-vs-CrUX separation.

---

### WS-3 — Existing Connector Fetch & Gap Tracking

| Module | Changes |
|---|---|
| `worker/store.py` | Add `s.tenant_id::text AS tenant_id` to `load_site()` SELECT (`store.py:66`). |
| `worker/search_connectors.py` | Add optional `tenant_id: str | None = None` to `sync_gsc_metrics`, `sync_ga4_metrics`, `sync_bing_metrics`. Replace **all** raw `str(exc)` log/return sites — `google_token` (`:97`), `resolve_gsc_property` (`:130`), `sync_gsc_metrics` (`:188-189`), `sync_ga4_metrics` (`:268-269`), and `sync_bing_metrics` (`:327-328`) — with `provenance.sanitize_error_detail(str(exc))` / `type(exc).__name__` (eliminating `?apikey=` and token leaks). Record `source_fetches` (`gsc`, `ga4`, `bing_webmaster`) and map reasons to `data_gaps`: `oauth_not_configured` / `google_token_error` → `gsc_oauth_unset` (`info`), `no_matching_property` → `gsc_property_unset` (`info`), `gsc_error` → `gsc_query_error` (`warning`), `ga4_property_unset` → `ga4_property_unset` (`info`), `ga4_error` → `ga4_query_error` (`warning`), `bing_api_key_unset` → `bing_api_key_unset` (`info`), `bing_error` → `bing_query_error` (`warning`). Resolve corresponding gap on `status == "ok"`. |
| `worker/crawl4ai_client.py` | Add `render_url_with_status(...) -> tuple[dict[str, Any] | None, dict[str, Any]]` returning structured metadata `{status, http_status, error_code, latency_ms}` where `status` distinguishes `ok`, `captcha`, `blocked`, `timeout`, `error`, `unverified`. Keep `render_url(...)` as a thin wrapper returning only the first tuple element (100% backwards-compatible). |
| `worker/keyword_research.py` | Add optional `tenant_id: str | None = None` to `discover_keywords(...)` and `_searxng_search(...)`; record `searxng_serp` fetch outcome (`proxy` on ok, `unverified` on timeout/error) + `searxng_probe_failed` gap when `site_id` & `tenant_id` are provided. |
| `worker/llm_orchestrator.py` | Keep `llm_usage_logs` unchanged as source of truth. On `TokenCapExceededError` with `site_id`, best-effort resolve `tenant_id` (passed or looked up) and upsert `data_gaps(source_key='llm_api', gap_code='llm_budget_exceeded')`. On subsequent `status='ok'` with `site_id`, best-effort resolve `llm_budget_exceeded`. |
| `worker/audit.py` | Keep `run_aeo_audit` raw-HTML scoring unchanged; when optional `site_id`/`tenant_id` are passed, record `raw_html_probe` fetch outcome (**including failure before re-raising `RuntimeError`**) and `crawl4ai_render` outcome (when rendering ran). |
| `worker/app.py` | Pass `tenant_id=site.get("tenant_id")` into `/sync/search-metrics`, `/audit/aeo`, and `/research/keywords` (in `/research/keywords`, resolve `site = store.load_site(req.site_id)` when `req.site_id` is supplied; never accept an untrusted caller `tenant_id`). Keep `/audit/cro-ux` on `site_id` only (`worker/cro_audit.py` needs no edit). In `/audit/openaeo`, move the `store.load_site` lookup above `_enrich_openaeo_report_with_render` if Open Question #4 is approved. Pass `content_source=("raw_html" if site.get("platform_adapter") == "custom" else "cms_api")` into `store.save_items(...)` in `/sync`. Wire `provenance.prune_expired_records()` inside `try/except` in `POST /reconcile`, returning `{**stale, "provenance_pruned": pruned}`. |

---

### WS-4 — Site Brain Rendered Provenance (`worker/store.py`, `worker/app.py`, `worker/bot/repo.py`)

1. **`worker/store.py:save_items(..., content_source: str | None = None)`:**
   - `/sync` in `worker/app.py` explicitly passes `content_source=("raw_html" if site.get("platform_adapter") == "custom" else "cms_api")`; direct callers omitting it default to `"raw_html"` if `prefix.startswith("custom")` else `"cms_api"`. `save_llms_txt` is unchanged.
   - On `INSERT`, write `content_source` and leave `rendered_*` / `rendered_at` as `NULL`.
   - On `ON CONFLICT (site_id, url) DO UPDATE`, **preserve** existing `rendered_body_text`, `rendered_title`, `rendered_meta_description`, `rendered_json_ld`, `rendered_at`, and update `content_source` using:
     ```sql
     content_source = CASE
         WHEN site_brain_items.rendered_at IS NOT NULL AND EXCLUDED.content_source = 'raw_html'
             THEN 'raw_and_rendered'
         ELSE EXCLUDED.content_source
     END
     ```
   - Note: when `allow_delete=True` removes deleted CMS URLs, their `rendered_*` columns are naturally removed with the row.
   - **Never** overwrite raw `body_text`, `title`, `meta_title`, `meta_description`, or `json_ld` with rendered DOM content.
2. **`worker/store.py:save_rendered_fields(site_id, url, *, rendered_body_text=None, rendered_title=None, rendered_meta_description=None, rendered_json_ld=None) -> bool`:**
   - **UPDATE-only** against an existing `(site_id, url)` row (never inserts synthetic rows); matches **normalized URL** (lowercased scheme/host, stripping `www.` and trailing slash) scoped strictly to `site_id`.
   - Writes only `rendered_body_text` (capped to 12,000 chars), `rendered_title` (capped to 300 chars), `rendered_meta_description` (capped to 500 chars), `rendered_json_ld`, `rendered_at = NOW()`, and `content_source = CASE WHEN content_source = 'cms_api' THEN 'cms_api' ELSE 'raw_and_rendered' END`.
   - Never modifies `body_text`, `title`, `meta_title`, `meta_description`, `json_ld`, `search_text`, `search_text_norm`, or `content_hash`.
3. **`worker/app.py:_enrich_openaeo_report_with_render(..., site_id: str | None = None)`:**
   - Continues to stage homepage & pricing renders locally inside the strict 25s budget (Batch 11.1 rule: zero partial evidence if budget exhausted; zero mutation of `problems`/`aeo_surface_score`).
   - When rendering succeeds within budget and a DB-verified `site_id` exists, optionally calls `store.save_rendered_fields(..., rendered_json_ld=None)` (gated by Open Question #4).
4. **`worker/bot/repo.py:get_site_context`:**
   - Queries raw columns AND `rendered_title, rendered_meta_description, rendered_body_text, content_source, rendered_at`.
   - Keeps `pricing_items` strictly derived from **raw** columns (`title`, `meta_description`, `body_text`).
   - Builds separate `rendered_pricing_items` strictly from **rendered** columns (`rendered_title`, `rendered_meta_description`, `rendered_body_text`), using a separate bounded query (or an `OR (rendered_at IS NOT NULL AND ...)` predicate so JS-shell rows with empty raw text and non-`/pricing` URLs are not filtered out before Python inspects rendered columns). Each entry is shaped `{url, title, price_snippet, source: "crawl4ai_render", reliability: "proxy", rendered_at}`.
   - Attaches `ctx["provenance"] = provenance.get_site_provenance_summary(sid, tenant_id=ctx.get("tenant_id"), conn=conn)`.

---

### WS-5 — Provenance & Gap Surfacing in Composer, Agent & `/status`

- **`worker/bot/composer.py`:**
  - `_render_prices`: keeps raw-HTML pricing and JS-shell warning **unchanged**. If `not pricing_items` and `rendered_pricing_items` exist, appends a separate clearly labeled line:
    - EN: `Rendered DOM [proxy] (raw HTML still unreadable to non-JS AI crawlers): ...`
    - AR: `المحتوى بعد JavaScript [proxy] (HTML الخام ما زال غير مقروء لمحركات الذكاء الاصطناعي بدون JS): ...`
  - `_render_telemetry(telemetry, reply_language, provenance=None)`: update signature and both call sites (`compose_qa_reply` line `918`, `render_site_fact_card` line `966`) to pass `ctx.get("provenance")`; appends open `data_gaps` (max 6, HTML-escaped) and compact source reliability tags (`authoritative` / `proxy` / `unverified`).
  - `format_health_report`: when `result.get("provenance")` or `open_gaps` is present, appends one compact localized line summarizing open gaps (preserving balanced HTML and existing EN/AR labels). *(No edit needed to `worker/correlate.py` or `worker/bot/agent.py`.)*
  - `site_fact_summary`: adds `"provenance": {"open_gaps_count": int, "sources": {k: v["reliability_label"]}, "rendered_prices_found": bool}`.
- **`worker/bot/repo.py` + `worker/bot/commands.py` (`/health` & `/status`):**
  - `commands._cmd_health` attaches `result["provenance"] = provenance.get_site_provenance_summary(site_id, tenant_id=site.get("tenant_id"))` (using the resolved `site` dict, never `user.get("tenant_id")`, so `platform_admin` cross-tenant checks work accurately) before calling `format_health_report`.
  - `repo.get_status_summary` attaches `"provenance": provenance.get_status_provenance_summary(user, conn=conn)`.
  - `commands._cmd_status` appends compact lines:
    - `Open data gaps: <b>N</b> · 24h blocked/CAPTCHA/429: <b>M</b>`
    - `PSI status: <b>{psi_state}</b>` (and only when `provenance["psi_global_used"] is not None`: `· global today: <b>used/limit</b>`)
  - Strictly preserves `viewer` read-only RBAC (0 DB writes, 0 LLM calls) and Telegram `<= 3900` chars limit.

---

### WS-6 — Verification & Test Plan

New stdlib suite: `tests/test_phase_b1_provenance.py` (using synthetic tenants/sites/UUIDs only; cleans up all synthetic rows in `tearDownClass`):
1. **Migration `019` tests:** idempotency (run twice), `CHECK` constraints (`status != 'ok'/'cached'` forces `reliability_label='unverified'`, `source_quotas` scope consistency, `content_source` enum), role grants (`seo_worker` RW, `seo_app` SELECT-only on the 4 new tables, `PUBLIC` revoked), zero mutation of pre-existing `site_brain_items` rows.
2. **`provenance.py` tests:** secret redaction (`apikey=`, `key=`, `access_token=`, `Bearer ...`), tenant-scoped `cache_key` isolation, cache payload 256 KB cap, quota window increments, exponential backoff curve (5m → 10m → ... capped at 24h) and reset on `ok`, `data_gaps` upsert + dedupe + auto-resolve, retention pruning (`prune_expired_records`), and RBAC scoping in `get_status_provenance_summary` (non-admin cannot see other tenants or global PSI counts).
3. **`psi_client.py` tests:** cache hit returns cached payload with 0 HTTP calls, cross-tenant cache miss isolation, HTTP 429 triggers backoff + `psi_quota_exceeded` gap + WF03-compatible error envelope, `crux_no_data` creates `crux_no_data` gap without degrading `psi_lighthouse`, SSRF/cross-host rejection, API key never logged or stored in `source_fetches`, concurrency semaphore bound.
4. **Site Brain rendered provenance tests:** `store.save_items` keeps raw fields and preserves existing `rendered_*`; `store.save_rendered_fields` is UPDATE-only and never touches raw `body_text`/`title`/`meta_description`/`json_ld`/`search_text`/`search_text_norm`; `repo.get_site_context` separates raw `pricing_items` from `rendered_pricing_items`.
5. **Connector & composer tests:** `search_connectors` records `gsc`/`ga4`/`bing_webmaster` fetches and redacts `apikey=` from errors; `crawl4ai_client.render_url_with_status` reports `captcha`/`blocked`/`timeout`; `composer._render_prices` preserves raw-HTML warning alongside `[proxy]` rendered pricing; `/status` renders provenance for `viewer` (0 DB writes, 0 LLM calls), `admin`, and `platform_admin`.
6. **Full regression baseline:** all 18 existing stdlib suites + new `test_phase_b1_provenance.py`, all 4 Node workflow harnesses (adding `/provenance/psi` envelope assertion to `wf03_batch5_harness.mjs`), 5 host `pytest` suites, secret scan, client-leak scan, and DB cleanliness check.

---

## 5. Exact Files to Create / Touch

| File | Action | Requires Explicit Approval? |
|---|---|---|
| `db/migrations/019_data_provenance_quota.sql` | Create | **Yes (Guardrail #7)** |
| `infra/docker-compose.yml` | Edit (mount `22_mig_019_data_provenance_quota.sql:ro`; pass `PAGESPEED_API_KEY` to `worker`) | **Yes (Guardrail #7)** |
| `worker/provenance.py` | Create | After spec approval |
| `worker/psi_client.py` | Create | After spec approval |
| `worker/store.py` | Edit (`tenant_id` in `load_site`, `content_source` in `save_items`, add `save_rendered_fields`) | After spec approval |
| `worker/search_connectors.py` | Edit (`tenant_id`, fetch/gap tracking, error secret redaction) | After spec approval |
| `worker/crawl4ai_client.py` | Edit (add `render_url_with_status`, keep `render_url` wrapper) | After spec approval |
| `worker/keyword_research.py` | Edit (optional `site_id`/`tenant_id` SearXNG fetch/gap tracking) | After spec approval |
| `worker/llm_orchestrator.py` | Edit (`llm_budget_exceeded` gap upsert/resolve on `site_id`) | After spec approval |
| `worker/audit.py` | Edit (optional `site_id`/`tenant_id` fetch tracking) | After spec approval |
| `worker/app.py` | Edit (`POST /provenance/psi`, `GET /provenance/site/{site_id}`, `tenant_id` wiring, `prune_expired_records` in `/reconcile`, optional `save_rendered_fields`) | After spec approval |
| `worker/bot/repo.py` | Edit (separate `rendered_pricing_items`, attach `provenance` to `get_site_context` and `get_status_summary`) | After spec approval |
| `worker/bot/composer.py` | Edit (additive `[proxy]` rendered pricing line, open `data_gaps` in `_render_telemetry`/`format_health_report`, provenance in `site_fact_summary`) | After spec approval |
| `worker/bot/commands.py` | Edit (attach `result["provenance"]` in `_cmd_health`, compact provenance/quota lines in `_cmd_status`) | After spec approval |
| `n8n-workflows/03_weekly_audit_cwv_geo_aeo.json` | Edit (`PageSpeed Insights v5 Check` → `POST http://worker:8000/provenance/psi`) | After spec approval |
| `tests/test_phase_b1_provenance.py` | Create | After spec approval |
| `tests/wf03_batch5_harness.mjs` | Edit (verify `/provenance/psi` envelope compatibility) | After spec approval |
| `tests/test_batch4_cleanup.py`, `test_batch5_hardening.py`, `test_batch7_correlation.py`, `test_batch8_wiring.py` | Edit only if compose migration mount assertion needs `22_mig_019` | After spec approval |

**Explicitly untouched:** `infra/.env`, `cloudflared`, `worker/correlate.py`, `worker/bot/agent.py`, `worker/bot/models.py` (`ALLOWED_WORKER_PATHS` intentionally excludes `/provenance/psi`), `db/migrations/001`–`018`.

---

## 6. Alternatives Rejected

| Alternative | Why Rejected |
|---|---|
| Add Redis for PSI caching & rate limiting | Adds a new container/dependency when PostgreSQL partial index `idx_source_fetches_cache_lookup` handles 1–50 sites cleanly in `< 5 ms`. |
| Store full multi-MB Lighthouse JSON in `cached_payload` | Bloats Postgres rapidly. Compacting to only the fields WF03 reads keeps rows `< 8 KB`. |
| Allow `seo_app` (n8n) to write directly to `source_fetches`/`source_quotas` | Bypasses secret sanitization, reliability invariant checks, and backoff math. Single-writer via `seo_worker` keeps invariants strict. |
| Backfill existing `site_brain_items` rows in migration `019` | Violates Hard Guardrail #5 (no live client row mutation). Postgres 16 `ADD COLUMN ... DEFAULT 'raw_html'` is metadata-only. |
| Allow Telegram bot to call `POST /provenance/psi` | Violates locked PSI decision ("do not call PSI per casual Telegram message"). Omitting it from `ALLOWED_WORKER_PATHS` enforces this at the schema layer. |

---

## 7. Risks, Rollout & Rollback Plan

- **Key risks:**
  - *`source_fetches` growth:* bounded by `cached_payload` 256 KB cap, PSI compaction (`< 8 KB`), no duplicate rows on cache hits, and `prune_expired_records()` invoked every 10 minutes by WF 10 (`POST /reconcile`).
  - *`PAGESPEED_API_KEY` absent on `worker`:* without adding it to `infra/docker-compose.yml`, `psi_client` would fall back to the `25/day` unkeyed quota. Explicitly requested in Open Question #2.
  - *Concurrent WF03 PSI runs:* bounded by `threading.Semaphore(PSI_MAX_CONCURRENT=2)` and WF03's existing serialized `batching`.
  - *Migration `019` applied to live DB:* strictly additive (`CREATE TABLE IF NOT EXISTS` + metadata-only `ADD COLUMN`), zero row rewrites, backward-compatible with `7363195`.
- **Rollout sequence (after approval):**
  1. Apply `db/migrations/019_data_provenance_quota.sql` to `seo_brain` and verify tables/constraints/grants.
  2. Implement WS-1 → WS-2 → WS-3 → WS-4 → WS-5 → WS-6 in small reversible batches.
  3. Rebuild `seo_worker` (preserving `infra/.env` Gemini settings) and sync WF03 via `scripts/sync_n8n_workflows.py`.
  4. Run full verification (19 stdlib suites, 4 Node harnesses, 5 pytest suites, secret/client-leak scans, DB cleanliness check, read-only `/health` & `/healthz`).
  5. Run fresh Goldfish Code Review + Mean Review before presenting for commit approval.
- **Rollback:**
  - Revert application/workflow commits, rebuild `seo_worker`, re-sync WF03. Existing `019` tables and nullable `rendered_*` columns are completely inert and harmless to `7363195` (optional clean drop DDL can be provided if ever needed).

---

## 8. Open Questions for User Approval

1. **Migration & Compose mount:** Approve creating `db/migrations/019_data_provenance_quota.sql` and adding its read-only initdb mount (`22_mig_019_data_provenance_quota.sql:ro`) to `infra/docker-compose.yml`?
2. **`PAGESPEED_API_KEY` passthrough to `worker`:** Approve adding `PAGESPEED_API_KEY: ${PAGESPEED_API_KEY:-}` under `worker.environment` in `infra/docker-compose.yml` (reusing the existing key in `infra/.env` with zero `.env` edits) so WF03 routes PSI through cached/backoff-guarded `POST /provenance/psi`?
3. **PSI cache & quota defaults:** Confirm `PSI_CACHE_TTL_SECONDS=86400` (24h), `PSI_SITE_DAILY_CAP=10`, `PSI_GLOBAL_DAILY_CAP=25000` (keyed) / `25` (unkeyed), and `PSI_MAX_CONCURRENT=2`?
4. **Persisting `rendered_*` from `/audit/openaeo`:** Should `_enrich_openaeo_report_with_render(..., site_id=None)` best-effort persist rendered homepage/pricing evidence into matching existing `site_brain_items.rendered_*` rows via UPDATE-only `store.save_rendered_fields(..., rendered_json_ld=None)` (zero raw overwrite), or keep the columns write-ready only until Phase B #4?

### 8.1 Approved Decisions

1. **Migration & Compose mount — APPROVED:** Create `db/migrations/019_data_provenance_quota.sql` (additive, idempotent, no raw-row rewrite) and add `../db/migrations/019_data_provenance_quota.sql:/docker-entrypoint-initdb.d/22_mig_019_data_provenance_quota.sql:ro` to `infra/docker-compose.yml`. Preserve all existing mounts and compose guards; `seo_app` SELECT-only, `PUBLIC` revoked; do not edit `infra/.env`.
2. **`PAGESPEED_API_KEY` passthrough — APPROVED:** Add `PAGESPEED_API_KEY: ${PAGESPEED_API_KEY:-}` under `worker.environment` in `infra/docker-compose.yml`. Never print, log, edit `.env`, or add to `_SUBPROCESS_ENV_KEYS`.
3. **PSI defaults — APPROVED:** `PSI_CACHE_TTL_SECONDS=86400`, `PSI_SITE_DAILY_CAP=10`, `PSI_GLOBAL_DAILY_CAP=25000` (keyed) / `25` (unkeyed), `PSI_MAX_CONCURRENT=2` (all env-overridable). Cache by URL + strategy + device + locale. Return `429` only for quota exceeded and `503` for backoff/quota-check failure; keep excluded from `ALLOWED_WORKER_PATHS`; preserve Lab vs CrUX separation.
4. **Persisting `rendered_*` from `/audit/openaeo` — APPROVED (best-effort UPDATE-only):** Persist via `store.save_rendered_fields(..., rendered_json_ld=None)` only when `site_id` is known and a matching `site_brain_items` row exists. UPDATE-only, never INSERT, never overwrite raw `body_text`, `title`, `meta_description`, or `json_ld`. Label rendered pricing `[proxy]` and preserve raw-HTML AEO findings and scores unchanged.
