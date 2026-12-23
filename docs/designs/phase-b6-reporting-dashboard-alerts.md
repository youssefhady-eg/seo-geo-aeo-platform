# Phase B #6 — Reporting, Dashboard & Alerts Design Specification

- **Status:** Approved — Implementing Phase B #6 (see §11.1 for approved decisions)
- **Owner:** Elephant Architect (`seo-geo-aeo-platform`)
- **Base:** Clean `main` at `HEAD` `a44800f` (`feat(geo,phase-b5): add LLM-assisted GEO citation probes`)
- **Prior Specs:**
  - [batch-11.1-hardening.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/batch-11.1-hardening.md)
  - [phase-b1-data-provenance-quota.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b1-data-provenance-quota.md)
  - [phase-b2-backlink-index.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b2-backlink-index.md)
  - [phase-b3-visibility-rank.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b3-visibility-rank.md)
  - [phase-b4-rendering-accessibility-rum.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b4-rendering-accessibility-rum.md)
  - [phase-b5-geo-citation-probes.md](file:///c:/Users/Youssef%20Hady/Desktop/Youssef/Projects/Automations/Boost%26Rank/seo-geo-aeo-platform/docs/designs/phase-b5-geo-citation-probes.md)
- **Baseline:** 23 stdlib unittest suites (339 run / 63 skipped / 0 failed); 4 active Node workflow harnesses (32/32); `seo_worker`, `seo_n8n`, `seo_postgres`, `seo_caddy`, `seo_crawl4ai`, `seo_searxng`, `seo_extractor` healthy.
- **Referenced Hard Guardrails (inline):**
  - **Guardrail #1:** NEVER print, log, echo, or expose Telegram tokens, API keys, `VAULT_KEY`, `WORKER_TOKEN`, `.env` values, or decrypted n8n credentials.
  - **Guardrail #4:** Zero hardcoded real client domains, aliases, brand names, or prices in `worker/` or `tests/`. Use synthetic fixtures (`example.test`, synthetic UUIDs). Avoid bare `boostrank` outside the exact allowlisted column/identifier `boostrank_authority` (use `Boost&Rank Authority` in prose).
  - **Guardrail #5:** Do NOT mutate existing live client rows in Postgres. Never delete real `tg:*` dedupe rows.
  - **Guardrail #6:** Do NOT send Telegram messages from `seo_worker` or during validation/unit tests.
  - **Guardrail #7:** Do NOT edit `infra/docker-compose.yml`, `infra/.env`, `infra/Caddyfile`, `cloudflared`, or `db/migrations/*` until explicitly approved for this batch.
  - **Guardrail #8:** Preserve deterministic guarantees: measured data only (never LLM invention); strict PSI Lab vs CrUX Field vs First-Party RUM separation; raw-HTML AEO findings preserved even when rendered DOM adds data; never overwrite raw `site_brain_items` columns; zero invisible BiDi chars inside Telegram `<code>` (preserve LRI/PDI outside `<code>`); balanced Telegram HTML `<= 3900` chars per chunk.
  - **Guardrail #9 & #10:** No paid data APIs. The LLM API is the only paid external dependency allowed. Free proprietary services (Clarity, GSC, GA4, Bing Webmaster Tools, PSI/CrUX) are allowed pragmatically.
  - **Guardrail #11:** No heavyweight self-hosted platforms (no GrowthBook, PostHog self-host, OpenReplay, Perplexica/Ollama, self-hosted Lighthouse farms, Novexity, CAPTCHA-solving services, free proxy pools, Grafana, Metabase, or heavy SPA/BI build chains).
  - **Guardrail #12:** No CAPTCHA bypassing.

---

## 1. Executive Summary, Scope & Explicit Non-Goals

Phase B #1–B #5 built the measured data foundation across provenance/quotas (`019`), focused first-party backlinks (`020`), GSC + SearXNG visibility (`021`), JS rendering queue + vendored `axe-core` + Clarity config + first-party RUM (`022`), and LLM-assisted GEO citation probes (`023`). Those subsystems currently expose separate per-domain read endpoints.

**Phase B #6** adds a lean, multi-tenant, **read-only reporting, trend snapshot, and deterministic alerting layer** over those existing measured sources:
1. **Unified site report aggregation (`worker/reporting/aggregator.py`):** composes a single versioned report (`report_v1`) across all 8 measured domains with explicit `source_key`, `reliability_label` (`authoritative` | `proxy` | `unverified`), `measured_at`, and `caveat` per section — never fabricating missing values.
2. **Historical snapshots & deterministic trends (`report_snapshots`, `report_trend_points`):** append/upsert daily, weekly, or manual snapshots and verified numeric trend points (`authoritative` and `proxy` only — never `unverified` rows). Deltas compare the latest real observation to the most recent real observation at or before `latest_date - window_days` inside a bounded lookback window; missing baselines return `trend_status: "insufficient_history"` and `delta: null`.
3. **Deterministic rule-based alert engine (`worker/alerts/`):** evaluates per-site and tenant-scoped rules over verified metrics (plus 3 explicitly allowlisted operational failure/gap metrics that allow `allow_unverified=TRUE`) with full lifecycle state transitions (`open`, `acknowledged`, `snoozed`, `resolved`), cooldowns, deduplication, and zero LLM involvement.
4. **Governed delivery & lean dashboard:** API/CLI-first (`dry_run=True` default). Telegram delivery stays opt-in, approval-gated, quiet-hours-aware, rate-limited, and behind a global kill-switch (`ALERT_TELEGRAM_LIVE_SEND_ENABLED=false`). Includes a clear architectural recommendation for a zero-JS, self-contained, authenticated HTML view (`GET /reports/site/{site_id}/dashboard.html`) behind `require_token` + RBAC (never exposed on Caddy's public `:8080` tunnel), with Option 2 (API + Telegram preview only) offered cleanly in Open Question #2.

### 1.1 Explicit Non-Goals (Out of Scope for Phase B #6)
- **Zero new data sources or crawlers:** migration `024` inserts **zero** rows into `data_sources`.
- **Zero LLM alert decisions:** `worker/reporting/` and `worker/alerts/` must **never** import `worker.llm_orchestrator` or call any LLM endpoint.
- **Zero paid monitoring/analytics/alerting APIs** (no PagerDuty, Datadog, Sentry, Slack Enterprise, Ahrefs, Semrush).
- **Zero heavy BI/frontend build chains** (no Grafana, Metabase, React, Next.js, Vite, Tailwind build step).
- **Zero unauthenticated public dashboard/report exposure** on Caddy (`:8080` tunnel listener or `{$DOMAIN_N8N}`) and zero n8n editor exposure.
- **Zero modification to legacy tables/workflows/weights:** `alert_profiles`, `alert_log`, `geo_citation_checks`, `weekly_audit_reports`, `technical_seo_plans`, `site_audit_snapshots`, `worker/correlate.py` `WEIGHTS`, WF04 (`04_daily_alerts_site_guard.json`), and WF05 (`05_monthly_client_report.json`) remain completely untouched.
- **Zero live Telegram sends from `seo_worker`:** `seo_worker` does not hold `TELEGRAM_BOT_TOKEN` and never calls `api.telegram.org`.
- **Zero new Telegram slash commands** (no `/alerts` or `/dashboard` command) and **zero changes to `worker/bot/models.py:ALLOWED_WORKER_PATHS`** in this batch.
- **Zero new n8n workflow** (`WF11`) created in this batch — proposed only as an optional future step in §7.3.
- **Zero edits to `infra/.env`, `infra/Caddyfile`, or `cloudflared`.**

---

## 2. Current State Audit (`HEAD` `a44800f`) & Reuse Matrix

| Existing Asset | Current Role / Contract | How Phase B #6 Reuses It |
|---|---|---|
| `sites`, `tenants`, `users`, `user_site_access` (`db/schema.sql`, `015`) | Multi-tenant RBAC; `users.role IN ('owner','admin','editor','viewer')`, `users.is_platform_admin`. | Strict tenant/site isolation via a **new metadata-only helper** `load_site_meta(...)` (never calls `store.load_site()`, avoiding `VAULT_KEY` decryption!). |
| `v_site_health_signals`, `v_site_geo_readiness`, `v_site_search_readiness` (`016`), `worker/correlate.py:score_health` | Unified health score (`WEIGHTS`: `crawl_aeo: 25, speed_cwv: 30, schema: 20, geo_discovery: 25`), P0/P1/P2 counts, Lab/CrUX evidence from `plan_evidence`, `weekly_audit_reports`, `site_audit_snapshots`, `cro_ux_audits`. | Read-only SQL query against `v_site_health_signals` (plus `weekly_audit_reports.findings.cwv` fallback for raw Lab/CrUX metrics) fed into pure **`correlate.score_health(sig)`** — **`WEIGHTS` untouched**, and **zero** transitive call to `store.load_site()` / `VAULT_KEY`! |
| `site_brain_items` (`db/schema.sql`, `019`) | Raw `title`, `meta_description`, `body_text`, `json_ld` plus Phase B #1 `rendered_*`, `content_source`, `rendered_at`. | Read-only aggregate counts (raw vs rendered kept strictly separate). Zero writes. |
| `weekly_audit_reports`, `technical_seo_plans`, `site_audit_snapshots`, `cro_ux_audits`, `search_cwv_metrics` | Raw-HTML AEO findings, technical P0/P1/P2 plans, Lab/CrUX CWV, CRO/UX audits. | Read-only latest values; raw-HTML AEO findings preserved verbatim even when rendered DOM exists. |
| `worker/provenance.py` (`019`) | `get_site_provenance_summary(site_id, *, tenant_id=None, conn=None)` returning `{"open_gaps", "latest_fetches", "rendered_items_count"}`; `prune_expired_records(*, batch_limit=5000, conn=None)`. **`data_gaps` column is `message` (not `summary`).** | Read-only provenance/gap counts per section + operational metrics; append 4 unconditional `SAVEPOINT`-wrapped prune ops to `prune_expired_records`. |
| `domain_metrics`, `link_sources`, `backlink_edges` (`020`) | `boostrank_authority` (`[proxy]`), `authority_status`, referring domains, active/lost/broken backlinks. | Direct read-only query in `aggregator.py` scoped by `(site_id, tenant_id)`. |
| `worker/visibility/reporting.py:get_visibility_summary` (`021`) | Strictly separated `gsc` (`[authoritative]`) and `searxng_proxy` (`[proxy]`). | Direct call `reporting.get_visibility_summary(sid, tid, days=days, conn=conn)`. |
| `worker/rendering/queue.py:get_render_summary`, `worker/rendering/accessibility.py:get_accessibility_summary`, `worker/telemetry/rum.py:get_rum_summary` & `get_site_telemetry_config` (`022`) | Render queue counts (`proxy`), `axe-core` partial WCAG violations (`proxy`), Clarity config/install status (`proxy`; **NOTE: `get_site_telemetry_config` also returns `rum_write_key`**), first-party RUM p75 LCP/INP/CLS/TTFB (`authoritative`). | Direct read-only calls scoped by `(sid, tid, conn=conn)`. **`aggregator.py` MUST apply a strict allowlist projection on `get_site_telemetry_config` copying ONLY `clarity_enabled`, `clarity_project_id`, `clarity_consent_required`, `clarity_install_status`, `clarity_verified_at`, and boolean `rum_enabled` — NEVER `rum_write_key` or `rum_allowed_origins`.** |
| `worker/geo/reporting.py:get_geo_probe_summary` (`023`) | Branded vs non-branded LLM-assisted GEO probe counts/rates (`proxy`). | Direct call `reporting.get_geo_probe_summary(sid, tid, days=days, conn=conn)`. |
| `alert_profiles`, `alert_log` (`db/schema.sql`, `seed_alert_profiles.sql`) | Legacy WF04 daily site-guard alerts (edge 403 bot blocks, sync errors) with 24h cooldown. | **Completely untouched.** Phase B #6 uses distinct table names (`alert_rules`, `alert_events`, `alert_deliveries`, `report_subscriptions`) — zero collision. |
| `worker/bot/composer.py` & `worker/bot/telegram_fmt.py` | `render_chunks`, `code_chip`, `escape_html`, `chunk_html`. | Reused directly by `worker/reporting/formatters.py` for Telegram preview/delivery chunks (`<= 3900` chars, balanced HTML, zero invisible BiDi in `<code>`, LRI/PDI outside `<code>`). |
| `worker/bot/models.py:ALLOWED_WORKER_PATHS` | Allowlists Telegram-triggerable worker HTTP routes. | All `/reports/*` and `/alerts/*` routes are **excluded**. |
| `seo_worker` container topology (`infra/docker-compose.yml`) | Holds `PG*`, `WORKER_TOKEN`, `VAULT_KEY`, etc. **Intentionally does NOT hold `TELEGRAM_BOT_TOKEN`.** | `seo_worker` formats, validates, and queues `alert_deliveries`; optional future n8n workflow sends approved deliveries using n8n's Telegram credential. |

### 2.1 Security Requirement: Metadata-Only Site Loader (`load_site_meta`)
`worker/store.py:load_site(site_id)` runs `pgp_sym_decrypt(c.encrypted_payload, %s)` using `VAULT_KEY` and omits `site_id` from its returned dict. Phase B #6 modules **must NOT call `store.load_site()`**. Instead, add a tiny helper in `worker/reporting/repo.py`:

```python
def load_site_meta(
    site_id: str,
    *,
    tenant_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return non-secret site metadata ONLY (zero site_credentials / VAULT_KEY access)."""
    # SELECT site_id::text AS site_id, tenant_id::text AS tenant_id, domain,
    #        canonical_host, niche, parent_domain, platform_adapter,
    #        telegram_approval_chat_id, alert_profile_id, report_mode,
    #        en_enabled, ar_enabled, is_active
    # FROM sites
    # WHERE site_id = %s::uuid AND is_active = TRUE
    #   AND (%s::uuid IS NULL OR tenant_id = %s::uuid)
    # LIMIT 1
```

---

## 3. Data Model — Proposed Additive Migration `db/migrations/024_reporting_alerts.sql`

> [!IMPORTANT]
> Requires explicit user approval before creating `db/migrations/024_reporting_alerts.sql` or adding its initdb mount to `infra/docker-compose.yml` (Guardrail #7).

### 3.1 Safety, Idempotency & Naming Rules
- **Additive only:** creates 6 new tables (`CREATE TABLE IF NOT EXISTS`), indexes (`CREATE INDEX IF NOT EXISTS` / `CREATE UNIQUE INDEX IF NOT EXISTS`), grants, and `schema_migration_markers` entry `'024_reporting_alerts'`.
- **Zero collision** with legacy `alert_profiles` and `alert_log`.
- **Zero mutation** of existing tables, views, or live client rows.
- **Zero new `data_sources` rows.**
- **Zero auto-seeded `alert_rules` or `report_subscriptions` rows** for live client sites (default templates are opt-in via explicit API/CLI call only).
- **Double-precision finiteness guard (PG16-safe):** PostgreSQL defines `float8 'NaN' = float8 'NaN'` as `TRUE` and orders `NaN > Infinity`, so `CHECK (col = col)` does **not** reject `NaN` or `±Infinity`. Every numeric `DOUBLE PRECISION` metric/threshold column carries `CHECK (col > '-Infinity'::float8 AND col < 'Infinity'::float8)` (or the nullable variant), which rejects `-Infinity`, `+Infinity`, and `NaN` in one expression.
- **Application-level tenant equality guards:** Because `sites` has no `UNIQUE (tenant_id, site_id)` constraint in `db/schema.sql`, all independent FKs (`tenants`, `sites`, `rule_id`, `event_id`) MUST be enforced by application-level tenant equality checks in every write, evaluation, and state-transition path (never trusting client-supplied `tenant_id` over `load_site_meta(site_id)["tenant_id"]`).

### 3.2 Complete DDL (`db/migrations/024_reporting_alerts.sql`)

```sql
-- Phase B #6: Unified Reporting Snapshots, Trend Points, Deterministic Alerts & Delivery State
-- Idempotent; additive only; zero mutation of existing live client rows; zero new data_sources rows.

-- 1. Historical unified site report snapshots (idempotent per site, UTC date, kind)
CREATE TABLE IF NOT EXISTS report_snapshots (
    snapshot_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    report_date DATE NOT NULL,
    snapshot_kind TEXT NOT NULL CHECK (snapshot_kind IN ('daily', 'weekly', 'manual')),
    report_version TEXT NOT NULL DEFAULT 'report_v1' CHECK (length(report_version) >= 1 AND length(report_version) <= 32),
    overall_status TEXT NOT NULL CHECK (overall_status IN ('complete', 'partial', 'unverified')),
    verified_sections_count INT NOT NULL DEFAULT 0 CHECK (verified_sections_count >= 0),
    unverified_sections_count INT NOT NULL DEFAULT 0 CHECK (unverified_sections_count >= 0),
    open_gaps_count INT NOT NULL DEFAULT 0 CHECK (open_gaps_count >= 0),
    payload_json JSONB NOT NULL CHECK (jsonb_typeof(payload_json) = 'object'),
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
    generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, report_date, snapshot_kind)
);

CREATE INDEX IF NOT EXISTS idx_report_snapshots_site_date
    ON report_snapshots (site_id, report_date DESC, generated_at DESC);
CREATE INDEX IF NOT EXISTS idx_report_snapshots_tenant_site
    ON report_snapshots (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_report_snapshots_generated_at
    ON report_snapshots (generated_at);

-- 2. Verified numeric trend points (authoritative or proxy ONLY; never unverified rows)
CREATE TABLE IF NOT EXISTS report_trend_points (
    point_id BIGSERIAL PRIMARY KEY,
    snapshot_id UUID NULL REFERENCES report_snapshots(snapshot_id) ON DELETE SET NULL,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    report_date DATE NOT NULL,
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    metric_value DOUBLE PRECISION NOT NULL CHECK (metric_value > '-Infinity'::float8 AND metric_value < 'Infinity'::float8),
    source_key TEXT NULL REFERENCES data_sources(source_key),
    reliability_label TEXT NOT NULL CHECK (reliability_label IN ('authoritative', 'proxy')),
    measured_at TIMESTAMPTZ NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (site_id, report_date, metric_key)
);

CREATE INDEX IF NOT EXISTS idx_report_trend_site_metric_date
    ON report_trend_points (site_id, metric_key, report_date DESC);
CREATE INDEX IF NOT EXISTS idx_report_trend_tenant_site
    ON report_trend_points (tenant_id, site_id);
CREATE INDEX IF NOT EXISTS idx_report_trend_recorded_at
    ON report_trend_points (recorded_at);

-- 3. Deterministic rule-based alert definitions (site-scoped or tenant-scoped)
CREATE TABLE IF NOT EXISTS alert_rules (
    rule_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('site', 'tenant')),
    rule_code TEXT NOT NULL CHECK (rule_code ~ '^[a-z0-9][a-z0-9_-]{1,63}$'),
    name TEXT NOT NULL CHECK (length(name) >= 1 AND length(name) <= 120),
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    comparator TEXT NOT NULL CHECK (comparator IN (
        'gt', 'gte', 'lt', 'lte', 'delta_gt', 'delta_lt', 'pct_drop_gt', 'pct_rise_gt', 'count_gte'
    )),
    threshold DOUBLE PRECISION NOT NULL CHECK (threshold > '-Infinity'::float8 AND threshold < 'Infinity'::float8),
    window_days INT NOT NULL DEFAULT 7 CHECK (window_days >= 1 AND window_days <= 90),
    severity TEXT NOT NULL DEFAULT 'warning' CHECK (severity IN ('info', 'warning', 'critical')),
    cooldown_minutes INT NOT NULL DEFAULT 1440 CHECK (cooldown_minutes >= 15 AND cooldown_minutes <= 43200),
    allow_unverified BOOLEAN NOT NULL DEFAULT FALSE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    notify_telegram BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (scope = 'site' AND site_id IS NOT NULL)
        OR (scope = 'tenant' AND site_id IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_rules_site_code
    ON alert_rules (site_id, rule_code)
    WHERE scope = 'site';
CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_rules_tenant_code
    ON alert_rules (tenant_id, rule_code)
    WHERE scope = 'tenant';
CREATE INDEX IF NOT EXISTS idx_alert_rules_tenant_enabled
    ON alert_rules (tenant_id, enabled);
CREATE INDEX IF NOT EXISTS idx_alert_rules_site_enabled
    ON alert_rules (site_id, enabled)
    WHERE site_id IS NOT NULL;

-- 4. Alert lifecycle events (deduped while active)
CREATE TABLE IF NOT EXISTS alert_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    rule_id UUID NOT NULL REFERENCES alert_rules(rule_id) ON DELETE CASCADE,
    dedupe_key TEXT NOT NULL CHECK (length(dedupe_key) = 64),
    metric_key TEXT NOT NULL CHECK (length(metric_key) >= 1 AND length(metric_key) <= 80),
    source_key TEXT NULL REFERENCES data_sources(source_key),
    data_reliability TEXT NOT NULL CHECK (data_reliability IN ('authoritative', 'proxy', 'unverified')),
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'acknowledged', 'resolved', 'snoozed')),
    observed_value DOUBLE PRECISION NULL CHECK (observed_value IS NULL OR (observed_value > '-Infinity'::float8 AND observed_value < 'Infinity'::float8)),
    baseline_value DOUBLE PRECISION NULL CHECK (baseline_value IS NULL OR (baseline_value > '-Infinity'::float8 AND baseline_value < 'Infinity'::float8)),
    delta_value DOUBLE PRECISION NULL CHECK (delta_value IS NULL OR (delta_value > '-Infinity'::float8 AND delta_value < 'Infinity'::float8)),
    threshold DOUBLE PRECISION NOT NULL CHECK (threshold > '-Infinity'::float8 AND threshold < 'Infinity'::float8),
    window_days INT NOT NULL CHECK (window_days >= 1 AND window_days <= 90),
    summary TEXT NOT NULL CHECK (length(summary) >= 1 AND length(summary) <= 500),
    evidence_json JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence_json) = 'object'),
    first_triggered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_triggered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    occurrences INT NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    cooldown_until TIMESTAMPTZ NULL,
    snoozed_until TIMESTAMPTZ NULL,
    acknowledged_at TIMESTAMPTZ NULL,
    acknowledged_by UUID NULL,
    resolved_at TIMESTAMPTZ NULL,
    resolution_note TEXT NULL CHECK (resolution_note IS NULL OR length(resolution_note) <= 300),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_events_active_dedupe
    ON alert_events (site_id, dedupe_key)
    WHERE status IN ('open', 'acknowledged', 'snoozed');
CREATE INDEX IF NOT EXISTS idx_alert_events_site_status_at
    ON alert_events (site_id, status, last_triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_events_tenant_status_at
    ON alert_events (tenant_id, status, last_triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_events_resolved_at
    ON alert_events (resolved_at)
    WHERE status = 'resolved' AND resolved_at IS NOT NULL;

-- 5. Alert delivery queue & suppression audit log (seo_worker never sends Telegram directly)
CREATE TABLE IF NOT EXISTS alert_deliveries (
    delivery_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id UUID NOT NULL REFERENCES alert_events(event_id) ON DELETE CASCADE,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    channel TEXT NOT NULL CHECK (channel IN ('telegram', 'api_log')),
    delivery_mode TEXT NOT NULL CHECK (delivery_mode IN ('dry_run', 'pending_approval', 'live')),
    status TEXT NOT NULL CHECK (status IN (
        'pending_approval', 'approved', 'sent',
        'suppressed_cooldown', 'suppressed_quiet_hours',
        'suppressed_rate_limit', 'suppressed_opt_out',
        'dry_run', 'failed'
    )),
    target_chat_id BIGINT NULL,
    dedupe_bucket TEXT NOT NULL CHECK (length(dedupe_bucket) >= 1 AND length(dedupe_bucket) <= 64),
    rendered_chunks_count INT NOT NULL DEFAULT 1 CHECK (rendered_chunks_count >= 1),
    rendered_preview TEXT NOT NULL DEFAULT '' CHECK (length(rendered_preview) <= 4000),
    approved_by UUID NULL,
    approved_at TIMESTAMPTZ NULL,
    error_code TEXT NULL CHECK (error_code IS NULL OR length(error_code) <= 100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_deliveries_dedupe
    ON alert_deliveries (event_id, channel, dedupe_bucket)
    WHERE status IN ('pending_approval', 'approved', 'sent');
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_site_created
    ON alert_deliveries (site_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_approved_queue
    ON alert_deliveries (channel, status, created_at ASC)
    WHERE status = 'approved';
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_tenant_created
    ON alert_deliveries (tenant_id, created_at DESC);

-- 6. Explicit per-site opt-in Telegram reporting & alert delivery preferences
CREATE TABLE IF NOT EXISTS report_subscriptions (
    subscription_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE CASCADE,
    site_id UUID NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'telegram' CHECK (channel = 'telegram'),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    require_approval BOOLEAN NOT NULL DEFAULT TRUE,
    telegram_chat_id BIGINT NULL,
    cadence TEXT NOT NULL DEFAULT 'weekly' CHECK (cadence IN ('daily', 'weekly', 'alerts_only')),
    min_alert_severity TEXT NOT NULL DEFAULT 'warning' CHECK (min_alert_severity IN ('info', 'warning', 'critical')),
    quiet_hours_start SMALLINT NULL CHECK (quiet_hours_start IS NULL OR (quiet_hours_start >= 0 AND quiet_hours_start <= 23)),
    quiet_hours_end SMALLINT NULL CHECK (quiet_hours_end IS NULL OR (quiet_hours_end >= 0 AND quiet_hours_end <= 23)),
    max_alerts_per_day INT NOT NULL DEFAULT 5 CHECK (max_alerts_per_day >= 1 AND max_alerts_per_day <= 50),
    language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'ar')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK ((quiet_hours_start IS NULL) = (quiet_hours_end IS NULL)),
    UNIQUE (site_id, channel)
);

CREATE INDEX IF NOT EXISTS idx_report_subscriptions_tenant
    ON report_subscriptions (tenant_id, enabled);

-- 7. Grants: single-writer via seo_worker; read-only via seo_app; revoked from PUBLIC
REVOKE ALL ON TABLE
    report_snapshots,
    report_trend_points,
    alert_rules,
    alert_events,
    alert_deliveries,
    report_subscriptions
FROM PUBLIC;
REVOKE ALL ON SEQUENCE report_trend_points_point_id_seq FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        TO seo_worker;
        GRANT USAGE, SELECT ON SEQUENCE report_trend_points_point_id_seq TO seo_worker;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        TO seo_app;
        REVOKE INSERT, UPDATE, DELETE ON TABLE
            report_snapshots,
            report_trend_points,
            alert_rules,
            alert_events,
            alert_deliveries,
            report_subscriptions
        FROM seo_app;
    END IF;
END $$;

-- 8. Migration marker
INSERT INTO schema_migration_markers (name)
VALUES ('024_reporting_alerts')
ON CONFLICT (name) DO NOTHING;
```

### 3.3 Retention & `prune_expired_records` Extension
Append 4 unconditional `SAVEPOINT`-wrapped tuples to `b2_ops` inside `worker/provenance.py:prune_expired_records` (right after `geo_probes_deleted`), each reading an env-configurable positive integer clamped to `[7, 730]`:
1. `report_snapshots_deleted`: delete `report_snapshots` where `generated_at < NOW() - make_interval(days => %s)` (default `REPORT_SNAPSHOT_RETENTION_DAYS=365`).
2. `report_trend_points_deleted`: delete `report_trend_points` where `recorded_at < NOW() - make_interval(days => %s)` (default `REPORT_TREND_RETENTION_DAYS=365`).
3. `alert_events_deleted`: delete `alert_events` where **`status = 'resolved'` AND `resolved_at IS NOT NULL` AND `resolved_at < NOW() - make_interval(days => %s)`** (default `ALERT_EVENT_RETENTION_DAYS=180`). Active (`open`/`acknowledged`/`snoozed`) events are **never** pruned.
4. `alert_deliveries_deleted`: delete `alert_deliveries` where `created_at < NOW() - make_interval(days => %s)` (default `ALERT_DELIVERY_RETENTION_DAYS=90`).

---

## 4. Unified Site Report Aggregation (`worker/reporting/aggregator.py`)

### 4.1 Canonical `report_v1` Envelope
Every section uses a uniform wrapper so consumers (API, HTML dashboard, Telegram formatter, alert evaluator) handle missing/unverified data identically:

```json
{
  "report_version": "report_v1",
  "site": {
    "site_id": "<uuid>",
    "tenant_id": "<uuid>",
    "domain": "shop.example.test",
    "canonical_host": "shop.example.test",
    "platform_adapter": "custom",
    "parent_domain": null
  },
  "window_days": 28,
  "generated_at": "2026-12-23T06:00:00+00:00",
  "overall_status": "partial",
  "verified_sections_count": 5,
  "unverified_sections_count": 3,
  "open_gaps_count": 2,
  "provenance_summary": {
    "open_gaps": [],
    "open_gaps_critical": 0,
    "blocked_24h": 0,
    "quota_exceeded_24h": 0
  },
  "sections": {
    "site_brain": { "...": "..." },
    "audits": { "...": "..." },
    "cwv": { "...": "..." },
    "backlinks": { "...": "..." },
    "visibility": { "...": "..." },
    "rendering_accessibility": { "...": "..." },
    "rum": { "...": "..." },
    "geo_probes": { "...": "..." }
  },
  "payload_sha256": "<64-char-hex>"
}
```

### 4.2 Exact 8-Section Contract (Deterministic Ordering)

Every section wrapper MUST have exact keys:
`{"status": "ok" | "unverified", "source_key": str | None, "reliability_label": "authoritative" | "proxy" | "unverified", "measured_at": ISO8601 | None, "caveat": str, "data": dict}`.

| # | Section Key | Underlying Sources | `reliability_label` (when `ok`) | Non-Negotiable Separation / Caveats |
|---|---|---|---|---|
| 1 | `site_brain` | `site_brain_items` (`raw` counts + separate `rendered_items_count`) | `authoritative` (for raw sync counts; `rendered_items_count` labeled `proxy` inside `data`) | Never mixes raw and rendered fields; excludes `llms.txt` and archive/tag/author pagination URLs consistent with `worker/bot/repo.py`. |
| 2 | `audits` | `v_site_health_signals` + pure `correlate.score_health(sig)`, `weekly_audit_reports`, `technical_seo_plans`, `site_audit_snapshots`, `cro_ux_audits` | `authoritative` (raw-HTML AEO / P0-P1-P2); `data.cro` sub-block carries `"reliability_label": "proxy"` | Preserves raw-HTML AEO findings verbatim even when JS-shell or rendered DOM exists; `unified_score=None` or `aeo_probe_failed=True` marks raw AEO sub-block `unverified`, never `0`. Zero `VAULT_KEY` / `site_credentials` reads. |
| 3 | `cwv` | Direct read of `v_site_health_signals.plan_evidence` (with fallback to `weekly_audit_reports.findings.cwv`) — NOT `correlate.compute_site_health()`, which does not return raw metric values | `authoritative` (overall section `ok` if **either** `lab` or `crux_field` is present) | **Strictly separated sub-blocks** `data.lab` (`source_key: "psi_lighthouse"`) and `data.crux_field` (`source_key: "crux_field"`). Never mixes Lab and CrUX or RUM. `crux_inp_status == "crux_no_data"` yields `inp_ms: null`. |
| 4 | `backlinks` | `domain_metrics`, `link_sources`, `backlink_edges` | `proxy` | Explicitly labeled `"Boost&Rank Authority"` (never Ahrefs DR/Moz DA/Majestic TF). When `authority_status == "insufficient_graph"` (`|V|<25` or `|E|<50`), `boostrank_authority` stays `null`. |
| 5 | `visibility` | `worker/visibility/reporting.py:get_visibility_summary` | `authoritative` (overall section `ok` if GSC or SearXNG has valid data; sub-blocks carry own labels!) | **Strictly separated sub-blocks:** `data.gsc` (`source_key: "gsc_query_analytics"`, `"authoritative"`, `~2d lag` & zero-impression omission caveat) vs `data.searxng_proxy` (`source_key: "searxng_visibility"`, `"proxy"`, `"NOT true Google rank"`, excludes unverified snapshots from visibility rate). |
| 6 | `rendering_accessibility` | `get_render_summary`, `get_accessibility_summary`, allowlist projection of `get_site_telemetry_config` (**strips `rum_write_key` & `rum_allowed_origins`**) | `proxy` | Three sub-blocks: `data.render_queue` (`crawl4ai_render`, proxy, does not change raw HTML), `data.accessibility` (`axe_accessibility`, proxy, `"PARTIAL AUTOMATED CHECK ONLY — does NOT establish full WCAG compliance"`), `data.clarity` (`clarity`, proxy, install status only — zero session data, zero `rum_write_key`). |
| 7 | `rum` | `worker/telemetry/rum.py:get_rum_summary` | `authoritative` | First-party real-user `p75` (`LCP`, `INP`, `CLS`, `TTFB`) with `sample_status` (`sufficient` | `low_sample` | `no_data`); strictly distinct from PSI Lab and CrUX Field. |
| 8 | `geo_probes` | `worker/geo/reporting.py:get_geo_probe_summary` | `proxy` | Branded vs non-branded mention/citation rates excluding failed/unverified probes. Caveat: `"LLM-assisted GEO visibility proxy ONLY — NOT ChatGPT, Perplexity, or Google AI Overview consumer citation telemetry."` |

**Overall status computation:**
- `complete`: all 8 sections have `status == "ok"`.
- `partial`: `1 <= verified_sections_count <= 7`.
- `unverified`: `verified_sections_count == 0`.
- `provenance_summary`: `open_gaps` comes from `provenance.get_site_provenance_summary(sid, tenant_id=tid, conn=conn)`, while `open_gaps_critical`, `blocked_24h`, and `quota_exceeded_24h` are computed directly alongside it from the 3 `OPS_ALERT_METRICS` queries (§5.1).

### 4.3 Canonical Hash & Size Cap
- `payload_sha256`: `hashlib.sha256(json.dumps(payload_without_sha, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()`.
- `REPORT_MAX_PAYLOAD_BYTES` (default `262144` = 256 KB): if serialized `payload_json` exceeds 256 KB, truncate only verbose nested lists (`open_gaps[:10]`, `blockers[:10]`, `slowest_lcp_paths[:5]`, `top_cited_domains[:5]`) deterministically; if still oversized, raise `ValueError("report payload exceeds max bytes")` rather than corrupting or silently dropping reliability labels.

### 4.4 Telegram Preview Formatter (`worker/reporting/formatters.py`) vs API JSON
- **API JSON (`format=json`):** full structured `report_v1` envelope above.
- **Telegram HTML (`format=telegram_preview`, `lang="en"|"ar"`):** compact human-readable summary produced by `format_unified_report_html(report, lang="en")` and `format_alert_event_html(event, site, lang="en")`, passed through `worker.bot.composer.render_chunks(html_text, max_len=3900)`:
  - Every domain/metric code token wrapped with `code_chip(...)` (LRI/PDI **outside** `<code>`, zero invisible BiDi chars **inside** `<code>`).
  - Every dynamic text value escaped with `escape_html(...)`.
  - Every section prints its explicit label (`[authoritative]`, `[proxy]`, or `[unverified]`) and never hides unverified status.
  - Strictly `<= 3900` chars per chunk and balanced HTML tags.
  - Zero network/Telegram calls made inside `formatters.py`.

---

## 5. History, Snapshots & Deterministic Trends

### 5.1 Metric Catalog (27 Verified Trend Metrics + 3 Operational Alert-Only Metrics)

**Verified trend metrics** (stored in `report_trend_points` ONLY when non-null and reliability is `'authoritative'` or `'proxy'`):

| `metric_key` | `source_key` | `reliability_label` | Better Direction | Sufficiency Gate / Extraction |
|---|---|---|---|---|
| `health.unified_score` | `raw_html_probe` | `authoritative` | higher | `health.unified_score is not None` |
| `audits.aeo_score` | `raw_html_probe` | `authoritative` | higher | `not aeo_probe_failed` and score not null |
| `audits.p0_count` | `raw_html_probe` | `authoritative` | lower | plan row present |
| `audits.p1_count` | `raw_html_probe` | `authoritative` | lower | plan row present |
| `audits.p2_count` | `raw_html_probe` | `authoritative` | lower | plan row present |
| `audits.cro_overall_score` | `crawl4ai_render` | `proxy` | higher | `cro.overall_score is not None` |
| `cwv.lab_lcp_ms` | `psi_lighthouse` | `authoritative` | lower | `psi_status == 'ok'` and lab LCP present |
| `cwv.lab_cls` | `psi_lighthouse` | `authoritative` | lower | `psi_status == 'ok'` and lab CLS present |
| `cwv.lab_perf` | `psi_lighthouse` | `authoritative` | higher | `psi_status == 'ok'` and lab perf present |
| `cwv.crux_lcp_ms` | `crux_field` | `authoritative` | lower | CrUX LCP present |
| `cwv.crux_inp_ms` | `crux_field` | `authoritative` | lower | `crux_inp_status != 'crux_no_data'` |
| `cwv.crux_cls` | `crux_field` | `authoritative` | lower | CrUX CLS present |
| `backlinks.boostrank_authority` | `first_party_backlinks` | `proxy` | higher | `authority_status != 'insufficient_graph'` |
| `backlinks.referring_domains` | `first_party_backlinks` | `proxy` | higher | `domain_metrics` row present |
| `backlinks.active_backlinks` | `first_party_backlinks` | `proxy` | higher | `domain_metrics` row present |
| `backlinks.lost_backlinks` | `first_party_backlinks` | `proxy` | lower | `domain_metrics` row present |
| `visibility.gsc_clicks` | `gsc_query_analytics` | `authoritative` | higher | `queries_count > 0` |
| `visibility.gsc_impressions` | `gsc_query_analytics` | `authoritative` | higher | `queries_count > 0` |
| `visibility.gsc_weighted_position` | `gsc_query_analytics` | `authoritative` | lower | `weighted_position is not None` |
| `visibility.searxng_visibility_pct` | `searxng_visibility` | `proxy` | higher | `proxy_snapshots > 0` |
| `a11y.critical_total` | `axe_accessibility` | `proxy` | lower | `ok_audits > 0` |
| `a11y.serious_total` | `axe_accessibility` | `proxy` | lower | `ok_audits > 0` |
| `rum.lcp_p75` | `first_party_rum` | `authoritative` | lower | `metrics.LCP.sample_status == 'sufficient'` |
| `rum.inp_p75` | `first_party_rum` | `authoritative` | lower | `metrics.INP.sample_status == 'sufficient'` |
| `rum.cls_p75` | `first_party_rum` | `authoritative` | lower | `metrics.CLS.sample_status == 'sufficient'` |
| `geo.non_branded_mention_rate_pct` | `geo_llm_probe` | `proxy` | higher | `non_branded.probes > 0` |
| `geo.non_branded_citation_rate_pct` | `geo_llm_probe` | `proxy` | higher | `non_branded.probes > 0` |

*(27 verified trend metrics above — stored only when measured and sufficient.)*

**Operational alert-only metrics** (the **ONLY** metrics where `alert_rules.allow_unverified = TRUE` is allowed; never written as synthetic health/SEO trend points):

| `metric_key` | Source Query | Semantics |
|---|---|---|
| `ops.open_gaps_critical` | `COUNT(*)` in `data_gaps WHERE site_id=%s AND tenant_id=%s AND status='open' AND severity='critical'` | Operational critical data-gap count |
| `ops.source_blocked_24h` | `COUNT(*)` in `source_fetches WHERE site_id=%s AND tenant_id=%s AND status IN ('blocked','captcha') AND fetched_at >= NOW() - INTERVAL '24 hours'` | WAF/CAPTCHA blocks in last 24h |
| `ops.source_quota_exceeded_24h` | `COUNT(*)` in `source_fetches WHERE site_id=%s AND tenant_id=%s AND status='rate_limited' AND fetched_at >= NOW() - INTERVAL '24 hours'` | Rate-limited / quota-exceeded fetches in last 24h |

### 5.2 Snapshot Idempotency & Trend Delta Computation
- **Canonical rolling window (`TREND_WINDOW_DAYS = 28`):** all `report_trend_points` writes and `evaluate_site_alerts` baseline comparisons use `days=28` so rolling sums (`gsc_clicks`, `gsc_impressions`, `geo_probes`, etc.) are never mixed across incompatible windows. `daily` and `weekly` snapshots reject `days != 28` with HTTP `422`. A `manual` snapshot with `days != 28` stores `report_snapshots` only and skips writing `report_trend_points`.
- **Snapshot upsert:** `INSERT ... ON CONFLICT (site_id, report_date, snapshot_kind) DO UPDATE SET ...` using UTC `report_date`.
- **Trend point upsert:** `INSERT ... ON CONFLICT (site_id, report_date, metric_key) DO UPDATE SET ...` only for non-null metrics passing their sufficiency gate at `days=28`. **No backfill or interpolation.**
- **Delta math (`compute_trend_delta`):**
  1. Take `latest` = newest real `report_trend_points` row for `(site_id, tenant_id, metric_key)`.
  2. Target baseline date: `target = latest.report_date - timedelta(days=window_days)`.
  3. Lookback floor: `floor = target - timedelta(days=max(window_days, 14))`.
  4. Select `baseline` = newest real `report_trend_points` row with `report_date BETWEEN floor AND target`.
  5. If either `latest` or `baseline` is absent: return `{"trend_status": "insufficient_history", "latest_value": ..., "baseline_value": None, "delta": None, "pct_change": None}`.
  6. Otherwise:
     - `delta = round(latest_value - baseline_value, 4)`
     - `pct_change = round(100.0 * (latest_value - baseline_value) / abs(baseline_value), 2)` if `baseline_value != 0` else `None`.
     - **Zero synthetic trend points are ever invented.**

---

## 6. Deterministic Rule-Based Alert Engine (`worker/alerts/`)

### 6.1 Comparators & Evaluation Math
Pure deterministic Python (`worker/alerts/evaluator.py`, zero LLM imports):
- `gt`: `observed > threshold`
- `gte`: `observed >= threshold`
- `lt`: `observed < threshold`
- `lte`: `observed <= threshold`
- `count_gte`: `observed >= threshold` (alias for integer counts)
- `delta_gt`: requires `baseline != None`, triggers when `(observed - baseline) > threshold` (e.g., `gsc_weighted_position` worsening by `+2.0`)
- `delta_lt`: requires `baseline != None`, triggers when `(observed - baseline) < threshold` (e.g., `aeo_score` dropping by `-10.0`)
- `pct_drop_gt`: requires `baseline != None and baseline > 0`, triggers when `((baseline - observed) / baseline) * 100.0 > threshold`
- `pct_rise_gt`: requires `baseline != None and baseline > 0`, triggers when `((observed - baseline) / baseline) * 100.0 > threshold`

**Unverified data & comparator invariants:**
- If `metric_key` is NOT in `OPS_ALERT_METRICS` and the current observation is `None` or `unverified` (or insufficient samples/history for delta/pct rules): **skip rule — NEVER trigger an alert and NEVER auto-resolve an existing active alert**.
- Creating/updating a rule with `allow_unverified=TRUE` for any metric outside `OPS_ALERT_METRICS` MUST return HTTP `422`.
- Creating/updating a rule with `delta_gt`, `delta_lt`, `pct_drop_gt`, or `pct_rise_gt` on any metric inside `OPS_ALERT_METRICS` MUST return HTTP `422` (only `gt`, `gte`, `lt`, `lte`, `count_gte` are valid, because operational counts are never stored in `report_trend_points`).
- **Scope precedence:** when both a `site`-scope rule and a `tenant`-scope rule exist with the same `rule_code` for a site, **`site`-scope overrides `tenant`-scope** during `evaluate_site_alerts` (the tenant rule with that `rule_code` is skipped for that site).
- **Concurrency safety:** `evaluate_site_alerts` acquires a transaction-scoped advisory lock `SELECT pg_advisory_xact_lock(hashtext(%s))` keyed on `site_id` AND writes active events with `INSERT ... ON CONFLICT (site_id, dedupe_key) WHERE status IN ('open', 'acknowledged', 'snoozed') DO UPDATE ...`, preventing duplicate active events or `23505` races under concurrent calls.

### 6.2 Dedupe Key & Built-In Opt-In Rule Templates
- `dedupe_key = hashlib.sha256(json.dumps([str(site_id), str(rule_id), metric_key, f"w{window_days}"], separators=(",", ":")).encode("utf-8")).hexdigest()`.
- `POST /alerts/rules/seed-defaults` inserts up to 8 opt-in **disabled-by-default Telegram** (`notify_telegram=FALSE`, `enabled=TRUE`) site-scoped templates using `ON CONFLICT (site_id, rule_code) DO NOTHING`:

| `rule_code` | `metric_key` | `comparator` | `threshold` | `window_days` | `severity` | `allow_unverified` |
|---|---|---|---|---|---|---|
| `cwv_lab_lcp_poor` | `cwv.lab_lcp_ms` | `gt` | `4000` | `7` | `warning` | `false` |
| `cwv_crux_lcp_poor` | `cwv.crux_lcp_ms` | `gt` | `4000` | `28` | `critical` | `false` |
| `rum_lcp_p75_regression` | `rum.lcp_p75` | `gt` | `4000` | `7` | `warning` | `false` |
| `gsc_rank_drop` | `visibility.gsc_weighted_position` | `delta_gt` | `2.0` | `14` | `warning` | `false` |
| `backlinks_active_drop` | `backlinks.active_backlinks` | `pct_drop_gt` | `20.0` | `14` | `warning` | `false` |
| `aeo_score_regression` | `audits.aeo_score` | `delta_lt` | `-10.0` | `7` | `warning` | `false` |
| `geo_visibility_drop` | `geo.non_branded_mention_rate_pct` | `delta_lt` | `-15.0` | `14` | `info` | `false` |
| `source_blocked_spike` | `ops.source_blocked_24h` | `count_gte` | `3` | `1` | `warning` | `true` |

### 6.3 Exact State Transition Table

| Current State | Event Condition | Next State | Side Effects |
|---|---|---|---|
| *(none / resolved)* | Triggered | `open` | Insert `alert_events` (`occurrences=1`, `cooldown_until = now + cooldown_minutes`); run delivery policy (§7.1). |
| `open` | Triggered again | `open` | Update `last_triggered_at=now`, `occurrences+=1`, `observed_value`, `summary`, `evidence_json`. Emit delivery ONLY if `now >= cooldown_until` (else record `suppressed_cooldown`). |
| `acknowledged` | Triggered again | `acknowledged` | Update `last_triggered_at=now`, `occurrences+=1`, metrics. **Do NOT re-notify** while acknowledged. |
| `snoozed` | Triggered again & `now < snoozed_until` | `snoozed` | Update `last_triggered_at=now`, `occurrences+=1`, metrics. **Suppress delivery.** |
| `snoozed` | Triggered again & `now >= snoozed_until` | `open` | Clear `snoozed_until`; update `cooldown_until`; run delivery policy. |
| `open` / `acknowledged` / `snoozed` | Verified observation does NOT match rule | `resolved` | Set `resolved_at=now`, `resolution_note='auto_recovered'`, clear `snoozed_until`. |
| `open` / `acknowledged` / `snoozed` | Observation missing / `unverified` | *(unchanged)* | Never auto-resolve from missing/unverified data. |
| `open` / `snoozed` | Manual `POST /ack` | `acknowledged` | Set `acknowledged_at=now`, `acknowledged_by=actor_user_id`, clear `snoozed_until`. Repeating on `acknowledged` is idempotent (`200`). |
| `open` / `acknowledged` | Manual `POST /snooze` (`minutes` 15..10080) | `snoozed` | Set `snoozed_until = now + minutes`. Repeating on `snoozed` updates `snoozed_until` (`200`). |
| `open` / `acknowledged` / `snoozed` | Manual `POST /resolve` (`note`) | `resolved` | Set `resolved_at=now`, `resolution_note=note`, clear `snoozed_until`. Any transition out of `resolved` returns `409`. |

---

## 7. Delivery Governance, Telegram Isolation & Lean Dashboard Decision

### 7.1 Alert Delivery Policy (`worker/alerts/delivery.py`)
Evaluated in strict order on each eligible alert trigger:
1. **`dry_run=True` (default on `POST /alerts/evaluate`):** formats Telegram HTML preview (`render_chunks`), inserts **no** live send queue rows; returns preview/decision in API response (optionally records `channel='api_log', status='dry_run'` only when `record_dry_run=True`).
2. **Global kill-switch:** `ALERT_TELEGRAM_LIVE_SEND_ENABLED` defaults to `false`. While `false`, **no** row may enter `status='approved'` for live delivery (`delivery_mode='pending_approval'`, or `'suppressed_opt_out'` when unsubscribed).
3. **Opt-in checks:** requires `rule.notify_telegram == TRUE`, `report_subscriptions.enabled == TRUE`, and `telegram_chat_id IS NOT NULL`. Otherwise record `status='suppressed_opt_out'`.
4. **Severity floor:** `severity_rank[event.severity] >= severity_rank[sub.min_alert_severity]`. Otherwise `suppressed_opt_out`.
5. **Cooldown check:** if `prev_cooldown_until and now < prev_cooldown_until` -> `suppressed_cooldown`.
6. **Quiet hours (UTC):** when both `quiet_hours_start` and `quiet_hours_end` are set:
   - If `start < end`: quiet when `start <= hour < end`.
   - If `start > end` (overnight wrap, e.g., `22..7`): quiet when `hour >= start or hour < end`.
   - If `start == end`: quiet hours disabled.
   - When quiet -> `suppressed_quiet_hours`.
7. **Rate limits (`AND channel = 'telegram'`):**
   - Per-site daily cap: count `alert_deliveries` for `site_id` with `channel = 'telegram'` AND `status IN ('pending_approval','approved','sent')` in UTC day `>= sub.max_alerts_per_day` (default `5`) -> `suppressed_rate_limit`.
   - Global daily cap: count across all sites with `channel = 'telegram'` AND `status IN ('pending_approval','approved','sent')` in UTC day `>= ALERT_TELEGRAM_GLOBAL_DAILY_CAP` (default `50`) -> `suppressed_rate_limit`.
8. **Dedupe bucket & preview truncation:** `dedupe_bucket = now_utc.strftime("%Y-%m-%d")`, guarded by `uq_alert_deliveries_dedupe`. Store `rendered_chunks_count = len(chunks)` and `rendered_preview = chunks[0][:4000]` (safely honoring `CHECK (length(rendered_preview) <= 4000)` even for multi-chunk alerts).
9. **Approval gate:**
   - If `sub.require_approval == TRUE` (default): insert `delivery_mode='pending_approval', status='pending_approval'`. An owner/admin/platform_admin must call `POST /alerts/deliveries/{delivery_id}/approve` (and kill-switch must be `true` to mark `approved`).
   - If `sub.require_approval == FALSE` AND `ALERT_TELEGRAM_LIVE_SEND_ENABLED == true`: insert `delivery_mode='live', status='approved'`.

### 7.2 Lean Dashboard Decision (Trade-Off Analysis)

| Option | Description | Security / Operational Fit | Recommendation |
|---|---|---|---|
| **Option 1 (Recommended)** | **Minimal zero-JS server-rendered HTML view** at `GET /reports/site/{site_id}/dashboard.html` on `seo_worker` ONLY. Inline CSS only (`<style>`), zero `<script>`, zero external CDN/fonts, 100% `html.escape(..., quote=True)` for all text and attributes, zero unvalidated `href=` schemes, `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`. Protected by `Depends(require_token)` + `X-Tenant-Id` / `X-Actor-User-Id` RBAC. **NOT exposed on Caddy.** | Zero new build chain, zero new container, zero public attack surface, zero secrets in HTML (never `rum_write_key`), instant browser view via authenticated local proxy/curl. | **RECOMMENDED** (see Open Question #2) |
| **Option 2** | **API + Telegram preview formatting ONLY** in Phase B #6; defer HTML dashboard completely to Phase B #6.1. | Smallest diff; zero HTML rendering surface. | Clean fallback if user prefers minimal B6 scope. |
| **Option 3 (Rejected)** | Public Caddy-exposed dashboard or SPA/Grafana/Metabase stack. | Violates Guardrail #11 and "no unauthenticated dashboard/report exposure on Caddy/public tunnel". | **REJECTED** |

### 7.3 Optional Future n8n Scheduler (`WF11` — Deferred, Not Created in B6)
If approved in a future batch, `n8n-workflows/11_reporting_alerts_dispatch.json` would run on a daily cron (`0 6 * * *` UTC):
1. Query active `sites` (via `seo_app` SELECT-only role).
2. `POST http://worker:8000/reports/site/{site_id}/snapshot` (`snapshot_kind="daily"`).
3. `POST http://worker:8000/alerts/evaluate` (`dry_run=false`).
4. `GET http://worker:8000/alerts/deliveries/approved`.
5. Send each approved delivery's formatted chunks via n8n's existing `<TELEGRAM_CREDENTIAL_ID>`.
6. `POST http://worker:8000/alerts/deliveries/{delivery_id}/mark-sent`.

**Not created in Phase B #6** — API + CLI (`scripts/reporting_alerts_cli.py`) first.

---

## 8. APIs, RBAC & Contract Table

All endpoints require `Depends(require_token)` (`Bearer $WORKER_TOKEN`, constant-time `hmac.compare_digest`). **Zero routes are added to `worker/bot/models.py:ALLOWED_WORKER_PATHS`, `infra/Caddyfile`, or unauthenticated `GET /health`.**

### 8.1 Tenant & Actor RBAC Helper (`_authorize_b6`)
Optional request headers enforce fine-grained RBAC whenever supplied:
- `X-Tenant-Id`: UUID. If present and does not match the target resource's `tenant_id` (whether `site.tenant_id`, tenant-scoped `rule.tenant_id`, `event.tenant_id`, `delivery.tenant_id`, or body `tenant_id` on `POST /alerts/rules`), return **`404`** (avoid cross-tenant existence oracle).
- `X-Actor-User-Id`: UUID. Looked up in `users` (`WHERE user_id = %s::uuid AND is_active = TRUE`):
  - Unknown/inactive user -> `403`.
  - `is_platform_admin = TRUE` -> allowed across tenants.
  - Otherwise must match target `tenant_id` (else `404`).
  - `role == 'viewer'` -> allowed on **GET** routes (if site permitted via `user_site_access.can_chat`; **blocked with `403` on `GET /alerts/deliveries/approved`**), **blocked with `403`** on **every mutating route** (zero DB writes!).
  - `role == 'editor'` -> allowed on permitted sites (`user_site_access.can_chat`); **blocked with `403`** on tenant-wide rule mutations (`scope='tenant'`), `GET /alerts/deliveries/approved`, `approve`, and `mark-sent`.
  - `role IN ('owner', 'admin')` -> bypass `user_site_access` within own tenant (matching `worker/provenance.py:937`); allowed on all routes strictly scoped to `actor.tenant_id`.
- When `X-Actor-User-Id` is omitted (internal trusted `WORKER_TOKEN` caller / CLI): tenant scoping via `X-Tenant-Id` (or `site.tenant_id`) still applies; `GET /alerts/rules` **ALWAYS** requires at least one of `site_id`, `tenant_id` query param, or `X-Tenant-Id` header (never an unscoped cross-tenant dump -> returns `422` if all missing).
- Every write/eval path derives `tenant_id` strictly from `load_site_meta(site_id)` for site-scoped records and enforces `rule.tenant_id == site.tenant_id` during `evaluate_site_alerts`.

### 8.2 Endpoint Specification

| Method & Path | Query / Body Parameters | Success | Notes / Errors |
|---|---|---|---|
| `GET /reports/site/{site_id}/latest` | `days=28` (1..90), `format=json\|telegram_preview`, `lang=en\|ar` | `200` | Live aggregation; read-only. Returns `report_v1` JSON or `{"site_id", "lang", "chunks", "chunk_count", "overall_status"}`. |
| `GET /reports/site/{site_id}/history` | `days=90` (1..365), `metric_key?`, `snapshot_kind?`, `limit=50` (1..200), `offset=0` | `200` | Paginated `report_snapshots` metadata (or `report_trend_points` + `compute_trend_delta` when `metric_key` supplied). |
| `POST /reports/site/{site_id}/snapshot` | `{"snapshot_kind": "daily"\|"weekly"\|"manual", "days": 28}` | `200` | Idempotent upsert for UTC `report_date`. `daily`/`weekly` require `days == 28` (else `422`); `manual` with `days != 28` skips writing `report_trend_points`. Viewer -> `403`. |
| `GET /reports/site/{site_id}/dashboard.html` | `days=28` (1..90), `lang=en\|ar` | `200` (`text/html`) | **Conditional on Open Question #2 Option 1.** Strict CSP, zero JS, zero secrets, `require_token` + RBAC. |
| `GET /reports/site/{site_id}/subscription` | — | `200` | Returns current `report_subscriptions` row or disabled defaults (`enabled=false, require_approval=true`). |
| `PUT /reports/site/{site_id}/subscription` | `enabled`, `require_approval`, `telegram_chat_id`, `cadence`, `min_alert_severity`, `quiet_hours_start`, `quiet_hours_end`, `max_alerts_per_day`, `language` | `200` | Upsert opt-in preferences. Viewer -> `403`. Validates chat_id required when `enabled=true`. |
| `GET /alerts/site/{site_id}` | `status?`, `severity?`, `limit=50` (1..200), `offset=0` | `200` | Paginated `alert_events` for site. |
| `GET /alerts/rules` | `site_id?`, `tenant_id?`, `enabled?`, `limit=50`, `offset=0` | `200` | Requires `site_id`, `tenant_id`, or `X-Tenant-Id` (else `422`). No cross-tenant dump. |
| `POST /alerts/rules` | `scope`, `site_id?`, `tenant_id?`, `rule_code`, `name`, `metric_key`, `comparator`, `threshold`, `window_days`, `severity`, `cooldown_minutes`, `allow_unverified`, `enabled`, `notify_telegram` | `201` | Validates `metric_key`, comparator, `NaN`/`Inf`, and `allow_unverified` allowlist (`422`). Duplicate code -> `409`. Viewer -> `403`. |
| `PATCH /alerts/rules/{rule_id}` | Partial update (`name`, `threshold`, `comparator`, `window_days`, `severity`, `cooldown_minutes`, `allow_unverified`, `enabled`, `notify_telegram`) | `200` | Scoped by tenant; `404` cross-tenant; `403` viewer. |
| `DELETE /alerts/rules/{rule_id}` | — | `200` | Deletes rule (cascades events); `404` cross-tenant; `403` viewer. |
| `POST /alerts/rules/seed-defaults` | `{"site_id": "<uuid>"}` | `200` | Idempotently inserts the 8 opt-in templates (`notify_telegram=false`). Viewer -> `403`. |
| `POST /alerts/evaluate` | `{"site_id": "<uuid>", "dry_run": true, "take_snapshot": false, "record_dry_run": false}` | `200` | Evaluates active site + tenant rules deterministically at `days=28` (site overrides tenant on same `rule_code`). **`dry_run=true` default** suppresses all event/delivery/snapshot writes (returns `snapshot_skipped: "dry_run"` if `take_snapshot=true`). Viewer -> `403`. |
| `POST /alerts/events/{event_id}/ack` | `{"note?": "..."}` | `200` | Transition `open`/`snoozed` -> `acknowledged`; repeating on `acknowledged` is idempotent `200`; `resolved` -> **`409`**. Viewer -> `403`; cross-tenant -> `404`. |
| `POST /alerts/events/{event_id}/resolve` | `{"note?": "..."}` | `200` | Transition `open`/`acknowledged`/`snoozed` -> `resolved`; already `resolved` -> **`409`**. Viewer -> `403`; cross-tenant -> `404`. |
| `POST /alerts/events/{event_id}/snooze` | `{"minutes": 60}` (15..10080) | `200` | Transition `open`/`acknowledged` -> `snoozed` (repeating on `snoozed` updates `snoozed_until`, `200`); `resolved` -> **`409`**. Viewer -> `403`; cross-tenant -> `404`. |
| `GET /alerts/site/{site_id}/deliveries` | `status?`, `limit=50`, `offset=0` | `200` | Paginated `alert_deliveries` audit trail. |
| `POST /alerts/deliveries/{delivery_id}/approve` | — | `200` | Transitions `pending_approval` -> `approved`. Returns `409` if `ALERT_TELEGRAM_LIVE_SEND_ENABLED=false` or status invalid. Viewer/editor -> `403`; cross-tenant -> `404`. |
| `GET /alerts/deliveries/approved` | `limit=20` (1..100) | `200` | Lists `status='approved'` rows for future n8n dispatcher. Requires `is_platform_admin` OR `owner`/`admin` (forced to `actor.tenant_id`); `viewer`/`editor` -> **`403`**; respects `X-Tenant-Id`. |
| `POST /alerts/deliveries/{delivery_id}/mark-sent` | `{"status": "sent"\|"failed", "error_code?": "..."}` | `200` | Callback from future n8n dispatcher; allowed **ONLY from `status = 'approved'`** (else **`409`**). Viewer/editor -> `403`; cross-tenant -> `404`. |

*(All `POST` / `PUT` / `PATCH` / `DELETE` routes validate finite floats via `math.isfinite` and reject invalid UUIDs with `422`.)*

---

## 9. Deployment, Configuration Defaults, File Inventory & Rollback Plan

### 9.1 Exact Proposed `infra/docker-compose.yml` Diff (Pending Approval)
Only **1 line** under `services.postgres.volumes` (right after `26_mig_023_geo_citation_probes.sql:ro`):

```yaml
      - ../db/migrations/024_reporting_alerts.sql:/docker-entrypoint-initdb.d/27_mig_024_reporting_alerts.sql:ro
```

- **Zero** new containers.
- **Zero** changes to `infra/.env`, `infra/Caddyfile`, `cloudflared`, `worker/requirements.txt`, or n8n workflows.
- Existing compose guards (`1 / 1 / 5 / 1 / 0`) remain unchanged.

### 9.2 Env-Configurable Defaults (No `.env` Edits Required)

| Env Variable | Default | Purpose |
|---|---|---|
| `REPORT_SNAPSHOT_RETENTION_DAYS` | `365` | Retention window for `report_snapshots` (clamped 7..730) |
| `REPORT_TREND_RETENTION_DAYS` | `365` | Retention window for `report_trend_points` (clamped 7..730) |
| `ALERT_EVENT_RETENTION_DAYS` | `180` | Retention window for **resolved** `alert_events` only (clamped 7..730) |
| `ALERT_DELIVERY_RETENTION_DAYS` | `90` | Retention window for `alert_deliveries` (clamped 7..730) |
| `ALERT_TELEGRAM_LIVE_SEND_ENABLED` | `false` | Global kill-switch preventing live Telegram delivery approval |
| `ALERT_TELEGRAM_GLOBAL_DAILY_CAP` | `50` | Max queued/approved/sent Telegram alert deliveries per UTC day globally |
| `ALERT_DEFAULT_COOLDOWN_MINUTES` | `1440` | Default per-rule cooldown (24h) |
| `ALERT_DEFAULT_QUIET_START_UTC` | `22` | Suggested default quiet-hours start (UTC hour) |
| `ALERT_DEFAULT_QUIET_END_UTC` | `7` | Suggested default quiet-hours end (UTC hour) |
| `REPORT_MAX_PAYLOAD_BYTES` | `262144` | Max serialized JSONB size for `report_snapshots.payload_json` (256 KB) |

### 9.3 Planned File Inventory (On Approval Only)
- **New:**
  - `db/migrations/024_reporting_alerts.sql`
  - `worker/reporting/__init__.py`
  - `worker/reporting/repo.py` (`load_site_meta`, snapshot/trend persistence, RBAC helper)
  - `worker/reporting/aggregator.py` (`build_site_report`, `extract_trend_points`, `compute_trend_delta`)
  - `worker/reporting/formatters.py` (`format_unified_report_html`, `format_alert_event_html`, optional `render_dashboard_html`)
  - `worker/alerts/__init__.py`
  - `worker/alerts/rules.py` (catalog validation, CRUD, `DEFAULT_RULE_TEMPLATES`, `seed_default_rules`)
  - `worker/alerts/evaluator.py` (pure comparator math, state transitions, `evaluate_site_alerts`)
  - `worker/alerts/delivery.py` (quiet hours, cooldown, rate limits, approval gate, queue helpers)
  - `scripts/reporting_alerts_cli.py` (host CLI: `snapshot`, `evaluate`, `report`, `seed-defaults`)
  - `tests/test_phase_b6_reporting_alerts.py` (standalone stdlib unittest)
- **Modified:**
  - `infra/docker-compose.yml` (1 line: `27_mig_024_reporting_alerts.sql:ro`)
  - `worker/provenance.py` (4 `SAVEPOINT`-wrapped prune ops in `prune_expired_records`)
  - `worker/app.py` (Phase B #6 route group; excluded from `ALLOWED_WORKER_PATHS`)
  - `worker/bot/repo.py` (`SAVEPOINT`-protected `get_site_alerts_summary` attached in `get_site_context`)
  - `worker/bot/commands.py` (attach `alerts_summary` in `_cmd_health`)
  - `worker/bot/composer.py` (compact read-only active-alerts count line in `format_health_report`, `render_site_fact_card`, and `site_fact_summary`)

### 9.4 Rollback Plan
1. Remove the new route block in `worker/app.py`, revert `worker/provenance.py`, and remove `worker/reporting/`, `worker/alerts/`, `scripts/reporting_alerts_cli.py`.
2. Remove the 1-line mount from `infra/docker-compose.yml`.
3. Optional DB teardown (zero effect on existing Phase B #1–B #5 tables or legacy `alert_profiles`/`alert_log`):
   ```sql
   DROP TABLE IF EXISTS alert_deliveries, alert_events, alert_rules,
                        report_subscriptions, report_trend_points, report_snapshots CASCADE;
   DELETE FROM schema_migration_markers WHERE name = '024_reporting_alerts';
   ```

---

## 10. Verification & Testing Plan

Standalone stdlib unittest suite `tests/test_phase_b6_reporting_alerts.py` (adds repo root to `sys.path`; runs via `docker exec seo_worker python tests/test_phase_b6_reporting_alerts.py` without setting `PYTHONPATH`). Zero live network, zero live LLM calls, zero Telegram sends, zero hardcoded client domains/brands/prices.

| Test Group | Assertions |
|---|---|
| Migration idempotency & privileges | Apply `024_reporting_alerts.sql` twice cleanly; verify marker `'024_reporting_alerts'`; verify PG `CHECK` rejects `'NaN'::float8`, `'Infinity'::float8`, `'-Infinity'::float8` and half-configured quiet hours; verify `seo_worker` has RW + sequence usage, `seo_app` has SELECT-only (INSERT/UPDATE/DELETE denied), `PUBLIC` revoked; verify zero new `data_sources` rows and zero mutations to `alert_profiles`/`alert_log`. |
| Unified 8-section aggregation | Synthetic fixtures verify all 8 section keys, deterministic ordering, canonical SHA-256 stability, `overall_status` (`complete`/`partial`/`unverified`), strict PSI Lab vs CrUX Field vs First-Party RUM separation, raw-HTML AEO preserved despite rendered DOM, `Boost&Rank Authority [proxy]` + `insufficient_graph -> null`, GSC `[authoritative]` vs SearXNG `[proxy]`, `axe-core` partial caveat, GEO proxy caveat, missing/unverified sections never fabricated as `0`, and **`rum_write_key` never appears** in `report_v1`, `report_snapshots.payload_json`, `dashboard.html`, or Telegram previews. |
| Snapshots & trend deltas | Upsert idempotency on `(site_id, report_date, snapshot_kind)` and `(site_id, report_date, metric_key)`; canonical `days=28` rejects `daily`/`weekly` with `days != 28` (`422`) and skips trend writes for non-28 `manual`; `unverified` metrics never written to `report_trend_points`; `compute_trend_delta` returns exact delta/`pct_change` when real baseline exists and `insufficient_history` / `delta=None` when missing (zero synthetic points). |
| Alert comparators & state machine | All 9 comparators including `baseline=0` `pct_drop_gt`/`pct_rise_gt` safety; `allow_unverified=TRUE` rejected (`422`) for non-ops metrics and accepted for 3 `OPS_ALERT_METRICS`; `delta_*`/`pct_*` rejected (`422`) on `OPS_ALERT_METRICS`; `site`-scope overrides `tenant`-scope on matching `rule_code`; `open` -> `acknowledged` -> `snoozed` (before/after expiry) -> `resolved` (and `409` out of `resolved`); concurrent `POST /alerts/evaluate` produces no duplicate active events and no 500; cooldown prevents duplicate deliveries; unverified observation NEVER triggers non-ops rule and NEVER auto-resolves active alert. |
| Delivery governance | `dry_run=True` default queues zero live sends and suppresses `take_snapshot`; kill-switch `ALERT_TELEGRAM_LIVE_SEND_ENABLED=false` blocks approval (`409`); opt-out, severity floor, cooldown, quiet hours (including overnight wrap `22..7`), per-site & global daily caps (filtered by `channel='telegram'`) all produce exact suppression statuses; multi-chunk `alert_deliveries` (`len(chunks) > 1`) enforces `length(rendered_preview) <= 4000`; `mark-sent` returns `409` for non-`approved` rows and `404` cross-tenant; zero calls to `api.telegram.org`. |
| Telegram HTML & BiDi safety | `format_unified_report_html` and `format_alert_event_html` (EN + AR) pass `render_chunks(max_len=3900)`: every chunk `<= 3900` chars, balanced HTML tags, zero invisible BiDi chars inside `<code>`, LRI/PDI preserved outside `<code>`. |
| Optional HTML dashboard safety | If Option 1 approved: XSS payload escaped (`html.escape(..., quote=True)`), strict `Content-Security-Policy`, zero `<script>` tags, zero secrets/tokens (`rum_write_key`, `WORKER_TOKEN`) in HTML, `401` without `WORKER_TOKEN`. |
| RBAC, isolation & security | `load_site_meta` and `aggregator.py` (via pure `correlate.score_health`) never read `site_credentials` or `VAULT_KEY`; cross-tenant `X-Tenant-Id` returns `404` (including `POST /alerts/rules` mismatch and tenant-scoped rules); `viewer` gets `403` on every mutating route and `GET /alerts/deliveries/approved` with zero DB writes; `editor` blocked on tenant-wide rule mutations, `GET /alerts/deliveries/approved`, `approve`, and `mark-sent`; `GET /alerts/deliveries/approved` tenant-scopes non-admin `owner`/`admin`; `GET /alerts/rules` rejects unscoped queries (`422`); zero new routes in `ALLOWED_WORKER_PATHS`; unauthenticated `GET /health` unchanged; zero route duplicates in `worker/app.py`; zero LLM imports in `worker/reporting/` or `worker/alerts/`. |
| Retention pruning | `prune_expired_records` deletes expired snapshots, trend points, **resolved** alert events (preserving active `open`/`acknowledged`/`snoozed`), and old deliveries cleanly inside `SAVEPOINT`s. |
| Regression & scans | All 23 existing stdlib suites + new suite pass with 0 failures; all 4 active Node workflow harnesses pass 32/32; secret scan = 0; client-leak scan = 0; DB cleanliness verified (zero leaked synthetic rows). |

---

## 11. Open Questions Requiring User Approval

1. **Migration `024_reporting_alerts.sql` + Compose mount:** Approve creating `db/migrations/024_reporting_alerts.sql` and adding the single initdb line `27_mig_024_reporting_alerts.sql:ro` to `infra/docker-compose.yml`?
2. **Minimal HTML dashboard vs API/Telegram-only first:**
   - **Option 1 (Recommended):** Include the minimal zero-JS, authenticated `GET /reports/site/{site_id}/dashboard.html` endpoint on `seo_worker` only (never exposed on Caddy).
   - **Option 2:** API + Telegram preview formatting only in Phase B #6 (defer HTML dashboard to Phase B #6.1).
3. **Dashboard Caddy/auth exposure:** Confirm `dashboard.html` (if Option 1 approved) stays **strictly internal** on `seo_worker` (`require_token` + RBAC) and is **NOT** added to `infra/Caddyfile` public routes?
4. **Telegram live-send defaults & kill-switch:** Approve keeping `ALERT_TELEGRAM_LIVE_SEND_ENABLED=false`, `report_subscriptions.enabled=false`, `require_approval=true`, and `rule.notify_telegram=false` as defaults (zero live Telegram sends until explicitly enabled and approved)?
5. **Scheduling / `WF11`:** Confirm Phase B #6 stays API/CLI-triggered only (`scripts/reporting_alerts_cli.py`) and defer creating `n8n-workflows/11_reporting_alerts_dispatch.json` to a separate approved batch?
6. **Alert, retention, quiet-hours defaults & `/health` summary line:** Approve all §6.2 rule templates, §9.2 defaults (`365d` snapshots/trends, `180d` resolved events, `90d` deliveries, `1440m` cooldown, `22..7` UTC quiet hours, `5/day` per-site & `50/day` global caps), and confirm whether to keep Telegram `/health` untouched (no new line) or add a compact read-only active-alerts count line?

### 11.1 Approved Decisions
1. **Migration & Compose:** Create `db/migrations/024_reporting_alerts.sql` and add `27_mig_024_reporting_alerts.sql:ro` under `services.postgres.volumes` in `infra/docker-compose.yml`. Additive/idempotent, tenant/site scoped, strict privileges; preserve all guards; zero `.env` edits.
2. **Dashboard:** Option 1 — minimal zero-JS authenticated `GET /reports/site/{site_id}/dashboard.html` served by `seo_worker` only, with `require_token` + tenant/site RBAC, strict CSP, `html.escape(..., quote=True)`, zero secrets.
3. **Dashboard exposure:** Strictly internal; do NOT add to `infra/Caddyfile` or public tunnel; do not expose n8n editor or worker internal routes.
4. **Telegram defaults:** `ALERT_TELEGRAM_LIVE_SEND_ENABLED=false`, `report_subscriptions.enabled=false`, `require_approval=true`, `rule.notify_telegram=false`; zero live Telegram sends during validation.
5. **Scheduling:** API/CLI-triggered only via `scripts/reporting_alerts_cli.py`; defer n8n `WF11` to a future approved batch.
6. **Defaults:** Approved §6.2 rule templates and §9.2 defaults (`365d` snapshots/trends, `180d` resolved events, `90d` deliveries, `1440m` cooldown, `22..7` UTC quiet hours, `5/day` per-site & `50/day` global Telegram caps).
7. **Telegram `/health` line:** Compact read-only active-alerts count line added to Telegram `/health` and `site_fact_summary`; zero new slash commands; never exposed on unauthenticated `GET /health`.
