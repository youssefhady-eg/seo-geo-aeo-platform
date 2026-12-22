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
