-- Phase B: durable Telegram outbox for gateway retries.
CREATE TABLE IF NOT EXISTS telegram_outbox (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind TEXT NOT NULL DEFAULT 'message' CHECK (kind IN ('message', 'answer_callback')),
    chat_id BIGINT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_telegram_outbox_due
    ON telegram_outbox(status, next_attempt_at, created_at);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE telegram_outbox TO seo_app, seo_worker;
