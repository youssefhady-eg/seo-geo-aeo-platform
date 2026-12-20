-- Batch 7: correlation layer — audit snapshots, unified health signals, GEO readiness,
-- search readiness views. Idempotent; multi-tenant safe (no site/brand/country literals).
--
-- Split-state contract:
--   * site_audit_snapshots is append-only evidence written by live /audit/aeo and
--     /audit/openaeo calls (sources 'live_aeo' / 'live_openaeo'). It never overwrites
--     technical_seo_plans or weekly_audit_reports (owned by WF 03).

-- 1. Audit snapshot table ------------------------------------------------------
CREATE TABLE IF NOT EXISTS site_audit_snapshots (
    audit_snapshot_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    site_id uuid NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    source text NOT NULL CHECK (source IN ('live_openaeo', 'live_aeo', 'weekly_plan')),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamp with time zone NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_site_audit_snapshots_site_created
    ON site_audit_snapshots (site_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_site_audit_snapshots_site_source_created
    ON site_audit_snapshots (site_id, source, created_at DESC);

-- 2. Unified health signals view ---------------------------------------------
CREATE OR REPLACE VIEW v_site_health_signals AS
WITH latest_plan AS (
    SELECT DISTINCT ON (site_id)
           site_id, plan_id, created_at AS plan_created_at,
           p0_count, p1_count, p2_count,
           plan_json->'evidence' AS plan_evidence
    FROM technical_seo_plans
    ORDER BY site_id, created_at DESC, plan_id DESC
),
latest_weekly AS (
    SELECT DISTINCT ON (site_id)
           site_id, audit_id, audited_at AS weekly_audited_at,
           aeo_score AS weekly_aeo_score, cwv_lcp_ms, cwv_cls, findings AS weekly_findings
    FROM weekly_audit_reports
    ORDER BY site_id, audited_at DESC, audit_id DESC
),
latest_snap AS (
    SELECT site_id,
           MAX(created_at) FILTER (WHERE source = 'live_openaeo') AS live_openaeo_at,
           (ARRAY_AGG(summary ORDER BY created_at DESC)
                FILTER (WHERE source = 'live_openaeo'))[1] AS live_openaeo_summary,
           MAX(created_at) FILTER (WHERE source = 'live_aeo') AS live_aeo_at,
           (ARRAY_AGG(summary ORDER BY created_at DESC)
                FILTER (WHERE source = 'live_aeo'))[1] AS live_aeo_summary
    FROM site_audit_snapshots
    GROUP BY site_id
),
geo_dedup AS (
    -- same latest-run-per-UTC-day logic as WF 05 geo_dedup/geo_run_rank/geo_latest
    SELECT g.site_id, g.query_type, g.brand_mentioned, g.cited_urls, g.checked_at,
           (g.checked_at AT TIME ZONE 'UTC')::date AS day_utc,
           COALESCE(g.run_id, 'legacy:' || EXTRACT(EPOCH FROM g.checked_at)::text) AS run_key
    FROM geo_citation_checks g
    WHERE g.probe_status = 'ok'
      AND g.checked_at >= NOW() - INTERVAL '30 days'
),
geo_run_rank AS (
    SELECT site_id, day_utc, run_key,
           MAX(checked_at) AS run_at,
           ROW_NUMBER() OVER (PARTITION BY site_id, day_utc ORDER BY MAX(checked_at) DESC) AS rn
    FROM geo_dedup
    GROUP BY site_id, day_utc, run_key
),
geo_latest AS (
    SELECT gd.site_id, gd.query_type, gd.brand_mentioned, gd.cited_urls, gd.checked_at
    FROM geo_dedup gd
    JOIN geo_run_rank gr
      ON gr.site_id = gd.site_id AND gr.day_utc = gd.day_utc AND gr.run_key = gd.run_key
     AND gr.rn = 1
),
geo_agg AS (
    SELECT site_id,
           COUNT(*) FILTER (WHERE COALESCE(query_type, 'category') = 'category') AS geo_category_checks_30d,
           COUNT(*) FILTER (WHERE COALESCE(query_type, 'category') = 'category' AND brand_mentioned) AS geo_category_mentions_30d,
           COUNT(*) FILTER (WHERE COALESCE(query_type, 'category') = 'category'
                              AND jsonb_typeof(cited_urls) = 'array'
                              AND jsonb_array_length(cited_urls) > 0) AS geo_category_owned_citations_30d,
           COUNT(*) FILTER (WHERE query_type = 'branded') AS geo_branded_checks_30d,
           COUNT(*) FILTER (WHERE query_type = 'branded' AND brand_mentioned) AS geo_branded_mentions_30d
    FROM geo_latest
    GROUP BY site_id
),
brain_agg AS (
    SELECT i.site_id,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt') AS brain_total_items,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt'
                              AND i.json_ld IS NOT NULL
                              AND i.json_ld::text NOT IN ('null', '[]', '{}')) AS brain_json_ld_count,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt'
                              AND i.url ~* '(/pricing|/plans?|/packages?|/subscriptions?)') AS hub_pricing_urls,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt'
                              AND i.url ~* '(/vs/|/vs$|/compare|/comparison|/alternatives|/switch)') AS hub_comparison_urls,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt'
                              AND i.url ~* '(/faq|/faqs|/faq$|/help|/questions)') AS hub_faq_urls,
           COUNT(*) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt'
                              AND (i.asset_type = 'blog_post' OR i.url ~* '(/blog|/blogs|/articles|/guides?|/learn|/resources)')) AS hub_blog_urls,
           MAX(i.last_synced_at) FILTER (WHERE COALESCE(i.slug, '') <> 'llms.txt') AS latest_brain_sync_at
    FROM site_brain_items i
    GROUP BY i.site_id
),
brain_types AS (
    SELECT i.site_id,
           ARRAY_AGG(DISTINCT tt ORDER BY tt) FILTER (WHERE tt IS NOT NULL AND tt <> '') AS brain_schema_types
    FROM site_brain_items i
    CROSS JOIN LATERAL jsonb_path_query(i.json_ld, '$.**."@type"') AS v
    CROSS JOIN LATERAL jsonb_array_elements_text(
        CASE WHEN jsonb_typeof(v) = 'array' THEN v ELSE jsonb_build_array(v) END
    ) AS tt
    WHERE i.json_ld IS NOT NULL
      AND COALESCE(i.slug, '') <> 'llms.txt'
    GROUP BY i.site_id
),
search_agg AS (
    SELECT site_id,
           COUNT(*) FILTER (WHERE source = 'gsc' AND grain = 'daily' AND metric_date >= CURRENT_DATE - INTERVAL '30 days') AS gsc_daily_rows_30d,
           COUNT(*) FILTER (WHERE source = 'ga4' AND grain = 'daily' AND metric_date >= CURRENT_DATE - INTERVAL '30 days') AS ga4_daily_rows_30d,
           COUNT(*) FILTER (WHERE source = 'bing' AND grain = 'daily' AND metric_date >= CURRENT_DATE - INTERVAL '30 days') AS bing_daily_rows_30d
    FROM search_performance_metrics
    GROUP BY site_id
),
cro_latest AS (
    SELECT DISTINCT ON (site_id) site_id, overall_score, created_at
    FROM cro_ux_audits
    WHERE audit_status = 'ok'
    ORDER BY site_id, created_at DESC, id DESC
)
SELECT
    s.site_id,
    s.tenant_id,
    s.domain,
    s.canonical_host,
    s.niche,
    s.market_json,
    s.parent_domain,
    s.is_active,
    s.gsc_property,
    s.ga4_property_id,
    lp.plan_created_at,
    COALESCE(lp.p0_count, 0) AS p0_count,
    COALESCE(lp.p1_count, 0) AS p1_count,
    COALESCE(lp.p2_count, 0) AS p2_count,
    lp.plan_evidence,
    lw.weekly_audited_at,
    lw.weekly_aeo_score,
    lw.weekly_findings,
    ls.live_openaeo_at,
    ls.live_openaeo_summary,
    ls.live_aeo_at,
    ls.live_aeo_summary,
    COALESCE(ga.geo_category_checks_30d, 0) AS geo_category_checks_30d,
    COALESCE(ga.geo_category_mentions_30d, 0) AS geo_category_mentions_30d,
    COALESCE(ga.geo_category_owned_citations_30d, 0) AS geo_category_owned_citations_30d,
    COALESCE(ga.geo_branded_checks_30d, 0) AS geo_branded_checks_30d,
    COALESCE(ga.geo_branded_mentions_30d, 0) AS geo_branded_mentions_30d,
    COALESCE(ba.brain_total_items, 0) AS brain_total_items,
    COALESCE(ba.brain_json_ld_count, 0) AS brain_json_ld_count,
    COALESCE(bt.brain_schema_types, ARRAY[]::text[]) AS brain_schema_types,
    COALESCE(ba.hub_pricing_urls, 0) AS hub_pricing_urls,
    COALESCE(ba.hub_comparison_urls, 0) AS hub_comparison_urls,
    COALESCE(ba.hub_faq_urls, 0) AS hub_faq_urls,
    COALESCE(ba.hub_blog_urls, 0) AS hub_blog_urls,
    ba.latest_brain_sync_at,
    COALESCE(lw.weekly_findings->'site_brain'->'keyword_mentions', '{}'::jsonb) AS keyword_mentions,
    COALESCE(lw.weekly_findings->'sample_pages_meta'->'json_ld_types',
             lw.weekly_findings->'schema_types') AS live_schema_types,
    COALESCE((
        SELECT bool_or(d LIKE 'aeo_probe_failed%')
        FROM jsonb_array_elements_text(COALESCE(lw.weekly_findings->'data_gaps', '[]'::jsonb)) AS d
    ), FALSE) AS aeo_probe_failed,
    COALESCE(
        (lw.weekly_findings->'llms_txt'->>'present')::boolean,
        EXISTS (SELECT 1 FROM site_brain_items li WHERE li.site_id = s.site_id AND li.slug = 'llms.txt')
    ) AS llms_txt_present,
    COALESCE(sa.gsc_daily_rows_30d, 0) AS gsc_daily_rows_30d,
    COALESCE(sa.ga4_daily_rows_30d, 0) AS ga4_daily_rows_30d,
    COALESCE(sa.bing_daily_rows_30d, 0) AS bing_daily_rows_30d,
    cl.overall_score AS latest_cro_score,
    cl.created_at AS latest_cro_at
FROM sites s
LEFT JOIN latest_plan lp ON lp.site_id = s.site_id
LEFT JOIN latest_weekly lw ON lw.site_id = s.site_id
LEFT JOIN latest_snap ls ON ls.site_id = s.site_id
LEFT JOIN geo_agg ga ON ga.site_id = s.site_id
LEFT JOIN brain_agg ba ON ba.site_id = s.site_id
LEFT JOIN brain_types bt ON bt.site_id = s.site_id
LEFT JOIN search_agg sa ON sa.site_id = s.site_id
LEFT JOIN cro_latest cl ON cl.site_id = s.site_id
WHERE s.is_active;

-- 3. GEO discovery <-> readiness join ----------------------------------------
CREATE OR REPLACE VIEW v_site_geo_readiness AS
SELECT
    h.site_id,
    h.domain,
    h.geo_category_checks_30d AS category_checks,
    h.geo_category_mentions_30d AS category_mentions,
    CASE WHEN h.geo_category_checks_30d > 0
         THEN ROUND((h.geo_category_mentions_30d::numeric / h.geo_category_checks_30d) * 100, 2)
    END AS category_rate,
    h.geo_branded_checks_30d AS branded_checks,
    h.geo_branded_mentions_30d AS branded_mentions,
    h.geo_category_owned_citations_30d AS owned_url_citations,
    jsonb_build_object(
        'pricing', h.hub_pricing_urls,
        'comparison', h.hub_comparison_urls,
        'faq', h.hub_faq_urls,
        'blog', h.hub_blog_urls
    ) AS hub_urls,
    h.keyword_mentions,
    h.brain_json_ld_count,
    h.brain_total_items,
    CASE WHEN jsonb_typeof(h.live_schema_types) = 'array' THEN h.live_schema_types
         ELSE COALESCE(h.weekly_findings->'schema_types', '[]'::jsonb) END AS live_schema_types,
    h.aeo_probe_failed,
    h.llms_txt_present,
    array_remove(ARRAY[
        CASE WHEN h.hub_pricing_urls = 0 AND h.hub_comparison_urls = 0 AND h.hub_faq_urls = 0
             THEN 'hub_urls_missing' END,
        CASE WHEN h.geo_category_checks_30d > 0 AND h.geo_category_owned_citations_30d = 0
             THEN 'no_owned_url_cited' END,
        CASE WHEN h.aeo_probe_failed THEN 'aeo_probe_unverified' END,
        CASE WHEN h.brain_json_ld_count > 0
              AND (h.aeo_probe_failed
                   OR COALESCE(jsonb_array_length(
                        CASE WHEN jsonb_typeof(h.live_schema_types) = 'array' THEN h.live_schema_types
                             ELSE h.weekly_findings->'schema_types' END
                      ), 0) = 0)
             THEN 'schema_live_vs_brain_mismatch' END
    ], NULL) AS blockers
FROM v_site_health_signals h;

-- 4. GSC / GA4 / Bing readiness (SQL metadata proxy; env fallback resolved in worker/correlate.py) --
CREATE OR REPLACE VIEW v_site_search_readiness AS
SELECT
    h.site_id,
    h.domain,
    (sc.site_id IS NOT NULL) AS has_site_credentials,
    COALESCE(sc.has_gsc_read OR sc.has_ga4_read, FALSE) AS has_site_google_creds,
    COALESCE(sc.has_gsc_read, FALSE) AS has_site_gsc_flag,
    COALESCE(sc.has_ga4_read, FALSE) AS has_site_ga4_flag,
    (NULLIF(BTRIM(h.gsc_property), '') IS NOT NULL) AS gsc_property_set,
    (NULLIF(BTRIM(h.ga4_property_id), '') IS NOT NULL) AS ga4_property_set,
    (COALESCE(sc.has_gsc_read OR sc.has_ga4_read, FALSE)
        AND NULLIF(BTRIM(h.gsc_property), '') IS NOT NULL) AS gsc_ready,
    (COALESCE(sc.has_gsc_read OR sc.has_ga4_read, FALSE)
        AND NULLIF(BTRIM(h.ga4_property_id), '') IS NOT NULL) AS ga4_ready,
    (h.bing_daily_rows_30d > 0) AS bing_ready,
    h.gsc_daily_rows_30d,
    h.ga4_daily_rows_30d,
    h.bing_daily_rows_30d,
    h.weekly_findings->'gsc_sync' AS latest_gsc_sync
FROM v_site_health_signals h
LEFT JOIN site_credentials sc ON sc.site_id = h.site_id;

-- 5. Grants -------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_app') THEN
        GRANT SELECT, INSERT ON site_audit_snapshots TO seo_app;
        GRANT SELECT ON v_site_health_signals, v_site_geo_readiness, v_site_search_readiness TO seo_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'seo_worker') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON site_audit_snapshots TO seo_worker;
        GRANT SELECT ON v_site_health_signals, v_site_geo_readiness, v_site_search_readiness TO seo_worker;
    END IF;
END $$;
