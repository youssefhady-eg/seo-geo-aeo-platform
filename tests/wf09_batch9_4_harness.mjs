// Batch 9.4 JS harness: data-driven alias resolution, unmatched-brand clarification, sparse-site grounding.
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/09_telegram_site_brain_chat.json', import.meta.url), 'utf8'));
if (!(Array.isArray(wf.nodes) && wf.nodes.length > 20 && wf.nodes.some((n) => n.name === 'Load Site Brain Q&A Context'))) {
  console.log('SKIP legacy WF09 harness: 87-node internals archived at commit 214dd04; active WF 09 is thin relay');
  process.exit(0);
}
const nodes = Object.fromEntries(wf.nodes.map((n) => [n.name, n]));
const codeOf = (name) => {
  const node = nodes[name];
  assert.ok(node && node.parameters && node.parameters.jsCode, `missing code node ${name}`);
  return node.parameters.jsCode;
};
const evalJs = codeOf('Evaluate LLM Intent');
const extractJs = codeOf('Extract QA Search Tokens');
const buildJs = codeOf('Build Site Brain Q&A Prompt');
const formatJs = codeOf('Format Site Brain Q&A Reply');
const INVIS_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/;
const stripInvisible = (s) => String(s ?? '').replace(/[\u200E\u200F\u202A-\u202E\u2066-\u2069\u200B-\u200D\uFEFF]/g, '');
const stripTags = (s) => stripInvisible(String(s ?? '').replace(/<[^>]+>/g, ''))
  .replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

const SITES = [
  { domain: '69r7r7a.shop', aliases: ['رحرحة', 'r7r7a', '69r7r7a', '69 r7r7a', '69_r7r7a'] },
  { domain: 'boostrank.net', aliases: ['بوست رانك', 'بوسترانك', 'boostrank'] },
  { domain: 'vondera.app', aliases: ['فونديرا', 'vondera'] },
];
const ADMIN = {
  user_id: 'e88611fd-e48f-4017-87c5-585e2f3f0428', tenant_id: '095cba5f-1db0-4b7a-82d1-565da2af3be9',
  chat_id: 6473789279, telegram_user_id: 6473789279,
  permitted_domains: SITES.map((s) => s.domain), permitted_sites: SITES,
};
const runEval = (raw_text, cls, sites = SITES) => {
  const ctx = { ...ADMIN, raw_text, permitted_domains: sites.map((s) => s.domain), permitted_sites: sites };
  const $ = () => ({ first: () => ({ json: ctx }) });
  return new Function('$', '$json', evalJs)($, { content: JSON.stringify(cls) })[0].json;
};
const runExtract = (ctx) => {
  const $input = { first: () => ({ json: ctx }) };
  return new Function('$input', extractJs)($input)[0].json;
};

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

test('alias detection/normalization resolves Arabic variants, mixed Latin, and multi-word aliases', () => {
  const cases = [
    ['ايه اسعار رحرحة ؟', '69r7r7a.shop'],
    ['ايه اسعار رحرحه ؟', '69r7r7a.shop'],
    ['what are the issues with 69 R7R7A?', '69r7r7a.shop'],
    ['ايه اسعار فونديرا ؟', 'vondera.app'],
    ['ايه اسعار بوست رانك ؟', 'boostrank.net'],
    ['ايه اسعار بوسترانك ؟', 'boostrank.net'],
  ];
  for (const [raw, expected] of cases) {
    const out = runEval(raw, { intent: 'site_brain_qa', domain: '', reply_language: /[\u0600-\u06FF]/.test(raw) ? 'ar' : 'en' });
    assert.equal(out.route_mode, 'site_brain_qa', raw);
    assert.equal(out.qa_domain, expected, raw);
    const ex = runExtract({ ...ADMIN, raw_text: raw, qa_domain: '' });
    assert.equal(ex.qa_domain, expected, 'extract: ' + raw);
    assert.equal(ex.unmatched_brand, false, 'extract unmatched false: ' + raw);
    const label = expected.split('.')[0];
    assert.ok(ex.qa_keywords.includes(label), `domain label token must lock SQL for ${raw}: ${ex.qa_keywords}`);
  }
});

test('alias mention overrides a wrong LLM domain guess', () => {
  const out = runEval('ايه مشاكل 69r7r7a.shop؟', { intent: 'site_brain_qa', domain: 'vondera.app', reply_language: 'ar' });
  assert.equal(out.route_mode, 'site_brain_qa');
  assert.equal(out.qa_domain, '69r7r7a.shop');
  const out2 = runEval('ايه اسعار رحرحة ؟', { intent: 'site_brain_qa', domain: 'vondera.app', reply_language: 'ar' });
  assert.equal(out2.qa_domain, '69r7r7a.shop');
});

test('zero hardcoded client domains/brand aliases inside executed WF09 JS', () => {
  const allJs = [evalJs, extractJs, buildJs, formatJs].join('\n');
  for (const needle of ['69r7r7a.shop', 'vondera.app', 'boostrank.net', 'r7r7a', 'رحرحة', 'فونديرا']) {
    assert.equal(allJs.includes(needle), false, 'hardcoded client token in JS: ' + needle);
  }
});

test('unmatched brand -> clean RBAC clarification listing permitted sites (no wrong-site Q&A)', () => {
  const q = 'ايه اسعار رحرحة ؟ وايه مشاكلهم في الـ SEO حاليا مع الاسباب وياريت كمان تديني SEO Plan';
  // Admin has all sites: unmatched external placeholder brand must clarify and list all permitted sites
  let out = runEval('ايه اسعار شوبفاي ؟', { intent: 'site_brain_qa', domain: '', args: {}, reply_language: 'ar' });
  assert.equal(out.route_mode, 'clarify');
  assert.equal(out.qa_domain, '');
  assert.match(out.reply_text, /<code>69r7r7a\.shop<\/code>/);
  assert.match(out.reply_text, /<code>vondera\.app<\/code>/);
  assert.match(out.reply_text, /<code>boostrank\.net<\/code>/);
  // External tenant granted only vondera.app asking about the unmatched alias -> clarify, not vondera answer
  const vonderaOnly = [{ domain: 'vondera.app', aliases: ['فونديرا', 'vondera'] }];
  out = runEval(q, { intent: 'site_brain_qa', domain: '', args: {}, reply_language: 'ar', clarify_question: 'هل تقصد موقع معين؟' }, vonderaOnly);
  assert.equal(out.route_mode, 'clarify');
  assert.equal(out.qa_domain, '');
  assert.match(out.reply_text, /<code>vondera\.app<\/code>/);
  assert.equal(out.reply_text.includes('69r7r7a.shop'), false, 'must not leak unpermitted site');
  // variance: braand-unknown placeholder
  out = runEval('ايه اسعار براند-غير-موجود ؟', { intent: 'site_brain_qa', domain: '', reply_language: 'ar' });
  assert.equal(out.route_mode, 'clarify');
  assert.equal(out.qa_domain, '');
  // clean HTML chips: zero invisibles inside <code>, isolates balanced outside, tags balanced
  for (const reply of [
    runEval('ايه اسعار شوبفاي ؟', { intent: 'site_brain_qa', domain: '', reply_language: 'ar' }).reply_text,
    runEval(q, { intent: 'site_brain_qa', domain: '', reply_language: 'ar' }, vonderaOnly).reply_text,
  ]) {
    for (const m of reply.matchAll(/<code>([\s\S]*?)<\/code>/g)) assert.equal(INVIS_RE.test(m[1]), false, 'invisible in code');
    assert.equal((reply.match(/<code>/g) || []).length, (reply.match(/<\/code>/g) || []).length);
    assert.equal((reply.match(/\u2066/g) || []).length, (reply.match(/\u2069/g) || []).length);
  }
  // Extract marks unmatched external brand and does not single-site fallback to vondera
  const ex = runExtract({ ...ADMIN, permitted_domains: ['vondera.app'], permitted_sites: vonderaOnly, raw_text: q, qa_domain: '' });
  assert.equal(ex.qa_domain, '');
  assert.equal(ex.unmatched_brand, true);
});

test('generic multi-site question with no brand still routes site_brain_qa (not clarification)', () => {
  const en = runEval('what are your pricing plans?', { intent: 'site_brain_qa', domain: '', reply_language: 'en' });
  assert.equal(en.route_mode, 'site_brain_qa');
  assert.equal(en.qa_domain, '');
  const ar = runEval('ايه اسعار الباقات؟', { intent: 'site_brain_qa', domain: '', reply_language: 'ar' });
  assert.equal(ar.route_mode, 'site_brain_qa');
  assert.equal(ar.qa_domain, '');
});

// ---------------- sparse-site grounding (Build prompt + Format Q&A) ----------------
const ctxSparse = {
  reply_language: 'ar', raw_text: 'ايه اسعار رحرحة ؟ وايه مشاكلهم في الـ SEO حاليا مع الاسباب',
  chat_id: 6473789279, qa_domain: '69r7r7a.shop',
  permitted_domains: ['69r7r7a.shop', 'boostrank.net', 'vondera.app'], permitted_sites: SITES,
};
const sparseRows = [{
  domain: '69r7r7a.shop', url: 'https://69r7r7a.shop', title: '69 R7R7A — the gallery',
  meta_description: '69 R7R7A is an Egyptian upcycling studio making one-of-one pieces by hand in Cairo.',
  asset_type: 'page', language: 'en', score: 0, snippet: '69 R7R7A — the gallery',
  total_pages: 1, blog_count: 0, page_count: 1, llms_txt_excerpt: '69 R7R7A is an Egyptian upcycling studio.',
  site_audits: [], site_sync_state: [{ domain: '69r7r7a.shop', latest_sync_at: '2026-12-21T00:56:37Z' }],
  resolved_site_id: '293c505b-bdac-4f1e-8e1d-1c0b364a11d1', search_metrics_30d: null,
  site_health: [{
    domain: '69r7r7a.shop', brain_total_items: 1, brain_json_ld_count: 0, llms_txt_present: true,
    live_openaeo_at: '2026-12-21T00:44:53Z', plan_created_at: null, p0_count: 0, p1_count: 0, p2_count: 0,
    geo_category_checks_30d: 0, geo_category_mentions_30d: 0, geo_category_owned_citations_30d: 0,
    geo_branded_checks_30d: 0, geo_branded_mentions_30d: 0, latest_cro_score: null, latest_cro_at: null,
    hub_pricing_urls: 0, hub_comparison_urls: 0, hub_faq_urls: 0, hub_blog_urls: 0,
    gsc_daily_rows_30d: 0, ga4_daily_rows_30d: 0, bing_daily_rows_30d: 0,
    live_openaeo_summary: {
      domain: '69r7r7a.shop', homepage_status: 200, robots_status: 404, sitemap_urls: 0, pricing_status: 404,
      llms_txt_status: 404, aeo_surface_score: 68.0, sample_json_ld_types: [], unverified_probes: [],
      problems: [
        "Homepage raw HTML has only 22 characters of text. AI crawlers that don't run JavaScript see an almost empty page.",
        'No JSON-LD schema on the homepage (Organization / SoftwareApplication).',
        'No canonical tag on the homepage.',
        'No sitemap found (checked robots.txt and /sitemap.xml).',
      ],
    },
  }],
}];
const runBuild = () => {
  const $ = () => ({ first: () => ({ json: ctxSparse }) });
  const $input = { all: () => sparseRows.map((j) => ({ json: j })) };
  return new Function('$', '$input', buildJs)($, $input)[0].json;
};

test('sparse site prompt grounds empty pricing + real measured blockers; never borrows another site', () => {
  const built = runBuild();
  const sys = built.qa_request.messages[0].content;
  const user = built.qa_request.messages[1].content;
  assert.ok(sys.includes('pricing is not available in the crawled data'), sys);
  assert.ok(sys.includes('Never invent, estimate or borrow prices from another site'), sys);
  assert.ok(sys.includes('SITE HEALTH & SPARSE-SITE EVIDENCE'), sys);
  assert.ok(user.includes('Sites in scope: 69r7r7a.shop'), user);
  assert.ok(user.includes('No pricing line detected in matched pages.'), user);
  assert.ok(user.includes('22 characters of text'), user);
  assert.ok(user.includes('No JSON-LD schema'), user);
  assert.ok(user.includes('No canonical tag'), user);
  assert.ok(user.includes('No sitemap found'), user);
  assert.ok(user.includes('Technical SEO plan / CWV: unverified'), user);
  assert.ok(user.includes('GEO unverified'), user);
  assert.equal(user.includes('799'), false, 'must not include Vondera pricing');
  assert.equal(user.includes('1,499'), false, 'must not include Vondera pricing');
  assert.equal(user.includes('vondera.app'), false, 'must not include another site in sparse prompt');
  assert.equal(built.pricing.numbers.length, 0);
});

test('sparse-site reply keeps measured blockers without inventing/borrowing pricing', () => {
  const built = runBuild();
  const rawReply = `الأسعار
لا توجد معلومات عن الأسعار في الصفحات الممسوحة حاليا لموقع 69r7r7a.shop.

مشاكل الـ SEO الحالية
• 🔴 حرج (P0) — الصفحة الرئيسية HTML خام 22 حرف فقط
الدليل: Homepage raw HTML has only 22 characters of text.
• 🟠 مهم (P1) — لا يوجد JSON-LD
الدليل: No JSON-LD schema on the homepage.
• 🟠 مهم (P1) — لا يوجد canonical
الدليل: No canonical tag on the homepage.
• 🟠 مهم (P1) — لا يوجد sitemap
الدليل: No sitemap found (checked robots.txt and /sitemap.xml).`;
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctxSparse }) });
  const out = new Function('$', '$json', formatJs)($, { content: rawReply })[0].json.text;
  const plain = stripTags(out);
  assert.ok(plain.includes('لا توجد معلومات عن الأسعار'), plain);
  assert.ok(plain.includes('22 characters'), plain);
  assert.ok(plain.includes('JSON-LD'), plain);
  assert.ok(plain.includes('canonical'), plain);
  assert.ok(plain.includes('sitemap'), plain);
  assert.equal(plain.includes('799'), false);
  assert.equal(plain.includes('1,499'), false);
  assert.equal(plain.includes('vondera.app'), false);
  for (const m of out.matchAll(/<code>([\s\S]*?)<\/code>/g)) assert.equal(INVIS_RE.test(m[1]), false);
  assert.equal((out.match(/<b>/g) || []).length, (out.match(/<\/b>/g) || []).length);
  assert.equal((out.match(/<code>/g) || []).length, (out.match(/<\/code>/g) || []).length);
});

console.log(`\n${passed} batch-9.4 WF09 JS harness tests passed`);
