// UI state tests for static/js/voice-input.js (Phase 1 push-to-talk).
// Runs the real script in jsdom with fake microphone, MediaRecorder and fetch.
// Usage: node test/voice-input.ui.test.mjs
import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';

const SRC = readFileSync(new URL('../static/js/voice-input.js', import.meta.url), 'utf8');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let failures = 0, passes = 0;
function check(name, cond, extra) {
  if (cond) { passes++; console.log('  ok   ' + name); }
  else { failures++; console.log('  FAIL ' + name + (extra ? ' :: ' + extra : '')); }
}

async function setup(opts = {}) {
  const dom = new JSDOM('<!doctype html><body></body>', {
    url: 'https://kitchen.test/kitchen.html' + (opts.query || ''),
    runScripts: 'outside-only', pretendToBeVisual: true,
  });
  const w = dom.window;
  const log = { gum: 0, fetches: [], tracksStopped: 0, aborted: 0 };
  Object.defineProperty(w, 'isSecureContext', { value: opts.insecure ? false : true });
  w.console.info = () => {};

  if (opts.timeoutScale) {
    const real = w.setTimeout.bind(w);
    w.setTimeout = (fn, ms, ...a) => real(fn, opts.timeoutScale[ms] ?? ms, ...a);
  }

  const makeStream = () => ({
    getTracks: () => [{ stop: () => { log.tracksStopped++; } }],
  });
  if (!opts.noMediaDevices) {
    Object.defineProperty(w.navigator, 'mediaDevices', {
      value: {
        getUserMedia: () => {
          log.gum++;
          if (opts.gumError) {
            const e = new Error('x'); e.name = opts.gumError; return Promise.reject(e);
          }
          return new Promise((r) => setTimeout(() => r(makeStream()), opts.gumDelay ?? 30));
        },
      },
    });
  }
  if (!opts.noRecorder) {
    w.MediaRecorder = class {
      constructor(stream, o) { this.state = 'inactive'; this.mimeType = (o && o.mimeType) || 'audio/webm'; }
      static isTypeSupported(t) { return t === 'audio/webm;codecs=opus'; }
      start() { this.state = 'recording'; }
      stop() {
        this.state = 'inactive';
        setTimeout(() => {
          const size = opts.blobSize ?? 9000;
          this.ondataavailable && this.ondataavailable({ data: new w.Blob([new Uint8Array(size)], { type: this.mimeType }) });
          this.onstop && this.onstop();
        }, 5);
      }
    };
  }
  log.exec = [];
  w.sfetch = (url, o) => {
    if (url === '/kitchen/voice/execute') {
      const body = JSON.parse(o.body);
      log.exec.push(body);
      const plan = (opts.execute || (() => ({ status: 200, body: { success: true, result: { executed: true, message: 'ok' } } })))(body, log.exec.length);
      return new Promise((resolve, reject) => {
        o.signal.addEventListener('abort', () => { const e = new Error('aborted'); e.name = 'AbortError'; reject(e); });
        setTimeout(() => {
          if (plan.netError) return reject(new TypeError('Failed to fetch'));
          if (plan.hang) return;
          resolve({ ok: plan.status < 400, status: plan.status, json: () => Promise.resolve(plan.body) });
        }, plan.delay ?? 30);
      });
    }
    log.fetches.push({ url, type: o.headers['Content-Type'], size: o.body.size });
    return new Promise((resolve, reject) => {
      o.signal.addEventListener('abort', () => {
        log.aborted++;
        const e = new Error('aborted'); e.name = 'AbortError'; reject(e);
      });
      setTimeout(() => {
        if (opts.netError) return reject(new TypeError('Failed to fetch'));
        const status = opts.status ?? 200;
        const body = opts.body ?? { success: true, transcript: 'Two Chicken Soup ready', timings: { server_ms: 700, transcribe_ms: 690 } };
        resolve({ ok: status < 400, status, json: () => Promise.resolve(body) });
      }, opts.fetchDelay ?? 40);
    });
  };
  w.eval(SRC);
  if (w.document.readyState === 'loading') await new Promise((r) => w.document.addEventListener('DOMContentLoaded', r));
  const $ = (s) => w.document.querySelector(s);
  const ui = {
    w, log,
    mic: $('#voiceMic'), panel: $('#voicePanel'),
    status: () => $('.voice-status').textContent,
    text: () => $('.voice-text').textContent,
    state: () => w.DineVoice.state(),
    click: (sel) => $(sel).click(),
    visible: (sel) => !$(sel).hidden,
  };
  return ui;
}

async function recordFor(ui, ms) {
  ui.mic.click();
  await sleep(60);            // getUserMedia resolves
  await sleep(ms);
  ui.mic.click();             // stop + submit
}

console.log('voice-input UI tests');

{ // 1. Happy path
  const ui = await setup();
  check('mic button rendered, panel hidden', ui.mic && ui.panel.hidden);
  ui.mic.click();
  check('tap -> starting', ui.state() === 'starting');
  await sleep(60);
  check('-> listening with prompt', ui.state() === 'listening' && /Listening/.test(ui.status()));
  check('Cancel shown while listening', ui.visible('.voice-cancel') && !ui.visible('.voice-retry'));
  await sleep(450);
  ui.mic.click();
  check('tap again -> processing', ui.state() === 'processing' && /Processing/.test(ui.status()));
  await sleep(120);
  check('result shows recognized text', ui.state() === 'result' && ui.text() === '“Two Chicken Soup ready”', ui.text());
  check('Try Again + Close shown', ui.visible('.voice-retry') && ui.visible('.voice-close') && !ui.visible('.voice-cancel'));
  check('exactly one upload, browser format unchanged', ui.log.fetches.length === 1 && ui.log.fetches[0].type === 'audio/webm;codecs=opus');
  check('microphone released after recording', ui.log.tracksStopped === 1);
  check('metrics recorded', ui.w.DineVoice.metrics.length === 1 && ui.w.DineVoice.metrics[0].stop_to_text_ms != null);
  check('debug line hidden without ?debug=1', !ui.visible('.voice-debug'));
  ui.click('.voice-close');
  check('Close -> idle, panel hidden', ui.state() === 'idle' && ui.panel.hidden);
}

{ // 2. Repeated recording via Try Again
  const ui = await setup();
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-retry'); await sleep(60);
  check('Try Again starts a new recording', ui.state() === 'listening');
  await sleep(450); ui.mic.click(); await sleep(120);
  check('second result shown, two uploads total', ui.state() === 'result' && ui.log.fetches.length === 2);
  check('mic released both times', ui.log.tracksStopped === 2);
}

{ // 3. Rapid clicks
  const ui = await setup({ gumDelay: 100 });
  for (let i = 0; i < 5; i++) ui.mic.click();
  await sleep(150);
  check('5 rapid taps while starting -> one mic request', ui.log.gum === 1 && ui.state() === 'listening');
  await sleep(400);
  ui.mic.click(); for (let i = 0; i < 5; i++) ui.mic.click();
  await sleep(150);
  check('taps while processing ignored -> one upload', ui.log.fetches.length === 1 && ui.state() === 'result');
}

{ // 4. Cancel while listening
  const ui = await setup();
  ui.mic.click(); await sleep(60);
  ui.click('.voice-cancel'); await sleep(50);
  check('cancel while listening -> idle, no upload', ui.state() === 'idle' && ui.log.fetches.length === 0);
  check('cancel releases microphone', ui.log.tracksStopped === 1);
}

{ // 5. Cancel while starting (permission prompt open)
  const ui = await setup({ gumDelay: 100 });
  ui.mic.click(); ui.click('.voice-cancel'); await sleep(150);
  check('cancel during mic start -> late stream released, stays idle', ui.state() === 'idle' && ui.log.tracksStopped === 1);
}

{ // 6. Cancel while processing
  const ui = await setup({ fetchDelay: 300 });
  await recordFor(ui, 450); await sleep(30);
  ui.click('.voice-cancel'); await sleep(350);
  check('cancel while processing aborts request, ignores late reply', ui.log.aborted === 1 && ui.state() === 'idle' && ui.panel.hidden);
}

{ // 7. Permission denied
  const ui = await setup({ gumError: 'NotAllowedError' }); ui.mic.click(); await sleep(20);
  check('permission denied message', ui.state() === 'error' && /blocked/.test(ui.status()), ui.status());
}
{ const ui = await setup({ gumError: 'NotFoundError' }); ui.mic.click(); await sleep(20);
  check('no microphone message', /No microphone/.test(ui.status())); }
{ const ui = await setup({ gumError: 'NotReadableError' }); ui.mic.click(); await sleep(20);
  check('mic busy message', /another app/.test(ui.status())); }

{ // 8. Unsupported / insecure
  const ui = await setup({ noRecorder: true }); ui.mic.click();
  check('unsupported browser message', /not supported/.test(ui.status()) && ui.log.gum === 0);
  const ui2 = await setup({ noMediaDevices: true }); ui2.mic.click();
  check('no mediaDevices -> unsupported', /not supported/.test(ui2.status()));
  const ui3 = await setup({ insecure: true }); ui3.mic.click();
  check('insecure (http) -> https message', /secure/.test(ui3.status()));
}

{ // 9. Empty recording
  const ui = await setup(); await recordFor(ui, 50); await sleep(50);
  check('too-short tap -> empty message, no upload', /Nothing was recorded/.test(ui.status()) && ui.log.fetches.length === 0);
  const ui2 = await setup({ blobSize: 200 }); await recordFor(ui2, 450); await sleep(50);
  check('tiny blob -> empty message, no upload', /Nothing was recorded/.test(ui2.status()) && ui2.log.fetches.length === 0);
}

{ // 10. Network / API failures
  const ui = await setup({ netError: true }); await recordFor(ui, 450); await sleep(120);
  check('network failure message', /reach the server/.test(ui.status()) && ui.visible('.voice-retry'));
  const ui2 = await setup({ status: 502, body: { success: false, error: { code: 'upstream_error' } } });
  await recordFor(ui2, 450); await sleep(120);
  check('API failure message', /Voice service failed/.test(ui2.status()));
  const ui3 = await setup({ status: 422, body: { success: false, error: { code: 'no_speech' } } });
  await recordFor(ui3, 450); await sleep(120);
  check('no speech message', /hear any words/.test(ui3.status()));
  const ui4 = await setup({ status: 504, body: { success: false, error: { code: 'timeout' } } });
  await recordFor(ui4, 450); await sleep(120);
  check('server timeout message', /too long/.test(ui4.status()));
}

{ // 11. Client timeout (16 s scaled down to 80 ms)
  const ui = await setup({ fetchDelay: 1000, timeoutScale: { 16000: 80 } });
  await recordFor(ui, 450); await sleep(200);
  check('client timeout aborts and shows message', ui.log.aborted === 1 && /too long/.test(ui.status()));
}

{ // 12. Auto-stop at 15 s (scaled down to 600 ms)
  const ui = await setup({ timeoutScale: { 15000: 600 } });
  ui.mic.click(); await sleep(750);
  check('auto-stop submits the recording', ui.log.fetches.length === 1);
  await sleep(100);
  check('auto-stop result shown', ui.state() === 'result');
}

{ // 13. Tab hidden while listening
  const ui = await setup();
  ui.mic.click(); await sleep(60);
  Object.defineProperty(ui.w.document, 'hidden', { value: true, configurable: true });
  ui.w.document.dispatchEvent(new ui.w.Event('visibilitychange'));
  check('hidden tab cancels and releases mic', ui.state() === 'idle' && ui.log.tracksStopped === 1);
}

{ // 14. Debug metrics line
  const ui = await setup({ query: '?debug=1' }); await recordFor(ui, 450); await sleep(120);
  check('?debug=1 shows timing line', ui.visible('.voice-debug') && /total/.test(ui.w.document.querySelector('.voice-debug').textContent));
}

{ // 15. Transcript is shown as text, never as HTML
  const ui = await setup({ body: { success: true, transcript: '<img src=x onerror=alert(1)>' } });
  await recordFor(ui, 450); await sleep(120);
  check('transcript inserted as text (no HTML)', !ui.w.document.querySelector('.voice-text img'));
}

// ── Phase 2: command display ─────────────────────────────────────────────
const cmdBody = (command) => ({ success: true, transcript: '2 Chicken Soup ready', command,
  timings: { server_ms: 700, transcribe_ms: 690, interpret_ms: 0.3 } });
const cmdText = (ui) => ui.w.document.querySelector('.voice-cmd').textContent;

{ // 16. Valid command
  const ui = await setup({ body: cmdBody({ status: 'VALID', dishId: 80, dishName: 'Chicken Soup', quantity: 2,
    portion: null, action: 'MARK_READY', message: '' }) });
  await recordFor(ui, 450); await sleep(120);
  const t = cmdText(ui);
  check('panel titled VOICE COMMAND', ui.w.document.querySelector('.voice-panel-title').textContent === 'VOICE COMMAND');
  check('shows Heard + transcript', ui.status() === 'Heard:' && ui.text() === '“2 Chicken Soup ready”');
  check('valid: dish, quantity, action, status shown', /Understood:/.test(t) && /DishChicken Soup/.test(t) &&
    /Quantity2/.test(t) && /ActionReady/.test(t) && /Status: Valid/.test(t), t);
  check('no portion row when dish has one portion', !/Portion/.test(t));
  check('no Execute button', ![...ui.w.document.querySelectorAll('#voicePanel button')].some((b) => /execute/i.test(b.textContent)));
}

{ // 17. Half portion + start action
  const ui = await setup({ body: cmdBody({ status: 'VALID', dishId: 9, dishName: 'Paneer Tikka Half', quantity: 2,
    portion: 'HALF', action: 'START_PREPARING' }) });
  await recordFor(ui, 450); await sleep(120);
  const t = cmdText(ui);
  check('portion and start action labels', /PortionHalf/.test(t) && /ActionStart preparing/.test(t), t);
}

{ // 18. Ambiguous with candidates
  const ui = await setup({ body: cmdBody({ status: 'AMBIGUOUS', reason: 'DISH_AMBIGUOUS',
    message: 'More than one dish matches. Please say the full dish name.', candidates: ['Paneer Chilly', 'Paneer Tikka'] }) });
  await recordFor(ui, 450); await sleep(120);
  const t = cmdText(ui);
  check('ambiguous: simple message + suggestions + status', /More than one dish/.test(t) &&
    /Did you mean: Paneer Chilly, Paneer Tikka\?/.test(t) && /Status: Needs check/.test(t) && !/Understood/.test(t), t);
  check('Try Again offered', ui.visible('.voice-retry'));
}

{ // 19. Invalid
  const ui = await setup({ body: cmdBody({ status: 'INVALID', reason: 'DISH_NOT_FOUND',
    message: 'Could not identify the dish. Please try again.' }) });
  await recordFor(ui, 450); await sleep(120);
  check('invalid: plain message, no technical codes', /Could not identify the dish/.test(cmdText(ui)) && !/DISH_NOT_FOUND/.test(cmdText(ui)));
}

{ // 20. Server without command field (Phase 1 response) still works
  const ui = await setup();
  await recordFor(ui, 450); await sleep(120);
  check('no command -> transcript only', ui.state() === 'result' && ui.panel.querySelector('.voice-cmd').hidden);
}

{ // 21. Command block cleared on Try Again / Close
  const ui = await setup({ body: cmdBody({ status: 'VALID', dishName: 'X', quantity: 1, action: 'MARK_READY' }) });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-retry'); await sleep(60);
  check('command block hidden while recording again', ui.panel.querySelector('.voice-cmd').hidden && cmdText(ui) === '');
  ui.click('.voice-cancel');
}

{ // 22. Dish names rendered as text
  const ui = await setup({ body: cmdBody({ status: 'VALID', dishName: '<img src=x onerror=alert(1)>', quantity: 1, action: 'MARK_READY' }) });
  await recordFor(ui, 450); await sleep(120);
  check('dish name inserted as text (no HTML)', !ui.w.document.querySelector('.voice-cmd img'));
}

// ── Phase 3: confirmation + execution ───────────────────────────────────
const VALID_CMD = { status: 'VALID', dishId: 80, dishName: 'Chicken Soup', quantity: 2, portion: 'FULL', action: 'MARK_READY' };
const CONF = { canConfirm: true, token: 'tok.abc', executionId: 'e1', fromStatus: 'Preparing', toStatus: 'Ready', available: 3 };
const confBody = (conf = CONF, cmd = VALID_CMD) => ({ success: true, transcript: '2 Chicken Soup ready', command: cmd, confirmation: conf,
  timings: { server_ms: 700 } });
const okExec = () => ({ status: 200, body: { success: true, result: { executed: true, duplicate: false,
  message: '2 Chicken Soup marked Ready', timings: { server_ms: 120, transaction_ms: 90 } } } });
const $q = (ui, s) => ui.w.document.querySelector(s);

{ // 23. Confirmation panel
  const ui = await setup({ body: confBody(), execute: okExec });
  let changed = 0; ui.w.document.addEventListener('dineos:kot-changed', () => changed++);
  await recordFor(ui, 450); await sleep(120);
  const t = cmdText(ui);
  check('valid + confirmable -> confirm state', ui.state() === 'confirm', ui.state());
  check('confirm shows dish, quantity, portion, transition', /Chicken Soup/.test(t) && /Quantity2/.test(t) &&
    /PortionFull/.test(t) && /Preparing → Ready/.test(t), t);
  check('CONFIRM + CANCEL visible, Try Again/Close hidden', ui.visible('.voice-confirm') && ui.visible('.voice-reject') &&
    !ui.visible('.voice-retry') && !ui.visible('.voice-close'));
  check('microphone already released before confirmation', ui.log.tracksStopped === 1);
  await sleep(300);
  check('silence is not confirmation (no execute call)', ui.log.exec.length === 0 && ui.state() === 'confirm');
  ui.click('.voice-confirm');
  check('confirm -> executing, button disabled', ui.state() === 'executing' && $q(ui, '.voice-confirm').disabled);
  ui.click('.voice-confirm'); ui.click('.voice-confirm');
  await sleep(80);
  check('one execute request with the token', ui.log.exec.length === 1 && ui.log.exec[0].token === 'tok.abc' && ui.log.exec[0].checkOnly === false);
  check('success message shown', ui.state() === 'done' && /2 Chicken Soup marked Ready/.test(cmdText(ui)), cmdText(ui));
  check('dashboard refresh event fired once', changed === 1);
  check('Close and Try Again after success', ui.visible('.voice-close') && ui.visible('.voice-retry'));
}

{ // 24. Cancel never executes
  const ui = await setup({ body: confBody(), execute: okExec });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-reject'); await sleep(50);
  check('CANCEL -> idle, no execute call', ui.state() === 'idle' && ui.log.exec.length === 0);
  await recordFor(ui, 450); await sleep(120);
  ui.w.document.dispatchEvent(new ui.w.KeyboardEvent('keydown', { key: 'Escape' }));
  check('Escape in confirm -> closed, no execute', ui.state() === 'idle' && ui.log.exec.length === 0);
  await recordFor(ui, 450); await sleep(120);
  ui.mic.click(); await sleep(60);
  check('speaking again discards the pending command', ui.state() === 'listening' && ui.log.exec.length === 0);
  ui.click('.voice-cancel');
}

{ // 25. Server rejects (stale state)
  const ui = await setup({ body: confBody(), execute: () => ({ status: 409, body: { success: false,
    error: { code: 'insufficient_quantity', message: 'Only 1 Chicken Soup is currently preparing.' } } }) });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-confirm'); await sleep(80);
  check('rejection message shown, nothing to retry', ui.state() === 'error' &&
    /Only 1 Chicken Soup is currently preparing/.test(cmdText(ui)) && !ui.visible('.voice-confirm'), cmdText(ui));
  check('no technical code shown', !/insufficient_quantity/.test(ui.panel.textContent));
}

{ // 26. Network failure -> uncertain -> check result (same execution id)
  const ui = await setup({ body: confBody(), execute: (b, n) => n === 1 ? { netError: true }
    : { status: 200, body: { success: true, result: { executed: true, duplicate: true, message: '2 Chicken Soup marked Ready' } } } });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-confirm'); await sleep(80);
  check('network failure -> uncertain with Check result', ui.state() === 'uncertain' && ui.visible('.voice-check') && !ui.visible('.voice-confirm'));
  await sleep(300);
  check('no automatic re-send', ui.log.exec.length === 1);
  ui.click('.voice-check'); await sleep(80);
  check('check uses same token with checkOnly', ui.log.exec.length === 2 && ui.log.exec[1].token === 'tok.abc' && ui.log.exec[1].checkOnly === true);
  check('check shows the original result', ui.state() === 'done' && /marked Ready/.test(cmdText(ui)));
}

{ // 27. Check says not applied -> confirm again with the same token
  const ui = await setup({ body: confBody(), execute: (b, n) => n === 1 ? { netError: true }
    : n === 2 ? { status: 200, body: { success: true, result: { executed: false, expired: false, message: 'This command was not applied.' } } }
    : okExec() });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-confirm'); await sleep(80);
  ui.click('.voice-check'); await sleep(80);
  check('not applied -> back to confirm with note', ui.state() === 'confirm' && /not applied/.test(cmdText(ui)));
  ui.click('.voice-confirm'); await sleep(80);
  check('re-confirm reuses the same execution token', ui.log.exec.length === 3 && ui.log.exec[2].token === 'tok.abc' && !ui.log.exec[2].checkOnly);
  check('then success', ui.state() === 'done');
}

{ // 28. Execute timeout -> uncertain
  const ui = await setup({ body: confBody(), execute: () => ({ hang: true }), timeoutScale: { 12000: 80 } });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-confirm'); await sleep(200);
  check('execute timeout -> uncertain', ui.state() === 'uncertain' && /No reply/.test(cmdText(ui)));
}

{ // 29. Valid but not enough in the queue: no confirm offered
  const ui = await setup({ body: confBody({ canConfirm: false, fromStatus: 'Preparing', toStatus: 'Ready', available: 1,
    code: 'insufficient_quantity', message: 'Only 1 Chicken Soup is currently preparing.' }) });
  await recordFor(ui, 450); await sleep(120);
  check('insufficient at preview -> message, no CONFIRM', ui.state() === 'result' && !ui.visible('.voice-confirm') &&
    /Only 1 Chicken Soup/.test(cmdText(ui)));
}

{ // 30. Mic disabled while executing; Escape ignored
  const ui = await setup({ body: confBody(), execute: () => ({ ...okExec(), delay: 200 }) });
  await recordFor(ui, 450); await sleep(120);
  ui.click('.voice-confirm'); await sleep(20);
  ui.w.document.dispatchEvent(new ui.w.KeyboardEvent('keydown', { key: 'Escape' }));
  check('mic disabled and Escape ignored while executing', ui.mic.disabled && ui.state() === 'executing');
  await sleep(250);
  check('completes after', ui.state() === 'done');
}

console.log(`\n${passes} passed, ${failures} failed`);
process.exit(failures ? 1 : 0);
