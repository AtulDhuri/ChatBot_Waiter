/**
 * voice-input.js — Kitchen voice input (push-to-talk).
 *
 * Phase 1: record and transcribe. Phase 2: the server also interprets the
 * text into a command (dish, quantity, portion, action) and this panel shows
 * what was understood. Phase 3: a valid command shows a confirmation; only an
 * explicit CONFIRM tap sends it to POST /kitchen/voice/execute, which moves
 * the KOT quantities. Cancel, Close, Escape or silence never change anything.
 *
 * Tap the mic to start, tap again to stop. The recording is uploaded as-is
 * to POST /kitchen/voice/transcribe and the recognised text is shown. Nothing
 * else happens with the text in this phase: no commands, no KOT changes.
 *
 * States: idle -> starting -> listening -> processing -> result | error
 * Only one recording can exist at a time; every async callback checks a
 * run id so a cancelled run can never update the screen.
 *
 * Timing metrics go to the console ("[voice]") and window.DineVoice.metrics;
 * they are shown on screen only with ?debug=1 in the URL.
 */
(function () {
  'use strict';

  var ENDPOINT = '/kitchen/voice/transcribe';
  var EXECUTE_ENDPOINT = '/kitchen/voice/execute';
  var EXECUTE_TIMEOUT_MS = 12000;   // the server transaction takes well under a second
  var MAX_RECORD_MS = 15000;   // auto-stop and submit
  var MIN_RECORD_MS = 400;     // shorter taps count as "nothing recorded"
  var MIN_BYTES = 1000;        // matches the server's minimum
  var REQUEST_TIMEOUT_MS = 16000;   // server gives up on the speech API at 10 s
  var MIME_CANDIDATES = [
    'audio/webm;codecs=opus',
    'audio/ogg;codecs=opus',
    'audio/mp4',
    'audio/webm'
  ];
  var DEBUG = /[?&]debug=1\b/.test(location.search);

  var MSG = {
    insecure: 'Microphone needs a secure (https) connection.',
    unsupported: 'Voice input is not supported in this browser.',
    denied: 'Microphone access was blocked. Allow the microphone in the browser settings and try again.',
    nomic: 'No microphone was found on this device.',
    busy: 'The microphone is being used by another app.',
    micfail: 'Could not start the microphone. Please try again.',
    empty: 'Nothing was recorded. Tap the mic, speak, then tap again.',
    offline: 'No network connection. Check Wi-Fi and try again.',
    network: 'Could not reach the server. Please try again.',
    timeout: 'Taking too long. Please try again.',
    server: 'Voice service failed. Please try again.',
    forbidden: 'Your account cannot use voice input.',
    nospeech: 'Could not hear any words. Please try again.',
    uncertain: 'Lost connection. The KOT may or may not have been updated. Tap "Check result".',
    uncertainTimeout: 'No reply from the server. The KOT may or may not have been updated. Tap "Check result".'
  };

  var state = 'idle';
  var runId = 0;
  var stream = null;
  var recorder = null;
  var chunks = [];
  var autoStopTimer = null;
  var tickTimer = null;
  var controller = null;
  var timedOut = false;
  var t = {};
  var metrics = [];

  // ── DOM ────────────────────────────────────────────────────────────────
  var mic, panel, statusEl, textEl, cmdEl, timerEl, debugEl, cancelBtn, retryBtn, closeBtn;
  var confirmBtn, rejectBtn, checkBtn;
  var pending = null;        // { token, executionId, dishName, quantity, ... } awaiting CONFIRM
  var execRun = 0;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function buildUi() {
    mic = el('button', 'voice-mic');
    mic.type = 'button';
    mic.id = 'voiceMic';
    mic.setAttribute('aria-label', 'Voice input: tap to speak');
    mic.innerHTML = '<span class="voice-mic-icon" aria-hidden="true">🎤</span>' +
      '<span class="voice-mic-label">Speak</span>';
    mic.addEventListener('click', onMicClick);

    panel = el('div', 'voice-panel');
    panel.id = 'voicePanel';
    panel.hidden = true;
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Voice input');
    var head = el('div', 'voice-panel-head');
    head.appendChild(el('span', 'voice-panel-title', 'VOICE COMMAND'));
    timerEl = el('span', 'voice-timer');
    head.appendChild(timerEl);
    statusEl = el('div', 'voice-status');
    statusEl.setAttribute('aria-live', 'polite');
    textEl = el('div', 'voice-text');
    textEl.setAttribute('aria-live', 'polite');
    cmdEl = el('div', 'voice-cmd');
    cmdEl.hidden = true;
    debugEl = el('div', 'voice-debug');
    debugEl.hidden = true;
    var actions = el('div', 'voice-actions');
    confirmBtn = el('button', 'voice-btn voice-confirm', 'CONFIRM');
    rejectBtn = el('button', 'voice-btn voice-reject', 'CANCEL');
    checkBtn = el('button', 'voice-btn voice-check', 'Check result');
    cancelBtn = el('button', 'voice-btn voice-cancel', 'Cancel');
    retryBtn = el('button', 'voice-btn voice-retry', 'Try Again');
    closeBtn = el('button', 'voice-btn voice-close', 'Close');
    [confirmBtn, rejectBtn, checkBtn, cancelBtn, retryBtn, closeBtn].forEach(function (b) { b.type = 'button'; actions.appendChild(b); });
    confirmBtn.addEventListener('click', function () { if (state === 'confirm') executeCommand(false); });
    rejectBtn.addEventListener('click', function () { if (state === 'confirm') { pending = null; render('idle'); } });
    checkBtn.addEventListener('click', function () { if (state === 'uncertain') executeCommand(true); });
    cancelBtn.addEventListener('click', cancel);
    retryBtn.addEventListener('click', function () { if (isSettled()) start(); });
    closeBtn.addEventListener('click', close);

    panel.appendChild(head);
    panel.appendChild(statusEl);
    panel.appendChild(textEl);
    panel.appendChild(cmdEl);
    panel.appendChild(debugEl);
    panel.appendChild(actions);
    document.body.appendChild(panel);
    document.body.appendChild(mic);
    document.body.classList.add('has-voice-mic');
  }

  function render(newState, status, text) {
    state = newState;
    mic.classList.toggle('is-listening', state === 'listening');
    mic.classList.toggle('is-processing', state === 'processing' || state === 'starting');
    mic.disabled = state === 'processing' || state === 'starting' || state === 'executing';
    mic.setAttribute('aria-pressed', state === 'listening' ? 'true' : 'false');
    mic.querySelector('.voice-mic-label').textContent =
      state === 'listening' ? 'Stop' : (state === 'processing' ? '…' : 'Speak');
    mic.setAttribute('aria-label', state === 'listening'
      ? 'Stop recording and send' : 'Voice input: tap to speak');

    panel.hidden = state === 'idle';
    panel.classList.toggle('is-error', state === 'error' || state === 'uncertain');
    panel.classList.toggle('is-done', state === 'done');
    statusEl.textContent = status || '';
    textEl.textContent = text || '';
    textEl.hidden = !text;
    var keepCmd = state === 'result' || state === 'confirm' || state === 'executing' || state === 'done' ||
      state === 'uncertain' || (state === 'error' && pending);
    if (!keepCmd) { cmdEl.hidden = true; cmdEl.textContent = ''; }
    if (state !== 'confirm' && state !== 'executing' && state !== 'uncertain') pending = null;
    var busy = state === 'starting' || state === 'listening' || state === 'processing';
    var confirming = state === 'confirm' || state === 'executing';
    cancelBtn.hidden = !busy;
    confirmBtn.hidden = !confirming;
    confirmBtn.disabled = state === 'executing';
    confirmBtn.textContent = state === 'executing' ? 'Updating…' : 'CONFIRM';
    rejectBtn.hidden = state !== 'confirm';
    checkBtn.hidden = state !== 'uncertain';
    retryBtn.hidden = busy || confirming || state === 'uncertain';
    closeBtn.hidden = busy || confirming;
    if (state !== 'listening') timerEl.textContent = '';
    if (state !== 'result') debugEl.hidden = true;
  }

  function isSettled() {
    return state === 'idle' || state === 'result' || state === 'error' || state === 'confirm' ||
      state === 'done' || state === 'uncertain';
  }

  // ── Recording ──────────────────────────────────────────────────────────
  function onMicClick() {
    if (state === 'listening') { stopAndSubmit(); return; }
    if (isSettled()) start();
    // starting / processing: ignore extra taps (no double recordings).
  }

  function pickMime() {
    if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== 'function') return '';
    for (var i = 0; i < MIME_CANDIDATES.length; i++) {
      if (MediaRecorder.isTypeSupported(MIME_CANDIDATES[i])) return MIME_CANDIDATES[i];
    }
    return '';  // let the browser choose its default
  }

  function getMic() {
    var wanted = { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } };
    return navigator.mediaDevices.getUserMedia(wanted).catch(function (err) {
      if (err && (err.name === 'OverconstrainedError' || err.name === 'TypeError')) {
        return navigator.mediaDevices.getUserMedia({ audio: true });
      }
      throw err;
    });
  }

  function micErrorMessage(err) {
    var n = err && err.name;
    if (n === 'NotAllowedError' || n === 'SecurityError' || n === 'PermissionDeniedError') return MSG.denied;
    if (n === 'NotFoundError' || n === 'DevicesNotFoundError') return MSG.nomic;
    if (n === 'NotReadableError' || n === 'TrackStartError' || n === 'AbortError') return MSG.busy;
    return MSG.micfail;
  }

  function start() {
    if (!isSettled()) return;
    if (!window.isSecureContext) { render('error', MSG.insecure); return; }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      render('error', MSG.unsupported); return;
    }
    var id = ++runId;
    chunks = [];
    t = {};
    render('starting', 'Starting microphone…');
    getMic().then(function (s) {
      if (id !== runId) { releaseStream(s); return; }   // cancelled meanwhile
      stream = s;
      var mime = pickMime();
      var opts = { audioBitsPerSecond: 32000 };
      if (mime) opts.mimeType = mime;
      try {
        recorder = new MediaRecorder(s, opts);
      } catch (e) {
        try { recorder = new MediaRecorder(s); } catch (e2) {
          cleanupMedia(); render('error', MSG.unsupported); return;
        }
      }
      recorder.ondataavailable = function (ev) {
        if (id === runId && ev.data && ev.data.size) chunks.push(ev.data);
      };
      recorder.onstop = function () { if (id === runId) onRecorderStopped(id); };
      recorder.onerror = function () {
        if (id !== runId) return;
        cleanupMedia(); render('error', MSG.micfail);
      };
      recorder.start();
      t.recStart = performance.now();
      render('listening', 'Listening… tap the mic again to send');
      tick();
      tickTimer = setInterval(tick, 250);
      autoStopTimer = setTimeout(function () { if (id === runId && state === 'listening') stopAndSubmit(); }, MAX_RECORD_MS);
    }).catch(function (err) {
      if (id !== runId) return;
      cleanupMedia();
      render('error', micErrorMessage(err));
    });
  }

  function tick() {
    if (state !== 'listening' || !t.recStart) return;
    var s = Math.floor((performance.now() - t.recStart) / 1000);
    timerEl.textContent = '0:' + (s < 10 ? '0' : '') + s;
  }

  function stopAndSubmit() {
    if (state !== 'listening' || !recorder) return;
    t.recStop = performance.now();
    clearTimers();
    render('processing', 'Processing…');
    try { recorder.stop(); } catch (e) { onRecorderStopped(runId); }
  }

  function onRecorderStopped(id) {
    var type = (recorder && recorder.mimeType) || (chunks[0] && chunks[0].type) || 'audio/webm';
    var blob = new Blob(chunks, { type: type });
    chunks = [];
    cleanupMedia();   // release the microphone as soon as the audio is in hand
    t.blobReady = performance.now();
    var recMs = t.recStop - t.recStart;
    if (recMs < MIN_RECORD_MS || blob.size < MIN_BYTES) {
      render('error', MSG.empty);
      return;
    }
    upload(id, blob, recMs);
  }

  // ── Upload ─────────────────────────────────────────────────────────────
  function upload(id, blob, recMs) {
    if (navigator.onLine === false) { render('error', MSG.offline); return; }
    controller = new AbortController();
    timedOut = false;
    var timer = setTimeout(function () { timedOut = true; controller.abort(); }, REQUEST_TIMEOUT_MS);
    var doFetch = window.sfetch || function (u, o) { o.credentials = 'include'; return fetch(u, o); };
    t.reqStart = performance.now();
    doFetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': blob.type },
      body: blob,
      signal: controller.signal
    }).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (data) {
        return { status: r.status, ok: r.ok, data: data };
      });
    }).then(function (res) {
      clearTimeout(timer);
      if (id !== runId) return;
      controller = null;
      var data = res.data || {};
      if (res.ok && data.success && data.transcript) {
        t.shown = performance.now();
        showResult(data.transcript, data.command, data.confirmation);
        record(blob, recMs, data.timings || {}, 'ok');
        return;
      }
      record(blob, recMs, (data && data.timings) || {}, 'http_' + res.status);
      render('error', httpErrorMessage(res.status, data));
    }).catch(function (err) {
      clearTimeout(timer);
      if (id !== runId) return;      // user cancelled: screen already reset
      controller = null;
      if (timedOut) { render('error', MSG.timeout); return; }
      if (err && /Authentication|Subscription/.test(err.message || '')) return; // sfetch is redirecting
      render('error', navigator.onLine === false ? MSG.offline : MSG.network);
    });
  }

  function httpErrorMessage(status, data) {
    var code = data && data.error && data.error.code;
    if (status === 403) return MSG.forbidden;
    if (code === 'empty_audio') return MSG.empty;
    if (code === 'no_speech' || code === 'unreadable_audio') return MSG.nospeech;
    if (status === 413) return 'Recording is too long. Please keep it short.';
    if (status === 415) return MSG.unsupported;
    if (status === 504 || code === 'timeout') return MSG.timeout;
    return MSG.server;
  }

  var ACTION_LABEL = { MARK_READY: 'Ready', START_PREPARING: 'Start preparing' };
  var PORTION_LABEL = { HALF: 'Half', FULL: 'Full' };
  var STATUS_LABEL = { VALID: 'Valid', AMBIGUOUS: 'Needs check', INVALID: 'Not understood', UNSUPPORTED: 'Not supported' };

  // ── Phase 3: confirmation and execution ─────────────────────────────────
  function showConfirm(text, cmd, conf) {
    pending = { token: conf.token, executionId: conf.executionId, dishName: cmd.dishName,
                quantity: cmd.quantity, portion: cmd.portion, action: cmd.action,
                fromStatus: conf.fromStatus, toStatus: conf.toStatus };
    render('confirm', 'Heard:', '“' + text + '”');
    drawCommand();
  }

  function drawCommand(note, noteCls) {
    var c = pending;
    cmdEl.textContent = '';
    cmdEl.appendChild(el('div', 'voice-confirm-dish', c.dishName));
    var dl = el('dl', 'voice-cmd-rows');
    var rows = [['Quantity', c.quantity]];
    if (c.portion) rows.push(['Portion', PORTION_LABEL[c.portion] || c.portion]);
    rows.forEach(function (r) {
      dl.appendChild(el('dt', null, r[0]));
      dl.appendChild(el('dd', null, String(r[1])));
    });
    cmdEl.appendChild(dl);
    cmdEl.appendChild(el('div', 'voice-transition', c.fromStatus + ' → ' + c.toStatus));
    if (note) cmdEl.appendChild(el('div', 'voice-cmd-msg ' + (noteCls || ''), note));
    cmdEl.hidden = false;
  }

  function showOutcome(kind, message) {
    // kind: 'done' (success), 'error' (rejected: nothing changed), 'uncertain'
    var c = pending;
    var keep = kind === 'uncertain';
    render(kind, kind === 'done' ? '✓ Done' : (kind === 'uncertain' ? 'Connection problem' : 'Not updated'), '');
    if (keep) pending = c;
    cmdEl.textContent = '';
    cmdEl.appendChild(el('div', 'voice-outcome is-' + kind, message));
    cmdEl.hidden = false;
  }

  function executeCommand(checkOnly) {
    if (!pending) return;
    var c = pending;
    var id = ++execRun;
    var ctrl = new AbortController();
    var timedOutExec = false;
    var timer = setTimeout(function () { timedOutExec = true; ctrl.abort(); }, EXECUTE_TIMEOUT_MS);
    var doFetch = window.sfetch || function (u, o) { o.credentials = 'include'; return fetch(u, o); };
    var t0 = performance.now();
    render('executing', checkOnly ? 'Checking…' : 'Updating KOT…', '');
    pending = c;
    drawCommand();
    doFetch(EXECUTE_ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: c.token, checkOnly: !!checkOnly }),
      signal: ctrl.signal
    }).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (data) {
        return { status: r.status, ok: r.ok, data: data };
      });
    }).then(function (res) {
      clearTimeout(timer);
      if (id !== execRun) return;
      var data = res.data || {};
      var ms = Math.round(performance.now() - t0);
      if (res.ok && data.success && data.result) {
        var r = data.result;
        recordExec(c, r, ms, checkOnly);
        if (r.executed) {
          showOutcome('done', r.message);
          // Refresh this screen now; other screens get the realtime ping.
          try { document.dispatchEvent(new CustomEvent('dineos:kot-changed', { detail: r })); } catch (e) {}
          return;
        }
        // Check found nothing applied: safe to confirm the SAME command again.
        if (r.expired) { pending = null; showOutcome('error', 'Command expired. Please say it again.'); return; }
        render('confirm', 'Not applied yet', '');
        pending = c;
        drawCommand(r.message || 'This command was not applied.', 'is-warn');
        return;
      }
      if (data && data.error && data.error.message) {
        // A definite answer from the server: the transaction was rolled back.
        recordExec(c, { executed: false, error: data.error.code }, ms, checkOnly);
        pending = null;
        showOutcome('error', data.error.message);
        return;
      }
      showOutcome('uncertain', MSG.uncertain);
    }).catch(function (err) {
      clearTimeout(timer);
      if (id !== execRun) return;
      if (err && /Authentication|Subscription/.test(err.message || '')) return; // sfetch is redirecting
      // No answer: the update may or may not have been saved. Never re-send
      // automatically; the cook checks with the same execution id.
      showOutcome('uncertain', timedOutExec ? MSG.uncertainTimeout : MSG.uncertain);
    });
  }

  function recordExec(c, r, ms, checkOnly) {
    var tm = r.timings || {};
    var m = { at: new Date().toISOString(), kind: checkOnly ? 'check' : 'execute',
              executionId: c.executionId, executed: !!r.executed, duplicate: !!r.duplicate,
              error: r.error || null, confirm_to_response_ms: ms,
              server_ms: tm.server_ms != null ? tm.server_ms : null,
              transaction_ms: tm.transaction_ms != null ? tm.transaction_ms : null };
    metrics.push(m);
    if (metrics.length > 50) metrics.shift();
    if (window.console && console.info) console.info('[voice]', m);
    if (DEBUG && r.executed) {
      debugEl.hidden = false;
      debugEl.textContent = 'confirm→response ' + ms + 'ms · server ' + m.server_ms + 'ms · tx ' + m.transaction_ms + 'ms';
    }
  }

  function showResult(text, cmd, conf) {
    if (cmd && cmd.status === 'VALID' && conf && conf.canConfirm && conf.token) {
      showConfirm(text, cmd, conf);
      return;
    }
    render('result', 'Heard:', '“' + text + '”');
    if (!cmd || !cmd.status) return;          // server without Phase 2: text only
    cmdEl.textContent = '';
    var st = cmd.status;
    if (st === 'VALID' && conf && conf.message) {
      // Understood, but the kitchen queue can't take it (e.g. only 1 preparing).
      cmdEl.appendChild(el('div', 'voice-confirm-dish', cmd.dishName));
      cmdEl.appendChild(el('div', 'voice-cmd-msg', conf.message));
      cmdEl.hidden = false;
      return;
    }
    if (st === 'VALID') {
      cmdEl.appendChild(el('div', 'voice-cmd-label', 'Understood:'));
      var rows = [['Dish', cmd.dishName], ['Quantity', cmd.quantity]];
      if (cmd.portion) rows.push(['Portion', PORTION_LABEL[cmd.portion] || cmd.portion]);
      rows.push(['Action', ACTION_LABEL[cmd.action] || cmd.action]);
      var dl = el('dl', 'voice-cmd-rows');
      rows.forEach(function (r) {
        dl.appendChild(el('dt', null, r[0]));
        dl.appendChild(el('dd', null, String(r[1])));
      });
      cmdEl.appendChild(dl);
    } else {
      cmdEl.appendChild(el('div', 'voice-cmd-msg', cmd.message || 'Could not understand the command. Please try again.'));
      if (cmd.candidates && cmd.candidates.length) {
        cmdEl.appendChild(el('div', 'voice-cmd-hint', 'Did you mean: ' + cmd.candidates.join(', ') + '?'));
      }
    }
    var status = el('div', 'voice-cmd-status is-' + st.toLowerCase(), 'Status: ' + (STATUS_LABEL[st] || st));
    cmdEl.appendChild(status);
    cmdEl.hidden = false;
  }

  // ── Metrics ────────────────────────────────────────────────────────────
  function record(blob, recMs, timings, outcome) {
    var reqMs = performance.now() - t.reqStart;
    var serverMs = timings.server_ms;
    var m = {
      at: new Date().toISOString(),
      outcome: outcome,
      mime: blob.type,
      bytes: blob.size,
      recording_ms: Math.round(recMs),
      finalize_ms: Math.round(t.blobReady - t.recStop),
      request_ms: Math.round(reqMs),
      upload_and_network_ms: serverMs != null ? Math.round(reqMs - serverMs) : null,
      server_ms: serverMs != null ? serverMs : null,
      transcribe_ms: timings.transcribe_ms != null ? timings.transcribe_ms : null,
      interpret_ms: timings.interpret_ms != null ? timings.interpret_ms : null,
      stop_to_text_ms: t.shown ? Math.round(t.shown - t.recStop) : null
    };
    metrics.push(m);
    if (metrics.length > 50) metrics.shift();
    if (window.console && console.info) console.info('[voice]', m);
    if (DEBUG && outcome === 'ok') {
      debugEl.hidden = false;
      debugEl.textContent = 'rec ' + m.recording_ms + 'ms · ' + Math.round(m.bytes / 1024) + 'KB · net ' +
        m.upload_and_network_ms + 'ms · stt ' + m.transcribe_ms + 'ms · total ' + m.stop_to_text_ms + 'ms';
    }
  }

  // ── Cancel / cleanup ───────────────────────────────────────────────────
  function cancel() {
    runId++;                      // invalidates every pending callback
    clearTimers();
    if (controller) { try { controller.abort(); } catch (e) {} controller = null; }
    if (recorder && recorder.state !== 'inactive') { try { recorder.stop(); } catch (e) {} }
    chunks = [];
    cleanupMedia();
    render('idle');
  }

  function close() { if (isSettled()) render('idle'); }

  function clearTimers() {
    if (autoStopTimer) { clearTimeout(autoStopTimer); autoStopTimer = null; }
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
  }

  function releaseStream(s) {
    if (!s) return;
    s.getTracks().forEach(function (tr) { try { tr.stop(); } catch (e) {} });
  }

  function cleanupMedia() {
    releaseStream(stream);
    stream = null;
    recorder = null;
  }

  // Never keep the mic open in a hidden tab or after leaving the page.
  document.addEventListener('visibilitychange', function () {
    if (document.hidden && (state === 'starting' || state === 'listening')) cancel();
  });
  window.addEventListener('pagehide', function () { if (!isSettled()) cancel(); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && panel && !panel.hidden && state !== 'executing') {
      if (isSettled()) close(); else cancel();
    }
  });

  function init() {
    buildUi();
    render('idle');
    window.DineVoice = { metrics: metrics, state: function () { return state; } };
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
}());
