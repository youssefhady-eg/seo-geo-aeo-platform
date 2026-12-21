// Batch 8.1 JS harness: onboarding credentials guard (skip -> custom public crawl; creds keep adapter).
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/09_telegram_site_brain_chat.json', import.meta.url), 'utf8'));
if (!(Array.isArray(wf.nodes) && wf.nodes.length > 20 && wf.nodes.some((n) => n.name === 'Load Site Brain Q&A Context'))) {
  console.log('SKIP legacy WF09 harness: 87-node internals archived at commit 214dd04; active WF 09 is thin relay');
  process.exit(0);
}
const js = wf.nodes.find((n) => n.name === 'Process Onboarding Step').parameters.jsCode;
const run = (input) => {
  const fn = new Function('$input', js);
  const out = fn({ first: () => ({ json: input }) });
  return out[0].json;
};

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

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

test('skip at credentials step provisions custom public crawl (never non-custom with zero creds)', () => {
  const out = run({ ...base, cmd_args: 'skip', onboarding_state: credState });
  assert.equal(out.completed, true);
  assert.equal(out.provision_body.platform_adapter, 'custom');
  assert.equal('credentials' in out.provision_body, false);
  assert.equal(out.sync_body.domain, '69r7r7a.shop');
  assert.ok(out.reply_text.includes('<b>custom</b> — public crawl, no vondera credentials supplied'), out.reply_text);
  assert.ok(!out.reply_text.includes('with encrypted credentials'));
});

test('empty credentials input is treated as skip and falls back to custom', () => {
  const out = run({ ...base, cmd_args: '   ', onboarding_state: credState });
  assert.equal(out.provision_body.platform_adapter, 'custom');
  assert.equal('credentials' in out.provision_body, false);
  assert.ok(out.reply_text.includes('public crawl'), out.reply_text);
});

test('empty JSON object re-prompts with invalid-credentials error (no silent fallback)', () => {
  const out = run({ ...base, cmd_args: '{}', onboarding_state: credState });
  assert.equal(out.completed, false);
  assert.deepEqual(out.provision_body, {});
  assert.deepEqual(out.sync_body, {});
  assert.ok(out.reply_text.includes('Invalid credentials format'), out.reply_text);
  assert.ok(out.reply_text.includes('skip'), out.reply_text);
});

test('valid vondera credentials keep the vondera adapter and store encrypted credentials', () => {
  const out = run({ ...base, cmd_args: 'dummy-api-key-value', onboarding_state: credState });
  assert.equal(out.completed, true);
  assert.equal(out.provision_body.platform_adapter, 'vondera');
  assert.equal(out.provision_body.credentials.api_key, 'dummy-api-key-value');
  assert.ok(out.reply_text.includes('(vondera) with encrypted credentials'), out.reply_text);
  assert.equal(out.sync_body.domain, '69r7r7a.shop');
});

test('subdomain credentials skip falls back to custom while keeping parent_domain', () => {
  const state = {
    mode: 'add', step: 'sub_credentials', updated_at: '2026-12-21T00:00:00Z',
    payload: {
      tenant_id: base.tenant_id, user_id: base.user_id, domain: '69r7r7a.shop',
      current_sub: { domain: 'shop.69r7r7a.shop', detected_adapter: 'vondera' },
      monthly_post_quota: 10, monthly_token_cap: 2500000, en_enabled: true, ar_enabled: true, ar_dialect: 'msa',
    },
  };
  const out = run({ ...base, cmd_args: 'skip', onboarding_state: state });
  assert.equal(out.completed, true);
  assert.equal(out.provision_body.domain, 'shop.69r7r7a.shop');
  assert.equal(out.provision_body.platform_adapter, 'custom');
  assert.equal(out.provision_body.parent_domain, '69r7r7a.shop');
  assert.ok(out.reply_text.includes('public crawl, no vondera credentials supplied'), out.reply_text);
});

test('valid subdomain credentials keep the detected non-custom adapter', () => {
  const state = {
    mode: 'add', step: 'sub_credentials', updated_at: '2026-12-21T00:00:00Z',
    payload: {
      tenant_id: base.tenant_id, user_id: base.user_id, domain: '69r7r7a.shop',
      current_sub: { domain: 'shop.69r7r7a.shop', detected_adapter: 'vondera' },
    },
  };
  const out = run({ ...base, cmd_args: 'dummy-api-key-value', onboarding_state: state });
  assert.equal(out.provision_body.platform_adapter, 'vondera');
  assert.equal(out.provision_body.credentials.api_key, 'dummy-api-key-value');
});

console.log(`\n${passed} batch-8.1 onboarding JS harness tests passed`);
