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
