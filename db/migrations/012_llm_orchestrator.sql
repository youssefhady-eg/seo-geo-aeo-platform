-- Centralized LLM Model Orchestrator: per-site tier/cap & unified usage telemetry
ALTER TABLE sites ADD COLUMN IF NOT EXISTS llm_tier TEXT NOT NULL DEFAULT 'free';
ALTER TABLE sites ADD COLUMN IF NOT EXISTS monthly_token_cap BIGINT NOT NULL DEFAULT 2000000;

CREATE TABLE IF NOT EXISTS llm_usage_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE SET NULL,
    workflow_name TEXT NOT NULL,
    task_profile TEXT NOT NULL,
    model_used TEXT NOT NULL,
    fallback_used BOOLEAN NOT NULL DEFAULT FALSE,
    prompt_tokens INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    estimated_cost_usd NUMERIC(10,6) NOT NULL DEFAULT 0,
    latency_ms INT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_logs_site_month
    ON llm_usage_logs(site_id, created_at DESC);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE llm_usage_logs TO seo_app, seo_worker;
