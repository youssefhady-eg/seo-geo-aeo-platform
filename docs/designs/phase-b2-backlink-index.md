# Phase B #2 — Focused First-Party Backlink Index MVP Specification

- **Status:** Approved — Implementing Phase B #2 (Cycle 2 patches verified in-place)
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Clean `main` at `HEAD` `44ac30f` (`feat(data,phase-b1): add provenance and quota layer`)
- **Prior Specs:**
  - [batch-11.1-hardening.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/batch-11.1-hardening.md)
  - [phase-b1-data-provenance-quota.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b1-data-provenance-quota.md)
- **Scope:** Design specification for a **focused, multi-tenant first-party backlink index MVP** covering active client domains and their vertical/competitor ecosystems: additive migration `020_backlink_index.sql`, Common Crawl offline backfill via DuckDB/Parquet + stdlib-readable `.jsonl.gz`, polite SSRF-safe Python focused crawler backed by Postgres `SKIP LOCKED`, live link verification lifecycle, `Boost&Rank Authority` scoring, minimal read-only + batch-trigger APIs, and read-only provenance surfacing.
- **Referenced Hard Guardrails (inline):**
  - **Guardrail #4:** Zero hardcoded real client domains, aliases, brand names, or prices in `worker/` or `tests/`. Use synthetic fixtures.
  - **Guardrail #5:** Do NOT mutate existing live client rows in Postgres. Never delete real `tg:*` dedupe rows.
  - **Guardrail #7:** Do NOT edit `infra/docker-compose.yml`, `infra/.env`, `cloudflared`, or `db/migrations/*` unless the spec explicitly proposes it and the user approves that exact change.
  - **Guardrail #11:** No heavyweight self-hosted platforms (no StormCrawler/JVM/OpenSearch, GrowthBook, PostHog, OpenReplay, Perplexica/Ollama, Lighthouse farms, Novexity, CAPTCHA-solving services, or free proxy pools).
  - **Guardrail #12:** No CAPTCHA bypassing. Detect challenge pages, mark `blocked`/`unverified`, back off, and fall back.

---

## 1. Executive Summary, Scope & Explicit Non-Goals

Boost&Rank needs honest, first-party visibility into **who links to each client site and its active vertical competitors**, whether those links are live, broken, `nofollow`/`sponsored`/`ugc`, or redirected, and how authority concentrates across the observed subgraph — **without** paying for third-party backlink APIs (Ahrefs/Moz/Semrush/Majestic) or deploying a heavyweight global crawler stack.

Phase B #2 delivers a **focused MVP**:
1. **Additive schema (`020_backlink_index.sql`):** `link_sources`, `backlink_edges`, `link_verifications`, `domain_metrics`, and `crawl_frontier`, integrated with Phase B #1's `data_sources`, `source_fetches`, `source_quotas`, and `data_gaps`.
2. **Common Crawl offline backfill:** periodic, offline DuckDB/Parquet extraction over Common Crawl's Host-Level Web Graph and CDX/WAT records filtered strictly to active client/competitor domains and their induced vertical neighborhood, exporting compact **`host_edges_<site_id>.jsonl.gz`** (stdlib-readable by `seo_worker`) alongside Parquet archives.
3. **Focused polite crawler:** lightweight native-Python crawler reusing `worker/safe_http.py:SafeSession` (IP-pinned SSRF guard), `BeautifulSoup`, `trafilatura`, and existing `seo_crawl4ai` (conditional JS fallback only), scheduled through a Postgres `FOR UPDATE SKIP LOCKED` queue with strict per-host lease exclusivity.
4. **Live link verification:** bounded periodic re-checks tracking `active` → `verified_active` / `lost` / `broken_target` / `blocked` without falsely flagging WAF/CAPTCHA blocks as lost links.
5. **First-party authority score:** pure-Python damped PageRank + seeded TrustRank blend labeled strictly **`Boost&Rank Authority (first-party vertical graph)`** — never Ahrefs DR, Moz DA, or Majestic TF.
6. **Minimal APIs & read-only surfacing:** token-authenticated internal endpoints (excluded from Telegram-triggerable paths) plus read-only summary surfacing in `worker/bot/repo.py`, `worker/bot/commands.py:_cmd_health`, and `worker/bot/composer.py`.

### 1.1 Explicit Non-Goals (Out of Scope for Phase B #2)

- **No global web index / Ahrefs clone:** we only track active client verticals, discovered referring domains, and their induced neighborhood.
- **No paid data APIs:** no Ahrefs, Semrush, Moz, Majestic, DataForSEO, or commercial backlink feeds.
- **No link-buying, outreach, or automated disavow file submission.**
- **No CAPTCHA bypass, stealth anti-bot evasion, or free proxy pools.**
- **No StormCrawler / Apache Storm / JVM / OpenSearch / Redis / Scrapy-Playwright duplicate browser stack.**
- **No Telegram bot slash command** in MVP (read-only context enrichment only; see Open Question #5).
- **No mutation of `worker/correlate.py` `WEIGHTS`** (`crawl_aeo`, `speed_cwv`, `schema`, `geo_discovery` remain untouched until coverage matures).
- **No Phase B #3–#7 features** (no full GSC rank worker, no RUM/Clarity/`axe-core`, no GEO probe redesign).

---

## 2. Current State Audit (at `HEAD` `44ac30f`) & Phase B #1 Reuse

| Existing Asset | Current Capabilities | How Phase B #2 Reuses It / Small Required Edits |
|---|---|---|
| `db/migrations/019_data_provenance_quota.sql` | `data_sources` (seeds `'first_party_backlinks'` stub), `source_fetches`, `source_quotas` (`scope_type` CHECK: `'global'\|'tenant'\|'site'` — **no `'host'` scope**), `data_gaps`. Grants: `seo_worker` RW, `seo_app` SELECT-only, `PUBLIC` revoked. | Reuses the 4 provenance tables, role model, and `source_key` FK. Migration `020` updates `'first_party_backlinks'` and seeds `'common_crawl_backlinks'` and `'focused_backlink_crawler'`. Per-host daily crawl caps are queried from `crawl_frontier` (not `source_quotas`). |
| `worker/provenance.py` | `SOURCE_RELIABILITY_DEFAULTS` (currently missing the 2 new keys), `record_fetch`, `reserve_quota_slot`, `record_quota_outcome`, `upsert_data_gap`, `resolve_data_gap`, `sanitize_target_key(value, max_len=512)`, `sanitize_error_detail`, `prune_expired_records`. | Add `'common_crawl_backlinks': 'proxy'` and `'focused_backlink_crawler': 'proxy'` to `SOURCE_RELIABILITY_DEFAULTS`. Always call `sanitize_target_key(url, max_len=1024)` for URLs. Extend `prune_expired_records()` for Phase B #2 retention & stale-lease recovery. |
| `worker/safe_http.py` | `SafeSession` pins vetted global IPs via `adapters.shared.extractor_client._resolve_public`, blocks RFC1918/loopback/link-local/metadata/IPv6 ULA, validates redirects, caps decompressed body at 5 MB. **Currently defines `.get()` only (no `.head()`).** | Add `SafeSession.head(url, ...)` sharing `_resolve` + IP pinning + redirect validation + `Host`/`sni_hostname` (returning `SafeResponse` with empty `content`). Fallback to `SafeSession.get(..., headers={"Range": "bytes=0-1023"}, max_bytes=4096)` on `405`/`501`. |
| `worker/crawl4ai_client.py` | `render_url_with_status` returns `(dict \| None, meta)` distinguishing `ok`, `captcha`, `blocked`, `rate_limited`, `timeout`, `error`, `unverified`. Defines `_is_challenge_page(headers, html)` (currently private, not in `__all__`). | Export public `is_challenge_page` wrapper in `__all__`. Reuse `render_url_with_status` (`max 10/run`, `max_attempts=1`) for thin source pages. On `captcha`/`blocked`, stop immediately and back off. |
| `worker/urls.py` | `normalize_domain`, `apex_domain`, `canonical_url`, `same_site_host`, `join_url`, `strip_invisible`. | Reused for URL canonicalization and host checks. `worker/backlinks/parser.py` adds `extract_apex_domain` with a bundled multi-label ccTLD table. |
| `worker/requirements.txt` | 10 lean deps (`fastapi`, `uvicorn`, `httpx`, `pydantic`, `psycopg2-binary`, `trafilatura`, `nh3`, `beautifulsoup4`, `cryptography`, `Pillow`). `seo_worker` RAM limit is `512M`; zero Parquet libraries installed. | Zero new heavy deps inside `seo_worker`! Pure-Python PageRank/TrustRank, `urllib.robotparser`, `BeautifulSoup`, `trafilatura`, and stdlib `gzip`+`json` read `host_edges_<site_id>.jsonl.gz` comfortably inside `512M`. DuckDB runs offline/out-of-band. |
| `worker/bot/commands.py:362-371` | `_cmd_health` calls `correlate.compute_site_health(...)`, manually attaches `result["provenance"]`, then calls `composer.format_health_report(result)`. | Attach `result["backlink_summary"]` in `_cmd_health` right beside `result["provenance"]` so `/health` displays the score. |
| `n8n-workflows/10_reconcile_stuck_items.json` | Calls `POST http://worker:8000/reconcile` every 10 minutes (`timeout: 30000`). | Hosts bounded retention pruning and stale `crawl_frontier` lease recovery using dedicated pruning indexes. |
| `tests/test_batch4_cleanup.py:233-243` | Asserts workflows `01`–`10` carry `errorWorkflow: "wX0cKTsouWMEVztS"`. | Optional `n8n-workflows/11_backlink_crawl_verify.json` also includes `errorWorkflow: "wX0cKTsouWMEVztS"` and `<WORKER_AUTH_CREDENTIAL_ID>`. |
| `worker/bot/models.py:18-31` | `ALLOWED_WORKER_PATHS` allowlist of Telegram-triggerable worker routes. | All `/backlinks/*` routes are intentionally **excluded** from `ALLOWED_WORKER_PATHS`. |

### 2.1 Provenance `source_key` Usage Rules
- **`common_crawl_backlinks`** (`proxy`/`first_party`): used for CC webgraph/CDX/WAT `source_fetches` and `backlink_edges.discovery_source`.
- **`focused_backlink_crawler`** (`proxy`/`first_party`): used for live crawl/robots/verification `source_fetches`, `source_quotas` (`global`/`site` backoff), and `backlink_edges.discovery_source`.
- **`first_party_backlinks`** (`proxy`/`first_party`): used as the rollup/summary source key for `data_gaps` raised by verification/authority (`backlinks_verification_blocked`, `backlinks_broken_targets`, `backlinks_insufficient_graph`, `backlinks_low_coverage`) and summary provenance metadata.

---

## 3. Data Model — Additive Migration `db/migrations/020_backlink_index.sql`

> [!IMPORTANT]
> Requires explicit user approval before creating `db/migrations/020_backlink_index.sql` or adding its initdb mount to `infra/docker-compose.yml` (Guardrail #7).

### 3.1 Safety, Idempotency & Multi-Tenancy Rules
- Use `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, and `DO $$ ... END $$;` blocks for grants.
- **Zero `UPDATE` or `ALTER` on existing client tables** (`sites`, `site_brain_items`, `technical_seo_plans`, `search_performance_metrics`, `search_cwv_metrics`, `bot_sessions`, etc.) — satisfies Guardrail #5.
- Every client-facing table carries explicit `tenant_id UUID NOT NULL` and `target_site_id` / `site_id UUID NOT NULL` FKs with `ON DELETE CASCADE`. On `link_sources`, `tenant_id` and `site_id` are nullable only together (`CHECK ((tenant_id IS NULL) = (site_id IS NULL))`) for global CC batch runs.
- Record `'020_backlink_index'` in `schema_migration_markers` with `ON CONFLICT (name) DO NOTHING`.

### 3.2 Exact DDL

```sql
-- Phase B #2: Focused First-Party Backlink Index MVP
-- Idempotent; additive only; zero mutation of existing live client rows.

-- 1. Register / activate backlink provenance sources in Phase B #1 catalog
INSERT INTO data_sources (
    source_key, display_name, reliability_class, cost_class,
    default_ttl_seconds, retention_days, daily_quota_limit, notes, caveat_text
) VALUES
    ('first_party_backlinks', 'First-Party Backlink Index (Boost&Rank)', 'proxy', 'first_party', 86400, 180, NULL,
     'Focused first-party backlink graph combining Common Crawl backfill and polite vertical crawls.',
     'Focused vertical coverage only; NOT global Ahrefs DR, Moz DA, or Majestic TF.'),
    ('common_crawl_backlinks', 'Common Crawl Offline Backfill', 'proxy', 'first_party', 604800, 180, NULL,
     'Offline DuckDB/Parquet extraction from CC Host-Level Web Graph, CDX index, and targeted WAT byte ranges.',
     'Snapshot-bound (CC-MAIN-YYYY-WW); lags live web by weeks to months.'),
    ('focused_backlink_crawler', 'Focused Vertical Backlink Crawler', 'proxy', 'first_party', 86400, 90, NULL,
     'Polite, SSRF-safe, robots-respecting crawler using SafeSession and optional Crawl4AI fallback.',
     'Partial vertical coverage; blocked/CAPTCHA pages are marked unverified, never bypassed.')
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

-- 2. Backlink ingest runs & Common Crawl snapshots
CREATE TABLE IF NOT EXISTS link_sources (
    link_source_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source_type TEXT NOT NULL CHECK (source_type IN (
        'common_crawl_webgraph', 'common_crawl_cdx', 'common_crawl_wat',
        'focused_crawl', 'sitemap_seed', 'gsc_seed', 'searxng_seed', 'niche_directory'
    )),
    snapshot_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'partial', 'failed')),
    urls_processed INT NOT NULL DEFAULT 0 CHECK (urls_processed >= 0),
    edges_discovered INT NOT NULL DEFAULT 0 CHECK (edges_discovered >= 0),
    storage_uri TEXT NULL CHECK (storage_uri IS NULL OR length(storage_uri) <= 512),
    error_detail TEXT NULL CHECK (error_detail IS NULL OR length(error_detail) <= 300),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ NULL,
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    CHECK ((tenant_id IS NULL) = (site_id IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_link_sources_site_type_at
    ON link_sources (site_id, source_type, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_link_sources_snapshot
    ON link_sources (source_type, snapshot_id)
    WHERE snapshot_id <> '';
CREATE INDEX IF NOT EXISTS idx_link_sources_completed_at
    ON link_sources (completed_at)
    WHERE status IN ('completed', 'partial', 'failed') AND completed_at IS NOT NULL;

-- 3. Directed backlink edges targeting an active client site
CREATE TABLE IF NOT EXISTS backlink_edges (
    edge_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    target_site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    edge_key TEXT NOT NULL CHECK (length(edge_key) = 64),
    source_url TEXT NOT NULL CHECK (length(source_url) <= 1024),
    source_host TEXT NOT NULL CHECK (length(source_host) <= 255),
    source_apex_domain TEXT NOT NULL CHECK (length(source_apex_domain) <= 255),
    target_url TEXT NOT NULL CHECK (length(target_url) <= 1024),
    target_host TEXT NOT NULL CHECK (length(target_host) <= 255),
    anchor_text TEXT NOT NULL DEFAULT '' CHECK (length(anchor_text) <= 300),
    rel_nofollow BOOLEAN NOT NULL DEFAULT FALSE,
    rel_sponsored BOOLEAN NOT NULL DEFAULT FALSE,
    rel_ugc BOOLEAN NOT NULL DEFAULT FALSE,
    link_type TEXT NOT NULL DEFAULT 'dofollow' CHECK (link_type IN (
        'dofollow', 'nofollow', 'sponsored', 'ugc', 'redirect'
    )),
    http_status INT NULL,
    target_http_status INT NULL,
    redirect_target_url TEXT NULL CHECK (redirect_target_url IS NULL OR length(redirect_target_url) <= 1024),
    discovery_source TEXT NOT NULL REFERENCES data_sources(source_key),
    discovery_snapshot TEXT NOT NULL DEFAULT '' CHECK (length(discovery_snapshot) <= 64),
    link_source_id UUID NULL REFERENCES link_sources(link_source_id) ON DELETE SET NULL,
    source_language TEXT NULL CHECK (source_language IS NULL OR length(source_language) <= 16),
    source_country TEXT NULL CHECK (source_country IS NULL OR length(source_country) <= 8),
    status TEXT NOT NULL DEFAULT 'unverified' CHECK (status IN (
        'active', 'lost', 'broken_target', 'blocked', 'unverified'
    )),
    consecutive_block_count INT NOT NULL DEFAULT 0 CHECK (consecutive_block_count >= 0),
    is_js_rendered BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_verified_at TIMESTAMPTZ NULL,
    lost_at TIMESTAMPTZ NULL,
    UNIQUE (target_site_id, edge_key)
);

CREATE INDEX IF NOT EXISTS idx_backlink_edges_site_status_seen
    ON backlink_edges (target_site_id, status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_backlink_edges_site_source_apex
    ON backlink_edges (target_site_id, source_apex_domain);
CREATE INDEX IF NOT EXISTS idx_backlink_edges_verify_due
    ON backlink_edges (target_site_id, last_verified_at ASC NULLS FIRST)
    WHERE status IN ('active', 'unverified', 'blocked', 'broken_target');
CREATE INDEX IF NOT EXISTS idx_backlink_edges_tenant_site
    ON backlink_edges (tenant_id, target_site_id);
CREATE INDEX IF NOT EXISTS idx_backlink_edges_lost_at
    ON backlink_edges (lost_at)
    WHERE status = 'lost' AND lost_at IS NOT NULL;

-- 4. Append-only live verification history per backlink edge
CREATE TABLE IF NOT EXISTS link_verifications (
    verification_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    target_site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    edge_id UUID NOT NULL REFERENCES backlink_edges(edge_id) ON DELETE CASCADE,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source_http_status INT NULL,
    target_http_status INT NULL,
    link_present BOOLEAN NULL,
    outcome TEXT NOT NULL CHECK (outcome IN (
        'verified_active', 'lost_removed', 'source_404', 'target_broken',
        'redirected', 'blocked', 'captcha', 'timeout', 'error'
    )),
    rel_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    redirect_chain JSONB NOT NULL DEFAULT '[]'::jsonb,
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    error_code TEXT NULL CHECK (error_code IS NULL OR length(error_code) <= 100),
    error_detail TEXT NULL CHECK (error_detail IS NULL OR length(error_detail) <= 300)
);

CREATE INDEX IF NOT EXISTS idx_link_verifications_edge_at
    ON link_verifications (edge_id, checked_at DESC);
CREATE INDEX IF NOT EXISTS idx_link_verifications_site_at
    ON link_verifications (target_site_id, checked_at DESC);
CREATE INDEX IF NOT EXISTS idx_link_verifications_checked_at
    ON link_verifications (checked_at);

-- 5. Computed Boost&Rank Authority metrics per domain inside a site's vertical graph
CREATE TABLE IF NOT EXISTS domain_metrics (
    metric_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    domain TEXT NOT NULL CHECK (length(domain) <= 255),
    is_target_site BOOLEAN NOT NULL DEFAULT FALSE,
    boostrank_authority NUMERIC(5,2) NULL CHECK (boostrank_authority IS NULL OR (boostrank_authority >= 0 AND boostrank_authority <= 100)),
    authority_status TEXT NOT NULL DEFAULT 'insufficient_graph' CHECK (authority_status IN (
        'computed', 'low_coverage', 'insufficient_graph'
    )),
    raw_pagerank DOUBLE PRECISION NULL,
    raw_trustrank DOUBLE PRECISION NULL,
    referring_domains INT NOT NULL DEFAULT 0 CHECK (referring_domains >= 0),
    dofollow_referring_domains INT NOT NULL DEFAULT 0 CHECK (dofollow_referring_domains >= 0),
    active_backlinks INT NOT NULL DEFAULT 0 CHECK (active_backlinks >= 0),
    lost_backlinks INT NOT NULL DEFAULT 0 CHECK (lost_backlinks >= 0),
    broken_target_links INT NOT NULL DEFAULT 0 CHECK (broken_target_links >= 0),
    graph_nodes INT NOT NULL DEFAULT 0 CHECK (graph_nodes >= 0),
    graph_edges INT NOT NULL DEFAULT 0 CHECK (graph_edges >= 0),
    cc_snapshot_id TEXT NULL CHECK (cc_snapshot_id IS NULL OR length(cc_snapshot_id) <= 64),
    computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (site_id, domain),
    CHECK (
        (authority_status = 'insufficient_graph' AND boostrank_authority IS NULL)
        OR (authority_status <> 'insufficient_graph' AND boostrank_authority IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_domain_metrics_site_authority
    ON domain_metrics (site_id, boostrank_authority DESC NULLS LAST, referring_domains DESC);
CREATE INDEX IF NOT EXISTS idx_domain_metrics_tenant_site
    ON domain_metrics (tenant_id, site_id);

-- 6. Postgres SKIP LOCKED crawl frontier queue (no Redis required for MVP)
CREATE TABLE IF NOT EXISTS crawl_frontier (
    frontier_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    target_site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    url TEXT NOT NULL CHECK (length(url) <= 1024),
    url_hash TEXT NOT NULL CHECK (length(url_hash) = 64),
    host TEXT NOT NULL CHECK (length(host) <= 255),
    seed_source TEXT NOT NULL CHECK (seed_source IN (
        'site_brain', 'gsc', 'searxng', 'sitemap', 'common_crawl', 'niche_directory', 'reverify'
    )),
    depth INT NOT NULL DEFAULT 0 CHECK (depth >= 0 AND depth <= 3),
    priority INT NOT NULL DEFAULT 50 CHECK (priority >= 1 AND priority <= 100),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'leased', 'done', 'failed', 'blocked', 'robots_disallowed', 'skipped'
    )),
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INT NOT NULL DEFAULT 3 CHECK (max_attempts >= 1 AND max_attempts <= 10),
    leased_by TEXT NULL CHECK (leased_by IS NULL OR length(leased_by) <= 100),
    leased_until TIMESTAMPTZ NULL,
    next_fetch_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_http_status INT NULL,
    last_error_code TEXT NULL CHECK (last_error_code IS NULL OR length(last_error_code) <= 100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (target_site_id, url_hash)
);

CREATE INDEX IF NOT EXISTS idx_crawl_frontier_dequeue
    ON crawl_frontier (target_site_id, priority DESC, next_fetch_at ASC, created_at ASC)
    WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_crawl_frontier_host_status
    ON crawl_frontier (host, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_crawl_frontier_stale_lease
    ON crawl_frontier (leased_until)
    WHERE status = 'leased';
CREATE UNIQUE INDEX IF NOT EXISTS idx_crawl_frontier_one_lease_per_host
    ON crawl_frontier (host)
    WHERE status = 'leased';
CREATE INDEX IF NOT EXISTS idx_crawl_frontier_terminal_updated
    ON crawl_frontier (status, updated_at)
    WHERE status IN ('done', 'failed', 'robots_disallowed', 'skipped', 'blocked');

-- 7. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE link_sources, backlink_edges, link_verifications, domain_metrics, crawl_frontier FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE link_sources, backlink_edges, link_verifications, domain_metrics, crawl_frontier TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE link_sources, backlink_edges, link_verifications, domain_metrics, crawl_frontier TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE link_sources, backlink_edges, link_verifications, domain_metrics, crawl_frontier FROM seo_app;
    END IF;
END $$;

-- 8. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('020_backlink_index')
ON CONFLICT (name) DO NOTHING;
```

### 3.3 Retention, Pruning & Stale-Lease Recovery (`worker/provenance.py:prune_expired_records`)
Executed every 10 minutes by WF 10 `POST /reconcile` (`timeout: 30000`). Each Phase B #2 statement runs inside its own `try/except` with an **unconditional `SAVEPOINT`** (both when `conn` is caller-owned and when `conn=None` opens its own connection) and bounded `ctid` subqueries (`batch_limit = 5000`), so one error (e.g., before migration `020` is applied) never puts the transaction into `InFailedSqlTransaction` or rolls back Phase B #1 pruning:
- **Stale leases:** `UPDATE crawl_frontier SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END, last_error_code = CASE WHEN attempts < max_attempts THEN last_error_code ELSE 'lease_expired' END, leased_by = NULL, leased_until = NULL, next_fetch_at = CASE WHEN attempts < max_attempts THEN NOW() ELSE next_fetch_at END, updated_at = NOW() WHERE ctid IN (SELECT ctid FROM crawl_frontier WHERE status = 'leased' AND leased_until < NOW() LIMIT %s)`.
- **`link_verifications`:** delete where `checked_at < NOW() - INTERVAL '180 days'`.
- **`crawl_frontier`:** delete terminal rows (`status IN ('done','failed','robots_disallowed','skipped') AND updated_at < NOW() - INTERVAL '30 days'`); keep `blocked` rows **90 days** (`status = 'blocked' AND updated_at < NOW() - INTERVAL '90 days'`).
- **`backlink_edges`:** delete where `status = 'lost' AND lost_at < NOW() - INTERVAL '365 days'`.
- **`link_sources`:** delete where `status IN ('completed','partial','failed') AND completed_at < NOW() - INTERVAL '365 days'`.
- **Return dict adds:** `"frontier_leases_recovered"`, `"verifications_deleted"`, `"frontier_deleted"`, `"edges_deleted"`, `"link_sources_deleted"`.

---

## 4. Common Crawl Offline Backfill Pipeline

### 4.1 Datasets Used
1. **Common Crawl Host-Level Web Graph (`cc-webgraph`):**
   - `host-vertices.txt.gz` (TSV: `vertex_id\treversed_host`, e.g., `com.example.www`).
   - `host-edges.txt.gz` (TSV: `src_vertex_id\tdst_vertex_id`).
   - **Role:** **host-level** discovery of referring domains and induced vertical-subgraph topology (no URLs yet).
2. **Common Crawl CDX Index API (`index.commoncrawl.org/CC-MAIN-YYYY-WW-index`) / Columnar Parquet Index:**
   - **Role:** maps discovered referring hosts to specific archived URL captures (`url`, `filename`, `offset`, `length`, `status`, `mime`, `languages`).
3. **Targeted WAT Byte-Range Fetches (HTTP `Range: bytes=offset-(offset+length-1)`):**
   - **Role:** optional URL-level enrichment (~10–40 KB compressed WAT record per page; never full WARC downloads) to extract `<a href>`, anchor text, and `rel` attributes offline.
   - Records every fetch in `source_fetches` with `source_key='common_crawl_backlinks'`, `reliability_label='proxy'` (or `'unverified'` on failure/429).

### 4.2 Induced-Subgraph DuckDB Pipeline & Stdlib-Readable Artifact
Modules: `worker/backlinks/cc_backfill.py` + `scripts/backlink_cc_backfill.py`.
Base directory env var: `BACKLINK_DATA_DIR` (default `data/backlinks`, gitignored).

**Artifact schemas (per `<snapshot_id>/<site_id>`):**
- `host_edges_<site_id>.parquet` (archive/analytics): columns `src_apex VARCHAR, dst_apex VARCHAR, snapshot_id VARCHAR`.
- **`host_edges_<site_id>.jsonl.gz`** (consumed directly by `worker/backlinks/authority.py` inside `seo_worker` with stdlib `gzip`+`json` — **zero `duckdb`/`pyarrow` dependency in `seo_worker`!**): one JSON object per line `{"src_apex":"...","dst_apex":"...","snapshot_id":"CC-MAIN-YYYY-WW"}`.
- `wat_candidates_<site_id>.parquet`: columns `source_url VARCHAR, source_host VARCHAR, target_host VARCHAR, snapshot_id VARCHAR`.

**Exact DuckDB SQL steps (`SET memory_limit='512MB'; SET threads=2; SET temp_directory='<data_dir>/tmp';`):**
1. Load `vertices` (`read_csv_auto(vertices_path, delim='\t', header=false, columns={'id':'BIGINT','rev_host':'VARCHAR'})`), decode `apex_host` by reversing dot-separated labels (`array_to_string(list_reverse(string_split(rev_host, '.')), '.')`), lowercasing, and stripping leading `www.`.
2. Build `target_hosts` from `--domain` plus optional `--competitors` (comma-separated domains passed via CLI; defaults to `sites.market_json->'competitors'` if absent).
3. Find direct referring hosts: `SELECT DISTINCT v_src.apex_host FROM edges e JOIN decoded v_src ON v_src.id = e.src JOIN decoded v_dst ON v_dst.id = e.dst WHERE v_dst.apex_host IN (SELECT host FROM target_hosts) AND v_src.apex_host <> v_dst.apex_host LIMIT <CC_MAX_REFERRING_HOSTS_PER_SITE>` (default `5000`).
4. Build **induced subgraph** (`node_set = target_hosts ∪ ref_hosts`): `SELECT DISTINCT s.apex_host AS src_apex, d.apex_host AS dst_apex, '<snapshot_id>' AS snapshot_id, (d.apex_host IN (SELECT host FROM target_hosts)) AS is_direct FROM edges e JOIN decoded s ON s.id = e.src JOIN decoded d ON d.id = e.dst WHERE s.apex_host IN (SELECT host FROM node_set) AND d.apex_host IN (SELECT host FROM node_set) AND s.apex_host <> d.apex_host ORDER BY is_direct DESC, src_apex, dst_apex LIMIT <CC_MAX_SUBGRAPH_EDGES>` (default `100000`). *(Preserves `ref_host -> ref_host` edges for genuine PageRank/TrustRank differentiation while deterministically prioritizing direct `target_hosts` edges.)*
5. Write `host_edges_<site_id>.parquet` via `COPY (...) TO '...' (FORMAT PARQUET, COMPRESSION ZSTD)` and stream unique rows (collapsing `src_apex`/`dst_apex` through `extract_apex_domain()` in Python so subdomains merge into registrable apex domains) to `host_edges_<site_id>.jsonl.gz`.
6. **Mandatory cleanup:** delete `<data_dir>/tmp` contents in a `finally:` block after each run, and rotate snapshot directories keeping the latest `--keep-snapshots 2`.

**Host-level vs URL-level Postgres load:**
- From **host-level `cc-webgraph`:** enqueue `https://<ref_host>/` into `crawl_frontier` (`seed_source='common_crawl'`, `priority=70`) — **no `backlink_edges.edge_key` is created yet** because only hosts exist.
- From **URL-level WAT fetches** (optional `--with-wat`): normalize both URLs via `sanitize_target_key(..., max_len=1024)`, compute `edge_key = compute_edge_key(target_site_id, norm_source_url, norm_target_url)`, and upsert into `backlink_edges` (`discovery_source='common_crawl_backlinks'`, `discovery_snapshot=<snapshot_id>`, `status='unverified'`).

### 4.3 CLI Interface (`scripts/backlink_cc_backfill.py`)
```bash
uv run --with duckdb python scripts/backlink_cc_backfill.py \
  --snapshot CC-MAIN-2026-10 \
  --vertices /path/to/host-vertices.txt.gz \
  --edges /path/to/host-edges.txt.gz \
  --site-id <UUID> \
  --domain example.com \
  --competitors comp1.example,comp2.example \
  --data-dir data/backlinks \
  --max-referring-hosts 5000 \
  --max-subgraph-edges 100000 \
  --keep-snapshots 2 \
  [--with-wat] [--load-pg] [--recompute-authority]
```

### 4.4 Realistic Resource & Storage Estimates (5–50 Active Client Sites)

| Layer | Estimate | Notes |
|---|---|---|
| Raw CC Host-Level Web Graph files (temporary offline download) | **~5–15+ GB compressed** | Modern CC quarterly webgraph archives. Keep outside Postgres/git; delete or reuse offline after DuckDB extracts the subgraph. |
| DuckDB spill (`<data_dir>/tmp` at `512MB` RAM limit) | **~5–20 GB peak temp disk** | Automatically cleared in `finally:` on completion or error. |
| Filtered artifacts (`data/backlinks/`, 2 snapshots) | **50–300 MB** (`.parquet` + `.jsonl.gz`) | Gitignored; mounted `:ro` into `seo_worker` (`/data/backlinks`). |
| Postgres (`backlink_edges`, `domain_metrics`, `crawl_frontier`, `link_verifications`) | **10–50 MB** | Well within `seo_postgres` `2G` limit. |
| Runtime | **10–45 min** offline batch | Monthly/quarterly cadence; **zero always-on global crawler**. |

---

## 5. Focused Polite Crawler

### 5.1 Engine Choice: Native Python (`SafeSession` + `BeautifulSoup` + `trafilatura` + `seo_crawl4ai`)

| Option | Decision | Justification |
|---|---|---|
| **Native Python on `worker/safe_http.py`** | **SELECTED** | Reuses IP-pinned SSRF protection (`_resolve_public`), 5 MB decompressed cap, `BeautifulSoup`, `trafilatura`, `worker/crawl4ai_client.py`, and `worker/provenance.py`. Zero new container, zero new dependency, fits cleanly in `seo_worker` `512M`. |
| **StormCrawler** | Rejected | Requires Java/JVM, Apache Storm/Nimbus/Zookeeper, and OpenSearch/Elasticsearch — multi-GB stack that violates Guardrail #11. |
| **Scrapy + Playwright** | Rejected | Twisted reactor conflicts with FastAPI/uvicorn threads, duplicates Chromium already running in `seo_crawl4ai`, and bypasses our IP-pinned `SafeSession` SSRF guard. |

### 5.2 Seed Sources & Priority Hierarchy

| `seed_source` | Priority | Cap per Site / Run | Origin |
|---|---|---|---|
| `reverify` | 80 | 50 | Active/unverified edges due for live re-verification |
| `common_crawl` | 70 | 200 | Referring host homepages/candidate pages from offline CC backfill |
| `niche_directory` | 65 | 50 | Curated vertical directories / partner listings (`extra_urls`) |
| `searxng` | 60 | 40 | Competitor/citation URLs from existing `seo_searxng` (never Google rank) |
| `gsc` | 55 | 50 | Top target URLs from `search_performance_metrics` (`source='gsc'`) |
| `sitemap` | 50 | 50 | XML sitemap URLs discovered from target/competitor hosts |
| `site_brain` | 40 | 50 | Existing `site_brain_items` URLs (to discover partner/outbound vertical hubs) |

### 5.3 Queue Design (`crawl_frontier` with Postgres `SKIP LOCKED`)
No Redis is introduced for MVP. Single-host lease exclusivity is enforced **both** inside the dequeue CTE **and** at the database level via `idx_crawl_frontier_one_lease_per_host` (`UNIQUE (host) WHERE status = 'leased'`):

```sql
WITH ranked AS (
    SELECT f.frontier_id, f.host,
           ROW_NUMBER() OVER (
               PARTITION BY f.host
               ORDER BY f.priority DESC, f.next_fetch_at ASC, f.created_at ASC
           ) AS rn
      FROM crawl_frontier f
     WHERE f.target_site_id = %s::uuid
       AND f.status = 'queued'
       AND f.next_fetch_at <= NOW()
       AND NOT EXISTS (
           SELECT 1 FROM crawl_frontier active
            WHERE active.host = f.host
              AND active.status = 'leased'
       )
),
picked AS (
    SELECT f.frontier_id
      FROM crawl_frontier f
      JOIN ranked r ON r.frontier_id = f.frontier_id AND r.rn = 1
     ORDER BY f.priority DESC, f.next_fetch_at ASC, f.created_at ASC
     LIMIT %s
       FOR UPDATE OF f SKIP LOCKED
)
UPDATE crawl_frontier f
   SET status = 'leased',
       leased_by = %s,
       leased_until = NOW() + make_interval(secs => %s),
       attempts = f.attempts + 1,
       updated_at = NOW()
  FROM picked
 WHERE f.frontier_id = picked.frontier_id
RETURNING f.*;
```

If two concurrent workers race on the same `host`, `idx_crawl_frontier_one_lease_per_host` raises `UniqueViolation`; `lease_batch` catches it, rolls back to a `SAVEPOINT`, and retries with `limit=1` per iteration (up to `limit` rows).

**`mark_result` outcome transitions:**
- `done` / `robots_disallowed` / `skipped` / `blocked`: set `status`, clear `leased_by`/`leased_until`, update `last_http_status`, `last_error_code`, `updated_at = NOW()`.
- Transient `failed`: if `attempts < max_attempts`, requeue (`status = 'queued'`, `next_fetch_at = NOW() + make_interval(secs => LEAST(86400, 300 * (2 ^ (attempts - 1))))`); else set terminal `status = 'failed'`.

### 5.4 Politeness, `robots.txt`, SSRF, Rate Limits & Wall-Clock Budget
- **User-Agent:** `BoostRankBacklinkBot/1.0 (+https://boostrank.net/bot)`.
- **`robots.txt` policy:** **NEVER call `RobotFileParser.read()`** (bypasses SSRF IP pinning!). Always fetch `https://<host>/robots.txt` via `SafeSession.get(...)` and pass `resp.text.splitlines()` to `rp.parse(...)`. Store parsed rules in a process-level LRU cache capped at **`1000` hosts** with **24h TTL**.
  - Explicit `Disallow` → `status='robots_disallowed'`.
  - `Crawl-delay` honored (clamped to `[2.0, 30.0]` seconds).
  - `404` robots.txt → allowed with default delay; `401`/`403`/`429`/`451`/challenge → mark `blocked` and back off.
- **Per-host daily cap SQL (does NOT use `source_quotas`):**
  ```sql
  SELECT COUNT(*) AS cnt
    FROM crawl_frontier
   WHERE host = %s
     AND status IN ('leased', 'done', 'failed', 'blocked')
     AND updated_at >= date_trunc('day', NOW(), 'UTC');
  ```
  If `cnt >= BACKLINK_HOST_DAILY_CAP`, defer the row (`status='queued'`, `next_fetch_at = date_trunc('day', NOW(), 'UTC') + INTERVAL '1 day'`).
- **Env-configurable defaults:**
  - `BACKLINK_DATA_DIR = "data/backlinks"`
  - `BACKLINK_HOST_DELAY_SEC = 2.0`
  - `BACKLINK_HOST_DAILY_CAP = 20`
  - `BACKLINK_SITE_RUN_CAP = 100`
  - `BACKLINK_MAX_DEPTH = 2` (hard DB `CHECK <= 3`)
  - `BACKLINK_JS_RENDER_CAP = 10`
  - `BACKLINK_VERIFY_BATCH_LIMIT = 50`
  - `BACKLINK_RUN_BUDGET_SEC = 45` (capped at `120`; crawler/verifier stop leasing new work once elapsed >= budget and return partial summary cleanly)
  - `CC_MAX_REFERRING_HOSTS_PER_SITE = 5000`
  - `CC_MAX_SUBGRAPH_EDGES = 100000`
- **SSRF & Challenge/CAPTCHA (Guardrail #12):** every fetch uses `SafeSession` (IP-pinned public IPs only, 5 MB decompressed cap, `max_redirects=3`). Reuse exported `crawl4ai_client.is_challenge_page(headers, html)`. On challenge/CAPTCHA, mark `crawl_frontier.status='blocked'`, record `source_fetches(status='captcha', reliability_label='unverified')`, and call `provenance.record_quota_outcome('focused_backlink_crawler', status='captcha', tenant_id=..., site_id=...)`.

### 5.5 Conditional JS-Rendered Fallback
- Default fetch uses raw HTTP (`SafeSession`).
- Trigger `crawl4ai_client.render_url_with_status(url, timeout=15.0, max_attempts=1, allowed_host=source_host)` **only** when extracted visible text `< 150` chars (or `js_shell_suspected`) **and** `js_renders_used < BACKLINK_JS_RENDER_CAP` **and** remaining wall-clock budget `>= 15.0s`.
- Rendered edges are tagged `is_js_rendered = TRUE` and `discovery_source = 'focused_backlink_crawler'`.

### 5.6 Link, Anchor, `rel` & Domain Extraction (`worker/backlinks/parser.py`)
- **`extract_apex_domain(host_or_url: str) -> str`:** pure-Python helper with bundled multi-label public suffixes (`co.uk`, `org.uk`, `ac.uk`, `gov.uk`, `com.eg`, `net.eg`, `org.eg`, `edu.eg`, `gov.eg`, `com.sa`, `net.sa`, `org.sa`, `edu.sa`, `gov.sa`, `com.ae`, `net.ae`, `org.ae`, `ac.ae`, `gov.ae`, `co.ae`, `com.au`, `net.au`, `org.au`, `co.jp`, `ne.jp`, `or.jp`, `com.br`, `net.br`, `com.tr`, `co.in`, `net.in`, `org.in`, `co.nz`, `co.za`, `com.mx`, `com.ar`, `com.sg`, `com.hk`, `com.my`, `com.pk`, `com.ng`, `co.ke`). Zero network calls.
- **URL normalization & tracking stripping:** reuse `worker/urls.py:canonical_url`, lowercase host/path, strip `#fragment` and tracking query params (`utm_*`, `fbclid`, `gclid`, `msclkid`, `mc_cid`, `mc_eid`, `ref`), call **`provenance.sanitize_target_key(url, max_len=1024)`** (explicit `max_len=1024` so URLs of length 513–1024 are never truncated in `backlink_edges`/`crawl_frontier`; note `source_fetches.target_key` remains intentionally capped at 512 chars by migration `019`).
- **Deterministic deduplication keys:**
  - `url_hash = sha256(norm_url.encode("utf-8")).hexdigest()` (`crawl_frontier.url_hash`)
  - `edge_key = sha256(f"{target_site_id}|{norm_source_url}|{norm_target_url}".encode("utf-8")).hexdigest()` (`backlink_edges.edge_key`)
- **Extracted fields per external `<a href>` matching target apex domain:**
  - `anchor_text`: whitespace-collapsed visible text, `<img alt>` fallback, capped at **300 chars**.
  - `rel` flags: split lowercased `rel` tokens → `rel_nofollow`, `rel_sponsored`, `rel_ugc`.
  - `link_type` precedence: `redirect` → `sponsored` → `ugc` → `nofollow` → `dofollow`.
  - `source_language`: `<html lang>` primary subtag (`<= 16` chars), fallback `Content-Language` header.
  - `source_country`: derived only from explicit region subtag (e.g., `ar-EG` → `EG`) or ccTLD (`.eg`, `.sa`, `.ae`, `.uk`, etc.) — else `NULL`.
- **Internal links excluded** (`source_apex_domain != target_apex_domain`).

### 5.7 Core Module Signatures (all DB functions accept `conn: Any = None`, `psycopg2`)
- `worker/backlinks/parser.py`:
  - `extract_apex_domain(host_or_url: str) -> str`
  - `normalize_backlink_url(url: str) -> str`
  - `compute_edge_key(target_site_id: str, source_url: str, target_url: str) -> str`
  - `parse_links(html: str, source_url: str, target_apex: str, *, content_language: str | None = None) -> list[dict[str, Any]]`
- `worker/backlinks/frontier.py`:
  - `seed_frontier(tenant_id: str, target_site_id: str, urls_by_source: dict[str, list[str]], *, conn: Any = None) -> dict[str, Any]`
  - `count_host_daily_fetches(host: str, *, conn: Any = None) -> int`
  - `lease_batch(target_site_id: str, limit: int = 10, *, worker_id: str = "worker", lease_sec: int = 300, conn: Any = None) -> list[dict[str, Any]]`
  - `mark_result(frontier_id: str, status: str, *, http_status: int | None = None, error_code: str | None = None, retry_after_sec: int | None = None, conn: Any = None) -> None`
  - `recover_stale_leases(*, batch_limit: int = 5000, conn: Any = None) -> int`
- `worker/backlinks/crawler.py`:
  - `run_crawl(site: dict[str, Any], *, max_pages: int = 25, budget_sec: float = 45.0, session: Any = None, render_fn: Any = None, conn: Any = None) -> dict[str, Any]`
- `worker/backlinks/verifier.py`:
  - `run_verification(site: dict[str, Any], *, limit: int = 50, budget_sec: float = 45.0, session: Any = None, conn: Any = None) -> dict[str, Any]`
- `worker/backlinks/authority.py`:
  - `compute_domain_authority(edges: list[tuple[str, str, float]], *, target_domain: str, trust_seeds: set[str] | None = None, max_iter: int = 50, tol: float = 1e-6) -> dict[str, Any]`
  - `recompute_site_authority(site: dict[str, Any], *, edges_path: str | None = None, conn: Any = None) -> dict[str, Any]`

---

## 6. Live Link Validation & New/Lost Lifecycle (`worker/backlinks/verifier.py`)

Bounded verification pass (`limit` default `50`, max `100`; wall-clock cap `BACKLINK_RUN_BUDGET_SEC`):
- Selects edges for `target_site_id` where `status IN ('active', 'unverified', 'blocked', 'broken_target')` AND `(last_verified_at IS NULL OR last_verified_at < NOW() - INTERVAL '14 days')`, ordered by `last_verified_at ASC NULLS FIRST`.
- Fetches source page via `SafeSession.get(...)` (honoring `robots.txt`, host delay, `source_quotas` backoff).
- Deduplicates target-URL checks in-memory per run via **`SafeSession.head(...)`**, falling back to `SafeSession.get(..., headers={"Range": "bytes=0-1023"}, max_bytes=4096)` on HTTP `405`/`501`.
- Inserts an append-only row in `link_verifications`, records `source_fetches` via `provenance.record_fetch(...)`, and always updates `backlink_edges.last_verified_at = NOW()`.

### 6.1 Exact Edge State Transition Table

| Verification Outcome | `link_verifications.outcome` | `consecutive_block_count` | New `backlink_edges.status` | Field Updates | `data_gaps` (`source_key='first_party_backlinks'`) |
|---|---|---|---|---|---|
| Source `200`, link present, target `2xx` | `'verified_active'` | Reset to `0` | `'active'` | Refresh `anchor_text`, `rel_*`, `link_type`, `http_status`, `target_http_status`, `lost_at=NULL` | Resolve `backlinks_verification_blocked` if 0 blocked edges remain |
| Source `200`, link present, target `3xx` → final `2xx` | `'redirected'` | Reset to `0` | `'active'` | Set `link_type='redirect'`, `redirect_target_url`, refresh `anchor_text`/`rel_*`, `lost_at=NULL` | Same as above |
| Source `200`, link present, target `404`/`410`/`5xx` | `'target_broken'` | Reset to `0` | `'broken_target'` | Set `target_http_status`, `lost_at=NULL` | Upsert `backlinks_broken_targets` (`warning`) |
| Source `200`, link present, target `401`/`403`/`429`/`451`/`captcha`/`timeout` | `'blocked'` / `'captcha'` / `'timeout'` | Unchanged (target WAF ≠ source block) | Unchanged | Update `target_http_status` | None |
| Source `200`, link **absent** | `'lost_removed'` | Reset to `0` | `'lost'` | Set `lost_at = COALESCE(lost_at, NOW())` | None |
| Source `404` / `410` | `'source_404'` | Reset to `0` | `'lost'` | Set `http_status`, `lost_at = COALESCE(lost_at, NOW())` | None |
| Source `401`/`403`/`429`/`451`/`captcha`/`timeout`/5xx | `'blocked'` / `'captcha'` / `'timeout'` / `'error'` | `+1` | **Unchanged** if `< 3`; `'blocked'` if `>= 3` | Set `http_status` | On `>= 3`, upsert `backlinks_verification_blocked` (`warning`) |
| Previously `'lost'` edge **re-discovered** | `'verified_active'` | Reset to `0` | `'active'` | Preserve `first_seen_at`, update `last_seen_at`, `lost_at=NULL` | None |

> **Design guarantee:** Transient WAF blocks, `451` legal blocks, rate limits, CAPTCHAs, or timeouts **never** falsely mark an active backlink as `lost`.

---

## 7. Authority Scoring — `Boost&Rank Authority` (`worker/backlinks/authority.py`)

Pure-Python, deterministic, domain-level link-graph score over the **observed vertical subgraph**:

1. **Graph construction & edge weights:**
   - **Equity weights:** `dofollow` = **`1.0`**, `redirect` = **`0.5`**, `nofollow` / `sponsored` / `ugc` = **`0.0`**, CC 1-hop host edges (no `rel`) = **`1.0`**.
   - **Sitewide-link cap:** multiple links from the same `(source_apex, target_apex)` pair contribute at most **`1.0`** total equity edge weight. Self-loops `(d, d)` are dropped.
   - Coverage gates (`|V|`, `|E|`) count **equity-bearing edges (`weight > 0`)** and the unique apex domains participating in them.
2. **Damped PageRank (`d = 0.85`, max `50` iterations, `L1 < 1e-6`):**
   - Uniform teleportation `1 / |V|`; dangling-node mass redistributed **uniformly across `V`**.
3. **Seeded TrustRank (`d = 0.85`, max `50` iterations, `L1 < 1e-6`):**
   - Seed set `S`: intersection of `V` with deterministic public institutional/standards/reference domains (`wikipedia.org`, `w3.org`, `ietf.org`, `github.com`, `schema.org`, `mozilla.org`, `apache.org`, `who.int`, `worldbank.org`, `un.org`, `iso.org`, `ieee.org`, `acm.org`, `mit.edu`, `stanford.edu`, `harvard.edu`, `ox.ac.uk`, `gov.uk`, `europa.eu` — zero hardcoded client domains).
   - Restart vector and **dangling-node mass redistributed to `S`** (`1 / |S|` for `v in S`, `0` otherwise).
   - Blend: if `|S| >= 3`, `raw_score = 0.65 * PR + 0.35 * TR`; else `raw_score = PR`.
4. **Fixed-anchor logarithmic normalization:**
   - `ratio = raw_score * |V|`.
   - `boostrank_authority = round(min(100.0, max(0.0, 100.0 * math.log1p(ratio) / math.log1p(1000.0))), 2)`.
   - Reference points: uniform node (`ratio=1.0`) ≈ `10.0`, strong vertical hub (`ratio=20.0`) ≈ `44.1`, dominant authority (`ratio=200.0`) ≈ `76.8`, outlier (`ratio>=1000.0`) = `100.0`.
5. **Coverage gates & `domain_metrics` persistence:**
   - Upserts **target site** (`is_target_site = TRUE`) **and** top observed referring/vertical domains (`is_target_site = FALSE`, capped at **500 domains** per `site_id`).
   - `meta` stores `{"iterations": int, "converged": bool, "trust_seeds_found": int, "blend": "pr_tr"|"pr_only"}`.

| Graph Condition | `boostrank_authority` | `authority_status` | Data Gap (`first_party_backlinks`) |
|---|---|---|---|
| `|V| < 25` OR `|E| < 50` | **`NULL`** | `'insufficient_graph'` | `backlinks_insufficient_graph` (`info`) |
| `25 <= |V| < 200` OR `referring_domains < 5` | Computed (`0..100`) | `'low_coverage'` | `backlinks_low_coverage` (`info`) |
| `|V| >= 200` AND `|E| >= 50` AND `referring_domains >= 5` | Computed (`0..100`) | `'computed'` | Resolve coverage gaps |

6. **Mandatory labeling:** always **`Boost&Rank Authority (first-party vertical graph)`** with **`[proxy]`**. Never claim Ahrefs DR, Moz DA, Majestic TF/CF, or Google PageRank.

---

## 8. APIs, RBAC, Surfacing & Performance

### 8.1 Worker HTTP Endpoints (`worker/app.py`, `require_token` auth)
All routes are **excluded** from `worker/bot/models.py:ALLOWED_WORKER_PATHS` so Telegram cannot trigger crawls or backfills. Like all internal worker routes (`POST /audit/aeo`, etc.), callers authenticate with `WORKER_TOKEN`; tenant isolation is enforced server-side by loading `site = store.load_site(site_id)` (`404` if unknown/inactive) and scoping every SQL query by **both** `tenant_id = site["tenant_id"]` **and** `site_id`/`target_site_id = site_id`.

| Method & Path | Pydantic Request / Query Params | Error Codes | Response Shape |
|---|---|---|---|
| `GET /backlinks/site/{site_id}/summary` | Path `site_id: UUID` | `404` unknown site | `{site_id, domain, label, reliability: "proxy", boostrank_authority, authority_status, referring_domains, dofollow_referring_domains, active_backlinks, lost_backlinks, broken_target_links, graph_nodes, graph_edges, cc_snapshot_id, computed_at, latest_crawl: {...}\|null, open_gaps: [...]}` |
| `GET /backlinks/site/{site_id}/edges` | `status?`, `link_type?`, `source_apex?`, `sort="last_seen_at"\|"first_seen_at"\|"anchor_text"`, `order="desc"\|"asc"`, `limit=50 (1..200)`, `offset=0 (>=0)` | `404`, `422` invalid filter/sort/bounds | `{items: [{edge_id, source_url, source_host, source_apex_domain, target_url, anchor_text, rel_nofollow, rel_sponsored, rel_ugc, link_type, status, http_status, target_http_status, redirect_target_url, discovery_source, discovery_snapshot, source_language, source_country, is_js_rendered, first_seen_at, last_seen_at, last_verified_at, lost_at}], total, limit, offset, label, reliability: "proxy"}` |
| `GET /backlinks/site/{site_id}/domains` | `limit=50 (1..200)`, `offset=0 (>=0)` | `404`, `422` | `{items: [{domain, is_target_site, boostrank_authority, authority_status, referring_domains, dofollow_referring_domains, active_backlinks, lost_backlinks, broken_target_links, computed_at}], total, limit, offset, label, reliability: "proxy"}` |
| `POST /backlinks/seed` | `{site_id: UUID, sources?: list[str] (default: ["site_brain","gsc","searxng","sitemap"]), extra_urls?: list[str] (max 50)}` | `400` SSRF/invalid URL, `404`, `422` invalid source | `{site_id, seeded: int, skipped: int, rejected: int, by_source: dict[str, int]}` |
| `POST /backlinks/crawl/run` | `{site_id: UUID, max_pages: int = Field(25, ge=1, le=100)}` | `404`, `422` | `{site_id, link_source_id, crawled, edges_discovered, js_rendered, blocked, robots_disallowed, failed, budget_exhausted: bool}` |
| `POST /backlinks/verify/run` | `{site_id: UUID, limit: int = Field(50, ge=1, le=100)}` | `404`, `422` | `{site_id, checked, verified_active, redirected, lost, broken_target, blocked, errors, budget_exhausted: bool}` |
| `POST /backlinks/authority/recompute` | `{site_id: UUID, edges_path?: str \| null}` | `400` path violation, `404`, `422` | `{site_id, authority_status, boostrank_authority, graph_nodes, graph_edges, trust_seeds_found, blend}` |

**Strict `edges_path` confinement rule (`POST /backlinks/authority/recompute`):**
- If provided, reject with HTTP `400` unless ALL hold:
  1. Contains no null bytes (`\x00`), is not a symlink (`not p.is_symlink()`), and ends with `.jsonl.gz`.
  2. `resolved = p.resolve()` satisfies `resolved.is_relative_to(Path(BACKLINK_DATA_DIR).resolve())`.
  3. Basename matches `f"host_edges_{site_id}.jsonl.gz"` **exactly** (prevents Tenant A from loading Tenant B's graph file).

### 8.2 Read-Only Surfacing in Site Brain & `/health`
Exact `backlink_summary` dict shape (empty default `{}` when no rows exist):
```python
{
    "boostrank_authority": float | None,
    "authority_status": "computed" | "low_coverage" | "insufficient_graph",
    "referring_domains": int,
    "active_backlinks": int,
    "label": "Boost&Rank Authority",
    "reliability": "proxy",
    "computed_at": str | None,
}
```
- **`worker/bot/repo.py:get_site_context`:** attaches `ctx["backlink_summary"]` (best-effort `try/except`, scoped to `site_id` & `tenant_id`).
- **`worker/bot/commands.py:_cmd_health`:** attaches `result["backlink_summary"]` (using `site["site_id"]` and `site.get("tenant_id")`) right beside `result["provenance"]` before calling `composer.format_health_report(result)`.
- **`worker/bot/composer.py`:**
  - `site_fact_summary`: adds `"backlinks": backlink_summary` when non-empty.
  - `format_health_report`: when `backlink_summary` has `referring_domains > 0` or `boostrank_authority is not None`, appends one compact localized line (HTML-escaped, balanced tags, `<= 3900` chars):
    - EN: `Boost&amp;Rank Authority [proxy]: <b>{score}/100</b> ({status}, {ref_domains} ref domains)` (or `unverified ({status})` when `score is None`).
    - AR: `موثوقية Boost&amp;Rank [proxy]: <b>{score}/100</b> ({status}، {ref_domains} نطاق محيل)`.
- **`viewer` RBAC:** strictly read-only — zero DB writes, zero LLM calls, zero crawl triggers. No new Telegram slash command in MVP.

---

## 9. Deployment, Scheduling, Exact Files & Rollback

### 9.1 Proposed `infra/docker-compose.yml` Diff (Requires Explicit Approval — Guardrail #7)

1. Under `services.postgres.volumes` (immediately after `22_mig_019_data_provenance_quota.sql:ro`):
```yaml
      - ../db/migrations/020_backlink_index.sql:/docker-entrypoint-initdb.d/23_mig_020_backlink_index.sql:ro
```
2. Under `services.worker.volumes` (new read-only mount so `authority.py` reads `host_edges_<site_id>.jsonl.gz`):
```yaml
    volumes:
      - ../data/backlinks:/data/backlinks:ro
```
3. *(Optional — only if Open Question #3 selects Option A)*: add `backlink-backfill` under `profiles: ["backlinks"]` with `mem_limit: 1G` and `../data/backlinks:/data/backlinks`.

### 9.2 Scheduling (`n8n-workflows/11_backlink_crawl_verify.json`, Optional — Open Question #4)
- **Weekly** schedule calling `POST /backlinks/seed` → `/crawl/run` (`max_pages: 50`, `timeout: 90000`) → `/verify/run` (`limit: 50`, `timeout: 90000`) → `/authority/recompute` (`timeout: 60000`) per active site (`batchSize: 1`, `<WORKER_AUTH_CREDENTIAL_ID>`, `errorWorkflow: "wX0cKTsouWMEVztS"`).
- **Common Crawl backfill:** offline monthly/quarterly run via `scripts/backlink_cc_backfill.py` (never always-on).
- **Pruning & stale-lease recovery:** automatic every 10 minutes via existing WF 10 `POST /reconcile`.

### 9.3 Exact Files to Create / Touch

| File | Action | Requires Explicit Approval? |
|---|---|---|
| `db/migrations/020_backlink_index.sql` | Create | **Yes (Guardrail #7)** |
| `infra/docker-compose.yml` | Edit (`23_mig_020_backlink_index.sql:ro` + `worker.volumes` `/data/backlinks:ro`; optional `backlinks` profile service) | **Yes (Guardrail #7)** |
| `worker/safe_http.py` | Edit (add `SafeSession.head()` reusing IP pinning & redirect validation) | After spec approval |
| `worker/crawl4ai_client.py` | Edit (export public `is_challenge_page` wrapper in `__all__`) | After spec approval |
| `worker/provenance.py` | Edit (add 2 keys to `SOURCE_RELIABILITY_DEFAULTS`; extend `prune_expired_records()` with `SAVEPOINT`/per-table `try/except`) | After spec approval |
| `worker/backlinks/__init__.py` | Create | After spec approval |
| `worker/backlinks/parser.py` | Create | After spec approval |
| `worker/backlinks/frontier.py` | Create | After spec approval |
| `worker/backlinks/crawler.py` | Create | After spec approval |
| `worker/backlinks/verifier.py` | Create | After spec approval |
| `worker/backlinks/authority.py` | Create | After spec approval |
| `worker/backlinks/cc_backfill.py` | Create | After spec approval |
| `scripts/backlink_cc_backfill.py` | Create | After spec approval |
| `worker/app.py` | Edit (register 7 `/backlinks/*` routes + `edges_path` confinement) | After spec approval |
| `worker/bot/repo.py` | Edit (attach compact read-only `backlink_summary` in `get_site_context`) | After spec approval |
| `worker/bot/commands.py` | Edit (attach `result["backlink_summary"]` in `_cmd_health` using `site.get("tenant_id")`) | After spec approval |
| `worker/bot/composer.py` | Edit (surface `[proxy]` `Boost&Rank Authority` in `site_fact_summary` & `format_health_report`) | After spec approval |
| `n8n-workflows/11_backlink_crawl_verify.json` | Create (optional weekly batch workflow, if approved) | After spec approval |
| `tests/test_phase_b2_backlinks.py` | Create (stdlib `unittest` with `sys.path.insert(0, str(ROOT))`) | After spec approval |

**Explicitly untouched:** `infra/.env`, `cloudflared`, `worker/requirements.txt`, `worker/bot/models.py`, `worker/correlate.py`, `db/migrations/001`–`019`, `n8n-workflows/01`–`10`.

### 9.4 Risks & Rollback Plan
- **Key risks:** thin initial coverage (mitigated by `insufficient_graph`/`low_coverage` honesty labels), aggressive WAF blocking (mitigated by `2.0s` delay, `20/day/host` cap, `robots.txt`, and 3-strike block tolerance), Common Crawl snapshot lag & temp disk spill (disclosed via `cc_snapshot_id` and cleaned up in `finally:`), single-uvicorn-worker latency (bounded by `BACKLINK_RUN_BUDGET_SEC=45`).
- **Rollback:** revert application/workflow commits, rebuild `seo_worker`. All 5 migration `020` tables are strictly additive and completely inert to `44ac30f` (optional clean drop DDL in reverse FK order: `crawl_frontier`, `domain_metrics`, `link_verifications`, `backlink_edges`, `link_sources`).

---

## 10. Verification Plan & Open Questions for User Approval

### 10.1 Test Plan (`tests/test_phase_b2_backlinks.py` — Stdlib `unittest`, Zero Live Network, Synthetic Fixtures Only)
1. **Header convention:** inserts `ROOT` into `sys.path` before importing `adapters` / `worker` (passes via `docker exec seo_worker python tests/test_phase_b2_backlinks.py` without `PYTHONPATH`).
2. **Migration `020` tests:** idempotency (run twice), all `CHECK`/`UNIQUE` constraints (incl. `link_sources` nullability parity, `domain_metrics` status/score parity, `idx_crawl_frontier_one_lease_per_host`), grants (`seo_worker` RW, `seo_app` SELECT-only, `PUBLIC` revoked), zero mutation of existing tables, compose mount `23_mig_020_backlink_index.sql:ro`.
3. **Parser & URL tests:** `extract_apex_domain` across multi-label ccTLDs, tracking param stripping, 600-char URL non-truncation with `sanitize_target_key(..., max_len=1024)`, `edge_key` determinism, `rel` parsing (`nofollow`/`sponsored`/`ugc`/`redirect`), `<img alt>` anchor fallback & 300-char cap, internal link exclusion, language/country derivation.
4. **Common Crawl fixture tests:** synthetic reversed-hostname `host-vertices` + `host-edges` fixtures, induced-subgraph `ref_host -> ref_host` preservation, `.jsonl.gz` schema read by `authority.py`, snapshot timestamping, idempotent reload.
5. **Queue, `robots.txt`, SSRF & CAPTCHA tests:** same-batch `ROW_NUMBER() OVER (PARTITION BY f.host ...)` exclusivity, cross-worker `idx_crawl_frontier_one_lease_per_host` conflict handling (incl. expired lease row not causing retry storm), stale-lease recovery (`attempts < max_attempts` requeue vs `attempts >= max_attempts` → `failed`/`lease_expired`), `mark_result` retry backoff, per-host daily cap SQL, `robots.txt` uses `SafeSession` + `.parse()` (never `.read()`), `Crawl-delay` clamping, private/loopback/metadata IP rejection, `is_challenge_page` → `blocked` + zero bypass + backoff.
6. **Live link verification tests:** `SafeSession.head()` + `405`/`501` `Range GET` fallback, `verified_active` / `redirected` / `lost_removed` / `source_404` / `target_broken` / re-discovered `lost`→`active` (preserves `first_seen_at`), target `403`/`timeout` leaves source status unchanged, 1–2 source blocks (`401`/`403`/`429`/`451`/`captcha`/`timeout`) keep `active`, 3rd block transitions to `blocked` and upserts `data_gaps`.
7. **Authority scoring tests:** PageRank + TrustRank convergence (dangling mass to `S` for TR), sitewide cap (`1.0`), `redirect` (`0.5`), `nofollow`/`sponsored`/`ugc` (`0.0`), `< 3` trust seed fallback, log scaling bounds (`0..100`), `insufficient_graph` (`NULL`) & `low_coverage` gates, prohibited-label check (never emits `Ahrefs`/`DR`/`TF`).
8. **RBAC / tenant isolation, security & surfacing tests:** `edges_path` traversal/symlink/cross-tenant rejection (`400`), `extra_urls` SSRF/userinfo rejection (`400`), Tenant A cannot read/seed/crawl/verify Tenant B's `site_id`, pagination/sort allowlist bounds, `/backlinks/*` excluded from `ALLOWED_WORKER_PATHS`, end-to-end `_cmd_health` → `format_health_report` `backlink_summary` wiring, `viewer` read-only (0 DB writes, 0 LLM calls).
9. **Regression & hygiene gates:** all 20 stdlib suites green (0 failures), 4 Node harnesses green (32/32), secret scan `0`, client-leak scan `0`, live DB cleanliness (`0` leftover synthetic rows).

### 10.2 Open Questions Requiring User Approval Before Implementation

1. **Migration & Compose mounts (Guardrail #7):** Approve creating `db/migrations/020_backlink_index.sql`, adding `23_mig_020_backlink_index.sql:ro` under `postgres.volumes`, and adding `../data/backlinks:/data/backlinks:ro` under `worker.volumes` in `infra/docker-compose.yml`?
2. **Crawl politeness & cap defaults:** Confirm `BACKLINK_HOST_DELAY_SEC=2.0`, `BACKLINK_HOST_DAILY_CAP=20`, `BACKLINK_SITE_RUN_CAP=100`, `BACKLINK_MAX_DEPTH=2`, `BACKLINK_JS_RENDER_CAP=10`, `BACKLINK_VERIFY_BATCH_LIMIT=50` (14-day interval), `BACKLINK_RUN_BUDGET_SEC=45`, `CC_MAX_REFERRING_HOSTS_PER_SITE=5000`, and `CC_MAX_SUBGRAPH_EDGES=100000`?
3. **Common Crawl / DuckDB runtime:** Choose **Option B** (recommended MVP: run `scripts/backlink_cc_backfill.py` via `uv run --with duckdb` on host, zero new containers, writing `.jsonl.gz` + `.parquet` to `data/backlinks/` mounted `:ro` into `seo_worker`) or **Option A** (add an opt-in `backlink-backfill` container under `profiles: ["backlinks"]` with `1G` RAM limit)?
4. **Scheduling:** Approve creating optional `n8n-workflows/11_backlink_crawl_verify.json` for weekly automated seed/crawl/verify/authority runs (`errorWorkflow: "wX0cKTsouWMEVztS"`), or keep Phase B #2 API/CLI-triggered only initially?
5. **Telegram surfacing:** Confirm keeping Phase B #2 **without** a new Telegram slash command (read-only `Boost&Rank Authority [proxy]` line in `/health` & `site_fact_summary` only), or request a read-only `/backlinks <domain>` command as a separate small addition?
6. **Authority formula & retention windows:** Confirm `0.65 PageRank + 0.35 TrustRank` (fallback `1.0 PR` if `< 3` trust seeds), edge weights (`dofollow=1.0`, `redirect=0.5`, `nofollow/sponsored/ugc=0.0`), fixed-anchor log scaling (`log1p(ratio)/log1p(1000)`), `|V| < 25` / `|E| < 50` → `NULL` (`insufficient_graph`), and retention (`link_verifications` 180d, terminal `crawl_frontier` 30d / `blocked` 90d, `lost` edges 365d, `link_sources` 365d, latest 2 snapshot dirs)?

### 10.3 Approved Decisions

1. **Migration & Compose mounts — APPROVED:** Create `db/migrations/020_backlink_index.sql`; add `23_mig_020_backlink_index.sql:ro` under `postgres.volumes` and `../data/backlinks:/data/backlinks:ro` under `worker.volumes`. Preserve all guards; do not edit `infra/.env`.
2. **Crawl defaults — APPROVED (all env-overridable):** `BACKLINK_HOST_DELAY_SEC=2.0`, `BACKLINK_HOST_DAILY_CAP=20`, `BACKLINK_SITE_RUN_CAP=100`, `BACKLINK_MAX_DEPTH=2`, `BACKLINK_JS_RENDER_CAP=10`, `BACKLINK_VERIFY_BATCH_LIMIT=50`, `BACKLINK_RUN_BUDGET_SEC=45`, `CC_MAX_REFERRING_HOSTS_PER_SITE=5000`, `CC_MAX_SUBGRAPH_EDGES=100000`.
3. **Common Crawl runtime — APPROVED (Option B):** Host `uv run --with duckdb scripts/backlink_cc_backfill.py`, no new container, outputs to `data/backlinks/` mounted read-only into `seo_worker`.
4. **Scheduling — APPROVED:** API/CLI-triggered only in Phase B #2; do not create WF11 (`11_backlink_crawl_verify.json`) yet.
5. **Telegram surfacing — APPROVED:** No new slash command; only read-only `Boost&Rank Authority [proxy]` in `/health` and `site_fact_summary`.
6. **Authority & retention — APPROVED:** `0.65 PR + 0.35 TrustRank` with `trust_fallback` when `< 3` trust seeds; weights `dofollow=1.0`, `redirect=0.5`, `nofollow/sponsored/ugc=0.0`; `log1p(ratio)/log1p(1000)`; `|V| < 25` or `|E| < 50` → `NULL` (`insufficient_graph`); retention 180d verifications, 30d terminal frontier, 90d blocked, 365d lost edges / `link_sources`, keep latest 2 snapshot dirs. Label `Boost&Rank Authority [proxy]`.
