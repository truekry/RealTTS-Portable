#!/usr/bin/env node
"use strict";
/*
 * CDP driver for tests/browser_smoke.py (Node 22+, built-in WebSocket/fetch, no packages).
 * Launches headless Chrome with --mute-audio and a temporary profile, opens the local RealTTS
 * page, and records audio scheduling + sentence highlight observations from the page.
 *
 * UI selectors for reading pauses and prepare/replay live in SELECTORS / FINDERS /
 * PAUSE_IDS below and can be aligned with the UI implementation.
 */

const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const SELECTORS = {
  textInput: "#textInput",
  speakBtn: "#speakBtn",
  pauseBtn: "#pauseBtn",
  stopBtn: "#stopBtn",
  tabRead: "#tabBtnRead",
  tabModels: "#tabBtnModels",
  tabFiles: "#tabBtnFiles",
  tabSettings: "#tabBtnSettings",
  prepareChapter: [
    "#prepareBtn",
    "#prepareChapterBtn", "#chapterPrepareBtn", "#prepareChapter", "#chapterBtn",
    "#renderChapterBtn", "#prefetchBtn", "#chapterPrepare", "#speakPrepareBtn",
    "button[data-action=\"chapter-prepare\"]", "button[data-action=\"prepare\"]",
    "button[data-i18n=\"chapter.prepare\"]", "button[data-i18n=\"prepare.button\"]",
  ],
};

const FINDERS = {
  prepareChapter: {
    selectors: SELECTORS.prepareChapter,
    text: "prepare(\\s+(text|chapter|reading))?|render(\\s+(text|chapter|reading))?|vorbereiten|text\\s+vorber|chapter\\s+prepar|kapitel\\s+vorber|rendern",
    flags: "i",
    tag: "button",
    exclude: "download|repair|delete|verify|activate|shutdown|quit|beenden",
  },
};

const PAUSE_IDS = {
  sentence: ["pauseSentenceMs", "pauseSentence", "sentencePauseMs", "sentencePause",
    "pausesSentence", "pausesSentenceMs", "readingPauseSentence", "pause-sentence", "pauseSentenceInput"],
  line: ["pauseLineMs", "pauseLine", "linePauseMs", "linePause",
    "pausesLine", "pausesLineMs", "readingPauseLine", "pause-line", "pauseLineInput"],
  paragraph: ["pauseParagraphMs", "pauseParagraph", "paragraphPauseMs", "paragraphPause",
    "pausesParagraph", "pausesParagraphMs", "readingPauseParagraph", "pause-paragraph", "pauseParagraphInput"],
};

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (!arg.startsWith("--")) continue;
    const key = arg.slice(2);
    const value = argv[i + 1] !== undefined && !argv[i + 1].startsWith("--") ? argv[++i] : "true";
    out[key] = value;
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
const BASE = String(args.url || "").replace(/\/+$/, "");
const TOKEN = String(args.token || "");
const MODEL_NAME = String(args["model-name"] || "Browser Smoke Fake");
const PARTIAL_MODEL_ID = "smoke-partial-piper";
const PARTIAL_MODEL_NAME = "Browser Smoke Partial";
const EVENTS_PATH = String(args.events || "");
const OUT_PATH = String(args.out || "");
const CHROME_PATH = String(args.chrome || "");
const PROFILE_DIR = String(args["profile-dir"] || "");
const TIMEOUT_MS = Number(args["timeout-ms"] || 180000);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const checks = [];
let fatal = "";

function addCheck(id, title, status, detail) {
  const entry = { id, title, status, detail: detail ? String(detail) : "" };
  checks.push(entry);
  console.log(`[browser-smoke] ${status} ${id}: ${title}${entry.detail ? " — " + entry.detail : ""}`);
}
function pass(id, title, detail) { addCheck(id, title, "PASS", detail); }
function fail(id, title, detail) { addCheck(id, title, "FAIL", detail); }

function expect(condition, message) {
  if (!condition) throw new Error(message);
}
function expectEqual(actual, expected, message) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${message}: got ${a}, expected ${e}`);
}

function readEvents() {
  if (!EVENTS_PATH) return [];
  let raw = "";
  try { raw = fs.readFileSync(EVENTS_PATH, "utf8"); } catch (err) { if (err.code === "ENOENT") return []; throw err; }
  const out = [];
  for (const line of raw.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try { out.push(JSON.parse(line)); } catch (_) { /* partial line while Python appends */ }
  }
  return out;
}
function engineMark() { return readEvents().length; }
function eventsSince(mark) { return readEvents().slice(mark); }
function synthTextsSince(mark) {
  return eventsSince(mark).filter((e) => e.type === "synthesize").map((e) => e.text);
}

async function apiState() {
  const res = await fetch(BASE + "/api/state", { headers: { "X-App-Token": TOKEN } });
  if (!res.ok) throw new Error(`GET /api/state HTTP ${res.status}`);
  return res.json();
}
async function apiPost(pathname, body) {
  const res = await fetch(BASE + pathname, {
    method: "POST",
    headers: { "X-App-Token": TOKEN, "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  let payload = null;
  try { payload = await res.json(); } catch (_) { payload = null; }
  return { status: res.status, payload };
}
async function apiFiles() {
  const res = await fetch(BASE + "/api/files", { headers: { "X-App-Token": TOKEN } });
  if (!res.ok) throw new Error(`GET /api/files HTTP ${res.status}`);
  const payload = await res.json();
  return Array.isArray(payload && payload.files) ? payload.files : [];
}
async function fetchFileAudioBytes(id) {
  const res = await fetch(`${BASE}/api/files/audio?id=${encodeURIComponent(String(id))}`, {
    headers: { "X-App-Token": TOKEN },
  });
  if (!res.ok) throw new Error(`GET /api/files/audio HTTP ${res.status}`);
  return Buffer.from(await res.arrayBuffer());
}
function parseWavPcm(buf) {
  let offset = 12;
  let fmt = null;
  let data = null;
  while (offset + 8 <= buf.length) {
    const id = buf.toString("ascii", offset, offset + 4);
    const size = buf.readUInt32LE(offset + 4);
    const body = offset + 8;
    if (id === "fmt ") {
      fmt = {
        channels: buf.readUInt16LE(body + 2),
        rate: buf.readUInt32LE(body + 4),
        bits: buf.readUInt16LE(body + 14),
      };
    }
    if (id === "data") { data = buf.subarray(body, body + size); break; }
    offset = body + size + (size % 2);
  }
  if (!fmt || !data) throw new Error("WAV header/data chunk missing");
  return { fmt, pcm: data };
}
function zeroRunStats(pcm) {
  const frames = Math.floor(pcm.length / 2);
  const runs = [];
  let current = 0;
  for (let i = 0; i < frames; i += 1) {
    if (pcm.readInt16LE(i * 2) === 0) {
      current += 1;
    } else if (current > 0) {
      runs.push(current);
      current = 0;
    }
  }
  if (current > 0) runs.push(current);
  return { frames, runs, maxRun: runs.length ? Math.max(...runs) : 0 };
}

function instrumentationSource(token = "") {
  return `(() => {
  const SMOKE_TOKEN = ${JSON.stringify(String(token || ""))};
  const redactUrl = (raw) => String(raw || "").replace(/([?&]token=)[^&#]*/gi, "$1REDACTED");
  const mediaInfo = (raw) => {
    const out = { src: redactUrl(raw), path: "", id: "", download: "", hasToken: false, tokenMatch: false };
    try {
      const parsed = new URL(String(raw || ""), location.href);
      out.path = parsed.pathname;
      out.id = parsed.searchParams.get("id") || "";
      out.download = parsed.searchParams.get("download") || "";
      out.hasToken = parsed.searchParams.has("token");
      out.tokenMatch = !!SMOKE_TOKEN && parsed.searchParams.get("token") === SMOKE_TOKEN;
    } catch (_) {}
    return out;
  };
  const rec = {
    errors: [], samples: [], buffers: [], contexts: [], transitions: [], apiLog: [],
    target: null, pauseInputs: {}, startedAt: performance.now(), maxSamples: 8000
  };
  window.__smoke = rec;
  try {
    new MutationObserver(() => {
      rec.transitions.push({ t: Math.round(performance.now()), audio: document.documentElement.dataset.audio || '' });
      if (rec.transitions.length > 1000) rec.transitions.splice(0, 500);
    }).observe(document, { attributes: true, attributeFilter: ['data-audio'], subtree: true });
  } catch (e) { rec.errors.push('audio observer: ' + e); }
  window.addEventListener('error', (e) => {
    try { rec.errors.push('error: ' + (e.message || (e.error && e.error.message) || String(e.error || e))); } catch (_) {}
  });
  window.addEventListener('unhandledrejection', (e) => {
    try { const r = e.reason; rec.errors.push('unhandledrejection: ' + ((r && r.message) || String(r))); } catch (_) {}
  });
  try {
    const Orig = window.AudioContext || window.webkitAudioContext;
    if (typeof Orig === 'function') {
      const Wrapped = function (...a) {
        const ctx = new Orig(...a);
        rec.contexts.push(ctx);
        return ctx;
      };
      Wrapped.prototype = Orig.prototype;
      if (window.AudioContext) window.AudioContext = Wrapped;
      if (window.webkitAudioContext) window.webkitAudioContext = Wrapped;
    }
  } catch (e) { rec.errors.push('wrap AudioContext: ' + e); }
  try {
    if (typeof AudioBufferSourceNode !== 'undefined') {
      const origStart = AudioBufferSourceNode.prototype.start;
      AudioBufferSourceNode.prototype.start = function (when) {
        try {
          const buf = this.buffer;
          const data = buf ? buf.getChannelData(0) : null;
          let totalZero = 0, firstNonZero = -1, lastNonZero = -1, runStart = -1;
          const runs = [];
          if (data) {
            for (let i = 0; i < data.length; i += 1) {
              if (data[i] === 0) {
                totalZero += 1;
                if (runStart < 0) runStart = i;
              } else {
                if (firstNonZero < 0) firstNonZero = i;
                lastNonZero = i;
                if (runStart >= 0) { runs.push([runStart, i - runStart]); runStart = -1; }
              }
            }
            if (runStart >= 0) runs.push([runStart, data.length - runStart]);
          }
          rec.buffers.push({
            t: performance.now(),
            sampleRate: buf ? buf.sampleRate : 0,
            length: buf ? buf.length : 0,
            dataLen: data ? data.length : 0,
            duration: buf ? buf.duration : 0,
            when: Number(when) || 0,
            ctxTime: this.context ? this.context.currentTime : null,
            totalZero: totalZero, firstNonZero: firstNonZero, lastNonZero: lastNonZero,
            zeroRuns: runs.slice(0, 24), allZero: !!data && data.length > 0 && firstNonZero < 0
          });
        } catch (e) { rec.errors.push('start hook: ' + e); }
        return origStart.apply(this, arguments);
      };
    }
  } catch (e) { rec.errors.push('wrap AudioBufferSourceNode: ' + e); }
  try {
    const media = rec.media = { plays: [], events: [], blobUrls: [], revokedUrls: [] };
    if (typeof URL !== 'undefined') {
      const origCreate = URL.createObjectURL;
      const origRevoke = URL.revokeObjectURL;
      if (typeof origCreate === 'function') {
        URL.createObjectURL = function (obj) {
          const url = origCreate.call(this, obj);
          try {
            media.blobUrls.push({ url, t: performance.now(), size: obj && obj.size, type: obj && obj.type || '' });
          } catch (_) {}
          return url;
        };
      }
      if (typeof origRevoke === 'function') {
        URL.revokeObjectURL = function (url) {
          try { media.revokedUrls.push({ url, t: performance.now() }); } catch (_) {}
          return origRevoke.call(this, url);
        };
      }
    }
    const patchPlay = (proto) => {
      if (!proto || typeof proto.play !== 'function' || proto.play.__smokeMediaWrapped) return;
      const origPlay = proto.play;
      const wrapped = function () {
        try {
          const rawSrc = this.currentSrc || this.src || '';
          const src = redactUrl(rawSrc);
          if (!this.__smokeMediaHooked) {
            this.__smokeMediaHooked = true;
            const label = () => redactUrl(this.currentSrc || this.src || '');
            let lastDuration = null;
            let lastCurrentTime = 0;
            const updateTiming = () => {
              const d = Number(this.duration);
              if (Number.isFinite(d)) lastDuration = d;
              const ct = Number(this.currentTime);
              if (Number.isFinite(ct) && ct > 0) lastCurrentTime = ct;
            };
            const timing = () => {
              const d = Number(this.duration);
              const ct = Number(this.currentTime);
              return {
                currentTime: Number.isFinite(ct) && ct > 0 ? ct : lastCurrentTime,
                duration: Number.isFinite(d) ? d : lastDuration,
              };
            };
            this.addEventListener('durationchange', updateTiming);
            this.addEventListener('loadedmetadata', updateTiming);
            this.addEventListener('timeupdate', updateTiming);
            this.addEventListener('playing', () => { updateTiming(); media.events.push({ type: 'playing', src: label(), t: performance.now(), ...timing() }); });
            this.addEventListener('ended', () => { media.events.push({ type: 'ended', src: label(), t: performance.now(), ...timing() }); });
            this.addEventListener('pause', () => { media.events.push({ type: 'pause', src: label(), t: performance.now(), ...timing() }); });
            this.addEventListener('error', () => {
              const err = this.error;
              media.events.push({ type: 'error', src: label(), t: performance.now(), code: err ? err.code : 0, message: err ? (err.message || '') : '' });
            });
          }
          media.plays.push({ ...mediaInfo(rawSrc), t: performance.now(), isBlob: /^blob:/.test(rawSrc), tag: this.tagName || '', playbackRate: Number(this.playbackRate) });
        } catch (e) { rec.errors.push('media play hook: ' + e); }
        const out = origPlay.apply(this, arguments);
        if (out && typeof out.catch === 'function') {
          return out.catch((err) => {
            try {
              media.events.push({
                type: 'play-rejected', src: redactUrl(this.currentSrc || this.src || ''), t: performance.now(),
                name: err && err.name || '', message: err && err.message || String(err),
              });
            } catch (_) {}
            throw err;
          });
        }
        return out;
      };
      wrapped.__smokeMediaWrapped = true;
      try { proto.play = wrapped; } catch (_) {}
    };
    if (typeof HTMLMediaElement !== 'undefined') patchPlay(HTMLMediaElement.prototype);
    if (typeof HTMLAudioElement !== 'undefined') patchPlay(HTMLAudioElement.prototype);
  } catch (e) { rec.errors.push('wrap media: ' + e); }
  try {
    const origFetch = window.fetch.bind(window);
    const gate = rec.fetchGate = {
      arm: false, utterance: null, calls: {}, holdFromCall: 2, heldReady: false, heldUrl: '',
      response: null, resolveHeld: null, done: false, resolved: false
    };
    const respGate = rec.respGate = {
      armed: false, path: '', method: 'POST', held: false, response: null,
      resolveHeld: null, resolved: false, status: 0
    };
    const INTERESTING_POST = ['/api/speak', '/api/prepare', '/api/stop',
      '/api/pronunciation/add', '/api/pronunciation/delete', '/api/pronunciation/import', '/api/pronunciation/export',
      '/api/models/delete', '/api/models/activate', '/api/models/verify'];
    function headerValue(headers, name) {
      if (!headers) return '';
      try {
        if (typeof headers.get === 'function') return String(headers.get(name) || '');
        for (const key of Object.keys(headers)) {
          if (key.toLowerCase() === name.toLowerCase()) return String(headers[key] || '');
        }
      } catch (_) {}
      return '';
    }
    function parseBody(body) {
      try { return typeof body === 'string' ? JSON.parse(body) : null; } catch (_) { return null; }
    }
    rec.armResponseHold = (path, method) => {
      respGate.armed = true;
      respGate.path = String(path || '');
      respGate.method = String(method || 'POST').toUpperCase();
      respGate.held = false; respGate.response = null; respGate.resolveHeld = null;
      respGate.resolved = false; respGate.status = 0;
      return true;
    };
    rec.responseGateState = () => ({
      armed: !!respGate.armed, held: !!respGate.held, resolved: !!respGate.resolved,
      status: respGate.status || 0, path: respGate.path || '', method: respGate.method || '',
    });
    rec.releaseResponseHold = () => {
      if (typeof respGate.resolveHeld === 'function') { respGate.resolveHeld(); return true; }
      return false;
    };
    rec.apiSince = (mark = 0) => rec.apiLog.slice(mark);
    window.__smokeFetch = gate;
    window.fetch = function (input, init) {
      let url = '';
      try { url = typeof input === 'string' ? input : (input && input.url) || ''; } catch (_) {}
      let pathname = '';
      let search = '';
      try { const parsed = new URL(url, location.href); pathname = parsed.pathname; search = parsed.search; } catch (_) {}
      const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
      const interesting = (method === 'POST' && INTERESTING_POST.includes(pathname))
        || (method === 'GET' && (pathname === '/api/chapters' || pathname === '/api/files' || pathname === '/api/files/audio'
          || pathname === '/api/pronunciation'));
      let logEntry = null;
      if (interesting) {
        logEntry = {
          t: Math.round(performance.now()), method, path: pathname, search: redactUrl(search),
          body: parseBody(init && init.body),
          session: headerValue(init && init.headers, 'X-Chapter-Session'),
          token: !!headerValue(init && init.headers, 'X-App-Token'),
        };
        rec.apiLog.push(logEntry);
        if (rec.apiLog.length > 800) rec.apiLog.splice(0, 200);
        if (method === 'POST' && pathname === '/api/stop') {
          try {
            sessionStorage.setItem('realtts-smoke-last-stop',
              JSON.stringify({ body: logEntry.body, session: logEntry.session, t: logEntry.t }));
          } catch (_) {}
        }
      }
      if (respGate.armed && method === respGate.method && pathname === respGate.path) {
        respGate.armed = false;
        respGate.held = false; respGate.response = null; respGate.resolveHeld = null;
        respGate.resolved = false; respGate.status = 0;
        return origFetch(input, init).then((response) => {
          respGate.held = true;
          respGate.response = response;
          respGate.status = response.status;
          if (logEntry) logEntry.status = response.status;
          return new Promise((resolve) => {
            respGate.resolveHeld = () => {
              respGate.resolved = true;
              resolve(response);
            };
          });
        });
      }
      if (gate.arm && !gate.done && url.indexOf('/api/audio/next') >= 0) {
        let utt = '';
        try { utt = new URL(url, location.href).searchParams.get('utterance') || ''; } catch (_) {}
        if (!gate.utterance && utt) gate.utterance = utt;
        if (utt && utt === gate.utterance) {
          gate.calls[utt] = (gate.calls[utt] || 0) + 1;
          if (!gate.heldReady && gate.calls[utt] >= gate.holdFromCall) {
            gate.heldReady = true;
            gate.heldUrl = url;
            const opts = Object.assign({}, init || {});
            delete opts.signal; // the old request stays alive even when Stop aborts the player
            return origFetch(input, opts).then((response) => new Promise((resolve) => {
              gate.response = response;
              gate.resolveHeld = () => { gate.done = true; gate.resolved = true; resolve(response); };
            }));
          }
        }
      }
      const pending = origFetch(input, init);
      if (logEntry) {
        pending.then((response) => { logEntry.status = response.status; }, () => { logEntry.error = true; });
      }
      return pending;
    };
    rec.releaseHeld = () => {
      if (typeof gate.resolveHeld === 'function') { gate.resolveHeld(); return true; }
      return false;
    };
  } catch (e) { rec.errors.push('wrap fetch: ' + e); }
  function textOf(id) { const el = document.getElementById(id); return el ? (el.textContent || '') : ''; }
  function readHighlight() {
    const box = document.getElementById('textHighlight');
    if (!box) return null;
    const full = box.textContent || '';
    try {
      if (window.CSS && CSS.highlights && typeof Highlight !== 'undefined') {
        const candidates = [];
        const own = CSS.highlights.get('realtts-sentence');
        if (own && own.size) candidates.push(own);
        if (!candidates.length) {
          for (const key of CSS.highlights.keys()) {
            const h = CSS.highlights.get(key);
            if (h && h.size) candidates.push(h);
          }
        }
        for (const h of candidates) {
          for (const r of h) {
            if (r && typeof r.startOffset === 'number' && typeof r.endOffset === 'number') {
              return { start: r.startOffset, end: r.endOffset, text: full.slice(r.startOffset, r.endOffset), kind: 'css' };
            }
          }
        }
      }
    } catch (_) {}
    try {
      const mark = box.querySelector('mark');
      if (mark) {
        const prev = mark.previousSibling;
        const before = prev && prev.nodeType === 3 ? prev.data : '';
        const text = mark.textContent || '';
        if (text) return { start: before.length, end: before.length + text.length, text: text, kind: 'mark' };
      }
    } catch (_) {}
    return null;
  }
  rec.info = () => {
    const ctx = rec.contexts.length ? rec.contexts[rec.contexts.length - 1] : null;
    const stop = document.getElementById('stopBtn');
    const speak = document.getElementById('speakBtn');
    const pause = document.getElementById('pauseBtn');
    const deleteBtn = document.getElementById('deleteBtn');
    const toast = document.getElementById('toast');
    const banner = document.getElementById('errorBanner');
    const pauseLabel = pause ? (pause.getAttribute('aria-label') || pause.title || '') : '';
    const errText = document.getElementById('errorText');
    const prepBtn = document.getElementById('prepareBtn');
    const hl = readHighlight();
    return {
      audio: (document.documentElement && document.documentElement.dataset.audio) || '',
      pauseLabel: pauseLabel,
      pauseDisabled: pause ? !!pause.disabled : true,
      stopDisabled: stop ? !!stop.disabled : true,
      speakDisabled: speak ? !!speak.disabled : true,
      speakLabel: speak ? (speak.getAttribute('aria-label') || speak.title || '') : '',
      stopLabel: stop ? (stop.getAttribute('aria-label') || stop.title || '') : '',
      prepareText: prepBtn ? (prepBtn.textContent || '').trim() : '',
      prepareDisabled: prepBtn ? !!prepBtn.disabled : true,
      deleteHidden: deleteBtn ? !!deleteBtn.hidden : true,
      deleteDisabled: deleteBtn ? !!deleteBtn.disabled : true,
      deleteText: textOf('deleteBtn'),
      toastText: toast && !toast.hidden ? (toast.textContent || '') : '',
      stateText: textOf('stateText'),
      statusText: textOf('cliStatusText'),
      errorText: banner && !banner.hidden ? ((errText && errText.textContent) || 'error') : '',
      ctxState: ctx ? ctx.state : '',
      ctxTime: ctx ? Number(ctx.currentTime.toFixed(4)) : null,
      hl: hl, bufferCount: rec.buffers.length, sampleCount: rec.samples.length
    };
  };
  function normText(s) { return String(s || '').replace(/\\s+/g, ' ').trim(); }
  rec.find = (cfg) => {
    const info = (el) => {
      const r = el.getBoundingClientRect();
      const style = window.getComputedStyle ? getComputedStyle(el) : null;
      const visible = !!(r.width > 0 && r.height > 0) && (!style || (style.visibility !== 'hidden' && style.display !== 'none'));
      return { found: true, id: el.id || '', tag: el.tagName || '', text: normText(el.textContent).slice(0, 120),
        label: normText((el.getAttribute && el.getAttribute('aria-label')) || el.title || '').slice(0, 120),
        disabled: !!el.disabled, ariaDisabled: (el.getAttribute && el.getAttribute('aria-disabled')) || '',
        visible: visible, x: r.left + r.width / 2, y: r.top + r.height / 2, width: r.width, height: r.height };
    };
    for (const sel of (cfg.selectors || [])) {
      let els;
      try { els = document.querySelectorAll(sel); } catch (_) { continue; }
      for (const el of els) {
        if (el) { rec.target = el; return info(el); }
      }
    }
    if (cfg.text) {
      const re = new RegExp(cfg.text, cfg.flags || 'i');
      const ex = cfg.exclude ? new RegExp(cfg.exclude, cfg.excludeFlags || 'i') : null;
      for (const el of document.querySelectorAll(cfg.tag || 'button')) {
        const label = normText(el.textContent) + ' ' + normText(el.getAttribute('aria-label')) + ' ' + normText(el.title);
        if (re.test(label) && !(ex && ex.test(label))) { rec.target = el; return info(el); }
      }
    }
    return { found: false };
  };
  rec.targetRect = () => {
    const el = rec.target;
    if (!el) return null;
    try { el.scrollIntoView({ block: 'center', inline: 'center' }); } catch (_) {}
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2, width: r.width, height: r.height,
      disabled: !!el.disabled, ariaDisabled: (el.getAttribute && el.getAttribute('aria-disabled')) || '',
      text: normText(el.textContent).slice(0, 120), id: el.id || '' };
  };
  function sample() {
    try {
      const info = rec.info();
      if (rec.samples.length >= rec.maxSamples) rec.samples.splice(0, 1500);
      rec.samples.push({
        t: performance.now(), audio: info.audio,
        hl: info.hl ? [info.hl.start, info.hl.end, info.hl.text] : null,
        pauseLabel: info.pauseLabel, pauseDisabled: info.pauseDisabled,
        stopDisabled: info.stopDisabled, speakDisabled: info.speakDisabled,
        stateText: info.stateText, statusText: info.statusText, errorText: info.errorText,
        ctxState: info.ctxState, ctxTime: info.ctxTime
      });
    } catch (e) { if (rec.errors.length < 100) rec.errors.push('sample: ' + e); }
  }
  try { setInterval(sample, 25); } catch (e) { rec.errors.push('setInterval: ' + e); }
})();`;
}

class Cdp {
  constructor(ws) {
    this.ws = ws;
    this.nextId = 0;
    this.pending = new Map();
    this.sessionId = null;
    this.pageErrors = [];
    this.consoleErrors = [];
    this.logErrors = [];
    ws.addEventListener("message", (ev) => this.onMessage(ev));
    ws.addEventListener("close", () => {
      for (const p of this.pending.values()) { clearTimeout(p.timer); p.reject(new Error("CDP socket closed")); }
      this.pending.clear();
    });
  }
  onMessage(ev) {
    let msg;
    try { msg = JSON.parse(String(ev.data)); } catch (_) { return; }
    if (msg.id != null) {
      const p = this.pending.get(msg.id);
      if (!p) return;
      this.pending.delete(msg.id);
      clearTimeout(p.timer);
      if (msg.error) p.reject(new Error(`${p.method}: ${msg.error.message || JSON.stringify(msg.error)}`));
      else p.resolve(msg.result);
      return;
    }
    if (msg.method === "Runtime.exceptionThrown") {
      const d = msg.params && msg.params.exceptionDetails;
      const desc = d && ((d.exception && d.exception.description) || d.text || JSON.stringify(d));
      this.pageErrors.push(String(desc || "exception"));
    } else if (msg.method === "Runtime.consoleAPICalled" && msg.params && msg.params.type === "error") {
      const text = (msg.params.args || []).map((a) => (a.value !== undefined ? String(a.value) : (a.description || ""))).join(" ");
      this.consoleErrors.push(text || "console.error");
    } else if (msg.method === "Log.entryAdded" && msg.params && msg.params.entry && msg.params.entry.level === "error") {
      this.logErrors.push(`${msg.params.entry.text || ""} ${msg.params.entry.url || ""}`.trim());
    }
  }
  send(method, params, sessionId) {
    const id = ++this.nextId;
    const payload = { id, method, params: params || {} };
    const sid = sessionId === undefined ? this.sessionId : sessionId;
    if (sid) payload.sessionId = sid;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`${method}: CDP timeout`));
      }, 20000);
      this.pending.set(id, { resolve, reject, timer, method });
      try { this.ws.send(JSON.stringify(payload)); }
      catch (err) { clearTimeout(timer); this.pending.delete(id); reject(err); }
    });
  }
}

async function connectWs(url) {
  return await new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    const timer = setTimeout(() => reject(new Error("CDP WebSocket open timeout")), 10000);
    ws.addEventListener("open", () => { clearTimeout(timer); resolve(ws); }, { once: true });
    ws.addEventListener("error", () => { clearTimeout(timer); reject(new Error("CDP WebSocket connect failed: " + url)); }, { once: true });
  });
}

async function launchChrome() {
  if (!CHROME_PATH || !fs.existsSync(CHROME_PATH)) throw new Error("Chrome executable missing: " + CHROME_PATH);
  if (!PROFILE_DIR) throw new Error("--profile-dir missing");
  const chromeArgs = [
    "--headless=new",
    "--remote-debugging-port=0",
    "--remote-allow-origins=*",
    "--user-data-dir=" + PROFILE_DIR,
    "--no-first-run", "--no-default-browser-check",
    "--disable-extensions", "--disable-component-update", "--disable-background-networking",
    "--disable-sync", "--disable-translate", "--disable-default-apps",
    "--disable-features=Translate,MediaRouter,OptimizationHints,InterestFeedContentSuggestions,AutofillServerCommunication",
    "--metrics-recording-only", "--mute-audio", "--autoplay-policy=no-user-gesture-required",
    "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding", "--window-size=1280,900", "--hide-scrollbars",
    "--no-sandbox", "--disable-gpu",
    "about:blank",
  ];
  const child = spawn(CHROME_PATH, chromeArgs, { stdio: ["ignore", "ignore", "pipe"], windowsHide: true });
  let stderrBuf = "";
  const wsUrl = await new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, value) => { if (settled) return; settled = true; clearTimeout(timer); fn(value); };
    const timer = setTimeout(() => finish(reject, new Error("Chrome DevTools endpoint timeout. stderr: " + stderrBuf.slice(-1500))), 15000);
    child.stderr.on("data", (chunk) => {
      stderrBuf = (stderrBuf + chunk.toString()).slice(-12000);
      const match = stderrBuf.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) finish(resolve, match[1]);
    });
    child.on("error", (err) => finish(reject, new Error("Chrome spawn failed: " + err.message)));
    child.on("exit", (code, signal) => finish(reject, new Error(`Chrome exited before DevTools was ready (code=${code}, signal=${signal}): ${stderrBuf.slice(-1000)}`)));
  });
  return { child, wsUrl };
}

function pidAlive(pid) {
  try { process.kill(pid, 0); return true; } catch (err) { return err && err.code === "EPERM"; }
}

function killChromeProfileFallback() {
  if (process.platform !== "win32" || !PROFILE_DIR) return null;
  try {
    const pattern = PROFILE_DIR.replace(/'/g, "''");
    const script = "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
      + "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('" + pattern + "') } | "
      + "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }";
    const res = spawnSync("powershell", ["-NoProfile", "-Command", script], { windowsHide: true, timeout: 15000, encoding: "utf8" });
    if (process.env.REALTTS_SMOKE_DEBUG) console.error("[browser-smoke] fallback: err=" + (res.error && res.error.message) + " status=" + res.status + " out=" + String(res.stdout || "").trim().slice(0, 160) + " errout=" + String(res.stderr || "").trim().slice(0, 200));
    return res;
  } catch (err) { if (process.env.REALTTS_SMOKE_DEBUG) console.error("[browser-smoke] fallback threw: " + err); return null; }
}

async function stopChromeTree(child) {
  const debug = !!process.env.REALTTS_SMOKE_DEBUG;
  if (!child) { if (debug) console.error("[browser-smoke] stopChromeTree: no child handle"); return; }
  if (debug) console.error("[browser-smoke] stopChromeTree: pid=" + child.pid + " alive=" + pidAlive(child.pid) + " exit=" + child.exitCode);
  if (process.platform === "win32") {
    try {
      const res = spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"], { windowsHide: true, timeout: 5000, encoding: "utf8" });
      if (debug) console.error("[browser-smoke] taskkill: err=" + (res.error && res.error.message) + " status=" + res.status + " out=" + String(res.stdout || "").trim().slice(0, 160) + " errout=" + String(res.stderr || "").trim().slice(0, 160));
    } catch (err) { if (debug) console.error("[browser-smoke] taskkill threw: " + err); }
  }
  for (let i = 0; i < 8 && child.pid && pidAlive(child.pid); i += 1) await sleep(80);
  if (debug) console.error("[browser-smoke] after taskkill alive=" + pidAlive(child.pid));
  // Safety net for Chrome children/relaunches whose command line still names this unique temp profile.
  if (debug) console.error("[browser-smoke] fallback profile=" + PROFILE_DIR);
  killChromeProfileFallback();
  if (debug) console.error("[browser-smoke] after fallback alive=" + pidAlive(child.pid));
  if (child.pid && pidAlive(child.pid)) {
    try { child.kill("SIGKILL"); } catch (_) { try { child.kill(); } catch (__) {} }
  }
  await sleep(120);
}

async function pollUntil(probe, done, timeoutMs, label, intervalMs = 60) {
  const started = Date.now();
  let last;
  while (true) {
    try { last = await probe(); } catch (err) { last = { probeError: String((err && err.message) || err) }; }
    let ok = false;
    try { ok = !!done(last); } catch (_) { ok = false; }
    if (ok) return last;
    if (Date.now() - started >= timeoutMs) {
      throw new Error(`${label}: timeout after ${timeoutMs} ms; last=${JSON.stringify(last).slice(0, 900)}`);
    }
    await sleep(intervalMs);
  }
}

async function main() {
  let chromeChild = null;
  let ws = null;
  const cdpState = { pageErrors: [], consoleErrors: [], logErrors: [] };
  try {
    const launched = await launchChrome();
    chromeChild = launched.child;
    ws = await connectWs(launched.wsUrl);
    const cdp = new Cdp(ws);
    await cdp.send("Browser.getVersion", {}, null).then((v) => { cdpState.version = v.product; }).catch(() => {});
    const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" }, null);
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true }, null);
    cdp.sessionId = sessionId;

    await cdp.send("Page.enable", {}, sessionId);
    await cdp.send("Runtime.enable", {}, sessionId);
    await cdp.send("Log.enable", {}, sessionId);
    await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false }, sessionId);
    await cdp.send("Page.addScriptToEvaluateOnNewDocument", { source: instrumentationSource(TOKEN) }, sessionId);

    const evalIn = async (sid, expression) => {
      const res = await cdp.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true }, sid);
      if (res.exceptionDetails) {
        const d = res.exceptionDetails;
        throw new Error("page eval failed: " + ((d.exception && d.exception.description) || d.text || "error") + " expr=" + expression.slice(0, 120));
      }
      return res.result ? res.result.value : undefined;
    };
    const evalPage = async (expression) => await evalIn(sessionId, expression);

    const syncCdpErrors = () => {
      cdpState.pageErrors = cdp.pageErrors.slice();
      cdpState.consoleErrors = cdp.consoleErrors.slice();
      cdpState.logErrors = cdp.logErrors.slice();
    };

    const dispatchClick = async (rect, sid = sessionId) => {
      if (!rect || !(rect.width > 0) || !(rect.height > 0)) throw new Error("click target has no size: " + JSON.stringify(rect));
      const x = Math.max(1, Math.min(1279, rect.x));
      const y = Math.max(1, Math.min(899, rect.y));
      await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y, button: "none", buttons: 0 }, sid);
      await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1 }, sid);
      await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", buttons: 0, clickCount: 1 }, sid);
    };

    const clickSelector = async (selector, { requireEnabled = true, timeout = 6000, sid = sessionId } = {}) => {
      await pollUntil(
        () => evalIn(sid, `(() => {
          const el = document.querySelector(${JSON.stringify(selector)});
          if (!el) return { found: false };
          const r = el.getBoundingClientRect();
          return { found: true, width: r.width, height: r.height, disabled: !!el.disabled };
        })()`),
        (v) => v.found && v.width > 0 && v.height > 0 && (!requireEnabled || !v.disabled),
        timeout, "clickable " + selector, 60,
      );
      await evalIn(sid, `(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        el.scrollIntoView({ block: 'center', inline: 'center' });
        window.__smoke.target = el;
        return true;
      })()`);
      await sleep(50);
      const rect = await evalIn(sid, "window.__smoke.targetRect()");
      if (requireEnabled && rect && rect.disabled) throw new Error("element disabled: " + selector);
      await dispatchClick(rect, sid);
      return rect;
    };

    const findControl = async (kind) => await evalPage("window.__smoke.find(" + JSON.stringify(FINDERS[kind]) + ")");

    const clickFoundControl = async (kind, { requireEnabled = true } = {}) => {
      const found = await findControl(kind);
      if (!found.found) return null;
      if (found.width <= 0 || found.height <= 0 || found.visible === false) {
        throw new Error(`${kind} control is hidden: ${JSON.stringify(found)}`);
      }
      if (requireEnabled && (found.disabled || found.ariaDisabled === "true")) {
        throw new Error(`${kind} control is disabled: ${JSON.stringify(found)}`);
      }
      await sleep(40);
      const rect = await evalPage("window.__smoke.targetRect()");
      if (requireEnabled && rect && rect.disabled) throw new Error(`${kind} control disabled at click time`);
      await dispatchClick(rect);
      return { found, rect };
    };

    const readInfo = async () => await evalPage("window.__smoke.info()");

    const pageReadyProbe = `(() => {
      const sel = document.getElementById('activeModelSelect');
      const s = document.getElementById('speakBtn');
      const auth = document.getElementById('authGate');
      return {
        readyState: document.readyState,
        smoke: !!window.__smoke,
        helpers: !!window.RealTTSHelpers,
        hasModelOption: !!(sel && Array.from(sel.options).some((o) => (o.textContent || '').includes(${JSON.stringify(MODEL_NAME)}))),
        modelValue: sel ? sel.value : '',
        authHidden: auth ? !!auth.hidden : null,
        hasSpeak: !!s,
      };
    })()`;

    const waitPageReady = async () => {
      await pollUntil(
        () => evalPage(pageReadyProbe),
        (v) => v.readyState === "complete" && v.smoke && v.helpers && v.hasSpeak && v.hasModelOption,
        15000, "page boot (active model option " + MODEL_NAME + ")",
      );
      await pollUntil(
        async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.errorText === "",
        6000, "page idle and error-free",
      );
    };

    const openAuxTab = async () => {
      const created = await cdp.send("Target.createTarget", { url: "about:blank" }, null);
      const attached = await cdp.send("Target.attachToTarget", { targetId: created.targetId, flatten: true }, null);
      const sid = attached.sessionId;
      await cdp.send("Page.enable", {}, sid);
      await cdp.send("Runtime.enable", {}, sid);
      await cdp.send("Log.enable", {}, sid);
      await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false }, sid);
      await cdp.send("Page.addScriptToEvaluateOnNewDocument", { source: instrumentationSource(TOKEN) }, sid);
      await cdp.send("Page.navigate", { url: BASE + "/" }, sid);
      await pollUntil(
        () => evalIn(sid, pageReadyProbe),
        (v) => v.readyState === "complete" && v.smoke && v.helpers && v.hasSpeak
          && v.authHidden === true && v.hasModelOption,
        15000, "aux tab boot",
      );
      return { targetId: created.targetId, sid };
    };
    const closeAuxTab = async (targetId) => {
      await cdp.send("Target.closeTarget", { targetId }, null);
    };

    const setEditorText = async (text, selStart, selEnd) => {
      const start = selStart === undefined ? text.length : selStart;
      const end = selEnd === undefined ? start : selEnd;
      const res = await evalPage(`(() => {
        const ta = document.getElementById('textInput');
        if (!ta) return { ok: false, error: 'textInput missing' };
        ta.focus();
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
        setter.call(ta, ${JSON.stringify(text)});
        ta.setSelectionRange(${start}, ${end});
        ta.dispatchEvent(new Event('input', { bubbles: true }));
        return { ok: true, value: ta.value, selStart: ta.selectionStart, selEnd: ta.selectionEnd };
      })()`);
      if (!res || !res.ok) throw new Error("set text failed: " + JSON.stringify(res));
      await sleep(60);
      return res;
    };

    const waitSpeakEnabled = async (timeout = 5000) => await pollUntil(
      () => readInfo(),
      (i) => i.speakDisabled === false && i.errorText === "",
      timeout, "speak button enabled",
    );

    const marks = async () => await evalPage("({ samples: window.__smoke.samples.length, buffers: window.__smoke.buffers.length, transitions: window.__smoke.transitions.length, api: window.__smoke.apiLog.length })");
    const samplesSince = async (mark) => await evalPage(`window.__smoke.samples.slice(${mark})`);
    const buffersSince = async (mark) => await evalPage(`window.__smoke.buffers.slice(${mark})`);
    const transitionsSince = async (mark) => await evalPage(`window.__smoke.transitions.slice(${mark.transitions || 0})`);
    const apiSince = async (mark) => await evalPage(`window.__smoke.apiLog.slice(${mark.api || 0})`);
    const holdResponse = async (path, method = "POST") => await evalPage(`window.__smoke.armResponseHold(${JSON.stringify(path)}, ${JSON.stringify(method)})`);
    const responseGateState = async () => await evalPage("window.__smoke.responseGateState()");
    const releaseResponseHold = async () => await evalPage("window.__smoke.releaseResponseHold()");

    const highlightEpisodes = (samples) => {
      const out = [];
      let lastKey = null;
      for (const s of samples) {
        const hl = s.hl;
        const key = hl ? `${hl[0]}:${hl[1]}:${hl[2]}` : null;
        if (key === lastKey) continue;
        if (key !== null) out.push({ t: Math.round(s.t), start: hl[0], end: hl[1], text: hl[2] });
        lastKey = key;
      }
      return out;
    };

    const audioSummary = (buffers) => {
      let dataFrames = 0, zeroFrames = 0, nonzeroSeconds = 0, zeroSeconds = 0;
      for (const b of buffers) {
        const rate = b.sampleRate || 24000;
        dataFrames += b.dataLen;
        zeroFrames += b.totalZero;
        nonzeroSeconds += (b.dataLen - b.totalZero) / rate;
        zeroSeconds += b.totalZero / rate;
      }
      return { buffers: buffers.length, dataFrames, zeroFrames, nonzeroSeconds, zeroSeconds };
    };

    const mergeZeroRuns = (buffers) => {
      const runs = [];
      let offset = 0;
      for (const b of buffers) {
        for (const pair of (b.zeroRuns || [])) {
          const start = offset + pair[0];
          const len = pair[1];
          const prev = runs[runs.length - 1];
          if (prev && prev.start + prev.len === start) prev.len += len;
          else runs.push({ start, len });
        }
        offset += b.dataLen;
      }
      return { runs, totalFrames: offset };
    };

    const waitPlaybackCycle = async (mark, timeoutMs, options = {}) => {
      const requireSpeakEnabled = options.requireSpeakEnabled !== false;
      await pollUntil(
        async () => {
          const info = await readInfo();
          return { ...info, newBuffers: info.bufferCount - mark.buffers };
        },
        (v) => v.newBuffers > 0 || v.audio === "playing" || v.errorText !== "",
        8000, options.label ? options.label + " start" : "playback start",
      );
      return await pollUntil(
        async () => {
          const info = await readInfo();
          return { ...info, newBuffers: info.bufferCount - mark.buffers };
        },
        (v) => v.newBuffers > 0 && v.audio === "idle" && v.stopDisabled === true
          && (!requireSpeakEnabled || v.speakDisabled === false) && v.errorText === "",
        timeoutMs, options.label ? options.label + " finish" : "playback finish", 80,
      );
    };

    const resetBetweenScenarios = async () => {
      try {
        await evalPage(`(() => {
          const g = window.__smokeFetch;
          if (g) {
            if (typeof g.resolveHeld === 'function') { try { g.resolveHeld(); } catch (_) {} }
            g.arm = false; g.done = true; g.resolveHeld = null;
          }
          const rg = window.__smoke && window.__smoke.respGate;
          if (rg) {
            if (typeof rg.resolveHeld === 'function') { try { rg.resolveHeld(); } catch (_) {} }
            rg.armed = false; rg.held = false; rg.resolveHeld = null;
          }
          const banner = document.getElementById('errorBanner');
          if (banner && !banner.hidden) {
            const dismiss = document.getElementById('dismissError');
            if (dismiss) dismiss.click();
          }
          return true;
        })()`).catch(() => {});
        await pollUntil(() => readInfo(), (i) => i.errorText === "", 3000, "reset: local error dismissed").catch(() => {});
        const st = await apiState();
        if (st.state !== "idle") {
          await apiPost("/api/stop", {});
        }
        await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
          (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.stopDisabled === true
            && v.info.errorText === "",
          6000, "reset to idle");
      } catch (err) {
        console.log("[browser-smoke] reset warning: " + ((err && err.message) || err));
      }
    };

    const runScenario = async (id, title, fn) => {
      try {
        const outcome = await fn();
        if (outcome && outcome.skip) throw new Error("required feature missing: " + (outcome.detail || ""));
        pass(id, title, outcome && outcome.detail ? outcome.detail : "");
      } catch (err) {
        fail(id, title, String((err && err.message) || err));
        await resetBetweenScenarios();
      }
    };

    const isReadTabActive = async () => await evalPage(`(() => {
      const p = document.getElementById('tab-read');
      return !!(p && !p.hidden);
    })()`);
    const ensureReadTab = async () => {
      if (await isReadTabActive()) return;
      const tab = SELECTORS.tabRead;
      const exists = await evalPage(`!!document.querySelector(${JSON.stringify(tab)})`);
      if (exists) { await clickSelector(tab, { requireEnabled: false }); await sleep(150); }
    };

    const ensurePauseInputs = async () => {
      const inputs = await evalPage(`(() => {
        const ids = ${JSON.stringify(PAUSE_IDS)};
        const root = document.getElementById('tab-settings') || document.body;
        const all = Array.from(root.querySelectorAll('input'));
        const numeric = all.filter((el) => el.type === 'number' || el.getAttribute('inputmode') === 'numeric' || (el.dataset && el.dataset.pause !== undefined));
        const labelFor = (el) => {
          const parts = [];
          const id = el.id || '';
          if (id) {
            let lab = null;
            try { lab = document.querySelector('label[for="' + (window.CSS && CSS.escape ? CSS.escape(id) : id) + '"]'); } catch (_) {}
            if (lab) parts.push(lab.textContent || '');
          }
          if (el.getAttribute('aria-label')) parts.push(el.getAttribute('aria-label'));
          const parentLabel = el.closest('label');
          if (parentLabel) parts.push(parentLabel.textContent || '');
          const field = el.closest('.field, .setting-row, .form-row, .settings-row, li, .pause-field');
          if (field && (field.textContent || '').length < 140) parts.push(field.textContent || '');
          return parts.join(' ').replace(/\\s+/g, ' ').trim();
        };
        const labels = new Map(numeric.map((el) => [el, labelFor(el)]));
        const pick = (key, re) => {
          for (const id of (ids[key] || [])) {
            const el = numeric.find((e) => e.id === id) || document.getElementById(id);
            if (el && el.tagName === 'INPUT') return el;
          }
          const matches = numeric.filter((el) => re.test(labels.get(el) || ''));
          if (matches.length === 1) return matches[0];
          return null;
        };
        const found = {
          sentence: pick('sentence', /(sentence|satzende|satz\\b)/i),
          line: pick('line', /(line|zeilenende|zeile\\b)/i),
          paragraph: pick('paragraph', /(paragraph|absatz\\b)/i),
        };
        window.__smokePauseInputs = {};
        const out = {};
        for (const key of ['sentence', 'line', 'paragraph']) {
          const el = found[key];
          if (el) {
            window.__smokePauseInputs[key] = el;
            out[key] = { id: el.id || '', value: el.value, min: el.min, max: el.max, label: (labels.get(el) || '').slice(0, 80) };
          } else out[key] = null;
        }
        return { numericCount: numeric.length, out };
      })()`);
      const missing = Object.entries(inputs.out || {}).filter(([, v]) => !v).map(([k]) => k);
      if (missing.length) {
        throw new Error(`required reading pause inputs missing for: ${missing.join(", ")} (numeric inputs in settings=${inputs.numericCount})`);
      }
      return inputs;
    };

    const applyPauseValues = async (values) => {
      const applied = await evalPage(`(() => {
        const inputs = window.__smokePauseInputs || {};
        const values = ${JSON.stringify(values)};
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        const out = {};
        for (const key of Object.keys(values)) {
          const el = inputs[key];
          if (!el) { out[key] = null; continue; }
          el.focus();
          setter.call(el, String(values[key]));
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
          el.blur();
          out[key] = el.value;
        }
        return out;
      })()`);
      for (const key of Object.keys(values)) {
        expect(String(applied[key]) === String(values[key]), `pause input ${key} got ${JSON.stringify(applied[key])}, expected ${values[key]}`);
      }
      await sleep(160);
      return applied;
    };

    const setPauses = async (values) => {
      await ensurePauseInputs();
      return await applyPauseValues(values);
    };

    const setSpeed = async (speed) => {
      await ensureReadTab();
      const res = await evalPage(`(() => {
        const el = document.getElementById('speedSlider');
        if (!el) return { ok: false };
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        el.focus();
        setter.call(el, String(Math.round(${Number(speed)} * 100)));
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return { ok: true, value: el.value, label: (document.getElementById('speedValue') || {}).textContent || '' };
      })()`);
      expect(res && res.ok, "speed slider missing");
      await sleep(350);
      const state = await apiState();
      expect(Math.abs(Number(state.settings && state.settings.speed) - Number(speed)) < 0.01,
        `server speed=${state.settings && state.settings.speed}, expected ${speed}`);
      await evalPage("(() => { const el = document.getElementById('speedSlider'); if (el) el.blur(); })()");
      await sleep(120);
      return res;
    };

    const mediaMark = async () => await evalPage("({ plays: window.__smoke.media.plays.length, events: window.__smoke.media.events.length, blobUrls: window.__smoke.media.blobUrls.length, revokedUrls: window.__smoke.media.revokedUrls.length })");
    const mediaSince = async (mark) => await evalPage(`({
      plays: window.__smoke.media.plays.slice(${mark.plays || 0}),
      events: window.__smoke.media.events.slice(${mark.events || 0}),
      blobUrls: window.__smoke.media.blobUrls.slice(${mark.blobUrls || 0}),
      revokedUrls: window.__smoke.media.revokedUrls.slice(${mark.revokedUrls || 0}),
    })`);

    const waitFilesRow = async (fileId, timeout = 8000) => await pollUntil(
      () => evalPage(`(() => {
        const row = Array.from(document.querySelectorAll('#fileList .file-item')).find((el) => (el.dataset.id || '') === ${JSON.stringify(fileId)});
        return {
          found: !!row,
          title: row ? ((row.querySelector('.file-title') || {}).textContent || '') : '',
          text: row ? (row.textContent || '') : '',
          rows: Array.from(document.querySelectorAll('#fileList .file-item')).map((el) => el.dataset.id || '').filter(Boolean),
        };
      })()`),
      (v) => v.found, timeout, "files UI row for " + fileId,
    );

    const prepareChapterViaButton = async (timeout = 20000) => {
      await ensureReadTab();
      const beforeIds = (await apiFiles()).map((f) => f.id);
      const beforeSet = new Set(beforeIds);
      const em = engineMark();
      await clickSelector("#prepareBtn", { requireEnabled: true, timeout: 8000 });
      const deadline = Date.now() + timeout;
      let last = null;
      let fresh = null;
      while (Date.now() < deadline) {
        const files = await apiFiles();
        const state = await apiState();
        const ui = await evalPage(`(() => {
          const prep = document.getElementById('prepareBtn');
          return {
            rows: Array.from(document.querySelectorAll('#fileList .file-item')).map((el) => el.dataset.id || '').filter(Boolean),
            prepareDisabled: prep ? !!prep.disabled : null,
            prepareText: prep ? (prep.textContent || '').trim() : '',
            status: ((document.getElementById('cliStatusText') || {}).textContent || '').trim(),
          };
        })()`);
        last = { files: files.map((f) => f.id), state: state.state, ui };
        const found = files.find((f) => f.id && !beforeSet.has(f.id));
        if (found && ui.rows.includes(found.id) && state.state === "idle") {
          fresh = found;
          break;
        }
        await sleep(120);
      }
      if (!fresh) {
        throw new Error(`prepare did not produce a new prepared file within ${timeout} ms; before=${JSON.stringify(beforeIds)} last=${JSON.stringify(last).slice(0, 700)} engine=${JSON.stringify(synthTextsSince(em))}`);
      }
      return { fileId: fresh.id, file: fresh, prepareTexts: synthTextsSince(em), beforeIds, ui: last.ui };
    };

    const clickFileAction = async (fileId, action = "play") => {
      const labels = {
        play: /^(Play|Abspielen)$/i,
        download: /^(Download|Herunterladen)$/i,
        delete: /^(Delete|L\u00f6schen)$/i,
      };
      const reaction = labels[action];
      if (!reaction) throw new Error("unknown file action: " + action);
      const picked = await evalPage(`(() => {
        const id = ${JSON.stringify(fileId)};
        const row = Array.from(document.querySelectorAll('#fileList .file-item')).find((el) => (el.dataset.id || '') === id);
        if (!row) return { ok: false, error: 'file row missing' };
        const buttons = Array.from(row.querySelectorAll('button'));
        const re = ${reaction};
        const index = ${JSON.stringify({ play: 0, download: 1, delete: 2 })}[${JSON.stringify(action)}];
        const btn = buttons.find((b) => re.test((b.textContent || '').trim())) || buttons[index];
        if (!btn) return { ok: false, error: 'file action button missing' };
        if (btn.disabled) return { ok: false, error: 'file action button disabled' };
        window.__smoke.target = btn;
        return { ok: true, text: (btn.textContent || '').trim(), buttons: buttons.map((b) => (b.textContent || '').trim()) };
      })()`);
      expect(picked.ok, `could not select file ${action} button: ` + JSON.stringify(picked));
      await sleep(40);
      await dispatchClick(await evalPage("window.__smoke.targetRect()"));
      return picked;
    };

    const playFileViaFilesTab = async (fileId) => {
      await clickSelector("#tabBtnFiles", { requireEnabled: false });
      await waitFilesRow(fileId);
      await sleep(80);
      return await clickFileAction(fileId, "play");
    };

    const waitFileAudioFinished = async (mark, timeout = 20000) => {
      const started = await pollUntil(
        async () => ({ media: await mediaSince(mark), info: await readInfo() }),
        (v) => v.media.plays.some((p) => p.path === "/api/files/audio" && p.id && p.hasToken)
          || v.media.events.some((e) => e.type === "error" || e.type === "play-rejected")
          || v.info.errorText !== "",
        8000, "file audio play start",
      );
      if (started.media.events.some((e) => e.type === "error" || e.type === "play-rejected") || started.info.errorText !== "") {
        throw new Error("file audio failed to start: " + JSON.stringify({ events: started.media.events, errorText: started.info.errorText }));
      }
      return await pollUntil(
        async () => ({ media: await mediaSince(mark), info: await readInfo() }),
        (v) => v.media.events.some((e) => e.type === "ended") && v.info.errorText === "",
        timeout, "file audio ended",
      );
    };

    const expectNativeFilePlay = (plays, fileId, label = "file playback") => {
      const play = plays.find((p) => p.path === "/api/files/audio");
      expect(play, `${label} did not use a direct /api/files/audio media URL: ` + JSON.stringify(plays));
      expect(play.isBlob === false, `${label} used a blob URL instead of /api/files/audio: ` + JSON.stringify(play));
      expect(play.id === String(fileId), `${label} media URL file id wrong: ` + JSON.stringify(play));
      expect(play.hasToken === true && play.tokenMatch === true,
        `${label} media URL token query missing or wrong: ` + JSON.stringify({ path: play.path, id: play.id, hasToken: play.hasToken, tokenMatch: play.tokenMatch }));
      expect(play.download === "", `${label} play URL must not request download=1: ` + JSON.stringify(play));
      return play;
    };

    const fetchGateState = async () => await evalPage(`(() => {
      const g = window.__smokeFetch;
      if (!g) return { missing: true };
      return { arm: !!g.arm, utterance: g.utterance || '', calls: Object.assign({}, g.calls || {}),
        heldReady: !!g.heldReady, hasResponse: !!g.response, resolved: !!g.resolved, done: !!g.done };
    })()`);

    const armFetchGate = async () => await evalPage(`(() => {
      const g = window.__smokeFetch;
      if (!g) return false;
      g.arm = true; g.utterance = null; g.calls = {}; g.holdFromCall = 2;
      g.heldReady = false; g.heldUrl = ''; g.response = null; g.resolveHeld = null; g.done = false; g.resolved = false;
      return true;
    })()`);

    // ---- boot -------------------------------------------------------------------------
    await cdp.send("Page.navigate", { url: BASE + "/" }, sessionId);
    await sleep(100);
    await waitPageReady();
    syncCdpErrors();
    if (cdpState.version) console.log("[browser-smoke] " + cdpState.version);
    await runScenario("page_ready", "App boots with real HTTP service and fake model", async () => {
      const info = await readInfo();
      const state = await apiState();
      return { detail: `state=${state.state}, active_model=${state.active_model}, no error banner` };
    });

    // ---- Active model dropdown at boot + activation -----------------------------------
    await runScenario("active_model_dropdown_activate", "Active model dropdown starts empty, lists installed models and activates the fake model", async () => {
      const state = await apiState();
      const fake = (state.models || []).find((m) => m.installed && (m.name === MODEL_NAME || m.name_en === MODEL_NAME));
      expect(fake, "installed fake model missing from state: " + JSON.stringify(state.models));
      expect(state.loaded_model == null, "fake model unexpectedly loaded at boot: " + JSON.stringify(state.loaded_model));
      const before = await evalPage(`(() => {
        const s = document.getElementById('activeModelSelect');
        if (!s) return { missing: true };
        return {
          value: s.value,
          disabled: !!s.disabled,
          options: Array.from(s.options).map((o) => ({ value: o.value, text: (o.textContent || '').trim() })),
        };
      })()`);
      expect(!before.missing, "activeModelSelect missing");
      expect(before.value === "", "activeModelSelect must start empty, got " + JSON.stringify(before.value));
      expect(before.options.some((o) => o.value === ""), "placeholder option missing: " + JSON.stringify(before.options));
      expect(before.options.some((o) => o.value === fake.id && o.text.includes(MODEL_NAME)),
        "installed fake option missing: " + JSON.stringify(before.options));
      expect(!before.options.some((o) => o.value !== "" && o.value !== fake.id),
        "non-installed model must not be listed: " + JSON.stringify(before.options));
      const mark = await marks();
      const changed = await evalPage(`(() => {
        const s = document.getElementById('activeModelSelect');
        const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
        setter.call(s, ${JSON.stringify(fake.id)});
        s.dispatchEvent(new Event('change', { bubbles: true }));
        return s.value;
      })()`);
      expect(changed === fake.id, "dropdown value not set before change: " + JSON.stringify(changed));
      const done = await pollUntil(async () => ({
        state: await apiState(),
        ui: await evalPage(`(() => {
          const s = document.getElementById('activeModelSelect');
          const badge = document.getElementById('engineBadge');
          const p = document.getElementById('advancedPanel');
          return {
            value: s ? s.value : '',
            badgeHidden: badge ? !!badge.hidden : true,
            badgeText: badge ? (badge.textContent || '').trim() : '',
            advHidden: p ? !!p.hidden : null,
            advControls: p ? p.querySelectorAll('#advancedControls > *').length : -1,
          };
        })()`),
      }), (v) => v.state.loaded_model === fake.id && v.state.state === "idle" && v.ui.value === fake.id,
        15000, "fake model loaded via dropdown");
      const calls = await apiSince(mark);
      const activate = calls.find((c) => c.path === "/api/models/activate");
      expect(activate && activate.body && activate.body.model_id === fake.id,
        "activate request missing/wrong: " + JSON.stringify(calls));
      expect(done.ui.badgeHidden === false && /Piper/.test(done.ui.badgeText),
        "engine badge missing for loaded model: " + JSON.stringify(done.ui));
      expect(done.ui.advHidden === true && done.ui.advControls === 0,
        "advancedPanel must stay hidden for loaded fake CPU model without seed capability: " + JSON.stringify(done.ui));
      return { detail: `bootValue=""; options=${before.options.length}; activated=${fake.id}; loaded=${done.state.loaded_model}; badge="${done.ui.badgeText}"; advancedPanelHidden=true` };
    });

    // ---- Model Library tab, filters, actions and info dialog ---------------------------
    await runScenario("model_library_tab", "Model Library is a separate tab with filters, actions and info dialog; Read has no library", async () => {
      await ensureReadTab();
      const state0 = await apiState();
      const fake = (state0.models || []).find((m) => m.installed && (m.name === MODEL_NAME || m.name_en === MODEL_NAME));
      expect(fake, "installed fake model missing from state");
      const readCheck = await evalPage(`(() => {
        const read = document.getElementById('tab-read');
        const btnText = (id) => { const el = document.getElementById(id); return el ? (el.textContent || '').replace(/\\s+/g, ' ').trim() : ''; };
        return {
          sidebar: !!read.querySelector('aside.sidebar'),
          modelList: !!read.querySelector('#modelList'),
          modelSearch: !!read.querySelector('#modelSearch'),
          librarySummary: !!read.querySelector('#librarySummary'),
          activeSelect: !!read.querySelector('#activeModelSelect'),
          tabOrder: Array.from(document.querySelectorAll('.tab-bar .tab-btn')).map((b) => b.id),
          tabLabels: Object.fromEntries(Array.from(document.querySelectorAll('.tab-bar .tab-btn')).map((b) => [b.id, (b.textContent || '').replace(/\\s+/g, ' ').trim()])),
          readLabel: btnText('tabBtnRead'),
          modelsLabel: btnText('tabBtnModels'),
          modelsPanel: !!document.getElementById('tab-models'),
          audiobookPanel: !!document.getElementById('tab-audiobook'),
        };
      })()`);
      expect(!readCheck.sidebar && !readCheck.modelList && !readCheck.modelSearch && !readCheck.librarySummary,
        "Read tab still contains model library: " + JSON.stringify(readCheck));
      expect(readCheck.activeSelect && readCheck.modelsPanel && readCheck.audiobookPanel,
        "activeModelSelect/#tab-models/#tab-audiobook missing");
      expectEqual(readCheck.tabOrder,
        ["tabBtnRead", "tabBtnAudiobook", "tabBtnModels", "tabBtnVoices", "tabBtnPronunciation", "tabBtnFiles", "tabBtnSettings"],
        "seven main tabs order");
      expectEqual(readCheck.tabLabels, {
        tabBtnRead: "Read",
        tabBtnAudiobook: "Audiobook",
        tabBtnModels: "Model Library",
        tabBtnVoices: "Clone & Design",
        tabBtnPronunciation: "Pronunciation Dictionary",
        tabBtnFiles: "Files",
        tabBtnSettings: "Settings",
      }, "seven main tab labels");
      expect(readCheck.readLabel === "Read" && readCheck.modelsLabel === "Model Library",
        "tab labels wrong: " + JSON.stringify({ read: readCheck.readLabel, models: readCheck.modelsLabel }));

      await clickSelector("#tabBtnModels", { requireEnabled: false });
      await sleep(160);
      const chips = await evalPage(`Array.from(document.querySelectorAll('#tab-models .chip')).map((c) => ({ filter: c.dataset.filter || '', text: (c.textContent || '').replace(/\\s+/g, ' ').trim() }))`);
      expectEqual(chips.map((c) => c.filter), ["all", "installed", "cpu", "gpu", "other"], "filter chips");
      expectEqual(chips.map((c) => c.text), ["All", "Installed", "CPU", "GPU", "Others"], "filter labels");
      const itemIds = async () => await evalPage(`Array.from(document.querySelectorAll('#modelList .model-item')).map((el) => el.dataset.id || '')`);
      const waitIds = async (label, check, timeout = 5000) => await pollUntil(async () => ({
        ids: await itemIds(),
        empty: await evalPage(`(() => { const n = document.querySelector('#modelList .empty-state'); return n ? (n.textContent || '') : ''; })()`),
      }), check, timeout, label);
      const all = await waitIds("all models", (v) => v.ids.includes(fake.id) && v.ids.includes(PARTIAL_MODEL_ID));
      expect(all.ids.length >= 2, "all filter missing models: " + JSON.stringify(all.ids));

      await clickSelector('#tab-models .chip[data-filter="cpu"]', { requireEnabled: false });
      const cpu = await waitIds("cpu models", (v) => v.ids.includes(fake.id) && v.ids.length > 0);
      expect(cpu.ids.includes(fake.id), "CPU filter must include fake piper model: " + JSON.stringify(cpu.ids));
      await clickSelector('#tab-models .chip[data-filter="gpu"]', { requireEnabled: false });
      const gpu = await waitIds("gpu models", (v) => v.ids.length === 0 && v.empty.length > 0);
      expect(gpu.ids.length === 0, "GPU filter must be empty for fake CPU models: " + JSON.stringify(gpu.ids));
      await clickSelector('#tab-models .chip[data-filter="installed"]', { requireEnabled: false });
      const installed = await waitIds("installed models", (v) => v.ids.includes(fake.id) && !v.ids.includes(PARTIAL_MODEL_ID));
      expect(installed.ids.includes(fake.id), "Installed filter must include fake model: " + JSON.stringify(installed.ids));
      await clickSelector('#tab-models .chip[data-filter="all"]', { requireEnabled: false });
      await waitIds("all models again", (v) => v.ids.includes(fake.id) && v.ids.includes(PARTIAL_MODEL_ID));

      await clickSelector(`#modelList .model-item[data-id="${fake.id}"]`, { requireEnabled: false });
      await sleep(120);
      const actions = await evalPage(`(() => {
        const read = (id) => {
          const el = document.getElementById(id);
          if (!el) return { missing: true };
          const r = el.getBoundingClientRect();
          return { hidden: !!el.hidden, disabled: !!el.disabled, visible: r.width > 0 && r.height > 0, text: (el.textContent || '').trim() };
        };
        return {
          download: read('downloadBtn'), activate: read('activateBtn'), info: read('modelInfoBtn'),
          verify: read('verifyBtn'), delete: read('deleteBtn'),
        };
      })()`);
      expect(actions.verify.hidden === false && actions.verify.visible === true,
        "Verify button missing/hidden for fake model: " + JSON.stringify(actions.verify));
      expect(actions.delete.hidden === false && actions.delete.visible === true,
        "Delete button missing/hidden for fake model: " + JSON.stringify(actions.delete));
      expect(actions.info.hidden === false && actions.info.visible === true,
        "Info button missing/hidden: " + JSON.stringify(actions.info));
      expect(actions.download.hidden === true, "Download should be hidden for installed model: " + JSON.stringify(actions.download));

      await clickSelector("#modelInfoBtn", { requireEnabled: true });
      let dialog;
      try {
        dialog = await pollUntil(() => evalPage(`(() => {
          const d = document.getElementById('modelInfoDialog');
          const body = document.getElementById('modelInfoBody');
          const title = document.getElementById('modelInfoTitle');
          return {
            exists: !!d,
            open: !!(d && d.open),
            title: title ? (title.textContent || '').trim() : '',
            text: body ? (body.textContent || '').replace(/\\s+/g, ' ').trim() : '',
          };
        })()`), (v) => v.exists && v.open && v.text.length > 0, 4000, "model info dialog open");
        expect(dialog.title === MODEL_NAME, "info dialog title wrong: " + JSON.stringify(dialog.title));
        for (const expected of ["Deterministic fake voice", "4 B", "German", "CPU", "speaking speed", "test-only", "Requirements", "Source"]) {
          expect(dialog.text.includes(expected), `info dialog missing ${JSON.stringify(expected)}: ${dialog.text.slice(0, 400)}`);
        }
      } finally {
        const stillOpen = await evalPage(`!!((document.getElementById('modelInfoDialog') || {}).open)`);
        if (stillOpen) await clickSelector("#modelInfoCloseBtn", { requireEnabled: true }).catch(() => {});
      }
      await pollUntil(() => evalPage(`document.getElementById('modelInfoDialog').open`), (v) => v === false, 3000, "model info dialog closed");

      await clickSelector("#verifyBtn", { requireEnabled: true });
      const verified = await pollUntil(async () => ({
        state: await apiState(),
        ui: await evalPage(`(() => {
          const note = document.getElementById('verifyNote');
          const repair = document.getElementById('repairBtn');
          const banner = document.getElementById('errorBanner');
          return {
            noteHidden: note ? !!note.hidden : true,
            note: note ? (note.textContent || '').replace(/\\s+/g, ' ').trim() : '',
            repairHidden: repair ? !!repair.hidden : true,
            bannerVisible: !!(banner && !banner.hidden),
          };
        })()`),
      }), (v) => v.state.verify_result && v.state.verify_result.model_id === fake.id
        && v.state.state === "idle" && v.state.task == null && !v.ui.noteHidden,
        15000, "verify result shown");
      try {
        expect(/Integrity check/.test(verified.ui.note), "verify note text missing: " + JSON.stringify(verified.ui.note));
        if (!verified.state.verify_result.ok) {
          expect(verified.ui.repairHidden === false, "repair button missing after failed verify: " + JSON.stringify(verified.ui));
        }
      } finally {
        await evalPage(`(() => {
          const banner = document.getElementById('errorBanner');
          if (banner && !banner.hidden) document.getElementById('dismissError').click();
          return true;
        })()`);
        await pollUntil(() => readInfo(), (i) => i.errorText === "", 3000, "error banner dismissed after verify");
      }
      return { detail: `tabs=${readCheck.tabOrder.slice(0, 3).join(",")}; chips=${chips.map((c) => c.text).join("/")}; cpu=fake; gpu=empty; infoDialog=size/languages/features/license; verifyNote="${verified.ui.note.slice(0, 60)}"; repair=${verified.ui.repairHidden ? "hidden" : "visible"}` };
    });

    // ---- Clone & Design tab (non-cloning fake model) ----------------------------------
    await runScenario("clone_design_tab_ui", "Clone & Design tab renders clone/design sections with capability note for fake model", async () => {
      await ensureReadTab();
      await clickSelector("#tabBtnVoices", { requireEnabled: false });
      await sleep(180);
      const ui = await evalPage(`(() => {
        const panel = document.getElementById('tab-voices');
        const txt = (id) => { const el = document.getElementById(id); return el ? (el.textContent || '').replace(/\\s+/g, ' ').trim() : ''; };
        const inputs = Array.from(document.querySelectorAll('#cloneForm input'));
        return {
          visible: !!(panel && !panel.hidden),
          cloneHeading: (document.querySelector('#cloneField h2') || {}).textContent || '',
          designHeading: (document.querySelector('#designStudio h2') || {}).textContent || '',
          cloneNote: txt('cloneNote'),
          cloneList: txt('cloneList'),
          uploadDisabled: !!document.getElementById('cloneUploadBtn').disabled,
          importDisabled: !!document.getElementById('cloneImportBtn').disabled,
          inputsDisabled: inputs.length >= 3 && inputs.every((el) => el.disabled),
          omniHidden: !!document.getElementById('omniBuilder').hidden,
          proseHidden: !!document.getElementById('designProse').hidden,
          profilesHidden: !!document.getElementById('savedProfiles').hidden,
          designNote: txt('designModelNote'),
          errors: window.__smoke.errors.slice(),
        };
      })()`);
      expect(ui.visible, "Clone & Design panel not visible: " + JSON.stringify(ui));
      expect(/Voice cloning/.test(ui.cloneHeading) && /Voice design/.test(ui.designHeading),
        "Clone & Design headings missing: " + JSON.stringify(ui));
      expect(/voice-cloning model/i.test(ui.cloneNote), "clone capability note missing: " + JSON.stringify(ui.cloneNote));
      expect(/No reference voice yet/.test(ui.cloneList), "clone empty state missing: " + JSON.stringify(ui.cloneList));
      expect(ui.uploadDisabled && ui.importDisabled && ui.inputsDisabled,
        "clone controls must be disabled for non-cloning model: " + JSON.stringify(ui));
      expect(ui.omniHidden && ui.proseHidden && ui.profilesHidden,
        "voice design builders must stay hidden for non-design model: " + JSON.stringify(ui));
      expect(/OmniVoice|VoiceDesign/.test(ui.designNote), "voice design capability note missing: " + JSON.stringify(ui.designNote));
      expect(ui.errors.length === 0, "page errors on Clone & Design tab: " + JSON.stringify(ui.errors));
      return { detail: `headings="Voice cloning"/"Voice design"; cloneNote="${ui.cloneNote.slice(0, 48)}"; cloneControls=disabled; designBuilders=hidden; designNote="${ui.designNote.slice(0, 52)}"` };
    });

    // ---- Pronunciation Dictionary: lazy load + add + delete -----------------------------
    await runScenario("pronunciation_dictionary_lazy", "Pronunciation Dictionary loads lazily on tab open and adds/deletes entries", async () => {
      await ensureReadTab();
      const before = await apiState();
      expect(!Object.prototype.hasOwnProperty.call(before, "pronunciation"),
        "state snapshot must not embed the pronunciation dictionary: " + Object.keys(before).join(","));
      const mark = await marks();
      await clickSelector("#tabBtnPronunciation", { requireEnabled: false });
      const loaded = await pollUntil(() => evalPage(`(() => {
        const list = document.getElementById('pronList');
        const imp = document.getElementById('pronImportBtn');
        return { text: list ? (list.textContent || '') : '', importDisabled: imp ? !!imp.disabled : null };
      })()`), (v) => /No pronunciation entries yet\./.test(v.text) && v.importDisabled === false,
        6000, "pronunciation lazy load");
      let calls = await apiSince(mark);
      const lazyGet = calls.find((c) => c.path === "/api/pronunciation" && c.method === "GET");
      expect(lazyGet && lazyGet.token, "lazy GET /api/pronunciation missing token header: " + JSON.stringify(calls.map((c) => [c.method, c.path, c.token])));

      await evalPage(`(() => {
        const set = (id, value) => {
          const el = document.getElementById(id);
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(el, String(value));
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        };
        set('pronWord', 'SQL');
        set('pronReplacement', 'Sequel');
        const c = document.getElementById('pronCase');
        c.checked = true;
        c.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
      })()`);
      await clickSelector("#pronAddBtn", { requireEnabled: true });
      await pollUntil(async () => ({
        ui: await evalPage(`(() => {
          const item = document.querySelector('#pronList .pron-item');
          return { text: item ? (item.textContent || '') : '', hint: (document.getElementById('pronHint') || {}).textContent || '' };
        })()`),
        calls: await apiSince(mark),
      }), (v) => /SQL/.test(v.ui.text) && /Sequel/.test(v.ui.text)
        && v.calls.some((c) => c.path === "/api/pronunciation/add" && c.method === "POST" && c.token),
        6000, "pronunciation entry added");
      await sleep(120);
      const addedText = (await evalPage("(document.querySelector('#pronList .pron-item') || {}).textContent || ''")).replace(/\s+/g, " ").trim();
      expect(/SQL/.test(addedText) && /Sequel/.test(addedText), "added pronunciation entry missing: " + JSON.stringify(addedText));

      await evalPage("(() => { window.__smokeConfirmText = ''; window.__smokeOrigConfirm = window.confirm; window.confirm = (msg) => { window.__smokeConfirmText = String(msg || ''); return true; }; return true; })()");
      try {
        await clickSelector("#pronList .pron-item button[title=\"Delete entry\"]", { requireEnabled: true });
        await pollUntil(async () => ({
          text: await evalPage("(document.getElementById('pronList') || {}).textContent || ''"),
          calls: await apiSince(mark),
        }), (v) => /No pronunciation entries yet\./.test(v.text)
          && v.calls.some((c) => c.path === "/api/pronunciation/delete" && c.method === "POST" && c.token),
          6000, "pronunciation entry deleted");
      } finally {
        const confirmText = await evalPage("(() => { const t = window.__smokeConfirmText || ''; if (window.__smokeOrigConfirm) { window.confirm = window.__smokeOrigConfirm; delete window.__smokeOrigConfirm; } delete window.__smokeConfirmText; return t; })()");
        expect(/SQL/.test(confirmText), "pronunciation delete confirm missing word: " + JSON.stringify(confirmText));
      }
      calls = await apiSince(mark);
      expect(!calls.some((c) => c.path === "/api/pronunciation" && c.method === "POST"), "unexpected POST /api/pronunciation");
      return { detail: `snapshotHasPronunciation=false; lazyGetToken=true; added="SQL -> Sequel"; deleted=true; dictionaryCalls=${calls.filter((c) => c.path.startsWith("/api/pronunciation")).length}` };
    });

    // ---- Play "Echo. Echo." -----------------------------------------------------------
    await runScenario("play_echo_echo", "Play reads both Echo. sentences with highlights", async () => {
      await ensureReadTab();
      const text = "Echo. Echo.";
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await waitPlaybackCycle(mark, 20000, { label: "play" });
      const infoAfter = await pollUntil(async () => readInfo(),
        (i) => i.audio === "idle" && i.hl === null && i.errorText === "",
        1500, "play: highlight cleared");
      const samples = await samplesSince(mark.samples);
      const buffers = await buffersSince(mark.buffers);
      const texts = synthTextsSince(em);
      const episodes = highlightEpisodes(samples);
      const audio = audioSummary(buffers);
      const expectedEps = [{ start: 0, end: 5, text: "Echo." }, { start: 6, end: 11, text: "Echo." }];
      const matches = episodes.length === expectedEps.length && expectedEps.every((e, i) =>
        episodes[i].start === e.start && episodes[i].end === e.end && episodes[i].text === e.text);
      expectEqual(texts, ["Echo.", "Echo."], "spoken segments");
      expect(matches, `highlight sequence: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.03, `nonzero audio: got ${audio.nonzeroSeconds.toFixed(3)} s, expected ~2.4 s`);
      expect(infoAfter.hl === null, "highlight still visible after finish: " + JSON.stringify(infoAfter.hl));
      return { detail: `segments=${JSON.stringify(texts)} highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")} audio=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Play from the second E ---------------------------------------------------------
    await runScenario("read_from_second_echo", "Play at the second E speaks only the suffix from the caret", async () => {
      await ensureReadTab();
      const text = "Echo. Echo.";
      const cursor = text.indexOf("Echo.", 5);
      expect(cursor === 6, "unexpected second sentence index: " + cursor);
      await setEditorText(text, cursor, cursor);
      await sleep(80);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await waitPlaybackCycle(mark, 15000, { label: "play-from-caret" });
      const infoAfter = await pollUntil(async () => readInfo(),
        (i) => i.audio === "idle" && i.hl === null && i.errorText === "",
        1500, "play-from-caret: highlight cleared");
      const samples = await samplesSince(mark.samples);
      const buffers = await buffersSince(mark.buffers);
      const texts = synthTextsSince(em);
      const episodes = highlightEpisodes(samples);
      const audio = audioSummary(buffers);
      const editorValue = await evalPage("document.getElementById('textInput').value");
      const matches = episodes.length === 1 && episodes[0].start === 6 && episodes[0].end === 11 && episodes[0].text === "Echo.";
      expectEqual(texts, ["Echo."], "spoken segments");
      expect(matches, `highlight sequence: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(editorValue === "Echo. Echo.", "editor text was changed: " + JSON.stringify(editorValue));
      expect(Math.abs(audio.nonzeroSeconds - 1.2) < 0.03, `nonzero audio: got ${audio.nonzeroSeconds.toFixed(3)} s, expected ~1.2 s`);
      expect(infoAfter.hl === null, "highlight still visible after finish");
      return { detail: `cursorUtf16=${cursor}; segments=${JSON.stringify(texts)} highlight=${episodes.map((e) => `${e.start}-${e.end}`).join(",")} audio=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Play with caret at the end falls back to the start -----------------------------
    await runScenario("play_caret_end_fallback_start", "Play with the caret at the text end falls back to the whole text", async () => {
      await ensureReadTab();
      const text = "Echo. Echo.";
      await setEditorText(text, text.length, text.length);
      await sleep(80);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await waitPlaybackCycle(mark, 20000, { label: "caret-end fallback" });
      const infoAfter = await pollUntil(async () => readInfo(),
        (i) => i.audio === "idle" && i.hl === null && i.errorText === "",
        1500, "caret-end fallback: highlight cleared");
      const samples = await samplesSince(mark.samples);
      const buffers = await buffersSince(mark.buffers);
      const texts = synthTextsSince(em);
      const episodes = highlightEpisodes(samples);
      const audio = audioSummary(buffers);
      const editorValue = await evalPage("document.getElementById('textInput').value");
      const expectedEps = [{ start: 0, end: 5, text: "Echo." }, { start: 6, end: 11, text: "Echo." }];
      const matches = episodes.length === expectedEps.length && expectedEps.every((e, i) =>
        episodes[i].start === e.start && episodes[i].end === e.end && episodes[i].text === e.text);
      expectEqual(texts, ["Echo.", "Echo."], "spoken segments");
      expect(matches, `fallback highlight sequence: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(editorValue === text, "editor text was changed: " + JSON.stringify(editorValue));
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.03, `fallback nonzero audio: got ${audio.nonzeroSeconds.toFixed(3)} s, expected ~2.4 s`);
      expect(infoAfter.hl === null, "highlight still visible after fallback finish");
      return { detail: `cursorUtf16=${text.length}; segments=${JSON.stringify(texts)} highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")} audio=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Pause / Resume ---------------------------------------------------------------
    await runScenario("pause_resume", "Pause suspends playback and Resume finishes all sentences", async () => {
      await ensureReadTab();
      await setEditorText("Echo. Echo. Echo.", 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => {
        const info = await readInfo();
        return { ...info, newBuffers: info.bufferCount - mark.buffers };
      }, (v) => v.newBuffers > 0 && v.audio === "playing", 8000, "pause scenario: playback start");
      await pollUntil(async () => ({ eps: highlightEpisodes(await samplesSince(mark.samples)), info: await readInfo() }),
        (v) => v.eps.some((e) => e.start === 0 && e.end === 5), 5000, "pause scenario: first highlight");
      await sleep(180);
      await clickSelector(SELECTORS.pauseBtn, { requireEnabled: true });
      const pausedInfo = await pollUntil(async () => readInfo(),
        (i) => i.ctxState === "suspended", 4000, "pause: AudioContext suspended");
      await sleep(100);
      const t1 = (await readInfo()).ctxTime;
      await sleep(450);
      const t2 = (await readInfo()).ctxTime;
      const serverPaused = await apiState();
      expect(t2 !== null && t1 !== null && (t2 - t1) < 0.09, `AudioContext advanced while paused: ${t1} -> ${t2}`);
      expect(serverPaused.paused === true && serverPaused.state === "playing",
        `server state while paused: state=${serverPaused.state} paused=${serverPaused.paused}`);
      const labelDuringPause = pausedInfo.pauseLabel;
      await clickSelector(SELECTORS.pauseBtn, { requireEnabled: true });
      await pollUntil(async () => readInfo(), (i) => i.ctxState === "running", 4000, "resume: AudioContext running");
      await waitPlaybackCycle(mark, 20000, { label: "resume" });
      await pollUntil(async () => readInfo(),
        (i) => i.audio === "idle", 3000, "playback idle after resume");
      const samples = await samplesSince(mark.samples);
      const buffers = await buffersSince(mark.buffers);
      const texts = synthTextsSince(em);
      const episodes = highlightEpisodes(samples);
      const audio = audioSummary(buffers);
      const expected = [[0, 5, "Echo."], [6, 11, "Echo."], [12, 17, "Echo."]];
      expectEqual(texts, ["Echo.", "Echo.", "Echo."], "spoken segments");
      let cursor = 0;
      for (const ep of episodes) {
        const idx = expected.findIndex((e, i) => i >= cursor && e[0] === ep.start && e[1] === ep.end && e[2] === ep.text);
        expect(idx >= 0, `unexpected or out-of-order highlight: ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
        cursor = idx + 1;
      }
      expect(cursor === expected.length, `missing highlights after resume: ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(Math.abs(audio.nonzeroSeconds - 3.6) < 0.04, `nonzero audio: got ${audio.nonzeroSeconds.toFixed(3)} s, expected ~3.6 s`);
      return { detail: `paused ctxTime ${t1}->${t2}; pauseLabel="${labelDuringPause}"; highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")} audio=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Stop mid-playback ------------------------------------------------------------
    await runScenario("stop_playback", "Stop halts playback, clears highlight and restores idle", async () => {
      await ensureReadTab();
      await setEditorText("Echo. Echo. Echo. Echo. Echo.", 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => {
        const info = await readInfo();
        return { ...info, newBuffers: info.bufferCount - mark.buffers };
      }, (v) => v.newBuffers > 0 && v.audio === "playing", 8000, "stop scenario: playback start");
      await pollUntil(async () => ({ eps: highlightEpisodes(await samplesSince(mark.samples)), info: await readInfo() }),
        (v) => v.eps.some((e) => e.start === 0 && e.end === 5), 5000, "stop scenario: first highlight");
      await sleep(220);
      const stopBefore = await readInfo();
      await clickSelector(SELECTORS.stopBtn, { requireEnabled: true });
      await sleep(140);
      const afterMark = await marks();
      const infoIdle = await pollUntil(async () => readInfo(),
        (i) => i.audio === "idle" && i.stopDisabled === true && i.speakDisabled === false && i.errorText === "" && i.hl === null,
        8000, "stop: idle and highlight cleared");
      await pollUntil(async () => await apiState(), (s) => s.state === "idle", 6000, "stop: server idle");
      await sleep(500);
      const lateInfo = await readInfo();
      const lateBuffers = await buffersSince(afterMark.buffers);
      const lateSamples = await samplesSince(afterMark.samples);
      const lateHighlight = lateSamples.some((s) => s.hl !== null);
      expect(lateBuffers.length === 0, `${lateBuffers.length} buffer(s) scheduled after Stop`);
      expect(lateHighlight === false, "highlight reappeared after Stop");
      expect(lateInfo.audio === "idle" && lateInfo.hl === null && lateInfo.stopDisabled === true && lateInfo.speakDisabled === false,
        `state after Stop: ${JSON.stringify(lateInfo)}`);
      const state = await apiState();
      expect(state.state === "idle", `server state after Stop: ${state.state}`);
      const beforeEpisodes = highlightEpisodes(await samplesSince(mark.samples));
      expect(beforeEpisodes.some((e) => e.start === 0 && e.end === 5), "first highlight not observed before Stop");
      return { detail: `stop during playback (before: audio=${stopBefore.audio}, hl=${JSON.stringify(stopBefore.hl)}); idle restored; highlights before=${beforeEpisodes.map((e) => `${e.start}-${e.end}`).join(" -> ")}; buffersAfterStop=0` };
    });

    // ---- Prepare + Play file ----------------------------------------------------------
    await runScenario("prepare_replay", "Prepared file appears in Files and plays without new engine calls", async () => {
      await ensureReadTab();
      const prepareText = "Kapitel eins. Kapitel zwei.";
      await setEditorText(prepareText, 0, 0);
      await sleep(150);
      const mark = await marks();
      const prep = await prepareChapterViaButton();
      const prepTexts = prep.prepareTexts;
      const prepCalls = await apiSince(mark);
      expect(prepCalls.some((c) => c.path === "/api/files" && c.method === "GET" && c.token),
        "prepare did not refresh /api/files with token header: " + JSON.stringify(prepCalls.map((c) => c.path)));
      expect(/Kapitel eins/.test(prep.file.title || ""), "prepared file title missing text: " + JSON.stringify(prep.file.title));
      expect(/^\d{4}_\d{2}_\d{2}_\d{4,}(?:-\d+)?\.wav$/.test(prep.file.filename || ""),
        "prepared file filename does not match YYYY_MM_DD_<seed>.wav: " + JSON.stringify(prep.file.filename));
      const replayEngineMark = engineMark();
      const mediaStart = await mediaMark();
      await playFileViaFilesTab(prep.fileId);
      const filesRow = await waitFilesRow(prep.fileId);
      expect(filesRow.title === prep.file.filename,
        "Files tab row does not show prepared filename: " + JSON.stringify({ row: filesRow.title, filename: prep.file.filename }));
      const finished = await waitFileAudioFinished(mediaStart, 15000);
      const replayTexts = synthTextsSince(replayEngineMark);
      const plays = finished.media.plays;
      const events = finished.media.events;
      const audioGet = (await apiSince(mark)).find((c) => c.path === "/api/files/audio");
      expectNativeFilePlay(plays, prep.fileId, "prepare_replay");
      expect(events.some((e) => e.type === "playing") && events.some((e) => e.type === "ended"),
        "file audio did not play/end: " + JSON.stringify(events));
      expect(!events.some((e) => e.type === "error" || e.type === "play-rejected"), "file audio error events: " + JSON.stringify(events));
      expect(finished.info.errorText === "", "file playback showed error banner: " + JSON.stringify(finished.info.errorText));
      expect(!audioGet, "file playback used fetch instead of direct media URL: " + JSON.stringify(audioGet));
      expect(replayTexts.length === 0, "file playback called the engine: " + JSON.stringify(replayTexts));
      return { detail: `preparedFile=${prep.fileId}; prepareSegments=${JSON.stringify(prepTexts)}; filePlayEngineCalls=0; mediaPlays=${plays.length}; directMediaUrl=true; mediaEnded=true; errorBanner=none` };
    });

    // ---- Configured reading pauses (live) ----------------------------------------------
    await runScenario("reading_pauses", "Configured pauses insert 6000/2400/4800 zero frames", async () => {
      await ensureReadTab();
      const inputs = await ensurePauseInputs();
      const setValues = await applyPauseValues({ sentence: 250, line: 100, paragraph: 200 });
      const fixture = "Dr. Meyer kommt. Dann geht er.\nNeue Zeile.\n  \nLetzter Absatz.";
      await setEditorText(fixture, 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await waitPlaybackCycle(mark, 30000, { label: "pauses" });
      const buffers = await buffersSince(mark.buffers);
      const samples = await samplesSince(mark.samples);
      const texts = synthTextsSince(em);
      const audio = audioSummary(buffers);
      const merged = mergeZeroRuns(buffers);
      const runLengths = merged.runs.map((r) => r.len);
      expectEqual(texts, ["Dr. Meyer kommt.", "Dann geht er.", "Neue Zeile.", "Letzter Absatz."], "spoken segments");
      expect(audio.zeroFrames === 13200, `total inserted zero frames=${audio.zeroFrames}, expected 13200`);
      expectEqual(runLengths, [6000, 2400, 4800], "inserted silence runs (sentence 250 ms, line 100 ms, paragraph 200 ms)");
      expect(Math.abs(audio.nonzeroSeconds - 4.8) < 0.05, `nonzero audio: got ${audio.nonzeroSeconds.toFixed(3)} s, expected ~4.8 s`);
      return { detail: `inputs=${JSON.stringify(inputs.out)}; segments=${texts.length}; zeroRuns=${JSON.stringify(runLengths)}; zeroSeconds=${audio.zeroSeconds.toFixed(3)}; nonzero=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Cross-feature: Files playback with changed pauses ----------------------------
    await runScenario("replay_changed_pauses", "Files playback uses stored WAV unaffected by changed pauses and without engine calls", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const fixture = "Dr. Meyer kommt. Dann geht er.\nNeue Zeile.\n  \nLetzter Absatz.";
      await setEditorText(fixture, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      expectEqual(prep.prepareTexts, ["Dr. Meyer kommt. Dann geht er. Neue Zeile.", "Letzter Absatz."], "prepare paragraph segments");
      await setPauses({ sentence: 250, line: 100, paragraph: 200 });
      await setEditorText(fixture, 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      const mediaStart = await mediaMark();
      const replayEngineMark = engineMark();
      await playFileViaFilesTab(prep.fileId);
      const finished = await waitFileAudioFinished(mediaStart, 30000);
      const replayEvents = eventsSince(replayEngineMark);
      const replayTexts = replayEvents.filter((e) => e.type === "synthesize").map((e) => e.text);
      const replayLoads = replayEvents.filter((e) => e.type === "load").length;
      const calls = await apiSince(mark);
      const ended = finished.media.events.find((e) => e.type === "ended") || {};
      expectNativeFilePlay(finished.media.plays, prep.fileId, "replay_changed_pauses");
      expect(replayTexts.length === 0 && replayLoads === 0, `file playback touched engine: synthesize=${JSON.stringify(replayTexts)} loads=${replayLoads}`);
      expect(!finished.media.events.some((e) => e.type === "error" || e.type === "play-rejected"), "file audio error events: " + JSON.stringify(finished.media.events));
      expect(finished.info.errorText === "", "changed-pauses file playback error banner: " + JSON.stringify(finished.info.errorText));
      expect(!calls.some((c) => c.path === "/api/replay"), "file playback called /api/replay");
      expect(Number.isFinite(Number(ended.duration)) && Math.abs(Number(ended.duration) - 2.4) < 0.15,
        `file audio duration=${ended.duration}, expected ~2.4 s from two stored segments`);
      return { detail: `preparedFile=${prep.fileId}; prepareSegments=${JSON.stringify(prep.prepareTexts)}; filePlayEngineCalls=0; directMediaUrl=true; audioDuration=${Number(ended.duration).toFixed(2)}s; errorBanner=none` };
    });

    // ---- Cross-feature: Prepare with speed 2.0 + paragraph pause ----------------------
    await runScenario("prepare_speed_pauses_file", "Prepared WAV stores speed 2.0 and paragraph pause; Files plays it unchanged", async () => {
      await ensureReadTab();
      await setSpeed(2.0);
      await setPauses({ sentence: 0, line: 0, paragraph: 200 });
      const fixture = "Erster Absatz.\n\nZweiter Absatz.";
      await setEditorText(fixture, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      expectEqual(prep.prepareTexts, ["Erster Absatz.", "Zweiter Absatz."], "prepare paragraph segments");
      const wav = parseWavPcm(await fetchFileAudioBytes(prep.fileId));
      expect(wav.fmt.rate === 24000 && wav.fmt.channels === 1 && wav.fmt.bits === 16,
        "unexpected WAV format: " + JSON.stringify(wav.fmt));
      const stats = zeroRunStats(wav.pcm);
      // Each 1.2 s paragraph is time-stretched to ~0.6 s, plus exactly 200 ms (4800 frames) pause.
      expect(stats.frames > 0 && stats.frames < 28800 * 2,
        `speed 2.0 WAV frames=${stats.frames}, expected shorter than raw 57600 frames`);
      expect(stats.runs.some((len) => len >= 4800 && len <= 4900),
        `no paragraph pause zero run in ${JSON.stringify(stats.runs)}`);
      const wavDuration = stats.frames / 24000;
      const mediaStart = await mediaMark();
      const replayEngineMark = engineMark();
      await playFileViaFilesTab(prep.fileId);
      const finished = await waitFileAudioFinished(mediaStart, 30000);
      const replayEvents = eventsSince(replayEngineMark);
      const replayTexts = replayEvents.filter((e) => e.type === "synthesize").map((e) => e.text);
      const replayLoads = replayEvents.filter((e) => e.type === "load").length;
      expectNativeFilePlay(finished.media.plays, prep.fileId, "prepare_speed_pauses_file");
      expect(replayTexts.length === 0 && replayLoads === 0,
        `file playback touched engine: synthesize=${JSON.stringify(replayTexts)} loads=${replayLoads}`);
      expect(!finished.media.events.some((e) => e.type === "error" || e.type === "play-rejected"),
        "file audio error events: " + JSON.stringify(finished.media.events));
      expect(finished.info.errorText === "", "file playback error banner: " + JSON.stringify(finished.info.errorText));
      const ended = finished.media.events.find((e) => e.type === "ended") || {};
      expect(Number.isFinite(Number(ended.duration)) && Math.abs(Number(ended.duration) - wavDuration) < 0.08,
        `file audio duration=${ended.duration}, expected WAV duration ${wavDuration.toFixed(3)} s`);
      expect(finished.media.plays.every((p) => Number(p.playbackRate) === 1),
        "Files player changed playbackRate: " + JSON.stringify(finished.media.plays));
      await setSpeed(1.0);
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      return { detail: `preparedFile=${prep.fileId}; speed=2.0; paragraph=200ms; wavDuration=${wavDuration.toFixed(2)}s; pauseRuns=${JSON.stringify(stats.runs)}; filePlayEngineCalls=0; directMediaUrl=true; playbackRate=1; errorBanner=none` };
    });

    // ---- Cross-feature: Play from second sentence after emoji synthesizes fresh suffix --
    await runScenario("read_from_here_after_emoji", "Play at second sentence after emoji synthesizes the suffix fresh", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const text = "😀 Echo. Echo.";
      const first = text.indexOf("Echo.");
      const cursor = text.indexOf("Echo.", first + 5); // UTF-16 index 9; Python code-point offset 8
      expect(cursor === 9, "unexpected second sentence UTF-16 index: " + cursor);
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      expectEqual(prep.prepareTexts, ["😀 Echo. Echo."], "prepare segments with emoji");
      await setEditorText(text, cursor, cursor);
      await sleep(80);
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn, { requireEnabled: true });
      await waitPlaybackCycle(mark, 15000, { label: "emoji fresh suffix" });
      await pollUntil(async () => readInfo(), (i) => i.audio === "idle" && i.hl === null && i.errorText === "", 1500, "emoji fresh suffix cleared");
      const buffers = await buffersSince(mark.buffers);
      const samples = await samplesSince(mark.samples);
      const audio = audioSummary(buffers);
      const freshTexts = synthTextsSince(em);
      const episodes = highlightEpisodes(samples);
      const editorValue = await evalPage("document.getElementById('textInput').value");
      expectEqual(freshTexts, ["Echo."], "fresh suffix segments after emoji");
      expect(Math.abs(audio.nonzeroSeconds - 1.2) < 0.03, `fresh suffix nonzero audio: ${audio.nonzeroSeconds.toFixed(3)} s, expected ~1.2 s`);
      expect(episodes.length === 1 && episodes[0].start === 9 && episodes[0].end === 14 && episodes[0].text === "Echo.",
        `emoji fresh suffix highlight: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(editorValue === text, "editor text was changed: " + JSON.stringify(editorValue));
      return { detail: `preparedFile=${prep.fileId}; prepareSegments=${JSON.stringify(prep.prepareTexts)}; cursorUtf16=${cursor}; freshSuffix=${JSON.stringify(freshTexts)}; highlight=${episodes.map((e) => `${e.start}-${e.end}`).join(",")} (${episodes[0].text}); audio=${audio.nonzeroSeconds.toFixed(2)}s` };
    });

    // ---- Cross-feature: mid-sentence start with prepared file (fresh suffix) ---------
    await runScenario("start_mid_sentence_fresh", "Mid-sentence start synthesizes fresh suffix and keeps prepared file playable", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const text = "Alpha Beta. Gamma Delta.";
      const cursor = text.indexOf("Beta.") + 2; // inside "Beta": Be|ta
      expect(cursor === 8, "unexpected mid-word UTF-16 index: " + cursor);
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      expectEqual(prep.prepareTexts, ["Alpha Beta. Gamma Delta."], "prepare paragraph segments");
      await setEditorText(text, cursor, cursor);
      await sleep(80);
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn, { requireEnabled: true });
      await waitPlaybackCycle(mark, 15000, { label: "mid-sentence fresh" });
      await pollUntil(async () => readInfo(), (i) => i.audio === "idle" && i.hl === null && i.errorText === "", 1500, "mid-sentence fresh cleared");
      const buffers = await buffersSince(mark.buffers);
      const samples = await samplesSince(mark.samples);
      const audio = audioSummary(buffers);
      const freshTexts = synthTextsSince(em);
      const freshEps = highlightEpisodes(samples);
      const editorValue = await evalPage("document.getElementById('textInput').value");
      const expectedFresh = [[8, 11, "ta."], [12, 24, "Gamma Delta."]];
      expectEqual(freshTexts, ["ta.", "Gamma Delta."], "fresh suffix segments");
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.05, `fresh suffix nonzero audio: ${audio.nonzeroSeconds.toFixed(3)} s, expected ~2.4 s`);
      expect(freshEps.length === expectedFresh.length && expectedFresh.every((e, i) =>
        freshEps[i].start === e[0] && freshEps[i].end === e[1] && freshEps[i].text === e[2]),
        `fresh suffix highlights: got ${JSON.stringify(freshEps.map((e) => [e.start, e.end, e.text]))}`);
      expect(editorValue === text, "editor text was changed: " + JSON.stringify(editorValue));

      // The prepared file stays in Files and plays without touching the engine.
      const filesBeforePlay = (await apiFiles()).map((f) => f.id);
      expect(filesBeforePlay.includes(prep.fileId), "prepared file missing from /api/files: " + JSON.stringify(filesBeforePlay));
      const mediaStart = await mediaMark();
      const replayEngineMark = engineMark();
      await playFileViaFilesTab(prep.fileId);
      const finished = await waitFileAudioFinished(mediaStart, 15000);
      const replayEvents = eventsSince(replayEngineMark);
      const replayTexts = replayEvents.filter((e) => e.type === "synthesize").map((e) => e.text);
      const replayLoads = replayEvents.filter((e) => e.type === "load").length;
      const editorAfterFile = await evalPage("document.getElementById('textInput').value");
      expect(replayTexts.length === 0 && replayLoads === 0, `prepared file playback touched engine: synthesize=${JSON.stringify(replayTexts)} loads=${replayLoads}`);
      expectNativeFilePlay(finished.media.plays, prep.fileId, "start_mid_sentence_fresh");
      expect(finished.media.events.some((e) => e.type === "ended"),
        "prepared file did not play and end: " + JSON.stringify(finished.media));
      expect(!finished.media.events.some((e) => e.type === "error" || e.type === "play-rejected"),
        "prepared file audio errors: " + JSON.stringify(finished.media.events));
      expect(finished.info.errorText === "", "prepared file playback error banner: " + JSON.stringify(finished.info.errorText));
      expect(editorAfterFile === text, "editor text changed during file playback: " + JSON.stringify(editorAfterFile));
      expect(finished.info.hl === null, "unexpected editor highlight during file playback: " + JSON.stringify(finished.info.hl));
      return { detail: `preparedFile=${prep.fileId}; freshSuffix=${JSON.stringify(freshTexts)} highlights=${freshEps.map((e) => `${e.start}-${e.end}`).join(" -> ")} audio=${audio.nonzeroSeconds.toFixed(2)}s; filePlayEngineCalls=0 directMediaUrl=true mediaEnded=true errorBanner=none` };
    });

    // ---- Cross-feature: Stop + immediate restart with delayed old audio/next ----------
    await runScenario("stop_restart_stale_next", "Stop and immediate restart ignore a delayed stale audio/next", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await setEditorText("Alt. Alt. Alt.", 0, 0);
      await waitSpeakEnabled();
      expect(await armFetchGate(), "fetch gate missing from page instrumentation");
      const oldMark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      const held = await pollUntil(async () => {
        const info = await readInfo();
        return { gate: await fetchGateState(), info, newBuffers: info.bufferCount - oldMark.buffers };
      }, (v) => v.gate.hasResponse && v.newBuffers > 0, 8000, "old second audio/next held");
      const oldUtterance = held.gate.utterance;
      expect(oldUtterance, "fetch gate did not capture the old utterance id: " + JSON.stringify(held.gate));
      expect(held.info.audio === "playing", "old playback not active before Stop: " + JSON.stringify(held.info));
      const stopBefore = await readInfo();
      await clickSelector(SELECTORS.stopBtn, { requireEnabled: true });
      await pollUntil(async () => ({ state: await apiState(), info: await readInfo() }),
        (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.stopDisabled === true && v.info.speakDisabled === false,
        8000, "old utterance stopped before restart");
      const gateAfterStop = await fetchGateState();
      expect(gateAfterStop.hasResponse && gateAfterStop.resolved === false, "held old response resolved or missing after Stop: " + JSON.stringify(gateAfterStop));

      await setEditorText("Neustart. Klar.", 0, 0);
      await waitSpeakEnabled();
      const newMark = await marks();
      const newEngine = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      const started = await pollUntil(async () => ({
        info: await readInfo(), gate: await fetchGateState(), eps: highlightEpisodes(await samplesSince(newMark.samples)),
      }), (v) => v.info.bufferCount > newMark.buffers && v.info.audio === "playing"
        && v.eps.some((e) => e.start === 0 && e.end === 9 && e.text === "Neustart."), 8000, "new playback started");
      expect(started.info.audio === "playing", "new playback ended before stale response release: " + JSON.stringify(started.info));
      expect(started.gate.resolved === false, "old response resolved before release");
      const released = await evalPage("window.__smoke.releaseHeld()");
      expect(released === true, "could not release held old audio/next");
      await pollUntil(async () => await fetchGateState(), (g) => g.resolved === true, 3000, "held old response released");
      await sleep(140);
      const during = await readInfo();
      expect(during.errorText === "", "error after stale audio/next arrived: " + during.errorText);
      expect(during.audio === "playing", "stale audio/next stopped the new playback: " + JSON.stringify(during));
      await waitPlaybackCycle(newMark, 20000, { label: "restart after stale" });
      const buffers = await buffersSince(newMark.buffers);
      const samples = await samplesSince(newMark.samples);
      const texts = synthTextsSince(newEngine);
      const audio = audioSummary(buffers);
      const episodes = highlightEpisodes(samples);
      const expectedEps = [[0, 9, "Neustart."], [10, 15, "Klar."]];
      expectEqual(texts, ["Neustart.", "Klar."], "new utterance segments");
      expect(episodes.length === expectedEps.length && expectedEps.every((e, i) =>
        episodes[i].start === e[0] && episodes[i].end === e[1] && episodes[i].text === e[2]),
        `new playback highlights: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.05, `new playback nonzero audio: ${audio.nonzeroSeconds.toFixed(3)} s, expected ~2.4 s (stale chunk must not be scheduled)`);
      expect(audio.zeroFrames === 0, `unexpected silence frames in new playback: ${audio.zeroFrames}`);
      const final = await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.hl === null && v.info.errorText === "", 4000, "restart final idle");
      return { detail: `old utterance=${oldUtterance}; stopped before=${stopBefore.audio}; stale chunk released while new playback=${during.audio}; new segments=${JSON.stringify(texts)}; new audio=${audio.nonzeroSeconds.toFixed(2)}s; highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")}` };
    });

    // ---- Regression 11: Stop/restart vs delayed /api/speak response -------------------
    await runScenario("stale_speak_stop_restart", "Stop before a delayed /api/speak response ignores the stale reply and keeps restarted playback", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await setEditorText("Alt. Alt. Alt.", 0, 0);
      await waitSpeakEnabled();
      expect(await holdResponse("/api/speak", "POST"), "response hold unavailable");
      let mark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => ({ gate: await responseGateState(), info: await readInfo() }),
        (v) => v.gate.held && v.gate.status >= 200, 6000, "delayed speak response held");
      await pollUntil(() => readInfo(), (i) => i.stopDisabled === false, 6000, "stop enabled while response held");
      let calls = await apiSince(mark);
      const oldSpeak = calls.find((c) => c.path === "/api/speak");
      expect(oldSpeak && oldSpeak.body && /^[0-9a-f]{32}$/.test(oldSpeak.body.request_id),
        "speak request_id invalid: " + JSON.stringify(oldSpeak));
      expect(/^[0-9a-f]{32}$/.test(oldSpeak.session || ""), "speak session header invalid: " + JSON.stringify(oldSpeak));
      await clickSelector(SELECTORS.stopBtn, { requireEnabled: true });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.stopDisabled === true && v.info.speakDisabled === false,
        8000, "stopped idle before release");
      calls = await apiSince(mark);
      const stopOld = calls.find((c) => c.path === "/api/stop");
      expect(stopOld && stopOld.body && stopOld.body.request_id === oldSpeak.body.request_id,
        "manual stop not scoped to request_id: " + JSON.stringify(stopOld));
      expectEqual(stopOld.session, oldSpeak.session, "manual stop session");
      const releaseMark = await marks();
      expect(await releaseResponseHold(), "could not release held speak response");
      await sleep(500);
      const releaseTransitions = await transitionsSince(releaseMark);
      expect(!releaseTransitions.some((t) => t.audio === "playing"),
        "stale speak response restarted local playback after Stop: " + JSON.stringify(releaseTransitions));
      const afterReleaseCalls = await apiSince(releaseMark);
      expect(!afterReleaseCalls.some((c) => c.path === "/api/audio/next"),
        "stale speak response fetched audio after Stop");

      // Stop and restart before a second delayed response is released.
      await setEditorText("Alt. Alt. Alt.", 0, 0);
      await waitSpeakEnabled();
      expect(await holdResponse("/api/speak", "POST"), "second response hold unavailable");
      const mark2 = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => ({ gate: await responseGateState(), info: await readInfo() }),
        (v) => v.gate.held && v.gate.status >= 200 && v.info.stopDisabled === false, 6000, "second delayed speak held");
      const calls2 = await apiSince(mark2);
      const oldSpeak2 = calls2.find((c) => c.path === "/api/speak");
      expect(oldSpeak2 && oldSpeak2.body && /^[0-9a-f]{32}$/.test(oldSpeak2.body.request_id),
        "second speak request_id invalid: " + JSON.stringify(oldSpeak2));
      expect(oldSpeak2.body.request_id !== oldSpeak.body.request_id, "request_id reused");
      await clickSelector(SELECTORS.stopBtn, { requireEnabled: true });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.stopDisabled === true,
        8000, "second stop idle");

      await setEditorText("Frisch. Klar.", 0, 0);
      await waitSpeakEnabled();
      const newMark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      const started = await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.info.bufferCount > newMark.buffers && v.info.audio === "playing" && v.info.hl !== null,
        10000, "restarted playback running");
      expect(started.info.hl && started.info.hl.text === "Frisch.",
        "new highlight missing: " + JSON.stringify(started.info.hl));
      const staleStop = await evalPage(`(async () => {
        const res = await fetch('/api/stop', { method: 'POST',
          headers: { 'X-App-Token': ${JSON.stringify(TOKEN)}, 'X-Chapter-Session': ${JSON.stringify(oldSpeak2.session)}, 'Content-Type': 'application/json' },
          body: JSON.stringify({ request_id: ${JSON.stringify(oldSpeak2.body.request_id)} }) });
        let payload = null; try { payload = await res.json(); } catch (_) {}
        return { status: res.status, payload };
      })()`);
      expect(staleStop.status === 200 && staleStop.payload && staleStop.payload.accepted === false,
        "stale scoped stop was not a no-op: " + JSON.stringify(staleStop));
      expect((await apiState()).state === "playing", "stale scoped stop stopped the new server job");
      const release2Mark = await marks();
      expect(await releaseResponseHold(), "could not release second held response");
      await sleep(700);
      const stillPlaying = await readInfo();
      expect(stillPlaying.audio === "playing" && stillPlaying.errorText === "",
        "old speak response interrupted restarted playback: " + JSON.stringify(stillPlaying));
      expect((await apiState()).state === "playing", "old speak response ended restarted server job");
      await waitPlaybackCycle(newMark, 15000, { label: "restarted after stale speak" });
      const texts = synthTextsSince(em);
      const episodes = highlightEpisodes(await samplesSince(newMark.samples));
      const audio = audioSummary(await buffersSince(newMark.buffers));
      expectEqual(texts, ["Frisch.", "Klar."], "restarted segments");
      expect(episodes.some((e) => e.start === 0 && e.end === 7 && e.text === "Frisch.")
        && episodes.some((e) => e.start === 8 && e.end === 13 && e.text === "Klar."),
        "restarted highlights: " + JSON.stringify(episodes.map((e) => [e.start, e.end, e.text])));
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.05, `restarted audio=${audio.nonzeroSeconds.toFixed(3)}, expected ~2.4`);
      return { detail: `oldRequest=${oldSpeak.body.request_id}; stopScoped=${stopOld.body.request_id === oldSpeak.body.request_id}; staleStopNoop=${JSON.stringify(staleStop.payload)}; restartedSegments=${JSON.stringify(texts)}; audio=${audio.nonzeroSeconds.toFixed(2)}s; highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")}` };
    });

    // ---- Regression 11/20: leaving Files tab before delayed stop / audio start ------
    await runScenario("stale_replay_stop", "Leaving Files tab before a delayed stop request ignores the stale file playback", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const text = "Replay alt. Replay zwei.";
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      await clickSelector(SELECTORS.speakBtn, { requireEnabled: true });
      await pollUntil(async () => {
        const info = await readInfo();
        return { audio: info.audio, hl: info.hl, errorText: info.errorText };
      }, (v) => v.audio === "playing" && v.hl !== null && v.errorText === "", 8000, "read playback active before Files play");
      await clickSelector("#tabBtnFiles", { requireEnabled: false });
      await waitFilesRow(prep.fileId);
      await sleep(100);
      const mark = await marks();
      const mediaStart = await mediaMark();
      expect(await holdResponse("/api/stop", "POST"), "stop response hold unavailable");
      await clickFileAction(prep.fileId, "play");
      await pollUntil(async () => ({ gate: await responseGateState(), calls: await apiSince(mark) }),
        (v) => v.gate.held && v.gate.status >= 200
          && v.calls.some((c) => c.path === "/api/stop" && c.method === "POST"), 8000, "delayed file-play stop response held");
      const calls = await apiSince(mark);
      expect(!calls.some((c) => c.path === "/api/files/audio"),
        "file playback used fetch for audio instead of direct media URL: " + JSON.stringify(calls));
      await clickSelector("#tabBtnRead", { requireEnabled: false });
      await sleep(120);
      const releaseMark = await mediaMark();
      expect(await releaseResponseHold(), "could not release held stop response");
      await sleep(650);
      const mediaAfter = await mediaSince(mediaStart);
      const mediaReleased = await mediaSince(releaseMark);
      const infoAfter = await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.errorText === "", 4000, "idle after stale file playback");
      expect(mediaAfter.plays.length === 0 && mediaReleased.plays.length === 0,
        "stale file playback created/played audio after leaving Files tab: " + JSON.stringify({ mediaAfter: mediaAfter.plays, mediaReleased: mediaReleased.plays }));
      expect(infoAfter.info.errorText === "", "stale file playback showed error banner: " + JSON.stringify(infoAfter.info.errorText));
      return { detail: `file=${prep.fileId}; delayedStopHeld=true; leftFilesTab=true; mediaPlaysAfterLeave=0; errorBanner=none` };
    });

    // ---- Regression 11/12: unrelated tab pagehide + manual global stop ------------------
    await runScenario("unrelated_tab_pagehide_keeps_playback", "Closing or reloading a non-playing tab keeps playback; manual empty stop still stops globally", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await setEditorText(Array(14).fill("Echo.").join(" "), 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => {
        const info = await readInfo();
        return { ...info, newBuffers: info.bufferCount - mark.buffers };
      }, (v) => v.newBuffers > 0 && v.audio === "playing" && v.hl !== null, 8000, "two-tab owner playback start");
      const auxState = async (sid) => await evalIn(sid, `(() => {
        const b = document.getElementById('stopBtn');
        const banner = document.getElementById('errorBanner');
        return { stopDisabled: b ? !!b.disabled : true, audio: document.documentElement.dataset.audio || '',
          errorText: banner && !banner.hidden ? (document.getElementById('errorText') || {}).textContent || 'error' : '' };
      })()`);

      const tabB = await openAuxTab();
      await pollUntil(() => auxState(tabB.sid), (v) => v.stopDisabled === false, 6000, "tab B sees shared playing", 80);
      await closeAuxTab(tabB.targetId);
      await sleep(500);
      let infoA = await readInfo();
      let stateNow = await apiState();
      expect(infoA.audio === "playing" && stateNow.state === "playing",
        "closing background tab stopped owner playback: " + JSON.stringify({ audio: infoA.audio, state: stateNow.state }));

      const tabB2 = await openAuxTab();
      await pollUntil(() => auxState(tabB2.sid), (v) => v.stopDisabled === false, 6000, "tab B2 sees shared playing", 80);
      await cdp.send("Page.reload", { ignoreCache: true }, tabB2.sid);
      await sleep(700);
      infoA = await readInfo();
      stateNow = await apiState();
      expect(infoA.audio === "playing" && stateNow.state === "playing",
        "reloading background tab stopped owner playback: " + JSON.stringify({ audio: infoA.audio, state: stateNow.state }));
      await closeAuxTab(tabB2.targetId);

      const tabB3 = await openAuxTab();
      await pollUntil(() => auxState(tabB3.sid), (v) => v.stopDisabled === false, 6000, "tab B3 sees shared playing", 80);
      await clickSelector(SELECTORS.stopBtn, { requireEnabled: true, sid: tabB3.sid });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "idle" && v.info.audio === "idle" && v.info.stopDisabled === true,
        8000, "manual stop from unrelated tab stops owner");
      const b3Calls = await evalIn(tabB3.sid, "window.__smoke.apiLog.slice()");
      const b3Stop = b3Calls.find((c) => c.path === "/api/stop");
      expect(b3Stop && b3Stop.body && !Object.prototype.hasOwnProperty.call(b3Stop.body, "request_id"),
        "manual Stop in unrelated tab was not the global empty stop: " + JSON.stringify(b3Stop));
      await closeAuxTab(tabB3.targetId);
      return { detail: "background tab close and reload kept owner playing; manual Stop from unrelated tab sent global empty body and stopped owner" };
    });

    // ---- Regression 12/13: pagehide pending speak and active prepare -------------------
    await runScenario("pending_speak_pagehide_scoped_stop", "Reload during pending /api/speak sends keepalive stop with request_id and session", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await setEditorText("Ausstehend. Satz.", 0, 0);
      await waitSpeakEnabled();
      expect(await holdResponse("/api/speak", "POST"), "pending speak hold unavailable");
      const mark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => ({ gate: await responseGateState(), info: await readInfo() }),
        (v) => v.gate.held && v.gate.status >= 200 && v.info.stopDisabled === false, 6000, "pending speak held");
      const calls = await apiSince(mark);
      const speakCall = calls.find((c) => c.path === "/api/speak");
      expect(speakCall && speakCall.body && /^[0-9a-f]{32}$/.test(speakCall.body.request_id),
        "pending speak request_id missing: " + JSON.stringify(speakCall));
      await evalPage("sessionStorage.removeItem('realtts-smoke-last-stop'); true");
      await cdp.send("Page.reload", { ignoreCache: true }, sessionId);
      await waitPageReady();
      const lastStop = await evalPage("(() => { try { return JSON.parse(sessionStorage.getItem('realtts-smoke-last-stop') || 'null'); } catch (_) { return null; } })()");
      expect(lastStop && lastStop.body && lastStop.body.request_id === speakCall.body.request_id,
        "pagehide did not send pending speak request_id: " + JSON.stringify({ lastStop, speak: speakCall }));
      expectEqual(lastStop.session, speakCall.session, "pending speak pagehide session");
      const info = await readInfo();
      const state = await apiState();
      expect(state.state === "idle" && info.errorText === "",
        "reloaded page not idle after pending speak pagehide stop: " + JSON.stringify({ state: state.state, error: info.errorText }));
      return { detail: `pendingSpeak=${speakCall.body.request_id}; pagehideStopMatched=true; reloadedIdle=true` };
    });

    await runScenario("active_speak_pagehide_scoped_stop", "Reload during own active playback sends keepalive stop with request_id and leaves server idle", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await setEditorText("Aktiv. Test.", 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      await clickSelector(SELECTORS.speakBtn);
      await pollUntil(async () => {
        const info = await readInfo();
        return { ...info, newBuffers: info.bufferCount - mark.buffers };
      }, (v) => v.newBuffers > 0 && v.audio === "playing" && v.hl !== null, 8000, "active speak playback");
      const calls = await apiSince(mark);
      const speakCall = calls.find((c) => c.path === "/api/speak");
      expect(speakCall && speakCall.body && /^[0-9a-f]{32}$/.test(speakCall.body.request_id),
        "active speak request_id missing: " + JSON.stringify(speakCall));
      await evalPage("sessionStorage.removeItem('realtts-smoke-last-stop'); true");
      await cdp.send("Page.reload", { ignoreCache: true }, sessionId);
      await waitPageReady();
      const lastStop = await evalPage("(() => { try { return JSON.parse(sessionStorage.getItem('realtts-smoke-last-stop') || 'null'); } catch (_) { return null; } })()");
      expect(lastStop && lastStop.body && lastStop.body.request_id === speakCall.body.request_id,
        "pagehide did not stop active own speak request_id: " + JSON.stringify({ lastStop, speak: speakCall }));
      expectEqual(lastStop.session, speakCall.session, "active speak pagehide session");
      const state = await apiState();
      expect(state.state === "idle", "reload during own active playback left server " + state.state);
      return { detail: `activeSpeak=${speakCall.body.request_id}; pagehideStopMatched=true; reloadedIdle=true` };
    });

    await runScenario("prepare_heartbeat_reload_cancel", "Own prepare keeps heartbeat GET /api/chapters; reload cancels via scoped pagehide stop", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const heartbeatText = Array.from({ length: 60 }, (_, i) => `Satz ${i + 1} für den Herzschlag.`).join(" ");
      await setEditorText(heartbeatText, 0, 0);
      await waitSpeakEnabled();
      const hbMark = await marks();
      await clickSelector("#prepareBtn", { requireEnabled: true, timeout: 8000 });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "loading" && (/vorber|prepar|render/i.test(v.info.statusText) || /vorber|prepar|render/i.test(v.info.prepareText)),
        8000, "long prepare rendering");
      await pollUntil(async () => ({ calls: await apiSince(hbMark), state: await apiState() }),
        (v) => v.calls.some((c) => c.path === "/api/chapters"), 9000, "heartbeat GET /api/chapters during prepare");
      const doneInfo = await pollUntil(async () => ({ info: await readInfo(), state: await apiState(), files: await apiFiles() }),
        (v) => v.state.state === "idle" && v.info.errorText === "" && v.files.length >= 1,
        30000, "heartbeat prepare completed");
      const hbCalls = await apiSince(hbMark);
      const prepareCall = hbCalls.find((c) => c.path === "/api/prepare");
      expect(prepareCall && prepareCall.body && /^[0-9a-f]{32}$/.test(prepareCall.body.request_id),
        "heartbeat prepare request_id missing: " + JSON.stringify(prepareCall));
      expect(/^[0-9a-f]{32}$/.test(prepareCall.session || ""), "prepare session header invalid");
      const heartbeatChapters = hbCalls.filter((c) => c.path === "/api/chapters").length;
      expect(heartbeatChapters >= 1, "no heartbeat GET /api/chapters while own prepare was active");
      expect(doneInfo.files.some((f) => /^Satz 1 für den Herzschlag\./.test(f.title || "")),
        "first prepared file missing after heartbeat prepare: " + JSON.stringify(doneInfo.files.map((f) => f.title)));

      const filesBeforeCancel = (await apiFiles()).map((f) => f.id).sort();
      const reloadText = Array.from({ length: 70 }, (_, i) => `Neu ${i + 1} im Abbruchkapitel.`).join(" ");
      await setEditorText(reloadText, 0, 0);
      await waitSpeakEnabled();
      const reloadMark = await marks();
      await clickSelector("#prepareBtn", { requireEnabled: true, timeout: 8000 });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => v.state.state === "loading" && (/vorber|prepar|render/i.test(v.info.statusText) || /vorber|prepar|render/i.test(v.info.prepareText)),
        8000, "second long prepare rendering");
      const reloadCalls = await apiSince(reloadMark);
      const cancelCall = reloadCalls.find((c) => c.path === "/api/prepare");
      expect(cancelCall && cancelCall.body && /^[0-9a-f]{32}$/.test(cancelCall.body.request_id),
        "second prepare request_id missing: " + JSON.stringify(cancelCall));
      await evalPage("sessionStorage.removeItem('realtts-smoke-last-stop'); true");
      const reloadStart = Date.now();
      await cdp.send("Page.reload", { ignoreCache: true }, sessionId);
      await waitPageReady();
      const reloadMs = Date.now() - reloadStart;
      const lastStop = await evalPage("(() => { try { return JSON.parse(sessionStorage.getItem('realtts-smoke-last-stop') || 'null'); } catch (_) { return null; } })()");
      expect(lastStop && lastStop.body && lastStop.body.request_id === cancelCall.body.request_id,
        "pagehide did not cancel own prepare request_id: " + JSON.stringify({ lastStop, prepare: cancelCall }));
      expectEqual(lastStop.session, cancelCall.session, "prepare pagehide stop session");
      const infoAfter = await readInfo();
      const stateAfter = await apiState();
      expect(stateAfter.state === "idle" && infoAfter.errorText === "",
        "reload during prepare left server busy: " + JSON.stringify({ state: stateAfter.state, error: infoAfter.errorText }));
      const filesAfterList = await apiFiles();
      const filesAfter = filesAfterList.map((f) => f.id).sort();
      expectEqual(filesAfter, filesBeforeCancel, "cancelled prepare left new files behind");
      const afterTitles = filesAfterList.map((f) => f.title || "");
      expect(!afterTitles.some((title) => /^Neu 1 im Abbruchkapitel\./.test(title)),
        "cancelled prepare persisted its text: " + JSON.stringify(afterTitles));
      await clickSelector("#tabBtnFiles", { requireEnabled: false });
      const uiFiles = await pollUntil(
        () => evalPage(`Array.from(document.querySelectorAll('#fileList .file-item')).map((el) => ({ id: el.dataset.id || '', title: ((el.querySelector('.file-title') || {}).textContent || '') }))`),
        (rows) => rows.length === filesAfter.length
          && rows.map((r) => r.id).sort().join(",") === filesAfter.join(",")
          && rows.every((r) => /^\d{4}_\d{2}_\d{2}_\d{4,}(?:-\d+)?\.wav$/.test(r.title)),
        5000, "files tab after reload excludes cancelled prepare");
      expect(reloadMs < 5000, `reload during prepare took ${reloadMs} ms; orphan prepare not cancelled promptly`);
      return { detail: `heartbeatPrepare=${prepareCall.body.request_id}; heartbeatChaptersGETs=${heartbeatChapters}; reloadCancel=${cancelCall.body.request_id}; reloadIdleMs=${reloadMs}; filesAfterReload=${filesAfter.length} (no cancelled file); uiFiles=${uiFiles.length}` };
    });

    // ---- Prepared file: manual Files playback; Read aloud always synthesizes live --
    await runScenario("prepared_chapter_manual_replay_only", "Prepared file plays from Files tab without engine calls; Read aloud synthesizes live", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const text = "Kompatibel eins. Kompatibel zwei.";
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      const fileId = prep.fileId;
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      let mark = await marks();
      const mediaStart = await mediaMark();
      let em = engineMark();
      await playFileViaFilesTab(fileId);
      const fileFinished = await waitFileAudioFinished(mediaStart, 15000);
      let calls = await apiSince(mark);
      expect(!calls.some((c) => c.path === "/api/chapter-compatible"), "file playback called compatibility check");
      expect(!calls.some((c) => c.path === "/api/replay"), "file playback called /api/replay");
      expect(!fileFinished.media.events.some((e) => e.type === "error" || e.type === "play-rejected"),
        "file playback audio errors: " + JSON.stringify(fileFinished.media.events));
      expectNativeFilePlay(fileFinished.media.plays, fileId, "prepared_chapter_manual_replay_only");
      expect(fileFinished.media.events.some((e) => e.type === "ended"),
        "file playback did not end: " + JSON.stringify(fileFinished.media));
      expect(fileFinished.info.errorText === "", "file playback error banner: " + JSON.stringify(fileFinished.info.errorText));
      expectEqual(synthTextsSince(em), [], "file playback called the engine");
      expect(!calls.some((c) => c.path === "/api/files/audio"),
        "file playback used fetch instead of direct media URL: " + JSON.stringify(calls.filter((c) => c.path === "/api/files/audio")));

      // Read aloud still synthesizes live instead of replaying a prepared file.
      await ensureReadTab();
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      mark = await marks();
      em = engineMark();
      await clickSelector(SELECTORS.speakBtn, { requireEnabled: true });
      await waitPlaybackCycle(mark, 15000, { label: "live Read aloud with prepared file" });
      calls = await apiSince(mark);
      expect(!calls.some((c) => c.path === "/api/replay"), "Read aloud auto-replayed a prepared file");
      expect(!calls.some((c) => c.path === "/api/chapter-compatible"), "Read aloud called compatibility check");
      expect(calls.some((c) => c.path === "/api/speak"), "Read aloud did not call /api/speak");
      expectEqual(synthTextsSince(em), ["Kompatibel eins.", "Kompatibel zwei."], "live Read aloud segments");
      const audio = audioSummary(await buffersSince(mark.buffers));
      expect(Math.abs(audio.nonzeroSeconds - 2.4) < 0.05, `live Read aloud audio=${audio.nonzeroSeconds.toFixed(3)}, expected ~2.4`);
      return { detail: `preparedFile=${fileId}; filePlayEngineCalls=0; directMediaUrl=true; fileAudioEnded=true; readAloudLiveSegments=2; compatibilityCalls=0` };
    });

    // ---- Real prepared WAV playback under CSP -----------------------------------------
    await runScenario("files_play_real_wav", "Files tab plays a real prepared WAV via direct media URL under CSP without errors", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      const text = "Datei eins. Datei zwei.";
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const prep = await prepareChapterViaButton();
      expectEqual(prep.prepareTexts, ["Datei eins. Datei zwei."], "prepare segments for real WAV");
      const mediaStart = await mediaMark();
      const mark = await marks();
      const em = engineMark();
      await playFileViaFilesTab(prep.fileId);
      const finished = await waitFileAudioFinished(mediaStart, 20000);
      const plays = finished.media.plays;
      const events = finished.media.events;
      const audioGet = (await apiSince(mark)).find((c) => c.path === "/api/files/audio");
      const ended = events.find((e) => e.type === "ended") || {};
      expectNativeFilePlay(plays, prep.fileId, "files_play_real_wav");
      expect(events.some((e) => e.type === "playing") && events.some((e) => e.type === "ended"),
        "real WAV did not emit playing/ended: " + JSON.stringify(events));
      expect(!events.some((e) => e.type === "error" || e.type === "play-rejected"),
        "real WAV playback error under CSP: " + JSON.stringify(events));
      expect(finished.info.errorText === "", "real WAV playback showed error banner: " + JSON.stringify(finished.info.errorText));
      expect(Number.isFinite(Number(ended.duration)) && Number(ended.duration) > 1.0,
        "real WAV duration invalid: " + JSON.stringify(ended));
      expect(!audioGet, "real WAV playback used fetch instead of direct media URL: " + JSON.stringify(audioGet));
      expectEqual(synthTextsSince(em), [], "real WAV playback called the engine");
      return { detail: `file=${prep.fileId}; title="${prep.file.title}"; directMediaUrl=true; playing/ended observed; duration=${Number(ended.duration).toFixed(2)}s; errorBanner=none` };
    });

    // ---- Files tab (mocked API) -------------------------------------------------------
    await runScenario("files_mock_api", "Playback-mode switch is gone; Files tab lists, plays, downloads and deletes via mocked API", async () => {
      await ensureReadTab();
      const noModeUi = await evalPage(`(() => ({
        modeSelect: document.getElementById('modeSelect') === null,
        modeToggle: document.getElementById('modeToggle') === null,
        switches: document.querySelectorAll('[role="switch"]').length,
      }))()`);
      expect(noModeUi.modeSelect && noModeUi.modeToggle && noModeUi.switches === 0,
        "legacy playback mode controls still present: " + JSON.stringify(noModeUi));

      const mockSetup = await evalPage(`(() => {
        const SMOKE_TOKEN = ${JSON.stringify(TOKEN)};
        const mediaRecord = (raw) => {
          const out = { path: '', id: '', download: '', hasToken: false, tokenMatch: false, isBlob: /^blob:/.test(String(raw || '')), search: '' };
          try {
            const parsed = new URL(String(raw || ''), location.href);
            out.path = parsed.pathname;
            out.id = parsed.searchParams.get('id') || '';
            out.download = parsed.searchParams.get('download') || '';
            out.hasToken = parsed.searchParams.has('token');
            out.tokenMatch = parsed.searchParams.get('token') === SMOKE_TOKEN;
            out.search = parsed.search.replace(/([?&]token=)[^&]*/i, '$1REDACTED');
          } catch (_) {}
          return out;
        };
        window.__filesMock = { files: [{ id: 'f1', filename: '2026_01_02_0042.wav', title: 'Mein Kapitel', preview: 'Vorschau text', created_at: '2026-01-02T03:04:05Z', duration_seconds: 12.5, size_bytes: 2048 }], calls: [], confirmText: '', played: null };
        window.__smokeOrigFilesFetch = window.fetch;
        window.fetch = function (input, init) {
          const raw = typeof input === 'string' ? input : (input && input.url) || '';
          let url;
          try { url = new URL(raw, location.href); } catch (_) { return window.__smokeOrigFilesFetch.apply(this, arguments); }
          const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
          const headers = (init && init.headers) || {};
          const token = headers['X-App-Token'] || headers['x-app-token'] || '';
          if (url.pathname === '/api/files' && method === 'GET') {
            window.__filesMock.calls.push({ path: url.pathname, search: url.search, token: !!token });
            return Promise.resolve(new Response(JSON.stringify({ ok: true, files: window.__filesMock.files }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
          }
          if (url.pathname === '/api/files/audio' && method === 'GET') {
            window.__filesMock.calls.push({ path: url.pathname, search: url.search, token: !!token });
            return Promise.resolve(new Response('unexpected fetch', { status: 500 }));
          }
          if (url.pathname === '/api/files/delete' && method === 'POST') {
            let body = null;
            try { body = JSON.parse((init && init.body) || '{}'); } catch (_) {}
            window.__filesMock.calls.push({ path: url.pathname, search: url.search, token: !!token, body: body });
            window.__filesMock.files = window.__filesMock.files.filter((f) => f.id !== (body && body.file_id));
            return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
          }
          return window.__smokeOrigFilesFetch.apply(this, arguments);
        };
        window.__origAudioCtor = window.Audio;
        window.Audio = class {
          constructor(src) {
            this._src = src || '';
            this.volume = 1;
            this.paused = true;
            this.currentTime = 0;
            this.duration = 12.5;
            this.ended = false;
          }
          get src() { return this._src; }
          set src(value) { this._src = String(value || ''); }
          addEventListener() {}
          removeEventListener() {}
          removeAttribute(name) { if (name === 'src') this._src = ''; }
          load() {}
          play() { this.paused = false; window.__filesMock.played = mediaRecord(this._src); return Promise.resolve(); }
          pause() { this.paused = true; }
        };
        window.__origAnchorClick = HTMLAnchorElement.prototype.click;
        HTMLAnchorElement.prototype.click = function () {
          const rec = mediaRecord(this.href);
          window.__downloadInfo = {
            download: this.download, rel: this.rel || '',
            path: rec.path, id: rec.id, downloadParam: rec.download,
            hasToken: rec.hasToken, tokenMatch: rec.tokenMatch, isBlob: rec.isBlob, search: rec.search,
          };
        };
        window.__origConfirm = window.confirm;
        window.confirm = (msg) => { window.__filesMock.confirmText = String(msg || ''); return true; };
        return true;
      })()`);
      expect(mockSetup, "files mock setup failed");
      await clickSelector("#tabBtnFiles", { requireEnabled: false });
      await pollUntil(async () => await evalPage(`Array.from(document.querySelectorAll('#fileList .file-item')).map((el) => ({ id: el.dataset.id || '' }))`),
        (rows) => rows.length === 1, 6000, "files list rendered");
      const row = await evalPage(`(() => {
        const el = document.querySelector('#fileList .file-item');
        return { id: el.dataset.id || '', title: (el.querySelector('.file-title') || {}).textContent || '',
          preview: (el.querySelector('.file-preview') || {}).textContent || '', meta: (el.querySelector('.file-meta') || {}).textContent || '',
          buttons: Array.from(el.querySelectorAll('button')).map((b) => (b.textContent || '').trim()) };
      })()`);
      expect(row.id === "f1" && row.title === "2026_01_02_0042.wav" && /Vorschau text/.test(row.preview) && /12/.test(row.meta) && /2/.test(row.meta),
        "files row content wrong: " + JSON.stringify(row));
      expectEqual(row.buttons, ["Play", "Download", "Delete"], "files row actions");

      const clickFileButton = async (label) => {
        const ok = await evalPage(`(() => {
          const btn = Array.from(document.querySelectorAll('#fileList .file-item button')).find((b) => (b.textContent || '').trim() === ${JSON.stringify(label)});
          if (!btn) return false;
          window.__smoke.target = btn;
          return true;
        })()`);
        expect(ok, "file action button missing: " + label);
        await sleep(30);
        await dispatchClick(await evalPage("window.__smoke.targetRect()"));
      };
      await clickFileButton("Play");
      await pollUntil(async () => await evalPage("({ played: window.__filesMock.played || null, calls: window.__filesMock.calls.slice() })"),
        (v) => v.played && v.played.path === "/api/files/audio" && v.played.id === "f1" && v.played.download === ""
          && v.played.hasToken && v.played.tokenMatch && !v.played.isBlob && !v.calls.some((c) => c.path === "/api/files/audio"),
        4000, "file play direct media URL");
      await clickFileButton("Download");
      await pollUntil(async () => await evalPage("({ info: window.__downloadInfo || null, calls: window.__filesMock.calls.slice() })"),
        (v) => v.info && v.info.download === "2026_01_02_0042.wav" && v.info.path === "/api/files/audio"
          && v.info.id === "f1" && v.info.downloadParam === "1" && v.info.hasToken && v.info.tokenMatch && !v.info.isBlob
          && v.info.rel.includes("noopener") && !v.calls.some((c) => c.path === "/api/files/audio"), 4000, "file download direct anchor URL");
      await clickFileButton("Delete");
      await pollUntil(async () => await evalPage(`({
        empty: (document.querySelector('#fileList') || {}).textContent || '',
        calls: window.__filesMock.calls.slice(), confirmText: window.__filesMock.confirmText,
      })`), (v) => v.calls.some((c) => c.path === "/api/files/delete" && c.body && c.body.file_id === "f1") && /No prepared files/.test(v.empty),
      5000, "file delete + reload");
      const fileResult = await evalPage(`(() => {
        const calls = window.__filesMock.calls.slice();
        const played = window.__filesMock.played || null;
        const download = window.__downloadInfo || null;
        const info = { calls: calls.length, allToken: calls.every((c) => c.token === true),
          noTokenInFetchUrl: calls.every((c) => !/token/i.test(c.search || '')),
          noAudioFetch: calls.every((c) => c.path !== "/api/files/audio"),
          confirmText: window.__filesMock.confirmText,
          playedDirect: !!(played && played.path === "/api/files/audio" && played.tokenMatch && !played.isBlob),
          download: (download || {}).download || '',
          downloadPath: (download || {}).path || '', downloadId: (download || {}).id || '',
          downloadParam: (download || {}).downloadParam || '', downloadHasToken: !!((download || {}).hasToken && (download || {}).tokenMatch),
          downloadBlob: !!((download || {}).isBlob),
          toast: (document.getElementById('toast') || {}).textContent || '' };
        window.fetch = window.__smokeOrigFilesFetch; delete window.__smokeOrigFilesFetch;
        window.Audio = window.__origAudioCtor; delete window.__origAudioCtor;
        HTMLAnchorElement.prototype.click = window.__origAnchorClick; delete window.__origAnchorClick;
        window.confirm = window.__origConfirm; delete window.__origConfirm;
        delete window.__filesMock; delete window.__downloadInfo;
        return info;
      })()`);
      expect(fileResult.allToken, "files API calls missing X-App-Token header");
      expect(fileResult.noTokenInFetchUrl, "files fetch URL contained a token");
      expect(fileResult.noAudioFetch, "files play/download used fetch instead of direct media/anchor URL");
      expect(fileResult.playedDirect, "files Play did not use a direct /api/files/audio URL with token query: " + JSON.stringify(fileResult));
      expect(fileResult.download === "2026_01_02_0042.wav" && fileResult.downloadPath === "/api/files/audio"
        && fileResult.downloadId === "f1" && fileResult.downloadParam === "1"
        && fileResult.downloadHasToken && !fileResult.downloadBlob,
        "file download anchor URL/attributes wrong (redacted check): " + JSON.stringify({ ...fileResult, calls: undefined }));
      expect(/2026_01_02_0042\.wav/.test(fileResult.confirmText), "file delete confirmation missing filename: " + JSON.stringify(fileResult.confirmText));
      expect(/deleted/.test(fileResult.toast), "file delete toast missing: " + JSON.stringify(fileResult.toast));
      return { detail: `modeControls=none; files calls=${fileResult.calls} tokenHeader=${fileResult.allToken}; playedDirect=${fileResult.playedDirect}; downloadDirect=${fileResult.downloadParam === "1" && fileResult.downloadHasToken}; confirm="${fileResult.confirmText}"; toast="${fileResult.toast}"` };
    });

    // ---- Files player controls (mocked audio) -----------------------------------------
    await runScenario("files_player_controls_mock", "Files player bar offers seek, pause/resume, stop and volume with mocked audio", async () => {
      await ensureReadTab();
      const setup = await evalPage(`(() => {
        const SMOKE_TOKEN = ${JSON.stringify(TOKEN)};
        const mediaRecord = (raw) => {
          const out = { path: '', id: '', download: '', hasToken: false, tokenMatch: false, isBlob: /^blob:/.test(String(raw || '')), search: '' };
          try {
            const parsed = new URL(String(raw || ''), location.href);
            out.path = parsed.pathname;
            out.id = parsed.searchParams.get('id') || '';
            out.download = parsed.searchParams.get('download') || '';
            out.hasToken = parsed.searchParams.has('token');
            out.tokenMatch = parsed.searchParams.get('token') === SMOKE_TOKEN;
            out.search = parsed.search.replace(/([?&]token=)[^&]*/i, '$1REDACTED');
          } catch (_) {}
          return out;
        };
        window.__playerMock = {
          files: [{ id: 'p1', filename: '2026_01_02_0042.wav', title: 'Kapitel', created_at: '2026-01-02T03:04:05Z', duration_seconds: 12.5, size_bytes: 2048 }],
          plays: 0, pauses: 0, audioFetches: 0, sources: [], current: null,
        };
        window.__smokeOrigPlayerFetch = window.fetch;
        window.fetch = function (input, init) {
          const raw = typeof input === 'string' ? input : (input && input.url) || '';
          let url;
          try { url = new URL(raw, location.href); } catch (_) { return window.__smokeOrigPlayerFetch.apply(this, arguments); }
          const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
          if (url.pathname === '/api/files' && method === 'GET') {
            return Promise.resolve(new Response(JSON.stringify({ ok: true, files: window.__playerMock.files }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
          }
          if (url.pathname === '/api/files/audio' && method === 'GET') {
            window.__playerMock.audioFetches += 1;
            return Promise.resolve(new Response('unexpected fetch', { status: 500 }));
          }
          return window.__smokeOrigPlayerFetch.apply(this, arguments);
        };
        window.__origPlayerAudioCtor = window.Audio;
        window.Audio = class {
          constructor(src) {
            this._src = '';
            this.media = null;
            this.volume = 1;
            this.paused = true;
            this.currentTime = 0;
            this.duration = 12.5;
            this.ended = false;
            window.__playerMock.current = this;
            if (src) this.src = src;
          }
          get src() { return this._src; }
          set src(value) {
            this._src = String(value || '');
            if (this._src && !this.media) {
              this.media = mediaRecord(this._src);
              window.__playerMock.sources.push(this.media);
            }
          }
          addEventListener() {}
          removeEventListener() {}
          removeAttribute(name) { if (name === 'src') this._src = ''; }
          load() {}
          play() {
            this.paused = false;
            window.__playerMock.plays += 1;
            if (typeof this.onplay === 'function') this.onplay({ type: 'play' });
            return Promise.resolve();
          }
          pause() {
            this.paused = true;
            window.__playerMock.pauses += 1;
            if (typeof this.onpause === 'function') this.onpause({ type: 'pause' });
          }
        };
        return true;
      })()`);
      expect(setup, "player mock setup failed");
      const playerState = async () => await evalPage(`(() => {
        const text = (id) => { const el = document.getElementById(id); return el ? (el.textContent || '').trim() : ''; };
        const disabled = (id) => { const el = document.getElementById(id); return el ? !!el.disabled : null; };
        const attr = (id, name) => { const el = document.getElementById(id); return el ? (el.getAttribute(name) || '') : ''; };
        const value = (id) => { const el = document.getElementById(id); return el ? String(el.value) : ''; };
        const mock = window.__playerMock || {};
        const cur = mock.current || null;
        return {
          title: text('filePlayerTitle'), pauseText: text('filePauseBtn'), stopText: text('fileStopBtn'),
          pauseLabel: attr('filePauseBtn', 'aria-label'),
          pauseDisabled: disabled('filePauseBtn'), stopDisabled: disabled('fileStopBtn'), seekDisabled: disabled('fileSeek'),
          seekFocused: document.activeElement === document.getElementById('fileSeek'),
          seekValue: value('fileSeek'), seekMax: (document.getElementById('fileSeek') || {}).max || '',
          seekAria: attr('fileSeek', 'aria-valuetext'),
          cur: text('fileTimeCurrent'), total: text('fileTimeTotal'),
          volumeValue: text('fileVolumeValue'), volume: value('fileVolume'), volumeDisabled: disabled('fileVolume'),
          groupLabel: attr('filePlayer', 'aria-label'),
          audio: cur ? { volume: cur.volume, paused: cur.paused, currentTime: cur.currentTime, source: cur.media || null } : null,
          plays: mock.plays || 0, pauses: mock.pauses || 0, audioFetches: mock.audioFetches || 0,
          sources: (mock.sources || []).slice(),
        };
      })()`);
      try {
        await clickSelector("#tabBtnFiles", { requireEnabled: false });
        await waitFilesRow("p1");
        const initial = await playerState();
        expect(initial.title === "No file playing", "idle player title wrong: " + JSON.stringify(initial));
        expect(initial.pauseDisabled === true && initial.stopDisabled === true && initial.seekDisabled === true,
          "seek/pause/stop must start disabled: " + JSON.stringify(initial));
        expect(initial.volumeDisabled === false && initial.volume === "100" && initial.volumeValue === "100 %",
          "volume must start enabled at 100 %: " + JSON.stringify(initial));
        expect(initial.cur === "0:00" && initial.total === "0:00", "initial times must be 0:00: " + JSON.stringify(initial));
        expect(initial.groupLabel === "File playback", "player group aria-label wrong: " + JSON.stringify(initial.groupLabel));

        await clickFileAction("p1", "play");
        const active = await pollUntil(playerState,
          (v) => !v.pauseDisabled && !v.stopDisabled && !v.seekDisabled && /2026_01_02_0042\.wav/.test(v.title) && v.plays === 1,
          5000, "player bar active after Play");
        expect(active.pauseText === "Pause" && active.stopText === "Stop", "active player buttons wrong: " + JSON.stringify(active));
        expect(active.audio && Math.abs(active.audio.volume - 1) < 0.001, "default file volume must be 1.0: " + JSON.stringify(active));
        expect(active.total === "0:12" && active.seekMax === "12.5", "duration display/max wrong: " + JSON.stringify(active));
        expect(active.audioFetches === 0, "player used fetch for file audio: " + JSON.stringify(active));
        expect(active.sources.length === 1 && active.sources[0].path === "/api/files/audio"
          && active.sources[0].id === "p1" && active.sources[0].download === ""
          && active.sources[0].hasToken && active.sources[0].tokenMatch && !active.sources[0].isBlob,
          "player audio source is not direct /api/files/audio URL with token query: " + JSON.stringify(active.sources));

        const seekApplied = await evalPage(`(() => {
          const input = document.getElementById('fileSeek');
          input.focus();
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(input, '5');
          input.dispatchEvent(new Event('input', { bubbles: true }));
          return { value: input.value, currentTime: window.__playerMock.current.currentTime, focused: document.activeElement === input };
        })()`);
        expect(Math.abs(seekApplied.currentTime - 5) < 0.001, "seek did not set audio.currentTime: " + JSON.stringify(seekApplied));
        expect(seekApplied.focused === true, "fileSeek must stay focused after dragging: " + JSON.stringify(seekApplied));
        const seeked = await pollUntil(playerState,
          (v) => v.cur === "0:05" && v.seekAria === "0:05 / 0:12" && v.seekValue === "5" && v.seekFocused === true,
          3000, "seek time display");
        expect(seeked.cur === "0:05", "seek current time label wrong: " + JSON.stringify(seeked));

        const advanced = await evalPage(`(() => {
          const audio = window.__playerMock.current;
          const seek = document.getElementById('fileSeek');
          audio.currentTime = 7.25;
          if (typeof audio.ontimeupdate !== 'function') throw new Error('ontimeupdate handler missing on mock audio');
          audio.ontimeupdate({ type: 'timeupdate' });
          return { focused: document.activeElement === seek, value: seek.value };
        })()`);
        expect(advanced.focused === true, "fileSeek must remain focused across timeupdate: " + JSON.stringify(advanced));
        const seekedFocused = await pollUntil(playerState,
          (v) => v.cur === "0:07" && v.seekAria === "0:07 / 0:12" && v.seekValue === "7.25" && v.seekFocused === true,
          3000, "seek sync while fileSeek stays focused");
        expect(seekedFocused.seekValue === "7.25" && seekedFocused.cur === "0:07"
          && seekedFocused.seekAria === "0:07 / 0:12",
          "focused seek slider did not follow timeupdate: " + JSON.stringify(seekedFocused));

        const volumeApplied = await evalPage(`(() => {
          const input = document.getElementById('fileVolume');
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(input, '40');
          input.dispatchEvent(new Event('input', { bubbles: true }));
          return { value: input.value, volume: window.__playerMock.current.volume };
        })()`);
        expect(volumeApplied.value === "40", "volume slider value wrong: " + JSON.stringify(volumeApplied));
        expect(Math.abs(volumeApplied.volume - 0.4) < 0.001, "volume did not set audio.volume to 0.4: " + JSON.stringify(volumeApplied));
        const volState = await playerState();
        expect(volState.volumeValue === "40 %", "volume output label wrong: " + JSON.stringify(volState));

        await clickSelector("#filePauseBtn", { requireEnabled: true });
        const paused = await pollUntil(playerState,
          (v) => v.audio && v.audio.paused === true && v.pauseText === "Resume" && v.pauses === 1,
          4000, "player paused");
        expect(paused.title === "2026_01_02_0042.wav" && paused.pauseLabel === "Resume",
          "paused player state wrong: " + JSON.stringify(paused));
        expect(Math.abs(paused.audio.currentTime - 7.25) < 0.001, "pause changed playback position: " + JSON.stringify(paused));

        await clickSelector("#filePauseBtn", { requireEnabled: true });
        const resumed = await pollUntil(playerState,
          (v) => v.audio && v.audio.paused === false && v.pauseText === "Pause" && v.pauseLabel === "Pause" && v.plays === 2,
          4000, "player resumed");

        await clickSelector("#fileStopBtn", { requireEnabled: true });
        const stopped = await pollUntil(playerState,
          (v) => v.title === "No file playing" && v.pauseDisabled === true && v.stopDisabled === true
            && v.seekDisabled === true && v.sources.length >= 1 && v.pauses === 2,
          4000, "player stopped");
        expect(stopped.cur === "0:00" && stopped.total === "0:00" && stopped.seekValue === "0",
          "stopped player times/seek wrong: " + JSON.stringify(stopped));
        expect(stopped.volume === "40" && stopped.volumeValue === "40 %",
          "volume must persist after stop: " + JSON.stringify(stopped));
        expect(stopped.sources.length >= 1 && stopped.sources[0].path === "/api/files/audio"
          && stopped.sources[0].tokenMatch && !stopped.sources[0].isBlob,
          "player source was not a direct tokenised /api/files/audio URL: " + JSON.stringify(stopped.sources));

        await clickFileAction("p1", "play");
        const replay = await pollUntil(playerState,
          (v) => v.audio && !v.seekDisabled && v.sources.length === 2 && v.plays === 3,
          5000, "player replay with retained volume");
        expect(Math.abs(replay.audio.volume - 0.4) < 0.001,
          "volume must persist for a new playback: " + JSON.stringify(replay));
        expect(replay.audio.source && replay.audio.source.path === "/api/files/audio"
          && replay.audio.source.id === "p1" && replay.audio.source.tokenMatch && !replay.audio.source.isBlob,
          "replay source must be a direct tokenised /api/files/audio URL: " + JSON.stringify(replay.audio.source));
        expect(replay.audioFetches === 0, "player replay used fetch for file audio: " + JSON.stringify(replay));
        await clickSelector("#fileStopBtn", { requireEnabled: true });
        await pollUntil(playerState, (v) => v.title === "No file playing" && v.pauseDisabled === true,
          4000, "player stop after replay");
        return { detail: `initial=disabled seek/pause/stop volume=100%; seek=5s; focused timeupdate=7.25s; volume=40% (audio.volume=${volumeApplied.volume}); pause/resume=ok; stop=idle; directMediaUrl=true; audioFetches=0; volume kept across stop/replay` };
      } finally {
        await evalPage(`(() => {
          const stop = document.getElementById('fileStopBtn');
          if (stop && !stop.disabled) stop.click();
          if (window.__smokeOrigPlayerFetch) { window.fetch = window.__smokeOrigPlayerFetch; delete window.__smokeOrigPlayerFetch; }
          if (window.__origPlayerAudioCtor) { window.Audio = window.__origPlayerAudioCtor; delete window.__origPlayerAudioCtor; }
          delete window.__playerMock;
          return true;
        })()`).catch(() => {});
      }
    });

    // ---- Settings controls + theme toggle ---------------------------------------------
    await runScenario("settings_controls_and_theme", "Settings pause example/reset, buffer toggle and theme toggle persist and update UI", async () => {
      await ensureReadTab();
      await clickSelector("#tabBtnSettings", { requireEnabled: false });
      await sleep(160);
      const initial = await evalPage(`(() => {
        const themeBtn = document.getElementById('themeToggle');
        return {
          theme: document.documentElement.dataset.theme || '',
          themeLabel: themeBtn ? (themeBtn.getAttribute('aria-label') || '') : '',
          lang: (document.getElementById('uiLangSelect') || {}).value || '',
          prebuffer: !!(document.getElementById('prebufferToggle') || {}).checked,
          bufferDisabled: !!(document.getElementById('bufferSlider') || {}).disabled,
          bufferValue: ((document.getElementById('bufferValue') || {}).textContent || '').trim(),
          sentence: (document.getElementById('pauseSentence') || {}).value || '',
          line: (document.getElementById('pauseLine') || {}).value || '',
          paragraph: (document.getElementById('pauseParagraph') || {}).value || '',
          summary: ((document.getElementById('pauseSummary') || {}).textContent || '').trim(),
        };
      })()`);
      expect(initial.theme === "light" || initial.theme === "dark", "theme attribute missing: " + JSON.stringify(initial));
      expect(initial.lang === "en", "default UI language must be en before German scenario: " + JSON.stringify(initial));
      expect(initial.prebuffer === true && initial.bufferDisabled === false && initial.bufferValue === "4 s",
        "default buffer settings wrong: " + JSON.stringify(initial));
      expect(initial.sentence === "0" && initial.line === "0" && initial.paragraph === "0" && /0/.test(initial.summary),
        "default pauses wrong: " + JSON.stringify(initial));

      await clickSelector("#pauseExampleBtn", { requireEnabled: true });
      const example = await evalPage(`(() => ({
        sentence: (document.getElementById('pauseSentence') || {}).value || '',
        line: (document.getElementById('pauseLine') || {}).value || '',
        paragraph: (document.getElementById('pauseParagraph') || {}).value || '',
        summary: ((document.getElementById('pauseSummary') || {}).textContent || '').trim(),
        stored: localStorage.getItem('realtts-pauses-v1') || '',
      }))()`);
      expect(example.sentence === "0" && example.line === "100" && example.paragraph === "200" && /100/.test(example.summary),
        "pause example did not apply line 100/paragraph 200: " + JSON.stringify(example));
      await clickSelector("#pauseResetBtn", { requireEnabled: true });
      const reset = await evalPage(`(() => ({
        sentence: (document.getElementById('pauseSentence') || {}).value || '',
        line: (document.getElementById('pauseLine') || {}).value || '',
        paragraph: (document.getElementById('pauseParagraph') || {}).value || '',
      }))()`);
      expect(reset.sentence === "0" && reset.line === "0" && reset.paragraph === "0",
        "pause reset did not restore zeros: " + JSON.stringify(reset));

      await clickSelector("#prebufferToggle", { requireEnabled: false });
      const off = await pollUntil(() => evalPage(`(() => ({
        checked: !!(document.getElementById('prebufferToggle') || {}).checked,
        disabled: !!(document.getElementById('bufferSlider') || {}).disabled,
        stored: localStorage.getItem('realtts-prebuffer') || '',
        toast: ((document.getElementById('toast') || {}).textContent || '').trim(),
      }))()`), (v) => v.checked === false && v.disabled === true && v.stored === "0", 4000, "prebuffer toggled off");
      expect(/disabled/i.test(off.toast), "prebuffer off toast missing: " + JSON.stringify(off.toast));
      await clickSelector("#prebufferToggle", { requireEnabled: false });
      const on = await pollUntil(() => evalPage(`(() => ({
        checked: !!(document.getElementById('prebufferToggle') || {}).checked,
        disabled: !!(document.getElementById('bufferSlider') || {}).disabled,
        stored: localStorage.getItem('realtts-prebuffer') || '',
      }))()`), (v) => v.checked === true && v.disabled === false && v.stored === "1", 4000, "prebuffer toggled on");
      expect(on.disabled === false, "buffer slider must be enabled after prebuffer on");
      const bufferSet = await evalPage(`(() => {
        const el = document.getElementById('bufferSlider');
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(el, '8');
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return { value: el.value, label: ((document.getElementById('bufferValue') || {}).textContent || '').trim(), stored: localStorage.getItem('realtts-buffer-seconds') || '' };
      })()`);
      expect(bufferSet.value === "8" && bufferSet.label === "8 s" && bufferSet.stored === "8",
        "buffer size change not applied: " + JSON.stringify(bufferSet));
      await evalPage(`(() => {
        const el = document.getElementById('bufferSlider');
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(el, '4');
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return el.value;
      })()`);

      await clickSelector("#themeToggle", { requireEnabled: false });
      const toggled = await evalPage(`(() => {
        const btn = document.getElementById('themeToggle');
        return { theme: document.documentElement.dataset.theme || '', stored: localStorage.getItem('realtts-theme') || '', label: btn ? (btn.getAttribute('aria-label') || '') : '' };
      })()`);
      expect(toggled.theme !== initial.theme && (toggled.theme === "light" || toggled.theme === "dark")
        && toggled.stored === toggled.theme && toggled.label !== initial.themeLabel,
        "theme toggle did not switch/persist: " + JSON.stringify({ initial, toggled }));
      await clickSelector("#themeToggle", { requireEnabled: false });
      const restored = await evalPage(`(() => ({ theme: document.documentElement.dataset.theme || '', stored: localStorage.getItem('realtts-theme') || '' }))()`);
      expect(restored.theme === initial.theme && restored.stored === initial.theme,
        "theme toggle did not restore: " + JSON.stringify({ initial, restored }));
      return { detail: `pausesExample=0/100/200; pausesReset=0/0/0; prebufferToggle=on/off persisted; buffer=8s persisted; theme=${initial.theme}->${toggled.theme}->${restored.theme}` };
    });

    // ---- German localization ----------------------------------------------------------
    await runScenario("ui_german", "German labels and playback status with correct highlights", async () => {
      await ensureReadTab();
      await setPauses({ sentence: 0, line: 0, paragraph: 0 });
      await clickSelector("#tabBtnSettings", { requireEnabled: false });
      await sleep(150);
      const langResult = await evalPage(`(() => {
        const sel = document.getElementById('uiLangSelect');
        if (!sel) return null;
        const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
        setter.call(sel, 'de');
        sel.dispatchEvent(new Event('input', { bubbles: true }));
        sel.dispatchEvent(new Event('change', { bubbles: true }));
        return { value: sel.value, stored: localStorage.getItem('realtts-ui-lang'), lang: document.documentElement.lang || '' };
      })()`);
      expect(langResult && langResult.value === "de", "UI language select did not switch to de: " + JSON.stringify(langResult));
      await sleep(220);
      const labels = await evalPage(`(() => {
        const text = (id) => { const el = document.getElementById(id); return el ? (el.textContent || '').replace(/\\s+/g, ' ').trim() : ''; };
        const label = (id) => { const el = document.querySelector('label[for="' + id + '"]'); return el ? (el.textContent || '').replace(/\\s+/g, ' ').trim() : ''; };
        const aria = (id) => { const el = document.getElementById(id); return el ? (el.getAttribute('aria-label') || el.title || '') : ''; };
        return {
          speak: aria('speakBtn'), speakText: text('speakBtn'),
          oldReadHere: Array.from(document.querySelectorAll('button')).filter((b) =>
            /read\\s+from\\s+here|ab\\s+hier\\s+vorlesen/i.test((b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.title || ''))
          ).map((b) => b.id || (b.textContent || '').trim()),
          pause: aria('pauseBtn'), stop: aria('stopBtn'),
          prepare: text('prepareBtn'), pauseSummary: text('pauseSummary'),
          advancedTitle: (() => { const h = document.querySelector('#advancedPanel h3'); return h ? (h.textContent || '').replace(/\\s+/g, ' ').trim() : ''; })(),
          advancedHidden: !!document.getElementById('advancedPanel')?.hidden,
          readTab: text('tabBtnRead'), audiobookTab: text('tabBtnAudiobook'), modelsTab: text('tabBtnModels'),
          filters: Array.from(document.querySelectorAll('#tab-models .chip')).map((c) => (c.textContent || '').replace(/\\s+/g, ' ').trim()),
          sentence: label('pauseSentence'), line: label('pauseLine'), paragraph: label('pauseParagraph'),
          modeSwitches: document.querySelectorAll('#modeToggle, [role="switch"]').length,
          filesTab: text('tabBtnFiles'),
        };
      })()`);
      expect(/Vorlesen/.test(labels.speak) && labels.speakText === "", "German speak icon label missing: " + JSON.stringify(labels));
      expectEqual(labels.oldReadHere, [], "old read-from-here button must be removed");
      expect(/Stopp/.test(labels.stop) && /Rendern/.test(labels.prepare), "German stop/render labels missing: " + JSON.stringify(labels));
      expect(/Satzende/.test(labels.sentence) && /Zeilenende/.test(labels.line) && /Absatz/.test(labels.paragraph),
        "German pause labels missing: " + JSON.stringify(labels));
      expect(labels.modeSwitches === 0, "playback mode switch still present: " + JSON.stringify(labels.modeSwitches));
      expect(/Dateien/.test(labels.filesTab), "German files tab label missing: " + JSON.stringify(labels.filesTab));
      expect(/Pausen:/.test(labels.pauseSummary), "German pause summary missing: " + JSON.stringify(labels.pauseSummary));
      expect(/Erweiterte Stimm-Einstellungen/.test(labels.advancedTitle), "German advanced settings title missing: " + JSON.stringify(labels.advancedTitle));
      expect(labels.advancedHidden === true, "advancedPanel must stay hidden for fake CPU model: " + JSON.stringify(labels.advancedHidden));
      expect(labels.readTab === "Vorlesen", "German Read tab label missing: " + JSON.stringify(labels.readTab));
      expect(labels.audiobookTab === "Hörbuch", "German Audiobook tab label missing: " + JSON.stringify(labels.audiobookTab));
      expect(labels.modelsTab === "Modellbibliothek", "German Model Library tab label missing: " + JSON.stringify(labels.modelsTab));
      expectEqual(labels.filters, ["Alle", "Installiert", "CPU", "GPU", "Andere"], "German model filter labels");

      await clickSelector("#tabBtnRead", { requireEnabled: false });
      await sleep(150);
      const text = "Hallo Welt. Noch ein Satz.";
      await setEditorText(text, 0, 0);
      await waitSpeakEnabled();
      const mark = await marks();
      const em = engineMark();
      await clickSelector(SELECTORS.speakBtn);
      await waitPlaybackCycle(mark, 20000, { label: "german play" });
      const info = await pollUntil(async () => readInfo(),
        (i) => /Fertig vorgelesen/.test(i.statusText) && /Bereit/.test(i.stateText) && i.hl === null, 3000, "German finish status");
      const samples = await samplesSince(mark.samples);
      const episodes = highlightEpisodes(samples);
      const expectedEps = [[0, 11, "Hallo Welt."], [12, 26, "Noch ein Satz."]];
      expect(episodes.length === expectedEps.length && expectedEps.every((e, i) =>
        episodes[i].start === e[0] && episodes[i].end === e[1] && episodes[i].text === e[2]),
        `German playback highlights: got ${JSON.stringify(episodes.map((e) => [e.start, e.end, e.text]))}`);
      const stateTexts = [...new Set(samples.map((s) => s.stateText).filter(Boolean))];
      expect(stateTexts.some((t) => /Wiedergabe/.test(t)), "German playing state not observed: " + JSON.stringify(stateTexts));
      expectEqual(synthTextsSince(em), ["Hallo Welt.", "Noch ein Satz."], "German playback segments");
      return { detail: `labels: read="${labels.speak}" (text="${labels.speakText}", oldReadHere=${labels.oldReadHere.length}), pause="${labels.pause}", stop="${labels.stop}", prepare="${labels.prepare}", modeSwitches=${labels.modeSwitches}, files="${labels.filesTab}", pauses="${labels.sentence}"/"${labels.line}"/"${labels.paragraph}"; finish="${info.stateText}" / "${info.statusText}"; highlights=${episodes.map((e) => `${e.start}-${e.end}`).join(" -> ")}` };
    });

    // ---- Regression 15: partial download cleanup in English and German ----------------
    await runScenario("partial_download_cleanup_en_de", "Partial download leftovers can be cleaned from the UI in English and German", async () => {
      await ensureReadTab();
      const setLanguage = async (lang) => {
        await clickSelector("#tabBtnSettings", { requireEnabled: false });
        await sleep(120);
        const value = await evalPage(`(() => {
          const sel = document.getElementById('uiLangSelect');
          const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
          setter.call(sel, ${JSON.stringify(lang)});
          sel.dispatchEvent(new Event('input', { bubbles: true }));
          sel.dispatchEvent(new Event('change', { bubbles: true }));
          return sel.value;
        })()`);
        expect(value === lang, "language switch failed: " + JSON.stringify(value));
        await sleep(260);
        await clickSelector("#tabBtnModels", { requireEnabled: false });
        await sleep(160);
      };
      await setLanguage("en");
      await clickSelector(`.model-item[data-id="${PARTIAL_MODEL_ID}"]`, { requireEnabled: false, timeout: 8000 });
      await pollUntil(() => readInfo(), (i) => i.deleteHidden === false && i.deleteDisabled === false,
        6000, "partial model cleanup button enabled");
      let info = await readInfo();
      expect(info.deleteText === "Remove partial download", "English cleanup button label: " + JSON.stringify(info.deleteText));
      let state = await apiState();
      let partial = (state.models || []).find((m) => m.id === PARTIAL_MODEL_ID);
      expect(partial && !partial.installed && partial.have === 13 && partial.part_files === 1,
        "partial fixture status unexpected: " + JSON.stringify(partial));

      await setLanguage("de");
      await pollUntil(() => readInfo(), (i) => i.deleteText === "Teil-Download entfernen" && i.deleteHidden === false && i.deleteDisabled === false,
        4000, "German cleanup button label");
      info = await readInfo();
      const deLabel = info.deleteText;
      await evalPage("(() => { window.__smokeConfirmText = ''; window.confirm = (msg) => { window.__smokeConfirmText = String(msg || ''); return true; }; return true; })()");
      const mark = await marks();
      await clickSelector("#deleteBtn", { requireEnabled: true });
      await pollUntil(async () => ({ info: await readInfo(), state: await apiState() }),
        (v) => {
          const model = (v.state.models || []).find((m) => m.id === PARTIAL_MODEL_ID);
          return model && !model.installed && model.have === 0 && model.part_files === 0
            && v.info.deleteHidden === true && v.info.errorText === "";
        }, 10000, "partial cleanup complete");
      const confirmText = await evalPage("window.__smokeConfirmText");
      info = await readInfo();
      state = await apiState();
      const active = (state.models || []).find((m) => m.id === "smoke-fake-piper");
      const calls = await apiSince(mark);
      expect(/Reste/.test(confirmText), "German cleanup confirm text missing: " + JSON.stringify(confirmText));
      expect(/Teil-Download/.test(info.toastText), "German cleanup toast missing: " + JSON.stringify(info.toastText));
      expect(active && active.installed, "active model damaged by partial cleanup: " + JSON.stringify(active));
      expect(calls.some((c) => c.path === "/api/models/delete"), "cleanup delete request missing");
      return { detail: `EN label="Remove partial download"; DE label="${deLabel}"; confirm="${confirmText}"; toast="${info.toastText}"; partial have=0 partFiles=0; activeModelInstalled=${active && active.installed}` };
    });

    // ---- runtime errors ---------------------------------------------------------------
    await sleep(150);
    const injectedErrors = await evalPage("window.__smoke.errors.slice()").catch(() => []);
    syncCdpErrors();
    const allErrors = [...new Set([...injectedErrors, ...cdpState.pageErrors, ...cdpState.consoleErrors, ...cdpState.logErrors].map(String))];
    addCheck("runtime_errors", "No uncaught page/console errors", allErrors.length ? "FAIL" : "PASS",
      allErrors.length ? allErrors.slice(0, 12).join(" | ").slice(0, 1200) : "none");
  } catch (err) {
    fatal = String((err && err.stack) || err);
    addCheck("browser_harness", "Browser driver completed", "FAIL", String((err && err.message) || err));
    syncCdpErrors();
    if (fatal) console.error("[browser-smoke] fatal: " + fatal);
  } finally {
    try { if (ws) ws.close(); } catch (_) {}
    await stopChromeTree(chromeChild);
    await sleep(100);
    const result = {
      ok: checks.length > 0 && checks.every((c) => c.status !== "FAIL"),
      fatal,
      checks,
      pageErrors: cdpState.pageErrors,
      consoleErrors: cdpState.consoleErrors,
      logErrors: cdpState.logErrors,
      chrome: cdpState.version || "",
    };
    if (OUT_PATH) {
      try { fs.writeFileSync(OUT_PATH, JSON.stringify(result, null, 2), "utf8"); }
      catch (err) { console.error("[browser-smoke] could not write result: " + err.message); }
    }
    console.log("[browser-smoke] done: " + JSON.stringify({ pass: checks.filter((c) => c.status === "PASS").length, fail: checks.filter((c) => c.status === "FAIL").length, skip: checks.filter((c) => c.status === "SKIP").length }));
  }
}

main().then(() => { process.exit(0); }).catch((err) => {
  console.error("[browser-smoke] unhandled: " + ((err && err.stack) || err));
  process.exit(1);
});
