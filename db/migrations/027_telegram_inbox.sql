-- T6/H3: durable inbound Telegram inbox owned by the gateway/worker roles.
CREATE TABLE IF NOT EXISTS telegram_inbox (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source TEXT NOT NULL DEFAULT 'telegram',
    update_id BIGINT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'done', 'failed')),
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source, update_id)
);

CREATE INDEX IF NOT EXISTS idx_telegram_inbox_due
    ON telegram_inbox(status, next_attempt_at, created_at);

CREATE INDEX IF NOT EXISTS idx_telegram_inbox_status_created
    ON telegram_inbox(status, created_at);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE telegram_inbox TO seo_worker;
REVOKE ALL ON TABLE telegram_inbox FROM seo_app;
