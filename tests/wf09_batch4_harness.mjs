// Batch 4 JS harness: WF 09 Q&A formatting (pricing fallback duplication + staleness hint).
// Run on host:  node tests/wf09_batch4_harness.mjs
import fs from 'node:fs';
import assert from 'node:assert/strict';

const wf = JSON.parse(fs.readFileSync(new URL('../n8n-workflows/09_telegram_site_brain_chat.json', import.meta.url), 'utf8'));
if (!(Array.isArray(wf.nodes) && wf.nodes.length > 20 && wf.nodes.some((n) => n.name === 'Load Site Brain Q&A Context'))) {
  console.log('SKIP legacy WF09 harness: 87-node internals archived at commit 214dd04; active WF 09 is thin relay');
  process.exit(0);
}
const nodeOf = (name) => {
  const n = wf.nodes.find((x) => x.name === name);
  assert.ok(n && n.parameters && n.parameters.jsCode, `missing code node ${name}`);
  return n;
};
const fmtCode = nodeOf('Format Site Brain Q&A Reply').parameters.jsCode;
const promptCode = nodeOf('Build Site Brain Q&A Prompt').parameters.jsCode;

function runFormat({ built, ctx, json }) {
  const fn = new Function('$', '$json', fmtCode);
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  const out = fn($, json);
  return out[0].json;
}

const plain = (s) => String(s ?? '')
  .replace(/<[^>]+>/g, '')
  .replace(/[\u200E\u200F\u202A-\u202E\u2066-\u2069]/g, '');

const pricing = {
  sentence: 'ثلاث باقات بالجنيه المصري: البداية بـ 799 جنيه شهريًا، والنمو بـ 999 جنيه شهريًا، والتوسّع بـ 1,499 جنيه شهريًا',
  url: 'https://www.vondera.app/pricing',
  numbers: ['799', '999', '1,499'],
};
const built = {
  chat_id: 6473789279,
  pricing,
  stale_audits: [{ domain: 'vondera.app', audit_date: '2026-12-15', sync_date: '2026-12-18' }],
};
const ctx = {
  reply_language: 'ar',
  qa_domain: 'vondera.app',
  raw_text: 'ايه اسعار فونديرا ؟ وايه مشاكلهم في الـ SEO حاليا مع الاسباب وياريت كمان تديني SEO Plan',
};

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

test('no trailing pricing duplication when answer already shows tiers (1499 vs 1,499)', () => {
  const answer = [
    '**الأسعار:** البداية 799 جنيه شهريًا، والنمو 999 جنيه شهريًا، والتوسّع 1499 جنيه شهريًا (https://www.vondera.app/pricing).',
    '**مشاكل SEO:** لا توجد مشاكل حرجة في الصفحة الرئيسية حسب أحدث فحص.',
    '**SEO Plan:** استمر في مراقبة الأداء.',
  ].join('\n');
  const out = runFormat({ built, ctx, json: { content: answer } });
  const p = plain(out.text);
  assert.ok(!p.includes('ثلاث باقات بالجنيه المصري'), `pricing sentence must not be appended again:\n${out.text}`);
  assert.ok(p.includes('ملاحظة:'), 'staleness note should still be present (old audit date not in answer)');
  assert.ok(p.includes('/report vondera.app'), 'hint must point to /report <domain>');
  assert.ok(!/إعادة تشغيل \/audit|re-run \/audit/.test(p), 'no dead-end /audit hint');
});

test('Arabic-Indic digits match tier numbers (no false append)', () => {
  const answer = 'الباقات: ٧٩٩ و ٩٩٩ و ١٬٤٩٩ جنيه شهريًا.';
  const out = runFormat({ built, ctx, json: { content: answer } });
  assert.ok(!out.text.includes('ثلاث باقات بالجنيه المصري'), 'normalized Arabic-Indic digits must suppress the fallback');
});

test('pricing fallback still fires when NO tier number is shown, and lands BEFORE the staleness note', () => {
  const answer = 'أسعار فونديرا موجودة على صفحة الأسعار، وتشمل أكثر من باقة شهرية.';
  const out = runFormat({ built, ctx, json: { content: answer } });
  const idxSentence = out.text.indexOf('ثلاث باقات بالجنيه المصري');
  const idxNote = out.text.indexOf('ملاحظة:');
  assert.ok(idxSentence !== -1, 'fallback sentence should be appended when no prices are present');
  assert.ok(idxNote !== -1, 'staleness note expected');
  assert.ok(idxSentence < idxNote, 'pricing fallback must appear before the ملاحظة block');
  assert.ok(out.text.includes('https://www.vondera.app/pricing'));
});

test('staleness note skipped when answer already carries the audit date', () => {
  const answer = 'Technical SEO Audit (2026-12-15): لا مشاكل.';
  const out = runFormat({ built, ctx, json: { content: answer } });
  assert.ok(!out.text.includes('ملاحظة:'));
});

test('no staleness note when stale_audits is empty (fresh audit)', () => {
  const fresh = { ...built, stale_audits: [] };
  const out = runFormat({ built: fresh, ctx, json: { content: 'أسعار: 799 / 999 / 1,499.' } });
  assert.ok(!out.text.includes('ملاحظة:'));
  assert.ok(!out.text.includes('ثلاث باقات بالجنيه المصري'));
});

test('prompt builder staleness guidance points to /report, not /audit', () => {
  assert.ok(promptCode.includes('/report ${a.domain}'), 'prompt staleness() must recommend /report <domain>');
  assert.ok(promptCode.includes('run /report <domain> to refresh the audit'));
  assert.ok(!/re-run \/audit/.test(promptCode), 'no stale /audit recommendation left in prompt builder');
});

test('HTML is escaped and chunked output stays within Telegram limits with balanced tags', () => {
  const long = '<b>x</b> & '.repeat(600);
  const fn = new Function('$', '$json', fmtCode);
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  const items = fn($, { content: long });
  assert.ok(items.length >= 2, 'long reply is chunked');
  let joined = '';
  for (const it of items) {
    const t = it.json.text;
    assert.ok(t.length <= 4096, `chunk too long: ${t.length}`);
    assert.equal((t.match(/<code>/g) || []).length, (t.match(/<\/code>/g) || []).length, 'balanced <code>');
    assert.equal((t.match(/<b>/g) || []).length, (t.match(/<\/b>/g) || []).length, 'balanced <b>');
    assert.equal((t.match(/\u2066/g) || []).length, (t.match(/\u2069/g) || []).length, 'balanced isolates');
    joined += t;
  }
  assert.ok(joined.includes('&lt;b&gt;'), 'user <b> escaped');
  assert.ok(!joined.includes('<b>x</b>'), 'raw user HTML never present');
});

console.log(`\n${passed} batch-4 JS harness tests passed`);
