// Batch 5 JS harness: WF 03 deterministic CWV evidence bands (INP/LCP/CLS), PSI guard, market context.
// Run on the host:  node tests/wf03_batch5_harness.mjs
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
  return { item: items[0], first: () => items[0], all: () => items };
};
const fakeInput = (items) => ({ all: () => items, first: () => items[0], item: items[0], last: () => items[items.length - 1] });
const env = {};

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

const site = {
  site_id: 'v1', domain: 'vondera.app', niche: 'E-commerce platform for Egypt and MENA online stores',
  chat_id: 1, trigger_source: 'weekly', market_json: {},
  total_pages: 160, page_count: 116, blog_post_count: 44, missing_meta_count: 0, missing_meta_title_count: 0, thin_pages_count: 2,
  pricing_url_count: 1, comparison_url_count: 14, blog_url_count: 44, faq_url_count: 0,
  pricing_keyword_pages: 61, comparison_keyword_pages: 32, faq_keyword_pages: 21,
  latest_sync_at: new Date().toISOString(), child_site_count: 0, child_sites: [], sample_pages: [], utility_urls_indexed: [],
  language_counts: { ar: 159, en: 1 }, ar_enabled: true, en_enabled: true,
  top_titles: [
    'انشاء متجر الكتروني في مصر بدون عمولة | فونديرا',
    'منشئ المتاجر الإلكترونية في مصر | فونديرا',
    'منصة تجارة إلكترونية للبراندات اللي بتكبر | فونديرا',
    'تكاملات فونديرا: شركات الشحن وبوابات الدفع والتطبيقات | فونديرا',
    'متجر تطبيقات فونديرا | تطبيقات وقوالب للمتجر',
    'أكاديمية فونديرا | اتعلّم التجارة الإلكترونية بالعربي',
    'انشاء متجر الكتروني في مصر مجانًا خطوة بخطوة 2027 | فونديرا',
    'منظومة فونديرا | الدفع والشحن والرسائل في منصة واحدة',
  ],
};
const aeo = {
  aeo_score: 100, issues: [],
  canonical_origin: { requested_url: 'https://vondera.app/', canonical_url: 'https://www.vondera.app/', canonical_host: 'www.vondera.app', redirect_hops: 1, apex_redirects_to_www: true },
  llms_txt: { status: 200, present: true, bytes: 1200, lines: 30, unverified: false },
  llms_full_txt: { status: 404, present: false, unverified: false },
  sample_pages_meta: { json_ld_types: ['Organization'] },
  ai_bot_checks: { baseline: { ok: true }, bots: {}, blocked_search_bots: [], unverified_bots: [], has_edge_block: false },
  unverified_probes: [],
};

// Measured PSI payload mirroring the real 2026-12-20 vondera run: lab LCP 5411 ms, CrUX INP 361 ms, TTFB 450 ms.
const psiVondera = {
  lighthouseResult: {
    categories: { performance: { score: 0.65 } },
    audits: {
      'largest-contentful-paint': { numericValue: 5411 },
      'cumulative-layout-shift': { numericValue: 0.0248 },
      'interaction-to-next-paint': { numericValue: 310 },
      'server-response-time': { numericValue: 450 },
      'total-blocking-time': { numericValue: 610 },
      'largest-contentful-paint-element': {
        details: { items: [{ items: [{ node: { selector: 'main img.hero', snippet: '<img src="/hero.webp" class="hero">' } }] }] },
      },
    },
  },
  loadingExperience: {
    overall_category: 'AVERAGE',
    metrics: {
      LARGEST_CONTENTFUL_PAINT_MS: { percentile: 2290 },
      CUMULATIVE_LAYOUT_SHIFT_SCORE: { percentile: 1 },
      INTERACTION_TO_NEXT_PAINT: { percentile: 361 },
    },
  },
};

function merge(s, a, psi, geo = { geo_probes: [] }) {
  const out = runSync('Merge CWV & AEO Findings', {
    'Load Active Sites': s,
    'Run Worker AEO/GEO Audit': a,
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

await test('Merge extracts exact PSI evidence (LCP/CLS/INP/TTFB/TBT/LCP element) and flags INP 361 ms as P2 Needs Improvement', async () => {
  const m = merge(site, aeo, psiVondera);
  const ev = m.audit_context.cwv_evidence;
  assert.ok(ev && Array.isArray(ev.items), 'cwv_evidence present');
  assert.equal(ev.metrics.lab_lcp_ms, 5411);
  assert.equal(ev.metrics.lab_cls, 0.0248);
  assert.equal(ev.metrics.perf_score, 65);
  assert.equal(ev.metrics.ttfb_ms, 450);
  assert.equal(ev.metrics.lab_tbt_ms, 610);
  assert.ok(ev.metrics.lcp_element.includes('img.hero') || ev.metrics.lcp_element.includes('hero.webp'));
  assert.equal(ev.metrics.crux_inp_ms, 361);
  assert.equal(ev.metrics.crux_inp_status, 'ok');
  const lcp = ev.items.find((i) => i.code === 'lab_lcp_poor');
  assert.ok(lcp && lcp.priority === 'P0' && lcp.title.includes('5411 ms'), 'lab LCP P0 with exact 5411 ms');
  const inp = ev.items.find((i) => i.code === 'crux_inp_ni');
  assert.ok(inp, 'INP 361 ms must produce a deterministic Needs Improvement item');
  assert.equal(inp.priority, 'P2');
  assert.ok(inp.title.includes('361 ms'));
  assert.ok(inp.fix.includes('610 ms'), 'lab TBT cited as bottleneck diagnostic');
  const codes = ev.items.map((i) => i.code);
  assert.deepEqual(codes.sort(), ['crux_inp_ni', 'lab_lcp_poor']);
});

await test('Merge: INP > 500 ms is P1 Poor; no INP item when crux_no_data; no CWV items when PSI not ok', async () => {
  const psiSlowInp = JSON.parse(JSON.stringify(psiVondera));
  psiSlowInp.loadingExperience.metrics.INTERACTION_TO_NEXT_PAINT.percentile = 720;
  const m1 = merge(site, aeo, psiSlowInp);
  const inp1 = m1.audit_context.cwv_evidence.items.find((i) => i.metric === 'inp');
  assert.ok(inp1 && inp1.priority === 'P1' && inp1.title.includes('720 ms'));

  const psiNoCrux = JSON.parse(JSON.stringify(psiVondera));
  delete psiNoCrux.loadingExperience;
  const m2 = merge(site, aeo, psiNoCrux);
  assert.equal(m2.audit_context.cwv_evidence.metrics.crux_inp_status, 'crux_no_data');
  assert.ok(!m2.audit_context.cwv_evidence.items.some((i) => i.metric === 'inp'), 'no INP item when unmeasured');
  assert.ok(m2.audit_context.cwv_evidence.items.some((i) => i.code === 'lab_lcp_poor'));

  const m3 = merge(site, aeo, { error: { code: 429, message: 'Quota exceeded' } });
  assert.equal(m3.audit_context.cwv_evidence.metrics.psi_status, 'quota_exceeded');
  assert.deepEqual(m3.audit_context.cwv_evidence.items, [], 'no deterministic CWV items when PSI did not run');
});

await test('Format keeps deterministic INP P2, enriches LLM LCP item with exact 5411 ms, and stores evidence in plan_json', async () => {
  const m = merge(site, aeo, psiVondera);
  const llmPlan = {
    executive_summary: 'x',
    p0_critical: [{ title: 'LCP exceeds 4000ms', fix: 'Optimize images and server response.', urls: ['https://www.vondera.app/'] }],
    p1_high: [],
    p2_medium: [],
  };
  const out = formatWithPlan(m, llmPlan);
  const finalPlan = JSON.parse(out.plan_json);
  assert.equal(finalPlan.p0_critical.length, 1);
  assert.ok(/5411/.test(`${finalPlan.p0_critical[0].title} ${finalPlan.p0_critical[0].fix}`), 'exact measured 5411 ms attached');
  assert.ok(finalPlan.p0_critical[0].fix.includes('TTFB 450 ms') || finalPlan.p0_critical[0].fix.includes('LCP element'), 'element/TTFB diagnostics attached');
  const inpItems = finalPlan.p2_medium.filter((it) => /INP/i.test(it.title));
  assert.equal(inpItems.length, 1, 'deterministic INP P2 item added exactly once');
  assert.ok(inpItems[0].title.includes('361 ms'));
  assert.equal(finalPlan.evidence.lab_lcp_ms, 5411);
  assert.equal(finalPlan.evidence.crux_inp_ms, 361);
  assert.equal(finalPlan.evidence.ttfb_ms, 450);
  assert.equal(finalPlan.evidence.perf_score, 65);
  assert.ok(finalPlan.evidence.lcp_element, 'LCP element preserved');
  assert.ok(out.summary_html.includes('Measured CWV evidence:'));
  assert.ok(out.summary_html.includes('Lighthouse lab LCP 5411 ms'));
  assert.ok(out.summary_html.includes('CrUX field INP 361 ms'));
});

await test('Format: psi quota_exceeded plan stores unverified evidence and adds no CWV items', async () => {
  const m = merge(site, aeo, { error: { code: 429, message: 'Quota exceeded' } });
  const out = formatWithPlan(m, { executive_summary: 'x', p0_critical: [], p1_high: [], p2_medium: [{ title: 'Add FAQ schema', fix: 'Add FAQPage JSON-LD', urls: [] }] });
  const finalPlan = JSON.parse(out.plan_json);
  assert.equal(finalPlan.p0_critical.length, 0);
  assert.equal(finalPlan.p1_high.length, 0);
  assert.equal(finalPlan.p2_medium.length, 1);
  assert.equal(finalPlan.evidence.psi_status, 'quota_exceeded');
  assert.equal(finalPlan.evidence.lab_lcp_ms, null);
  assert.ok(!out.summary_html.includes('Measured CWV evidence:'));
});

await test('GEO market context: derives Egypt from niche when market_json is empty, keeps queries non-branded', async () => {
  const stub = async () => ({ results: [] });
  const out = await runGeo({ 'Load Active Sites': site }, stub);
  const geo = out[0].json;
  assert.equal(geo.geo_language, 'ar');
  assert.ok(geo.geo_queries.length >= 4 && geo.geo_queries.length <= 5);
  assert.ok(geo.geo_queries.every((q) => q.includes('في مصر')), `all category queries carry market context: ${JSON.stringify(geo.geo_queries)}`);
  assert.ok(geo.geo_queries.some((q) => q.includes('متجر الكتروني')));
  for (const q of geo.geo_queries) {
    assert.ok(!q.includes('فونديرا') && !q.toLowerCase().includes('vondera'), `brand leak: ${q}`);
  }
  assert.equal(geo.geo_branded_query, 'فونديرا');
});

await test('GEO market context: explicit market_json.country wins over detection; site without market cues stays generic', async () => {
  const stub = async () => ({ results: [] });
  const explicitSite = { ...site, market_json: { country: 'السعودية', locales: ['ar'] } };
  const g1 = (await runGeo({ 'Load Active Sites': explicitSite }, stub))[0].json;
  assert.ok(g1.geo_queries.every((q) => q.includes('في السعودية')), JSON.stringify(g1.geo_queries));

  const enSite = {
    ...site, site_id: 'b1', domain: 'boostrank.net', niche: 'SEO, GEO & AEO automation platform',
    market_json: {}, language_counts: { en: 4, ar: 2 }, top_titles: ['Ecommerce Marketing Agency Egypt | SEO & Ads – Boost & Rank'],
  };
  // Titles mention Egypt -> detected even in English
  const g2 = (await runGeo({ 'Load Active Sites': enSite }, stub))[0].json;
  assert.ok(g2.geo_queries.every((q) => q.includes(' in Egypt')), JSON.stringify(g2.geo_queries));

  const neutralSite = { ...site, site_id: 'n1', domain: 'shop.example', niche: 'store builder', market_json: {}, language_counts: { en: 5 }, top_titles: ['Store builder docs'] };
  const g3 = (await runGeo({ 'Load Active Sites': neutralSite }, stub))[0].json;
  assert.ok(g3.geo_queries.every((q) => !q.includes(' in ')), JSON.stringify(g3.geo_queries));
});

await test('Batch 11.1: Expand Telegram Chunks reads Format node, preserves chat_id, skips falsy chat_id', async () => {
  const fmtItems = [
    { chat_id: 111, chunks: ['part1', 'part2'], summary_html: 'sum1' },
    { chat_id: null, chunks: ['skip-me'], summary_html: 'skip' },
    { chat_id: 222, chunks: ['only'], summary_html: 'sum2' },
  ];
  const saveOnly = [{ json: { audit_id: 'a1', plan_id: 'p1' } }, { json: { audit_id: 'a2' } }, { json: { audit_id: 'a3' } }];
  const out = runSync('Expand Telegram Chunks', { 'Format & Chunk Technical Plan': fmtItems }, {}, saveOnly);
  assert.equal(out.length, 3);
  assert.deepEqual(out.map((x) => x.json.chat_id), [111, 111, 222]);
  assert.ok(out[0].json.text.startsWith('[Part 1/2]\n'));
  assert.ok(out[1].json.text.startsWith('[Part 2/2]\n'));
  assert.equal(out[2].json.text, 'only');
});

await test('Phase B #1: PSI node calls worker /provenance/psi and maps 429 vs 503 properly', async () => {
  const psiNode = wf.nodes.find((n) => n.id === 'w03_psi');
  assert.ok(psiNode, 'w03_psi node exists');
  assert.equal(psiNode.parameters.method, 'POST');
  assert.equal(psiNode.parameters.url, 'http://worker:8000/provenance/psi');
  assert.equal(psiNode.parameters.genericAuthType, 'httpHeaderAuth');
  assert.equal(psiNode.credentials.httpHeaderAuth.id, '<WORKER_AUTH_CREDENTIAL_ID>');
  assert.equal(psiNode.parameters.options.response.response.neverError, true);
  assert.equal(psiNode.onError, 'continueRegularOutput');
  assert.ok(psiNode.parameters.jsonBody.startsWith('={{ JSON.stringify('));

  const m429 = merge(site, aeo, { error: { code: 429, message: 'psi_quota_exceeded' } });
  assert.equal(m429.psi_status, 'quota_exceeded');
  assert.deepEqual(m429.audit_context.cwv_evidence.items, []);

  const m503 = merge(site, aeo, { error: { code: 503, message: 'psi_backoff' } });
  assert.equal(m503.psi_status, 'unverified');
  assert.deepEqual(m503.audit_context.cwv_evidence.items, []);
});

await test('Batch 11.1: Format & Chunk has no n/ams or N/Ams, escapes lab &amp; field, keeps Lab/CrUX separate, <= 3900 chars', async () => {
  const psiErr = { error: { code: 429, message: 'Quota exceeded' } };
  const mErr = merge(site, aeo, psiErr);
  assert.equal(mErr.cls, null, 'cls must be gated when psiStatus !== ok');
  const fErr = formatWithPlan(mErr, { executive_summary: 'x\ny', p0_critical: [], p1_high: [], p2_medium: [] });
  assert.ok(!fErr.summary_html.includes('n/ams'), 'must not contain n/ams');
  assert.ok(!fErr.summary_html.includes('N/Ams'), 'must not contain N/Ams');
  assert.ok(fErr.summary_html.includes('lab &amp; field'), 'must escape ampersand');
  for (const ch of fErr.chunks) assert.ok(ch.length <= 3900);

  const mOk = merge(site, aeo, psiVondera);
  const fOk = formatWithPlan(mOk, {
    executive_summary: 'Long summary ' + 'word '.repeat(900),
    p0_critical: [{ title: 'Slow CrUX LCP', fix: 'Optimize field LCP.' }],
    p1_high: [],
    p2_medium: [],
  });
  const parsed = JSON.parse(fOk.plan_json);
  const cruxItem = parsed.p0_critical.find((i) => /CrUX/i.test(i.title));
  assert.ok(cruxItem && cruxItem.fix.includes('CrUX field LCP 2290 ms'), 'CrUX item must attach CrUX LCP, not Lab LCP');
  assert.ok(!cruxItem.fix.includes('Lighthouse lab LCP'), 'CrUX item must not be polluted with Lab LCP');
  assert.ok(!fOk.summary_html.includes('N/Ams'));
  for (const ch of fOk.chunks) assert.ok(ch.length <= 3900, `chunk too large: ${ch.length}`);

  // Long <i> summary containing &amp; entities across split boundary must keep intact entities & balanced tags.
  const entitySummary = ('a'.repeat(3770)) + ' &amp; &lt;tag&gt; ' + ('b'.repeat(400));
  const fEnt = formatWithPlan(mOk, { executive_summary: entitySummary, p0_critical: [], p1_high: [], p2_medium: [] });
  for (const ch of fEnt.chunks) {
    assert.ok(ch.length <= 3900, `entity chunk too large: ${ch.length}`);
    const opensB = (ch.match(/<b>/g) || []).length;
    const closesB = (ch.match(/<\/b>/g) || []).length;
    const opensI = (ch.match(/<i>/g) || []).length;
    const closesI = (ch.match(/<\/i>/g) || []).length;
    assert.equal(opensB, closesB, 'unbalanced <b> in chunk');
    assert.equal(opensI, closesI, 'unbalanced <i> in chunk');
    assert.ok(!/&(?:a|am|amp|l|lt|g|gt)?$/.test(ch.replace(/<\/[bi]>$/, '')), 'truncated HTML entity at chunk boundary');
  }
});

console.log(`\n${passed} batch-5 WF03 JS harness tests passed`);
