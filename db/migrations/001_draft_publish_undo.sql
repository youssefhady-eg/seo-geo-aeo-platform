ALTER TABLE content_calendar
  ADD COLUMN IF NOT EXISTS draft_title TEXT,
  ADD COLUMN IF NOT EXISTS draft_meta_title TEXT,
  ADD COLUMN IF NOT EXISTS draft_meta_description TEXT,
  ADD COLUMN IF NOT EXISTS draft_body_html TEXT,
  ADD COLUMN IF NOT EXISTS draft_json_ld JSONB,
  ADD COLUMN IF NOT EXISTS published_external_id TEXT,
  ADD COLUMN IF NOT EXISTS published_url TEXT;

ALTER TABLE pre_edit_snapshot
  ADD COLUMN IF NOT EXISTS external_id TEXT,
  ADD COLUMN IF NOT EXISTS action_type TEXT NOT NULL DEFAULT 'update';