-- Phase 8: Automated UI/UX, Design, CTA & CRO Audit Engine
CREATE TABLE IF NOT EXISTS cro_ux_audits (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    overall_score INT,
    cta_score INT,
    ux_score INT,
    mobile_score INT,
    trust_score INT,
    dom_metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    vision_findings JSONB NOT NULL DEFAULT '{}'::jsonb,
    action_plan_md TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cro_ux_audits_site_created
    ON cro_ux_audits(site_id, created_at DESC);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE cro_ux_audits TO seo_app, seo_worker;
