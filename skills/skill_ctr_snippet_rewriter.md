---
skill_id: skill_ctr_snippet_rewriter
agent_step: content
language: all
asset_type: meta_ctr
version: 1.0.0
is_active: true
---

# High-CTR Meta Title & Description Rewriter

Rewrite meta titles and meta descriptions for URLs ranking in GSC positions 1–12 with high impressions and below-benchmark CTR.

## Constraints
1. **Meta Title Length:**
   - English: 50–60 characters (hard cap 62 characters).
   - Arabic: 45–58 characters (accounting for wider glyph rendering).
   - Place the primary target query near the front, followed by a concrete qualifier (price range, spec, year, or category benefit) and brand name if space permits.
2. **Meta Description Length:**
   - English: 140–155 characters (hard cap 160 characters).
   - Arabic: 130–150 characters.
   - Include the primary keyword naturally, state a concrete value proposition or answer, and end with an action-oriented close without clickbait.
3. **Anti-Clickbait & Glossary Check:** Match the actual on-page content in `site_brain_items` and obey all `store_glossary` prohibited claims.
4. **Output Format:** Return JSON with `meta_title`, `meta_description`, `char_count_title`, `char_count_description`, and `hypothesis` (one sentence explaining why the new snippet improves CTR over the current title).