# Boost&Rank — Multi-Tenant SEO, GEO & AEO Automation Platform

> **Status: early scaffold, not production ready.** Drafting, Google Docs, approvals, publishing from workflows, rollback, alert rules and reports are not built yet. The sections below describe the target design.
>
> n8n setup: in the "PostgreSQL Site Brain" credential use user `seo_app` with `APP_DB_PASSWORD`. Create a Header Auth credential for the webhooks, a Query Auth credential (name `key`) for PageSpeed, and put your admin chat ID in workflow 99.

Self-hosted, multi-tenant **Search Engine Optimization (SEO)**, **Generative Engine Optimization (GEO)**, and **Answer Engine Optimization (AEO)** automation engine built for Docker/Coolify (`2 OCPU / 12 GB ARM64`), orchestrated via **n8n** and backed by **PostgreSQL**.

Zero paid SEO SaaS dependencies (no Ahrefs, SEMrush, DataForSEO, or Majestic APIs). All search discovery, crawling, extraction, auditing, content generation, approval routing, and CMS publishing run on self-hosted services and open-source LLM skills.

---

## System Architecture

```mermaid
flowchart TB
  subgraph INBOUND["Inbound triggers"]
    TGUSER["Telegram users"]:::ext
    CRON["n8n Cron + Webhooks<br/>provision-site · sync-site-brain · run-audit-report · research-calendar · onpage-optimize"]:::ext
  end

  subgraph N8N["n8n :5678 — workflows 01–10, 99"]
    WF01["01 Provision Site"]:::wf
    WF02["02 Sync Site Brain"]:::wf
    WF03["03 Weekly CWV / GEO / AEO Audit"]:::wf
    WF04["04 Daily Alerts / Site Guard"]:::wf
    WF05["05 Monthly Client Report"]:::wf
    WF06["06 Blog Pipeline"]:::wf
    WF07["07 Research / Calendar / Decay"]:::wf
    WF08["08 On-Page / PDP Refresh"]:::wf
    WF09["09 Telegram Chat / Approvals / Site Brain Q&A"]:::wf
    WF10["10 Reconcile Stuck Items"]:::wf
    WF99["99 Global Error Handler"]:::wf
  end

  subgraph WORKER["seo_worker :8000 (worker/)"]
    APP["app.py FastAPI routes"]:::live
    CORR["correlate.py<br/>unified score · GEO readiness · keyword→page · rules 3/4 stubs"]:::live
    AUD["audit.py run_aeo_audit"]:::live
    BOT["bot_check.py"]:::live
    LLMS["llms_txt.py"]:::live
    SAFE["safe_http.py"]:::live
    URLS["urls.py"]:::live
    SUBDOM["subdomains.py (LIVE)"]:::live
    CRO["cro_audit.py (Pillow vision)"]:::live
    KR["keyword_research.py"]:::live
    SC["search_connectors.py"]:::live
    ORCH["llm_orchestrator.py"]:::live
    STORE["store.py vault · snapshots · site_brain"]:::live
    IDX["indexnow.py"]:::live
  end

  subgraph ADAPTERS["adapters/"]
    REG["registry.py — 6 adapters wired"]:::live
    BASE["base.py Adapter ABC"]:::live
    ADPS["custom · shopify · vondera · wordpress · salla · zid<br/>adapter.py + sync*/publish* modules"]:::live
    EXTC["shared/extractor_client.py<br/>:8000 /extract /crawl /suggest"]:::live
    OAEO["shared/openaeo_site_check.py<br/>stdlib script, own SSRF guard"]:::live
    DEAD1["shared/gsc_url_inspection.py — DEAD (not imported)"]:::dead
    DEAD2["shared/snapshot_rollback.py — DEAD (use worker/store.py)"]:::dead
    DEAD3["shared/webp_media.py — DEAD (not imported)"]:::dead
  end

  subgraph SUBSYS["subprocess / CLI"]
    OAEPROC["python3 openaeo_site_check.py"]:::sub
  end

  subgraph DATA["PostgreSQL"]
    BRAIN[("seo_brain")]:::db
    N8NDB[("n8n DB (internal state)")]:::db
    SNAP[("site_audit_snapshots<br/>append-only live audit evidence")]:::db
    VIEWS["views: v_site_health_signals<br/>v_site_geo_readiness · v_site_search_readiness"]:::db
  end

  subgraph SVC["External services"]
    SEARX["SearXNG :8080"]:::ext
    PSI["PageSpeed Insights v5"]:::ext
    GOOG["GSC / GA4 / Bing APIs"]:::ext
    LLMAPI["OpenRouter"]:::ext
    CMS["Storefronts / CMS"]:::ext
    TGA["Telegram Bot API"]:::ext
  end

  TGUSER --> WF09
  CRON --> WF01 & WF02 & WF03 & WF04 & WF05 & WF06 & WF07 & WF10

  WF01 & WF02 & WF03 & WF04 & WF05 & WF06 & WF07 & WF08 & WF09 & WF10 & WF99 --> N8NDB

  WF01 -->|"worker /credentials"| APP
  WF02 -->|"worker /sync"| APP
  WF03 -->|"worker /audit/aeo · /llm/complete · /sync/search-metrics"| APP
  WF03 -->|"PSI runPagespeed"| PSI
  WF03 -->|"helpers.httpRequest /search"| SEARX
  WF04 -->|"worker /audit/bot-access · /sync/search-metrics"| APP
  WF06 -->|"worker /llm/complete · /validate-schema"| APP
  WF07 -->|"worker /llm/complete · /research/keywords"| APP
  WF07 -->|"extractor /extract"| EXTC
  WF07 --> SEARX
  WF08 -->|"worker /llm/complete · /validate-schema"| APP
  WF09 -->|"worker /publish · /undo · /audit/openaeo · /audit/cro-ux · /discover-subdomains · /llm/complete"| APP
  WF09 -.->|"webhooks provision-site / sync-site-brain"| WF01
  WF09 -.-> WF02
  WF10 -->|"worker /reconcile"| APP
  WF99 --> TGA

  WF01 & WF02 & WF03 & WF04 & WF05 & WF06 & WF07 & WF08 & WF09 & WF10 & WF99 --> BRAIN
  WF03 & WF04 & WF05 & WF06 & WF07 & WF08 & WF09 & WF10 & WF99 --> TGA

  APP --> STORE
  APP --> CORR
  APP --> AUD
  APP --> BOT
  APP --> LLMS
  APP --> SUBDOM
  APP --> CRO
  APP --> KR
  APP --> SC
  APP --> ORCH
  APP --> IDX
  APP --> REG
  APP -->|"imports valid_domain"| OAEO
  APP -->|"subprocess"| OAEPROC
  OAEPROC --> OAEO
  APP -->|"imports _resolve_public"| EXTC
  APP -->|"/site/health · /site/audit/latest · /keywords/map-existing"| CORR
  CORR -->|"INSERT snapshot (try/except, non-destructive)"| SNAP
  CORR -->|"SELECT"| VIEWS
  SNAP --> BRAIN
  VIEWS -.->|"reads base tables"| BRAIN
  REG --> BASE
  REG --> ADPS
  ADPS -->|"custom adapter imports safe_http"| SAFE
  ADPS --> CMS
  AUD --> SAFE
  BOT --> SAFE
  SUBDOM --> SAFE
  CRO --> SAFE
  KR --> SAFE
  KR --> SEARX
  SAFE -->|"imports _resolve_public"| EXTC
  SAFE --> URLS
  SC --> GOOG
  ORCH --> LLMAPI
  ORCH -->|"store.transaction"| STORE
  STORE --> BRAIN

  classDef live fill:#1f6f43,color:#fff,stroke:#0d3b22
  classDef wf fill:#1f3a6f,color:#fff,stroke:#102040
  classDef db fill:#5a3b1f,color:#fff,stroke:#2e1d0e
  classDef ext fill:#4a4a4a,color:#fff,stroke:#222
  classDef sub fill:#3d5a5a,color:#fff,stroke:#1c2b2b
  classDef dead fill:#7a1f1f,color:#fff,stroke:#3b0d0d,stroke-dasharray: 5 5
```

### Core Components

| Layer | Technology | Role |
| --- | --- | --- |
| **Orchestration** | `n8n` | Executes workflows `01` through `10` plus `99_global_error_handler.json` |
| **Database & State** | `PostgreSQL` | Multi-tenant site registry, encrypted `site_credentials`, snapshots, audit logs, and `agent_skills` |
| **SERP & AI Citation Discovery** | `SearXNG` | Self-hosted meta-search for keyword clustering, SERP checks, and GEO citation probing |
| **Crawling & Extraction** | Python Extractor (`/extract`, `/crawl`, `/suggest`) | Guarded page extraction, small robots-aware crawls (max 30 pages) and keyword autocomplete. WebP media conversion is **not wired** (`adapters/shared/webp_media.py` is DEAD). |
| **Performance & Indexing** | `PageSpeed Insights v5` + `worker/search_connectors.py` | Core Web Vitals (PSI lab + CrUX field) and GSC/GA4/Bing daily metrics via `worker/search_connectors.py`. The GSC URL Inspection helper (`adapters/shared/gsc_url_inspection.py`) is DEAD (not wired). |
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
│   │   ├── extractor_client.py                # Extractor service (FastAPI /extract, /crawl, /suggest); exposes _resolve_public used by worker/safe_http.py
│   │   ├── openaeo_site_check.py              # OpenAEO readiness audit script (stdlib-only, run as subprocess by /audit/openaeo)
│   │   ├── gsc_url_inspection.py              # DEAD — not imported anywhere (IndexNow lives in worker/indexnow.py)
│   │   ├── snapshot_rollback.py               # DEAD — real snapshot/rollback is worker/store.py + pre_edit_snapshot
│   │   └── webp_media.py                      # DEAD — not imported anywhere (Pillow is used by worker/cro_audit.py vision)
│   ├── shopify/                               # sync.py, publish.py
│   ├── vondera/                               # sync.py, publish_mcp.py
│   ├── wordpress/                             # adapter.py (sync, snapshot, publish, undo)
│   ├── salla/                                 # sync.py, publish.py
│   ├── zid/                                   # sync.py, publish.py
│   └── custom/                                # sync_freecrawl.py (needs your own FreeCrawl-compatible service), package_fallback.py
├── worker/
│   ├── correlate.py                           # Batch 7: unified site health score, GEO readiness join, keyword→page mapping, GSC/GA4 readiness stubs
│   ├── subdomains.py                          # LIVE — POST /discover-subdomains (WF 09)
│   └── ...                                    # app.py, audit.py, safe_http.py, store.py, search_connectors.py, llm_orchestrator.py, cro_audit.py
└── scripts/
    ├── sync_skills_to_pg.py                   # Syncs Markdown skills to PostgreSQL with paid-tool guardrails
    └── offboard_site.py                       # Clean tenant offboarding & credential/data purge

```

---

## Platform Adapter Matrix

> **All six adapters are wired into the worker** via `adapters/registry.py` (`ADAPTERS`: wordpress, custom, shopify, vondera, salla, zid); each adapter instantiates its live `sync*`/`publish*` modules. Rollback is implemented in `worker/store.py` (`pre_edit_snapshot`, `/rollback`/`/undo`) — `adapters/shared/snapshot_rollback.py` is DEAD code.

| Platform | Sync Source (`sync*.py`) | Publish Target (`publish*.py`) | Rollback Support |
| --- | --- | --- | --- |
| **Shopify** | Storefront / Admin API (`shopify/sync.py`) | Admin API (`shopify/publish.py`) | `pre_edit_snapshot` via `worker/store.py` |
| **Vondera** | Store sync (`vondera/sync.py`) | MCP / API (`vondera/publish_mcp.py`) | `pre_edit_snapshot` via `worker/store.py` |
| **WordPress / WooCommerce** | REST API (`wordpress/adapter.py`) | REST API (`wordpress/adapter.py`) | `pre_edit_snapshot` via `worker/store.py` |
| **Salla** | Merchant API (`salla/sync.py`) | Merchant API (`salla/publish.py`) | `pre_edit_snapshot` via `worker/store.py` |
| **Zid** | Merchant API (`zid/sync.py`) | Merchant API (`zid/publish.py`) | `pre_edit_snapshot` via `worker/store.py` |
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

All six adapters (wordpress, custom, shopify, vondera, salla, zid) are wired via `adapters/registry.py` with live sync, snapshot, publish and undo (`worker/store.py` + `pre_edit_snapshot`). Run tests with `pip install -r requirements-dev.txt && pytest`.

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
| `POST /audit/openaeo` | worker | Runs the OpenAEO site check in a sandboxed subprocess (no secrets in its environment, 60 s limit). Called by WF 09 `/audit`; persists an append-only `site_audit_snapshots` row for registered sites (Batch 7). Accepts **any** public domain, not only registered sites: restrict it before exposing it to untrusted input. |
| `POST /site/health` · `GET /site/audit/latest` · `POST /keywords/map-existing` | worker | Batch 7 correlation layer (`worker/correlate.py`): unified score, latest snapshots, keyword→page mapping. Not wired into workflows yet. |
| `POST /crawl` | extractor | Breadth-first crawl, max 30 pages / depth 2, honours each host's robots.txt, stops after 90 s and sets `timed_out`. |
| `POST /suggest` | extractor | Google/Bing autocomplete. Unofficial endpoints: they can rate-limit or change without notice. |
