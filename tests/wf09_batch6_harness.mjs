// Batch 6 JS harness: WF 09 Q&A healthy-metric grounding, cause-vs-fix layout, Telegram HTML + BiDi.
// Run on the host:  node tests/wf09_batch6_harness.mjs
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
const fmtCode = codeOf('Format Site Brain Q&A Reply');
const promptCode = codeOf('Build Site Brain Q&A Prompt');
const RLM = '\u200F', LRI = '\u2066', PDI = '\u2069';

const ctxAr = {
  reply_language: 'ar',
  raw_text: 'ايه اسعار فونديرا ؟ وايه مشاكلهم في الـ SEO حاليا مع الاسباب وياريت كمان تديني SEO Plan',
  chat_id: 6473789279,
  qa_domain: 'vondera.app',
};
const briefAr = {
  flagged: ['Lighthouse lab LCP 5193 ms (Poor > 4000 ms)', 'CrUX field INP 360 ms (Needs Improvement 200-500 ms)'],
  healthy: ['TTFB 6 ms (Good <= 800 ms)', 'Lighthouse lab CLS 0.0248 (Good <= 0.1)', 'CrUX field CLS 0.01 (Good <= 0.1)', 'CrUX field LCP 2280 ms (Good <= 2500 ms)', 'Performance 68/100 (informational only, not a CWV threshold)'],
  missing: ['LCP element: PSI did not return the LCP element (lcp_element is empty) — do NOT claim the LCP element is an image/banner; state that PSI did not return it and make identifying it in DevTools/Lighthouse the first diagnostic step'],
  psi_status: 'ok',
};

function runFormat({ answer, built, ctx }) {
  const fn = new Function('$', '$json', fmtCode);
  const $ = (name) => ({ first: () => ({ json: name === 'Build Site Brain Q&A Prompt' ? built : ctx }) });
  return fn($, { content: answer });
}
const joinChunks = (items) => items.map((i) => i.json.text).join('\n');
const stripMarks = (s) => String(s ?? '').replace(/[\u200E\u200F\u202A-\u202E\u2066-\u2069]/g, '');

const baseBuilt = {
  chat_id: 6473789279,
  pricing: { sentence: '', url: 'https://www.vondera.app/pricing', numbers: [] },
  stale_audits: [],
  cwv_brief: briefAr,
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

test('"- P0:" normalised to Arabic-first marker with RLM and isolated P0/LCP/5193 ms', () => {
  const answer = [
    'مشاكل الـ SEO الحالية',
    '- P0: سرعة LCP بطيئة 5193 ms',
    'السبب المحتمل: استجابة الخادم بطيئة.',
  ].join('\n');
  const items = runFormat({ answer, built: baseBuilt, ctx: ctxAr });
  const text = joinChunks(items);
  const plainText = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(plainText.includes('• 🔴 حرج (P0) — سرعة LCP بطيئة 5193 ms'), `severity line: ${plainText}`);
  assert.ok(!text.includes('- P0:'), 'no raw "- P0:" left');
  const markerLine = text.split('\n').find((l) => l.includes('🔴'));
  assert.ok(markerLine.startsWith(RLM), 'Arabic line prefixed with RLM');
  assert.ok(text.includes(`${LRI}<code>P0</code>${PDI}`), 'P0 isolated outside <code>');
  assert.ok(text.includes(`${LRI}LCP${PDI}`), 'LCP isolated');
  assert.ok(text.includes(`${LRI}<code>5193 ms</code>${PDI}`), '5193 ms isolated outside code');
  const priceItems = runFormat({ answer: 'باقة التوسّع بـ 1,499 جنيه شهريًا وباقة 799 جنيه.', built: baseBuilt, ctx: ctxAr });
  const priceText = joinChunks(priceItems);
  assert.ok(priceText.includes(`${LRI}<code>1,499</code>${PDI}`), 'comma price 1,499 code-wrapped + isolated outside');
  assert.ok(priceText.includes(`${LRI}<code>799</code>${PDI}`), 'price 799 code-wrapped + isolated outside');
  const headerLine = text.split('\n').find((l) => l.includes('مشاكل الـ'));
  assert.ok(headerLine.startsWith('<b>') || headerLine.startsWith(RLM + '<b>'), 'header bolded');
});

test('inline URL with trailing period becomes its own clean LTR line with no marks inside', () => {
  const answer = 'التفاصيل حسب الرابط https://www.vondera.app/pricing.';
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const lines = text.split('\n');
  const urlLine = lines.find((l) => l.includes('vondera.app/pricing'));
  assert.ok(urlLine, 'URL line present');
  assert.equal(stripMarks(urlLine).trim(), 'https://www.vondera.app/pricing', 'URL clean, no trailing period');
  assert.ok(!/[.,،;]$/.test(urlLine.trim()), 'no trailing punctuation glued to URL');
  assert.ok(!urlLine.includes(RLM) && !urlLine.includes(LRI) && !urlLine.includes(PDI), 'no invisible marks inside URL line');
  assert.ok(lines.some((l) => l.startsWith(RLM) && l.includes('التفاصيل')), 'label line stays RTL');
});

test('وCTA -> و CTA and بـCTA -> بـ CTA outside URLs', () => {
  const answer = 'حسّن عناصر الواجهة وCTA ويراعى بـCTA الواضح.';
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const plain = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(plain.includes('و CTA'), `expected spaced waw: ${plain}`);
  assert.ok(plain.includes('بـ CTA'), `expected spaced ba: ${plain}`);
  assert.ok(!plain.includes('وCTA'), 'no glued waw');
  assert.ok(!plain.includes('بـCTA'), 'no glued ba');
});

test('pure English reply has zero RLM/LRI/PDI marks', () => {
  const ctxEn = { reply_language: 'en', raw_text: 'what are the SEO issues?', chat_id: 6473789279, qa_domain: 'shop.example' };
  const answer = [
    'SEO issues',
    '- P0: Slow LCP 5193 ms on the homepage.',
    'See https://shop.example/pricing.',
    'SEO Plan',
    '- Fix server response time.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxEn }));
  assert.ok(!text.includes(RLM), 'no RLM in English reply');
  assert.ok(!text.includes(LRI) && !text.includes(PDI), 'no isolates in English reply');
  const plainEn = text.replace(/<[^>]+>/g, '');
  assert.ok(plainEn.includes('• 🔴 Critical (P0) — Slow LCP 5193 ms on the homepage.'));
  assert.ok(text.split('\n').includes('https://shop.example/pricing'), 'pure URL line clean');
});

test('HTML is balanced and <, >, & in user/page data are escaped', () => {
  const answer = 'السعر < 100 & الرابط "ok" <b>raw</b>';
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const textNoMarks = stripMarks(text);
  assert.ok(textNoMarks.includes('&lt;'), '< escaped');
  assert.ok(textNoMarks.includes('&amp;'), '& escaped');
  assert.ok(textNoMarks.includes('&lt;b&gt;raw&lt;/b&gt;'), 'raw user <b> escaped');
  assert.ok(!text.includes('<b>raw</b>'), 'raw user html not present');
  assert.equal((text.match(/<b>/g) || []).length, (text.match(/<\/b>/g) || []).length);
  assert.equal((text.match(/<code>/g) || []).length, (text.match(/<\/code>/g) || []).length);
  assert.equal((text.match(/\u2066/g) || []).length, (text.match(/\u2069/g) || []).length);
  assert.ok(!text.includes('>') || !/<(?!\/?(?:b|code)>)/.test(text), 'only allowed tags present');
});

test('healthy TTFB/CLS lines are dropped deterministically; missing LCP element image claims dropped', () => {
  const answer = [
    'خطة التحسين',
    '- تحسين الـ TTFB وتحسين الـ CLS لتقليل المشاكل.',
    '- تحديد عنصر الـ LCP في DevTools.',
    '- مراجعة صورة الـ LCP الكبيرة وتقليل حجمها.',
    '- تحسين تقسيم المهام الطويلة لخفض INP 360 ms.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const plain = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(!plain.includes('TTFB'), 'healthy TTFB line removed');
  assert.ok(!plain.includes('CLS'), 'healthy CLS line removed');
  assert.ok(!/صورة الـ LCP|صورة LCP/.test(plain), 'image-claim about missing LCP element removed');
  assert.ok(plain.includes('DevTools'), 'DevTools identification step kept');
  assert.ok(plain.includes('INP 360 ms'), 'flagged INP line kept');
});

test('chunking keeps <= 4096 chars, never splits tags or isolates', () => {
  const many = Array.from({ length: 160 }, (_, i) => `• 🟠 مهم (P1) — بند رقم ${i + 1} مع LCP 5193 ms و INP 360 ms لمشكلة SEO طويلة.`).join('\n');
  const items = runFormat({ answer: many, built: baseBuilt, ctx: ctxAr });
  assert.ok(items.length > 1, 'long reply split');
  for (const it of items) {
    const t = it.json.text;
    assert.ok(t.length <= 4096, `chunk length ${t.length}`);
    assert.equal((t.match(/</g) || []).length, (t.match(/>/g) || []).length, 'no broken tag brackets');
    assert.equal((t.match(/<b>/g) || []).length, (t.match(/<\/b>/g) || []).length);
    assert.equal((t.match(/<code>/g) || []).length, (t.match(/<\/code>/g) || []).length);
    assert.equal((t.match(/\u2066/g) || []).length, (t.match(/\u2069/g) || []).length);
  }
});

test('prompt marks ttfb 6 ms and CLS 0.01/0.0248 healthy and lcp_element null as not returned by PSI', () => {
  const ctx = {
    reply_language: 'ar',
    raw_text: 'ايه مشاكل الـ SEO؟',
    chat_id: 6473789279,
    qa_domain: 'vondera.app',
    resolved_site_id: '0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7',
  };
  const row = {
    url: 'https://www.vondera.app/pricing', domain: 'vondera.app', title: 'Pricing', asset_type: 'page', score: 10,
    snippet: 'پلن', total_pages: 160, page_count: 116, blog_count: 44, llms_txt_excerpt: '', search_metrics_30d: null,
    resolved_site_id: '0a8b1f6c-8ec2-4c7f-8744-ad2f855f3de7',
    site_sync_state: [{ domain: 'vondera.app', latest_sync_at: '2026-12-18T00:00:00Z' }],
    site_audits: [{
      domain: 'vondera.app', latest_sync_at: '2026-12-18T00:00:00Z',
      technical_plan: {
        created_at: '2026-12-20T21:33:42Z', p0_count: 1, p1_count: 0, p2_count: 1, summary_excerpt: 's',
        p0_items: [{ title: 'Lighthouse lab LCP 5193 ms exceeds 4000 ms (Poor)', url: '', fix: 'Improve LCP (measured 5193 ms).' }],
        p1_items: [],
        p2_items: [{ title: 'CrUX field INP 360 ms is Needs Improvement (200-500 ms)', url: '', fix: 'Reduce interaction latency.' }],
        evidence: { psi_status: 'ok', perf_score: 68, lab_lcp_ms: 5193, lab_cls: 0.0248, lab_tbt_ms: 435, ttfb_ms: 6, lcp_element: null, crux_lcp_ms: 2280, crux_cls: 0.01, crux_inp_ms: 360, crux_inp_status: 'ok' },
      },
      cro_ux: null, geo_citations: [],
    }],
  };
  const fn = new Function('$', '$input', promptCode);
  const out = fn((name) => ({ first: () => ({ json: ctx }) }), { all: () => [{ json: row }] })[0].json;
  const user = out.qa_request.messages[1].content;
  const sys = out.qa_request.messages[0].content;
  const flaggedLine = user.split('\n').find((l) => l.includes('FLAGGED')) || '';
  const healthyLine = user.split('\n').find((l) => l.includes('HEALTHY')) || '';
  assert.ok(flaggedLine.includes('Lighthouse lab LCP 5193 ms'), 'flag LCP 5193');
  assert.ok(flaggedLine.includes('CrUX field INP 360 ms'), 'flag INP 360');
  assert.ok(!flaggedLine.includes('TTFB'), 'TTFB 6 ms not flagged');
  assert.ok(!/CLS/.test(flaggedLine), 'CLS not flagged');
  assert.ok(healthyLine.includes('TTFB 6 ms (Good <= 800 ms)'), 'TTFB classified healthy');
  assert.ok(healthyLine.includes('Lighthouse lab CLS 0.0248 (Good <= 0.1)'), 'lab CLS healthy');
  assert.ok(healthyLine.includes('CrUX field CLS 0.01 (Good <= 0.1)'), 'CrUX CLS healthy');
  assert.ok(user.includes('PSI did not return the LCP element'), 'missing element called out');
  assert.ok(user.includes('DevTools/Lighthouse'), 'diagnostic step instructed');
  assert.ok(sys.includes('CWV HEALTHY metrics'), 'healthy rule present');
  assert.ok(sys.includes('do NOT claim the LCP element is an image'), 'missing element rule present');
  assert.ok(sys.includes('"• 🔴 حرج (P0) — "'), 'Arabic-first severity marker rule present');
  assert.ok(sys.includes('الرابط:'), 'URL label rule present');
  assert.ok(sys.includes('«...»'), 'guillemets rule present');
  assert.ok(sys.includes('cite that exact TBT value'), 'TBT diagnostic citation rule present');
  assert.ok(sys.includes('ONLY emit severity items (P0/P1/P2) that match the FLAGGED'), 'phantom severity rule present');
  assert.ok(out.cwv_brief && out.cwv_brief.missing.some((m) => /LCP element/.test(m)), 'cwv_brief passed to formatter');
});

test('phantom P1 missing-lcp_element block is dropped; P0 evidence note and real P2 remain', () => {
  const answer = [
    'مشاكل الـ SEO الحالية',
    '• 🔴 حرج (P0) — بطء تحميل الصفحة',
    'الدليل: Lighthouse lab LCP 5193 ms، و PSI لم يرجع عنصر LCP.',
    'السبب المحتمل: صور ثقيلة.',
    '• 🟠 مهم (P1) — عدم تحديد عنصر LCP',
    'الدليل: PSI لم يرجع عنصر LCP.',
    'السبب المحتمل: عدم وجود عنصر واضح في الصفحة.',
    '• 🟡 تحسين (P2) — زمن التفاعل INP 360 ms',
    'الدليل: CrUX INP 360 ms.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const plainText = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(!plainText.includes('عدم تحديد عنصر'), 'phantom P1 title dropped');
  assert.ok(!text.includes('🟠'), 'no phantom P1 marker emitted');
  assert.ok(plainText.includes('PSI لم يرجع عنصر LCP'), 'telemetry gap stays inside P0 evidence line');
  assert.ok(plainText.includes('INP 360 ms'), 'real flagged P2 remains');
  assert.ok(plainText.includes('🔴 حرج (P0)'), 'P0 remains');
});

test('healthy TTFB synonym guard: strips استجابة السيرفر clause and drops استجابة الخادم action bullet', () => {
  const answer = [
    'مشاكل الـ SEO الحالية',
    '• 🟡 تحسين (P2) — زمن التفاعل INP 360 ms',
    'السبب المحتمل: موارد غير محسنة، وتأخير في استجابة السيرفر، وصور ثقيلة.',
    'خطة التحسين',
    '- تحسين استجابة الخادم لتسريع الموقع.',
    '- تحسين الصور وتقليل حجمها.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const plainText = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(!plainText.includes('استجابة السيرفر'), 'server response clause stripped from cause');
  assert.ok(!plainText.includes('استجابة الخادم'), 'server response action bullet dropped');
  assert.ok(plainText.includes('موارد غير محسنة'), 'other cause clauses kept');
  assert.ok(plainText.includes('صور ثقيلة'), 'remaining cause kept');
  assert.ok(plainText.includes('تحسين الصور'), 'unrelated action kept');
});

test('Arabic "- " bullets normalised to "• " and URL lead-in keeps a colon', () => {
  const answer = [
    'الأسعار',
    '- باقة البداية بـ 799 جنيه.',
    'التفاصيل عبر الرابط https://www.vondera.app/pricing.',
    'خطة التحسين',
    '- تحسين الصور.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const lines = text.split('\n');
  const plainLines = lines.map((l) => stripMarks(l.replace(/<[^>]+>/g, '')));
  assert.ok(plainLines.some((l) => l.startsWith('• باقة البداية')), 'price bullet normalized');
  assert.ok(plainLines.some((l) => l.startsWith('• تحسين الصور')), 'plan bullet normalized');
  assert.ok(!plainLines.some((l) => /^- /.test(l)), 'no "- " Arabic bullets left');
  const lead = plainLines.find((l) => l.includes('التفاصيل'));
  assert.ok(lead.endsWith(':'), `URL lead-in keeps colon: ${lead}`);
  assert.ok(lines.some((l) => l.trim() === 'https://www.vondera.app/pricing'), 'URL on its own clean LTR line');
});

test('flagged P0 line with healthy server clause + image claim keeps the issue and exact 5193 ms; MISSING bullet dropped', () => {
  const answer = [
    'مشاكل الـ SEO الحالية',
    '• 🔴 حرج (P0) — بطء تحميل الصفحة (LCP 5193 ms) يتجاوز 4000 ms (الدليل: Lighthouse lab LCP 5193 ms، السبب المحتمل: تحسين صورة الـ LCP، إزالة الموارد التي تعيق العرض، وتسريع استجابة السيرفر).',
    '• MISSING — عنصر الـ LCP غير مرئي في PSI (الدليل: PSI لم يرجع عنصر الـ LCP، السبب المحتمل: نقص البيانات أو telemetry gap).',
    '• 🟡 تحسين (P2) — ضعف استجابة التفاعل (INP 360 ms) يحتاج إلى تحسين (الدليل: CrUX field INP 360 ms، السبب المحتمل: تقليل زمن التفاعل، وتقسيم المهام الطويلة، وتحسين الأداء في lab TBT 435 ms).',
    'خطة التحسين',
    '- تحسين صورة الـ LCP وتقليل الموارد التي تعيق التحميل.',
    '- مراجعة وتحليل عنصر الـ LCP في أدوات التطوير وتحديد العنصر بدقة.',
    '- تحسين أداء الموقع بشكل عام عبر تحسين استجابة السيرفر وتقليل الموارد الثقيلة.',
  ].join('\n');
  const text = joinChunks(runFormat({ answer, built: baseBuilt, ctx: ctxAr }));
  const plainText = stripMarks(text.replace(/<[^>]+>/g, ''));
  assert.ok(plainText.includes('🔴 حرج (P0)'), 'flagged P0 issue kept');
  assert.ok(plainText.includes('LCP 5193 ms'), 'exact measured 5193 ms kept');
  assert.ok(!plainText.includes('استجابة السيرفر'), 'healthy server clause stripped inside P0');
  assert.ok(!plainText.includes('صورة الـ LCP'), 'image-claim clause stripped inside P0 and plan bullet dropped');
  assert.ok(!/MISSING/.test(plainText), 'MISSING bullet dropped');
  assert.ok(plainText.includes('INP 360 ms') && plainText.includes('TBT 435 ms'), 'flagged P2 + TBT kept');
  assert.ok(plainText.includes('مراجعة وتحليل عنصر الـ LCP'), 'valid DevTools LCP plan step kept');
});

console.log(`\n${passed} batch-6 WF09 JS harness tests passed`);
