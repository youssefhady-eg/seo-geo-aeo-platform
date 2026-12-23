-- Phase B #5: LLM-Assisted GEO Citation Probes & Verified Citation Mentions
-- Idempotent; additive only; zero mutation of existing live client rows.

-- 1. Register LLM-assisted GEO probe source (proxy, paid_llm)
INSERT INTO data_sources (
    source_key, display_name, reliability_class, cost_class,
    default_ttl_seconds, retention_days, daily_quota_limit, notes, caveat_text, is_active
) VALUES (
    'geo_llm_probe',
    'LLM-Assisted GEO Citation Probe',
    'proxy',
    'paid_llm',
    21600,
    90,
    200,
    'Tool-free JSON LLM synthesis over cached/live SearXNG candidate snippets with strict URL citation validation.',
    'LLM-assisted GEO visibility proxy ONLY — NOT ChatGPT, Perplexity, or Google AI Overview consumer citation telemetry.',
    TRUE
)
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

-- 2. Probe run records (model prose stored strictly separately from verified citations)
CREATE TABLE IF NOT EXISTS geo_citation_probes (
    probe_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL CHECK (length(run_id) >= 1 AND length(run_id) <= 64),
    target_id UUID NULL REFERENCES visibility_targets(target_id) ON DELETE SET NULL,
    snapshot_id UUID NULL REFERENCES geo_visibility_snapshots(snapshot_id) ON DELETE SET NULL,
    source_key TEXT NOT NULL DEFAULT 'geo_llm_probe' REFERENCES data_sources(source_key)
        CHECK (source_key = 'geo_llm_probe'),
    query_text TEXT NOT NULL CHECK (length(query_text) >= 1 AND length(query_text) <= 300),
    query_hash TEXT NOT NULL CHECK (length(query_hash) = 64),
    query_type TEXT NOT NULL CHECK (query_type IN ('branded', 'non_branded')),
    locale TEXT NOT NULL DEFAULT 'en' CHECK (length(locale) <= 16),
    country TEXT NOT NULL DEFAULT 'ZZZ' CHECK (length(country) = 3),
    device_class TEXT NOT NULL DEFAULT 'desktop' CHECK (device_class IN ('desktop', 'mobile', 'tablet')),
    status TEXT NOT NULL CHECK (status IN (
        'ok', 'partial', 'cached', 'quota_exceeded',
        'blocked', 'captcha', 'rate_limited', 'timeout', 'error', 'unverified'
    )),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('proxy', 'unverified')),
    brand_mentioned BOOLEAN NOT NULL DEFAULT FALSE,
    target_cited BOOLEAN NOT NULL DEFAULT FALSE,
    mention_sentiment TEXT NOT NULL DEFAULT 'unknown' CHECK (mention_sentiment IN (
        'positive', 'neutral', 'negative', 'mixed', 'unknown'
    )),
    mention_position INT NULL CHECK (mention_position IS NULL OR (mention_position >= 1 AND mention_position <= 20)),
    answer_summary TEXT NOT NULL DEFAULT '' CHECK (length(answer_summary) <= 2000),
    candidate_urls_count INT NOT NULL DEFAULT 0 CHECK (candidate_urls_count >= 0),
    valid_citations_count INT NOT NULL DEFAULT 0 CHECK (valid_citations_count >= 0),
    rejected_citations_count INT NOT NULL DEFAULT 0 CHECK (rejected_citations_count >= 0),
    competitor_domains_cited JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(competitor_domains_cited) = 'array'),
    prompt_version TEXT NOT NULL DEFAULT 'geo_probe_v1' CHECK (length(prompt_version) <= 32),
    task_profile TEXT NOT NULL DEFAULT 'tier2_fast' CHECK (length(task_profile) <= 64),
    model_used TEXT NOT NULL DEFAULT '' CHECK (length(model_used) <= 128),
    prompt_tokens INT NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens INT NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    estimated_cost_usd NUMERIC(10,6) NOT NULL DEFAULT 0 CHECK (estimated_cost_usd >= 0),
    injection_detected BOOLEAN NOT NULL DEFAULT FALSE,
    error_code TEXT NULL CHECK (error_code IS NULL OR length(error_code) <= 100),
    fetch_id UUID NULL REFERENCES source_fetches(fetch_id) ON DELETE SET NULL,
    probed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (status IN ('ok', 'partial', 'cached') AND reliability_label = 'proxy')
        OR (status NOT IN ('ok', 'partial', 'cached') AND reliability_label = 'unverified')
    )
);

CREATE INDEX IF NOT EXISTS idx_geo_probes_site_at
    ON geo_citation_probes (site_id, probed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_probes_site_type_at
    ON geo_citation_probes (site_id, query_type, probed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_probes_site_run
    ON geo_citation_probes (site_id, run_id);
CREATE INDEX IF NOT EXISTS idx_geo_probes_tenant_site
    ON geo_citation_probes (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_geo_probes_probed_at
    ON geo_citation_probes (probed_at);

-- 3. Verified citations extracted ONLY from SearXNG candidates (never hallucinated URLs)
CREATE TABLE IF NOT EXISTS geo_citation_mentions (
    mention_id BIGSERIAL PRIMARY KEY,
    probe_id UUID NOT NULL REFERENCES geo_citation_probes(probe_id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    citation_index INT NOT NULL CHECK (citation_index >= 1 AND citation_index <= 20),
    candidate_rank INT NOT NULL CHECK (candidate_rank >= 1 AND candidate_rank <= 20),
    cited_url TEXT NOT NULL CHECK (length(cited_url) <= 1024),
    cited_host TEXT NOT NULL CHECK (length(cited_host) <= 255),
    cited_apex_domain TEXT NOT NULL CHECK (length(cited_apex_domain) <= 255),
    is_target_site BOOLEAN NOT NULL DEFAULT FALSE,
    source_title TEXT NOT NULL DEFAULT '' CHECK (length(source_title) <= 300),
    claim_snippet TEXT NOT NULL DEFAULT '' CHECK (length(claim_snippet) <= 300),
    probed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (probe_id, cited_url)
);

CREATE INDEX IF NOT EXISTS idx_geo_mentions_probe_idx
    ON geo_citation_mentions (probe_id, citation_index);
CREATE INDEX IF NOT EXISTS idx_geo_mentions_site_target_at
    ON geo_citation_mentions (site_id, is_target_site, probed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_mentions_site_apex_at
    ON geo_citation_mentions (site_id, cited_apex_domain, probed_at DESC);
CREATE INDEX IF NOT EXISTS idx_geo_mentions_tenant_site
    ON geo_citation_mentions (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_geo_mentions_probed_at
    ON geo_citation_mentions (probed_at);

-- 4. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE geo_citation_probes, geo_citation_mentions FROM PUBLIC;
REVOKE ALL ON SEQUENCE geo_citation_mentions_mention_id_seq FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE geo_citation_probes, geo_citation_mentions TO seo_worker;
        GRANT USAGE, SELECT ON SEQUENCE geo_citation_mentions_mention_id_seq TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE geo_citation_probes, geo_citation_mentions TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE geo_citation_probes, geo_citation_mentions FROM seo_app;
    END IF;
END $$;

-- 5. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('023_geo_citation_probes')
ON CONFLICT (name) DO NOTHING;
