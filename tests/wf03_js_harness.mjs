// Batch 2 JS harness for WF 03 Code nodes (Merge / Format / GEO Citation Probes).
// Runs on the host with Node:  node tests/wf03_js_harness.mjs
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

const baseSite = {
  site_id: 's1', domain: 'shop.example', niche: 'store builder', chat_id: 1, trigger_source: 'weekly',
  market_json: { pricing_path: '/pricing' },
  total_pages: 160, page_count: 116, blog_post_count: 44, product_count: 0, collection_count: 0,
  missing_meta_count: 0, missing_meta_title_count: 0, thin_pages_count: 2,
  pricing_url_count: 1, comparison_url_count: 14, blog_url_count: 44, faq_url_count: 0,
  pricing_keyword_pages: 61, comparison_keyword_pages: 32, faq_keyword_pages: 21,
  latest_sync_at: new Date().toISOString(), child_site_count: 0, child_sites: [],
  sample_pages: [], utility_urls_indexed: [],
};

const baseAeo = {
  aeo_score: 85, issues: [],
  canonical_origin: {
    requested_url: 'https://shop.example/', canonical_url: 'https://www.shop.example/',
    canonical_host: 'www.shop.example', redirect_hops: 1, apex_redirects_to_www: true,
  },
  llms_txt: { status: 200, present: true, bytes: 1234, lines: 30, unverified: false },
  llms_full_txt: { status: 404, present: false, unverified: false },
  sample_pages_meta: { json_ld_types: ['Organization', 'Product'] },
  ai_bot_checks: {
    baseline: { status_code: 200, ok: true },
    bots: { Googlebot: { status: 'ok', blocked: false }, 'OAI-SearchBot': { status: 'ok', blocked: false } },
    blocked_search_bots: [], unverified_bots: [], has_edge_block: false,
  },
  unverified_probes: [],
};

const psiWithCruxInp = {
  lighthouseResult: {
    categories: { performance: { score: 0.72 } },
    audits: {
      'largest-contentful-paint': { numericValue: 3100 },
      'cumulative-layout-shift': { numericValue: 0.08 },
      'interaction-to-next-paint': { numericValue: 250 },
    },
  },
  loadingExperience: {
    overall_category: 'AVERAGE',
    metrics: {
      INTERACTION_TO_NEXT_PAINT: { percentile: 180 },
      LARGEST_CONTENTFUL_PAINT_MS: { percentile: 2400 },
      CUMULATIVE_LAYOUT_SHIFT_SCORE: { percentile: 5 },
    },
  },
};

const psiWithoutCrux = {
  lighthouseResult: {
    categories: { performance: { score: 0.55 } },
    audits: { 'largest-contentful-paint': { numericValue: 4200 }, 'cumulative-layout-shift': { numericValue: 0.12 } },
  },
};

function merge(site, aeo, psi, geo = { geo_probes: [] }, sync = { gsc: { rows: 1 }, bing: { rows: 1 } }) {
  const out = runSync('Merge CWV & AEO Findings', {
    'Load Active Sites': site,
    'Run Worker AEO/GEO Audit': aeo,
    'PageSpeed Insights v5 Check': psi,
    'GEO Citation Probes': geo,
    'Sync GSC & Bing Metrics': sync,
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

await test('PSI: CrUX INP separated from Lighthouse lab LCP', async () => {
  const m = merge(baseSite, baseAeo, psiWithCruxInp);
  const ctx = m.audit_context;
  assert.equal(ctx.cwv.crux.inp_status, 'ok');
  assert.equal(ctx.cwv.crux.inp_ms, 180);
  assert.equal(ctx.cwv.lcp_ms, 3100);
  assert.equal(ctx.cwv.lcp_source, 'lab');
  assert.equal(ctx.cwv.crux.lcp_ms, 2400);
  assert.equal(ctx.cwv.crux.cls, 0.05);
  assert.equal(ctx.cwv.lab.inp_ms, 250);
  assert.equal(m.perf, 72);
  assert.equal(m.inp, 180);
  assert.equal(m.inp_status, 'ok');
});

await test('PSI: missing CrUX INP -> crux_no_data and no INP defect', async () => {
  const m = merge(baseSite, baseAeo, psiWithoutCrux);
  assert.equal(m.audit_context.cwv.crux.inp_status, 'crux_no_data');
  assert.equal(m.audit_context.cwv.crux.inp_ms, null);
  assert.equal(m.inp_status, 'crux_no_data');
  assert.equal(m.lcp_source, 'lab');
  assert.ok(m.data_gaps.includes('crux_inp_no_data: INP is unmeasured in CrUX — never create a P0-P2 defect for unmeasured INP'));
});

await test('Post-check drops contradicted items (llms present, pages exist, comparisons exist, unmeasured INP)', async () => {
  const m = merge(baseSite, baseAeo, psiWithoutCrux);
  const plan = {
    executive_summary: 'test',
    p0_critical: [
      { title: 'Missing /llms.txt file', fix: 'Publish /llms.txt at the root', urls: ['https://shop.example/llms.txt'] },
      { title: 'Empty crawl — 0 pages synced', fix: 'Run /sync to fetch pages', urls: [] },
    ],
    p1_high: [
      { title: 'Missing comparison pages', fix: 'Create /vs comparison pages', urls: [] },
      { title: 'Poor INP 430ms', fix: 'Reduce main-thread work to improve INP', urls: [] },
    ],
    p2_medium: [
      { title: 'Thin content on 2 pages', fix: 'Expand thin content', urls: ['https://shop.example/blog/a'] },
      { title: 'Publish llms-full.txt', fix: 'Generate llms-full.txt file', urls: [] },
    ],
  };
  const out = formatWithPlan(m, plan);
  const finalPlan = JSON.parse(out.plan_json);
  const dropped = JSON.parse(out.dropped_items);
  // LLM items contradicted by evidence are dropped; deterministic CWV evidence items remain.
  assert.equal(finalPlan.p0_critical.length, 1);
  assert.ok(finalPlan.p0_critical[0].title.includes('4200'), 'deterministic lab LCP 4200 preserved');
  assert.equal(finalPlan.p1_high.length, 1);
  assert.ok(finalPlan.p1_high[0].title.includes('0.12'), 'deterministic lab CLS 0.12 preserved');
  assert.equal(finalPlan.p2_medium.length, 2);
  const reasons = dropped.map((d) => d.reason).sort();
  assert.deepEqual(reasons, ['comparison_pages_exist', 'inp_unmeasured', 'llms_txt_present', 'pages_exist']);
  assert.ok(out.summary_html.includes('Post-check dropped 4'));
  assert.ok(out.summary_html.includes('llms.txt (live):</b> yes'));
});

await test('GEO probes: Arabic brand matching + failed SearXNG probe recorded as failed', async () => {
  const arabicSite = {
    ...baseSite,
    domain: 'فونديرا.store',
    niche: 'منصة متاجر إلكترونية',
    market_json: { country: 'مصر', locales: ['ar'] },
    ar_enabled: true, en_enabled: false,
  };
  let call = 0;
  const stub = async (opts) => {
    call += 1;
    if (call === 1) {
      return {
        results: [
          { url: 'https://www.example.com/a', title: 'أسعار فُونديرا 2026', content: 'باقات منصة فُونديرا للمتاجر' },
          { url: 'https://other.example/b', title: 'مقارنة المنصات', content: 'فونْديرا من أفضل الخيارات' },
        ],
      };
    }
    if (call === 2) throw new Error('connect ECONNREFUSED searxng:8080');
    return { results: [] };
  };
  const out = await runGeo({ 'Load Active Sites': arabicSite }, stub);
  const geo = out[0].json;
  assert.equal(geo.geo_language, 'ar');
  assert.ok(geo.geo_queries.length >= 3 && geo.geo_queries.length <= 5);
  assert.ok(geo.geo_queries.some((q) => q.includes('منصة متاجر إلكترونية')), 'queries derived from niche');
  assert.equal(geo.geo_probes[0].probe_status, 'ok');
  assert.equal(geo.geo_probes[0].brand_mentioned, true, 'Arabic/diacritic brand match (فُونديرا)');
  assert.equal(geo.geo_probes[1].probe_status, 'failed');
  assert.match(geo.geo_probes[1].error, /ECONNREFUSED/);
  assert.equal(geo.geo_probes[1].total_results, 0);

  // Merge must summarize only ok probes and record the failed one as skipped
  const m = merge(baseSite, baseAeo, psiWithoutCrux, geo);
  const okCount = geo.geo_probes.filter((p) => p.probe_status === 'ok' && (p.query_type || 'category') === 'category').length;
  assert.equal(okCount, 4, 'category queries 1,3,4,5 returned valid (possibly empty) results');
  assert.equal(m.audit_context.geo_citation_summary.ok, 4);
  assert.equal(m.audit_context.geo_citation_summary.failed, 1);
  assert.equal(m.audit_context.geo_citation_summary.brand_mentioned, true);
  const fmt = formatWithPlan(m, { executive_summary: 'x', p0_critical: [], p1_high: [], p2_medium: [] });
  assert.ok(fmt.summary_html.includes('probe failed (skipped)'));
  assert.ok(fmt.summary_html.includes('1 failed/unverified, not recorded as misses'));
});

await test('Evidence rules: unverified probes and empty Site Brain', async () => {
  const emptySite = {
    ...baseSite,
    total_pages: 0, page_count: 0, blog_post_count: 0, missing_meta_count: 0, thin_pages_count: 0,
    pricing_url_count: 0, comparison_url_count: 0, blog_url_count: 0, faq_url_count: 0,
    latest_sync_at: '2026-11-01T00:00:00.000Z',
  };
  const aeo = {
    ...baseAeo,
    unverified_probes: [{ probe: 'sitemap', url: 'https://shop.example/sitemap.xml', error: 'HTTP 503' }],
    llms_txt: { status: 'unverified', present: false, unverified: true },
  };
  const m = merge(emptySite, aeo, psiWithoutCrux);
  const gaps = JSON.parse(m.data_gaps);
  assert.ok(gaps.some((g) => g.startsWith('site_brain_empty')));
  assert.ok(gaps.some((g) => g.startsWith('site_brain_stale')));
  assert.ok(gaps.some((g) => g.includes('unverified_probe: sitemap')));
  const plan = {
    executive_summary: 'x',
    p0_critical: [],
    p1_high: [
      { title: 'Missing sitemap', fix: 'No sitemap found — add sitemap.xml', urls: [] },
      { title: 'Thin content across site', fix: 'Expand thin content on all pages', urls: [] },
    ],
    p2_medium: [{ title: 'Missing /llms.txt', fix: 'Create /llms.txt', urls: [] }],
  };
  const out = formatWithPlan(m, plan);
  const finalPlan = JSON.parse(out.plan_json);
  const dropped = JSON.parse(out.dropped_items);
  assert.equal(finalPlan.p0_critical.length, 1);
  assert.ok(finalPlan.p0_critical[0].title.includes('4200'));
  assert.equal(finalPlan.p1_high.length, 1);
  assert.ok(finalPlan.p1_high[0].title.includes('CLS'));
  assert.equal(finalPlan.p2_medium.length, 0, 'unverified llms probe is not reported missing');
  assert.deepEqual(dropped.map((d) => d.reason).sort(), ['llms_probe_unverified', 'site_brain_empty', 'sitemap_probe_unverified']);
});

console.log(`\n${passed} JS harness tests passed`);
