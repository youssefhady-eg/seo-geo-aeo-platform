# Boost&Rank — Deployment & Operations Guide

Production deployment guide for the self-hosted **SEO, GEO & AEO Automation Platform** on a `2 OCPU / 12 GB ARM64` Linux VPS.

---

## Current Operational Scope (Phase 1)

| Component | Status | Notes |
| --- | --- | --- |
| **Site Provisioning (`WF 01`)** | Implemented (Verify on Staging VPS) | Header-authenticated webhook, parameterized SQL, encrypted `site_credentials` vault |
| **WordPress Sync (`WF 02` + Worker)** | Implemented (Verify on Staging VPS) | Full pagination, Yoast meta extraction, EN/AR language detection |
| **Weekly CWV + AEO/GEO Audit (`WF 03` + Worker)** | Implemented (Verify on Staging VPS) | PageSpeed Insights v5 + deterministic AEO/GEO audit saved to `weekly_audit_reports` + Telegram summary |
| **EN/AR Blog Drafting (`WF 06`)** | Implemented (Verify on Staging VPS) | OpenRouter (`openrouter/free`), injects `agent_skills` + `store_glossary` + internal links, logs token usage |
| **Telegram Approvals & Undo (`WF 09` + Worker)** | Implemented (Verify on Staging VPS) | RBAC-checked Approve / Reject / Undo callbacks with pre-edit snapshots |
| **Global Error Handler (`WF 99`)** | Implemented (Verify on Staging VPS) | Sends workflow failure alerts to admin Telegram chat |
| **Daily Alerts (`WF 04`) & Monthly Report (`WF 05`)** | Scaffold | Planned for Phase 2 |

---

## 1. Server Prerequisites

Install on your Linux VPS (Ubuntu/Debian ARM64):
* Docker Engine + Docker Compose v2
* Git
* Python 3.10+ and `pip` (for running host maintenance scripts)
* `gpg` and `aws` CLI (only if using `infra/backups/backup-offserver.sh`)

Clone the private repository:

```bash
git clone https://github.com/youssefhady-eg/seo-geo-aeo-platform.git
cd seo-geo-aeo-platform

```

---

## 2. Configure Environment (`infra/.env`)

```bash
cp infra/.env.example infra/.env

```

Generate strong secrets (run on Linux):

```bash
openssl rand -hex 32   # Use for N8N_ENCRYPTION_KEY, VAULT_KEY, WORKER_TOKEN, SEARXNG_SECRET

```

Set the required variables in `infra/.env`:

* `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` — superuser credentials (used for init, migrations, and backups only).
* `APP_DB_PASSWORD` — password for the non-superuser `seo_app` role used by n8n and `worker`.
* `VAULT_KEY` — encrypts `site_credentials` inside PostgreSQL. **Back this up off-server.**
* `WORKER_TOKEN` — 24+ character shared secret between n8n and the internal `worker` container.
* `N8N_ENCRYPTION_KEY` — 32-char hex key for n8n credentials. **Back this up off-server.**
* `SEARXNG_SECRET`, `DOMAIN_N8N`, `ACME_EMAIL` — reverse proxy and search settings.

Point DNS (`A` / `AAAA` record) for `DOMAIN_N8N` to your VPS IP before booting Caddy.

---

## 3. Boot the Stack

```bash
cd infra
docker compose --env-file .env up -d --build

```

Verify all containers are healthy:

```bash
docker compose ps
docker exec seo_worker python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health').read().decode())"

```

Expected worker output: `{"status":"ok"}`.

> **Note:** `db/schema.sql`, `db/seed_alert_profiles.sql`, and `db/init_app_role.sh` run automatically on **first boot only** (empty `pgdata` volume).

---

## 4. Run Migrations & Sync Skills

From the repository root:

```bash
set -a; source infra/.env; set +a

# Apply migrations (idempotent; 004 adds the publishing/rolled_back/needs_review statuses and default grants)
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < db/migrations/001_draft_publish_undo.sql
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < db/migrations/002_weekly_audit_reports.sql
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < db/migrations/003_state_machine_and_timestamps.sql
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < db/migrations/004_status_check_and_approval_audit.sql

# Grant seo_app access to newly created tables
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO seo_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO seo_app;"

# Sync Markdown skills into PostgreSQL
pip install -r requirements.txt
python3 scripts/sync_skills_to_pg.py

```

---

## 5. Configure n8n Credentials & Workflows

1. Open `https://<DOMAIN_N8N>` immediately after boot and **claim the n8n owner account**.
2. Create these credentials in n8n:
* **PostgreSQL Site Brain** (`Postgres`): Host `postgres`, Port `5432`, Database `<POSTGRES_DB>`, User `seo_app`, Password `<APP_DB_PASSWORD>`.
* **Worker Auth** (`Header Auth`): Name `Authorization`, Value `Bearer <WORKER_TOKEN>`.
* **Webhook Header Auth** (`Header Auth`): Name `X-Webhook-Secret`, Value `<YOUR_WEBHOOK_SECRET>`.
* **OpenRouter Auth** (`Header Auth`): Name `Authorization`, Value `Bearer <YOUR_OPENROUTER_API_KEY>`.
* **PageSpeed API Key** (`Query Auth`): Name `key`, Value `<YOUR_GOOGLE_PSI_API_KEY>`.
* **Telegram Bot** (`Telegram API`): Bot token from `@BotFather`.


3. Import these workflows from `n8n-workflows/`:
* `01_add_provision_site.json`
* `02_sync_site_brain.json`
* `03_weekly_audit_cwv_geo_aeo.json`
* `06_high_volume_blog_pipeline.json`
* `09_telegram_site_brain_chat.json`
* `99_global_error_handler.json`


4. In `99_global_error_handler.json`, replace `<TELEGRAM_ADMIN_CHAT_ID>` with your numeric Telegram chat ID, then set it as the **Error Workflow** in n8n Settings.
5. Bind the credentials in each imported workflow and toggle them **Active**.

---

## 6. End-to-End Pilot Verification

1. **Provision a WordPress site (`WF 01`):**
```bash
curl -X POST "https://<DOMAIN_N8N>/webhook/provision-site" \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Secret: <YOUR_WEBHOOK_SECRET>" \
  -d '{
    "tenant_id": "<TENANT_UUID>",
    "domain": "pilot.example.com",
    "platform_adapter": "wordpress",
    "telegram_approval_chat_id": 123456789,
    "ar_dialect": "msa",
    "credentials": {
      "app_user": "wp_admin",
      "app_password": "xxxx xxxx xxxx xxxx",
      "has_cms_write": true
    }
  }'

```


2. **Sync Site Brain (`WF 02`):** Run manually once and confirm rows appear in `site_brain_items`.
3. **Draft → Approve → Publish → Undo (`WF 06` & `WF 09`):**
* Insert one `queued` row in `content_calendar` with `scheduled_date = CURRENT_DATE`.
* Run `WF 06` manually → verify the Telegram draft preview arrives with **Approve & Publish** and **Reject** buttons.
* Click **Approve & Publish** → verify the live WordPress post URL and **Undo Publish** button arrive.
* Click **Undo Publish** → verify the test post is trashed in WordPress and the item status becomes `rolled_back`.


4. **Weekly Audit (`WF 03`):** Run manually once and verify the CWV + AEO/GEO report is saved in `weekly_audit_reports` and delivered to Telegram.

---

## 7. Operations & Maintenance

* **Run Unit Tests Locally:** `python -m pytest`
* **Update Skills:** Edit `.md` files in `skills/` and re-run `python3 scripts/sync_skills_to_pg.py`.
* **Offboard a Client:**
```bash
python3 scripts/offboard_site.py --site-id <SITE_UUID> --confirm-purge

```


Exports a full JSON archive (including snapshots, metrics, and alerts) before purging records. Remember to revoke the WordPress Application Password on the client site as well.
* **Automated Off-Server Backups:** Add to host crontab (dumps both `seo_brain` and `n8n` DBs, exports workflows, encrypts with GPG, uploads to S3/R2/B2):
```cron
0 3 * * * /path/to/seo-geo-aeo-platform/infra/backups/backup-offserver.sh >> /var/log/seo-backup.log 2>&1

```

### Stuck items

`POST http://worker:8000/reconcile` (Worker Auth) flags rows stuck in `publishing` for 15+ minutes as `needs_review` and requeues rows stuck in `drafting` for 30+ minutes. Schedule it from an n8n workflow every 10 minutes. A `needs_review` item may already be live: check the site before re-queueing it by hand.

### Approvals

Approve, Reject and Undo are authorized in the database: the Telegram user must be an active `owner`/`admin`/`editor` with `can_approve` on that exact site, in the same tenant. The Approve button carries the draft version; a redraft invalidates old buttons.

