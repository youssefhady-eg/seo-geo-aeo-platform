-- ==============================================================================
-- SEO, GEO & AEO Automation Platform — PostgreSQL Schema (v1, no pgvector)
-- Multi-tenant RBAC, Site Brain, Modular Skills, Calendar, Snapshots & Vault
-- ==============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. Tenants & RBAC
CREATE TABLE tenants (
    tenant_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    plan_tier TEXT NOT NULL DEFAULT 'agency',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE users (
    user_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    telegram_user_id BIGINT UNIQUE,
    telegram_chat_id BIGINT,
    email TEXT,
    role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'editor', 'viewer')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Configurable Daily Alert Profiles (5 Built-In Presets)
CREATE TABLE alert_profiles (
    alert_profile_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    rules_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Sites (Multi-Tenant Store Registry)
CREATE TABLE sites (
    site_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    domain TEXT NOT NULL UNIQUE,
    platform_adapter TEXT NOT NULL CHECK (platform_adapter IN ('shopify', 'vondera', 'wordpress', 'salla', 'zid', 'custom')),
    niche TEXT,
    gsc_property TEXT,
    ga4_property_id TEXT,
    alert_profile_id TEXT NOT NULL DEFAULT '02_conservative' REFERENCES alert_profiles(alert_profile_id),
    custom_alert_rules JSONB,
    report_mode TEXT NOT NULL DEFAULT 'internal_review' CHECK (report_mode IN ('internal_review', 'auto_send')),
    report_delivery_channel TEXT NOT NULL DEFAULT 'google_docs',
    telegram_approval_chat_id BIGINT NOT NULL,
    monthly_post_quota INT NOT NULL DEFAULT 10 CHECK (monthly_post_quota >= 0),
    monthly_token_cap BIGINT NOT NULL DEFAULT 2500000,
    tokens_used_current_month BIGINT NOT NULL DEFAULT 0,
    en_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ar_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ar_dialect TEXT NOT NULL DEFAULT 'msa' CHECK (ar_dialect IN ('egyptian', 'gulf', 'msa')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE user_site_access (
    user_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    can_approve BOOLEAN NOT NULL DEFAULT FALSE,
    can_chat BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (user_id, site_id)
);

-- 4. Encrypted Per-Site Credentials Vault
CREATE TABLE site_credentials (
    site_id UUID PRIMARY KEY REFERENCES sites(site_id) ON DELETE CASCADE,
    encrypted_payload BYTEA NOT NULL,
    has_cms_write BOOLEAN NOT NULL DEFAULT FALSE,
    has_gsc_read BOOLEAN NOT NULL DEFAULT FALSE,
    has_ga4_read BOOLEAN NOT NULL DEFAULT FALSE,
    rotated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Site Brain (Catalog, Pages, Posts, Stock & Media Index)
CREATE TABLE site_brain_items (
    item_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    external_id TEXT,
    asset_type TEXT NOT NULL CHECK (asset_type IN ('product', 'collection', 'page', 'blog_post')),
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'ar')),
    url TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT,
    meta_title TEXT,
    meta_description TEXT,
    body_text TEXT,
    in_stock BOOLEAN NOT NULL DEFAULT TRUE,
    featured_image_url TEXT,
    featured_image_alt TEXT,
    json_ld JSONB,
    paired_language_url TEXT,
    content_hash TEXT,
    last_synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, url)
);

CREATE INDEX idx_site_brain_site_type ON site_brain_items(site_id, asset_type, language);
CREATE INDEX idx_site_brain_slug ON site_brain_items(site_id, slug);

-- 6. Search, Analytics & Core Web Vitals History
CREATE TABLE search_cwv_metrics (
    metric_id BIGSERIAL PRIMARY KEY,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    metric_date DATE NOT NULL,
    gsc_clicks INT DEFAULT 0,
    gsc_impressions INT DEFAULT 0,
    gsc_ctr NUMERIC(6,4) DEFAULT 0,
    gsc_position NUMERIC(6,2) DEFAULT 0,
    ga4_sessions INT DEFAULT 0,
    cwv_lcp_ms INT,
    cwv_inp_ms INT,
    cwv_cls NUMERIC(5,3),
    cwv_status TEXT CHECK (cwv_status IN ('good', 'needs_improvement', 'poor')),
    UNIQUE (site_id, url, metric_date)
);

-- 7. Open-Source Modular LLM Skills (/skills/*.md -> agent_skills)
CREATE TABLE agent_skills (
    skill_id TEXT PRIMARY KEY,
    agent_step TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'all' CHECK (language IN ('all', 'en', 'ar')),
    asset_type TEXT NOT NULL DEFAULT 'all',
    version TEXT NOT NULL,
    instructions_md TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. Bilingual Glossary & Editorial Rules (Independent EN & AR Voice)
CREATE TABLE store_glossary (
    glossary_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    language TEXT NOT NULL CHECK (language IN ('en', 'ar')),
    rule_type TEXT NOT NULL CHECK (rule_type IN ('preferred_term', 'prohibited_claim', 'tone_voice', 'brand_spelling')),
    source_term TEXT,
    target_term TEXT NOT NULL,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. Per-Site Feedback Loop (Extracted from Telegram Edits/Rejections)
CREATE TABLE store_feedback_rules (
    rule_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    language TEXT NOT NULL CHECK (language IN ('en', 'ar')),
    rule_text TEXT NOT NULL,
    priority_score INT NOT NULL DEFAULT 10,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 10. Content Calendar & High-Volume Queue (Supports 50+ Posts/Site/Month)
CREATE TABLE content_calendar (
    calendar_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    language TEXT NOT NULL CHECK (language IN ('en', 'ar')),
    asset_type TEXT NOT NULL CHECK (asset_type IN ('blog_post', 'pdp_rewrite', 'collection_intro', 'meta_ctr', 'content_refresh', 'geo_aeo_patch', 'retro_link')),
    target_keyword TEXT NOT NULL,
    target_url TEXT,
    target_slug TEXT,
    brief_json JSONB,
    scheduled_date DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'drafting', 'draft_failed', 'awaiting_approval', 'approved', 'publishing', 'published', 'rolled_back', 'needs_review', 'copy_ready', 'rejected')),
    draft_version INT NOT NULL DEFAULT 1,
    google_doc_id TEXT,
    google_doc_url TEXT,
    draft_payload JSONB,
    published_url TEXT,
    published_at TIMESTAMPTZ,
    day3_indexed BOOLEAN,
    day7_indexed BOOLEAN,
    draft_attempts INT NOT NULL DEFAULT 0,
    transient_retries INT NOT NULL DEFAULT 0,
    approved_by_user_id UUID REFERENCES users(user_id) ON DELETE SET NULL,
    approved_at TIMESTAMPTZ,
    UNIQUE (site_id, language, target_keyword)
);

CREATE INDEX idx_calendar_queue ON content_calendar(site_id, status, scheduled_date);

-- 11. Pre-Edit Rollback Snapshots
CREATE TABLE pre_edit_snapshot (
    snapshot_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    calendar_id UUID REFERENCES content_calendar(calendar_id) ON DELETE SET NULL,
    url TEXT NOT NULL,
    slug TEXT NOT NULL,
    prior_title TEXT,
    prior_meta_title TEXT,
    prior_meta_description TEXT,
    prior_body_html TEXT,
    prior_json_ld JSONB,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 12. 14/28-Day CTR & GEO/AEO Experiment Tracking
CREATE TABLE ctr_experiments (
    experiment_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    calendar_id UUID REFERENCES content_calendar(calendar_id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    baseline_ctr NUMERIC(6,4),
    baseline_position NUMERIC(6,2),
    day14_ctr NUMERIC(6,4),
    day28_ctr NUMERIC(6,4),
    measured_at TIMESTAMPTZ
);

-- 13. Alert Deduplication Log
CREATE TABLE alert_log (
    alert_id BIGSERIAL PRIMARY KEY,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    alert_key TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_alert_dedup ON alert_log(site_id, alert_key, sent_at);