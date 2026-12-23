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
