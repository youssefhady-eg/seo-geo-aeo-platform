-- Batch 10.1: per-user bot sessions and durable update/action dedupe.
-- Additive only: existing telegram_onboarding_state and all other tables are untouched.
-- Idempotent; safe to re-run.

CREATE TABLE IF NOT EXISTS bot_sessions (
    chat_id bigint NOT NULL,
    telegram_user_id bigint NOT NULL,
    mode text NOT NULL DEFAULT 'idle',
    step text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    last_site_id uuid REFERENCES sites(site_id) ON DELETE SET NULL,
    last_site_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chat_id, telegram_user_id)
);

CREATE INDEX IF NOT EXISTS idx_bot_sessions_last_site_at
    ON bot_sessions (last_site_at);

CREATE TABLE IF NOT EXISTS bot_dedupe (
    dedupe_key text PRIMARY KEY,
    status text NOT NULL DEFAULT 'processing',
    received_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '24 hours'
);

CREATE INDEX IF NOT EXISTS idx_bot_dedupe_expires_at
    ON bot_dedupe (expires_at);

REVOKE ALL ON TABLE bot_sessions, bot_dedupe FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        REVOKE ALL ON TABLE bot_sessions, bot_dedupe FROM seo_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON bot_sessions, bot_dedupe TO seo_worker;
    END IF;
END $$;
