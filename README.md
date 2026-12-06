# Boost&Rank — Multi-Tenant SEO, GEO & AEO Automation Platform

> **Status: early scaffold, not production ready.** Drafting, Google Docs, approvals, publishing from workflows, rollback, alert rules and reports are not built yet. The sections below describe the target design.
>
> n8n setup: in the "PostgreSQL Site Brain" credential use user `seo_app` with `APP_DB_PASSWORD`. Create a Header Auth credential for the webhooks, a Query Auth credential (name `key`) for PageSpeed, and put your admin chat ID in workflow 99.

Self-hosted, multi-tenant **Search Engine Optimization (SEO)**, **Generative Engine Optimization (GEO)**, and **Answer Engine Optimization (AEO)** automation engine built for Docker/Coolify (`2 OCPU / 12 GB ARM64`), orchestrated via **n8n** and backed by **PostgreSQL**.

Zero paid SEO SaaS dependencies (no Ahrefs, SEMrush, DataForSEO, or Majestic APIs). All search discovery, crawling, extraction, auditing, content generation, approval routing, and CMS publishing run on self-hosted services and open-source LLM skills.

---

## System Architecture

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                           Caddy Reverse Proxy (TLS)                         │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │
        ┌───────────────────────┼───────────────────────┐
        ▼                       ▼                       ▼
┌───────────────┐       ┌───────────────┐       ┌───────────────┐
│      n8n      │◄─────►│  PostgreSQL   │◄─────►│    Skills     │
│ (WF 01 – 99)  │       │ (Tenant Vault │       │  Sync Engine  │
└───────┬───────┘       │  & State DB)  │       └───────────────┘
        │               └───────────────┘
        ├──────────────────┬──────────────────┬──────────────────┐
        ▼                  ▼                  ▼                  ▼
┌───────────────┐  ┌───────────────┐  ┌───────────────┐  ┌───────────────┐
│    SearXNG    │  │    Crawler    │  │   Extractor   │  │   PSI v5 /    │
│ (SERP / GEO)  │  │ extractor)    │  │ & WebP Media  │  │ GSC / GA4     │
└───────────────┘  └───────────────┘  └───────────────┘  └───────────────┘
        │
        ├─────────────────────────────────────┐
        ▼                                     ▼
┌───────────────────────┐           ┌───────────────────────┐
│   Human-in-the-Loop   │           │   Target Storefronts  │
│ • Google Docs Drafts  │           │ • Shopify / Vondera   │
│ • Telegram Approvals  │           │ • WordPress / Salla   │
│ • RBAC Site Brain Chat│           │ • Zid / Custom (Fallback)
└───────────────────────┘           └───────────────────────┘

```

### Core Components

| Layer | Technology | Role |
| --- | --- | --- |
| **Orchestration** | `n8n` | Executes workflows `01` through `10` plus `99_global_error_handler.json` |
| **Database & State** | `PostgreSQL` | Multi-tenant site registry, encrypted `site_credentials`, snapshots, audit logs, and `agent_skills` |
| **SERP & AI Citation Discovery** | `SearXNG` | Self-hosted meta-search for keyword clustering, SERP checks, and GEO citation probing |
| **Crawling & Extraction** | Python Extractor (`/extract`, `/crawl`, `/suggest`) | Guarded page extraction, small robots-aware crawls (max 30 pages), keyword autocomplete, and WebP media optimization |
| **Performance & Indexing** | `PageSpeed Insights v5` + `GSC` | Core Web Vitals (CWV) telemetry and Google Search Console URL inspection |
| **Human-in-the-Loop & Ops** | `Telegram` + `Google Docs` | Draft review, inline publish/reject approvals, daily alerts, and RBAC-scoped Site Brain chat |
| **Edge & Backups** | `Caddy` + `backup-offserver.sh` | Automatic HTTPS reverse proxy and scheduled off-server PostgreSQL backups |

---

## Repository Structure

```text
seo-geo-aeo-platform/
├── docs/
│   └── SEO_Automation_Master_Spec_v2_3.html   # Master technical & operational specification
├── infra/
│   ├── docker-compose.yml                     # Full production stack (n8n, Postgres, SearXNG, worker, extractor, Caddy)
│   ├── Caddyfile                              # Reverse proxy & TLS routing rules
│   ├── .env.example                           # Environment variable template
│   └── backups/
│       └── backup-offserver.sh                # Automated off-server database backup script
├── db/
│   ├── schema.sql                             # Core multi-tenant tables, indexes, and constraints
│   ├── seed_alert_profiles.sql                # Default monitoring & alert threshold profiles
│   └── migrations/                            # Incremental schema migrations
├── skills/
│   ├── skill_seo_keyword_cluster.md           # Intent-driven keyword clustering SOP
│   ├── skill_aeo_answer_blocks.md             # Direct-answer & FAQ schema block generation
│   ├── skill_geo_citation_readiness.md        # Entity density, statistics & LLM citation optimization
│   ├── skill_ar_native_editorial.md           # Native Arabic editorial & RTL content standards
│   ├── skill_ctr_snippet_rewriter.md          # Title/meta CTR optimization from GSC impressions
│   └── skill_ecommerce_pdp_cro.md             # Product detail page (PDP) SEO + conversion copy
├── n8n-workflows/
│   ├── 01_add_provision_site.json             # Tenant onboarding, credential storage & initial setup
│   ├── 02_sync_site_brain.json                # Catalog/page sync & knowledge base refresh
│   ├── 03_weekly_audit_cwv_geo_aeo.json       # Weekly technical, CWV, GEO & AEO health audit
│   ├── 04_daily_alerts_site_guard.json        # Daily uptime, indexing, and ranking anomaly guard
│   ├── 05_monthly_client_report.json          # Automated monthly executive performance report
│   ├── 06_high_volume_blog_pipeline.json      # End-to-end research -> draft -> Docs/Telegram approval -> publish
│   ├── 07_research_calendar_decay.json        # Content decay detection & editorial calendar refresh
│   ├── 08_onpage_pdp_meta_refresh.json        # Automated PDP metadata & schema refresh pipeline
│   ├── 09_telegram_site_brain_chat.json       # Conversational RBAC-scoped Telegram assistant per tenant
│   ├── 10_reconcile_stuck_items.json          # Every 10 min: flag stuck publishes, requeue stuck drafts, alert admin
│   └── 99_global_error_handler.json           # Centralized workflow failure capture & Telegram alerting
├── adapters/
│   ├── shared/
│   │   ├── extractor_client.py                # Content extraction client
│   │   ├── gsc_url_inspection.py              # Google Search Console URL Inspection API helper
│   │   ├── snapshot_rollback.py               # Pre-publish state snapshots & one-click rollback
│   │   └── webp_media.py                      # Image conversion & compression pipeline
│   ├── shopify/                               # sync.py, publish.py
│   ├── vondera/                               # sync.py, publish_mcp.py
│   ├── wordpress/                             # adapter.py (sync, snapshot, publish, undo)
│   ├── salla/                                 # sync.py, publish.py
│   ├── zid/                                   # sync.py, publish.py
│   └── custom/                                # sync_freecrawl.py (needs your own FreeCrawl-compatible service), package_fallback.py
└── scripts/
    ├── sync_skills_to_pg.py                   # Syncs Markdown skills to PostgreSQL with paid-tool guardrails
    └── offboard_site.py                       # Clean tenant offboarding & credential/data purge

```

---

## Platform Adapter Matrix

> Only **WordPress** is wired into the worker today (`adapters/registry.py`). The other rows are standalone stubs that are not called by any workflow and have no rollback yet.

| Platform | Sync Source (`sync*.py`) | Publish Target (`publish*.py`) | Rollback Support |
| --- | --- | --- | --- |
| **Shopify** | Storefront / Admin API (`shopify/sync.py`) | Admin API (`shopify/publish.py`) | Pre-publish snapshot (`snapshot_rollback.py`) |
| **Vondera** | Store sync (`vondera/sync.py`) | MCP / API (`vondera/publish_mcp.py`) | Pre-publish snapshot (`snapshot_rollback.py`) |
| **WordPress / WooCommerce** | REST API (`wordpress/adapter.py`) | REST API (`wordpress/adapter.py`) | Pre-publish snapshot (`snapshot_rollback.py`) |
| **Salla** | Merchant API (`salla/sync.py`) | Merchant API (`salla/publish.py`) | Pre-publish snapshot (`snapshot_rollback.py`) |
| **Zid** | Merchant API (`zid/sync.py`) | Merchant API (`zid/publish.py`) | Pre-publish snapshot (`snapshot_rollback.py`) |
| **Custom / Read-Only** | External FreeCrawl-compatible service (`custom/sync_freecrawl.py`; not in docker-compose) | Copy-ready package (`custom/package_fallback.py`) | N/A (manual operator apply) |

---

## Deployment & Setup

### 1. Configure Environment

```bash
cp infra/.env.example infra/.env

```

Populate all required secrets and domains in `infra/.env` (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `N8N_ENCRYPTION_KEY`, `SEARXNG_SECRET`, `DOMAIN_N8N`, `DOMAIN_PREVIEW`, `ACME_EMAIL`, Telegram bot token, and Google API credentials).

### 2. Launch Infrastructure

```bash
cd infra
docker compose --env-file .env up -d

```

### 3. Database

On first boot, Compose loads the schema and alert profiles and creates the non-superuser `seo_app` role. No manual step is needed. These init files do not re-run on an existing volume.

### Worker and site sync

Compose builds an internal `worker` service. Set `WORKER_TOKEN` in `infra/.env`. In n8n, create a Header Auth credential named `Worker Auth` (name `Authorization`, value `Bearer <WORKER_TOKEN>`) for workflow 02.

Sync currently works for WordPress posts and pages only. Store credentials at onboarding as `{"app_user": "...", "app_password": "..."}`. Snapshot, publish and undo are not built yet. Run tests with `pip install -r requirements-dev.txt && pytest`.

### 4. Sync Agent Skills to PostgreSQL

```bash
pip install -r requirements.txt
set -a; source infra/.env; set +a
python3 scripts/sync_skills_to_pg.py

```

`sync_skills_to_pg.py` validates YAML frontmatter, normalizes third-party `SKILL.md` files, appends an override note to skills that mention paid SEO tools, and upserts all skills into the `agent_skills` table.

### 5. Import & Wire n8n Workflows

1. Open `https://$DOMAIN_N8N` and import all 11 JSON files from `n8n-workflows/`.
2. Bind PostgreSQL, Telegram, Google Docs, and Google Search Console credentials in n8n.
3. Set `99_global_error_handler.json` as the global error workflow in n8n settings.
4. Activate workflows `01` through `10` and run `01_add_provision_site.json` to onboard your first tenant.

---

## Operations & Maintenance

* **Update Skills:** Edit or add `.md` files in `skills/` and re-run `python3 scripts/sync_skills_to_pg.py`.
* **Offboard a Tenant:** Run `python3 scripts/offboard_site.py --site-id <uuid>` to revoke credentials and clean tenant records safely.
* **Off-Server Backups:** Schedule `infra/backups/backup-offserver.sh` via cron on the host to ship encrypted PostgreSQL dumps off-box.

## Internal API Endpoints Not Yet Used By Any Workflow

These exist and are tested, but no n8n workflow calls them yet. Wire them up deliberately:

| Endpoint | Service | Notes |
|---|---|---|
| `POST /audit/openaeo` | worker | Runs the OpenAEO site check in a sandboxed subprocess (no secrets in its environment, 60 s limit). Accepts **any** public domain, not only registered sites: restrict it before exposing it to untrusted input. |
| `POST /crawl` | extractor | Breadth-first crawl, max 30 pages / depth 2, honours each host's robots.txt, stops after 90 s and sets `timed_out`. |
| `POST /suggest` | extractor | Google/Bing autocomplete. Unofficial endpoints: they can rate-limit or change without notice. |
