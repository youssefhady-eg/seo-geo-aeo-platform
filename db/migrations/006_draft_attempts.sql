-- 006: cap draft retries. Before this, a failed LLM draft went back to 'queued' forever
-- (every 30 minutes), burning the free-tier request quota on a bad prompt or a bad model response.
-- Idempotent.

ALTER TABLE content_calendar ADD COLUMN IF NOT EXISTS draft_attempts INT NOT NULL DEFAULT 0;

ALTER TABLE content_calendar DROP CONSTRAINT IF EXISTS content_calendar_status_check;
ALTER TABLE content_calendar ADD CONSTRAINT content_calendar_status_check
  CHECK (status IN ('queued', 'drafting', 'draft_failed', 'awaiting_approval', 'approved', 'publishing',
                    'published', 'rolled_back', 'needs_review', 'copy_ready', 'rejected'));
