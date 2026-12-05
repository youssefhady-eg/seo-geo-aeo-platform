```markdown
# Boost&Rank — Multi-Tenant SEO, GEO & AEO Automation Platform

Self-hosted, multi-tenant **Search Engine Optimization (SEO)**, **Generative Engine Optimization (GEO)**, and **Answer Engine Optimization (AEO)** automation engine built for Docker/Coolify (`2 OCPU / 12 GB ARM64`), orchestrated via **n8n** and backed by **PostgreSQL**.

Built with zero paid SEO SaaS dependencies (no Ahrefs, SEMrush, DataForSEO, or Majestic APIs). Search discovery, crawling, extraction, auditing, content generation, human approval routing, and CMS publishing all run on self-hosted infrastructure and open-source LLM skills.

---

## System Architecture

```mermaid
flowchart TB
    subgraph Edge["1. Ingress & TLS Edge"]
        Caddy["Caddy Reverse Proxy<br/>(Auto HTTPS · DOMAIN_N8N / DOMAIN_PREVIEW)"]
    end

    subgraph Control["2. Orchestration & Control Plane"]
        n8n["n8n Workflow Engine<br/>(WF 01–09 + WF 99 Global Error Handler)"]
        Skills["Skill Loader & Guardrail<br/>(scripts/sync_skills_to_pg.py)"]
    end

    subgraph Data["3. Multi-Tenant Data & Credential Vault"]
        PG[("PostgreSQL<br/>• sites & site_credentials<br/>• agent_skills (SOPs)<br/>• snapshots & audit_logs<br/>• alert_profiles")]
    end

    subgraph Intel["4. Open-Source Crawl, SERP & Telemetry"]
        SearXNG["SearXNG<br/>(SERP & GEO Citation Probing)"]
        FreeCrawl["FreeCrawl<br/>(Site-Wide Crawl)"]
        Extractor["Content Extractor & WebP Pipeline<br/>(adapters/shared/*)"]
        GoogleAPIs["PageSpeed Insights v5<br/>& GSC URL Inspection"]
    end

    subgraph HITL["5. Human-in-the-Loop & Ops"]
        GDocs["Google Docs<br/>(Editorial Draft Review)"]
        Telegram["Telegram Bot<br/>(Inline Approvals · Alerts · RBAC Site Brain Chat)"]
        Backup["Off-Server Backup<br/>(infra/backups/backup-offserver.sh)"]
    end

    subgraph Targets["6. Storefront & CMS Adapters"]
        Shopify["Shopify<br/>(Admin & Storefront API)"]
        Vondera["Vondera<br/>(Store Sync & MCP Publish)"]
        WP["WordPress / WooCommerce<br/>(REST API)"]
        SallaZid["Salla & Zid<br/>(Merchant APIs)"]
        Custom["Custom / Read-Only<br/>(FreeCrawl + Copy-Ready Package)"]
    end

    Caddy --> n8n
    Skills -->|Validates & Upserts SOPs| PG
    n8n <-->|State, Vault & Skills| PG
    PG -.-> Backup

    n8n --> SearXNG
    n8n --> FreeCrawl
    n8n --> Extractor
    n8n --> GoogleAPIs

    n8n <--> GDocs
    n8n <--> Telegram

    n8n --> Shopify
    n8n --> Vondera
    n8n --> WP
    n8n --> SallaZid
    n8n --> Custom

```

### Architectural Guarantees

* **Strict Multi-Tenant Isolation:** Every site record, encrypted credential, snapshot, and Telegram chat session is scoped by `site_id` in PostgreSQL.
* **Open-Source Enforcement:** `scripts/sync_skills_to_pg.py` validates YAML frontmatter, normalizes third-party `SKILL.md` imports, and blocks paid SEO tool dependencies before upserting into `agent_skills`.
* **Safe Publishing & Rollback:** Write-capable adapters capture pre-publish state via `adapters/shared/snapshot_rollback.py` before mutating live store pages; read-only sites fall back cleanly to copy-ready packages (`adapters/custom/package_fallback.py`).
* **ARM64 Resource Discipline:** Configured for `2 OCPU / 12 GB RAM` with n8n execution pruning (`EXECUTIONS_DATA_PRUNE`) and lightweight Python adapters.

---

## Workflow Inventory (`n8n-workflows/`)

| ID | Workflow File | Trigger / Cadence | Primary Responsibility |
| --- | --- | --- | --- |
| **01** | `01_add_provision_site.json` | Webhook / Manual | Onboards a new tenant, encrypts credentials into `site_credentials`, and seeds baseline config |
| **02** | `02_sync_site_brain.json` | Scheduled / On-Demand | Syncs catalog, pages, and site context into PostgreSQL for downstream generation and chat |
| **03** | `03_weekly_audit_cwv_geo_aeo.json` | Weekly Cron | Runs technical crawl, Core Web Vitals (PSI v5), AEO answer-block, and GEO citation readiness audits |
| **04** | `04_daily_alerts_site_guard.json` | Daily Cron | Checks uptime, GSC indexing status, and traffic/ranking anomalies against `alert_profiles` |
| **05** | `05_monthly_client_report.json` | Monthly Cron | Compiles tenant-level SEO, GEO, AEO, and CWV performance summaries |
| **06** | `06_high_volume_blog_pipeline.json` | Scheduled / Queue | Keyword clustering -> brief -> Arabic/English draft -> Google Docs -> Telegram approval -> CMS publish |
| **07** | `07_research_calendar_decay.json` | Weekly Cron | Detects content decay from GSC metrics and queues refresh topics into the editorial calendar |
| **08** | `08_onpage_pdp_meta_refresh.json` | Scheduled / Batch | Refreshes e-commerce PDP titles, meta descriptions, and structured data using CTR & CRO skills |
| **09** | `09_telegram_site_brain_chat.json` | Telegram Webhook | Role-based (RBAC) conversational assistant scoped strictly to the authorized tenant's Site Brain |
| **99** | `99_global_error_handler.json` | n8n Error Trigger | Captures execution failures across all workflows and dispatches structured alerts to Telegram |

---

## Platform Adapter Matrix (`adapters/`)

| Platform | Sync Module | Publish Module | Media & Rollback |
| --- | --- | --- | --- |
| **Shopify** | `adapters/shopify/sync.py` | `adapters/shopify/publish.py` | `webp_media.py` + `snapshot_rollback.py` |
| **Vondera** | `adapters/vondera/sync.py` | `adapters/vondera/publish_mcp.py` | `webp_media.py` + `snapshot_rollback.py` |
| **WordPress / Woo** | `adapters/wordpress/sync.py` | `adapters/wordpress/publish.py` | `webp_media.py` + `snapshot_rollback.py` |
| **Salla** | `adapters/salla/sync.py` | `adapters/salla/publish.py` | `webp_media.py` + `snapshot_rollback.py` |
| **Zid** | `adapters/zid/sync.py` | `adapters/zid/publish.py` | `webp_media.py` + `snapshot_rollback.py` |
| **Custom / Read-Only** | `adapters/custom/sync_freecrawl.py` | `adapters/custom/package_fallback.py` | Generates operator-ready HTML/JSON-LD bundle |

Shared utilities in `adapters/shared/`:

* `extractor_client.py` — Clean HTML/article extraction for competitor and SERP analysis
* `gsc_url_inspection.py` — Google Search Console URL Inspection API wrapper
* `snapshot_rollback.py` — Pre-mutation snapshot capture and rollback restoration
* `webp_media.py` — Automated image conversion and compression to WebP

---

## Skill Library (`skills/`)

| Skill File | Optimization Target |
| --- | --- |
| `skill_seo_keyword_cluster.md` | Search intent grouping, pillar/cluster mapping, and cannibalization prevention |
| `skill_aeo_answer_blocks.md` | Direct-answer lead blocks, Q&A formatting, and `FAQPage` schema readiness |
| `skill_geo_citation_readiness.md` | Entity clarity, verifiable statistics, and quotable definitions for LLM synthesis |
| `skill_ar_native_editorial.md` | Native Arabic editorial voice, dialect/MSA balance, and RTL formatting rules |
| `skill_ctr_snippet_rewriter.md` | High-CTR title tag and meta description rewrites driven by GSC impression/click gaps |
| `skill_ecommerce_pdp_cro.md` | Product page copy structure balancing search intent with conversion triggers |

---

## Quick Start & Deployment

### 1. Configure Environment Variables

```bash
cp infra/.env.example infra/.env

```

Fill in all required values in `infra/.env`:

* **Database & n8n:** `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `N8N_ENCRYPTION_KEY`, `N8N_HOST`, `WEBHOOK_URL`, `GENERIC_TIMEZONE`
* **Search & Edge:** `SEARXNG_SECRET`, `DOMAIN_N8N`, `DOMAIN_PREVIEW`, `ACME_EMAIL`
* **Integrations:** Telegram bot token/chat IDs and Google API service/OAuth credentials

### 2. Start the Docker Stack

```bash
cd infra
docker compose --env-file .env up -d

```

### 3. Apply Database Schema & Alert Profiles

```bash
docker exec -i $(docker compose ps -q postgres) psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < ../db/schema.sql
docker exec -i $(docker compose ps -q postgres) psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < ../db/seed_alert_profiles.sql

```

### 4. Sync Markdown Skills into PostgreSQL

```bash
cd ..
python3 scripts/sync_skills_to_pg.py

```

### 5. Wire & Activate n8n Workflows

1. Log into `https://$DOMAIN_N8N` and import all 10 JSON files from `n8n-workflows/`.
2. Connect your PostgreSQL, Telegram, Google Docs, and Google Search Console credentials.
3. Assign `99_global_error_handler.json` as the **Error Workflow** in n8n settings.
4. Activate workflows `01`–`09` and trigger `01_add_provision_site.json` to provision your first site.

---

## Operations & Maintenance

| Task | Command / Action |
| --- | --- |
| **Sync updated or new skills** | `python3 scripts/sync_skills_to_pg.py` |
| **Offboard a tenant cleanly** | `python3 scripts/offboard_site.py --site-id <uuid>` |
| **Run off-server DB backup** | `bash infra/backups/backup-offserver.sh` (schedule via host cron) |
| **Validate Compose config** | `docker compose -f infra/docker-compose.yml --env-file infra/.env config` |

```