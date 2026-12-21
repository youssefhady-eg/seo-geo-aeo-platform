// Batch 9.3 JS harness: Q&A phantom-P1/URL-paren/filler fixes, pending-arg follow-up, explicit-site resolution.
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
const qaJs = codeOf('Format Site Brain Q&A Reply');
const evalJs = codeOf('Evaluate LLM Intent');
const INVIS_RE = /[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/;
const stripTags = (s) => String(s ?? '').replace(/<[^>]+>/g, '').replace(/[\u200E\u200F\u202A-\u202E\u2066-\u2069\u200B-\u200D\uFEFF]/g, '').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

let passed = 0;
function test(name, fn) {
  try { fn(); passed += 1; console.log('ok  -', name); }
  catch (err) { console.error('FAIL -', name); console.error(err); process.exitCode = 1; }
}

// ---------------- raw LLM output (01:15 UTC twin) -> Format Site Brain Q&A Reply ----------------
const RAW_LLM = `الأسعار
تبدأ باقات فونديرا في مصر من 799 جنيه شهريًا، وتشمل ثلاث خطط: البداية بـ 799 جنيه، النمو بـ 999 جنيه، والتوسّع بـ 1,499 جنيه (الرابط: https://www.vondera.app/pricing).

مشاكل الـ SEO الحالية
• 🔴 حرج (P0) — بطء تحميل الصفحة الرئيسية
الدليل: LCP 4306 ms (Poor > 4000 ms)
السبب المحتمل: وجود موارد غير محسنة، استجابة السيرفر بطيئة، وموارد غير مهيأة بشكل مناسب لتحسين الأداء.
• 🟠 مهم (P1) — عدم استرجاع عنصر LCP من PSI
الدليل: PSI لم يرجع عنصر LCP (lcp_element فارغ)
السبب المحتمل: telemetry gap، عدم تحديد العنصر بشكل صحيح في الصفحة أو عدم تحميله بشكل فعال.

خطة التحسين
- تحسين زمن تحميل LCP عبر تصغير وتحسين الصور، وتقليل الموارد التي تعيق التحميل.
- تقليل العمل على الخيط الرئيسي وتقسيم المهام الطويلة لتقليل INP.
- تحسين أداء الموارد والملفات المجمعة وتقليل الطلبات الخارجية.

يرجى ملاحظة أن نتائج الأداء الحالية تؤثر على تجربة المستخدم وترتيب الموقع في محركات البحث، ويجب التركيز على تحسينها بشكل مستمر.`;

const builtQA = {
  chat_id: 6473789279,
  pricing: { sentence: '', url: 'https://www.vondera.app/pricing', numbers: [] },
  stale_audits: [],
  cwv_brief: {
    flagged: ['Lighthouse lab LCP 4306 ms (Poor > 4000 ms)'],
    healthy: ['TTFB 5 ms (Good <= 800 ms)'],
    missing: ['LCP element: PSI did not return the LCP element (lcp_element is empty)'],
  },
};
const ctxQA = { reply_language: 'ar', raw_text: 'ايه اسعار فونديرا وايه مشاكل السيو؟', qa_domain: 'vondera.app' };
const runQA = (content) => {
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? builtQA : ctxQA }) });
  const fn = new Function('$', '$json', qaJs);
  return fn($, { content }).map((i) => i.json.text).join('\n');
};

test('Q&A formatter: keeps real P0 (4306 ms), drops phantom P1/telemetry gap + fake PSI plan bullet + filler, fixes dangling (الرابط:', () => {
  const raw = runQA(RAW_LLM);
  const plain = stripTags(raw);
  assert.ok(raw.includes('<code>4306 ms</code>'), raw);
  assert.ok(plain.includes('4306 ms'), plain);
  assert.ok(plain.includes('حرج (P0)'), plain);
  assert.ok(!plain.includes('P1'), 'phantom P1 must be gone:\n' + plain);
  assert.ok(!plain.includes('عدم استرجاع'), plain);
  assert.ok(!plain.includes('lcp_element'), plain);
  assert.ok(!plain.includes('telemetry gap'), plain);
  assert.ok(!plain.includes('لضمان استرجاعها'), 'fake PSI retrieval plan bullet must be dropped:\n' + plain);
  assert.ok(!plain.includes('يرجى ملاحظة'), 'filler note must be dropped:\n' + plain);
  // price + URL on next line with clean الرابط label, no unmatched parentheses
  const lines = raw.split('\n');
  const urlIdx = lines.findIndex((l) => l.trim() === 'https://www.vondera.app/pricing');
  assert.ok(urlIdx > 0, 'URL must be on own line:\n' + raw);
  assert.ok(lines[urlIdx - 1].includes('الرابط:'), 'label line before URL:\n' + lines[urlIdx - 1]);
  assert.equal(lines[urlIdx - 1].includes('('), false, 'no dangling ( in label line: ' + lines[urlIdx - 1]);
  assert.equal((raw.match(/\(/g) || []).length, (raw.match(/\)/g) || []).length, 'parens balanced');
  // chip + tag + isolate hygiene
  for (const m of raw.matchAll(/<code>([\s\S]*?)<\/code>/g)) assert.equal(INVIS_RE.test(m[1]), false, 'invisible in code: ' + m[1]);
  assert.equal((raw.match(/<b>/g) || []).length, (raw.match(/<\/b>/g) || []).length);
  assert.equal((raw.match(/<code>/g) || []).length, (raw.match(/<\/code>/g) || []).length);
  assert.equal((raw.match(/\u2066/g) || []).length, (raw.match(/\u2069/g) || []).length);
  // real P0 cause keeps only cause, healthy server clause stripped, and plan still has real bullets
  assert.ok(plain.includes('خطة التحسين'), plain);
  assert.ok(plain.includes('تقليل العمل على الخيط الرئيسي'), plain);
});

test('Q&A formatter: block removal triggers from attached evidence/cause lines even if header lacks phantom keywords', () => {
  const content = `• 🟠 مهم (P1) — ملاحظة تشخيصية
الدليل: PSI لم يرجع عنصر LCP (lcp_element فارغ)
السبب المحتمل: telemetry gap في القياس.
• 🔴 حرج (P0) — LCP بطيء
الدليل: LCP 4306 ms
- مراجعة عناصر LCP لضمان استرجاعها من خلال PSI`;
  const raw = runQA(content);
  const plain = stripTags(raw);
  assert.ok(!plain.includes('ملاحظة تشخيصية'), plain);
  assert.ok(!plain.includes('telemetry gap'), plain);
  assert.ok(!plain.includes('لضمان استرجاعها'), plain);
  assert.ok(plain.includes('LCP بطيء'), plain);
  assert.ok(plain.includes('4306 ms'), plain);
});

// ---------------- Parse Action: bare commands set pending; follow-ups dispatch ----------------
const baseOnb = {
  user_id: 'e88611fd-e48f-4017-87c5-585e2f3f0428', tenant_id: '095cba5f-1db0-4b7a-82d1-565da2af3be9',
  telegram_user_id: 6473789279, onboarding_state: null,
};
const runParse = (text, onboarding_state = null, extra = {}) => {
  const trigger = {
    update_id: 1,
    message: {
      message_id: 1, from: { id: 6473789279, is_bot: false, first_name: 'Owner' },
      chat: { id: 6473789279, type: 'private' }, date: 1, text,
    },
  };
  const fn = new Function('$', '$json', parseJs);
  const $ = () => ({ first: () => ({ json: trigger }) });
  return fn($, { ...baseOnb, onboarding_state, ...extra })[0].json;
};
const pendingState = (step, opts = {}) => ({
  chat_id: 6473789279, mode: 'await_arg', step,
  payload: { telegram_user_id: opts.telegram_user_id ?? 6473789279 },
  updated_at: opts.updated_at || new Date().toISOString(),
});

test('bare single-domain commands set 5-min pending state (pending_write=set) and keep Batch 9.2 usage replies', () => {
  for (const cmd of ['health', 'audit', 'sync', 'report', 'discover', 'cro']) {
    const p = runParse(`/${cmd}`);
    assert.equal(p.pending_write, 'set', cmd);
    assert.equal(p.pending_step, cmd, cmd);
    const fn = new Function('$input', prepareJs);
    const prep = fn({ first: () => ({ json: p }) })[0].json;
    assert.ok(prep.directReply.includes('<b>Usage:</b>') && prep.directReply.includes('<b>Example:</b>'), cmd);
  }
});

test('pending follow-up 69r7r7a.shop (and poisoned variant) clears state and dispatches exact command', () => {
  const expected = {
    health: (p) => p.action === 'health' && p.audit_domain === '69r7r7a.shop',
    audit: (p) => p.action === 'audit' && p.audit_domain === '69r7r7a.shop',
    discover: (p) => p.action === 'discover' && p.audit_domain === '69r7r7a.shop',
    cro: (p) => p.action === 'cro' && p.audit_domain === '69r7r7a.shop',
    sync: (p) => p.action === 'cmd' && p.cmd === 'sync' && p.cmd_args === '69r7r7a.shop',
    report: (p) => p.action === 'cmd' && p.cmd === 'report' && p.cmd_args === '69r7r7a.shop',
  };
  for (const [step, check] of Object.entries(expected)) {
    const p = runParse('69r7r7a.shop', pendingState(step));
    assert.equal(p.pending_write, 'clear', step);
    assert.ok(check(p), `${step}: ${JSON.stringify(p)}`);
    const p2 = runParse('\u206669r7r7a.shop\u2069', pendingState(step));
    assert.equal(p2.pending_write, 'clear', step + ' poisoned');
    assert.ok(check(p2), `${step} poisoned: ${JSON.stringify(p2)}`);
  }
});

test('pending follow-up override: /cancel, /sites and another bare command clear/replace cleanly', () => {
  let p = runParse('/cancel', pendingState('health'));
  assert.equal(p.action, 'onboard');
  assert.equal(p.cmd, 'cancel');
  assert.equal(p.pending_write, 'clear');

  p = runParse('/sites', pendingState('health'));
  assert.equal(p.action, 'cmd');
  assert.equal(p.cmd, 'sites');
  assert.equal(p.pending_write, 'clear');

  p = runParse('/health', pendingState('audit'));
  assert.equal(p.action, 'cmd');
  assert.equal(p.cmd, 'health');
  assert.equal(p.pending_write, 'set');
  assert.equal(p.pending_step, 'health');
});

test('expired (>5 min) pending state falls through normally and clears silently; no dispatch/onboarding', () => {
  const old = new Date(Date.now() - 6 * 60 * 1000).toISOString();
  const p = runParse('69r7r7a.shop', pendingState('health', { updated_at: old }));
  assert.equal(p.pending_write, 'clear');
  assert.notEqual(p.action, 'health');
  assert.notEqual(p.action, 'onboard');
  assert.equal(p.audit_domain, '');
  const p2 = runParse('69r7r7a.shop', pendingState('health', { telegram_user_id: 111111111 }));
  assert.equal(p2.pending_write, 'none', 'other user pending state untouched');
  assert.notEqual(p2.action, 'health');
});

test('invalid non-domain follow-up while pending clears state and re-prompts same command usage (never Q&A)', () => {
  const p = runParse('what about something else?', pendingState('sync'));
  assert.equal(p.pending_write, 'clear');
  assert.equal(p.action, 'cmd');
  assert.equal(p.cmd, 'sync');
  assert.equal(p.cmd_args, '');
  const prep = new Function('$input', prepareJs)({ first: () => ({ json: p }) })[0].json;
  assert.ok(prep.directReply.includes('<b>Usage:</b> <code>/sync &lt;domain&gt;</code>'), prep.directReply);
  assert.equal(prep.webhookUrl || '', '');
});

test('addsite/editsite onboarding states take precedence and are untouched by pending logic', () => {
  const addState = { chat_id: 6473789279, mode: 'add', step: 'domain', payload: {}, updated_at: new Date().toISOString() };
  let p = runParse('69r7r7a.shop', addState);
  assert.equal(p.action, 'onboard');
  assert.equal(p.cmd, 'reply');
  assert.equal(p.cmd_args, '69r7r7a.shop');
  assert.equal(p.pending_write, 'none');
  p = runParse('/health', addState);
  assert.equal(p.action, 'cmd');
  assert.equal(p.cmd, 'health');
  assert.equal(p.pending_write, 'none');
  assert.equal(p.pending_step, '');
});

// ---------------- Evaluate LLM Intent: explicit domain wins over LLM / keyword scoring ----------------
const runEval = (raw_text, cls) => {
  const ctx = {
    raw_text, permitted_domains: ['69r7r7a.shop', 'boostrank.net', 'vondera.app'],
    chat_id: 6473789279, user_id: baseOnb.user_id, tenant_id: baseOnb.tenant_id,
  };
  const $ = (name) => ({ first: () => ({ json: name === 'Build Intent Router Prompt' ? ctx : ctx }) });
  const fn = new Function('$', '$json', evalJs);
  return fn($, { content: JSON.stringify(cls) })[0].json;
};

test('Q&A site resolution: message naming 69r7r7a.shop forces qa_domain=69r7r7a.shop even if LLM says vondera.app', () => {
  const out = runEval('ايه مشاكل 69r7r7a.shop في السيو؟', {
    intent: 'site_brain_qa', domain: 'vondera.app', reply_language: 'ar',
  });
  assert.equal(out.route_mode, 'site_brain_qa');
  assert.equal(out.qa_domain, '69r7r7a.shop');
  assert.notEqual(out.qa_domain, 'vondera.app');
});

test('bare permitted domain routes cleanly to that site Q&A; single explicit unpermitted domain does not fall back', () => {
  const bare = runEval('69r7r7a.shop', { intent: 'clarify', domain: '', reply_language: 'en' });
  assert.equal(bare.route_mode, 'site_brain_qa');
  assert.equal(bare.qa_domain, '69r7r7a.shop');
  const unperm = runEval('what is wrong with other-shop.example?', {
    intent: 'site_brain_qa', domain: 'vondera.app', reply_language: 'en',
  });
  assert.equal(unperm.qa_domain, 'other-shop.example');
});

console.log(`\n${passed} batch-9.3 WF09 JS harness tests passed`);
