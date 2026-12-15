-- Phase 7: Brand grouping via parent_domain on sites
ALTER TABLE sites ADD COLUMN IF NOT EXISTS parent_domain TEXT NULL;
CREATE INDEX IF NOT EXISTS idx_sites_parent_domain ON sites(parent_domain) WHERE parent_domain IS NOT NULL;
