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
