// Batch 3 JS harness: non-branded GEO queries, PSI 429 handling, hub URL counts.
// Run on the host:  node tests/wf03_batch3_harness.mjs
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/03_weekly_audit_cwv_geo_aeo.json', import.meta.url), 'utf8'));
const codeOf = (name) => {
  const node = wf.nodes.find((n) => n.name === name);
  assert.ok(node && node.parameters && node.parameters.jsCode, `missing code node ${name}`);
  return node.parameters.jsCode;
};
const dollar = (ctx) => (name) => {
  const val = ctx[name];
  const items = (Array.isArray(val) ? val : [val]).map((j) => ({ json: j }));
  return {
    item: items[0],
    first: () => items[0],
    all: () => items,
  };
};
const fakeInput = (items) => ({ all: () => items, first: () => items[0], item: items[0], last: () => items[items.length - 1] });
const env = { SEARXNG_URL: 'http://searxng:8080' };

function runSync(name, ctx, jsonInput = {}, inputItems = null) {
  const fn = new Function('$', '$json', '$input', '$env', codeOf(name));
  return fn(dollar(ctx), jsonInput, fakeInput(inputItems || [{ json: {} }]), env);
}
async function runGeo(ctx, httpStub) {
  const body = codeOf('GEO Citation Probes');
  const fn = new Function('$', '$json', '$input', '$env', 'return (async function () {\n' + body + '\n}).call(this);');
  const site = ctx['Load Active Sites'];
  return fn.call({ helpers: { httpRequest: httpStub } }, dollar(ctx), {}, fakeInput([{ json: site }]), env);
}

// ---- live-site fixtures (top titles / language counts from site_brain_items) ----
const VONDERA_TITLES = [
  'انشاء متجر الكتروني في مصر بدون عمولة | فونديرا',
  'من نحن | فونديرا، منصة التجارة العربية لمصر والمنطقة',
  'أكاديمية فونديرا | اتعلّم التجارة الإلكترونية بالعربي',
  'متجر تطبيقات فونديرا | تطبيقات وقوالب للمتجر',
  'Vondera Brand | Logo, Colors and Type',
  'الوظائف | انضم لفريق فونديرا',
  'سجل التحديثات | الجديد في فونديرا',
  'تواصل مع فونديرا | دعم عبر واتساب والهاتف والبريد',
  'انشاء متجر الكتروني في مصر مجانًا خطوة بخطوة 2027 | فونديرا',
  'حذف حساب Vondera POS | فونديرا',
  'توثيق Storefront API | مطوري فونديرا',
  'منظومة فونديرا | الدفع والشحن والرسائل في منصة واحدة',
  'ڤـي كوميونيتي: مجتمع التجار في مصر | فونديرا',
  'ڤـي دومين: احجز نطاقك بالجنيه المصري | فونديرا',
  'ڤـي فانل: قمع مبيعات وصفحات هبوط | فونديرا',
  'ڤـي إن بوكس: كل رسائل عملائك في صندوق واحد | فونديرا',
  'ڤـي ميديا: مشترو إعلانات موثوقون | فونديرا',
  'ڤـي باي: بوابة دفع للمتاجر الإلكترونية | فونديرا',
  'Vondera POS: كاشير لمحلك مربوط بمتجرك | فونديرا',
  'ڤـي شيب: أكثر من 50 شركة شحن لمتجرك | فونديرا',
  'منشئ المتاجر الإلكترونية في مصر | فونديرا',
  'منصة تجارة إلكترونية للبراندات اللي بتكبر | فونديرا',
  'تكاملات فونديرا: شركات الشحن وبوابات الدفع والتطبيقات | فونديرا',
  'ربط أدين بمتجرك الإلكتروني (Adyen) | فونديرا',
  'ربط Any Time بمتجرك الإلكتروني | فونديرا',
];
const BOOSTRANK_TITLES = [
  'Ecommerce Marketing Agency Egypt | SEO & Ads – Boost & Rank',
  'Sign in · Boost & Rank',
  'Blog · Boost & Rank',
  'دليل إعلانات جوجل للمتاجر الإلكترونية في مصر (Pillar) · Boost & Rank',
  'دليل إعلانات فيسبوك وإنستجرام للمتاجر في مصر · Boost & Rank',
  'Meta Ads for E-commerce in Egypt: Complete Guide · Boost & Rank',
];

const vonderaSite = {
  site_id: 'v1', domain: 'vondera.app', chat_id: 1, niche: 'E-commerce platform for Egypt and MENA online stores',
  ar_enabled: true, en_enabled: true, market_json: {},
  total_pages: 160, page_count: 116, blog_post_count: 44, missing_meta_count: 0, missing_meta_title_count: 0, thin_pages_count: 2,
  pricing_url_count: 1, comparison_url_count: 14, blog_url_count: 44, faq_url_count: 0,
  pricing_keyword_pages: 61, comparison_keyword_pages: 32, faq_keyword_pages: 21,
  language_counts: { ar: 159, en: 1 }, top_titles: VONDERA_TITLES, latest_sync_at: new Date().toISOString(),
  child_site_count: 0, child_sites: [], sample_pages: [], utility_urls_indexed: [],
};
const boostrankSite = {
  ...vonderaSite, site_id: 'b1', domain: 'boostrank.net', chat_id: 2, niche: 'SEO, GEO & AEO automation platform',
  total_pages: 6, page_count: 2, blog_post_count: 4,
  pricing_url_count: 1, comparison_url_count: 1, blog_url_count: 4, faq_url_count: 0,
  language_counts: { en: 4, ar: 2 }, top_titles: BOOSTRANK_TITLES,
};

const baseAeo = {
  aeo_score: 90, issues: [],
  canonical_origin: { requested_url: 'https://vondera.app/', canonical_url: 'https://www.vondera.app/', canonical_host: 'www.vondera.app', redirect_hops: 1, apex_redirects_to_www: true },
  llms_txt: { status: 200, present: true, bytes: 1000, lines: 40, unverified: false },
  llms_full_txt: { status: 200, present: true, bytes: 5000, lines: 120, unverified: false },
  sample_pages_meta: { json_ld_types: ['Organization'] },
  ai_bot_checks: { baseline: { ok: true }, bots: {}, blocked_search_bots: [], unverified_bots: [], has_edge_block: false },
  unverified_probes: [],
};
const okPsi = {
  lighthouseResult: { categories: { performance: { score: 0.7 } }, audits: { 'largest-contentful-paint': { numericValue: 3100 }, 'cumulative-layout-shift': { numericValue: 0.05 } } },
  loadingExperience: { overall_category: 'AVERAGE', metrics: { INTERACTION_TO_NEXT_PAINT: { percentile: 180 }, LARGEST_CONTENTFUL_PAINT_MS: { percentile: 2500 }, CUMULATIVE_LAYOUT_SHIFT_SCORE: { percentile: 4 } } },
};

function merge(site, aeo, psi, geo = { geo_probes: [] }) {
  const out = runSync('Merge CWV & AEO Findings', {
    'Load Active Sites': site,
    'Run Worker AEO/GEO Audit': aeo,
    'PageSpeed Insights v5 Check': psi,
    'GEO Citation Probes': geo,
    'Sync GSC & Bing Metrics': { gsc: { status: 'ok' }, bing: { status: 'ok' } },
  });
  return out[0].json;
}
function formatWithPlan(merged, plan) {
  const out = runSync(
    'Format & Chunk Technical Plan',
    { 'Merge CWV & AEO Findings': merged },
    {},
    [{ json: { content: JSON.stringify(plan) } }],
  );
  return out[0].json;
}

let passed = 0;
async function test(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log('ok  -', name);
  } catch (err) {
    console.error('FAIL -', name);
    console.error(err);
    process.exitCode = 1;
  }
}
const hasArabic = (s) => /[\u0600-\u06FF]/.test(s);
const norm = (s) => String(s || '').toLowerCase().replace(/[\u064B-\u065F\u0670\u0640]/g, '').replace(/[أإآٱ]/g, 'ا').replace(/ة/g, 'ه').replace(/[ىئ]/g, 'ي');

await test('vondera: category queries are Arabic, non-branded, 4-5 queries + branded probe separate', async () => {
  const stub = async () => ({ results: [] });
  const out = await runGeo({ 'Load Active Sites': vonderaSite }, stub);
  const geo = out[0].json;
  assert.equal(geo.geo_language, 'ar');
  assert.ok(geo.geo_queries.length >= 4 && geo.geo_queries.length <= 5, `category queries: ${geo.geo_queries.length}`);
  for (const q of geo.geo_queries) {
    assert.ok(hasArabic(q), `query not Arabic: ${q}`);
    assert.ok(!norm(q).includes(norm('فونديرا')), `category query leaks brand: ${q}`);
    assert.ok(!q.toLowerCase().includes('vondera'), `category query leaks latin brand: ${q}`);
  }
  assert.ok(geo.geo_queries.some((q) => q.includes('متجر الكتروني')), `topic from titles expected: ${JSON.stringify(geo.geo_queries)}`);
  const catProbes = geo.geo_probes.filter((p) => p.query_type === 'category');
  const branded = geo.geo_probes.filter((p) => p.query_type === 'branded');
  assert.equal(catProbes.length, geo.geo_queries.length);
  assert.equal(branded.length, 1);
  assert.equal(branded[0].query_text, 'فونديرا');
  assert.equal(geo.geo_branded_query, 'فونديرا');
});

await test('boostrank: category queries are English, zero boostrank brand tokens', async () => {
  const stub = async () => ({ results: [] });
  const out = await runGeo({ 'Load Active Sites': boostrankSite }, stub);
  const geo = out[0].json;
  assert.equal(geo.geo_language, 'en');
  assert.ok(geo.geo_queries.length >= 4 && geo.geo_queries.length <= 5);
  for (const q of geo.geo_queries) {
    assert.ok(!q.toLowerCase().includes('boostrank'), `category query leaks brand: ${q}`);
    assert.ok(!q.includes('Boost & Rank'), `category query leaks brand: ${q}`);
  }
  assert.ok(geo.geo_queries.some((q) => q.includes('SEO, GEO & AEO automation platform')));
  const branded = geo.geo_probes.filter((p) => p.query_type === 'branded');
  assert.equal(branded.length, 1);
  assert.equal(branded[0].query_text, 'boostrank');
});

await test('branded probe never inflates the discovery mention rate', async () => {
  // category queries return no brand mentions; the branded query does mention the brand
  const stub = async (opts) => {
    if (String(opts.qs.q) === 'boostrank') {
      return { results: [{ url: 'https://boostrank.net/', title: 'Boost & Rank — homepage', content: 'official' }] };
    }
    return { results: [{ url: 'https://other.example/a', title: 'unrelated', content: 'nothing' }] };
  };
  const out = await runGeo({ 'Load Active Sites': boostrankSite }, stub);
  const geo = out[0].json;
  const m = merge(boostrankSite, baseAeo, okPsi, geo);
  const summary = m.audit_context.geo_citation_summary;
  assert.equal(summary.brand_mentioned, false, 'category discovery mention rate must exclude branded probe');
  assert.equal(summary.branded.brand_mentioned, true);
  assert.equal(summary.branded.ok, 1);
});

await test('PSI 429 -> psi_status quota_exceeded, no CWV metrics, data gap recorded', async () => {
  const psi429 = { error: { code: 429, message: 'Quota exceeded for quota metric Queries' } };
  const m = merge(vonderaSite, baseAeo, psi429);
  assert.equal(m.psi_status, 'quota_exceeded');
  assert.equal(m.audit_context.cwv.psi_status, 'quota_exceeded');
  assert.equal(m.audit_context.cwv.lcp_ms, null);
  assert.equal(m.lcp, null);
  assert.ok(m.data_gaps.includes('psi_quota_exceeded: PageSpeed Insights unavailable — Lighthouse lab CWV metrics are NOT measured; do NOT create LCP/CLS/CWV defects'));
  const plan = {
    executive_summary: 'x',
    p0_critical: [{ title: 'LCP 5.1s is too slow', fix: 'Improve LCP by optimizing the hero image', urls: [] }],
    p1_high: [{ title: 'CLS above 0.1', fix: 'Fix layout shift on the homepage', urls: [] }],
    p2_medium: [{ title: 'Add FAQ schema', fix: 'Add FAQPage JSON-LD', urls: [] }],
  };
  const out = formatWithPlan(m, plan);
  const finalPlan = JSON.parse(out.plan_json);
  const dropped = JSON.parse(out.dropped_items);
  assert.equal(finalPlan.p0_critical.length, 0);
  assert.equal(finalPlan.p1_high.length, 0);
  assert.equal(finalPlan.p2_medium.length, 1);
  assert.deepEqual(dropped.map((d) => d.reason), ['psi_quota_exceeded', 'psi_quota_exceeded']);
  assert.ok(out.summary_html.includes('PSI quota_exceeded'));
});

await test('hub flags come from URL-path counts, keyword mentions reported separately', async () => {
  const m = merge(vonderaSite, baseAeo, okPsi);
  const sb = m.audit_context.site_brain;
  assert.equal(sb.urls.pricing, 1);
  assert.equal(sb.urls.comparison, 14);
  assert.equal(sb.keyword_mentions.pricing, 61);
  assert.equal(sb.hubs.pricing, true);
  assert.equal(sb.hubs.comparison, true);
  assert.equal(sb.hubs.faq, false, '0 FAQ URL-paths -> hub false even with 21 body keyword mentions');
});

await test('multi-site run: 2 sites in one pass survive Merge -> Format -> Expand (no collapse to 1 item)', async () => {
  const geoA = { site_id: 'v1', domain: 'vondera.app', geo_language: 'ar', geo_queries: ['أفضل منصة'], geo_branded_query: 'فونديرا', geo_probes: [{ query_text: 'أفضل منصة', query_type: 'category', probe_status: 'ok', brand_mentioned: false, cited_urls: [], total_results: 3 }] };
  const geoB = { site_id: 'b1', domain: 'boostrank.net', geo_language: 'en', geo_queries: ['best seo'], geo_branded_query: 'boostrank', geo_probes: [{ query_text: 'best seo', query_type: 'category', probe_status: 'ok', brand_mentioned: false, cited_urls: [], total_results: 3 }] };
  const ctx = {
    'Load Active Sites': [vonderaSite, boostrankSite],
    'Run Worker AEO/GEO Audit': [baseAeo, baseAeo],
    'PageSpeed Insights v5 Check': [okPsi, okPsi],
    'GEO Citation Probes': [geoA, geoB],
    'Sync GSC & Bing Metrics': [{ gsc: { status: 'ok' } }, { gsc: { status: 'ok' } }],
  };
  const merged = runSync('Merge CWV & AEO Findings', ctx, {}, [{ json: geoA }, { json: geoB }]);
  assert.equal(merged.length, 2, `Merge must emit 2 items, got ${merged.length}`);
  assert.deepEqual(merged.map((m) => m.json.domain), ['vondera.app', 'boostrank.net']);

  const plan = { executive_summary: 'x', p0_critical: [], p1_high: [], p2_medium: [{ title: 'Add FAQ schema', fix: 'Add FAQPage JSON-LD', urls: [] }] };
  const formatted = runSync(
    'Format & Chunk Technical Plan',
    { 'Merge CWV & AEO Findings': merged.map((m) => m.json) },
    {},
    merged.map(() => ({ json: { content: JSON.stringify(plan) } })),
  );
  assert.equal(formatted.length, 2, `Format must emit 2 items, got ${formatted.length}`);
  assert.ok(formatted[0].json.summary_html.includes('vondera.app'));
  assert.ok(formatted[1].json.summary_html.includes('boostrank.net'));
  assert.equal(formatted[0].json.chat_id, vonderaSite.chat_id);

  const chunks = runSync('Expand Telegram Chunks', {}, {}, formatted.map((f) => ({ json: f.json })));
  assert.ok(chunks.length >= 2, `Expand must emit chunks for both sites, got ${chunks.length}`);
  const texts = chunks.map((c) => c.json.text).join('\n');
  assert.ok(texts.includes('vondera.app') && texts.includes('boostrank.net'), 'both sites must be messaged');
});

console.log(`\n${passed} batch-3 JS harness tests passed`);
