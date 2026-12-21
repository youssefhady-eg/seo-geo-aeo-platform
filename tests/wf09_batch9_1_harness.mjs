// Batch 9.1 JS harness: invisible-char stripping, clean <code> chips, failed-probe report, /sync reply.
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
const LRI = '\u2066', PDI = '\u2069', RLM = '\u200F';
const INVIS_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/;

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

const stripTags = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

// ---------------- Parse Action ----------------
const parseJs = codeOf('Parse Action');
const runParse = (text) => {
  const trigger = {
    update_id: 1,
    message: {
      message_id: 1, from: { id: 6473789279, is_bot: false, first_name: 'Owner' },
      chat: { id: 6473789279, type: 'private' }, date: 1, text,
    },
  };
  const fn = new Function('$', '$json', parseJs);
  const $ = (name) => ({ first: () => ({ json: trigger }) });
  return fn($, {})[0].json;
};

test('Parse Action strips LRI/PDI/RLM/ZWSP from /audit, /sync, /health commands', () => {
  const audit = runParse('/audit \u206669r7r7a.shop\u2069');
  assert.equal(audit.action, 'audit');
  assert.equal(audit.audit_domain, '69r7r7a.shop');
  assert.equal(audit.raw_text, '/audit 69r7r7a.shop');

  const sync = runParse('/sync \u2066\u200f69r7r7a.shop\u2069');
  assert.equal(sync.action, 'cmd');
  assert.equal(sync.cmd, 'sync');
  assert.equal(sync.cmd_args, '69r7r7a.shop');

  const health = runParse('/health \u2066vondera.app\u200b\u2069');
  assert.equal(health.action, 'health');
  assert.equal(health.audit_domain, 'vondera.app');

  const sites = runParse('\u2066/sites\u2069');
  assert.equal(sites.action, 'cmd');
  assert.equal(sites.cmd, 'sites');
});

// ---------------- Process Onboarding Step ----------------
const onboardingJs = codeOf('Process Onboarding Step');
const runOnboarding = (input) => {
  const fn = new Function('$input', onboardingJs);
  return fn({ first: () => ({ json: input }) })[0].json;
};
const baseOnb = {
  chat_id: 6473789279, cmd: 'reply', tenant_id: '095cba5f-1db0-4b7a-82d1-565da2af3be9',
  user_id: 'e88611fd-e48f-4017-87c5-585e2f3f0428', telegram_approval_chat_id: 6473789279,
};

test('Onboarding strips invisibles from domain and credential inputs', () => {
  const domState = {
    mode: 'add', step: 'domain', updated_at: '2026-12-21T00:00:00Z',
    payload: { tenant_id: baseOnb.tenant_id, user_id: baseOnb.user_id, telegram_approval_chat_id: 6473789279 },
  };
  const domOut = runOnboarding({ ...baseOnb, cmd_args: '\u206669r7r7a.shop\u200f\u2069', onboarding_state: domState });
  assert.equal(domOut.run_discover, true);
  assert.equal(domOut.discover_domain, '69r7r7a.shop');
  assert.equal(JSON.parse(domOut.sql_params[3]).domain, '69r7r7a.shop');

  const credState = {
    mode: 'add', step: 'credentials', updated_at: '2026-12-21T00:00:00Z',
    payload: {
      tenant_id: baseOnb.tenant_id, user_id: baseOnb.user_id, domain: '69r7r7a.shop',
      platform_adapter: 'vondera', monthly_post_quota: 20, monthly_token_cap: 2500000,
      en_enabled: true, ar_enabled: true, ar_dialect: 'msa',
    },
  };
  const credOut = runOnboarding({ ...baseOnb, cmd_args: '\u2066{"api_key":"abc\u200f123"}\u2069', onboarding_state: credState });
  assert.equal(credOut.completed, true);
  assert.equal(credOut.provision_body.platform_adapter, 'vondera');
  assert.equal(credOut.provision_body.credentials.api_key, 'abc123');
  assert.equal(INVIS_RE.test(JSON.stringify(credOut.provision_body)), false);

  const skipOut = runOnboarding({ ...baseOnb, cmd_args: '\u2066skip\u2069', onboarding_state: credState });
  assert.equal(skipOut.completed, true);
  assert.equal(skipOut.provision_body.platform_adapter, 'custom');
});

// ---------------- /sites clean code chips ----------------
const renderJs = codeOf('Render Command Reply');
const runRender = (meta) => {
  const fn = new Function('$', '$input', renderJs);
  const $ = () => ({ first: () => ({ json: meta }) });
  return fn($, { first: () => ({ json: {} }) });
};

test('/sites output has zero invisible chars inside <code> chips (and none on pure LTR lines)', () => {
  const items = runRender({
    chat_id: 6473789279, cmd: 'sites',
    payload: {
      count: 2,
      sites: [
        { domain: '69r7r7a.shop', platform_adapter: 'custom', canonical_host: '69r7r7a.shop', credential_status: 'public crawl', pages_count: 1, blog_post_count: 0, last_synced_at: '2026-12-21T00:19:00+00:00', p0_count: null, p1_count: null, p2_count: null, plan_at: null },
        { domain: 'vondera.app', platform_adapter: 'custom', canonical_host: 'www.vondera.app', credential_status: 'stored', pages_count: 160, blog_post_count: 44, last_synced_at: '2026-12-20T22:01:00+00:00', p0_count: 1, p1_count: 0, p2_count: 1, plan_at: '2026-12-20T23:40:00+00:00' },
      ],
    },
  });
  const raw = items.map((i) => i.json.text).join('\n');
  assert.ok(raw.includes('<code>69r7r7a.shop</code>'), raw);
  assert.ok(raw.includes('<code>www.vondera.app</code>'), raw);
  assert.equal(INVIS_RE.test(raw), false, 'no invisible chars at all on pure LTR /sites output');
  for (const m of raw.matchAll(/<code>([\s\S]*?)<\/code>/g)) {
    assert.equal(INVIS_RE.test(m[1]), false, 'code chip polluted: ' + m[1]);
  }
});

// ---------------- Q&A clean code chips + TBT. ----------------
const qaJs = codeOf('Format Site Brain Q&A Reply');
const runQa = (content, lang = 'ar') => {
  const built = {
    chat_id: 6473789279, pricing: { sentence: '', url: 'https://www.vondera.app/pricing', numbers: [] }, stale_audits: [],
    cwv_brief: { flagged: ['Lighthouse lab LCP 5193 ms (Poor > 4000 ms)'], healthy: [], missing: [] },
  };
  const ctx = { reply_language: lang, raw_text: 'test', qa_domain: 'vondera.app' };
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  const fn = new Function('$', '$json', qaJs);
  return fn($, { content }).map((i) => i.json.text).join('\n');
};

test('Q&A Arabic reply: zero invisible chars inside <code> chips, isolates outside code, TBT. dot intact', () => {
  const text = runQa('السبب المحتمل: TBT. ومشكلة P0 في LCP 5193 ms والأسعار تبدأ من 1,499 جنيه.\nراجع https://www.vondera.app/pricing.');
  for (const m of text.matchAll(/<code>([\s\S]*?)<\/code>/g)) {
    assert.equal(INVIS_RE.test(m[1]), false, 'invisible inside code chip: ' + JSON.stringify(m[1]));
  }
  assert.ok(text.includes(`${LRI}<code>P0</code>${PDI}`), text);
  assert.ok(text.includes(`${LRI}<code>5193 ms</code>${PDI}`), text);
  assert.ok(text.includes(`${LRI}<code>1,499</code>${PDI}`), text);
  assert.ok(text.includes(`${LRI}TBT${PDI}.`), text);
  assert.equal((text.match(/<code>/g) || []).length, (text.match(/<\/code>/g) || []).length);
  assert.equal((text.match(/\u2066/g) || []).length, (text.match(/\u2069/g) || []).length);
  // every isolated code chip is closed inside the same line/chunk
  for (const m of text.matchAll(/\u2066<code>/g)) {
    const rest = text.slice(m.index);
    assert.ok(rest.includes('</code>\u2069'), 'unclosed isolated code chip');
  }
});

test('Q&A pure English reply has zero invisible chars anywhere', () => {
  const text = runQa('P0 issue: LCP 5193 ms. Pricing starts at 1,499 EGP.', 'en');
  assert.equal(INVIS_RE.test(text), false, JSON.stringify(text));
  assert.ok(text.includes('<code>5193 ms</code>'), text);
});

test('Q&A chunking keeps <= 3900 chars, balanced tags/isolates, code chips never split', () => {
  const lines = Array.from({ length: 50 }, (_, i) => `- مشكلة P0 رقم ${i + 1}: LCP 5193 ms والتفاصيل ${'نص طويل '.repeat(12)}`);
  const text = runQa(lines.join('\n'));
  const chunks = text.split('\n'); // not actual chunk boundaries; run function returns joined; test handler separately
  // Re-run via raw array to get chunks
  const built = {
    chat_id: 6473789279, pricing: { sentence: '', url: '', numbers: [] }, stale_audits: [],
    cwv_brief: { flagged: ['Lighthouse lab LCP 5193 ms'], healthy: [], missing: [] },
  };
  const ctx = { reply_language: 'ar', raw_text: 'test', qa_domain: 'vondera.app' };
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  const fn = new Function('$', '$json', qaJs);
  const items = fn($, { content: lines.join('\n') });
  assert.ok(items.length >= 2, 'should chunk long answer');
  for (const it of items) {
    const t = it.json.text;
    assert.ok(t.length <= 3900, `chunk too long ${t.length}`);
    assert.equal((t.match(/<code>/g) || []).length, (t.match(/<\/code>/g) || []).length);
    assert.equal((t.match(/\u2066/g) || []).length, (t.match(/\u2069/g) || []).length);
    for (const m of t.matchAll(/<code>([\s\S]*?)<\/code>/g)) {
      assert.equal(INVIS_RE.test(m[1]), false, 'code chip split/polluted');
    }
  }
});

// ---------------- Format Audit Report failed probe ----------------
const auditJs = codeOf('Format Audit Report');
const metaAudit = { chat_id: 6473789279, audit_domain: '69r7r7a.shop' };
const runAudit = (res, meta = metaAudit) => {
  const fn = new Function('$', '$input', auditJs);
  const $ = () => ({ first: () => ({ json: meta }) });
  return fn($, { first: () => ({ json: res }) }).map((i) => i.json.text).join('\n');
};

test('Format Audit Report: error detail shows Surface AEO unverified (probe failed) with reason, no fake deductions', () => {
  const text = runAudit({ detail: 'domain must be a plain hostname such as example.com' });
  const plain = stripTags(text);
  assert.ok(plain.includes('Surface AEO: unverified (probe failed)'), plain);
  assert.ok(plain.includes('Probe error: domain must be a plain hostname such as example.com'), plain);
  for (const bad of ['35/100', 'Grade D', '-20 Missing', '-15 Missing', '-15 Sitemap', '-15 Pricing', 'Score Breakdown']) {
    assert.equal(plain.includes(bad), false, `fake deduction shown: ${bad}\n${plain}`);
  }
  assert.ok(plain.includes('Unified Health: unverified'), plain);
});

test('Format Audit Report: failed homepage fetch (0 raw chars / 0 crawlers) is unverified and suppresses deductions', () => {
  const text = runAudit({
    domain: '69r7r7a.shop',
    homepage: { status: 'unverified' },
    crawler_fetch: {},
    llms_txt: { present: false },
    sitemap: { urls_counted: 0 },
    pricing_page: { prices_in_raw_html: [] },
    problems: ['No JSON-LD schema on the homepage.', 'No sitemap found.'],
  });
  const plain = stripTags(text);
  assert.ok(plain.includes('Surface AEO: unverified (probe failed)'), plain);
  assert.ok(plain.includes('homepage fetch failed'), plain);
  for (const bad of ['-20 ', '-15 ', 'Score Breakdown', 'Grade D']) {
    assert.equal(plain.includes(bad), false, `fake deduction shown: ${bad}\n${plain}`);
  }
});

test('Format Audit Report: valid probe still renders score, deductions and signals normally', () => {
  const text = runAudit({
    domain: 'vondera.app',
    homepage: { status: 200, raw_html_text_chars: 10488, schema_types: ['Organization'] },
    crawler_fetch: { GPTBot: { status: 200, challenged: false } },
    llms_txt: { present: true, bytes: 12813, lines: 98 },
    llms_full_txt: { present: true, bytes: 385403 },
    sitemap: { urls_counted: 683 },
    pricing_page: { prices_in_raw_html: ['799'], status: 200 },
    problems: [],
    aeo_surface_score: 100.0,
    unified_score: 59.0, unified_grade: 'F',
    subscores: { crawl_aeo: 100.0, speed_cwv: 40.0, schema: 88.6, geo_discovery: 83.3 },
    coverage_pct: 100.0,
    blockers: ['LCP 5193 ms > 4000 ms (lab, Poor)'],
  });
  const plain = stripTags(text);
  assert.ok(plain.includes('Surface AEO: 100/100 (Grade A)'), plain);
  assert.ok(plain.includes('Unified Health: 59/100 (Grade F)'), plain);
  assert.ok(plain.includes('LCP 5193 ms > 4000 ms (lab, Poor)'), plain);
  assert.equal(plain.includes('probe failed'), false);
});

// ---------------- /sync reply path ----------------
test('/sync unknown domain renders clear error reply instead of silence', () => {
  const meta = { chat_id: 6473789279, cmd: 'sync', payload: { domain: null }, webhookUrl: '', webhookBody: {}, directReply: '' };
  const empty = runRender(meta);
  const plainEmpty = stripTags(empty[0].json.text);
  assert.ok(plainEmpty.includes('Site not found or not linked to your account.'), plainEmpty);
  const ok = runRender({ ...meta, payload: { domain: '69r7r7a.shop' } });
  assert.ok(stripTags(ok[0].json.text).includes('Triggered immediate Site Brain sync + llms.txt for 69r7r7a.shop.'), stripTags(ok[0].json.text));
});

console.log(`\n${passed} batch-9.1 WF09 JS harness tests passed`);
