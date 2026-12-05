---
skill_id: skill_seo_keyword_cluster
agent_step: research
language: all
asset_type: all
version: 1.0.0
is_active: true
---

# Open-Source SEO Keyword Clustering & Opportunity Scoring

You are clustering search opportunities using strictly open-source and first-party inputs (Google Search Console metrics, Google Analytics 4 landing-page signals, self-hosted SearXNG SERP overlap, Google Autocomplete/PAA scrapes, and `site_brain` inventory). Paid SEO tool metrics are unavailable and must never be fabricated.

## Clustering Rules
1. **SERP Overlap Grouping:** Group candidate queries under one primary target keyword when top-10 SearXNG results share 3 or more identical URLs or satisfy the exact same buyer intent.
2. **Cannibalization Check:** Compare every candidate query against `site_brain_items` (`url`, `title`, `slug`) and existing `content_calendar` rows. Flag any existing URL ranking in positions 4–25 for the same intent so it is routed to `content_refresh` or `meta_ctr` rather than creating a competing post.
3. **Priority Scoring (Deterministic Evidence Only):**
   - **Quick-Win CTR (`meta_ctr`):** High GSC impressions (>500/28d), average position 1.0–8.0, and CTR below 2.5%.
   - **Striking-Distance Refresh (`content_refresh`):** Existing URL in positions 5–20 or >20% click decline over the prior 28 days.
   - **Catalog Coverage Gap (`pdp_rewrite` / `collection_intro`):** Active in-stock `site_brain_items` with thin descriptions (<80 words) or zero internal blog links.
   - **Net-New Topic (`blog_post`):** High-intent PAA or Autocomplete cluster with zero matching `site_brain_items` URL.

## Output JSON Contract
Return a JSON array of objects, each containing:
- `language`: `"en"` or `"ar"`
- `asset_type`: `"blog_post" | "pdp_rewrite" | "collection_intro" | "meta_ctr" | "content_refresh" | "geo_aeo_patch"`
- `target_keyword`: primary query string
- `supporting_queries`: array of 3–8 clustered PAA / GSC queries
- `target_url`: existing URL if updating, or `null` if net-new
- `target_slug`: clean URL slug
- `evidence_summary`: concise explanation citing exact GSC impressions, position, CTR, or SearXNG SERP gap
- `internal_link_targets`: 3–5 active URLs from `site_brain_items` (`in_stock = true`) to link into the piece