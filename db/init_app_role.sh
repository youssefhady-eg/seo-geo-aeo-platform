#!/bin/bash
# First-boot only: non-superuser role for n8n, its own database, and the vault key.
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v app_pw="$APP_DB_PASSWORD" -v vault_key="$VAULT_KEY" -v db="$POSTGRES_DB" <<'SQL'
CREATE ROLE seo_app LOGIN PASSWORD :'app_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE n8n OWNER seo_app;
GRANT CONNECT ON DATABASE :"db" TO seo_app;
GRANT USAGE ON SCHEMA public TO seo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seo_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seo_app;
ALTER ROLE seo_app IN DATABASE :"db" SET app.vault_key = :'vault_key';
SQL
