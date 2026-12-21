// Batch 9 JS harness: onboarding malformed-JSON guard + /sites formatter (HTML, BiDi, chunking).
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
const onboardingJs = codeOf('Process Onboarding Step');
const renderJs = codeOf('Render Command Reply');
const LRI = '\u2066', PDI = '\u2069';

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

const runOnboarding = (input) => {
  const fn = new Function('$input', onboardingJs);
  return fn({ first: () => ({ json: input }) })[0].json;
};
const base = {
  chat_id: 6473789279, cmd: 'reply', tenant_id: '095cba5f-1db0-4b7a-82d1-565da2af3be9',
  user_id: 'e88611fd-e48f-4017-87c5-585e2f3f0428', telegram_approval_chat_id: 6473789279,
};
const credState = {
  mode: 'add', step: 'credentials', updated_at: '2026-12-21T00:00:00Z',
  payload: {
    tenant_id: base.tenant_id, user_id: base.user_id, domain: '69r7r7a.shop',
    niche: 'Artistic One Pieces Clothes Brand', monthly_post_quota: 20, monthly_token_cap: 2500000,
    en_enabled: true, ar_enabled: true, ar_dialect: 'msa', platform_adapter: 'vondera',
  },
};
const assertInvalid = (out, step) => {
  assert.equal(out.completed, false);
  assert.deepEqual(out.provision_body, {});
  assert.deepEqual(out.sync_body, {});
  assert.ok(out.reply_text.includes('Invalid credentials format'), out.reply_text);
  assert.ok(out.reply_text.includes('skip'), out.reply_text);
  assert.ok(out.reply_text.includes('JSON'), out.reply_text);
  assert.ok(out.sql.includes('INSERT INTO telegram_onboarding_state'), out.sql);
  assert.equal(out.sql_params[1], 'add');
  assert.equal(out.sql_params[2], step);
};

test('malformed JSON {bad stays in credentials state with JSON+skip error and no provision/sync', () => {
  const out = runOnboarding({ ...base, cmd_args: '{bad', onboarding_state: credState });
  assertInvalid(out, 'credentials');
  assert.ok(out.reply_text.includes('vondera'), out.reply_text);
});

test('non-object JSON ([], "abc") and empty object ({}) are rejected with re-prompt', () => {
  for (const bad of ['[]', '"abc"', '{}']) {
    const out = runOnboarding({ ...base, cmd_args: bad, onboarding_state: credState });
    assertInvalid(out, 'credentials');
  }
});

test('subdomain malformed JSON stays in sub_credentials state with no provision/sync', () => {
  const state = {
    mode: 'add', step: 'sub_credentials', updated_at: '2026-12-21T00:00:00Z',
    payload: {
      tenant_id: base.tenant_id, user_id: base.user_id, domain: '69r7r7a.shop',
      current_sub: { domain: 'shop.69r7r7a.shop', detected_adapter: 'vondera' },
    },
  };
  const out = runOnboarding({ ...base, cmd_args: '{bad', onboarding_state: state });
  assertInvalid(out, 'sub_credentials');
});

test('skip and blank still fall back to custom public crawl', () => {
  for (const val of ['skip', '   ']) {
    const out = runOnboarding({ ...base, cmd_args: val, onboarding_state: credState });
    assert.equal(out.completed, true);
    assert.equal(out.provision_body.platform_adapter, 'custom');
    assert.equal('credentials' in out.provision_body, false);
    assert.equal(out.sync_body.domain, '69r7r7a.shop');
  }
});

test('valid JSON credentials keep selected adapter and store parsed object', () => {
  const out = runOnboarding({ ...base, cmd_args: '{"api_key":"dummy-json-key"}', onboarding_state: credState });
  assert.equal(out.completed, true);
  assert.equal(out.provision_body.platform_adapter, 'vondera');
  assert.equal(out.provision_body.credentials.api_key, 'dummy-json-key');
  assert.ok(out.reply_text.includes('with encrypted credentials'), out.reply_text);
});

// ---------------- /sites formatter ----------------
const renderSites = (payload) => {
  const meta = { chat_id: 6473789279, cmd: 'sites', payload };
  const fn = new Function('$', '$input', renderJs);
  const $ = (name) => ({ first: () => ({ json: meta }) });
  return fn($, { first: () => ({ json: {} }) });
};
const strip = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

const twoSites = {
  count: 2,
  sites: [
    {
      domain: 'a&b.example', platform_adapter: 'vondera', canonical_host: null,
      credential_status: 'public crawl', pages_count: 12, blog_post_count: 4,
      last_synced_at: '2026-12-21T00:00:00+00:00', p0_count: null, p1_count: null, p2_count: null, plan_at: null,
    },
    {
      domain: 'vondera.app', platform_adapter: 'custom', canonical_host: 'www.vondera.app',
      credential_status: 'stored', pages_count: 160, blog_post_count: 44,
      last_synced_at: '2026-12-20T23:40:00+00:00', p0_count: 1, p1_count: 0, p2_count: 1,
      plan_at: '2026-12-20T23:40:38+00:00',
    },
  ],
};

test('/sites formatter renders active sites with HTML escaping, clean code chips, credentials, pages, sync and plan', () => {
  const items = renderSites(twoSites);
  assert.equal(items.length, 1);
  const raw = items[0].json.text;
  const plain = strip(raw);
  assert.equal(items[0].json.chat_id, 6473789279);
  assert.equal(items[0].json.has_buttons, false);
  assert.ok(plain.includes('Active Sites (2)'), plain);
  assert.ok(raw.includes('<code>a&amp;b.example</code>'), raw);
  assert.ok(!raw.includes('a&b.example'), 'raw ampersand must be escaped');
  assert.ok(raw.includes('<code>www.vondera.app</code>'), raw);
  // pure-LTR /sites output has zero invisible characters anywhere, including inside <code> chips
  assert.equal(/\u2066|\u2069|\u200F|\u200B/.test(raw), false, 'no invisible BiDi marks in /sites output');
  for (const m of raw.matchAll(/<code>([\s\S]*?)<\/code>/g)) {
    assert.equal(/[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/.test(m[1]), false, 'clean code chip: ' + m[1]);
  }
  assert.ok(plain.includes('host: unset'), plain);
  assert.ok(plain.includes('vondera · host: unset'), plain);
  assert.ok(plain.includes('Credentials: public crawl'), plain);
  assert.ok(plain.includes('Credentials: stored'), plain);
  assert.ok(plain.includes('Pages: 12 (blog 4)'), plain);
  assert.ok(plain.includes('Pages: 160 (blog 44)'), plain);
  assert.ok(plain.includes('Plan: no audit yet'), plain);
  assert.ok(plain.includes('P0 1 / P1 0 / P2 1'), plain);
  assert.ok(plain.includes('Last sync: 2026-12-21 00:00 UTC'), plain);
  assert.equal((raw.match(/<b>/g) || []).length, (raw.match(/<\/b>/g) || []).length);
  assert.ok(!plain.includes('encrypted_payload'));
});

test('/sites formatter handles empty state and legacy array payload', () => {
  const empty = renderSites({ count: 0, sites: [] });
  const emptyText = strip(empty[0].json.text);
  assert.ok(emptyText.includes('No active sites are permitted'), emptyText);
  assert.ok(empty[0].json.text.includes('/addsite'), empty[0].json.text);
  const legacy = renderSites(twoSites.sites);
  assert.ok(strip(legacy[0].json.text).includes('Active Sites (2)'));
});

test('/sites formatter chunks large lists to <= 3900 chars with metadata', () => {
  const sites = Array.from({ length: 70 }, (_, i) => ({
    domain: `site-${String(i + 1).padStart(2, '0')}.example`, platform_adapter: 'custom',
    canonical_host: `www.site-${i + 1}.example`, credential_status: 'public crawl',
    pages_count: 10 + i, blog_post_count: 2, last_synced_at: '2026-12-21T00:00:00+00:00',
    p0_count: 0, p1_count: 1, p2_count: 2, plan_at: '2026-12-21T00:00:00+00:00',
  }));
  const items = renderSites({ count: sites.length, sites });
  assert.ok(items.length > 1, 'should split into multiple chunks');
  for (const it of items) {
    assert.ok(it.json.text.length <= 3900, `chunk too long: ${it.json.text.length}`);
    assert.equal((it.json.text.match(/<b>/g) || []).length, (it.json.text.match(/<\/b>/g) || []).length);
  }
  assert.equal(items[0].json.chunk_count, items.length);
  assert.equal(items[items.length - 1].json.chunk_index, items.length);
});

console.log(`\n${passed} batch-9 WF09 JS harness tests passed`);
