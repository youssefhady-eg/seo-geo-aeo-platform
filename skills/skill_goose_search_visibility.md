---
skill_id: skill_goose_search_visibility
agent_step: research
language: all
asset_type: all
version: 1.0.0
is_active: true
---

# Search Visibility & Technical SEO Playbooks (Adapted from gooseworks-ai/goose-skills)

## improve-search-visibility

# Human version

Get the search work you asked for: an SEO audit, competitor gaps, a topic map, domain metrics, a plan for templated pages, or an AI-answer visibility check. The report shows the evidence, the priorities and what remains unknown. Changes stay drafts for review.

---

# Agent version

## What you get

One readable, linked report containing the requested deliverable. An audit returns the requested number of ranked fixes; a topic map shows the pillar, supporting pages and links; a pSEO plan includes the templates and data needed to build useful page sets. SEO metrics are obtained and shown when access allows, with missing data stated plainly. Finished copy and code belong in the report's closing editor section; new-page briefs use the existing page-map shape.

## Before you start

1. **Identify the job from the request** using `references/seo-jobs.md`. An explicit request controls the scope, domains, topic and count. Run only the relevant branch; an SEO audit, metrics comparison or cold-brew cluster does not require an AI-answer survey. A mixed ask combines the relevant sections in one report.
2. **Setup and evidence:** use the `marketing-guide` skill (`../marketing-guide/SKILL.md`) §1–2 and its `research-pattern.md`. The job line is "I check your search visibility through it." Read the relevant brand-brain chapters (2 products, 5 audience, 7 competitors, 8 search terms, 9 differences, 17 accounts/tools), using `brand_knowledge_browse` / `brand_knowledge_read` / `brand_knowledge_search` when listed, else `brand_read`, `competitor_read` and `knowledge_search`. Read earlier search work and the last matching job record through the `run-memory` skill (`../run-memory/SKILL.md`) with `references/run-memory.md`. Ask only for a necessary fact that these sources cannot supply. A named subject can be mapped without a site or rival set; use the known brand workspace without inventing brand-specific relevance.
3. **Read the claims contract** through the `claims-gate` skill (`../claims-gate/SKILL.md`) when drafting factual site copy, profiles or listing text. Research findings cite their sources; recommendations are not approved advertising claims.

## Steps

### 1. Gather the free evidence for the requested job

Load `references/seo-jobs.md` and complete its selected branch. Use public pages, sitemaps, feeds, available connectors and the host's search/fetch/browser. Open sources this run; record date, scope and method. Earlier numbers are a dated comparison, never today's evidence.

- **Site or technical audit:** use the `improve-search-visibility-page-and-foundation-check` skill (`../improve-search-visibility-page-and-foundation-check/SKILL.md`) and `references/foundation-check.md`. Inventory the site, then check the requested scope with coverage stated. Diagnose technical issues here; hand implementation to engineering.
- **Competitor ranking/topic gaps, subject clusters or pSEO:** use the matching section of `references/seo-jobs.md`, reusing `references/rival-content-map.md` and `references/page-map.md`. A page-type count is not a ranking or topic-gap result.
- **Domain metrics, and metric support for an audit/gap/pSEO plan:** use `references/seo-data.md`. Obtain the relevant available metrics and show them; a missing source is a visible prerequisite, not a substitute number.
- **AI-answer visibility:** do `references/free-pass.md`, including the `improve-search-visibility-question-set`, `improve-search-visibility-citation-check`, `improve-search-visibility-entity-footprint` and, for apps, `improve-search-visibility-store-listing-audit` skills (their sibling `../<slug>/SKILL.md` files). Use the exact sampling and comparison rules in `references/citation-protocol.md` and `references/run-memory.md`.

**Done:** the selected branch's required output can be supported, or each missing piece has a specific access/evidence reason. An unavailable metric source does not stop free audit or planning work.

### 2. Deliver the result and the decisions left in one turn

Write and deliver the report now through the `write-report` skill (`../write-report/SKILL.md`), using `references/report-template.md`. Lead with the answer to the actual request: the audit's leading finding, the rival gaps, the topic architecture, the metrics table's conclusion or the recommended page family. A visibility check leads with this run's counts per checked engine. On repeat runs, add 3–5 lines on what changed from comparable evidence.


### 3. Complete approved data reads and update the same report

Use `references/seo-data.md` for managed SEO data and `references/citation-protocol.md` for Google/AI checks. Read the live schema before calling; stop at the approved ceiling and record every charge. Re-deliver the same report with the new evidence. A declined top-up leaves the free result standing and names the remaining limitation.

### 4. Rank and finish the requested work

Use `references/prioritising.md`. Honor the requested count; when unspecified, use ten priorities for an audit and five this-week fixes for a recurring visibility check. Return fewer only when the evidence supports fewer, explaining why. The count never limits the audit inventory, a complete topic map or the planned page families.

For fixes, use the `improve-search-visibility-fix-writer` skill (`../improve-search-visibility-fix-writer/SKILL.md`) and run the claims gate over factual draft copy. Findings state affected URLs/templates, evidence, impact, action, owner and how to verify. Where implementation details are unavailable, provide a precise engineering handoff instead of guessed code. New-page briefs follow `references/page-map.md`; a cluster or pSEO plan need not include full articles or a brief for every proposed URL.

### 5. Save, check and close

Run write-report's checks plus the applicable branch's acceptance checks in `references/seo-jobs.md`. Deliver one clickable report and its saved brand copy; state a save failure plainly. Save the selected working artifacts below through the `save-to-brain` skill (`../save-to-brain/SKILL.md`), reading before write. Save the matching job record through run-memory; only marketer-stated rules go through the `save-learning` skill (`../save-learning/SKILL.md`) with prefix `[search YYYY-MM-DD]`.


## Approval gates

- **Publishing:** drafts only. Pages, profiles, listings and crawler settings stay unchanged.
- **Structural changes:** proposals with risk, verification and undo; implementation needs approval.
- **Claims and rival names:** public copy passes claims-gate and respects the marketer's naming stance.
- **Outreach:** inclusion/correction requests are drafts, never sent; no hidden affiliation or fake reviews.

## Output and write-back

| Artifact | Where | Reader |
|---|---|---|
| Site inventory and audit findings | `search/audits/<date>.md` | next audit; engineering |
| Topic/ranking gaps | `search/gaps/<date>.md` | make-content briefs; next gap check |
| Topic map | `search/clusters/<topic-slug>.md` | make-content; next map update |
| pSEO blueprint | `search/pseo/<date>-<subject>.md` | engineering and make-content; next planning run |
| Dated metric evidence | `search/metrics/<date>.md` | this report and the next comparable check |
| Roadmap and question set, when used | `search/page-map.md` (supersede); `search/questions.md` | next run |
| Ranked fixes and new-page briefs | `search/fixes/<date>.md`; `search/briefs/<page-slug>.md`. Preserve the "For your email program — review requests" section when present | marketer; next run; make-content; email-lifecycle |
| Verbatim AI answers | `search/visibility/<date>-runs.md` (not imported) | next visibility check |
| Run record | `runs/improve-search-visibility/<job>/[<subject>/]<date>.md` (keep-history), per `references/run-memory.md` | next run of the same job |

## Done when

- The requested audit, gap table, topic map, metrics comparison, pSEO blueprint or visibility check is delivered with its branch's evidence and completion checks satisfied.
- Requested counts are honored when supported; scope and inaccessible evidence are explicit. Unavailable numeric data stays unavailable, never inferred from page counts or AI mentions.
- The report is readable, opens from its link and is saved to the brand, or the save failure is stated. No live changes or sends occurred.

## Out of scope

Full pages/articles and video drafts → make-content, using the briefs. Paid search → run-paid-campaigns. Organic revenue attribution → analyze-performance. Marketplace feeds/listings and review replies remain uncovered. Link-building campaigns and PR remain outside this job; individual inclusion requests may be drafted. Engineering implements migrations, faceted-navigation changes and speed fixes after reviewing the diagnosis and risk; identifying those SEO issues belongs in this audit.

---

## improve-search-visibility-citation-check

# citation-check

**Reads:** `search/questions.md`; `../improve-search-visibility/references/citation-protocol.md`; the last run record's per-question snapshot (`../improve-search-visibility/references/run-memory.md`); the canonical brand facts from the brain (for accuracy checks on brand questions); the tracked competitor list.

**Does:**
2. **Run** — ChatGPT once per question and three times for the key questions; AI Overview and AI Mode once each when Google allows; Google page one once per question in the top-up; pasted: 5 questions (up to 4 key questions + at least one brand question), ChatGPT twice, AI Overview and AI Mode once each. New chat per question, memory off, never the brand name in non-brand prompts. Wait for each answer to finish (protocol's wait rule); unfinished answers are retried once, never scored as misses.
3. **Only this run's observations count.** An earlier run's answers are the baseline from the last run record (`../improve-search-visibility/references/run-memory.md`): shown as "last checked <date>" beside today's reading and compared only like with like (same question version, same route and location, the noise rule there), never counted in today's numbers or tables. A surface not checked today says "not checked today".
4. **Record** every run with the full field list; save verbatim answers. Note whether ChatGPT searched (sources shown) — answers without search come from training memory.
5. **Classify** every cited URL by source type. For brand questions, list each stated fact and compare it to the brain: correct / wrong (quote both) / not on file.
6. **Score** each row (named k of N, won/partial/lost/no-brand answer, prominence, stable or unstable), then mention rate per surface and stage, own-citation rate, third-party coverage and share of voice against the brands the engines named. Won = ≥ ⅔ of runs; unstable = some but not all; one run is never stable.

**Never:** reports one run as fact; passes an organic or API read off as what buyers see in the AI apps; ranks the brand "#2 in ChatGPT".

---

## improve-search-visibility-entity-footprint

# entity-footprint

**Reads:** `../improve-search-visibility/references/entity-and-local.md`; the canonical facts from the brain (name, one-liner, category, founding facts, domain, pricing, locations); brand-question accuracy errors from the citation check and the sources they traced to.

**Does:**
1. Confirm the canonical facts with the human if the brain lacks any (never guess founding year, HQ, NAP).
2. Pick the five profiles that matter for this type (always include any profile an engine cited for a wrong fact). Read each public page with the host's fetch where allowed (never G2, Capterra, Trustpilot or Amazon — they forbid automated collection; blocked or no fetch → ask for a screenshot, else "not checked"); mark complete / inconsistent / missing / unclaimed and list mismatches.
3. Local: per location (worst 2–3 first on a large chain) the Business Profile fields, NAP across directories, review count, average, recency and reply rate.
4. Write each correction as exact field values plus how to edit (claim steps, vendor portal, suggest-an-edit). Review gaps → a review-request brief addressed to email-lifecycle. No reply drafts: replying to reviews is not covered yet (say so plainly).

**Writes:** the entity table and candidate fixes.
**Never:** drafts a Wikipedia article; adds an unsourced Wikidata item; suggests fake or gated reviews or incentives tied to a positive rating (a platform's own disclosed programme is fine); adds keywords to a Business Profile name.

---

## improve-search-visibility-fix-writer

# fix-writer

**Reads:** `../improve-search-visibility/references/finished-fix-examples.md`, `../improve-search-visibility/references/gap-to-fix.md`, `../improve-search-visibility/references/prioritising.md`; `../improve-search-visibility/references/page-map.md`; the page map row the fix or brief comes from; the brand's voice; product records; the CMS and who ships (from intake). Claims are decided by the `claims-gate` skill (`../claims-gate/SKILL.md`), run over every finished fix in SKILL step 4 — this atom never decides a claim itself.

**Does:**
0. Honor the request's count and job scope from `../improve-search-visibility/references/seo-jobs.md`. A technical finding with insufficient code/CMS access gets an exact engineering handoff (affected URLs, observed defect, proposed outcome, verification and risk/undo), not guessed implementation. Use `Agent: <time> - Human: <active time>` when estimating work.
1. Write the change itself: the exact title/meta/H1/opening paragraph, Q&A block, markup, field values, robots line, listing text or drafted inclusion request — in the CMS's terms (where in Shopify / WordPress / Webflow it goes; markup as an edit to the theme's existing block with live values, never a second hard-coded block).
2. **Facts in the draft:** mark every sentence that states a fact with its source (a "Claims you may use" fact, a product record field, or [PROOF NEEDED]) so the claims gate can keep, rewrite or cut it. The live page supplies plain product facts only (name, price, size, listed ingredients, how to use) — re-read prices from it; ratings and review counts appear only as a "Claims you may use" fact, or in markup that mirrors reviews shown on the page. **The brand's own marketing lines are claims too** ("closes the loop", "self-improving", "growth outcomes" from the site, the kit description or value props): without sign-off they are cut or rewritten to plain facts, or shown as `[needs your sign-off: …]` — never pasted into fix copy as ready to publish. **No comparison table or outreach line about a rival** unless each cell comes from that rival's own page, read this run and cited; otherwise leave the rival out. Competitor facts come only from the competitor's own page, read this run and cited with its date — never from a list or a review site — and only if the human allows naming rivals.
3. **Two versions of every fix.** For the report's "What to do" section, plain words only: what changes and where, who does it and how long, why it is a priority (the gap it closes, said as the buyer question it fixes — never a question id), how we'll know it worked. For the report's last section, "For whoever edits your site": the finished copy, field values or code and exactly where it goes, plus time to show, risk and undo.
4. **Page briefs** ("needed" rows of the page map, listed separately from this week's visibility fixes) to `search/briefs/<page-slug>.md` in the exact shape in `../improve-search-visibility/references/page-map.md` (make-content's brief input).

**Writes:** both versions into the report, the working copy into `search/fixes/<date>.md`; brief files. Briefs name the questions they answer in words, not ids.
**Never:** "add an FAQ", "improve E-E-A-T" or any instruction without the finished text; invented stats, prices, dates or reviews; FAQ markup promised as a rich result.

---

## improve-search-visibility-page-and-foundation-check

# page-and-foundation-check

**Reads:** `../improve-search-visibility/references/foundation-check.md`, `../improve-search-visibility/references/gap-to-fix.md`; the requested audit scope (`../improve-search-visibility/references/seo-jobs.md`) or gap rows and nearest pages for a visibility check; sitemap/crawl inventory and Search Console export when available.

**Does (free checks first):**
2. **Per page:** status and redirects, canonical, robots meta and header, content visible without JavaScript, title/H1/meta, the answer-first opening, structured data validity and match with visible text, field speed data where available, internal links in.
3. **Compare with the winner (when relevant to the job):** for each lost key question, the passage the engine lifted from the winning page vs the brand's page — what the winner states that the brand does not.
4. **Near-winners:** from available Search Console or clearly labelled managed SEO/query evidence, queries around positions 4–15; high impressions/low click rate only from own performance data. For an audit, include relevant queries beyond a prior AI question set.
5. For technical audits, include the foundation reference's applicable migration, facet, rendering and competing-page checks. State sample coverage; implement nothing live. Mark everything pass / fail / not checked. Use the host's own fetch or shell; what it cannot see goes to a short developer checklist — never a technical question to the human. Read the theme's existing structured data before proposing any.

**Writes:** the foundation table and per-page notes for the report; candidate fixes (blockers flagged) for fix ranking.
**Never:** marks an item passed that it did not see; proposes a structural change (robots, redirects, noindex, URL change) as anything but a proposal with risk and undo.

---

## improve-search-visibility-question-set

# question-set


**Does:**
0. **Cover every audience the site sells to.** If the site sells to more than one buyer or carries more than one positioning, include questions for each, so the decisions message can ask which buyer to win.
1. Re-run: reuse the saved set, then **top it up to the mix** — at least 3 brand-accuracy questions and every audience the site sells to — before anything runs; propose at most 3 other additions or swaps with reasons; keep ids stable — the same id always means the same words: a reworded question gets a new id and the old one is marked `retired (reworded → Q<n>, v<N>)`, so the next run never compares different wordings.
2. First run: draft 18–20 candidates across the stage mix in both forms, never with the brand name in non-brand questions; 3–6 brand-accuracy questions always; local variants per city for physical businesses.
3. Score value (buying intent 1–5, `../improve-search-visibility/references/question-list.md`) × winnability (1–3) provisionally with a one-line reason each; drop to the best 12–15. A brand name that is a common word always carries the category in brand questions. Pre-launch: category questions plus one name-collision question only.
4. **Cluster and weight.** Group the questions into clusters (one cluster = one page that should answer them); with a Search Console export, sum each cluster's impressions as its demand weight and add any high-impression query the list missed. These clusters are the page map's rows.
5. **Pick the key questions yourself** (the 3–5 highest value × winnability) and run the set — no approval before the free pass. The first message shows the set grouped by cluster for edits; edits apply to the paid top-up and the next runs.

**Writes:** `search/questions.md` in the saved-set format (version, date, country, language, engines, runs·route line, the table with a cluster column).
**Never:** invents search volumes or "how many people ask this". Demand comes from Search Console, Google Trends or autocomplete (free), Keyword Planner when the brand shares it, or a vendor prompt-volume estimate the brand already has — always labelled with its source, estimates as estimates; otherwise "no demand data, ranked by judgment".

---

## improve-search-visibility-store-listing-audit

# store-listing-audit

**Reads:** `../improve-search-visibility/references/app-store-listing.md`; the store links from Before-you-start step 4's lookup (ask only if not found); the iOS keyword field (asked — not public); the "best app for X" rows from the citation check; product facts from the brain.

**Does:**
0. Before release: write the launch-day listing (name, subtitle, keywords, short description, first three captions, with counts) and skip the comparison of ratings.
1. Read the public listings (host fetch; blocked or no fetch → ask for screenshots) for the brand and three competitors: name/title, subtitle/short description, description opening, first three screenshots and captions, rating and count, recent review themes.
2. Write the rewrite table: field · now · proposed · count · why — following the indexing rules; every product statement kept only if the claims gate allows it (SKILL step 4) — captions like "works offline" or "never jolts" are claims.
3. Rating below ~4.3: an engineering ticket for the native rating prompt after a positive moment.
4. Note that iOS name, subtitle and keywords ship with the next app version.

**Writes:** the listing fix (candidate for the five) and the audit table for the report.
**Never:** uses rival trademarks; claims a keyword rank it cannot see.
