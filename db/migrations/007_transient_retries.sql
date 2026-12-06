-- 007: count provider/rate-limit failures separately from bad model output.
-- WF 06 gives up after 3 bad responses (draft_attempts) or 10 provider errors (transient_retries),
-- so a persistent 429 on the free OpenRouter tier cannot be retried every 30 minutes forever.
-- Idempotent.
ALTER TABLE content_calendar ADD COLUMN IF NOT EXISTS transient_retries INT NOT NULL DEFAULT 0;
