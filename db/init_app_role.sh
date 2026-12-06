#!/bin/bash
# First-boot only: separate DB roles for n8n (seo_app, no vault access) and worker (seo_worker).
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v app_pw="$APP_DB_PASSWORD" -v worker_pw="$WORKER_DB_PASSWORD" -v db="$POSTGRES_DB" <<'SQL'
CREATE ROLE seo_app LOGIN PASSWORD :'app_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE seo_worker LOGIN PASSWORD :'worker_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE n8n OWNER seo_app;

GRANT CONNECT ON DATABASE :"db" TO seo_app, seo_worker;
GRANT USAGE ON SCHEMA public TO seo_app, seo_worker;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seo_app, seo_worker;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seo_app, seo_worker;

ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO seo_app, seo_worker;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO seo_app, seo_worker;

-- n8n (seo_app) must never read or write encrypted client credentials
REVOKE ALL ON TABLE site_credentials FROM seo_app;
SQL