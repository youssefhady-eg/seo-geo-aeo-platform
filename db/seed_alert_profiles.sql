-- ==============================================================================
-- Seed the 5 Built-In Daily Alert Profiles
-- ==============================================================================

INSERT INTO alert_profiles (alert_profile_id, name, description, rules_json) VALUES
(
    '01_critical_only',
    '01 · Critical Only',
    'Low-traffic or dormant sites: HTTP 5xx, accidental noindex on revenue pages, robots.txt disallow-all, or broken sitemap.',
    '{"ga4_drop_pct": null, "gsc_pos_drop": null, "check_http_5xx": true, "check_noindex": true, "check_robots": true, "check_sitemap": true, "check_day7_index": false}'::jsonb
),
(
    '02_conservative',
    '02 · Conservative (Default)',
    'Steady e-commerce stores: GA4 organic drop >30%, top-10 query drop >=5 positions, plus Profile 01 site-guard checks.',
    '{"ga4_drop_pct": 30, "gsc_pos_drop": 5, "gsc_pos_scope": 10, "check_http_5xx": true, "check_noindex": true, "check_robots": true, "check_sitemap": true, "check_day7_index": false}'::jsonb
),
(
    '03_balanced_growth',
    '03 · Balanced Growth',
    'Active 15-30 post/month stores: GA4 drop >20%, top-20 query drop >=4 positions, CWV mobile Poor, or Day 7 non-indexed posts.',
    '{"ga4_drop_pct": 20, "gsc_pos_drop": 4, "gsc_pos_scope": 20, "check_http_5xx": true, "check_noindex": true, "check_robots": true, "check_sitemap": true, "check_cwv_poor": true, "check_day7_index": true}'::jsonb
),
(
    '04_high_velocity',
    '04 · High-Velocity (50+ Posts/Mo)',
    'High-volume & launch stores: GA4 drop >15%, top-20 query drop >=3 positions, Day 3/7 indexing stalls, or broken internal links.',
    '{"ga4_drop_pct": 15, "gsc_pos_drop": 3, "gsc_pos_scope": 20, "check_http_5xx": true, "check_noindex": true, "check_robots": true, "check_sitemap": true, "check_cwv_poor": true, "check_day3_index": true, "check_day7_index": true, "check_broken_links": true}'::jsonb
),
(
    '05_custom',
    '05 · Custom Thresholds',
    'Enterprise or SLA tenants using per-site custom_alert_rules JSON in PostgreSQL.',
    '{"use_site_custom_rules": true}'::jsonb
)
ON CONFLICT (alert_profile_id) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    rules_json = EXCLUDED.rules_json;