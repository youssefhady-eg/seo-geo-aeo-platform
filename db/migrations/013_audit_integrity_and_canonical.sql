-- Batch 1: audit integrity, canonicalization and search support.
-- Idempotent; multi-tenant safe (no site/brand/country literals).

-- 1. sites: canonical host + market metadata (country/currency/locales/pricing_path)
ALTER TABLE sites ADD COLUMN IF NOT EXISTS canonical_host TEXT;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS market_json JSONB NOT NULL DEFAULT '{}'::jsonb;
CREATE INDEX IF NOT EXISTS idx_sites_canonical_host ON sites (LOWER(canonical_host));

-- 2. site_brain_items: search_text (lowercased title + meta + body) for fast AR/EN Q&A retrieval.
--    json_ld (jsonb) and paired_language_url (text) already exist on the table.
ALTER TABLE site_brain_items ADD COLUMN IF NOT EXISTS search_text TEXT;

UPDATE site_brain_items
SET search_text = LOWER(CONCAT_WS(' ', COALESCE(title, ''), COALESCE(meta_description, ''), COALESCE(body_text, '')))
WHERE search_text IS NULL;

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX IF NOT EXISTS idx_site_brain_search_text_trgm
    ON site_brain_items USING gin (search_text gin_trgm_ops);

-- 3. cro_ux_audits: canonical URL + audit status with partial unique index per site/url/day.
ALTER TABLE cro_ux_audits ADD COLUMN IF NOT EXISTS url_canonical TEXT;
ALTER TABLE cro_ux_audits ADD COLUMN IF NOT EXISTS audit_status TEXT NOT NULL DEFAULT 'ok';

UPDATE cro_ux_audits
SET url_canonical = REGEXP_REPLACE(REGEXP_REPLACE(BTRIM(LOWER(url)), '#.*$', ''), '/+$', '')
WHERE url_canonical IS NULL;

-- Existing all-zero rows are failed runs, not valid audits.
UPDATE cro_ux_audits
SET audit_status = 'failed'
WHERE audit_status = 'ok'
  AND COALESCE(overall_score, 0) = 0
  AND COALESCE(cta_score, 0) = 0
  AND COALESCE(ux_score, 0) = 0
  AND COALESCE(mobile_score, 0) = 0
  AND COALESCE(trust_score, 0) = 0;

-- Dedupe remaining valid rows per (site_id, url_canonical, UTC day): keep newest, mark older duplicates.
WITH ranked AS (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY site_id, url_canonical, ((created_at AT TIME ZONE 'UTC')::date)
               ORDER BY created_at DESC, id
           ) AS rn
    FROM cro_ux_audits
    WHERE audit_status = 'ok'
)
UPDATE cro_ux_audits a
SET audit_status = 'duplicate'
FROM ranked r
WHERE a.id = r.id AND r.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_cro_ux_audits_valid_day
    ON cro_ux_audits (site_id, url_canonical, ((created_at AT TIME ZONE 'UTC')::date))
    WHERE audit_status = 'ok';

-- 4. geo_citation_checks: probe status (ok / failed / timeout).
ALTER TABLE geo_citation_checks ADD COLUMN IF NOT EXISTS probe_status TEXT NOT NULL DEFAULT 'ok';
