# AGENTS.md — BoostRank SEO/GEO/AEO Platform Context

This file gives coding agents immediate context on the architecture, Docker topology, database schema, n8n workflows, and deployment conventions for `seo-geo-aeo-platform`.

## Architecture & Container Topology (`infra/docker-compose.yml`)

All services run on the `seo_net` Docker bridge network:

| Container | Image / Build | Internal Endpoint | Role |
|---|---|---|---|
| `seo_postgres` | `postgres:16-alpine` | `postgres:5432` (host `127.0.0.1:5432`) | Hosts two DBs: `seo_brain` (app data) and `n8n` (workflow/execution metadata) |
| `seo_n8n` | `n8nio/n8n:2.50.7` | `n8n:5678` (host `127.0.0.1:5678` via override) | Orchestrates WF 01–10 + WF 99; uses DB role `seo_app` |
| `seo_worker` | `worker/Dockerfile` | `worker:8000` (`/health`, `/publish`, `/rollback`, `/undo`, `/snapshot`, `/sync`, `/validate-schema`, `/audit/aeo`, `/audit/bot-access`, `/audit/cro-ux`, `/sync/search-metrics`, `/discover-subdomains`, `/llm/complete`) | FastAPI worker; uses DB role `seo_worker`, centralized LLM Model Orchestrator (`tier1_writer`, `tier1_vision`, `tier2_fast` with fallback chains & per-site token caps), envelope-encrypts `site_credentials` (`VAULT_KEY` + optional `CREDENTIALS_ENCRYPTION_KEY`), JSON-LD gate, 301 guard, IndexNow ping, auto `llms.txt`, passive+active subdomain discovery & CMS fingerprinting, headless DOM + multimodal vision CRO/UX auditor; auth via `WORKER_TOKEN` |
| `seo_extractor` | `worker/Dockerfile` | `extractor:8000` (`/health`, `/extract`) | Isolated Trafilatura/HTML extractor (`adapters.shared.extractor_client:app`); auth via separate `EXTRACTOR_TOKEN` |
| `seo_searxng` | `searxng/searxng` | `searxng:8080` (`/search?format=json`, `/healthz`) | Self-hosted SERP metasearch for WF 07 competitor research |
| `seo_crawl4ai` | `unclecode/crawl4ai:latest` | `crawl4ai:11235` (`/health`) | Headless browser crawler (profile `crawler`), auth via `CRAWL4AI_API_TOKEN` |
| `seo_caddy` | `caddy:2.8-alpine` | host `:80`, `:443` | Reverse proxy: public `/webhook/*` to `n8n:5678`, editor UI restricted to `N8N_ALLOWED_IPS` |

## PostgreSQL Schema (`seo_brain`)

Key tables (defined in `db/schema.sql` + `db/migrations/001`–`012`):
- **Multi-tenancy & RBAC**: `tenants`, `users`, `sites` (includes nullable `parent_domain` for brand grouping across subdomains, migration 010; `llm_tier` & `monthly_token_cap`, migration 012), `user_site_access`, `site_credentials` (encrypted vault, isolated to `seo_worker` role via migration 005), `telegram_onboarding_state` (guided `/addsite` / `/editsite` state, migration 008).
- **Content Pipeline**: `content_calendar` (PK `calendar_id`, unique `(site_id, language, target_keyword)`, columns include `scheduled_date`, `status`, `brief_json`, `draft_payload`, `draft_version`, `draft_title`, `draft_body_html`, `draft_json_ld`, `draft_attempts`, `transient_retries`, `updated_at` — note: **no `created_at` column**).
- **Site Brain & Rollback**: `site_brain_items` (synced CMS pages/posts + auto-generated `system_llms_txt` row), `pre_edit_snapshot` (rollback snapshots for `/undo`), `store_glossary`, `store_feedback_rules`.
- **Audits, Metrics & Alerts**: `weekly_audit_reports`, `technical_seo_plans` (P0/P1/P2 plans, migration 009), `cro_ux_audits` (headless DOM + multimodal vision CRO/UX scores & plans, migration 011), `llm_usage_logs` (centralized LLM token/cost/fallback telemetry, migration 012), `geo_citation_checks` (share-of-voice probes, migration 009), `search_performance_metrics` (GSC + Bing Webmaster metrics, migration 009), `search_cwv_metrics`, `ctr_experiments`, `alert_profiles`, `alert_log`.
- **Prompt Skills**: `agent_skills` (synced from `skills/*.md` via `scripts/sync_skills_to_pg.py`; 8 active skills).

## Workflow Map (`n8n-workflows/`)

| WF | Repo File | Trigger(s) | Webhook Path | Purpose |
|---|---|---|---|---|
| 01 | `01_add_provision_site.json` | Webhook | `provision-site` | Add/provision site (with optional `parent_domain`), RBAC, encrypted vault creds, initial sync |
| 02 | `02_sync_site_brain.json` | Cron + Webhook | `sync-site-brain` | Sync CMS content into `site_brain_items` |
| 03 | `03_weekly_audit_cwv_geo_aeo.json` | Cron + Webhook | `run-audit-report` | Weekly & on-demand Technical SEO P0/P1/P2 Plan (excluding utility/auth/legal paths from thin-content flags), PageSpeed CWV, AI bot 403 check, GEO citation probe |
| 04 | `04_daily_alerts_site_guard.json` | Cron | — | Daily `robots.txt` + live AI/search bot 403 WAF checks (5 alert profiles) |
| 05 | `05_monthly_client_report.json` | Cron | — | Monthly brand-grouped outcomes (rolling up `parent_domain` subdomains), GEO citation share & GSC/Bing metrics + Telegram internal review gate |
| 06 | `06_high_volume_blog_pipeline.json` | Cron | — | Dequeue `content_calendar` (`queued`), draft EN/AR posts with cross-subdomain bidirectional internal links & media check, send HTML Telegram approval card |
| 07 | `07_research_calendar_decay.json` | Cron + Webhook | `research-calendar` | SearXNG + Extractor competitor research -> queue brief in `content_calendar` |
| 08 | `08_onpage_pdp_meta_refresh.json` | Webhook | `onpage-optimize` | On-page / PDP / meta optimization with Site Brain context, JSON-LD gate, pre-edit snapshot & approval card |
| 09 | `09_telegram_site_brain_chat.json` | Telegram Trigger | Telegram webhook | RBAC Telegram Command Center + EN/AR LLM Intent Router (`/help`, `/sites`, `/addsite` with subdomain selector, `/editsite`, `/discover`, `/cancel`, `/report`, `/audit`, `/cro`, `/queue`, `/pending`, `/approve`, `/reject`, `/draft`, `/optimize`, `/sync`, `/research`, `/status`, `/undo`, plus confirmation-guarded NLP intents) |
| 10 | `10_reconcile_stuck_items.json` | Cron | — | Reconcile stuck `drafting`/`publishing` items and alert admin |
| 99 | `99_global_error_handler.json` | Error Trigger | — | Global n8n error handler -> Telegram admin alert |

## Adapters & Skills

- `adapters/registry.py` registers all 6 CMS adapters (`ADAPTERS`):
  - `wordpress` (`WordPressAdapter`): `sync`, `snapshot`, `publish`, `undo` — creds: `app_user`, `app_password`
  - `custom` (`CustomAdapter`): `sync` (FreeCrawl / HTTP sitemap fallback), `publish` (copy-ready package) — no creds required
  - `shopify` (`ShopifyAdapter`): `sync`, `snapshot`, `publish`, `undo` — creds: `admin_access_token` (optional: `shop_domain`, `blog_id`, `api_version`)
  - `vondera` (`VonderaAdapter`): `sync`, `publish` (MCP + copy-ready fallback) — creds: `api_key` (optional: `mcp_endpoint`, `mcp_token`)
  - `salla` (`SallaAdapter`): `sync`, `snapshot`, `publish` (product SEO + copy-ready fallback), `undo` — creds: `oauth_token`
  - `zid` (`ZidAdapter`): `sync`, `publish` (copy-ready fallback) — creds: `manager_token`, `access_token`
- `skills/*.md` holds the 8 editorial/research skill prompts mirrored into `seo_brain.agent_skills`.

## Deploying n8n Workflows Cleanly (Do Not Pollute Git)

Never commit live credential IDs or instance-specific workflow `id` fields into `n8n-workflows/*.json`. Repo JSONs must keep placeholder tokens (`<POSTGRES_CREDENTIAL_ID>`, `<TELEGRAM_CREDENTIAL_ID>`, `<WORKER_AUTH_CREDENTIAL_ID>`, `<EXTRACTOR_AUTH_CREDENTIAL_ID>`, `<OPENROUTER_CREDENTIAL_ID>`, `<WEBHOOK_AUTH_CREDENTIAL_ID>`, `<PAGESPEED_CREDENTIAL_ID>`).

Use `scripts/sync_n8n_workflows.py` to deploy local workflow changes into the live `seo_n8n` container:

```powershell
# Preview ID and credential mapping without modifying n8n
uv run python scripts/sync_n8n_workflows.py --all --dry-run

# Sync and publish a single workflow (auto-restarts seo_n8n if webhook/trigger nodes exist)
uv run python scripts/sync_n8n_workflows.py n8n-workflows/09_telegram_site_brain_chat.json

# Sync without restarting n8n
uv run python scripts/sync_n8n_workflows.py n8n-workflows/06_high_volume_blog_pipeline.json --no-restart
```

Notes:
- On Windows without system `python` on `PATH`, run via `uv run python ...` (or `docker run --rm -v ... python:3.12-slim` where Docker CLI is available).
- The script reads live IDs from `n8n.credentials_entity` and matches existing `n8n.workflow_entity` rows by workflow name (preferring `active = true`) to prevent duplicate workflow rows.
- `sync_n8n_workflows.py` also automatically substitutes `<TELEGRAM_ADMIN_CHAT_ID>` from `infra/.env` (or environment) when syncing `10_reconcile_stuck_items.json` and `99_global_error_handler.json`.

## Natural Language LLM Intent Router (`WF 09`)

Free-text Telegram messages (EN or AR, outside active `/addsite`/`/editsite` sessions) are classified via OpenRouter into strict JSON `{ intent, domain, args, requires_confirmation, reply_language, clarify_question }` scoped to the user's RBAC `user_site_access` domains:
- **Auto-dispatched safe intents**: `status`, `sites`, `pending`, `queue`, `sync`, `audit`, `cro`, `report`, `research`, `draft`, `optimize`, `discover`, `site_brain_qa`, `clarify`.
- **Confirmation-guarded mutating intents** (require inline `✅ Confirm` / `❌ Cancel` button click): `approve`, `reject`, `undo`, `addsite`, `editsite`.

## Automated Database Backups (`scripts/backup_db.py`)

Run compressed `pg_dump` backups for `seo_brain` and `n8n` into gitignored `backups/` with 14-day retention:

```powershell
uv run python scripts/backup_db.py --retention-days 14
```

Schedule daily via Windows Task Scheduler or Linux cron (`0 3 * * * cd /path/to/repo && uv run python scripts/backup_db.py`).
