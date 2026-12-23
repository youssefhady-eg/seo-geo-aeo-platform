# Phase B #3 — Visibility/Rank Worker Design Specification

- **Status:** Approved — Implementing Phase B #3 (Cycle 2 patches verified in-place)
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Clean `main` at `HEAD` `488e402` (`feat(backlinks,phase-b2): add focused first-party backlink index`)
- **Prior Specs:**
  - [batch-11.1-hardening.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/batch-11.1-hardening.md)
  - [phase-b1-data-provenance-quota.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b1-data-provenance-quota.md)
  - [phase-b2-backlink-index.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b2-backlink-index.md)
- **Scope:** Design specification for a **multi-tenant Visibility & Rank Worker MVP** combining **Google Search Console (GSC) Search Analytics query-level positions** (`authoritative`) and **self-hosted SearXNG metasearch visibility snapshots** (`proxy`): additive migration `021_visibility_rank.sql`, `worker/visibility/` package, `source_quotas` / `source_fetches` / `data_gaps` provenance wiring, 7 token-authenticated internal API endpoints (excluded from Telegram-triggerable paths), optional read-only surfacing in Telegram `/health` (`worker/bot/commands.py:_cmd_health`) and `site_fact_summary`, retention pruning, and comprehensive offline stdlib `unittest` coverage.
- **Referenced Hard Guardrails (inline):**
  - **Guardrail #1:** NEVER print, log, echo, or expose Telegram tokens, API keys, `VAULT_KEY`, `WORKER_TOKEN`, `.env` values, or decrypted credentials/OAuth tokens.
  - **Guardrail #4:** Zero hardcoded real client domains, aliases, brand names, or prices in `worker/` or `tests/`. Use synthetic fixtures.
  - **Guardrail #5:** Do NOT mutate existing live client rows in Postgres. Never delete real `tg:*` dedupe rows.
  - **Guardrail #6:** Do NOT send Telegram messages from the worker or during validation.
  - **Guardrail #7:** Do NOT edit `infra/docker-compose.yml`, `infra/.env`, `cloudflared`, or `db/migrations/*` until explicitly approved by the user for this batch.
  - **Guardrail #8:** Preserve deterministic guarantees (measured data only, Lab vs CrUX CWV separation, raw vs rendered HTML AEO separation, no raw `site_brain_items` overwrite, zero invisible BiDi inside Telegram `<code>`, balanced Telegram HTML `<= 3900` chars).
  - **Guardrail #9 & #10:** No paid data APIs (LLM API is the only paid external dependency allowed). Free proprietary services (GSC, GA4, Bing Webmaster Tools, PSI/CrUX, Clarity) are allowed pragmatically.
  - **Guardrail #11:** No heavyweight self-hosted platforms (no OpenSERP container deployment without a separate approved spec, no GrowthBook, PostHog, OpenReplay, Perplexica/Ollama, Lighthouse farms, Novexity, CAPTCHA-solving services, or free proxy pools).
  - **Guardrail #12:** No CAPTCHA bypassing. Detect challenge/blocked/rate-limited responses, mark `blocked`/`captcha`/`rate_limited` with `reliability_label='unverified'`, back off, and fall back.

---

## 1. Executive Summary, Scope & Explicit Non-Goals

Phase B #2 delivered the **focused first-party backlink index** (`backlink_edges`, `domain_metrics`, `Boost&Rank Authority [proxy]`). Phase B #3 complements it with **search visibility and ranking evidence** — answering *"for which queries do we appear, at what position, on which URL, and how is that trending?"* — while strictly separating authoritative Google query metrics from proxy metasearch visibility.

Phase B #3 delivers a lean **MVP**:
1. **Additive schema (`db/migrations/021_visibility_rank.sql`):** `visibility_targets`, `gsc_query_positions`, `geo_visibility_snapshots`, and `serp_rankings`, plus 3 `data_sources` catalog entries (`gsc_query_analytics`, `searxng_visibility`, and inactive stub `openserp`), integrated with Phase B #1's provenance layer.
2. **GSC Query-Level Connector (`worker/visibility/gsc_queries.py`):** reuses `worker/search_connectors.py` OAuth/property/host-verification guards to sync **query-level** daily positions, clicks, impressions, and CTR into `gsc_query_positions` (labeled `authoritative`), separate from the existing page-level `search_performance_metrics` table.
3. **Target Query Seeding (`worker/visibility/targets.py`):** manages bounded per-site `visibility_targets` seeded from GSC queries with impressions, `content_calendar` target keywords, `site_brain_items`, and optional explicit/competitor discovery queries.
4. **SearXNG Visibility Runner (`worker/visibility/searxng_runner.py`):** executes bounded, cached, rate-limited queries against the existing `seo_searxng` service (`yahoo,bing,brave`), classifying `unresponsive_engines` and challenge responses honestly without solving CAPTCHAs, and persisting `geo_visibility_snapshots` + `serp_rankings` strictly labeled `proxy` (or `unverified` on block/failure) — **never** "Google rank".
5. **Deterministic Reporting & Minimal APIs (`worker/visibility/reporting.py`, `worker/app.py`):** impression-weighted average position, CTR, position buckets, period-over-period deltas, proxy visibility rates, and 7 `require_token` routes excluded from Telegram-triggerable `ALLOWED_WORKER_PATHS`.
6. **Optional Read-Only Surfacing (pending Open Question #3):** compact, strictly separated GSC `[authoritative]` vs SearXNG `[proxy]` summary lines in Telegram `/health` (`worker/bot/commands.py:_cmd_health` — **never** unauthenticated liveness `GET /health`) and `site_fact_summary` — zero new Telegram slash command in MVP.

### 1.1 Explicit Non-Goals (Out of Scope for Phase B #3)

- **No paid SERP or rank-tracking APIs** (no DataForSEO, SerpAPI, BrightData, Ahrefs, Semrush, Moz, Majestic, or Novexity).
- **No direct Google/Bing HTML scraping** and **no CAPTCHA-solving services or free proxy pools**.
- **No OpenSERP container deployment** in Phase B #3 (only an inactive `is_active = FALSE` catalog stub in `data_sources`; actual deployment requires a separate approved spec — see Open Question #2).
- **No Crawl4AI SERP API usage** (self-hosted Crawl4AI is a page renderer/crawler; `/serp` is Crawl4AI Cloud).
- **No mutation of existing tables** (`search_performance_metrics`, `geo_citation_checks`, `site_brain_items`, `technical_seo_plans`, `backlink_edges`, `domain_metrics`) and **no change to `worker/correlate.py` `WEIGHTS`**.
- **No new n8n workflow** in Phase B #3 (API/CLI-triggered only; a scheduled WF can be added after MVP validation).
- **No Telegram messages sent from the worker** and **no new Telegram slash command** unless explicitly approved in Open Question #3.
- **No Phase B #4–#7 features** (no JS render queue scaling, Clarity onboarding, `axe-core`, `web-vitals` RUM, or GEO LLM-probe redesign).

### 1.2 How Phase B #3 Complements Phase B #2 (No Duplication or Conflation)

| Dimension | Phase B #2 (Backlinks) | Phase B #3 (Visibility / Rank) |
|---|---|---|
| Question answered | Who links to us & with what vertical authority? | Which queries show us, at what position, and on which page? |
| Tables | `link_sources`, `backlink_edges`, `link_verifications`, `domain_metrics`, `crawl_frontier` | `visibility_targets`, `gsc_query_positions`, `geo_visibility_snapshots`, `serp_rankings` |
| Primary metrics | `Boost&Rank Authority [proxy]`, referring domains, active/lost/broken edges | GSC clicks/impressions/CTR/position `[authoritative]`, SearXNG `best_proxy_rank` / visibility rate `[proxy]` |
| Shared infra | `data_sources`, `source_fetches`, `source_quotas`, `data_gaps`, `worker/urls.py`, `worker/backlinks/parser.py:extract_apex_domain` | Same — zero duplicated provenance or URL-normalization helpers |
| Score mixing | Does **not** alter `correlate.py` `WEIGHTS` | Does **not** alter `correlate.py` `WEIGHTS` or `domain_metrics` |

---

## 2. Current State Audit (at `HEAD` `488e402`) & Reuse Matrix

| Existing Asset | Current Capability / Constraint | How Phase B #3 Reuses It / Small Required Edits |
|---|---|---|
| `worker/search_connectors.py` | `google_token(credentials, site_host)` exchanges per-site refresh token (or host-checked global fallback only if `ALLOW_GLOBAL_GOOGLE_FALLBACK=true`); `resolve_gsc_property(token, gsc_property, site_host)` picks matching property via Sites API; `_property_host` normalizes `sc-domain:` and URL properties. `sync_gsc_metrics` syncs **page-only** `["date", "page"]` into `search_performance_metrics`. | **Directly reuse** `google_token`, `resolve_gsc_property`, `_property_host`, and `allow_global_google_fallback`. Leave `sync_gsc_metrics` and `search_performance_metrics` untouched. Add a dedicated query-level sync module `worker/visibility/gsc_queries.py`. |
| `db/migrations/009_technical_plans_geo_search.sql` + `014` + `015` | `search_performance_metrics` has `UNIQUE (site_id, source, url, metric_date)` (page grain, no query column). `geo_citation_checks` stores WF03 weekly probe results written by `seo_app` (no rank rows, no engine-level status, no `unresponsive_engines`). | Do **not** alter either table. Phase B #3 creates additive query-level tables `gsc_query_positions`, `geo_visibility_snapshots`, `serp_rankings`, and `visibility_targets`. |
| `worker/keyword_research.py` | `_searxng_search` reads `SEARXNG_URL` (default `http://searxng:8080`), queries `yahoo,bing,brave`, logs `source_fetches` under `searxng_serp`. | Reuse the `SEARXNG_URL` convention and leave `_searxng_search` unchanged for WF07 keyword research. Phase B #3's runner records under `searxng_visibility` with caching, rate limiting, `unresponsive_engines` inspection, and `serp_rankings` persistence. |
| `infra/searxng/settings.yml` | Enables `formats: [html, json]`, `limiter: false`, and engines `yahoo`, `bing`, `brave`. | Default `SEARXNG_ENGINES="yahoo,bing,brave"`. No change to `settings.yml` in Phase B #3. |
| `worker/safe_http.py` | `safe_get(..., allow_private=False)` blocks private/loopback/metadata IPs and validates redirects. `allow_private=True` is restricted to the internal configured `SEARXNG_URL`. | `searxng_runner.py` validates `SEARXNG_URL` scheme (`http`/`https`) and host, then calls `safe_get(url, timeout=10.0, allow_private=True, follow_redirects=False)` **only** against that configured origin — never against caller-supplied URLs. |
| `worker/provenance.py` | `SOURCE_RELIABILITY_DEFAULTS`, `record_fetch`, `get_cached_fetch`, `compute_cache_key`, `reserve_quota_slot`, `record_quota_outcome`, `upsert_data_gap`, `resolve_data_gap`, `sanitize_target_key`, `sanitize_error_detail`, `prune_expired_records`. **Note:** `reserve_quota_slot` currently fails closed on DB error only for `src == "psi_lighthouse"`. | Add `'gsc_query_analytics': 'authoritative'`, `'searxng_visibility': 'proxy'`, `'openserp': 'proxy'` to `SOURCE_RELIABILITY_DEFAULTS`. Update `reserve_quota_slot` to fail closed on DB error for `("psi_lighthouse", "gsc_query_analytics", "searxng_visibility")`. Extend `prune_expired_records()` with unconditional-`SAVEPOINT` Phase B #3 retention ops. |
| `worker/urls.py` & `worker/backlinks/parser.py` | `canonical_url`, `normalize_domain`, `same_site_host`, `strip_invisible`, and `extract_apex_domain` (multi-label ccTLD table). | Reused directly for URL normalization, target-site matching, and competitor apex grouping. |
| `worker/store.py` | `load_site(site_id)` (worker-only `VAULT_KEY` decrypt), `_norm_ar` Arabic folding (`أإآةى` → `اااهي`), `transaction()`. | Reused directly. Never log `site["credentials"]` or decrypted tokens. |
| `worker/bot/models.py:18-31` | `ALLOWED_WORKER_PATHS` allowlist of Telegram-triggerable worker routes. | All 7 `/visibility/*` routes are intentionally **excluded** from `ALLOWED_WORKER_PATHS`. |
| `worker/bot/repo.py`, `commands.py`, `composer.py` | Telegram `/health` (`worker/bot/commands.py:_cmd_health`, **not** unauthenticated `GET /health` in `worker/app.py:52`) attaches `result["provenance"]` and `result["backlink_summary"]`. `site_fact_summary` attaches `summary["backlinks"]`. | Optional read-only `visibility_summary` enrichment (gated on Open Question #3). Zero new slash command in default proposal. |

### 2.1 Provenance `source_key` Rules

- **`gsc_query_analytics`** (`authoritative` / `free_proprietary`): used for query-level GSC `source_fetches`, `source_quotas`, `data_gaps`, and `gsc_query_positions`. Distinct from page-level `gsc` so query sync failures/quotas never overwrite or confuse WF03 page-level GSC status.
- **`searxng_visibility`** (`proxy` / `self_hosted`): used for Phase B #3 SearXNG visibility `source_fetches`, cache entries, `source_quotas`, `data_gaps`, `geo_visibility_snapshots`, and `serp_rankings`. Distinct from WF07 discovery key `searxng_serp`.
- **`openserp`** (`proxy` / `self_hosted`, **`is_active = FALSE`**): catalog placeholder only. Phase B #3 does not deploy OpenSERP, does not call it, and does not accept `source_key='openserp'` on live runner endpoints.

---

## 3. Data Model — Additive Migration `db/migrations/021_visibility_rank.sql`

> [!IMPORTANT]
> Requires explicit user approval before creating `db/migrations/021_visibility_rank.sql` or adding its initdb mount to `infra/docker-compose.yml` (Guardrail #7).

### 3.1 Safety, Idempotency & Multi-Tenancy Rules

- Purely additive: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `ON CONFLICT (...) DO UPDATE/NOTHING`, and `DO $$ ... END $$;` grant block.
- **Zero `ALTER`, `UPDATE`, or `DELETE` on existing tables** (`sites`, `site_brain_items`, `search_performance_metrics`, `geo_citation_checks`, `content_calendar`, `backlink_edges`, `domain_metrics`, `bot_sessions`, etc.) — Guardrail #5.
- Every new table carries `tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE` and `site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE`.
- Single-writer privilege model matching `019` and `020`:
  - `REVOKE ALL ON TABLE visibility_targets, gsc_query_positions, geo_visibility_snapshots, serp_rankings FROM PUBLIC;`
  - `seo_worker`: `SELECT, INSERT, UPDATE, DELETE`
  - `seo_app`: `SELECT` only (plus explicit `REVOKE INSERT, UPDATE, DELETE`)
- Records `'021_visibility_rank'` in `schema_migration_markers` with `ON CONFLICT (name) DO NOTHING`.

### 3.2 Exact DDL

```sql
-- Phase B #3: Visibility / Rank Worker (GSC Query Positions + SearXNG Proxy Snapshots)
-- Idempotent; additive only; zero mutation of existing live client rows.

-- 1. Register visibility provenance sources in Phase B #1 catalog
INSERT INTO data_sources (
    source_key, display_name, reliability_class, cost_class,
    default_ttl_seconds, retention_days, daily_quota_limit, notes, caveat_text, is_active
) VALUES
    ('gsc_query_analytics', 'Google Search Console (Query-Level)', 'authoritative', 'free_proprietary',
     86400, 180, 1200,
     'Authoritative Google query/page/country/device clicks, impressions, CTR, and position.',
     'GSC lags ~2 days, omits zero-impression/low-volume anonymized queries, and requires verified per-site OAuth or host-matched global fallback.',
     TRUE),
    ('searxng_visibility', 'SearXNG Visibility Proxy', 'proxy', 'self_hosted',
     14400, 90, 500,
     'Self-hosted metasearch visibility snapshots (yahoo, bing, brave) for tracked queries.',
     'PROXY ONLY: SearXNG merged ordering is NOT true Google rank. Blocked/CAPTCHA responses are marked unverified.',
     TRUE),
    ('openserp', 'OpenSERP Cross-Engine Rank (Deferred Stub)', 'proxy', 'self_hosted',
     21600, 90, NULL,
     'Optional future cross-engine rank adapter. Not deployed in Phase B #3.',
     'Inactive stub pending a separate approved deployment spec.',
     FALSE)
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

-- 2. Tracked visibility target queries per site
CREATE TABLE IF NOT EXISTS visibility_targets (
    target_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    query_text TEXT NOT NULL CHECK (length(query_text) >= 1 AND length(query_text) <= 300),
    query_norm TEXT NOT NULL CHECK (length(query_norm) >= 1 AND length(query_norm) <= 300),
    query_hash TEXT NOT NULL CHECK (length(query_hash) = 64),
    query_source TEXT NOT NULL CHECK (query_source IN (
        'gsc', 'content_calendar', 'site_brain', 'competitor_discovery', 'manual'
    )),
    query_type TEXT NOT NULL DEFAULT 'non_branded' CHECK (query_type IN ('branded', 'non_branded')),
    locale TEXT NOT NULL DEFAULT 'en' CHECK (length(locale) <= 16),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    search_type TEXT NOT NULL DEFAULT 'web' CHECK (search_type IN ('web', 'image', 'video', 'news')),
    priority INT NOT NULL DEFAULT 50 CHECK (priority >= 1 AND priority <= 100),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_gsc_seen_at TIMESTAMPTZ NULL,
    last_serp_checked_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, query_hash)
);

CREATE INDEX IF NOT EXISTS idx_visibility_targets_site_due
    ON visibility_targets (site_id, is_active, priority DESC, last_serp_checked_at ASC NULLS FIRST)
    WHERE is_active = TRUE;
CREATE INDEX IF NOT EXISTS idx_visibility_targets_tenant_site
    ON visibility_targets (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_visibility_targets_inactive_updated
    ON visibility_targets (updated_at)
    WHERE is_active = FALSE;

-- 3. Authoritative GSC query-level search analytics rows
CREATE TABLE IF NOT EXISTS gsc_query_positions (
    row_id BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    metric_date DATE NOT NULL,
    query_text TEXT NOT NULL CHECK (length(query_text) >= 1 AND length(query_text) <= 500),
    query_hash TEXT NOT NULL CHECK (length(query_hash) = 64),
    page_url TEXT NOT NULL CHECK (length(page_url) <= 1024),
    page_hash TEXT NOT NULL CHECK (length(page_hash) = 64),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    device TEXT NOT NULL DEFAULT 'ALL' CHECK (device IN ('DESKTOP', 'MOBILE', 'TABLET', 'ALL')),
    search_type TEXT NOT NULL DEFAULT 'web' CHECK (search_type IN ('web', 'image', 'video', 'news')),
    dimension_grain TEXT NOT NULL DEFAULT 'full' CHECK (dimension_grain IN ('full', 'compact')),
    clicks INT NOT NULL DEFAULT 0 CHECK (clicks >= 0),
    impressions INT NOT NULL DEFAULT 0 CHECK (impressions >= 0),
    ctr NUMERIC(6,4) NOT NULL DEFAULT 0 CHECK (ctr >= 0 AND ctr <= 1),
    position NUMERIC(6,2) NOT NULL CHECK (position >= 1),
    position_bucket TEXT NOT NULL CHECK (position_bucket IN ('top_3', 'top_10', 'page_2', 'beyond_20')),
    gsc_property TEXT NOT NULL CHECK (length(gsc_property) <= 255),
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, metric_date, query_hash, page_hash, country, device, search_type, dimension_grain)
);

CREATE INDEX IF NOT EXISTS idx_gsc_query_pos_site_grain_date
    ON gsc_query_positions (site_id, dimension_grain, metric_date DESC);
CREATE INDEX IF NOT EXISTS idx_gsc_query_pos_site_qhash_date
    ON gsc_query_positions (site_id, query_hash, metric_date DESC);
CREATE INDEX IF NOT EXISTS idx_gsc_query_pos_tenant_site
    ON gsc_query_positions (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_gsc_query_pos_metric_date
    ON gsc_query_positions (metric_date);

-- 4. Proxy visibility snapshot headers (created BEFORE serp_rankings for FK)
CREATE TABLE IF NOT EXISTS geo_visibility_snapshots (
    snapshot_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    target_id UUID NULL REFERENCES visibility_targets(target_id) ON DELETE SET NULL,
    run_id TEXT NOT NULL CHECK (length(run_id) <= 64),
    source_key TEXT NOT NULL REFERENCES data_sources(source_key) CHECK (source_key IN ('searxng_visibility', 'openserp')),
    query_text TEXT NOT NULL CHECK (length(query_text) >= 1 AND length(query_text) <= 300),
    query_hash TEXT NOT NULL CHECK (length(query_hash) = 64),
    query_type TEXT NOT NULL DEFAULT 'non_branded' CHECK (query_type IN ('branded', 'non_branded')),
    locale TEXT NOT NULL DEFAULT 'en' CHECK (length(locale) <= 16),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    engines_requested JSONB NOT NULL DEFAULT '[]'::jsonb,
    engines_responded JSONB NOT NULL DEFAULT '[]'::jsonb,
    unresponsive_engines JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL CHECK (status IN (
        'ok', 'cached', 'partial', 'blocked', 'captcha', 'rate_limited', 'timeout', 'error', 'unverified'
    )),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('proxy', 'unverified')),
    total_results INT NOT NULL DEFAULT 0 CHECK (total_results >= 0),
    site_found BOOLEAN NOT NULL DEFAULT FALSE,
    best_proxy_rank INT NULL CHECK (best_proxy_rank IS NULL OR (best_proxy_rank >= 1 AND best_proxy_rank <= 100)),
    best_proxy_url TEXT NULL CHECK (best_proxy_url IS NULL OR length(best_proxy_url) <= 1024),
    brand_mentioned BOOLEAN NOT NULL DEFAULT FALSE,
    top_competitor_domains JSONB NOT NULL DEFAULT '[]'::jsonb,
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (status IN ('ok', 'cached', 'partial') AND reliability_label = 'proxy')
        OR (status NOT IN ('ok', 'cached', 'partial') AND reliability_label = 'unverified')
    )
);

CREATE INDEX IF NOT EXISTS idx_geo_vis_snap_site_at
    ON geo_visibility_snapshots (site_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_vis_snap_site_qhash_at
    ON geo_visibility_snapshots (site_id, query_hash, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_vis_snap_tenant_site
    ON geo_visibility_snapshots (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_geo_vis_snap_observed_at
    ON geo_visibility_snapshots (observed_at);

-- 5. Individual SERP result rows belonging to a snapshot (strictly proxy/unverified)
CREATE TABLE IF NOT EXISTS serp_rankings (
    ranking_id BIGSERIAL PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    target_id UUID NULL REFERENCES visibility_targets(target_id) ON DELETE SET NULL,
    snapshot_id UUID NOT NULL REFERENCES geo_visibility_snapshots(snapshot_id) ON DELETE CASCADE,
    source_key TEXT NOT NULL REFERENCES data_sources(source_key) CHECK (source_key IN ('searxng_visibility', 'openserp')),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('proxy', 'unverified')),
    engine TEXT NOT NULL CHECK (length(engine) <= 64),
    query_text TEXT NOT NULL CHECK (length(query_text) >= 1 AND length(query_text) <= 300),
    locale TEXT NOT NULL DEFAULT 'en' CHECK (length(locale) <= 16),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    result_rank INT NOT NULL CHECK (result_rank >= 1 AND result_rank <= 100),
    result_url TEXT NOT NULL CHECK (length(result_url) <= 1024),
    result_host TEXT NOT NULL CHECK (length(result_host) <= 255),
    result_apex_domain TEXT NOT NULL CHECK (length(result_apex_domain) <= 255),
    is_target_site BOOLEAN NOT NULL DEFAULT FALSE,
    result_title TEXT NOT NULL DEFAULT '' CHECK (length(result_title) <= 300),
    result_snippet TEXT NOT NULL DEFAULT '' CHECK (length(result_snippet) <= 500),
    engines_list JSONB NOT NULL DEFAULT '[]'::jsonb,
    engine_positions JSONB NOT NULL DEFAULT '{}'::jsonb,
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (snapshot_id, result_rank)
);

CREATE INDEX IF NOT EXISTS idx_serp_rankings_snapshot_rank
    ON serp_rankings (snapshot_id, result_rank);
CREATE INDEX IF NOT EXISTS idx_serp_rankings_site_target_at
    ON serp_rankings (site_id, is_target_site, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_serp_rankings_site_apex_at
    ON serp_rankings (site_id, result_apex_domain, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_serp_rankings_tenant_site
    ON serp_rankings (tenant_id, site_id);

-- 6. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE visibility_targets, gsc_query_positions, geo_visibility_snapshots, serp_rankings FROM PUBLIC;
REVOKE ALL ON SEQUENCE gsc_query_positions_row_id_seq, serp_rankings_ranking_id_seq FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE visibility_targets, gsc_query_positions, geo_visibility_snapshots, serp_rankings TO seo_worker;
        GRANT USAGE, SELECT ON SEQUENCE gsc_query_positions_row_id_seq, serp_rankings_ranking_id_seq TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE visibility_targets, gsc_query_positions, geo_visibility_snapshots, serp_rankings TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE visibility_targets, gsc_query_positions, geo_visibility_snapshots, serp_rankings FROM seo_app;
    END IF;
END $$;

-- 7. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('021_visibility_rank')
ON CONFLICT (name) DO NOTHING;
```

### 3.3 Hash & Normalization Contracts (Shared in `worker/visibility/__init__.py`)

- `normalize_query(text: str, *, max_len: int = 300) -> str`: `strip_invisible`, collapse whitespace, `.lower()`, apply `worker.store._norm_ar(...)` (Arabic `أإآةى` → `اااهي`), truncate to `max_len` chars.
- `normalize_country(value: str | None) -> str`: strip + `.upper()`. If length is 3 and ASCII alpha, return as-is. If length is 2, map common ISO-2 → ISO-3 (`EG→EGY`, `SA→SAU`, `AE→ARE`, `KW→KWT`, `QA→QAT`, `BH→BHR`, `OM→OMN`, `JO→JOR`, `LB→LBN`, `MA→MAR`, `TN→TUN`, `DZ→DZA`, `IQ→IRQ`, `US→USA`, `GB→GBR`, `DE→DEU`, `FR→FRA`, `ES→ESP`, `IT→ITA`, `CA→CAN`, `AU→AUS`, `IN→IND`, `TR→TUR`); otherwise return `'ZZZ'`.
- `normalize_device(value: str | None) -> str`: `.upper()`, return if in `('DESKTOP', 'MOBILE', 'TABLET', 'ALL')`, else `'ALL'`.
- `compute_query_hash(query_norm: str, locale: str, country: str, search_type: str = "web") -> str`: SHA-256 hex digest of `f"{query_norm}|{locale.lower()}|{normalize_country(country)}|{search_type.lower()}"` (`64` chars).
- `compute_page_hash(page_url: str) -> str`: SHA-256 hex digest of canonicalized `page_url` (`64` chars).
- `classify_position_bucket(position: float) -> str`:
  - `position <= 3.0` → `'top_3'`
  - `position <= 10.0` → `'top_10'`
  - `position <= 20.0` → `'page_2'`
  - `position > 20.0` → `'beyond_20'`

### 3.4 Pinned Module-Level Entrypoints

- `worker/visibility/gsc_queries.py`:
  `sync_gsc_query_positions(site_id: str, site: dict[str, Any], *, days: int = 7, dimension_grain: str = "full", search_type: str = "web", http_post: Any = None, conn: Any = None) -> dict[str, Any]`
- `worker/visibility/targets.py`:
  `classify_query_type(query_norm: str, *, domain: str, market_json: dict[str, Any] | None = None) -> str`
  `seed_visibility_targets(site_id: str, site: dict[str, Any], *, sources: list[str] | None = None, extra_queries: list[str] | None = None, locale: str | None = None, country: str | None = None, conn: Any = None) -> dict[str, Any]`
- `worker/visibility/searxng_runner.py`:
  `run_searxng_visibility(site_id: str, site: dict[str, Any], *, limit: int = 15, engines: list[str] | None = None, force_refresh: bool = False, http_get: Any = None, conn: Any = None) -> dict[str, Any]`
- `worker/visibility/reporting.py`:
  `get_visibility_summary(site_id: str, tenant_id: str, *, days: int = 28, dimension_grain: str = "full", conn: Any = None) -> dict[str, Any]`
  `list_gsc_queries(site_id: str, tenant_id: str, *, days: int = 28, dimension_grain: str = "full", bucket: str | None = None, device: str | None = None, country: str | None = None, search_type: str | None = None, sort: str = "impressions", order: str = "desc", limit: int = 50, offset: int = 0, conn: Any = None) -> dict[str, Any]`
  `list_serp_snapshots(site_id: str, tenant_id: str, *, days: int = 28, status: str | None = None, query_type: str | None = None, include_rankings: bool = False, limit: int = 50, offset: int = 0, conn: Any = None) -> dict[str, Any]`
  `list_visibility_targets(site_id: str, tenant_id: str, *, is_active: bool | None = None, query_source: str | None = None, query_type: str | None = None, limit: int = 50, offset: int = 0, conn: Any = None) -> dict[str, Any]`

---

## 4. GSC Query-Level Connector (`worker/visibility/gsc_queries.py`)

### 4.1 Credential, Property & Multi-Tenant Isolation

1. Load site via `store.load_site(site_id)` (raises HTTP `404` if missing/inactive). **Important:** `store.load_site` does **not** return `site_id` in its dict (`worker/store.py:66-72`); callers always pass `site_id = str(req.site_id)` explicitly alongside `site`. Derive `site_host = normalize_domain(canonical_host or domain)`.
2. Call `search_connectors.google_token(site.get("credentials"), site_host or None)`.
   - Per-site vault credentials always take precedence.
   - Global `GOOGLE_*` env vars are used **only** when `ALLOW_GLOBAL_GOOGLE_FALLBACK=true` AND `site_host` is known.
   - Note: `google_token()` catches refresh exceptions and returns `(None, source, "oauth_error:<ExcType>")` without raw HTTP status. Map `err` starting with `"oauth_error:"` to `status="blocked"`, `reliability_label="unverified"`, gap `gsc_query_oauth_expired` (`warning`), and map `"google_oauth_unset"` / `"global_google_oauth_unset"` / `"global_fallback_host_unknown"` to `status="skipped"`, `reliability_label="unverified"`, gap `gsc_query_oauth_unset` (`info`).
3. Call `search_connectors.resolve_gsc_property(token, site.get("gsc_property"), site_host)`.
   - If `source == "global"` and `_property_host(prop) != site_host`, deny immediately with `status="skipped"`, `reason="global_fallback_property_mismatch"`, gap `gsc_query_property_unset`.
4. **Never log or persist** `access_token`, `refresh_token`, `client_secret`, or raw `Authorization` headers. Always run `provenance.sanitize_error_detail(str(exc), max_len=200)` before storing `error_detail`.

### 4.2 Dimensions, Grain, Freshness & Pagination

- **Default dimensions (`dimension_grain='full'`):** `["date", "query", "page", "country", "device"]`
- **Compact mode (`dimension_grain='compact'`):** `["date", "query", "page"]` with `country='ZZZ'`, `device='ALL'` (lower row volume for large sites; explicitly stored in `dimension_grain` so full and compact rows never double-count in aggregations).
- **`searchType`:** `'web'` (default), allowed: `('web', 'image', 'video', 'news')`.
- **Freshness window:** `end_date = dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=GSC_LAG_DAYS)` (default `GSC_LAG_DAYS = 2`, env-overridable `1..7`). `start_date = end_date - dt.timedelta(days=days - 1)` where `days` defaults to `7` (`1..90`).
- **Pagination & bounds:** `rowLimit = 25000`, `GSC_QUERY_MAX_PAGES = 4` (max `100,000` rows per sync call), `VISIBILITY_RUN_BUDGET_SEC = 45`. If the final fetched page returns `rowLimit` rows and `pages == max_pages` (or budget expires before pagination ends), mark `truncated = True` and upsert info gap `gsc_query_row_cap_reached`.
- **Sanitization:** For each row, `page_url` is canonicalized via `canonical_url(raw_page, canonical_host=canonical_host or domain)` and passed through `sanitize_target_key(..., max_len=1024)` (strips userinfo and sensitive query parameters like `token=`, `key=`, `auth=`). `query_text` is stripped of invisible chars and truncated to `500` chars (skip if empty). `country` is passed through `normalize_country(...)` (`ISO-2 → ISO-3` or `'ZZZ'`). `device` is passed through `normalize_device(...)`. `ctr` is clamped to `[0.0, 1.0]`. Rows with `position < 1` or invalid date are skipped and counted in `rows_skipped`.
- **Target feedback loop:** After upserting `gsc_query_positions`, update `visibility_targets.last_gsc_seen_at = NOW()` matching on **`(site_id, query_norm)`** (using `normalize_query(row.query_text, max_len=300)`), **not** `query_hash` — because GSC rows carry per-row `country` and no `locale`, whereas `visibility_targets` carry inferred `locale` and site-level `country`. Do **not** auto-create unlimited targets here — target seeding is explicit via `/visibility/targets/seed`.

### 4.3 Quota & Error-to-Provenance Mapping

Before calling the GSC Search Analytics endpoint, call (using exact `worker/provenance.py:399-408` parameter names):
```python
provenance.reserve_quota_slot(
    "gsc_query_analytics",
    tenant_id=tid,
    site_id=sid,
    global_daily_limit=cfg["gsc_global_daily_cap"],  # default 1200
    site_daily_limit=cfg["gsc_site_daily_cap"],      # default 20
)
```
Note: `worker/provenance.py:reserve_quota_slot` is updated to **fail closed on DB errors** for `("psi_lighthouse", "gsc_query_analytics", "searxng_visibility")` so quota/backoff DB failures never trigger unmetered outbound requests. Each paginated HTTP call reserves one quota slot.

- **Quota denial HTTP code rule (applies to both GSC sync and SearXNG run):**
  - If **0** uncached calls succeeded (first slot denied): return HTTP `429` for `reason == "quota_exceeded"` and HTTP `503` for `reason in ("backoff", "quota_check_failed")`.
  - If **>= 1** page/query already succeeded and a later slot is denied: persist all already-fetched rows and return HTTP `200` with `truncated: true` and `stopped_reason: reason`.
  - Distinct gap codes: `gsc_query_quota_exceeded` (for `quota_exceeded`), `gsc_query_backoff` (for `backoff`), and `gsc_query_quota_check_failed` (for `quota_check_failed`).

| Condition / HTTP Status | `source_fetches.status` | `reliability_label` | Quota / Backoff | `data_gaps` Action (`source_key='gsc_query_analytics'`) | API Result |
|---|---|---|---|---|---|
| OAuth credentials unset | `skipped` | `unverified` | none | upsert `gsc_query_oauth_unset` (`info`) | `200` `{status: "skipped", reason}` |
| Property missing / host mismatch | `skipped` | `unverified` | none | upsert `gsc_query_property_unset` (`info`) | `200` `{status: "skipped", reason}` |
| Quota exceeded | `skipped` | `unverified` | none | upsert `gsc_query_quota_exceeded` (`warning`) | `429` (no fabricated data) |
| Backoff active or quota DB error | `unverified` | `unverified` | honor `backoff_until` | upsert `gsc_query_backoff` or `gsc_query_quota_check_failed` (`warning`) | `503` (first slot) / `200` `truncated=true` (mid-run) |
| HTTP `401` | `blocked` | `unverified` | `record_quota_outcome(status="blocked")` | upsert `gsc_query_oauth_expired` (`warning`) | `200` `{status: "blocked", reason: "http_401"}` |
| HTTP `403` | `blocked` | `unverified` | `record_quota_outcome(status="blocked")` | upsert `gsc_query_permission_denied` (`warning`) | `200` `{status: "blocked", reason: "http_403"}` |
| HTTP `429` | `rate_limited` | `unverified` | `record_quota_outcome(status="rate_limited", retry_after_sec=...)` | upsert `gsc_query_rate_limited` (`warning`) | `200` `{status: "rate_limited", reason: "http_429"}` |
| Timeout | `timeout` | `unverified` | `record_quota_outcome(status="timeout")` | upsert `gsc_query_error` (`warning`) | `200` `{status: "timeout", reason}` |
| HTTP `5xx` / parse error | `error` | `unverified` | `record_quota_outcome(status="error")` | upsert `gsc_query_error` (`warning`) | `200` `{status: "error", reason}` |
| HTTP `200` (complete) | `ok` | `authoritative` | `record_quota_outcome(status="ok")` | resolve `oauth_unset`, `property_unset`, `oauth_expired`, `permission_denied`, `rate_limited`, `quota_exceeded`, `backoff`, `quota_check_failed`, `query_error`, `row_cap_reached` | `200` `{status: "ok", rows_synced, ...}` |
| HTTP `200` (truncated) | `ok` | `authoritative` | `record_quota_outcome(status="ok")` | resolve transient errors; upsert `gsc_query_row_cap_reached` (`info`) | `200` `{status: "ok", truncated: true, ...}` |

---

## 5. SearXNG Visibility Runner (`worker/visibility/searxng_runner.py`) & Target Seeding (`worker/visibility/targets.py`)

### 5.1 Target Seeding (`worker/visibility/targets.py`)

- Supported `sources` (default `["gsc", "content_calendar", "site_brain"]`):
  - `gsc` (cap `30`/seed): top queries by `SUM(impressions)` over last `28` days from `gsc_query_positions` (truncate `query_text` to `300` chars; falling back to empty list if none synced yet).
  - `content_calendar` (cap `20`/seed): distinct non-empty `target_keyword` rows scoped to `site_id` (truncate to `300` chars).
  - `site_brain` (cap `15`/seed): cleaned `title` / H1 snippets from `site_brain_items` (`COALESCE(slug, '') <> 'llms.txt'`), truncated to `120` chars, skipping short boilerplate (`< 3` words or `< 6` chars).
  - `competitor_discovery` / `manual` (cap `25`/request via `extra_queries`): stripped, invisible-chars removed, length `2..200`.
- **Total active target cap per site:** `VISIBILITY_MAX_TARGETS_PER_SITE = 100` (env-overridable `10..500`). Inserts stop once active target count reaches the cap; duplicate `(site_id, query_hash)` rows keep existing `priority` or raise it via `GREATEST(...)`.
- **Branded vs non-branded detection (`classify_query_type`):** zero hardcoded client names. Builds a normalized token set from:
  1. Site apex domain stem (e.g., `alpha.example` → `alpha`)
  2. `market_json.aliases` (if present)
  3. Brand tokens explicitly passed in `market_json.brand_name` (if present)
  If any brand token (`len >= 3`) appears in `query_norm`, mark `query_type = 'branded'`; otherwise `'non_branded'`.
- **Locale/country resolution:** uses `market_json.language` / `market_json.country` when set, otherwise infers `'ar'` if Arabic script (`\u0600-\u06FF`) is present in the query (`country='ZZZ'`) and `'en'` otherwise.

### 5.2 SearXNG Endpoint Security & Engine Allowlist

- Read `SEARXNG_URL` from env (default `http://searxng:8080`). Validate `urlparse(base)` has `scheme in ("http", "https")` and non-empty `hostname`; **never** accept a URL from request parameters or database rows.
- Call `worker.safe_http.safe_get(url, timeout=10.0, allow_private=True, follow_redirects=False)` against the validated internal `SEARXNG_URL` origin only.
  - Because `follow_redirects=False`, a compromised response cannot bounce the worker to an arbitrary internal/metadata host.
- **Engine allowlist:** `SEARXNG_ENGINES` env (default `"yahoo,bing,brave"` matching `infra/searxng/settings.yml`). Caller-supplied `engines` parameter is intersected with the allowlist; if empty, HTTP `422`.
- **No Crawl4AI fallback, no CAPTCHA solving, no proxy pools.**

### 5.3 Caching, Rate Limiting & Quota Semantics

- **Cache lookup (tenant-isolated, exact `worker/provenance.py:128-137` signature):**
  ```python
  cache_key = provenance.compute_cache_key(
      tid,
      sid,
      "searxng_visibility",
      f"/q/{query_hash}",
      strategy=",".join(engines_sorted),
      locale=locale,
  )
  ```
  - Including `tid` and `sid` ensures cached snapshots never leak across tenants (each snapshot's `is_target_site` and `brand_mentioned` are tenant-specific).
  - Default TTL: `SEARXNG_CACHE_TTL_SECONDS = 14400` (`4` hours, env-overridable).
  - Cached payload is compact JSON (`<= 256 KB`: top `20` results + `unresponsive_engines` + `engines_responded` — never raw HTML).
  - **Do NOT cache `'partial'` responses** (so transient upstream engine failures do not mask recovery for 4 hours); cache only clean `status='ok'` responses.
  - On cache hit: persist a `geo_visibility_snapshots` row with `status='cached'`, `reliability_label='proxy'`, `fetch_id=cached_fetch_id` (and corresponding `serp_rankings` rows), consuming **zero** outbound SearXNG quota.
- **Quota & backoff (cache miss only, exact `worker/provenance.py:399-408` kwargs):**
  ```python
  provenance.reserve_quota_slot(
      "searxng_visibility",
      tenant_id=tid,
      site_id=sid,
      global_daily_limit=cfg["searxng_global_daily_cap"],  # default 500
      site_daily_limit=cfg["searxng_site_daily_cap"],      # default 50
  )
  ```
  (Fail-closed on DB errors; follows the same first-slot `429`/`503` vs mid-run `200` `truncated=True` rule defined in §4.3, with gap codes `searxng_quota_exceeded`, `searxng_backoff`, and `searxng_quota_check_failed`, all resolved on clean HTTP `200`.)
  - **Backoff note:** existing `worker/provenance.py:613-620` sets `backoff_until` immediately on failure #1 for `rate_limited`, and on **`new_failures >= 2`** (2nd consecutive failure) for `("timeout", "error", "blocked", "captcha")`. Phase B #3 preserves that existing Phase B #1 behavior unchanged.
- **Politeness & bounds:**
  - `SEARXNG_QUERY_DELAY_SEC = 2.0` between consecutive uncached SearXNG queries.
  - `SEARXNG_MAX_QUERIES_PER_RUN = 15` (API `limit` bounded `1..25`).
  - `VISIBILITY_RUN_BUDGET_SEC = 45`. If `now + delay >= deadline`, stop cleanly without bypassing delay and return `budget_exhausted: true`.

### 5.4 `unresponsive_engines` & Challenge Classification Table

SearXNG JSON responses return `results` (list) and `unresponsive_engines` (list of `[engine_name, reason_string]` pairs).

| Response Condition | `geo_visibility_snapshots.status` | `source_fetches.status` | `reliability_label` | `record_quota_outcome` | `data_gaps` (`searxng_visibility`) | Run Behavior |
|---|---|---|---|---|---|---|
| `results == []` AND any unresponsive reason contains `captcha`, `recaptcha`, `turnstile`, `challenge`, `cloudflare` (or body matches `worker.crawl4ai_client.is_challenge_page(dict(resp.headers), resp.text)`) | `captcha` | `captcha` | `unverified` | `captcha` (backoff on 2nd consecutive) | upsert `searxng_engines_blocked` (`warning`) | **Abort remaining uncached queries** |
| HTTP `429` OR (`results == []` AND reason contains `429`, `too many`, `suspended`, `rate`) | `rate_limited` | `rate_limited` | `unverified` | `rate_limited` (immediate exp backoff) | upsert `searxng_rate_limited` (`warning`) | **Abort remaining uncached queries** |
| HTTP `401`/`403` OR (`results == []` AND reason contains `403`, `access denied`, `forbidden`, `blocked`) | `blocked` | `blocked` | `unverified` | `blocked` (backoff on 2nd consecutive) | upsert `searxng_engines_blocked` (`warning`) | **Abort remaining uncached queries** |
| HTTP `3xx` (unexpected redirect with `follow_redirects=False`) | `error` | `error` | `unverified` | `error` | upsert `searxng_probe_failed` (`warning`) | Abort remaining uncached queries |
| Timeout exception | `timeout` | `timeout` | `unverified` | `timeout` | upsert `searxng_probe_failed` (`warning`) | Continue until budget/consecutive backoff |
| Other HTTP `>= 400` / JSON parse failure | `error` | `error` | `unverified` | `error` | upsert `searxng_probe_failed` (`warning`) | Continue until budget/consecutive backoff |
| `results != []` AND `unresponsive_engines != []` | `partial` | **`ok`** (`meta={"partial": True, "unresponsive_engines": ...}`, **not cached**) | `proxy` | `ok` | upsert `searxng_partial_coverage` (`info`) | Persist results + engine coverage |
| `results == []` AND `unresponsive_engines == []` | `ok` | `ok` | `proxy` | `ok` | resolve `searxng_probe_failed`, `searxng_engines_blocked`, `searxng_rate_limited` | Valid empty result (`site_found=False`) |
| `results != []` AND `unresponsive_engines == []` | `ok` | `ok` | `proxy` | `ok` | resolve transient SearXNG gaps | Persist up to top `20` `serp_rankings` & cache |

- **`source_fetches.status` note:** Migration `019`'s CHECK constraint does not include `'partial'`, so partial SearXNG snapshots record `source_fetches.status='ok'` with `reliability_label='proxy'` and `meta.partial=True` (and skip caching).
- **Snapshot field derivations:**
  - `engines_responded`: `[e for e in engines_requested if e not in unresponsive_engine_names]`.
  - `total_results`: `len(raw_results)` (do not trust SearXNG's `number_of_results`, which is frequently `0`/inaccurate).
- **Result extraction per row (`serp_rankings`):**
  - `reliability_label`: always copied from the parent `geo_visibility_snapshots.reliability_label`.
  - `result_rank`: 1-based index (`1..20` cap per snapshot, `CHECK 1..100`).
  - `result_url`: `sanitize_target_key(canonical_url(raw_url) or raw_url, max_len=1024)`.
  - `result_title`: `strip_invisible(...)[:300]`.
  - `result_snippet`: `strip_invisible(...)[:500]`.
  - `result_host` / `result_apex_domain`: via `normalize_domain` and `extract_apex_domain`.
  - `is_target_site`: `same_site_host(result_host, site_host)` (or matching `canonical_host`).
  - `engine`: primary engine from `r.get("engine")` or `"searxng_merged"`.
  - `engines_list`: list of engines reporting this URL (`r.get("engines")`).
  - `engine_positions`: `{"positions": r.get("positions")}` when provided by SearXNG JSON.
  - `brand_mentioned` (on snapshot): `True` if any brand token (domain stem / `market_json.aliases` / `market_json.brand_name`, `len >= 3`) appears in any result's normalized title or snippet.
  - `top_competitor_domains`: top `10` non-target `result_apex_domain` values by best rank.

---

## 6. Ranking Semantics, Orchestration & API Contract

### 6.1 Ranking Semantics & Exact Formulas (`worker/visibility/reporting.py`)

**Authoritative (`gsc_query_analytics`)** — *never* mixed with proxy numbers:
- `weighted_position = SUM(position * impressions) / NULLIF(SUM(impressions), 0)` (rounded to 2 decimals; `None` if 0 impressions).
- `weighted_ctr = SUM(clicks) / NULLIF(SUM(impressions), 0)` (rounded to 4 decimals; `None` if 0 impressions).
- `position_delta = round(prev_weighted_position - curr_weighted_position, 2)` (**positive = improved** rank; `None` if either window has 0 impressions).
- `bucket_counts`: distinct `(query_hash)` counts grouped by bucket of each query's impression-weighted position (`top_3`, `top_10`, `page_2`, `beyond_20`).
- **Explicit caveats returned in JSON:** `["Authoritative Google data from GSC.", "Typically lags ~2 days behind live search.", "Zero-impression and anonymized low-volume queries are omitted by Google."]`.
- Queries filter by `dimension_grain` (default `'full'`) so `'full'` and `'compact'` rows are never summed together.

**Proxy (`searxng_visibility`)** — *explicitly labeled `NOT Google rank`*:
- Uses the **latest snapshot per `query_hash`** inside the requested window (`days`, default `28`, `1..90`).
- Only snapshots with `status IN ('ok', 'cached', 'partial')` (`reliability_label = 'proxy'`) contribute to visibility rates; `unverified` snapshots are counted separately in `unverified_snapshots` and **never** treated as rank-absent (`not found`).
- `visibility_rate_pct = round(100.0 * count(site_found=True) / NULLIF(count(proxy_snapshots), 0), 1)`
- `brand_mention_rate_pct = round(100.0 * count(brand_mentioned=True) / NULLIF(count(proxy_snapshots), 0), 1)`
- `avg_proxy_rank = round(AVG(best_proxy_rank) WHERE site_found=True, 2)`
- **Explicit caveat returned in JSON:** `"PROXY ONLY: SearXNG merged ordering (yahoo/bing/brave) is NOT true Google rank."`

### 6.2 Internal API Endpoints (`worker/app.py`)

All 7 routes require `Depends(require_token)`, load the site via `store.load_site` (returning HTTP `404` on unknown/inactive site), scope every SQL query by `site_id = %s::uuid AND tenant_id = %s::uuid`, and are **excluded** from `ALLOWED_WORKER_PATHS` (`worker/bot/models.py`).

#### Pydantic Request Models
```python
class VisibilityTargetsSeedRequest(BaseModel):
    site_id: UUID
    sources: list[str] = Field(default_factory=lambda: ["gsc", "content_calendar", "site_brain"])
    extra_queries: list[str] = Field(default_factory=list, max_length=25)
    locale: str | None = Field(default=None, max_length=16)
    country: str | None = Field(default=None, min_length=3, max_length=3)

class VisibilityGscSyncRequest(BaseModel):
    site_id: UUID
    days: int = Field(default=7, ge=1, le=90)
    dimension_grain: Literal["full", "compact"] = "full"
    search_type: Literal["web", "image", "video", "news"] = "web"

class VisibilitySearxngRunRequest(BaseModel):
    site_id: UUID
    limit: int = Field(default=15, ge=1, le=25)
    engines: list[str] | None = Field(default=None, max_length=5)
    force_refresh: bool = False
```

#### Endpoint Summary

| Method & Path | Purpose | Bounds / Allowlists | Key Errors |
|---|---|---|---|
| `GET /visibility/site/{site_id}/summary` | Separate `gsc` (`authoritative`) and `searxng_proxy` (`proxy`) rollups, `open_gaps`, caveats | `days=28` (`1..90`), `dimension_grain='full'` (`'full'\|'compact'`) | `404`, `422` |
| `GET /visibility/site/{site_id}/gsc-queries` | Paginated authoritative GSC query positions | `days=28` (`1..90`), `dimension_grain='full'`, `bucket` in `('top_3','top_10','page_2','beyond_20')`, `device` in `('DESKTOP','MOBILE','TABLET','ALL')`, `country` (3-char upper), `search_type` in `('web','image','video','news')`, `sort='impressions'` in `('impressions','clicks','ctr','position','metric_date')`, `order='desc'` in `('asc','desc')`, `limit=50` (`1..200`), `offset=0` (`>=0`) | `404`, `422` |
| `GET /visibility/site/{site_id}/serp-snapshots` | Paginated SearXNG proxy snapshots (optional `include_rankings=true` for top 20 rows/snapshot) | `days=28` (`1..90`), `status` in `('ok','cached','partial','blocked','captcha','rate_limited','timeout','error','unverified')`, `query_type` in `('branded','non_branded')`, `include_rankings=false`, `limit=50` (`1..100`), `offset=0` (`>=0`), ordered `observed_at DESC, snapshot_id ASC` | `404`, `422` |
| `GET /visibility/site/{site_id}/targets` | Paginated tracked queries | `is_active` optional bool, `query_source` in `('gsc','content_calendar','site_brain','competitor_discovery','manual')`, `query_type` in `('branded','non_branded')`, `limit=50` (`1..200`), `offset=0` (`>=0`), ordered `priority DESC, last_serp_checked_at ASC NULLS FIRST, target_id ASC` | `404`, `422` |
| `POST /visibility/targets/seed` | Seed `visibility_targets` from GSC/calendar/Site Brain/`extra_queries` (capped at `100` active/site) | `sources` subset of `('gsc','content_calendar','site_brain','competitor_discovery','manual')` | `404`, `422` |
| `POST /visibility/gsc/sync` | Sync authoritative query-level GSC data into `gsc_query_positions` | `days` `1..90`, `dimension_grain`, `search_type` | `404`, `422`, `429` (first-slot quota), `503` (first-slot backoff/DB) |
| `POST /visibility/searxng/run` | Run bounded SearXNG proxy visibility batch for due active targets | `limit` `1..25`, `engines` intersected with allowlist | `404`, `422`, `429` (first-slot quota), `503` (first-slot backoff/DB) |

### 6.3 Optional Read-Only Telegram Surfacing (Gated on Open Question #3)

**Default recommendation:** **no new `/visibility` slash command in Phase B #3** — match Phase B #2's lean read-only pattern by surfacing compact, strictly separated lines in **Telegram `/health` (`worker/bot/commands.py:_cmd_health`)** and `site_fact_summary` only when data exists (**never** on unauthenticated liveness `GET /health`):
- EN:
  - `GSC Visibility [authoritative]: <b>{q_cnt}</b> queries · avg pos <b>{avg_pos}</b> · {top10} top-10 (lag ~2d)`
  - `SearXNG Visibility [proxy, not Google rank]: <b>{vis_pct}%</b> ({found}/{checked} queries)`
- AR:
  - `ظهور GSC [authoritative]: <b>{q_cnt}</b> كلمة · متوسط ترتيب <b>{avg_pos}</b> · {top10} ضمن أول 10`
  - `ظهور SearXNG [proxy، ليس ترتيب جوجل]: <b>{vis_pct}%</b> ({found}/{checked} كلمة)`
- All values HTML-escaped, zero invisible BiDi inside `<code>`, balanced tags, message `<= 3900` chars.

---

## 7. Scheduling, Deployment, Env Vars, Retention & Rollback

### 7.1 Deployment & Proposed `infra/docker-compose.yml` Diff

- **Zero new containers** — runs inside existing `seo_worker` (`512M` RAM limit, zero new pip deps in `worker/requirements.txt`).
- **Scheduling:** API/CLI-triggered only in Phase B #3 (no new n8n workflow).
- **Zero edits to `infra/.env`.**
- **Exact proposed `infra/docker-compose.yml` changes (pending approval):**
  1. Under `services.postgres.volumes` (right after `23_mig_020_backlink_index.sql:ro`):
     ```yaml
      - ../db/migrations/021_visibility_rank.sql:/docker-entrypoint-initdb.d/24_mig_021_visibility_rank.sql:ro
     ```
  2. Under `services.worker.environment` (optional explicit passthrough — already defaults to `http://searxng:8080`):
     ```yaml
      SEARXNG_URL: ${SEARXNG_URL:-http://searxng:8080}
     ```
- All existing compose guards stay unchanged: `127.0.0.1:5678:5678`, `N8N_WEBHOOK_URL`, `16..20_mig_013..017`, `21_mig_018_bot_state.sql`, `22_mig_019_data_provenance_quota.sql:ro`, `23_mig_020_backlink_index.sql:ro`, `../data/backlinks:/data/backlinks:ro`, and zero `N8N_BLOCK_ENV_ACCESS_IN_NODE`.

### 7.2 Environment Variables & Defaults (All Env-Overridable)

| Env Var | Default | Bounds | Purpose |
|---|---|---|---|
| `GSC_LAG_DAYS` | `2` | `1..7` | End-date lag behind UTC today for finalized GSC data |
| `GSC_QUERY_MAX_PAGES` | `4` | `1..20` | Max `25k`-row pages per sync call |
| `GSC_SITE_DAILY_CAP` | `20` | `1..200` | Daily GSC query-API request cap per site |
| `GSC_GLOBAL_DAILY_CAP` | `1200` | `1..10000` | Daily GSC query-API request cap globally |
| `SEARXNG_URL` | `http://searxng:8080` | http/https | Existing self-hosted SearXNG base URL |
| `SEARXNG_ENGINES` | `yahoo,bing,brave` | allowlist | Permitted SearXNG engines |
| `SEARXNG_CACHE_TTL_SECONDS` | `14400` | `300..86400` | Tenant-scoped response cache TTL (4h) |
| `SEARXNG_QUERY_DELAY_SEC` | `2.0` | `0.5..30.0` | Delay between uncached SearXNG queries |
| `SEARXNG_SITE_DAILY_CAP` | `50` | `1..500` | Daily uncached SearXNG query cap per site |
| `SEARXNG_GLOBAL_DAILY_CAP` | `500` | `1..5000` | Daily uncached SearXNG query cap globally |
| `SEARXNG_MAX_QUERIES_PER_RUN` | `15` | `1..25` | Max queries per `/visibility/searxng/run` call |
| `VISIBILITY_MAX_TARGETS_PER_SITE` | `100` | `10..500` | Max active `visibility_targets` per site |
| `VISIBILITY_RUN_BUDGET_SEC` | `45` | `10..120` | Hard wall-clock budget per sync/run call |

### 7.3 Retention Pruning (`worker/provenance.py:prune_expired_records`)

Three bounded `ctid` batch ops wrapped in unconditional `SAVEPOINT`s (so pre-migration DBs never abort Phase B #1 or #2 pruning), returning exact `counts` keys:
1. `gsc_positions_deleted`: delete from `gsc_query_positions` where `metric_date < CURRENT_DATE - 180` (`LIMIT %s`).
2. `visibility_snapshots_deleted`: delete from `geo_visibility_snapshots` where `observed_at < NOW() - INTERVAL '90 days'` (`LIMIT %s`) — cascades to `serp_rankings`.
3. `visibility_targets_deleted`: delete from `visibility_targets` where `is_active = FALSE AND updated_at < NOW() - INTERVAL '180 days'` (`LIMIT %s`).

### 7.4 Rollback Plan

1. Revert application code commit and rebuild `seo_worker` (immediately removes all `/visibility/*` endpoints and pruning ops).
2. Existing tables (`search_performance_metrics`, `geo_citation_checks`, `site_brain_items`, `backlink_edges`, etc.) are completely untouched.
3. Optional DB cleanup (only if discarding collected Phase B #3 rows):
   ```sql
   DROP TABLE IF EXISTS serp_rankings, geo_visibility_snapshots, gsc_query_positions, visibility_targets;
   DELETE FROM data_sources WHERE source_key IN ('gsc_query_analytics', 'searxng_visibility', 'openserp');
   DELETE FROM schema_migration_markers WHERE name = '021_visibility_rank';
   ```
   (Remove the `24_mig_021_visibility_rank.sql:ro` compose mount if rolling back permanently.)

---

## 8. Exact Files to Touch (Upon Approval) & Verification Plan

### 8.1 Files to Create
- `db/migrations/021_visibility_rank.sql`
- `worker/visibility/__init__.py` (config helpers, `normalize_query`, `compute_query_hash`, `compute_page_hash`, `classify_position_bucket`)
- `worker/visibility/gsc_queries.py`
- `worker/visibility/targets.py`
- `worker/visibility/searxng_runner.py`
- `worker/visibility/reporting.py`
- `tests/test_phase_b3_visibility.py` (with `sys.path.insert(0, str(ROOT))` so it runs standalone inside `seo_worker` without `PYTHONPATH`)

### 8.2 Files to Modify
- `infra/docker-compose.yml` (add `24_mig_021_visibility_rank.sql:ro` and optional `SEARXNG_URL` passthrough)
- `worker/provenance.py` (3 `SOURCE_RELIABILITY_DEFAULTS` entries, fail-closed `reserve_quota_slot` for `gsc_query_analytics`/`searxng_visibility`, 3 `SAVEPOINT`-wrapped Phase B #3 pruning ops)
- `worker/app.py` (7 `require_token` `/visibility/*` routes + Pydantic models)
- *(Optional, pending Open Question #3)* `worker/bot/repo.py`, `worker/bot/commands.py`, `worker/bot/composer.py` (read-only summary lines only)

### 8.3 Verification & Test Matrix (`tests/test_phase_b3_visibility.py`)

All tests use **synthetic fixtures only**, **zero live network calls**, **zero Telegram sends**, and **clean up/rollback all synthetic DB rows**:
1. **Migration `021` idempotency & privilege test:** apply twice cleanly; verify `data_sources` rows (`gsc_query_analytics`, `searxng_visibility`, `openserp` with `is_active=FALSE`); verify `seo_worker` RW, `seo_app` SELECT-only, `PUBLIC` revoked on all 4 tables; verify cross-column `CHECK (status vs reliability_label)` rejects `'ok'` + `'unverified'`.
2. **GSC connector fixture tests:** mocked `google_token` + `resolve_gsc_property` + Search Analytics pagination; global fallback host-mismatch denied; `401` (`oauth_expired`), `403` (`permission_denied`), `429` (`rate_limited` + backoff), `5xx` (`error`), unset creds (`skipped`), truncation (`gsc_query_row_cap_reached`), URL token sanitization (`sanitize_target_key`), Arabic query normalization, zero OAuth token leakage in errors/logs/DB.
3. **Target seeding tests:** priority/dedupe across `gsc`, `content_calendar`, `site_brain`, `manual`; `100`-target cap enforcement; branded vs non-branded detection from synthetic domain stem + `market_json.aliases` (zero hardcoded clients).
4. **SearXNG runner fixture tests:** cache hit (`status='cached'`, zero quota used, tenant-isolated `cache_key`); `unresponsive_engines` CAPTCHA (`status='captcha'`, `reliability_label='unverified'`, aborts run); HTTP `429` (`rate_limited`, backoff, aborts run); partial engine failure (`status='partial'`, `reliability_label='proxy'`); empty clean result (`status='ok'`, `site_found=False`); daily cap `429` and backoff/DB error `503`; non-allowlisted engine `422`; `follow_redirects=False` enforced.
5. **Reporting & math tests:** impression-weighted average position, weighted CTR, `position_delta` sign convention, `dimension_grain` non-mixing (`full` vs `compact`), `visibility_rate_pct` excluding `unverified` snapshots from denominator, strict `authoritative` vs `proxy` separation.
6. **Multi-tenant RBAC, route allowlist & pruning tests:** FastAPI `TestClient` checks `401`/`404`/`422`/tenant isolation across all 7 routes; all `/visibility/*` paths absent from `ALLOWED_WORKER_PATHS`; `prune_expired_records()` `SAVEPOINT` safety; compose guard counts unchanged (`1 / 1 / 5 / 1 / 1 / 1 / 1 / 0`).
7. **Regression gates:** standalone `python tests/test_phase_b3_visibility.py` (no `PYTHONPATH`), all existing + new stdlib suites (`0` failures), all active Node workflow harnesses passing, secret scan (`0`), client-leak scan (`0`), DB cleanliness (`0`), `seo_worker` liveness `GET /health` + `seo_n8n` `/healthz`.

---

## 9. Risks & Mitigations

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| SearXNG upstream engines (`yahoo`/`bing`/`brave`) throttle or CAPTCHA | Medium | Medium | `2.0s` delay, `4h` tenant-scoped cache, `15`-query run cap, `50`/site/day cap, immediate abort + exponential backoff on `captcha`/`rate_limited`, `unverified` label (never faked rank). |
| GSC row explosion for large sites (`date+query+page+country+device`) | Medium | Medium | Default `days=7`, `GSC_QUERY_MAX_PAGES=4` (`100k` cap) with explicit `gsc_query_row_cap_reached` gap, optional `compact` grain, `180d` retention pruning. |
| Users mistake SearXNG proxy rank for true Google rank | Medium | High | Separate tables (`gsc_query_positions` vs `serp_rankings`), separate JSON keys (`gsc` vs `searxng_proxy`), mandatory `reliability_label` CHECK constraint, explicit `"NOT true Google rank"` caveats in API and Telegram outputs. |
| OAuth token / sensitive URL param leakage | Low | High | Reuse `search_connectors.google_token`, sanitize `page_url` and `result_url` via `sanitize_target_key`, sanitize exceptions via `sanitize_error_detail`, never log tokens/headers. |
| Cross-tenant cache or query leakage | Low | High | `site_id` included in SearXNG `cache_key`, `tenant_id` + `site_id` required on every table and `WHERE` clause, `seo_app` SELECT-only. |
| `reserve_quota_slot` failing open on DB outage | Low | Medium | Explicit fail-closed handling for `gsc_query_analytics` and `searxng_visibility` (HTTP `503`). |

---

## 10. Open Questions Requiring User Approval

1. **Migration `021_visibility_rank.sql` & `infra/docker-compose.yml` mount:** Approve creating `db/migrations/021_visibility_rank.sql` and adding `24_mig_021_visibility_rank.sql:ro` under `postgres.volumes` (plus optional `SEARXNG_URL` passthrough under `worker.environment`)? No edits to `infra/.env`.
2. **OpenSERP deferral:** Confirm keeping `openserp` strictly as an inactive catalog stub (`is_active = FALSE`) in Phase B #3 — no new container?
3. **Telegram surfacing:** Keep Phase B #3 **API + Telegram `/health` read-only** (read-only `GSC [authoritative]` + `SearXNG [proxy]` lines in `worker/bot/commands.py:_cmd_health` and `site_fact_summary`, matching Phase B #2; never unauthenticated `GET /health`), OR add a new read-only `/visibility` slash command?
4. **Defaults — quotas, retention, scheduling:** Approve the proposed defaults (`GSC_LAG_DAYS=2`, `GSC_QUERY_MAX_PAGES=4`, `GSC_SITE_DAILY_CAP=20`, `GSC_GLOBAL_DAILY_CAP=1200`, `SEARXNG_CACHE_TTL_SECONDS=14400`, `SEARXNG_QUERY_DELAY_SEC=2.0`, `SEARXNG_SITE_DAILY_CAP=50`, `SEARXNG_GLOBAL_DAILY_CAP=500`, `SEARXNG_MAX_QUERIES_PER_RUN=15`, `VISIBILITY_MAX_TARGETS_PER_SITE=100`, `VISIBILITY_RUN_BUDGET_SEC=45`; retention `180d` GSC / `90d` SearXNG snapshots / `180d` inactive targets; API/CLI-triggered only with no n8n workflow yet)?

### 10.1 Approved Decisions (Recorded Prior to Implementation)

1. **Migration / Compose:** APPROVED — create `db/migrations/021_visibility_rank.sql`; add `24_mig_021_visibility_rank.sql:ro` under `postgres.volumes`; add `SEARXNG_URL: ${SEARXNG_URL:-http://searxng:8080}` under `worker.environment`. Preserve all guards; do not edit `infra/.env`.
2. **OpenSERP:** APPROVED — keep only an inactive `data_sources` stub (`is_active = FALSE`); no new container/service.
3. **Telegram:** APPROVED — API + read-only Telegram `/health` (`worker/bot/commands.py:_cmd_health`) and `site_fact_summary` lines (`GSC [authoritative]`, `SearXNG [proxy]`); no `/visibility` slash command; never expose on unauthenticated `GET /health`.
4. **Defaults:** APPROVED — `GSC_LAG_DAYS=2`, `GSC_QUERY_MAX_PAGES=4`, `GSC_SITE_DAILY_CAP=20`, `GSC_GLOBAL_DAILY_CAP=1200`, `SEARXNG_CACHE_TTL_SECONDS=14400`, `SEARXNG_QUERY_DELAY_SEC=2.0`, `SEARXNG_SITE_DAILY_CAP=50`, `SEARXNG_GLOBAL_DAILY_CAP=500`, `SEARXNG_MAX_QUERIES_PER_RUN=15`, `VISIBILITY_MAX_TARGETS_PER_SITE=100`, `VISIBILITY_RUN_BUDGET_SEC=45`. Retention: `180d` GSC, `90d` SearXNG snapshots, `180d` inactive targets. API/CLI-triggered only; no n8n workflow in this batch.
5. **Implementation note (`compute_cache_key`):** pass `f"/q/{query_hash}"` as `target_url` (not `f"query:{query_hash}"`) so `worker/urls.py:canonical_url` treats it as a relative path rather than attempting to parse the hex digest as a URL port.
