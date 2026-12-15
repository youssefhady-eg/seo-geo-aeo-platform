-- Phase 3: Technical SEO Action Plans, GEO Citation Share-of-Voice Probes, and GSC/Bing Search Metrics

CREATE TABLE IF NOT EXISTS technical_seo_plans (
    plan_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    trigger_source TEXT NOT NULL DEFAULT 'weekly',
    summary_html TEXT NOT NULL DEFAULT '',
    plan_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    p0_count INT NOT NULL DEFAULT 0,
    p1_count INT NOT NULL DEFAULT 0,
    p2_count INT NOT NULL DEFAULT 0,
    bot_checks JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_tech_seo_plans_site_date ON technical_seo_plans (site_id, created_at DESC);

CREATE TABLE IF NOT EXISTS geo_citation_checks (
    check_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    query_text TEXT NOT NULL,
    brand_mentioned BOOLEAN NOT NULL DEFAULT FALSE,
    cited_urls JSONB NOT NULL DEFAULT '[]'::jsonb,
    total_results INT NOT NULL DEFAULT 0,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_geo_citation_site_date ON geo_citation_checks (site_id, checked_at DESC);

CREATE TABLE IF NOT EXISTS search_performance_metrics (
    metric_id BIGSERIAL PRIMARY KEY,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    url TEXT NOT NULL,
    metric_date DATE NOT NULL,
    clicks INT NOT NULL DEFAULT 0,
    impressions INT NOT NULL DEFAULT 0,
    ctr NUMERIC(6,4),
    position NUMERIC(6,2),
    index_status TEXT,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, source, url, metric_date)
);
CREATE INDEX IF NOT EXISTS idx_search_perf_site_date ON search_performance_metrics (site_id, metric_date DESC);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE technical_seo_plans, geo_citation_checks, search_performance_metrics TO seo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE technical_seo_plans, geo_citation_checks, search_performance_metrics TO seo_worker;
GRANT USAGE, SELECT ON SEQUENCE search_performance_metrics_metric_id_seq TO seo_app, seo_worker;
