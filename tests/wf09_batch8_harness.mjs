// Batch 8 JS harness: WF 09 Format Audit Report unified health, /health formatter, Q&A TBT. isolate fix.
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
const auditCode = codeOf('Format Audit Report');
const healthCode = codeOf('Format Health Report');
const qaCode = codeOf('Format Site Brain Q&A Reply');
const LRI = '\u2066', PDI = '\u2069', RLM = '\u200F';

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

const auditPayload = {
  domain: 'vondera.app',
  homepage: { status: 200, raw_html_text_chars: 120000, schema_types: ['Organization', 'WebSite'] },
  crawler_fetch: { GPTBot: { status: 200, challenged: false }, 'OAI-SearchBot': { status: 200, challenged: false } },
  llms_txt: { present: true, bytes: 12814, lines: 98, status: 200 },
  llms_full_txt: { present: true, bytes: 5000, status: 200 },
  pricing_page: { url: 'https://www.vondera.app/pricing', prices_in_raw_html: ['799', '999'], status: 200 },
  sitemap: { urls_counted: 160, sitemaps_found: ['https://www.vondera.app/sitemap_index.xml'] },
  sample_pages_meta: { json_ld_types: ['Organization', 'WebSite', 'FAQPage'] },
  problems: [],
  unverified_probes: [],
  aeo_surface_score: 100.0,
  unified_score: 59.0,
  unified_grade: 'F',
  subscores: { crawl_aeo: 100.0, speed_cwv: 40.0, schema: 88.6, geo_discovery: 66.7 },
  coverage_pct: 100.0,
  blockers: [
    'LCP 5193 ms > 4000 ms (lab, Poor)',
    'INP 360 ms (CrUX, Needs Improvement)',
    'no_owned_url_cited: category_checks=6, owned_url_citations=0',
  ],
};
const meta = { chat_id: 6473789279, audit_domain: 'vondera.app' };

function runAudit(res) {
  const fn = new Function('$', '$input', auditCode);
  const $ = (name) => ({ first: () => ({ json: meta }) });
  return fn($, { first: () => ({ json: res }) });
}
const joinItems = (items) => items.map((i) => i.json.text).join('\n');
const strip = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

test('Format Audit Report shows Surface AEO vs Unified Health 59.0 / F and LCP 5193 blocker (never masked as 100/100 Grade A)', () => {
  const items = runAudit(auditPayload);
  const plain = strip(joinItems(items));
  assert.ok(plain.includes('Surface AEO: 100/100'), plain);
  assert.ok(plain.includes('Unified Health: 59/100 (Grade F)'), plain);
  assert.ok(plain.includes('Speed/CWV 40/100'), plain);
  assert.ok(plain.includes('LCP 5193 ms > 4000 ms (lab, Poor)'), plain);
  assert.ok(plain.includes('INP 360 ms (CrUX, Needs Improvement)'), plain);
  assert.ok(!plain.includes('Score: 100/100 (Grade A)'), 'old single score line removed');
  assert.ok(!/Unified Health: 100/.test(plain), 'unified health must not read 100');
});

test('Format Audit Report renders null sub-scores as unverified (never 0 or 100) and handles unregistered domains', () => {
  const res = { ...auditPayload, subscores: { crawl_aeo: null, speed_cwv: 40.0, schema: null, geo_discovery: null }, unified_score: null, unified_grade: 'unverified', coverage_pct: 30.0, blockers: [] };
  const text = strip(joinItems(runAudit(res)));
  assert.ok(text.includes('Crawl/AEO unverified'), text);
  assert.ok(text.includes('Schema unverified'), text);
  assert.ok(text.includes('GEO Discovery unverified'), text);
  assert.ok(text.includes('Unified Health: unverified'), text);
  assert.ok(!text.includes('Crawl/AEO 0/100'));
  assert.ok(!text.includes('Crawl/AEO 100/100'));
  const plain = strip(joinItems(runAudit({ domain: 'new.example', homepage: { status: 200 }, problems: [], unverified_probes: [] })));
  assert.ok(plain.includes('Unified Health: unverified'), plain);
});

test('Format Audit Report chunking keeps <= 4096 chars with balanced tags', () => {
  const problems = Array.from({ length: 120 }, (_, i) => `Fixable issue number ${i + 1}: ${'long details '.repeat(6)}`);
  const items = runAudit({ ...auditPayload, problems });
  assert.ok(items.length > 1, 'report split into multiple messages');
  for (const it of items) {
    const t = it.json.text;
    assert.ok(t.length <= 4096, `chunk too long ${t.length}`);
    assert.equal((t.match(/<b>/g) || []).length, (t.match(/<\/b>/g) || []).length, 'balanced <b>');
    assert.equal(it.json.chat_id, 6473789279);
  }
  assert.ok(strip(joinItems(items)).includes('Unified Health: 59/100 (Grade F)'));
});

test('Format Health Report renders score, unverified sub-score, GEO blockers and skipped rules with reasons', () => {
  const res = {
    site_id: '0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7',
    domain: 'vondera.app',
    health: {
      unified_score: 59.0, unified_grade: 'F',
      subscores: { crawl_aeo: 100.0, speed_cwv: 40.0, schema: 88.6, geo_discovery: null },
      coverage_pct: 75.0, verified_components: ['crawl_aeo', 'speed_cwv', 'schema'],
      plan_counts: { p0: 1, p1: 0, p2: 1 }, cap_applied: 'p0_count>0 (cap 59)',
      blockers: ['LCP 5193 ms > 4000 ms (lab, Poor)', 'INP 360 ms (CrUX, Needs Improvement)'],
    },
    geo_readiness: {
      category_checks: 6, category_mentions: 4, category_rate: 66.67,
      branded_checks: 1, branded_mentions: 1, owned_url_citations: 0,
      brain_json_ld_count: 160, brain_total_items: 160, aeo_probe_failed: false,
      blockers: ['no_owned_url_cited'],
    },
    rules_status: {
      rule3_gsc: { status: 'skipped', reason: 'google_oauth_unset' },
      rule4_ga4: { status: 'skipped', reason: 'google_oauth_unset' },
      bing: { status: 'skipped', reason: 'bing_api_key_unset' },
    },
    latest_cro_score: 62,
  };
  const fn = new Function('$', '$input', healthCode);
  const $ = (name) => ({ first: () => ({ json: meta }) });
  const items = fn($, { first: () => ({ json: res }) });
  const text = strip(joinItems(items));
  assert.ok(text.includes('Unified Health: 59/100 (Grade F)'), text);
  assert.ok(text.includes('GEO Discovery unverified'), text);
  assert.ok(!text.includes('GEO Discovery 0/100'));
  assert.ok(text.includes('Plan findings: P0 1 | P1 0 | P2 1'), text);
  assert.ok(text.includes('LCP 5193 ms > 4000 ms (lab, Poor)'), text);
  assert.ok(text.includes('Blockers: no_owned_url_cited'), text);
  assert.ok(text.includes('Rule 3 (GSC): skipped — google_oauth_unset'), text);
  assert.ok(text.includes('Rule 4 (GA4): skipped — google_oauth_unset'), text);
  assert.ok(text.includes('Bing: skipped — bing_api_key_unset'), text);
  assert.ok(text.includes('Latest CRO/UX: 62/100'), text);
  for (const it of items) assert.ok(it.json.text.length <= 4096);
});

test('Format Health Report handles error payload gracefully', () => {
  const fn = new Function('$', '$input', healthCode);
  const $ = (name) => ({ first: () => ({ json: meta }) });
  const items = fn($, { first: () => ({ json: { detail: 'Unknown or inactive site' } }) });
  const text = joinItems(items);
  assert.ok(text.includes('could not be processed'), text);
  assert.ok(text.includes('Unknown or inactive site'), text);
});

test('Q&A formatter keeps trailing period outside LRI/PDI isolate (TBT.)', () => {
  const fn = new Function('$', '$json', qaCode);
  const built = {
    chat_id: 6473789279, pricing: { sentence: '', url: 'https://www.vondera.app/pricing', numbers: [] }, stale_audits: [],
    cwv_brief: { flagged: ['Lighthouse lab LCP 5193 ms (Poor > 4000 ms)'], healthy: [], missing: [] },
  };
  const ctx = { reply_language: 'ar', raw_text: 'ما مشاكل الأداء؟', qa_domain: 'vondera.app' };
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  const items = fn($, { content: 'السبب المحتمل: تحسين الأداء في lab TBT. والباقي جيد.' });
  const text = joinItems(items);
  assert.ok(text.includes(`${LRI}TBT${PDI}.`), `expected isolated TBT followed by period: ${JSON.stringify(text)}`);
  assert.ok(!text.includes(`${LRI}TBT.${PDI}`), 'period must not be inside the isolate');
  // domain dots are still kept inside one isolate
  const items2 = fn($, { content: 'راجع https://www.vondera.app/pricing.' });
  const text2 = joinItems(items2);
  const urlLine = text2.split('\n').find((l) => l.includes('vondera.app/pricing'));
  assert.equal(urlLine.trim(), 'https://www.vondera.app/pricing');
});

console.log(`\n${passed} batch-8 WF09 JS harness tests passed`);
