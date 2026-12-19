-- Batch 3: telemetry grain + GA4 dedicated columns + GEO query_type + audit rate limiting.
-- Idempotent; multi-tenant safe.

-- 1. search_performance_metrics: explicit grain + GA4-only nullable columns so GA4 sessions/pageviews
--    never mix with GSC/Bing clicks/impressions/position.
ALTER TABLE search_performance_metrics ADD COLUMN IF NOT EXISTS grain TEXT NOT NULL DEFAULT 'daily';
ALTER TABLE search_performance_metrics ADD COLUMN IF NOT EXISTS sessions NUMERIC;
ALTER TABLE search_performance_metrics ADD COLUMN IF NOT EXISTS pageviews NUMERIC;
ALTER TABLE search_performance_metrics ADD COLUMN IF NOT EXISTS avg_position_weight NUMERIC;

-- clicks/impressions must be nullable for GA4 rows (GA4 stores sessions/pageviews, never 0 clicks)
ALTER TABLE search_performance_metrics ALTER COLUMN clicks DROP NOT NULL;
ALTER TABLE search_performance_metrics ALTER COLUMN impressions DROP NOT NULL;
ALTER TABLE search_performance_metrics ALTER COLUMN clicks DROP DEFAULT;
ALTER TABLE search_performance_metrics ALTER COLUMN impressions DROP DEFAULT;

CREATE INDEX IF NOT EXISTS idx_search_perf_daily
    ON search_performance_metrics (site_id, source, metric_date) WHERE grain = 'daily';
CREATE INDEX IF NOT EXISTS idx_search_perf_site_source_grain_date
    ON search_performance_metrics (site_id, source, grain, metric_date DESC);

-- Mark legacy 28-day rolled-up snapshots once (the pre-014 GSC/Bing writers stamped a single
-- 28-day aggregate on one metric_date). Guarded by a marker so re-running never re-classifies
-- legitimate single-day rows on a fresh site.
CREATE TABLE IF NOT EXISTS schema_migration_markers (
    name TEXT PRIMARY KEY,
    applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migration_markers WHERE name = '014_legacy_28d_marked') THEN
        WITH single_snapshot AS (
            SELECT site_id, source
            FROM search_performance_metrics
            WHERE source IN ('gsc', 'bing')
            GROUP BY site_id, source
            HAVING COUNT(DISTINCT metric_date) = 1
               AND COUNT(*) >= 5
        )
        UPDATE search_performance_metrics m
        SET grain = 'window_28d'
        FROM single_snapshot s
        WHERE m.site_id = s.site_id AND m.source = s.source AND m.grain = 'daily';
        INSERT INTO schema_migration_markers (name) VALUES ('014_legacy_28d_marked');
    END IF;
END $$;

-- 2. geo_citation_checks: separate branded probes from category (non-branded) discovery probes.
ALTER TABLE geo_citation_checks ADD COLUMN IF NOT EXISTS query_type TEXT NOT NULL DEFAULT 'category';
CREATE INDEX IF NOT EXISTS idx_geo_citation_type_site_date
    ON geo_citation_checks (site_id, query_type, checked_at DESC);

-- 3. audit_requests: per-user rate limit + audit trail for the Telegram /audit command.
CREATE TABLE IF NOT EXISTS audit_requests (
    request_id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL,
    domain TEXT NOT NULL,
    requested_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_audit_requests_user_time ON audit_requests (user_id, requested_at DESC);

GRANT SELECT, INSERT, UPDATE, DELETE ON audit_requests TO seo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON audit_requests TO seo_worker;
GRANT USAGE, SELECT ON SEQUENCE audit_requests_request_id_seq TO seo_app;
GRANT USAGE, SELECT ON SEQUENCE audit_requests_request_id_seq TO seo_worker;
GRANT SELECT, INSERT, UPDATE, DELETE ON schema_migration_markers TO seo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON schema_migration_markers TO seo_worker;
