# Phase B #4 — JS Rendering Scale, Accessibility & RUM Design Specification

- **Status:** Approved — Implementing Phase B #4 (Cycle 2 patches verified in-place; see §10.6 for approved decisions)
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Clean `main` at `HEAD` `1a4d657` (`feat(visibility,phase-b3): add GSC and SearXNG visibility worker`)
- **Prior Specs:**
  - [batch-11.1-hardening.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/batch-11.1-hardening.md)
  - [phase-b1-data-provenance-quota.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b1-data-provenance-quota.md)
  - [phase-b2-backlink-index.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b2-backlink-index.md)
  - [phase-b3-visibility-rank.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b3-visibility-rank.md)
- **Scope:** Design specification for **four lean, multi-tenant capabilities** built inside the existing `seo_worker` + `seo_crawl4ai` stack:
  1. **JS Rendering Scale & Rendered-DOM Link Discovery** (`render_queue` Postgres `SKIP LOCKED`, bounded parallel Crawl4AI batches, lazy-load scroll hook, UPDATE-only `store.save_rendered_fields(...)` persistence).
  2. **Automated Accessibility Checks** (vendored `axe-core` injected into existing Crawl4AI runs; stored as partial automated findings, never WCAG compliance claims).
  3. **Microsoft Clarity Onboarding** (client-side snippet template, optional consent gate, passive install verification; zero Clarity API scraping or raw session storage).
  4. **First-Party `web-vitals` RUM** (minimal client snippet, public `POST /rum/collect` with strict size/origin/CORS/rate/bot/privacy guards, `rum_web_vitals_events` storage, `PERCENTILE_CONT(0.75)` p75 reporting strictly separated from PSI Lab and CrUX Field).
- **Referenced Hard Guardrails (inline):**
  - **Guardrail #1:** NEVER print, log, echo, or expose Telegram tokens, API keys, `VAULT_KEY`, `WORKER_TOKEN`, `.env` values, or decrypted credentials.
  - **Guardrail #4:** Zero hardcoded real client domains, aliases, brand names, or prices in `worker/` or `tests/`. Use synthetic fixtures.
  - **Guardrail #5:** Do NOT mutate existing live client rows in Postgres. Never delete real `tg:*` dedupe rows.
  - **Guardrail #6:** Do NOT send Telegram messages from the worker or during validation.
  - **Guardrail #7:** Do NOT edit `infra/docker-compose.yml`, `infra/.env`, `infra/Caddyfile`, `cloudflared`, or `db/migrations/*` until explicitly approved for this batch.
  - **Guardrail #8:** Preserve deterministic guarantees (measured data only, Lab vs CrUX vs RUM separation, raw vs rendered HTML AEO separation, never overwrite raw `site_brain_items`, zero invisible BiDi inside Telegram `<code>`, balanced Telegram HTML `<= 3900` chars).
  - **Guardrail #9 & #10:** No paid data APIs (LLM API is the only paid external dependency allowed). Free proprietary services (Clarity, GSC, GA4, Bing Webmaster Tools, PSI/CrUX) are allowed pragmatically.
  - **Guardrail #11:** No heavyweight self-hosted platforms (no GrowthBook, PostHog self-host, OpenReplay, Perplexica/Ollama, Lighthouse farms, Novexity, CAPTCHA-solving services, or free proxy pools).
  - **Guardrail #12:** No CAPTCHA bypassing. Detect challenge/blocked pages, mark `blocked`/`captcha`/`rate_limited` with `reliability_label='unverified'`, back off, and fall back.

---

## 1. Executive Summary, Scope & Explicit Non-Goals

Phase B #1 established the provenance layer and added **separate rendered columns** on `site_brain_items` (`rendered_body_text`, `rendered_title`, `rendered_meta_description`, `rendered_json_ld`, `content_source`, `rendered_at`) plus `store.save_rendered_fields(...)` (UPDATE-only). Phase B #2 added focused backlinks; Phase B #3 added GSC + SearXNG visibility.

Phase B #4 turns the existing `seo_crawl4ai` container and lean `seo_worker` FastAPI app into a scalable, privacy-safe **rendering, accessibility, Clarity-onboarding, and first-party RUM** subsystem without adding a single new Docker container or paid API:

1. **JS Rendering Scale (`worker/rendering/`):** replaces the legacy 20-page synchronous cap with a durable Postgres `FOR UPDATE SKIP LOCKED` queue (`render_queue`), bounded concurrency (`max_workers=2`, matching `seo_crawl4ai`'s `MAX_CONCURRENT_TASKS=2`), lazy-load scroll hook, and rendered-DOM internal link discovery for SPA routes — writing **only** to `rendered_*` columns via `store.save_rendered_fields(...)` so raw HTML AEO findings stay 100% intact.
2. **Automated Accessibility (`worker/rendering/accessibility.py`):** injects vendored `worker/assets/axe.min.js` (SHA-256 verified, zero runtime CDN fetches) into existing Crawl4AI runs, mapping WCAG 2.0/2.1 A/AA + best-practice violations into `accessibility_audits` with explicit *"partial automated check; not full WCAG compliance"* caveats.
3. **Microsoft Clarity Onboarding (`worker/telemetry/clarity.py`):** stores per-site `clarity_project_id` and consent flag in a new `site_telemetry_config` table (no `ALTER TABLE sites`), generates an installable snippet (with optional consent gate), and records passive install status (`verified` / `missing_on_site`) from rendered/raw HTML checks.
4. **First-Party `web-vitals` RUM (`worker/telemetry/rum.py`):** provides a lightweight `web-vitals` client snippet (`LCP`, `INP`, `CLS`, `TTFB`), a hardened public `POST /rum/collect` (+ `OPTIONS /rum/collect`) endpoint, Postgres storage (`rum_web_vitals_events`), and `PERCENTILE_CONT(0.75)` p75 aggregation strictly separated from PSI Lab and CrUX Field.

### 1.1 Explicit Non-Goals (Out of Scope for Phase B #4)

- **No full browser automation platform / authenticated user journeys** (no login/checkout scripting, no Playwright cluster, no new headless container).
- **No Redis queue** (Postgres `SKIP LOCKED` handles MVP concurrency `<= 2` with zero extra infra).
- **No paid RUM or session replay** (no Datadog, SpeedCurve, Sentry, LogRocket, Hotjar, FullStory).
- **No self-hosted session replay or experiment platforms** (no OpenReplay, PostHog, GrowthBook).
- **No server-side Clarity API scraping** and **no raw session/heatmap storage** in Postgres.
- **No mutation of raw `site_brain_items` fields** (`body_text`, `title`, `meta_title`, `meta_description`, `json_ld`, `search_text`, `search_text_norm`, `content_hash`) and **no change to `worker/correlate.py` `WEIGHTS`**.
- **No new n8n workflow** in Phase B #4 (API/CLI-triggered only).
- **No Telegram messages sent from the worker** and **no new Telegram slash command** unless explicitly approved in Open Question #3.
- **No Phase B #5–#7 features** (no GEO LLM-probe redesign, no unified dashboard/scheduled reports).

---

## 2. Current State Audit (at `HEAD` `1a4d657`) & Reuse Matrix

| Existing Asset | Current Capability / Constraint | How Phase B #4 Reuses It / Minimal Edits |
|---|---|---|
| `worker/crawl4ai_client.py` | `render_url_with_status(url, timeout=15.0, wait_ms=2500, viewport_width=1440, viewport_height=900, screenshot=False, allowed_host=None, max_attempts=1)` with `_resolve_public`, `same_site_host`, `is_challenge_page`, `MAX_CRAWL4AI_RESPONSE_BYTES=12MB`, `MAX_RENDERED_HTML_BYTES=5MB`, `MAX_RENDERED_TEXT_CHARS=200_000`. | **Extend backward-compatibly** with `scroll_lazy: bool = False` (bounded 4-step scroll, `<= 2000ms` extra) and `js_code: str | None = None` (returning bounded `js_execution_result`, `<= 512 KB`, in rendered dict). Preserve every existing SSRF, redirect, challenge, byte-cap, and timeout guard. |
| `worker/store.py:200-252` | `save_rendered_fields(site_id, url, *, rendered_body_text, rendered_title, rendered_meta_description, rendered_json_ld) -> bool` is **UPDATE-only** and never touches raw columns. `load_site(site_id)` **omits `site_id`** from its returned dict (`:66-72`). | Directly reused by `worker/rendering/runner.py`. Callers always pass `sid = str(req.site_id)` explicitly alongside `site`. |
| `worker/app.py:110-163` | `/sync` already preserves raw `site_brain_items` and returns `"rendered_pages": 0` (Batch 11.1). | Leave `/sync` untouched (it remains fast and raw-authoritative). Rendering runs asynchronously via `/rendering/queue/seed` + `/rendering/queue/run`. |
| `worker/provenance.py` | `reserve_quota_slot(source_key, *, tenant_id, site_id, global_daily_limit, site_daily_limit, conn)` (fails closed on DB error for `psi_lighthouse`, `gsc_query_analytics`, `searxng_visibility`). `record_quota_outcome` backs off immediately on `rate_limited` and on `new_failures >= 2` for `blocked`/`captcha`/`timeout`/`error`. `source_fetches.status` CHECK omits `'partial'`. `prune_expired_records()` uses unconditional `SAVEPOINT`s. | Add `'axe_accessibility': 'proxy'` to `SOURCE_RELIABILITY_DEFAULTS`. Extend fail-closed list in `reserve_quota_slot` to include `'crawl4ai_render'` and `'axe_accessibility'`. Append 4 unconditional-`SAVEPOINT` Phase B #4 retention ops to `prune_expired_records()`. |
| `worker/Dockerfile` | `COPY worker ./worker` runs as `USER nobody`. Zero Parquet/Node/Playwright deps inside `seo_worker`. | Bundled `worker/assets/axe.min.js` + `worker/assets/axe.version.json` are copied automatically into `/app/worker/assets/` with zero new pip deps or Dockerfile changes. |
| `infra/docker-compose.yml` | `seo_crawl4ai` runs with `MAX_CONCURRENT_TASKS: "2"`, `memory: 1536M`, `CRAWL4AI_API_TOKEN` auth. `postgres.volumes` ends at `24_mig_021_visibility_rank.sql:ro`. | Only proposed compose change: add `25_mig_022_rum_metrics.sql:ro` under `postgres.volumes`. Zero new containers; zero `.env` edits. |
| `infra/Caddyfile` | Exposes **only** `@webhooks path /webhook/*` → `n8n:5678`; everything else returns `403`. `seo_worker` is **not** publicly exposed. | Propose narrow opt-in `@rum` rule routing **only** `POST`/`OPTIONS /rum/collect` → `worker:8000` (pending Open Question #2). All other worker routes stay private. |
| `worker/bot/models.py:18-31` | `ALLOWED_WORKER_PATHS` allowlists Telegram-triggerable worker routes. | All `/rendering/*`, `/accessibility/*`, `/telemetry/*`, and `/rum/*` routes are **excluded** from `ALLOWED_WORKER_PATHS`. |
| `worker/bot/commands.py:_cmd_health` | Telegram `/health` attaches `provenance`, `backlink_summary`, `visibility_summary` (**never** unauthenticated `GET /health` in `worker/app.py:52`). | Optional read-only `telemetry_summary` lines in Telegram `/health` and `site_fact_summary` (gated on Open Question #3). |

### 2.1 Provenance `source_key` Usage Rules

- **`crawl4ai_render`** (`proxy` / `self_hosted`): JS-rendered DOM fetches and `render_queue` jobs. Raw HTML (`raw_html_probe`) stays `authoritative` for non-JS AI crawlers.
- **`axe_accessibility`** (`proxy` / `self_hosted`): automated `axe-core` checks injected into rendered pages.
- **`clarity`** (`proxy` / `free_proprietary`): activated from Phase B #1 stub for client-side onboarding & passive install checks only (never server-side API scraping).
- **`first_party_rum`** (`authoritative` / `first_party`): activated from Phase B #1 stub for real-user `web-vitals` events collected via `POST /rum/collect`. Strictly distinct from `psi_lighthouse` (lab) and `crux_field` (Chrome UX Report field).

---

## 3. Data Model — Additive Migration `db/migrations/022_rum_metrics.sql`

> [!IMPORTANT]
> Requires explicit user approval before creating `db/migrations/022_rum_metrics.sql` or adding its initdb mount to `infra/docker-compose.yml` (Guardrail #7).

### 3.1 Safety, Idempotency & Multi-Tenancy Rules

- Purely additive: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `ON CONFLICT (...) DO UPDATE/NOTHING`, and `DO $$ ... END $$;` grant block.
- **Zero `ALTER`, `UPDATE`, or `DELETE` on existing tables** (`sites`, `site_brain_items`, `search_cwv_metrics`, `search_performance_metrics`, `backlink_edges`, `gsc_query_positions`, etc.) — Guardrail #5.
- Every new table carries `tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE` and `site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE`.
- Single-writer privilege model matching migrations `019`, `020`, `021`:
  - `REVOKE ALL FROM PUBLIC` on all 4 new tables and sequence `rum_web_vitals_events_event_id_seq`.
  - `seo_worker`: `SELECT, INSERT, UPDATE, DELETE` + sequence `USAGE, SELECT`.
  - `seo_app`: `SELECT` only (plus explicit `REVOKE INSERT, UPDATE, DELETE`).
- Records `'022_rum_metrics'` in `schema_migration_markers`.

### 3.2 Exact DDL

```sql
-- Phase B #4: JS Rendering Scale Queue, Automated Accessibility, Clarity Config & First-Party RUM
-- Idempotent; additive only; zero mutation of existing live client rows.

-- 1. Register / activate Phase B #4 provenance sources in data_sources
INSERT INTO data_sources (
    source_key, display_name, reliability_class, cost_class,
    default_ttl_seconds, retention_days, daily_quota_limit, notes, caveat_text, is_active
) VALUES
    ('crawl4ai_render', 'Crawl4AI Headless Browser Render', 'proxy', 'self_hosted',
     21600, 30, 500,
     'Queued/batched rendered DOM evidence and SPA internal link discovery via existing seo_crawl4ai.',
     'Proxy rendered view; does NOT change what non-JS AI crawlers see in raw HTML.',
     TRUE),
    ('axe_accessibility', 'axe-core Automated Accessibility Check', 'proxy', 'self_hosted',
     86400, 90, 200,
     'Vendored axe-core WCAG 2.0/2.1 A/AA + best-practice checks injected into Crawl4AI runs.',
     'PARTIAL AUTOMATED CHECK ONLY: does NOT establish full WCAG compliance (manual testing required).',
     TRUE),
    ('clarity', 'Microsoft Clarity (Client-Side Onboarding)', 'proxy', 'free_proprietary',
     86400, 30, 10,
     'Client-side snippet configuration and passive installation verification only.',
     'Proprietary Microsoft-hosted recordings (30d) & heatmaps (9m/100k); no raw session data stored here.',
     TRUE),
    ('first_party_rum', 'First-Party Web Vitals RUM', 'authoritative', 'first_party',
     0, 90, NULL,
     'Direct real-user LCP, INP, CLS, and TTFB beacons collected via POST /rum/collect.',
     'Sampled first-party field telemetry (p75 requires >= 20 samples); distinct from PSI Lab and CrUX Field.',
     TRUE)
ON CONFLICT (source_key) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    reliability_class = EXCLUDED.reliability_class,
    cost_class = EXCLUDED.cost_class,
    default_ttl_seconds = EXCLUDED.default_ttl_seconds,
    retention_days = EXCLUDED.retention_days,
    daily_quota_limit = EXCLUDED.daily_quota_limit,
    notes = EXCLUDED.notes,
    caveat_text = EXCLUDED.caveat_text,
    is_active = EXCLUDED.is_active,
    updated_at = NOW();

-- 2. Postgres SKIP LOCKED queue for scalable JS rendering & SPA link discovery
CREATE TABLE IF NOT EXISTS render_queue (
    render_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    url TEXT NOT NULL CHECK (length(url) <= 1024),
    url_hash TEXT NOT NULL CHECK (length(url_hash) = 64),
    host TEXT NOT NULL CHECK (length(host) <= 255),
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'sync_thin', 'rendered_link_discovery', 'manual', 'accessibility_audit'
    )),
    depth INT NOT NULL DEFAULT 0 CHECK (depth >= 0 AND depth <= 2),
    priority INT NOT NULL DEFAULT 50 CHECK (priority >= 1 AND priority <= 100),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'leased', 'done', 'failed', 'blocked', 'skipped'
    )),
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INT NOT NULL DEFAULT 3 CHECK (max_attempts >= 1 AND max_attempts <= 5),
    leased_by TEXT NULL CHECK (leased_by IS NULL OR length(leased_by) <= 100),
    leased_until TIMESTAMPTZ NULL,
    next_fetch_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    http_status INT NULL,
    rendered_text_chars INT NULL CHECK (rendered_text_chars IS NULL OR rendered_text_chars >= 0),
    rendered_title TEXT NULL CHECK (rendered_title IS NULL OR length(rendered_title) <= 300),
    discovered_links_count INT NOT NULL DEFAULT 0 CHECK (discovered_links_count >= 0),
    updated_site_brain BOOLEAN NOT NULL DEFAULT FALSE,
    error_code TEXT NULL CHECK (error_code IS NULL OR length(error_code) <= 100),
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, url_hash)
);

CREATE INDEX IF NOT EXISTS idx_render_queue_dequeue
    ON render_queue (site_id, priority DESC, next_fetch_at ASC, created_at ASC)
    WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_render_queue_stale_lease
    ON render_queue (leased_until)
    WHERE status = 'leased';
CREATE INDEX IF NOT EXISTS idx_render_queue_terminal_updated
    ON render_queue (status, updated_at)
    WHERE status IN ('done', 'failed', 'blocked', 'skipped');
CREATE INDEX IF NOT EXISTS idx_render_queue_tenant_site
    ON render_queue (tenant_id, site_id);

-- 3. Automated axe-core accessibility audit results (partial checks only)
CREATE TABLE IF NOT EXISTS accessibility_audits (
    audit_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    url TEXT NOT NULL CHECK (length(url) <= 1024),
    url_hash TEXT NOT NULL CHECK (length(url_hash) = 64),
    status TEXT NOT NULL CHECK (status IN (
        'ok', 'blocked', 'captcha', 'rate_limited', 'timeout', 'error', 'unverified'
    )),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('proxy', 'unverified')),
    axe_version TEXT NOT NULL DEFAULT '' CHECK (length(axe_version) <= 32),
    wcag_tags JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(wcag_tags) = 'array'),
    critical_count INT NOT NULL DEFAULT 0 CHECK (critical_count >= 0),
    serious_count INT NOT NULL DEFAULT 0 CHECK (serious_count >= 0),
    moderate_count INT NOT NULL DEFAULT 0 CHECK (moderate_count >= 0),
    minor_count INT NOT NULL DEFAULT 0 CHECK (minor_count >= 0),
    incomplete_count INT NOT NULL DEFAULT 0 CHECK (incomplete_count >= 0),
    violations_json JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(violations_json) = 'array'),
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    audited_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (status = 'ok' AND reliability_label = 'proxy')
        OR (status <> 'ok' AND reliability_label = 'unverified')
    )
);

CREATE INDEX IF NOT EXISTS idx_a11y_audits_site_at
    ON accessibility_audits (site_id, audited_at DESC);
CREATE INDEX IF NOT EXISTS idx_a11y_audits_site_url_hash
    ON accessibility_audits (site_id, url_hash, audited_at DESC);
CREATE INDEX IF NOT EXISTS idx_a11y_audits_tenant_site
    ON accessibility_audits (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_a11y_audits_audited_at
    ON accessibility_audits (audited_at);

-- 4. Per-site Clarity & first-party RUM configuration (no ALTER TABLE sites)
CREATE TABLE IF NOT EXISTS site_telemetry_config (
    site_id UUID PRIMARY KEY REFERENCES sites(site_id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    clarity_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    clarity_project_id TEXT NULL CHECK (clarity_project_id IS NULL OR clarity_project_id ~ '^[a-zA-Z0-9]{6,32}$'),
    clarity_consent_required BOOLEAN NOT NULL DEFAULT TRUE,
    clarity_install_status TEXT NOT NULL DEFAULT 'not_configured' CHECK (clarity_install_status IN (
        'not_configured', 'pending_install', 'verified', 'missing_on_site'
    )),
    clarity_verified_at TIMESTAMPTZ NULL,
    rum_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    rum_write_key TEXT NULL UNIQUE CHECK (rum_write_key IS NULL OR rum_write_key ~ '^[a-zA-Z0-9_-]{24,64}$'),
    rum_sample_rate NUMERIC(4,3) NOT NULL DEFAULT 1.000 CHECK (rum_sample_rate > 0 AND rum_sample_rate <= 1),
    rum_allowed_origins JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(rum_allowed_origins) = 'array'),
    rum_consent_required BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_site_telemetry_tenant
    ON site_telemetry_config (tenant_id);

-- 5. First-party real-user Web Vitals events (zero PII, zero raw IPs)
CREATE TABLE IF NOT EXISTS rum_web_vitals_events (
    event_id BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    page_path TEXT NOT NULL CHECK (length(page_path) >= 1 AND length(page_path) <= 255),
    metric_name TEXT NOT NULL CHECK (metric_name IN ('LCP', 'INP', 'CLS', 'TTFB')),
    metric_value DOUBLE PRECISION NOT NULL CHECK (metric_value >= 0 AND metric_value <= 60000),
    rating TEXT NOT NULL CHECK (rating IN ('good', 'needs-improvement', 'poor')),
    device_class TEXT NOT NULL DEFAULT 'desktop' CHECK (device_class IN ('mobile', 'desktop', 'tablet')),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    nav_type TEXT NOT NULL DEFAULT 'unknown' CHECK (nav_type IN ('navigate', 'reload', 'back-forward', 'prerender', 'unknown')),
    connection_type TEXT NOT NULL DEFAULT 'unknown' CHECK (connection_type IN ('4g', '3g', '2g', 'slow-2g', 'unknown')),
    sample_rate NUMERIC(4,3) NOT NULL DEFAULT 1.000 CHECK (sample_rate > 0 AND sample_rate <= 1),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rum_events_site_metric_at
    ON rum_web_vitals_events (site_id, metric_name, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_rum_events_site_path_at
    ON rum_web_vitals_events (site_id, page_path, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_rum_events_tenant_site
    ON rum_web_vitals_events (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_rum_events_recorded_at
    ON rum_web_vitals_events (recorded_at);

-- 6. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE render_queue, accessibility_audits, site_telemetry_config, rum_web_vitals_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE rum_web_vitals_events_event_id_seq FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE render_queue, accessibility_audits, site_telemetry_config, rum_web_vitals_events TO seo_worker;
        GRANT USAGE, SELECT ON SEQUENCE rum_web_vitals_events_event_id_seq TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE render_queue, accessibility_audits, site_telemetry_config, rum_web_vitals_events TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE render_queue, accessibility_audits, site_telemetry_config, rum_web_vitals_events FROM seo_app;
    END IF;
END $$;

-- 7. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('022_rum_metrics')
ON CONFLICT (name) DO NOTHING;
```

### 3.3 Pinned Module-Level Entrypoints

- `worker/rendering/__init__.py`: `rendering_config() -> dict[str, Any]`, `compute_url_hash(url: str) -> str`, `RenderingQuotaError(http_status, reason, source_key, backoff_until)`.
- `worker/rendering/queue.py`:
  - `seed_render_queue(site_id: str, site: dict[str, Any], *, sources: list[str] | None = None, extra_urls: list[str] | None = None, conn: Any = None) -> dict[str, Any]`
  - `lease_render_batch(site_id: str, tenant_id: str, limit: int = 10, *, worker_id: str = "seo_worker", lease_sec: int = 180, conn: Any = None) -> list[dict[str, Any]]`
  - `requeue_unfetched_renders(render_ids: list[str], *, tenant_id: str, conn: Any = None) -> None`
  - `mark_render_result(render_id: str, tenant_id: str, status: str, *, http_status=None, rendered_text_chars=None, rendered_title=None, discovered_links_count=0, updated_site_brain=False, error_code=None, fetch_id=None, conn=None) -> None`
  - `get_render_summary(site_id: str, tenant_id: str, *, conn: Any = None) -> dict[str, Any]`
  - `list_render_queue(site_id: str, tenant_id: str, *, status: str | None = None, source_kind: str | None = None, limit: int = 50, offset: int = 0, conn: Any = None) -> dict[str, Any]`
- `worker/rendering/runner.py`:
  - `extract_rendered_metadata(html: str) -> dict[str, Any]` (returns `title`, `meta_description`, `json_ld`, `body_text`)
  - `discover_internal_links(html: str, base_url: str, *, canonical_host: str, max_links: int = 50) -> list[str]`
  - `run_render_batch(site_id: str, site: dict[str, Any], *, limit: int = 10, scroll_lazy: bool = True, render_fn: Any = None, conn: Any = None) -> dict[str, Any]`
- `worker/rendering/accessibility.py`:
  - `load_vendored_axe() -> tuple[str, str]` (returns `(js_source, axe_version)`; verifies SHA-256 against `worker/assets/axe.version.json`)
  - `parse_axe_payload(raw_payload: dict[str, Any] | str) -> dict[str, Any]` (impact→severity mapping, caps, zero PII)
  - `run_accessibility_audit(site_id: str, site: dict[str, Any], url: str, *, render_fn: Any = None, conn: Any = None) -> dict[str, Any]`
  - `get_accessibility_summary(site_id: str, tenant_id: str, *, days: int = 30, conn: Any = None) -> dict[str, Any]`
  - `list_accessibility_audits(site_id: str, tenant_id: str, *, status: str | None = None, limit: int = 50, offset: int = 0, conn: Any = None) -> dict[str, Any]`
- `worker/telemetry/__init__.py`: `telemetry_config() -> dict[str, Any]`
- `worker/telemetry/clarity.py`:
  - `validate_clarity_project_id(project_id: str | None) -> str | None`
  - `generate_clarity_snippet(project_id: str, *, consent_required: bool = True) -> str`
  - `detect_clarity_in_html(html: str, project_id: str) -> bool`
  - `record_clarity_check(site_id: str, tenant_id: str, *, installed: bool, conn: Any = None) -> str`
- `worker/telemetry/rum.py`:
  - `generate_rum_snippet(write_key: str, *, collect_url: str, sample_rate: float = 1.0, consent_required: bool = False) -> str`
  - `sanitize_page_path(raw_path: str | None) -> str`
  - `compute_metric_rating(metric_name: str, value: float) -> str`
  - `is_bot_user_agent(ua: str | None) -> bool`
  - `validate_origin(origin: str | None, referer: str | None, *, canonical_host: str, allowed_origins: list[str]) -> str | None`
  - `ingest_rum_beacon(raw_body: bytes, *, headers: dict[str, str], client_ip: str, conn: Any = None) -> tuple[int, dict[str, str], dict[str, Any] | None]`
  - `get_rum_summary(site_id: str, tenant_id: str, *, days: int = 28, device_class: str | None = None, conn: Any = None) -> dict[str, Any]`

---

## 4. JS Rendering Scale (`worker/rendering/`)

### 4.1 Why Postgres `SKIP LOCKED` (No Redis)
- Existing `seo_crawl4ai` is capped at `MAX_CONCURRENT_TASKS: "2"` and `1536M` RAM.
- Postgres `FOR UPDATE SKIP LOCKED` already runs reliably in `worker/backlinks/frontier.py`, requires zero new containers, persists job state across worker restarts, and integrates transactionally with `site_brain_items` and `data_gaps`.

### 4.2 Queue Seeding & Rendered-DOM Link Discovery
- **`sync_thin`:** selects from `site_brain_items` where `site_id = %s::uuid AND COALESCE(slug, '') <> 'llms.txt' AND length(COALESCE(body_text, '')) < 300`, capped at `RENDER_SEED_MAX_URLS=200` per site.
- **`manual`:** caller-supplied URLs validated via `same_site_host(url, canonical_host)` AND `adapters.shared.extractor_client._resolve_public(url)` (rejecting private/loopback/metadata IPs with HTTP `400`).
- **`rendered_link_discovery`:** after each successful render at `depth < RENDER_MAX_DEPTH (2)`, `discover_internal_links` parses `<a href>` from rendered HTML:
  - Keeps only `http`/`https` links passing `same_site_host(..., canonical_host)`.
  - Drops static assets (`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.svg`, `.ico`, `.css`, `.js`, `.pdf`, `.zip`, `.xml`, `.woff2`), fragments, `mailto:`, `tel:`, `javascript:`, and utility/auth paths (`/login`, `/signin`, `/signup`, `/register`, `/logout`, `/cart`, `/checkout`, `/account`, `/wp-admin`, `/admin`).
  - Strips `query` and `fragment` explicitly (note: `worker.urls.canonical_url()` preserves `parsed.query` per `worker/urls.py:109`, so callers must clear `query=""` and `fragment=""` before/after `canonical_url`), capping at `RENDER_MAX_DISCOVERED_PER_RUN=50` newly enqueued URLs per run.
  - **Persistence boundary for un-synced SPA routes:** `store.save_rendered_fields(...)` is UPDATE-only and never inserts into `site_brain_items`. SPA routes discovered via `rendered_link_discovery` that do not yet exist in `site_brain_items` will return `updated_site_brain = FALSE`; only their queue metadata (`rendered_text_chars`, `rendered_title`, `discovered_links_count`, `http_status`) is stored in `render_queue`. Also note `store.save_rendered_fields` truncates `rendered_body_text` to `12_000` chars (`worker/store.py:224`), whereas `crawl4ai_client.MAX_RENDERED_TEXT_CHARS` is `200_000`.

### 4.3 Bounded Parallel Execution, Lazy-Load Scroll Hook & UPDATE-Only Persistence
- **Crawl4AI client additions (`worker/crawl4ai_client.py`):**
  - `scroll_lazy: bool = False`: adds a bounded `js_code` snippet scrolling down in at most `4` steps (`25%` viewport increments, capped `<= 2000ms` total; never triggers extra reloads or increases `eff_timeout`).
  - `js_code: str | None = None`: accepts up to `1 MB` of trusted internal JS (never caller-supplied from HTTP endpoints). When both `scroll_lazy=True` and `js_code` are passed, combines them as `[scroll_snippet, js_code]` (scroll first). Extracts `result.get("js_execution_result")` serialized UTF-8 capped at `512 KB` (if `> 512 KB`, sets `js_execution_result = None` and notes `error_code='js_result_too_large'`).
  - All Batch 11.1 SSRF, redirect, challenge (`is_challenge_page`), byte-cap (`12 MB` response / `5 MB` HTML), and timeout headroom checks stay intact. Note `seo_crawl4ai` runs under `profiles: ["crawler"]` (`infra/docker-compose.yml:195`), so graceful `unverified` handling applies when it is stopped.
- **Runner (`run_render_batch`):**
  - Leases up to `min(limit, RENDER_BATCH_LIMIT)` rows (`default=10`, max `25`) atomically via `FOR UPDATE SKIP LOCKED` (`attempts = attempts + 1`, `lease_sec = 180`).
  - Checks quota **before** each uncached Crawl4AI call using exact `worker/provenance.py:402-411` kwargs:
    ```python
    provenance.reserve_quota_slot(
        "crawl4ai_render",
        tenant_id=tid,
        site_id=sid,
        global_daily_limit=cfg["global_daily_cap"],  # default 500
        site_daily_limit=cfg["site_daily_cap"],      # default 50
    )
    ```
    First slot denied → `RenderingQuotaError` (`429` for `quota_exceeded`, `503` for `backoff` / `quota_check_failed`); mid-run denial → persist completed items, requeue unfetched rows without burning `attempts`, return `200` with `truncated=True`.
  - Uses `ThreadPoolExecutor(max_workers=RENDER_MAX_CONCURRENCY)` (`default=2`, max `2` matching `seo_crawl4ai`). Respects `RENDER_RUN_BUDGET_SEC=45.0` and `RENDER_HOST_DELAY_SEC=1.0`: passes `timeout=min(15.0, max(3.0, deadline - time.monotonic()))` to `render_fn`, and skips dispatching if `< 3.0s` remains (requeuing unfetched leased rows without burning `attempts`).
  - **`render_queue` retry/backoff mapping:**
    - `captcha` / `rate_limited` / `blocked` → `status='blocked'`, `error_code=<meta.error_code>`; aborts remaining batch, calls `requeue_unfetched_renders(...)` on unvisited leased rows, calls `record_quota_outcome(...)`, and upserts `crawl4ai_blocked` / `crawl4ai_rate_limited` gap.
    - `timeout` / `error` / `unverified` when `attempts < max_attempts` → `status='queued'`, `leased_by=NULL`, `leased_until=NULL`, `next_fetch_at = NOW() + make_interval(secs => LEAST(3600, 60 * (2 ^ GREATEST(0, attempts - 1))))`; otherwise `status='failed'`.
  - On `ok`:
    - Calls `store.save_rendered_fields(sid, url, rendered_body_text=..., rendered_title=..., rendered_meta_description=..., rendered_json_ld=...)` (**UPDATE-only**; never inserts new `site_brain_items` rows, never modifies raw `body_text`/`title`/`meta_description`/`json_ld`!).
    - Passively checks Clarity install if `site_telemetry_config.clarity_enabled = TRUE` and updates `clarity_install_status`.
    - Enqueues discovered internal SPA links at `depth + 1`.
    - Records `source_fetches` with `source_key='crawl4ai_render'`, `status='ok'`, `reliability_label='proxy'`.

---

## 5. Automated Accessibility (`worker/rendering/accessibility.py`)

### 5.1 Vendored `axe-core` (Zero Runtime CDN)
- Commit pinned **`axe-core` `4.10.2`** at `worker/assets/axe.min.js` + `worker/assets/axe.version.json` (`{"version": "4.10.2", "sha256": "...", "license": "MPL-2.0"}`).
- `load_vendored_axe()` caches `(js_source, version)` in memory and verifies SHA-256 on first load; raises `RuntimeError` if tampered or missing.
- Zero runtime fetches from `unpkg`/`cdnjs`; zero live network in unit tests. Note `axe.min.js` (~550 KB) is sent inside the internal `worker → seo_crawl4ai` POST payload per audit call.

### 5.2 Injection, Output Schema & Severity Mapping
- Evaluates WCAG tags: `["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]`.
- Single-pass injection via `render_url_with_status(..., js_code=..., timeout=20.0, max_attempts=1, allowed_host=canonical_host)`:
  - Runs async `axe.run(document, { runOnly: { type: 'tag', values: [...] }, resultTypes: ['violations', 'incomplete'] })`, writing the compact JSON into `<script type="application/json" id="__br_axe_result">` and returning it from the Promise.
  - `parse_axe_payload` accepts `dict`, `list`, or JSON `str`, unwrapping `payload["results"][0]` if present, with fallback regex extraction of `<script type="application/json" id="__br_axe_result">...</script>` from rendered HTML.
- **Impact → Platform Severity Mapping:**
  - `critical` → `P0`
  - `serious` → `P1`
  - `moderate` → `P2`
  - `minor` → `info`
- **Quota & provenance:** `reserve_quota_slot("axe_accessibility", tenant_id=tid, site_id=sid, global_daily_limit=200, site_daily_limit=20)` (fail-closed on DB error). Records `source_fetches` with `reliability_label='proxy'` on `status='ok'`, `'unverified'` otherwise.
- **Mandatory caveat** returned on every API response:
  `"AUTOMATED CHECK ONLY: axe-core covers a subset of WCAG 2.0/2.1 A/AA issues and does NOT guarantee full accessibility compliance."`

---

## 6. Microsoft Clarity Onboarding (`worker/telemetry/clarity.py`)

- **Configuration:** stored in `site_telemetry_config` (no `ALTER TABLE sites`). `clarity_project_id` must match `^[a-zA-Z0-9]{6,32}$` (never logged as a secret; treated as public client identifier).
- **Snippet generation (`generate_clarity_snippet`):**
  - Renders the standard Microsoft Clarity loader (`https://www.clarity.ms/tag/<project_id>`).
  - When `consent_required=True` (default), emits `window.clarity('consent', false)` / consent-gate instructions requiring the client's CMP to call `window.clarity('consent', true)` after user approval.
- **Passive install verification (`detect_clarity_in_html`):**
  - Searches rendered (or raw) HTML for `clarity.ms/tag/<project_id>` or loader call `("clarity", "script", "<project_id>")` with exact delimiter boundaries (`(?![a-zA-Z0-9])`) so `abc123` never falsely matches `abc1234`.
  - Updates `clarity_install_status` → `'verified'` (sets `clarity_verified_at = NOW()`) or `'missing_on_site'` (opens `info` gap `clarity_snippet_missing`).
- **Explicit privacy & platform caveats (returned by `/telemetry/site/{site_id}/snippets`):**
  - Proprietary Microsoft-hosted service; recordings retained **30 days**; heatmaps retained **9 months / 100k pageviews**.
  - Clarity Data Export API is aggregate-only (10 req/day, 1–3 day window) and is **not** scraped or ingested in Phase B #4.
  - Zero raw session recordings, heatmaps, or visitor PII are stored in Boost&Rank Postgres.

---

## 7. First-Party `web-vitals` RUM (`worker/telemetry/rum.py` & `POST /rum/collect`)

### 7.1 Client Snippet Contract
- Lightweight snippet using official `web-vitals` v4 callbacks (`onLCP`, `onINP`, `onCLS`, `onTTFB`) + `navigator.sendBeacon` (with `fetch(..., {keepalive: true})` fallback).
- Sends compact JSON payload (`< 1 KB`):
  ```json
  {
    "site_key": "<24-64 char rum_write_key>",
    "metric": "LCP",
    "value": 2410.5,
    "path": "/pricing",
    "device": "mobile",
    "nav": "navigate",
    "conn": "4g"
  }
  ```
- Client-side `sample_rate` sampling (`Math.random() <= sample_rate`); zero cookies, zero localStorage, zero user IDs, zero full URLs with query strings. Sends `text/plain` via `navigator.sendBeacon` (CORS simple request, avoiding preflight in normal browsers).

### 7.2 Public `POST /rum/collect` & `OPTIONS /rum/collect` Security Controls
- **Trusted proxy IP extraction:** When `request.client.host` is loopback or RFC1918 Docker bridge (`seo_caddy`), read `CF-Connecting-IP` if present, else the rightmost non-private hop from `X-Forwarded-For` (never blindly trust spoofable leftmost values). Otherwise use `request.client.host`. Only trust `CF-IPCountry` when arriving from a trusted proxy.
- **`OPTIONS /rum/collect` (CORS preflight — no body, no `site_key`):**
  - Reject missing or `"null"` `Origin` with `403`.
  - Validate `Origin` against active RUM-enabled sites' `canonical_host` or `rum_allowed_origins`; on match return empty `Response(status_code=204)` with `Access-Control-Allow-Origin: <exact origin>`, `Vary: Origin`, `Access-Control-Allow-Methods: POST, OPTIONS`, `Access-Control-Allow-Headers: Content-Type`, `Access-Control-Max-Age: 86400`; else `403`.
- **`POST /rum/collect` validation order (rate limit BEFORE DB lookup):**
  1. **Streaming body cap:** read `await request.stream()` up to `4097` bytes (do **not** trust `Content-Length` alone, which chunked encoding bypasses); `> 4096` bytes → `413 Payload Too Large` before JSON parsing.
  2. **Bot/headless filter:** drop common bots/crawlers (`bot`, `crawl`, `spider`, `slurp`, `headlesschrome`, `lighthouse`, `pagespeed`, `phantomjs`, `playwright`, `puppeteer`) silently with empty `Response(status_code=204)` and **zero DB write**.
  3. **Per-salted-IP rate limit (BEFORE DB lookup):** `RUM_IP_RATE_LIMIT_PER_MIN = 30` using SHA-256 of `client_ip + daily_random_salt` (daily rotating in-memory salt; **raw IP never logged or persisted**; dict hard-capped at `10_000` entries with expired-key eviction to protect `512M` worker RAM). Exceeded → `429 Too Many Requests` with `Retry-After: 60`.
  4. **`site_key` lookup:** match `site_telemetry_config.rum_write_key` joined with `sites.is_active = TRUE` and `rum_enabled = TRUE` (`403` if unknown/disabled — never `404` enumeration leak).
  5. **Strict `Origin` / `Referer` + CORS:** reject if **both** `Origin` and `Referer` are missing or `"null"` (`403`). Validate origin against `same_site_host(origin, canonical_host)` OR `rum_allowed_origins` (validated at write time: exact `https://host[:port]` or lowercase host; rejects `*`, `null`, wildcards, paths, queries). Echo exact validated `Origin` in `Access-Control-Allow-Origin` (**never `*`**); `Vary: Origin`.
  6. **Per-site rate limit:** `RUM_SITE_RATE_LIMIT_PER_MIN = 300`; exceeded → `429` with `Retry-After: 60`.
  7. **Strict validation & sanitization:**
     - `metric`: enum `('LCP', 'INP', 'CLS', 'TTFB')` (`422` otherwise).
     - `value`: finite float within bounds (`LCP`: `0..60000`, `INP`: `0..30000`, `CLS`: `0..25`, `TTFB`: `0..60000`; reject `NaN`/`Infinity` with `422`).
     - `device` coerced to `'desktop'` if not in `('mobile','desktop','tablet')`; `nav` and `conn` coerced to `'unknown'` if invalid.
     - `path`: strip scheme/host/query/fragment (`sanitize_page_path`), require leading `/`, max `255` chars (prevents PII/tokens in query strings from ever entering DB!).
     - `rating`: **server-computed** (never trust client rating) using official Core Web Vitals thresholds:
       - `LCP`: `<= 2500` good, `<= 4000` needs-improvement, `> 4000` poor
       - `INP`: `<= 200` good, `<= 500` needs-improvement, `> 500` poor
       - `CLS`: `<= 0.1` good, `<= 0.25` needs-improvement, `> 0.25` poor
       - `TTFB`: `<= 800` good, `<= 1800` needs-improvement, `> 1800` poor
     - `country`: map trusted-proxy `CF-IPCountry` via `ISO2_TO_ISO3` (fallback `'ZZZ'` for missing, `XX`, `T1`, or unmapped).
  8. **Response:** empty `Response(status_code=204, headers=cors_headers)` on accepted event.

### 7.3 p75 Aggregation & Source Separation
- `get_rum_summary` computes exact `PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY metric_value)` per metric (`LCP`, `INP`, `CLS`, `TTFB`) over `days` (`1..90`, default `28`), with optional `device_class` filter.
- `sample_status`:
  - `count == 0` → `'no_data'` (`p75 = None`)
  - `0 < count < RUM_MIN_SAMPLES_FOR_P75 (20)` → `'low_sample'` (`p75` returned with warning)
  - `count >= 20` → `'sufficient'`
- Also returns `good_pct`, `needs_improvement_pct`, `poor_pct`, and top 10 slowest `page_path` values for `LCP`.
- **Never** merges RUM p75 with `psi_lighthouse` (lab) or `crux_field` (Chrome UX Report field). Explicitly labeled `source_key='first_party_rum'`, `reliability='authoritative'`.

---

## 8. API Contract, RBAC & Optional Read-Only Telegram Surfacing

All internal routes require `Depends(require_token)`, load the site via `store.load_site(site_id)` (returning `404` on unknown/inactive site; passing `sid = str(site_id)` explicitly because `store.load_site` omits `site_id`), scope every query by `site_id` + `tenant_id`, and are **excluded** from `worker/bot/models.py:ALLOWED_WORKER_PATHS`.

| Method & Path | Auth | Purpose | Key Bounds / Errors |
|---|---|---|---|
| `POST /rendering/queue/seed` | `require_token` | Seed `render_queue` (`site_id: UUID`, `sources: list[str] = ["sync_thin"]`, `extra_urls: list[str] = []`) | `extra_urls <= 50` (SSRF + `same_site_host`); unknown `sources` → `422`; `400`, `404` |
| `POST /rendering/queue/run` | `require_token` | Run bounded Crawl4AI batch (`max_workers <= 2`) | `limit` `1..25`, `scroll_lazy` bool; `404`, `422`, `429`, `503` |
| `GET /rendering/site/{site_id}/summary` | `require_token` | Queue status counts, rendered `site_brain_items` count, gaps | `404` |
| `GET /rendering/site/{site_id}/queue` | `require_token` | Paginated `render_queue` items | `status`, `source_kind`, `limit=50` (`1..200`), `offset>=0`; `404`, `422` |
| `POST /accessibility/audit` | `require_token` | Run single-URL vendored `axe-core` audit | `url` SSRF + `same_site_host` checked; `400`, `404`, `422`, `429`, `503` |
| `GET /accessibility/site/{site_id}/summary` | `require_token` | Automated violation counts + caveats | `days=30` (`1..90`); `404`, `422` |
| `GET /accessibility/site/{site_id}/audits` | `require_token` | Paginated `accessibility_audits` | `status`, `limit=50` (`1..100`), `offset>=0`; `404`, `422` |
| `POST /telemetry/site/{site_id}/config` | `require_token` | Upsert Clarity & RUM config (`secrets.token_urlsafe(32)` generated on first enable, preserved on re-upsert; optional `rotate_rum_key: bool = False`) | `clarity_project_id` regex, `rum_sample_rate` `(0,1]`, `rum_allowed_origins <= 10` (no `*`/`null`); `404`, `422` |
| `GET /telemetry/site/{site_id}/config` | `require_token` | Read Clarity & RUM config (includes public `rum_write_key`) + `open_gaps` | `404` |
| `GET /telemetry/site/{site_id}/snippets` | `require_token` | Generate Clarity + `web-vitals` snippets + privacy caveats | `404` |
| `POST /rum/collect` + `OPTIONS /rum/collect` | Public (`site_key` + `Origin`) | Ingest single `web-vitals` beacon | `4 KB` (`413`), invalid/mismatch (`403`), invalid metric (`422`), rate limit (`429`), bot/ok (`204`) |
| `GET /rum/site/{site_id}/summary` | `require_token` | p75 `LCP`/`INP`/`CLS`/`TTFB` + ratings + slowest paths | `days=28` (`1..90`), `device_class`; `404`, `422` |

### 8.1 Optional Read-Only Telegram Surfacing (Gated on Open Question #3)
**Default recommendation:** **no new `/rum` or `/accessibility` slash command** — keep compact read-only lines in **Telegram `/health` (`worker/bot/commands.py:_cmd_health`)** and `site_fact_summary` only when data exists (**never** on unauthenticated `GET /health`):
- EN:
  - `RUM [authoritative, first-party]: LCP p75 <b>{lcp}ms</b> · INP p75 <b>{inp}ms</b> · CLS p75 <b>{cls}</b> ({n} samples)`
  - `Accessibility [proxy, partial axe-core]: <b>{crit}</b> critical · <b>{ser}</b> serious`
- AR:
  - `RUM [authoritative، قياس مباشر]: LCP p75 <b>{lcp}ms</b> · INP p75 <b>{inp}ms</b> · CLS p75 <b>{cls}</b> ({n} عينة)`
  - `إتاحة الوصول [proxy، فحص آلي جزئي]: <b>{crit}</b> حرج · <b>{ser}</b> مهم`

---

## 9. Deployment, Exact Proposed Infra Diffs, Env Vars, Retention & Rollback

### 9.1 Exact Proposed Infra Changes (Pending Approval — Zero `.env` Edits)
1. **`infra/docker-compose.yml`** — under `services.postgres.volumes` (after `24_mig_021_visibility_rank.sql:ro`):
   ```yaml
      - ../db/migrations/022_rum_metrics.sql:/docker-entrypoint-initdb.d/25_mig_022_rum_metrics.sql:ro
   ```
   (Zero new containers; zero changes to `seo_worker` memory or `seo_crawl4ai`.)
2. **`infra/Caddyfile`** — narrow public route for `/rum/collect` ONLY (inside `{$DOMAIN_N8N}` block, **before** `handle { respond "Forbidden" 403 }`):
   ```caddyfile
    # Public first-party RUM beacon endpoint only (no other worker routes exposed)
    @rum {
        path /rum/collect
        method POST OPTIONS
    }
    handle @rum {
        request_body {
            max_size 8KB
        }
        reverse_proxy worker:8000
    }
   ```
   (If the user prefers deferring public RUM exposure until a dedicated domain/tunnel rule is ready, this Caddy edit can be held back and `/rum/collect` tested locally/via internal port first.)

### 9.2 Environment Variables & Defaults (All Env-Overridable)

| Env Var | Default | Bounds | Purpose |
|---|---|---|---|
| `RENDER_MAX_CONCURRENCY` | `2` | `1..2` | Parallel Crawl4AI workers (matches `seo_crawl4ai` limit) |
| `RENDER_BATCH_LIMIT` | `10` | `1..25` | Max URLs leased per `/rendering/queue/run` call |
| `RENDER_MAX_DEPTH` | `2` | `0..2` | Max internal link discovery depth |
| `RENDER_MAX_DISCOVERED_PER_RUN` | `50` | `0..200` | Max SPA links enqueued per batch run |
| `RENDER_SEED_MAX_URLS` | `200` | `10..500` | Max thin URLs seeded from `site_brain_items` per call |
| `RENDER_HOST_DELAY_SEC` | `1.0` | `0.2..10.0` | Delay between renders for same host |
| `RENDER_SITE_DAILY_CAP` | `50` | `1..500` | Daily Crawl4AI render cap per site |
| `RENDER_GLOBAL_DAILY_CAP` | `500` | `1..5000` | Daily Crawl4AI render cap globally |
| `RENDER_RUN_BUDGET_SEC` | `45` | `10..120` | Hard wall-clock budget per render batch |
| `AXE_SITE_DAILY_CAP` | `20` | `1..200` | Daily `axe-core` audits per site |
| `AXE_GLOBAL_DAILY_CAP` | `200` | `1..2000` | Daily `axe-core` audits globally |
| `RUM_SITE_RATE_LIMIT_PER_MIN` | `300` | `10..3000` | Sliding-window beacon cap per site/min |
| `RUM_IP_RATE_LIMIT_PER_MIN` | `30` | `5..300` | Sliding-window beacon cap per salted IP hash/min |
| `RUM_MIN_SAMPLES_FOR_P75` | `20` | `5..100` | Minimum events before `sample_status='sufficient'` |
| `RUM_RETENTION_DAYS` | `90` | `7..365` | Raw RUM event retention window |

### 9.3 Retention Pruning (`worker/provenance.py:prune_expired_records`)
Refactor the existing `b2_ops` loop to `(key, sql, params)` tuples (allowing `rum_events_deleted` to pass both `RUM_RETENTION_DAYS` and `lim`), pre-initialize all 4 new keys to `0` in `counts`, and wrap each op in an unconditional `SAVEPOINT`:
1. `render_leases_recovered`: reset expired `status='leased' AND leased_until < NOW()` to `'queued'` (if `attempts < max_attempts`) or `'failed'` (`'lease_expired'`).
2. `render_queue_deleted`: delete `status IN ('done','failed','skipped') AND updated_at < NOW() - INTERVAL '30 days'` OR `status = 'blocked' AND updated_at < NOW() - INTERVAL '90 days'`.
3. `accessibility_audits_deleted`: delete `audited_at < NOW() - INTERVAL '90 days'`.
4. `rum_events_deleted`: delete `recorded_at < NOW() - make_interval(days => %s)` (`RUM_RETENTION_DAYS`, default `90`, bounds `7..365`) with `LIMIT %s`.

### 9.4 Rollback Plan
1. Revert code commit + rebuild `seo_worker`; remove the `@rum` block from `infra/Caddyfile` if applied.
2. Existing tables (`site_brain_items`, `search_cwv_metrics`, `sites`, etc.) are completely untouched.
3. Optional DB cleanup:
   ```sql
   DROP TABLE IF EXISTS rum_web_vitals_events, site_telemetry_config, accessibility_audits, render_queue;
   UPDATE data_sources SET is_active = FALSE WHERE source_key = 'axe_accessibility';
   DELETE FROM schema_migration_markers WHERE name = '022_rum_metrics';
   ```
   *(Sets `is_active = FALSE` rather than deleting `data_sources` so historical `source_fetches`/`source_quotas`/`data_gaps` FK references stay valid.)*

---

## 10. Files to Touch (Upon Approval), Verification Plan, Risks & Open Questions

### 10.1 Exact Files to Create
- `db/migrations/022_rum_metrics.sql`
- `worker/assets/axe.min.js` + `worker/assets/axe.version.json`
- `worker/rendering/{__init__,queue,runner,accessibility}.py`
- `worker/telemetry/{__init__,clarity,rum}.py`
- `tests/test_phase_b4_rendering_a11y_rum.py` (standalone without `PYTHONPATH`)

### 10.2 Exact Files to Modify
- `infra/docker-compose.yml` (`25_mig_022_rum_metrics.sql:ro` only)
- `infra/Caddyfile` *(optional — pending Open Question #2: `@rum` `POST`/`OPTIONS /rum/collect` only)*
- `worker/crawl4ai_client.py` (`scroll_lazy`, `js_code`, bounded `js_execution_result`)
- `worker/provenance.py` (`axe_accessibility` reliability entry, fail-closed `reserve_quota_slot` for `crawl4ai_render`/`axe_accessibility`, 4 `SAVEPOINT`-wrapped retention ops)
- `worker/app.py` (internal `/rendering/*`, `/accessibility/*`, `/telemetry/*`, `/rum/site/{site_id}/summary` routes + public `POST`/`OPTIONS /rum/collect`)
- *(Optional, pending Open Question #3)* `worker/bot/repo.py`, `worker/bot/commands.py`, `worker/bot/composer.py`

### 10.3 Verification Plan (`tests/test_phase_b4_rendering_a11y_rum.py`)
- Zero live network, zero Telegram sends, synthetic fixtures only, transactional rollback leaving DB clean (`0` leftover rows).
- Migration `022` idempotency, privileges (`seo_worker` RW, `seo_app` RO, `PUBLIC` revoked), and `accessibility_audits` cross-column CHECK.
- Render queue `SKIP LOCKED` leasing, `requeue_unfetched_renders` on budget exhaustion, parallel runner cap, `discover_internal_links` filtering (drops static/auth/cross-host), UPDATE-only `save_rendered_fields` preserving raw `site_brain_items` untouched.
- SSRF/redirect/challenge/timeout/byte-cap checks preserved in `crawl4ai_client`.
- Vendored `axe.min.js` SHA-256 verification + `parse_axe_payload` severity mapping & PII stripping.
- Clarity project ID regex, consent-gated snippet generation, passive HTML detection.
- RUM chunked `> 4 KB` cap (`413`), bot UA drop (`204`), trusted-proxy IP extraction (vs Docker bridge IP), bodyless `OPTIONS /rum/collect` preflight (`204`), `Origin`/`Referer` + strict CORS (never `*`, rejects missing/`null`), `rum_allowed_origins` rejecting `*`/`null`, invalid `site_key` (`403`), rate limit (`429`) + dict eviction, `NaN`/`Infinity`/negative `metric_value` (`422` + PG DDL CHECK rejection), path query-strip, server-computed ratings, zero raw IP logged/stored, exact `PERCENTILE_CONT(0.75)` p75 math & `low_sample`/`sufficient` status, strict Lab vs CrUX vs RUM separation.
- Route isolation (`ALLOWED_WORKER_PATHS` excludes all B4 routes; unauthenticated `GET /health` unchanged), `prune_expired_records` `SAVEPOINT` safety, compose guards, plus all 21 prior stdlib suites & 4 active Node harnesses.

### 10.4 Risks & Mitigations
| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| `seo_crawl4ai` OOM (`1536M`) under parallel load | Medium | High | `RENDER_MAX_CONCURRENCY` hard-capped at `2`; `scroll_lazy` capped at 4 steps / `2s`; `5 MB` HTML cap. |
| Public `POST /rum/collect` spam / abuse | Medium | Medium | `4 KB` body cap, bot UA drop, `rum_write_key` + `Origin` match, `300/min` site & `30/min` salted-IP rate limit, `90d` retention. |
| Vendored `axe.min.js` bloat or staleness | Low | Low | Pin version + SHA-256 in `axe.version.json`; never fetch CDN at runtime. |
| Raw `site_brain_items` accidentally overwritten | Low | High | Runner calls UPDATE-only `store.save_rendered_fields(...)` exclusively; tested explicitly. |

### 10.5 Open Questions Requiring User Approval
1. **Migration `022_rum_metrics.sql` & compose mount:** Approve creating `db/migrations/022_rum_metrics.sql` and adding `25_mig_022_rum_metrics.sql:ro` under `postgres.volumes`? (No `.env` edits, no new containers.)
2. **Public `POST /rum/collect` Caddy exposure:** Approve adding the narrow `@rum` (`POST`/`OPTIONS /rum/collect` → `worker:8000`) block to `infra/Caddyfile`, OR keep `/rum/collect` worker-local for now and add Caddy routing later?
3. **Telegram surfacing:** Keep Phase B #4 **API + read-only Telegram `/health` / `site_fact_summary` lines** (`RUM [authoritative]` + `Accessibility [proxy]`, never unauthenticated `GET /health`), OR add read-only `/rum` or `/accessibility` slash commands?
4. **Clarity onboarding & consent wording:** Confirm default `clarity_consent_required = TRUE` and `rum_consent_required = FALSE` (cookieless, zero-PII first-party performance beacons) — or require explicit consent gate on RUM too?
5. **Defaults — caps, sampling, rate limits, retention:** Approve all defaults in §9.2 (`RENDER_MAX_CONCURRENCY=2`, `RENDER_BATCH_LIMIT=10`, `RENDER_MAX_DEPTH=2`, `RENDER_SITE_DAILY_CAP=50`, `RENDER_GLOBAL_DAILY_CAP=500`, `AXE_SITE_DAILY_CAP=20`, `AXE_GLOBAL_DAILY_CAP=200`, `RUM_SITE_RATE_LIMIT_PER_MIN=300`, `RUM_IP_RATE_LIMIT_PER_MIN=30`, `RUM_MIN_SAMPLES_FOR_P75=20`, retention `30d/90d` render queue, `90d` a11y audits, `90d` RUM events; API/CLI-triggered only with no n8n workflow)?

### 10.6 Approved Decisions
1. **Migration & Compose:** Approved creating `db/migrations/022_rum_metrics.sql` and adding `25_mig_022_rum_metrics.sql:ro` under `services.postgres.volumes` in `infra/docker-compose.yml`. Zero new containers; zero `infra/.env` edits; all compose guards preserved.
2. **Caddyfile:** Approved adding only the narrow `@rum` block (`POST`/`OPTIONS /rum/collect`, `request_body { max_size 8KB }`, `reverse_proxy worker:8000`) inside `{$DOMAIN_N8N}` before `handle { respond "Forbidden" 403 }`. Trusted proxy headers and exact-origin CORS enforced; never wildcard `*`.
3. **Telegram Surfacing:** Approved API + read-only lines in Telegram `/health` (`worker/bot/commands.py:_cmd_health`) and `site_fact_summary` (`RUM [authoritative]` and `Accessibility [proxy]`). No new slash commands; never expose on unauthenticated `GET /health`.
4. **Consent & Privacy Defaults:** Approved `clarity_consent_required=TRUE`, `rum_consent_required=FALSE` (both per-site configurable). RUM is cookieless / zero-PII; client IP is used only for salted in-memory rate limiting and never stored. Respect `DNT: 1` / `Sec-GPC: 1` (and client `navigator.doNotTrack` / `navigator.globalPrivacyControl`). Legal review caveat documented in snippet output.
5. **Explicit Runtime Security Rules:**
   - Reject explicit `Origin: null` **immediately** before `Referer` fallback.
   - Gate `CF-Connecting-IP` and `CF-IPCountry` trust behind `RUM_TRUST_CF_HEADERS` (default `false`).
   - Keep `store.save_rendered_fields(...)` UPDATE-only; preserve raw-HTML AEO findings and all prior Batch 11.1 / Phase B #1–#3 guarantees.
6. **Defaults & Retention:** Approved all §9.2 defaults (`RENDER_MAX_CONCURRENCY=2`, `RENDER_BATCH_LIMIT=10`, `RENDER_MAX_DEPTH=2`, `RENDER_SITE_DAILY_CAP=50`, `RENDER_GLOBAL_DAILY_CAP=500`, `AXE_SITE_DAILY_CAP=20`, `AXE_GLOBAL_DAILY_CAP=200`, `RUM_SITE_RATE_LIMIT_PER_MIN=300`, `RUM_IP_RATE_LIMIT_PER_MIN=30`, `RUM_MIN_SAMPLES_FOR_P75=20`; retention `30d/90d` render queue, `90d` a11y, `90d` RUM). API/CLI-triggered only; no n8n workflow.
