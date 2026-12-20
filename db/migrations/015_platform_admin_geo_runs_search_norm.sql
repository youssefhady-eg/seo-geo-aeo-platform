-- Batch 5: platform-admin scoping, GEO run grouping, pre-normalized search text.
-- Idempotent; multi-tenant safe.

-- 1. Platform admin flag: only trusted platform operators may receive cross-tenant
--    error alerts (WF 99) and stuck-item alerts (WF 10). External client-tenant
--    owner/admin users are NOT platform admins by default.
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_platform_admin BOOLEAN NOT NULL DEFAULT FALSE;
UPDATE users
SET is_platform_admin = TRUE
WHERE telegram_user_id = 6473789279 AND is_platform_admin = FALSE;

-- 2. GEO citation runs: tag rows with the n8n execution that wrote them so repeated
--    same-day WF 03 runs can be de-duplicated to the latest run per site per day.
ALTER TABLE geo_citation_checks ADD COLUMN IF NOT EXISTS run_id TEXT;
CREATE INDEX IF NOT EXISTS idx_geo_citation_site_run ON geo_citation_checks (site_id, run_id);

-- 3. Pre-normalized search text (lower + Arabic alef/teh-marbuta/yeh folding) so the
--    trigram GIN index can be used without a per-row translate(lower(...)) call.
ALTER TABLE site_brain_items ADD COLUMN IF NOT EXISTS search_text_norm TEXT;
UPDATE site_brain_items
SET search_text_norm = translate(lower(COALESCE(search_text, '')), 'أإآةى', 'اااهي')
WHERE search_text_norm IS NULL;
CREATE INDEX IF NOT EXISTS idx_site_brain_search_text_norm_trgm
    ON site_brain_items USING gin (search_text_norm gin_trgm_ops);

-- 4. Grants for the n8n (seo_app) and worker (seo_worker) roles.
GRANT SELECT, INSERT, UPDATE, DELETE ON users, geo_citation_checks, site_brain_items TO seo_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON users, geo_citation_checks, site_brain_items TO seo_worker;
