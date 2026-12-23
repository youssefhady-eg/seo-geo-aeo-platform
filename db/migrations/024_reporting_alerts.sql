-- Phase B #6: Unified Reporting Snapshots, Trend Points, Deterministic Alerts & Delivery State
-- Idempotent; additive only; zero mutation of existing live client rows; zero new data_sources rows.

-- 1. Historical unified site report snapshots (idempotent per site, UTC date, kind)
CREATE TABLE IF NOT EXISTS report_snapshots (
    snapshot_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    report_date DATE NOT NULL,
    snapshot_kind TEXT NOT NULL CHECK (snapshot_kind IN ('daily', 'weekly', 'manual')),
    report_version TEXT NOT NULL DEFAULT 'report_v1' CHECK (length(report_version) >= 1 AND length(report_version) <= 32),
    overall_status TEXT NOT NULL CHECK (overall_status IN ('complete', 'partial', 'unverified')),
    verified_sections_count INT NOT NULL DEFAULT 0 CHECK (verified_sections_count >= 0),
    unverified_sections_count INT NOT NULL DEFAULT 0 CHECK (unverified_sections_count >= 0),
    open_gaps_count INT NOT NULL DEFAULT 0 CHECK (open_gaps_count >= 0),
    payload_json JSONB NOT NULL CHECK (jsonb_typeof(payload_json) = 'object'),
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
    generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, report_date, snapshot_kind)
);

CREATE INDEX IF NOT EXISTS idx_report_snapshots_site_date
    ON report_snapshots (site_id, report_date DESC, generated_at DESC);
CREATE INDEX IF NOT EXISTS idx_report_snapshots_tenant_site
    ON report_snapshots (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_report_snapshots_generated_at
    ON report_snapshots (generated_at);

-- 2. Verified numeric trend points (authoritative or proxy ONLY; never unverified rows)
CREATE TABLE IF NOT EXISTS report_trend_points (
    point_id BIGSERIAL PRIMARY KEY,
    snapshot_id UUID NULL REFERENCES report_snapshots(snapshot_id) ON DELETE SET NULL,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    report_date DATE NOT NULL,
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    metric_value DOUBLE PRECISION NOT NULL CHECK (metric_value > '-Infinity'::float8 AND metric_value < 'Infinity'::float8),
    source_key TEXT NULL REFERENCES data_sources(source_key),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('authoritative', 'proxy')),
    measured_at TIMESTAMPTZ NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, report_date, metric_key)
);

CREATE INDEX IF NOT EXISTS idx_report_trend_site_metric_date
    ON report_trend_points (site_id, metric_key, report_date DESC);
CREATE INDEX IF NOT EXISTS idx_report_trend_tenant_site
    ON report_trend_points (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_report_trend_recorded_at
    ON report_trend_points (recorded_at);

-- 3. Deterministic rule-based alert definitions (site-scoped or tenant-scoped)
CREATE TABLE IF NOT EXISTS alert_rules (
    rule_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('site', 'tenant')),
    rule_code TEXT NOT NULL CHECK (rule_code ~ '^[a-z0-9][a-z0-9_-]{1,63}$'),
    name TEXT NOT NULL CHECK (length(name) >= 1 AND length(name) <= 120),
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    comparator TEXT NOT NULL CHECK (comparator IN (
        'gt', 'gte', 'lt', 'lte', 'delta_gt', 'delta_lt', 'pct_drop_gt', 'pct_rise_gt', 'count_gte'
    )),
    threshold DOUBLE PRECISION NOT NULL CHECK (threshold > '-Infinity'::float8 AND threshold < 'Infinity'::float8),
    window_days INT NOT NULL DEFAULT 7 CHECK (window_days >= 1 AND window_days <= 90),
    severity TEXT NOT NULL DEFAULT 'warning' CHECK (severity IN ('info', 'warning', 'critical')),
    cooldown_minutes INT NOT NULL DEFAULT 1440 CHECK (cooldown_minutes >= 15 AND cooldown_minutes <= 43200),
    allow_unverified BOOLEAN NOT NULL DEFAULT FALSE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    notify_telegram BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (scope = 'site' AND site_id IS NOT NULL)
        OR (scope = 'tenant' AND site_id IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_rules_site_code
    ON alert_rules (site_id, rule_code)
    WHERE scope = 'site';
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_rules_tenant_code
    ON alert_rules (tenant_id, rule_code)
    WHERE scope = 'tenant';
CREATE INDEX IF NOT EXISTS idx_alert_rules_tenant_enabled
    ON alert_rules (tenant_id, enabled);
CREATE INDEX IF NOT EXISTS idx_alert_rules_site_enabled
    ON alert_rules (site_id, enabled)
    WHERE site_id IS NOT NULL;

-- 4. Alert lifecycle events (deduped while active)
CREATE TABLE IF NOT EXISTS alert_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    rule_id UUID NOT NULL REFERENCES alert_rules(rule_id) ON DELETE CASCADE,
    dedupe_key TEXT NOT NULL CHECK (length(dedupe_key) = 64),
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    source_key TEXT NULL REFERENCES data_sources(source_key),
    data_reliability TEXT NOT NULL CHECK (data_reliability IN ('authoritative', 'proxy', 'unverified')),
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'acknowledged', 'resolved', 'snoozed')),
    observed_value DOUBLE PRECISION NULL CHECK (observed_value IS NULL OR (observed_value > '-Infinity'::float8 AND observed_value < 'Infinity'::float8)),
    baseline_value DOUBLE PRECISION NULL CHECK (baseline_value IS NULL OR (baseline_value > '-Infinity'::float8 AND baseline_value < 'Infinity'::float8)),
    delta_value DOUBLE PRECISION NULL CHECK (delta_value IS NULL OR (delta_value > '-Infinity'::float8 AND delta_value < 'Infinity'::float8)),
    threshold DOUBLE PRECISION NOT NULL CHECK (threshold > '-Infinity'::float8 AND threshold < 'Infinity'::float8),
    window_days INT NOT NULL CHECK (window_days >= 1 AND window_days <= 90),
    summary TEXT NOT NULL CHECK (length(summary) >= 1 AND length(summary) <= 500),
    evidence_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence_json) = 'object'),
    first_triggered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_triggered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    occurrences INT NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    cooldown_until TIMESTAMPTZ NULL,
    snoozed_until TIMESTAMPTZ NULL,
    acknowledged_at TIMESTAMPTZ NULL,
    acknowledged_by UUID NULL,
    resolved_at TIMESTAMPTZ NULL,
    resolution_note TEXT NULL CHECK (resolution_note IS NULL OR length(resolution_note) <= 300),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_events_active_dedupe
    ON alert_events (site_id, dedupe_key)
    WHERE status IN ('open', 'acknowledged', 'snoozed');
CREATE INDEX IF NOT EXISTS idx_alert_events_site_status_at
    ON alert_events (site_id, status, last_triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_events_tenant_status_at
    ON alert_events (tenant_id, status, last_triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_events_resolved_at
    ON alert_events (resolved_at)
    WHERE status = 'resolved' AND resolved_at IS NOT NULL;

-- 5. Alert delivery queue & suppression audit log (seo_worker never sends Telegram directly)
CREATE TABLE IF NOT EXISTS alert_deliveries (
    delivery_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES alert_events(event_id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (channel IN ('telegram', 'api_log')),
    delivery_mode TEXT NOT NULL CHECK (delivery_mode IN ('dry_run', 'pending_approval', 'live')),
    status TEXT NOT NULL CHECK (status IN (
        'pending_approval', 'approved', 'sent',
        'suppressed_cooldown', 'suppressed_quiet_hours',
        'suppressed_rate_limit', 'suppressed_opt_out',
        'dry_run', 'failed'
    )),
    target_chat_id BIGINT NULL,
    dedupe_bucket TEXT NOT NULL CHECK (length(dedupe_bucket) >= 1 AND length(dedupe_bucket) <= 64),
    rendered_chunks_count INT NOT NULL DEFAULT 1 CHECK (rendered_chunks_count >= 1),
    rendered_preview TEXT NOT NULL DEFAULT '' CHECK (length(rendered_preview) <= 4000),
    approved_by UUID NULL,
    approved_at TIMESTAMPTZ NULL,
    error_code TEXT NULL CHECK (error_code IS NULL OR length(error_code) <= 100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_deliveries_dedupe
    ON alert_deliveries (event_id, channel, dedupe_bucket)
    WHERE status IN ('pending_approval', 'approved', 'sent');
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_site_created
    ON alert_deliveries (site_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_approved_queue
    ON alert_deliveries (channel, status, created_at ASC)
    WHERE status = 'approved';
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_tenant_created
    ON alert_deliveries (tenant_id, created_at DESC);

-- 6. Explicit per-site opt-in Telegram reporting & alert delivery preferences
CREATE TABLE IF NOT EXISTS report_subscriptions (
    subscription_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'telegram' CHECK (channel = 'telegram'),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    require_approval BOOLEAN NOT NULL DEFAULT TRUE,
    telegram_chat_id BIGINT NULL,
    cadence TEXT NOT NULL DEFAULT 'weekly' CHECK (cadence IN ('daily', 'weekly', 'alerts_only')),
    min_alert_severity TEXT NOT NULL DEFAULT 'warning' CHECK (min_alert_severity IN ('info', 'warning', 'critical')),
    quiet_hours_start SMALLINT NULL CHECK (quiet_hours_start IS NULL OR (quiet_hours_start >= 0 AND quiet_hours_start <= 23)),
    quiet_hours_end SMALLINT NULL CHECK (quiet_hours_end IS NULL OR (quiet_hours_end >= 0 AND quiet_hours_end <= 23)),
    max_alerts_per_day INT NOT NULL DEFAULT 5 CHECK (max_alerts_per_day >= 1 AND max_alerts_per_day <= 50),
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'ar')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK ((quiet_hours_start IS NULL) = (quiet_hours_end IS NULL)),
    UNIQUE (site_id, channel)
);

CREATE INDEX IF NOT EXISTS idx_report_subscriptions_tenant
    ON report_subscriptions (tenant_id, enabled);

-- 7. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE
    report_snapshots,
    report_trend_points,
    alert_rules,
    alert_events,
    alert_deliveries,
    report_subscriptions
FROM PUBLIC;
REVOKE ALL ON SEQUENCE report_trend_points_point_id_seq FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        TO seo_worker;
        GRANT USAGE, SELECT ON SEQUENCE report_trend_points_point_id_seq TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        FROM seo_app;
    END IF;
END $$;

-- 8. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('024_reporting_alerts')
ON CONFLICT (name) DO NOTHING;
