// Batch 9.2 JS harness: exact usage + example prompts for all 20 registered commands (real WF09 nodes).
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
const parseJs = codeOf('Parse Action');
const prepareJs = codeOf('Prepare Command');
const renderJs = codeOf('Render Command Reply');
const onboardingJs = codeOf('Process Onboarding Step');

const INVIS_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/;
const stripTags = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');
const CLIENT_DOMAINS = ['boostrank.net', 'vondera.app', '69r7r7a.shop', 'wp_sandbox'];

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

const baseCtx = {
  user_id: 'e88611fd-e48f-4017-87c5-585e2f3f0428',
  tenant_id: '095cba5f-1db0-4b7a-82d1-565da2af3be9',
  onboarding_state: null,
};
const runParse = (text) => {
  const trigger = {
    update_id: 1,
    message: {
      message_id: 1, from: { id: 6473789279, is_bot: false, first_name: 'Owner' },
      chat: { id: 6473789279, type: 'private' }, date: 1, text,
    },
  };
  const fn = new Function('$', '$json', parseJs);
  const $ = () => ({ first: () => ({ json: trigger }) });
  return fn($, { ...baseCtx })[0].json;
};
const runPrepare = (parsed) => {
  const fn = new Function('$input', prepareJs);
  return fn({ first: () => ({ json: parsed }) })[0].json;
};
const runRender = (prepared, payload = null) => {
  const meta = { ...prepared, payload, directReply: prepared.directReply || '' };
  const fn = new Function('$', '$input', renderJs);
  const $ = () => ({ first: () => ({ json: meta }) });
  return fn($, { first: () => ({ json: {} }) });
};
const runOnboarding = (input) => {
  const fn = new Function('$input', onboardingJs);
  return fn({ first: () => ({ json: { chat_id: 6473789279, tenant_id: baseCtx.tenant_id, user_id: baseCtx.user_id, telegram_approval_chat_id: 6473789279, ...input } }) })[0].json;
};
const renderText = (prepared, payload = null) => runRender(prepared, payload).map((i) => i.json.text).join('\n');

function assertCleanHtml(text) {
  for (const m of text.matchAll(/<code>([\s\S]*?)<\/code>/g)) {
    assert.equal(INVIS_RE.test(m[1]), false, 'invisible inside <code>: ' + JSON.stringify(m[1]));
  }
  assert.equal((text.match(/<b>/g) || []).length, (text.match(/<\/b>/g) || []).length, 'balanced <b>');
  assert.equal((text.match(/<code>/g) || []).length, (text.match(/<\/code>/g) || []).length, 'balanced <code>');
}

function assertUsage(cmd, sig, example) {
  const parsed = runParse(`/${cmd}`);
  assert.equal(parsed.action, 'cmd', `/${cmd} bare action`);
  assert.equal(parsed.cmd, cmd);
  const prep = runPrepare(parsed);
  assert.equal(prep.webhookUrl || '', '', `/${cmd} bare must not set webhookUrl`);
  assert.equal((prep.sql_params || []).length, 0, `/${cmd} bare must not run SQL params`);
  assert.ok(prep.directReply, `/${cmd} bare directReply`);
  assert.ok(!prep.directReply.includes('Unknown command'), `/${cmd} bare must not be Unknown`);
  const text = renderText(prep);
  assert.ok(text.startsWith(`<b>Usage:</b> <code>/`), text);
  assert.ok(text.includes(`<b>Usage:</b> <code>/${cmd} `), text);
  assert.ok(text.includes(`<b>Example:</b> <code>/${cmd} `), text);
  assert.ok(stripTags(text).includes(sig), text);
  assert.ok(stripTags(text).includes(example), text);
  assertCleanHtml(text);
  const plain = stripTags(text);
  const lines = plain.split('\n').filter((l) => l.trim());
  assert.ok(lines.length === 3, `usage must have 3 lines: ${plain}`);
  assert.ok(lines[0].startsWith('Usage: /'), lines[0]);
  assert.ok(lines[1].length > 10 && !lines[1].startsWith('Example:'), lines[1]);
  assert.ok(lines[2].startsWith('Example: /'), lines[2]);
  for (const dom of CLIENT_DOMAINS) assert.equal(text.includes(dom), false, `usage for /${cmd} hardcodes client domain ${dom}`);
  return text;
}

// ---------------- All 13 arg-requiring commands ----------------
const USAGE = {
  health: ['/health <domain>', '/health example.com'],
  discover: ['/discover <domain>', '/discover example.com'],
  cro: ['/cro <domain> [url_or_slug]', '/cro example.com'],
  report: ['/report <domain>', '/report example.com'],
  audit: ['/audit <domain>', '/audit example.com'],
  approve: ['/approve <calendar_id> [version]', '/approve 00000000-0000-0000-0000-000000000000'],
  reject: ['/reject <calendar_id>', '/reject 00000000-0000-0000-0000-000000000000'],
  draft: ['/draft <domain> <keyword>', '/draft example.com technical seo checklist'],
  optimize: ['/optimize <domain> <url_or_slug> [instructions]', '/optimize example.com /pricing highlight ROI'],
  sync: ['/sync <domain>', '/sync example.com'],
  research: ['/research <domain> [topic|ar|en]', '/research example.com topic'],
  undo: ['/undo <snapshot_id | domain [slug]>', '/undo example.com'],
};

test('all 12 cmd-routed arg-requiring commands emit uniform Usage + Example when bare', () => {
  for (const [cmd, [sig, example]] of Object.entries(USAGE)) assertUsage(cmd, sig, example);
});

test('bare /editsite routes via onboarding and emits uniform Usage + Example', () => {
  const parsed = runParse('/editsite');
  assert.equal(parsed.action, 'onboard');
  assert.equal(parsed.cmd, 'editsite');
  const onb = runOnboarding(parsed);
  assert.ok(onb.reply_text.startsWith('<b>Usage:</b> <code>/editsite &lt;domain&gt;</code>'), onb.reply_text);
  assert.ok(onb.reply_text.includes('<b>Example:</b> <code>/editsite example.com</code>'), onb.reply_text);
  assert.ok(!onb.reply_text.includes('Unknown command'));
  assertCleanHtml(onb.reply_text);
  for (const dom of CLIENT_DOMAINS) assert.equal(onb.reply_text.includes(dom), false);
  assert.equal(onb.completed, false);
  assert.equal(Object.keys(onb.provision_body || {}).length, 0);
});

test('multi-arg commands missing required 2nd arg re-prompt instead of executing', () => {
  for (const [cmd, args, sig, example] of [
    ['draft', 'example.com', '/draft <domain> <keyword>', '/draft example.com technical seo checklist'],
    ['optimize', 'example.com', '/optimize <domain> <url_or_slug> [instructions]', '/optimize example.com /pricing highlight ROI'],
  ]) {
    const parsed = runParse(`/${cmd} ${args}`);
    assert.equal(parsed.action, 'cmd');
    const prep = runPrepare(parsed);
    assert.equal(prep.webhookUrl || '', '', `/${cmd} incomplete must not trigger webhook`);
    assert.equal((prep.sql_params || []).length, 0, `/${cmd} incomplete must not run SQL`);
    const text = renderText(prep);
    assert.ok(text.includes('<b>Usage:</b>') && text.includes('<b>Example:</b>'), text);
    assert.ok(!text.includes('Unknown command'));
    assert.ok(stripTags(text).includes(sig), text);
    assert.ok(stripTags(text).includes(example), text);
    assertCleanHtml(text);
  }
});

// ---------------- 7 no-required-arg commands keep working ----------------
test('help/sites/status/queue/pending keep working bare (no Unknown, no usage prompt)', () => {
  // help
  let p = runParse('/help');
  assert.equal(p.action, 'cmd');
  let prep = runPrepare(p);
  assert.ok(prep.directReply.includes('<b>BoostRank Command Reference</b>'), prep.directReply);
  assert.ok(prep.directReply.includes('<code>/health &lt;domain&gt;</code>'));
  assert.ok(prep.directReply.includes('<code>/sync &lt;domain&gt;</code>'));
  assert.ok(prep.directReply.includes('<code>/research &lt;domain&gt; [topic|ar|en]</code>'));
  assert.ok(prep.directReply.includes('<code>/approve &lt;calendar_id&gt; [version]</code>'));
  assert.ok(prep.directReply.includes('<code>/queue [domain]</code>'));
  assert.ok(prep.directReply.includes('<code>/pending [domain]</code>'));
  assert.ok(!prep.directReply.includes('Unknown command'));
  assertCleanHtml(renderText(prep));

  // sites
  p = runParse('/sites');
  assert.equal(p.action, 'cmd');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.sql.includes("'sites'"), 'sites SQL');
  assert.equal(renderText(prep, { count: 0, sites: [] }).includes('No active sites are permitted'), true);

  // status
  p = runParse('/status');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.sql.includes("'calendar'"), 'status SQL');
  assert.ok(renderText(prep, { calendar: {}, stuck: 0, tokens_month: 0, token_cap: 0, llm_month: {} }).includes('Platform Status'));

  // queue (optional domain)
  p = runParse('/queue');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.sql.includes('content_calendar'), 'queue SQL');
  assert.equal(renderText(prep, null).includes('Content calendar queue is currently empty.'), true);
  p = runParse('/queue example.com');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.equal(prep.sql_params[1], 'example.com');

  // pending (optional domain)
  p = runParse('/pending');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.sql.includes("'awaiting_approval'"), 'pending SQL');
  assert.equal(renderText(prep, null).includes('No drafts currently waiting for approval.'), true);
  p = runParse('/pending example.com');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.equal(prep.sql_params[1], 'example.com');
});

test('addsite and cancel keep working bare via onboarding', () => {
  let p = runParse('/addsite');
  assert.equal(p.action, 'onboard');
  assert.equal(p.cmd, 'addsite');
  let out = runOnboarding(p);
  assert.ok(out.reply_text.includes('Add New Site (Step 1/6)'), out.reply_text);
  assert.ok(out.sql.includes('telegram_onboarding_state'));
  assert.equal(out.sql_params[2], 'domain');

  p = runParse('/cancel');
  assert.equal(p.action, 'onboard');
  out = runOnboarding(p);
  assert.ok(out.reply_text.includes('Action cancelled'), out.reply_text);
  assert.ok(out.sql.includes('DELETE FROM telegram_onboarding_state'));
});

// ---------------- @botname / invisible / valid routing ----------------
test('/health with invisible chars and @BotUsername suffix returns /health usage cleanly', () => {
  const bare = renderText(runPrepare(runParse('/health')));
  for (const variant of ['/health \u2066\u2069', '/health   ', '/health@L0o0L23_bot', '/health@L0o0L23_bot \u2066\u2069']) {
    const p = runParse(variant);
    assert.equal(p.action, 'cmd', variant);
    assert.equal(p.cmd, 'health', variant);
    const text = renderText(runPrepare(p));
    assert.equal(text, bare, `variant differs: ${JSON.stringify(variant)}`);
    assert.ok(text.includes('<b>Usage:</b> <code>/health &lt;domain&gt;</code>'), text);
    assert.ok(text.includes('<b>Example:</b> <code>/health example.com</code>'), text);
    assert.equal(INVIS_RE.test(text), false);
    assertCleanHtml(text);
  }
});

test('/health example.com and @bot form route to action health with clean audit_domain', () => {
  for (const variant of ['/health example.com', '/health \u2066example.com\u2069', '/health@L0o0L23_bot example.com']) {
    const p = runParse(variant);
    assert.equal(p.action, 'health', variant);
    assert.equal(p.audit_domain, 'example.com', variant);
    assert.ok(!p.raw_text.includes('\u2066'));
  }
});

test('valid /sync example.com, /research example.com and /cro example.com still execute (no false usage)', () => {
  let p = runParse('/sync example.com');
  assert.equal(p.action, 'cmd');
  let prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.webhookUrl.includes('sync-site-brain'), prep.webhookUrl);
  assert.equal(prep.sql_params[1], 'example.com');

  p = runParse('/research example.com');
  prep = runPrepare(p);
  assert.equal(prep.directReply, '');
  assert.ok(prep.webhookUrl.includes('research-calendar'), prep.webhookUrl);
  assert.equal(prep.sql_params[1], 'example.com');

  p = runParse('/cro example.com');
  assert.equal(p.action, 'cro');
  assert.equal(p.audit_domain, 'example.com');
});

test('truly unknown command /foobar still returns Unknown command', () => {
  const p = runParse('/foobar');
  assert.equal(p.action, 'cmd');
  const prep = runPrepare(p);
  assert.ok(prep.directReply.includes('Unknown command <code>/foobar</code>'), prep.directReply);
  assert.ok(!prep.directReply.includes('<b>Usage:</b>'));
  const text = renderText(prep);
  assert.ok(text.includes('Unknown command <code>/foobar</code>'), text);
  assert.ok(text.includes('<code>/help</code>'));
});

test('all 20 registered commands bare: zero Unknown command across WF09 replies', () => {
  const all = ['help', 'sites', 'addsite', 'editsite', 'cancel', 'discover', 'cro', 'health', 'report', 'audit',
    'queue', 'pending', 'approve', 'reject', 'draft', 'optimize', 'sync', 'research', 'status', 'undo'];
  assert.equal(all.length, 20);
  for (const cmd of all) {
    const p = runParse(`/${cmd}`);
    if (p.action === 'onboard') {
      const out = runOnboarding(p);
      assert.equal(String(out.reply_text).includes('Unknown command'), false, `/${cmd} onboarding reply`);
    } else {
      const prep = runPrepare(p);
      assert.equal(String(prep.directReply).includes('Unknown command'), false, `/${cmd} directReply`);
      assert.notEqual(String(prep.directReply).trim() + '|' + String(prep.sql).trim(), '|', `/${cmd} produced nothing`);
    }
  }
});

console.log(`\n${passed} batch-9.2 WF09 JS harness tests passed`);
