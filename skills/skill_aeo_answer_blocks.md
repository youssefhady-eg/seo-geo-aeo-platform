---
skill_id: skill_aeo_answer_blocks
agent_step: content
language: all
asset_type: blog_post,pdp_rewrite,collection_intro,content_refresh,geo_aeo_patch,retro_link
version: 1.1.0
is_active: true
---

# Answer Engine Optimization (AEO) — Direct Answer Blocks & JSON-LD

Format headings, answer paragraphs, and structured data to capture featured snippets, People Also Ask (PAA) boxes, and voice/AI direct answers.

## Formatting Rules
1. **Question-Based H2/H3 Headings:** Convert informational subheadings into exact natural-language questions matching PAA and conversational queries.
2. **40–60 Word Direct Answer Block:** Immediately beneath each question H2/H3, write a self-contained, objective 40–60 word answer paragraph that directly answers the question in sentence one before expanding with supporting bullets or steps.
3. **Ordered Lists for Processes:** Use numbered `<ol>` steps (5–8 words per step lead) for any "how to", setup, sizing, or care sequence.
4. **Valid JSON-LD Generation:** Put the valid Schema.org JSON-LD strictly in the separate `json_ld` JSON key (NEVER inside `body_html` or `<script>` tags), matching the asset type:
   - `blog_post`: `Article` + `FAQPage` (mirroring the exact visible Q&A headings and 40–60 word answers).
   - `pdp_rewrite`: `Product` + `Offer` (using verified `site_brain_items` price/stock/image fields) + `FAQPage` if buyer questions are present.
   - `collection_intro`: `CollectionPage` + `BreadcrumbList`.
5. **No Schema Hallucination:** Never fabricate aggregate star ratings, review counts, or prices not present in `site_brain_items`.