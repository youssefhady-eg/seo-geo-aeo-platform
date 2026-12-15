-- Guided conversational site onboarding state for Telegram (/addsite, /editsite, /cancel)
CREATE TABLE IF NOT EXISTS telegram_onboarding_state (
    chat_id BIGINT PRIMARY KEY,
    mode TEXT NOT NULL,
    step TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE telegram_onboarding_state TO seo_app;
