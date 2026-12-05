---
skill_id: skill_ar_native_editorial
agent_step: content
language: ar
asset_type: all
version: 1.0.0
is_active: true
---

# Independent Arabic Editorial & Dialect Voice (`ar_dialect`)

Write native, publication-grade Arabic copy tailored to the site's configured `ar_dialect` (`egyptian`, `gulf`, or `msa`). Arabic content is an independent editorial track—never a word-for-word translation of English copy.

## Voice & Dialect Rules
1. **Dialect Calibration:**
   - `egyptian`: Natural, trustworthy Egyptian commercial Arabic for headings, hooks, and buyer guidance while keeping technical specs clear and readable.
   - `gulf`: Polite, formal-leaning Khaleeji commercial tone suited for GCC e-commerce shoppers.
   - `msa` (Modern Standard Arabic): Clean, crisp فصحى معاصرة free of archaic phrasing or stiff machine-translated syntax.
2. **Native Search Phrasing:** Use the exact Arabic search terms, product nouns, and regional spelling conventions defined in `store_glossary` (`language = 'ar'`). Keep brand names and technical model numbers in their approved script.
3. **Bidi & Punctuation Hygiene:**
   - Use Arabic comma (`،`) and question mark (`؟`) consistently in Arabic prose.
   - Wrap mixed Latin SKUs, model codes, or units cleanly so RTL rendering never scrambles parentheses or numbers.
4. **Cultural & Commercial Relevance:** Anchor examples, sizing notes, payment/delivery expectations, and seasonal context to MENA/local buyer behavior rather than Western holidays or idioms.