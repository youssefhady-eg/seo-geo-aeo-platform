// Batch 5 JS harness: WF 09 Q&A prompt evidence grounding + single-plan rule.
// Run on the host:  node tests/wf09_batch5_harness.mjs
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/09_telegram_site_brain_chat.json', import.meta.url), 'utf8'));
if (!(Array.isArray(wf.nodes) && wf.nodes.length > 20 && wf.nodes.some((n) => n.name === 'Load Site Brain Q&A Context'))) {
  console.log('SKIP legacy WF09 harness: 87-node internals archived at commit 214dd04; active WF 09 is thin relay');
  process.exit(0);
}
const codeOf = (name) => {
  const node = wf.nodes.find((n) => n.name === name);
  assert.ok(node && node.parameters && node.parameters.jsCode, `missing code node ${name}`);
  return node.parameters.jsCode;
};
const promptCode = codeOf('Build Site Brain Q&A Prompt');

const ctx = {
  reply_language: 'ar',
  raw_text: 'ايه اسعار فونديرا ؟ وايه مشاكلهم في الـ SEO حاليا مع الاسباب وياريت كمان تديني SEO Plan',
  chat_id: 6473789279,
  qa_domain: 'vondera.app',
  resolved_site_id: '0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7',
};
const row = {
  url: 'https://www.vondera.app/pricing',
  domain: 'vondera.app',
  title: 'الأسعار | فونديرا',
  asset_type: 'page',
  score: 16,
  snippet: 'تبدأ الباقات من 799 جنيه شهريًا، والنمو 999 جنيه، والتوسّع 1,499 جنيه شهريًا.',
  total_pages: 160, page_count: 116, blog_count: 44,
  llms_txt_excerpt: 'llms content',
  search_metrics_30d: null,
  resolved_site_id: '0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7',
  site_sync_state: [{ domain: 'vondera.app', latest_sync_at: '2026-12-18T00:00:00Z' }],
  site_audits: [{
    domain: 'vondera.app',
    latest_sync_at: '2026-12-18T00:00:00Z',
    technical_plan: {
      created_at: '2026-12-20T00:17:14Z',
      p0_count: 1, p1_count: 0, p2_count: 1,
      summary_excerpt: 'technical plan summary',
      p0_items: [{ title: 'Lighthouse lab LCP 5411 ms exceeds 4000 ms (Poor)', url: 'https://www.vondera.app/', fix: 'Improve LCP (measured 5411 ms; LCP element: main img.hero; TTFB 450 ms).' }],
      p1_items: [],
      p2_items: [{ title: 'CrUX field INP 361 ms is Needs Improvement (200-500 ms)', url: 'https://www.vondera.app/', fix: 'Reduce interaction latency (CrUX p75 INP 361 ms); lab TBT 610 ms.' }],
      evidence: {
        psi_status: 'ok', perf_score: 65, lab_lcp_ms: 5411, lab_cls: 0.0248, lab_tbt_ms: 610,
        ttfb_ms: 450, lcp_element: 'main img.hero', crux_lcp_ms: 2290, crux_cls: 0.01,
        crux_inp_ms: 361, crux_inp_status: 'ok', crux_overall_category: 'AVERAGE',
      },
    },
    cro_ux: null,
    geo_citations: [],
  }],
};

function buildPrompt(rowOverride = {}) {
  const fn = new Function('$', '$input', promptCode);
  const $ = (name) => ({ first: () => ({ json: ctx }) });
  const $input = { all: () => [{ json: { ...row, ...rowOverride } }] };
  return fn($, $input)[0].json;
}

let passed = 0;
function test(name, fn) {
  try {
    fn();
    passed += 1;
    console.log('ok  -', name);
  } catch (err) {
    console.error('FAIL -', name);
    console.error(err);
    process.exitCode = 1;
  }
}

test('audit block renders exact measured CWV evidence (LCP 5411 ms, INP 361 ms, TTFB, element)', () => {
  const out = buildPrompt();
  const user = out.qa_request.messages[1].content;
  assert.ok(user.includes('Measured CWV evidence'), 'evidence line present');
  assert.ok(user.includes('Lighthouse lab LCP 5411 ms'));
  assert.ok(user.includes('CrUX field INP 361 ms'));
  assert.ok(user.includes('TTFB 450 ms'));
  assert.ok(user.includes('LCP element: main img.hero'));
  assert.ok(user.includes('Performance 65/100'));
  assert.ok(user.includes('Lighthouse lab CLS 0.0248'));
  assert.ok(user.includes('CrUX field LCP 2290 ms'));
  assert.ok(user.includes('never round to a threshold'));
});

test('audit block hides CWV numbers when PSI did not run', () => {
  const out = buildPrompt({
    site_audits: [{ ...row.site_audits[0], technical_plan: { ...row.site_audits[0].technical_plan, p0_items: [], p2_items: [], p2_count: 0, evidence: { psi_status: 'quota_exceeded', lab_lcp_ms: null, crux_inp_ms: null, crux_inp_status: 'crux_no_data' } } }],
  });
  const user = out.qa_request.messages[1].content;
  assert.ok(user.includes('PSI quota_exceeded'));
  assert.ok(!user.includes('Lighthouse lab LCP 5411 ms'));
});

test('system prompt enforces exact measured numbers, single SEO plan section, and priority labels', () => {
  const out = buildPrompt();
  const sys = out.qa_request.messages[0].content;
  assert.ok(sys.includes('cite the exact measured number and unit'));
  assert.ok(sys.includes('never replace it with a threshold phrase'));
  assert.ok(sys.includes('Output the SEO action plan ONCE under a single "SEO plan" section at the end'));
  assert.ok(sys.includes('no fixes inside the issues list'));
  assert.ok(sys.includes('• 🔴 حرج (P0) — '));
  assert.ok(sys.includes('NEVER start a bullet with "- P0:", "- P1:" or "- P2:"'));
  assert.ok(sys.includes('CWV HEALTHY metrics'));
  // batch 4 rules preserved
  assert.ok(sys.includes('Only recommend running /report <domain> when the outdated-audit note is present'));
});

test('fresh audit date yields no stale note or /report hint in user prompt', () => {
  const out = buildPrompt();
  const user = out.qa_request.messages[1].content;
  assert.ok(!user.includes('OUTDATED-AUDIT NOTE'));
  assert.deepEqual(out.stale_audits, []);
});

test('formatter strips /report suggestion when audit is fresh (no stale_audits)', () => {
  const fmtCode = codeOf('Format Site Brain Q&A Reply');
  const built = {
    chat_id: 6473789279,
    pricing: { sentence: 'x', url: 'https://www.vondera.app/pricing', numbers: ['799', '999'] },
    stale_audits: [],
  };
  const intent = { reply_language: 'ar', raw_text: 'ايه اسعار فونديرا و SEO Plan', qa_domain: 'vondera.app' };
  const answer = 'الأسعار: 799 و 999.\n\nSEO plan:\n- تحسين السرعة\n- تشغيل /report vondera.app لتحديث نتائج التدقيق إذا كانت قديمة.';
  const fn = new Function('$', '$json', fmtCode);
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : intent }) });
  const out = fn($, { content: answer });
  assert.ok(!out[0].json.text.includes('/report'), 'fresh audit reply must not suggest /report');
  assert.ok(out[0].json.text.includes('تحسين السرعة'));
  assert.ok(out[0].json.text.includes('799'));
});

console.log(`\n${passed} batch-5 WF09 JS harness tests passed`);
