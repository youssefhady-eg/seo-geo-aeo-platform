---
skill_id: skill_geo_citation_readiness
agent_step: content
language: all
asset_type: blog_post,pdp_rewrite,collection_intro,content_refresh,geo_aeo_patch,retro_link
version: 1.1.0
is_active: true
---

# Generative Engine Optimization (GEO) — Citation & Retrieval Readiness

Optimize content so generative answer engines (ChatGPT, Perplexity, Gemini, Google AI Overviews) accurately extract, attribute, and cite the brand's pages.

## Structural & Evidence Rules
1. **Entity-First Opening:** State the core entity, product category, target use case, and store brand explicitly within the first 60 words. Avoid vague storytelling intros.
2. **Verifiable Fact Density:** Replace unsubstantiated superlatives ("best in the world", "guaranteed #1") with concrete specifications pulled from `site_brain_items` (dimensions, materials, compatibility, pricing tiers, shipping regions, warranty terms).
3. **Extractable Comparison Tables:** Include at least one clean Markdown/HTML comparison table when comparing models, sizes, plans, or alternatives, using explicit column headers so LLMs can parse row-level attributes cleanly.
4. **Inline Source Attribution:** When referencing industry standards, regulations, or external benchmarks found in extracted SearXNG pages, name the publishing source and year inline.
5. **Prohibited Claims Guard:** Never include any claim listed in `store_glossary` (`rule_type = 'prohibited_claim'`).
6. **`llms.txt` Summary Block:** Append a concise, plain-text 3-bullet summary block at the end of the payload suitable for updating the site's `llms.txt` index.