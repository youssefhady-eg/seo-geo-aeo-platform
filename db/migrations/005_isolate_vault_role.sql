-- 005: remove vault key and site_credentials access from seo_app; grant to seo_worker.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
    REVOKE ALL ON TABLE site_credentials FROM seo_app;
    EXECUTE format('ALTER ROLE seo_app IN DATABASE %I RESET app.vault_key', current_database());
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seo_worker;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seo_worker;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO seo_worker;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO seo_worker;
  END IF;
END $$;