CREATE TABLE IF NOT EXISTS weekly_audit_reports (
    audit_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    audited_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cwv_performance_score INT,
    cwv_lcp_ms INT,
    cwv_cls NUMERIC(6,4),
    aeo_score INT,
    findings JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_weekly_audit_site_date
    ON weekly_audit_reports (site_id, audited_at DESC);