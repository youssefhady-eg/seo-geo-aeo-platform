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

Clone the repository:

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
openssl rand -hex 32   # Use for N8N_ENCRYPTION_KEY, VAULT_KEY, WORKER_TOKEN, EXTRACTOR_TOKEN, SEARXNG_SECRET, and the DB passwords
```

Set the required variables in `infra/.env`:

* `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` — superuser credentials (used for init, migrations, and backups only).
* `APP_DB_PASSWORD` — password for the `seo_app` role, used **only by n8n**. It has no access to `site_credentials`.
* `WORKER_DB_PASSWORD` — password for the `seo_worker` role, used **only by the `worker` container**. It is the only role that can read `site_credentials`.
* `VAULT_KEY` — encrypts `site_credentials`. It is passed to the worker container only and is never stored in the database. **Back this up off-server.**
* `WORKER_TOKEN` — 24+ character shared secret between n8n and the internal `worker` container.
* `EXTRACTOR_TOKEN` — a *different* 24+ character secret for the `extractor` container. It parses untrusted web pages, so it must not be able to call the worker.
* `N8N_ALLOWED_IPS` — space-separated CIDRs allowed to open the n8n editor (your VPN or static IP).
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

> **Note:** `db/schema.sql`, `db/seed_alert_profiles.sql`, `db/init_app_role.sh` and migrations `001`–`026` run automatically on **first boot only** (empty `pgdata` volume), in that order. A fresh install needs nothing from section 4 except the skills sync.

---

## 4. Migrations & Sync Skills

**Fresh install:** the migrations already ran on first boot. Skip to "Sync skills" below.

**Upgrading an existing database:** apply the migrations you have not run yet, in numeric order. They are idempotent. Do **not** run a blanket `GRANT ... ON ALL TABLES ... TO seo_app`: that gives n8n back access to `site_credentials`.

Run the migration runner from the repo root with `PG*` pointing at the target database (for example with the existing `infra/.env` values in the environment):

```bash
set -a; source infra/.env; set +a
PGHOST=127.0.0.1 PGPORT="${POSTGRES_PORT:-5432}" PGUSER="$POSTGRES_USER" PGPASSWORD="$POSTGRES_PASSWORD" PGDATABASE="$POSTGRES_DB" \
  python scripts/apply_migrations.py --check
PGHOST=127.0.0.1 PGPORT="${POSTGRES_PORT:-5432}" PGUSER="$POSTGRES_USER" PGPASSWORD="$POSTGRES_PASSWORD" PGDATABASE="$POSTGRES_DB" \
  python scripts/apply_migrations.py
```

The runner tracks applied migrations in `schema_migrations`, applies any pending `db/migrations/*.sql` file in numeric order (including `025_telegram_outbox.sql` and `026_bot_memories.sql`), and fails if a required runtime table is still missing.

If you prefer raw `psql` (all migrations, not only `001`–`007`):

```bash
set -a; source infra/.env; set +a
for m in $(ls db/migrations/*.sql | sort); do
  echo "== $m"
  docker exec -i seo_postgres psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" < "$m"
done
```

The worker also logs a startup warning if `bot_sessions`, `bot_memories`, `telegram_outbox`, or `cro_ux_audits` is missing, so an un-upgraded database is visible in logs without crashing requests.

### Platform admin bootstrap

Migration `015` creates `users.is_platform_admin` with default `FALSE` and does **not** grant admin to any hardcoded Telegram ID. Grant or revoke platform-admin access explicitly with the operator CLI (it requires the target row to exist; `--grant` also requires an active user, while `--revoke` works for inactive users):

```bash
python scripts/set_platform_admin.py --telegram-user-id <TELEGRAM_USER_ID> --grant --dry-run
python scripts/set_platform_admin.py --telegram-user-id <TELEGRAM_USER_ID> --grant
python scripts/set_platform_admin.py --telegram-user-id <TELEGRAM_USER_ID> --revoke
```

The script uses `PG*` environment variables, updates `users.is_platform_admin` in one transaction with `RETURNING`, rolls back on `--dry-run`, exits non-zero when no row matches or when granting an inactive user, and prints only action/count/boolean fields (never emails or secrets).

A database created before the role split has no `seo_worker` role, and the first-boot role script will not run again. Create it once, *before* running `005`:

```bash
docker exec -i seo_postgres psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v pw="$WORKER_DB_PASSWORD" -v db="$POSTGRES_DB" <<'SQL'
CREATE ROLE seo_worker LOGIN PASSWORD :'pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE :"db" TO seo_worker;
GRANT USAGE ON SCHEMA public TO seo_worker;
SQL
```

Verify the isolation (expected output: `f` for `seo_app`, `t` for `seo_worker`):

```bash
docker exec -i seo_postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc \
  "SELECT has_table_privilege('seo_app','site_credentials','SELECT'), has_table_privilege('seo_worker','site_credentials','SELECT');"
```

Sync skills:

```bash
pip install -r requirements.txt
python3 scripts/sync_skills_to_pg.py
```

---

## 5. Configure n8n Credentials & Workflows

1. Open `https://<DOMAIN_N8N>` immediately after boot and **claim the n8n owner account**.
2. Create these credentials in n8n:
* **PostgreSQL Site Brain** (`Postgres`): Host `postgres`, Port `5432`, Database `<POSTGRES_DB>`, User `seo_app`, Password `<APP_DB_PASSWORD>`.
* **Worker Auth** (`Header Auth`): Name `Authorization`, Value `Bearer <WORKER_TOKEN>`.
* **Extractor Auth** (`Header Auth`): Name `Authorization`, Value `Bearer <EXTRACTOR_TOKEN>`. Used only by workflow 07.
* **Webhook Header Auth** (`Header Auth`): Name `X-Webhook-Secret`, Value `<YOUR_WEBHOOK_SECRET>`.
* **OpenRouter Auth** (`Header Auth`): Name `Authorization`, Value `Bearer <YOUR_OPENROUTER_API_KEY>`.
* **PageSpeed API Key** (`Query Auth`): Name `key`, Value `<YOUR_GOOGLE_PSI_API_KEY>`.
* **Telegram Bot** (`Telegram API`): Bot token from `@BotFather`.
* **Telegram account** (`Telegram API`): referenced by the `Send Optimization Failed` node in `08_onpage_pdp_meta_refresh.json`; assign the same Telegram bot token as **Telegram Bot**. All `n8n-nodes-base.telegram` send nodes in workflows 02, 03, 04, 05, 06, 07, 08, 10 and 99 currently send directly to Telegram (they still require an n8n Telegram API credential); `seo_telegram_gateway` handles the Site Brain bot's inbound/outbound chat relay.


3. Import these workflows from `n8n-workflows/`:
* `01_add_provision_site.json`
* `02_sync_site_brain.json`
* `03_weekly_audit_cwv_geo_aeo.json`
* `06_high_volume_blog_pipeline.json`
* `07_research_calendar_decay.json`
* `09_telegram_site_brain_chat.json`
* `10_reconcile_stuck_items.json`
* `99_global_error_handler.json`


4. In `99_global_error_handler.json` **and** `10_reconcile_stuck_items.json`, replace `<TELEGRAM_ADMIN_CHAT_ID>` with your numeric Telegram chat ID, then set `99` as the **Error Workflow** in n8n Settings.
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

Workflow `10_reconcile_stuck_items.json` calls `POST http://worker:8000/reconcile` every 10 minutes. It flags rows stuck in `publishing` for 15+ minutes as `needs_review`, requeues rows stuck in `drafting` for 30+ minutes, and alerts the admin chat when anything was flagged.

* **`needs_review`** means a publish was attempted and its outcome is unknown (a timeout after the request was sent, a 5xx, or a crash). The post may already be live. Check the site first, then either set `status = 'published'` with the `published_url`, or set it back to `awaiting_approval` if nothing was created.
* **`draft_failed`** means drafting failed 3 times. The approval chat is told. After fixing the cause, run `UPDATE content_calendar SET status = 'queued', draft_attempts = 0 WHERE calendar_id = '<ID>';`.

### Approvals

Approve, Reject and Undo are authorized in the database: the Telegram user must be an active `owner`/`admin`/`editor` with `can_approve` on that exact site, in the same tenant. The Approve button carries the draft version; a redraft invalidates old buttons.

