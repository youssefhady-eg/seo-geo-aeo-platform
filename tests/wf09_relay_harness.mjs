// Thin WF 09 relay Code-node harness (Batch 10.3).
// Run on host:  node tests/wf09_relay_harness.mjs
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/09_telegram_site_brain_chat.json', import.meta.url), 'utf8'));
const nodes = Object.fromEntries(wf.nodes.map((n) => [n.name, n]));
const codeOf = (name) => {
  const n = nodes[name];
  assert.ok(n && n.parameters && n.parameters.jsCode, `missing code node ${name}`);
  return n.parameters.jsCode;
};

function runCode(name, { input = {}, inputs = null, refs = {} } = {}) {
  const code = codeOf(name);
  const inputList = inputs ?? [input];
  const $input = {
    first: () => ({ json: inputList[0] ?? {} }),
    all: () => inputList.map((j) => ({ json: j })),
  };
  const $ = (ref) => {
    const list = refs[ref] ?? [];
    return {
      first: () => ({ json: list[0] ?? {} }),
      all: () => list.map((j) => ({ json: j })),
    };
  };
  const fn = new Function('$input', '$', code);
  return fn($input, $);
}

function validateCtx(resp, { chatId = 5, updateId = 9, callbackId = null, raw = null } = {}) {
  return runCode('Validate Worker Response', {
    input: raw ?? resp,
    refs: { 'Normalize Update': [{ chat_id: chatId, update_id: updateId, callback_query_id: callbackId }] },
  })[0].json;
}

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

const WORKER_PATHS = ['/audit/openaeo', '/audit/cro-ux', '/discover-subdomains', '/site/health', '/publish', '/undo', '/llm/complete'];
const WEBHOOK_PATHS = ['/webhook/provision-site', '/webhook/sync-site-brain', '/webhook/run-audit-report', '/webhook/research-calendar', '/webhook/onpage-optimize'];

const makeAction = (kind, path, extra = {}) => ({
  action_id: `a-${path}`, kind, method: 'POST', path, body: { x: 1 }, auth: kind === 'worker_http' ? 'worker_auth' : 'webhook_header_auth',
  timeout_ms: 15000, run_mode: 'background', ...extra,
});
const prepareActions = (actions) => {
  const ctx = validateCtx({ request_id: 'r1', reply_chunks: [], actions });
  return runCode('Prepare Actions', { refs: { 'Validate Worker Response': [ctx] } }).map((item) => item.json);
};

test('allowlist accepts every permitted worker and webhook relative path', () => {
  const actions = [
    ...WORKER_PATHS.map((p) => makeAction('worker_http', p)),
    ...WEBHOOK_PATHS.map((p) => makeAction('n8n_webhook', p)),
  ];
  const out = prepareActions(actions);
  assert.equal(out.length, actions.length);
  for (const item of out) {
    assert.equal(item.action_url.startsWith('http://'), true);
    assert.ok(WORKER_PATHS.includes(item.path) || WEBHOOK_PATHS.includes(item.path));
  }
  const worker = out.find((x) => x.kind === 'worker_http');
  const webhook = out.find((x) => x.kind === 'n8n_webhook');
  assert.equal(worker.action_url, 'http://worker:8000/audit/openaeo');
  assert.equal(webhook.action_url, 'http://n8n:5678/webhook/provision-site');
});

test('allowlist rejects absolute URLs, traversal, query smuggling and unknown paths', () => {
  const bad = [
    makeAction('worker_http', 'https://evil.example/audit/openaeo'),
    makeAction('worker_http', '//evil.example/audit/openaeo'),
    makeAction('worker_http', '/audit/../publish'),
    makeAction('worker_http', '/audit/openaeo?x=1'),
    makeAction('worker_http', '/audit/openaeo#x'),
    makeAction('worker_http', '/etc/passwd'),
    makeAction('n8n_webhook', 'http://n8n:5678/webhook/provision-site'),
    makeAction('n8n_webhook', '/webhook/unknown'),
    makeAction('other_kind', '/audit/openaeo'),
  ];
  assert.equal(prepareActions(bad).length, 0);
});

test('empty reply_chunks and actions produce a no-chunks marker and zero actions', () => {
  const ctx = validateCtx({ request_id: 'r1', reply_chunks: [], actions: [], answer_callback: null });
  assert.equal(ctx.response.reply_chunks.length, 0);
  const reply = runCode('Prepare Reply', { input: ctx, refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(reply.length, 1);
  assert.equal(reply[0].json.no_chunks, true);
  const actions = runCode('Prepare Actions', { refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(actions.length, 0);
});

test('answer_callback is only requested when callback_query_id and answer_callback are present', () => {
  const yes = validateCtx({ request_id: 'r1', reply_chunks: [], actions: [], answer_callback: 'OK' }, { callbackId: 'cb1' });
  assert.equal(Boolean(yes.callback_query_id && yes.response && yes.response.answer_callback), true);
  const no = validateCtx({ request_id: 'r1', reply_chunks: [], actions: [], answer_callback: 'OK' }, { callbackId: null });
  assert.equal(Boolean(no.callback_query_id && no.response && no.response.answer_callback), false);
  const noText = validateCtx({ request_id: 'r1', reply_chunks: [], actions: [], answer_callback: null }, { callbackId: 'cb1' });
  assert.equal(Boolean(noText.callback_query_id && noText.response && noText.response.answer_callback), false);
});

test('single chunk with reply_markup preserves markup on that chunk', () => {
  const markup = { inline_keyboard: [[{ text: 'Pick', callback_data: 'site_pick:abc' }]] };
  const ctx = validateCtx({ request_id: 'r1', reply_chunks: [{ text: '<b>Hi</b>', parse_mode: 'HTML', reply_markup: markup }], actions: [] });
  const out = runCode('Prepare Reply', { input: ctx, refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(out.length, 1);
  assert.deepEqual(out[0].json.reply_markup, markup);
  assert.equal(out[0].json.chat_id, 5);
  assert.equal(out[0].json.disable_web_page_preview, true);
});

test('multi-chunk reply has no markup until the final chunk', () => {
  const markup = { inline_keyboard: [[{ text: 'Approve', callback_data: 'approve:x:v1' }]] };
  const chunks = [
    { text: 'part 1', parse_mode: 'HTML', reply_markup: null },
    { text: 'part 2', parse_mode: 'HTML', reply_markup: null },
    { text: 'part 3', parse_mode: 'HTML', reply_markup: markup },
  ];
  const ctx = validateCtx({ request_id: 'r1', reply_chunks: chunks, actions: [] });
  const out = runCode('Prepare Reply', { input: ctx, refs: { 'Validate Worker Response': [ctx] } }).map((i) => i.json);
  assert.equal(out.length, 3);
  assert.equal(out[0].reply_markup, null);
  assert.equal(out[1].reply_markup, null);
  assert.deepEqual(out[2].reply_markup, markup);
});

test('continuation envelope shapes ok, error and timeout responses', () => {
  const action = { action_id: 'a1', kind: 'worker_http', path: '/audit/openaeo', timeout_ms: 90000, continuation_token: 'tok', request_id: 'r1', update_id: 9 };
  const ok = runCode('Build Action Results', {
    input: { domain: 'example.com', score: 68 },
    refs: { 'Prepare Actions': [action] },
  })[0].json;
  assert.equal(ok.status, 'ok');
  assert.equal(ok.http_status, 200);
  assert.deepEqual(ok.response, { domain: 'example.com', score: 68 });
  assert.equal(ok.error, null);
  assert.equal(ok.continuation_token, 'tok');
  assert.equal(ok.request_id, 'r1');
  assert.equal(ok.action_id, 'a1');

  const err = runCode('Build Action Results', {
    input: { statusCode: 502, error: 'bad gateway' },
    refs: { 'Prepare Actions': [action] },
  })[0].json;
  assert.equal(err.status, 'error');
  assert.equal(err.http_status, 502);
  assert.equal(err.error.code, 'http_error');
  assert.equal(err.error.retryable, false);
  assert.equal(err.response, null);

  const timeout = runCode('Build Action Results', {
    input: { error: { message: 'Request timeout (ETIMEDOUT)' } },
    refs: { 'Prepare Actions': [action] },
  })[0].json;
  assert.equal(timeout.status, 'timeout');
  assert.equal(timeout.error.code, 'timeout');
  assert.equal(timeout.error.retryable, true);
});

test('actions without continuation_token produce no action-result envelope', () => {
  const action = { action_id: 'a2', kind: 'n8n_webhook', path: '/webhook/sync-site-brain', timeout_ms: 15000, continuation_token: null, request_id: 'r1', update_id: 9 };
  const out = runCode('Build Action Results', { input: { ok: true }, refs: { 'Prepare Actions': [action] } });
  assert.equal(out.length, 0);
});

test('one-hop follow-up cap keeps at most one safe n8n follow-up action', () => {
  const ctx = { response: { request_id: 'r2', reply_chunks: [], actions: [] }, chat_id: 5, update_id: 9 };
  const resp = {
    request_id: 'r2',
    reply_chunks: [{ text: 'done', parse_mode: 'HTML', reply_markup: null }],
    actions: [
      { kind: 'n8n_webhook', path: '/webhook/sync-site-brain', body: { domain: 'a.example' }, timeout_ms: 15000 },
      { kind: 'n8n_webhook', path: '/webhook/sync-site-brain', body: { domain: 'b.example' }, timeout_ms: 15000 },
      { kind: 'worker_http', path: '/audit/openaeo', body: {} },
      { kind: 'n8n_webhook', path: '/webhook/../evil', body: {} },
      { kind: 'n8n_webhook', path: 'https://evil.example/webhook/x', body: {} },
    ],
  };
  const out = runCode('Parse Continuation Response', { input: resp, refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(out.length, 1);
  assert.equal(out[0].json.is_chunk, true);
  const follow = out[0].json.followup_action;
  assert.equal(follow.action_url, 'http://n8n:5678/webhook/sync-site-brain');
  assert.deepEqual(follow.body, { domain: 'a.example' });
  const followItems = runCode('Prepare Followup', { refs: { 'Parse Continuation Response': out.map((x) => x.json) } });
  assert.equal(followItems.length, 1);
  assert.equal(followItems[0].json.action_url, 'http://n8n:5678/webhook/sync-site-brain');
});

test('continuation with no chunks and no follow-up sends nothing', () => {
  const ctx = { response: { request_id: 'r2', reply_chunks: [], actions: [] }, chat_id: 5, update_id: 9 };
  const resp = { request_id: 'r2', reply_chunks: [], actions: [] };
  const out = runCode('Parse Continuation Response', { input: resp, refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(out.length, 1);
  assert.equal(out[0].json.is_chunk, false);
  assert.equal(out[0].json.followup_action, null);
  const followItems = runCode('Prepare Followup', { refs: { 'Parse Continuation Response': out.map((x) => x.json) } });
  assert.equal(followItems.length, 0);
});

test('invalid worker response synthesizes one safe error chunk with no actions', () => {
  const ctx = validateCtx(null, { raw: { error: 'connection refused' } });
  assert.equal(ctx.response.reply_chunks.length, 1);
  assert.match(ctx.response.reply_chunks[0].text, /Service temporarily unavailable/);
  assert.equal(ctx.response.actions.length, 0);
  const reply = runCode('Prepare Reply', { input: ctx, refs: { 'Validate Worker Response': [ctx] } });
  assert.equal(reply.length, 1);
  assert.match(reply[0].json.text, /Service temporarily unavailable/);
});

test('normalize update builds a valid payload for messages and callbacks', () => {
  const msgOut = runCode('Normalize Update', { input: { update_id: 3, message: { message_id: 1, from: { id: 5 }, chat: { id: 7, type: 'private' }, date: 1, text: '/health' } } })[0].json;
  assert.equal(msgOut.chat_id, 7);
  assert.equal(msgOut.payload.source, 'telegram');
  assert.equal(msgOut.payload.message.text, '/health');
  const cbOut = runCode('Normalize Update', { input: { update_id: 4, callback_query: { id: 'cb1', from: { id: 5 }, message: { message_id: 1, from: { id: 5 }, chat: { id: 7, type: 'private' }, date: 1 }, data: 'approve:x:v1' } } })[0].json;
  assert.equal(cbOut.callback_query_id, 'cb1');
  assert.equal(cbOut.payload.callback_query.data, 'approve:x:v1');
});

console.log(`\n${passed} relay harness tests passed`);
if (process.exitCode) process.exit(process.exitCode);
