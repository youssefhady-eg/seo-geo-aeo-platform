-- 004: make the publish/rollback state machine representable in the database.
-- Before this, 'publishing' and 'rolled_back' violated content_calendar_status_check,
-- so POST /publish and POST /rollback failed on a database built from schema.sql + 001-003.
-- Idempotent: safe on databases created from the updated schema.sql.

ALTER TABLE content_calendar DROP CONSTRAINT IF EXISTS content_calendar_status_check;
ALTER TABLE content_calendar ADD CONSTRAINT content_calendar_status_check
  CHECK (status IN ('queued', 'drafting', 'draft_failed', 'awaiting_approval', 'approved', 'publishing',
                    'published', 'rolled_back', 'needs_review', 'copy_ready', 'rejected'));

-- Who approved a publish, and when (written by the worker at claim time).
ALTER TABLE content_calendar
  ADD COLUMN IF NOT EXISTS approved_by_user_id UUID REFERENCES users(user_id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;

-- Tables created by later migrations must be usable by the app role without manual GRANTs.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seo_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seo_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO seo_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO seo_app;
    -- n8n (seo_app) must never touch encrypted client credentials. Keep this REVOKE last so that
    -- re-running this migration cannot undo the isolation set up by db/init_app_role.sh and 005.
    REVOKE ALL ON TABLE site_credentials FROM seo_app;
  END IF;
END $$;
