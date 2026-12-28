#!/usr/bin/env node
"use strict";
/*
 * Standalone UI smoke test for the Audiobook tab, global host thermal status, temperature
 * limit settings and Files-tab kinds. Serves the static frontend with a mocked API snapshot
 * and drives headless Chrome via --dump-dom (no backend, no network, no packages).
 * Run: node tests/audiobook_ui_smoke.js
 * Exit code 0 = PASS or SKIP (Chrome missing), 1 = FAIL.
 */
const http = require("node:http");
const os = require("node:os");
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const STATIC = path.join(__dirname, "..", "app", "web", "static");
const CHROME_CANDIDATES = [
  process.env.REALTTS_SMOKE_CHROME,
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
].filter(Boolean);
const CHROME = CHROME_CANDIDATES.find((candidate) => fs.existsSync(candidate)) || "";
if (!CHROME) {
  console.log("SKIP audiobook UI smoke: Chrome not found (set REALTTS_SMOKE_CHROME).");
  process.exit(0);
}

const mockScript = `<script>
window.__calls = [];
window.__errors = [];
window.addEventListener("error", (e) => window.__errors.push(String(e.message || e.error)));
const snapshot = {
  version: "1.5.1", boot_id: "b1", state_version: 1, state: "idle", can_stop: false, paused: false,
  active_model: "m1", loaded_model: "m1",
  settings: { volume: 0.8, speed: 1.0, temperature_limit: 87, thermal_monitoring: true },
  selection: { language: "de", voice_id: "v1", instruct: "" },
  active_model_info: {
    id: "m1", name: "Model", name_en: "Model", engine: "piper", mode: "normal",
    languages: [{ code: "de", label: "Deutsch", label_en: "German" }],
    voices: [{ id: "v1", label: "Voice 1", language: "de" }],
    instruction: { supported: false, required: false }, cloning: false, clones: [], designs: []
  },
  generation_capabilities: { m1: {}, "ffmpeg-win64": {} }, hardware: { gpu: { available: false } },
  models: [
    { id: "m1", name: "Model", name_en: "Model", installed: true, active: true, loaded: true,
      engine: "piper", category: "tts", capabilities: { gpu: false, streaming: "sentence" }, size: 100,
      languages: ["de"], language_labels: ["Deutsch"], language_labels_en: ["German"] },
    { id: "ffmpeg-win64", name: "FFmpeg (Windows x64)", name_en: "FFmpeg (Windows x64)",
      description: "FFmpeg/FFprobe für den M4B-Export von Hörbüchern; wird nur für M4B benötigt, WAV/ZIP funktioniert ohne.",
      description_en: "FFmpeg/FFprobe for M4B audiobook export; only needed for M4B, WAV/ZIP works without.",
      installed: true, active: false, loaded: false, engine: "ffmpeg", category: "other",
      capabilities: { streaming: false, speed_control: false, gpu: false, voice_cloning: false,
        instruction_control: false, voice_design: false },
      size: 119467219, languages: [], language_labels: [], language_labels_en: [],
      license: "GPL-3.0-or-later (Build von GyanD/codexffmpeg 9.1, FFmpeg 9.1)",
      license_note: "FFmpeg/FFprobe aus GyanD/codexffmpeg 9.1, GPL-3.0-or-later.",
      license_note_en: "FFmpeg/FFprobe from GyanD/codexffmpeg 9.1, GPL-3.0-or-later.",
      source: "https://github.com/FFmpeg/FFmpeg", revision: "9.1",
      requires: { gpu: false, notes: "Nur für M4B.", notes_en: "Only for M4B." } }
  ],
  audiobooks: [
    { id: "a1", title: "Buch", author: "Autor", chapters: ["Kapitel 1", "", "Kapitel 2"],
      empty_chapters: [1], state: "imported", chapter: -1, segment: 0, segments: 0, error: "" }
  ],
  thermal: { cpu: 60, gpus: { "0": 55 }, state: "ok", reason: "", limit: 87 },
  files: [
    { id: "wav1", filename: "Kapitel.wav", title: "Kapitel", size_bytes: 100, created_at: "2026-12-25T10:00:00Z" },
    { id: "zip1", filename: "Buch.zip", title: "Buch", size_bytes: 200, created_at: "2026-12-25T10:00:00Z" },
    { id: "m4b1", filename: "Buch.m4b", title: "Buch", size_bytes: 300, created_at: "2026-12-25T10:00:00Z" }
  ]
};
function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
}
window.fetch = async (url, options = {}) => {
  const method = (options.method || "GET").toUpperCase();
  const headers = options.headers || {};
  let body = options.body;
  if (body && typeof body === "string" && String(headers["Content-Type"] || "").includes("json")) {
    try { body = JSON.parse(body); } catch (e) {}
  }
  const call = { method, url: String(url), headers: { ...headers }, body };
  if (body instanceof File || body instanceof Blob) {
    call.isBlob = true; call.blobSize = body.size; call.blobName = body.name || ""; call.body = "<blob>";
  }
  window.__calls.push(call);
  if (url === "/api/state") return json(JSON.parse(JSON.stringify(snapshot)));
  if (url === "/api/settings") {
    if (body && body.temperature_limit !== undefined) {
      if (body.temperature_limit < 20 || body.temperature_limit > 120) return json({ ok: false, error: "Ungültige Temperaturgrenze." }, 400);
      snapshot.settings.temperature_limit = body.temperature_limit;
      if (snapshot.thermal) snapshot.thermal.limit = body.temperature_limit;
    }
    if (body && body.speed !== undefined) snapshot.settings.speed = body.speed;
    if (body && body.volume !== undefined) snapshot.settings.volume = body.volume;
    if (body && body.thermal_monitoring !== undefined) {
      if (window.__failThermalToggle) {
        return json({ ok: false, error: "Temperaturüberwachung konnte nicht geändert werden." }, 500);
      }
      snapshot.settings.thermal_monitoring = body.thermal_monitoring === true;
      snapshot.thermal = snapshot.settings.thermal_monitoring
        ? { cpu: 60, gpus: { "0": 55 }, state: "ok", reason: "", limit: snapshot.settings.temperature_limit }
        : { cpu: null, gpus: {}, state: "disabled", reason: "Temperaturüberwachung deaktiviert", limit: snapshot.settings.temperature_limit };
    }
    return json({ ok: true, settings: snapshot.settings });
  }
  if (url === "/api/audiobook/import") {
    window.__jobSeq = (window.__jobSeq || 1) + 1;
    const job = { id: "a" + window.__jobSeq, title: "Neu", author: "", chapters: ["K1"], empty_chapters: [],
      state: "imported", chapter: -1, segment: 0, segments: 0, error: "" };
    snapshot.audiobooks.push(job);
    return json({ ok: true, ...job });
  }
  if (url === "/api/audiobook/start") {
    const job = snapshot.audiobooks.find((j) => j.id === body.id);
    if (job) { job.state = "generating"; job.chapter = 0; job.segment = 1; job.segments = 4; }
    return json({ ok: true, ...job });
  }
  if (url === "/api/audiobook/action") {
    const job = snapshot.audiobooks.find((j) => j.id === body.id);
    if (body.action === "cancel") {
      snapshot.audiobooks = snapshot.audiobooks.filter((j) => j.id !== body.id);
      return json({ ok: true, id: body.id, state: "cancelled" });
    }
    if (job) {
      if (body.action === "pause") job.state = "paused";
      else if (body.action === "stop") {
        if (["queued", "generating", "paused", "exporting"].includes(job.state)) job.state = "stopping";
      } else if (body.action === "resume") job.state = "generating";
      else if (body.action === "retry") job.state = "generating";
    }
    return json({ ok: true, ...(job || { id: body.id, state: "cancelled" }) });
  }
  if (url === "/api/files") return json({ ok: true, files: snapshot.files });
  if (url === "/api/pronunciation") return json({ ok: true, pronunciation: [] });
  if (url === "/api/chapters") return json({ ok: true, chapters: [] });
  return json({ ok: true });
};
window.__snapshot = snapshot;
</script>`;

const testScript = `<script>
window.addEventListener("load", async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const results = [];
  const check = (name, cond, detail) => results.push({ name, ok: !!cond, detail: cond ? "" : String(detail || "") });
  try {
    for (let i = 0; i < 50 && !document.querySelector("#gpuText").textContent.includes("Piper") && !document.querySelector("#gpuText").textContent.includes("No NVIDIA"); i++) await sleep(20);
    await sleep(100);
    // Global thermal pill
    const thermalText = document.querySelector("#thermalText").textContent;
    check("thermal pill visible", !document.querySelector("#thermalPill").hidden, "hidden");
    check("thermal pill host labels", thermalText.includes("Host-CPU 60 °C") && thermalText.includes("Host-GPU 55 °C"), thermalText);
    // Audiobook tab
    document.querySelector("#tabBtnAudiobook").click();
    check("audiobook panel visible", !document.querySelector("#tab-audiobook").hidden);
    check("chapter count 3", document.querySelectorAll("#audiobookChapters input").length === 3);
    const boxes = Array.from(document.querySelectorAll("#audiobookChapters input"));
    check("empty chapter disabled+unchecked", boxes[1].disabled && !boxes[1].checked, JSON.stringify({ d: boxes[1].disabled, c: boxes[1].checked }));
    check("non-empty selected by default", boxes[0].checked && boxes[2].checked);
    check("empty badge visible", document.querySelectorAll("#audiobookChapters .badge").length === 1);
    // Voice/output settings must precede chapters; chapters stay scrollable and flexible.
    const optionsCard = document.querySelector("#audiobookDetail .audiobook-options");
    const chaptersNode = document.querySelector("#audiobookChapters");
    const chaptersHead = document.querySelector(".audiobook-section-head");
    check("voice/output section before chapters", !!optionsCard && !!chaptersHead &&
      !!(optionsCard.compareDocumentPosition(chaptersHead) & Node.DOCUMENT_POSITION_FOLLOWING) &&
      !!(optionsCard.compareDocumentPosition(chaptersNode) & Node.DOCUMENT_POSITION_FOLLOWING),
      "options must precede chapters");
    const chaptersStyle = getComputedStyle(chaptersNode);
    const chaptersSection = chaptersNode.closest(".audiobook-chapters-section");
    const chaptersSectionStyle = chaptersSection ? getComputedStyle(chaptersSection) : null;
    check("chapters list scrolls inside its section", ["auto", "scroll"].includes(chaptersStyle.overflowY),
      chaptersStyle.overflowY);
    check("chapters section is flexible", !!chaptersSectionStyle && chaptersSectionStyle.display === "flex" &&
      chaptersSectionStyle.flexDirection === "column" && Number(chaptersSectionStyle.flexGrow) >= 1,
      chaptersSectionStyle && JSON.stringify({ display: chaptersSectionStyle.display, dir: chaptersSectionStyle.flexDirection, grow: chaptersSectionStyle.flexGrow }));
    const chapterRow = chaptersNode.querySelector(".audiobook-chapter");
    if (chapterRow) {
      const extras = [];
      for (let i = 0; i < 40; i++) {
        const clone = chapterRow.cloneNode(true);
        chaptersNode.append(clone);
        extras.push(clone);
      }
      check("many chapters scroll within the chapter box",
        chaptersNode.scrollHeight > chaptersNode.clientHeight,
        JSON.stringify({ scrollHeight: chaptersNode.scrollHeight, clientHeight: chaptersNode.clientHeight }));
      for (const extra of extras) extra.remove();
    }
    check("stop button and hint hidden for imported job",
      document.querySelector("#audiobookStopBtn").hidden && document.querySelector("#audiobookStopHint").hidden);
    // select none -> start error
    document.querySelector("#audiobookSelectNoneBtn").click();
    document.querySelector("#audiobookStartBtn").click();
    check("start validation error", !document.querySelector("#audiobookStartError").hidden && document.querySelector("#audiobookStartError").textContent.length > 0);
    document.querySelector("#audiobookSelectAllBtn").click();
    check("select all skips empty", (() => { const b = Array.from(document.querySelectorAll("#audiobookChapters input")); return b[0].checked && !b[1].checked && b[2].checked; })());
    document.querySelector("#audiobookFormat").value = "m4b";
    document.querySelector("#audiobookFormat").dispatchEvent(new Event("change"));
    document.querySelector("#audiobookStartBtn").click();
    await sleep(80);
    const startCall = window.__calls.filter((c) => c.url === "/api/audiobook/start").pop();
    check("start called", !!startCall, "missing");
    check("start payload chapters", startCall && JSON.stringify(startCall.body.chapters) === "[0,2]", startCall && JSON.stringify(startCall.body));
    check("start payload format", startCall && startCall.body.format === "m4b");
    check("start payload read params", startCall && startCall.body.voice_id === "v1" && startCall.body.speed === 1 && startCall.body.volume === 0.8 && !!startCall.body.pauses_ms && !!startCall.body.generation, startCall && JSON.stringify(startCall.body));
    check("started state disables options", document.querySelector("#audiobookFormat").disabled && document.querySelector("#audiobookChapters input").disabled);
    check("status shows chapter/segment", document.querySelector("#audiobookStatusChapterPos").textContent.includes("1/3") && document.querySelector("#audiobookStatusSegment").textContent.includes("1/4"), document.querySelector("#audiobookStatus").textContent);
    check("status shows progress", document.querySelector("#audiobookStatusProgress").textContent.includes("%"), document.querySelector("#audiobookStatusProgress").textContent);
    check("pause visible", !document.querySelector("#audiobookPauseBtn").hidden && document.querySelector("#audiobookStartBtn").hidden);
    // stop button position, label and explanation
    const actionButtons = Array.from(document.querySelectorAll(".audiobook-actions button"));
    const pauseIndex = actionButtons.indexOf(document.querySelector("#audiobookPauseBtn"));
    const stopIndex = actionButtons.indexOf(document.querySelector("#audiobookStopBtn"));
    const cancelIndex = actionButtons.indexOf(document.querySelector("#audiobookCancelBtn"));
    check("stop button between pause and cancel", pauseIndex >= 0 && stopIndex > pauseIndex && stopIndex < cancelIndex,
      JSON.stringify({ pauseIndex, stopIndex, cancelIndex }));
    check("stop button label and hint", document.querySelector("#audiobookStopBtn").textContent === "Stop" &&
      !document.querySelector("#audiobookStopHint").hidden &&
      /current chunk/i.test(document.querySelector("#audiobookStopHint").textContent) &&
      /restart/i.test(document.querySelector("#audiobookStopHint").textContent),
      document.querySelector("#audiobookStopHint").textContent);
    check("stop visible while generating", !document.querySelector("#audiobookStopBtn").hidden && !document.querySelector("#audiobookCancelBtn").hidden);
    // pause/stop/resume actions
    document.querySelector("#audiobookPauseBtn").click();
    await sleep(80);
    const pauseCall = window.__calls.filter((c) => c.url === "/api/audiobook/action").pop();
    check("pause action payload", pauseCall && pauseCall.body.action === "pause" && pauseCall.body.id === "a1" && !("keep" in pauseCall.body), pauseCall && JSON.stringify(pauseCall.body));
    check("resume visible after pause", !document.querySelector("#audiobookResumeBtn").hidden && !document.querySelector("#audiobookStopBtn").hidden);
    document.querySelector("#audiobookStopBtn").click();
    await sleep(80);
    const stopCall = window.__calls.filter((c) => c.url === "/api/audiobook/action").pop();
    check("stop action payload", stopCall && stopCall.body.action === "stop" && stopCall.body.id === "a1" && !("keep" in stopCall.body), stopCall && JSON.stringify(stopCall.body));
    const stoppingLabel = document.querySelector("#audiobookStatusState").textContent;
    check("stopping state hides stop and resume", /Stopping|Wird gestoppt/.test(stoppingLabel) &&
      document.querySelector("#audiobookStopBtn").hidden && document.querySelector("#audiobookStopHint").hidden &&
      document.querySelector("#audiobookResumeBtn").hidden &&
      document.querySelector("#audiobookPauseBtn").hidden && !document.querySelector("#audiobookCancelBtn").hidden,
      JSON.stringify({ label: stoppingLabel, stop: document.querySelector("#audiobookStopBtn").hidden,
        hint: document.querySelector("#audiobookStopHint").hidden,
        resume: document.querySelector("#audiobookResumeBtn").hidden, cancel: document.querySelector("#audiobookCancelBtn").hidden }));
    window.__snapshot.audiobooks[0].state = "stopped";
    await sleep(1700);
    const stoppedLabel = document.querySelector("#audiobookStatusState").textContent;
    check("stopped state offers resume and keeps progress", /Stopped|Gestoppt/.test(stoppedLabel) &&
      !document.querySelector("#audiobookResumeBtn").hidden && document.querySelector("#audiobookStopBtn").hidden &&
      document.querySelector("#audiobookStopHint").hidden &&
      !document.querySelector("#audiobookCancelBtn").hidden && document.querySelector("#audiobookStatusProgress").textContent.includes("%"),
      JSON.stringify({ label: stoppedLabel, progress: document.querySelector("#audiobookStatusProgress").textContent,
        resume: document.querySelector("#audiobookResumeBtn").hidden, hint: document.querySelector("#audiobookStopHint").hidden }));
    document.querySelector("#audiobookResumeBtn").click();
    await sleep(80);
    const resumeCall = window.__calls.filter((c) => c.url === "/api/audiobook/action").pop();
    check("resume from stopped payload", resumeCall && resumeCall.body.action === "resume" && resumeCall.body.id === "a1" && !("keep" in resumeCall.body),
      resumeCall && JSON.stringify(resumeCall.body));
    check("pause and stop visible after resume", !document.querySelector("#audiobookPauseBtn").hidden && !document.querySelector("#audiobookStopBtn").hidden &&
      document.querySelector("#audiobookResumeBtn").hidden);
    // thermal pause state
    window.__snapshot.thermal = { cpu: 88, gpus: { "0": 80, "1": 71 }, state: "paused", reason: "Temperaturgrenze erreicht", limit: 87 };
    window.__snapshot.audiobooks[0].state = "paused";
    await sleep(1900);
    const tText = document.querySelector("#thermalText").textContent;
    check("thermal paused pill", tText.includes("Host-CPU 88 °C") && tText.includes("Host-GPU 0 80 °C") && tText.includes("Host-GPU 1 71 °C"), tText);
    check("thermal pause reason shown", !document.querySelector("#audiobookStatusPause").hidden && document.querySelector("#audiobookStatusPause").textContent.includes("Temperaturgrenze"), document.querySelector("#audiobookStatusPause").textContent);
    check("paused thermal state label", document.querySelector("#audiobookStatusState").textContent.length > 0, document.querySelector("#audiobookStatusState").textContent);
    // settings temperature limit
    document.querySelector("#tabBtnSettings").click();
    const tempInput = document.querySelector("#temperatureLimitInput");
    check("temperature input default 87", tempInput.value === "87", tempInput.value);
    check("thermal details host labels", document.querySelector("#thermalDetails").textContent.includes("Host-CPU 88 °C"), document.querySelector("#thermalDetails").textContent);
    tempInput.value = "75";
    document.querySelector("#temperatureLimitSaveBtn").click();
    await sleep(100);
    const saveCall = window.__calls.filter((c) => c.url === "/api/settings" && c.body && c.body.temperature_limit !== undefined).pop();
    check("temperature save call", saveCall && saveCall.body.temperature_limit === 75, saveCall && JSON.stringify(saveCall.body));
    check("temperature input held 75", tempInput.value === "75", tempInput.value);
    tempInput.value = "abc";
    const beforeInvalid = window.__calls.length;
    document.querySelector("#temperatureLimitSaveBtn").click();
    await sleep(30);
    check("invalid temperature rejected client-side", !document.querySelector("#temperatureError").hidden && window.__calls.length === beforeInvalid, document.querySelector("#temperatureError").textContent);
    tempInput.value = "90";
    document.querySelector("#temperatureLimitResetBtn").click();
    await sleep(100);
    const resetCall = window.__calls.filter((c) => c.url === "/api/settings" && c.body && c.body.temperature_limit !== undefined).pop();
    check("temperature reset sends 87", resetCall && resetCall.body.temperature_limit === 87, resetCall && JSON.stringify(resetCall.body));
    // temperature monitoring toggle, warning dialog and disabled status
    const toggle = document.querySelector("#thermalMonitoringToggle");
    const toggleCalls = () => window.__calls.filter((c) => c.url === "/api/settings" && c.body && c.body.thermal_monitoring !== undefined);
    const disableDialog = document.querySelector("#thermalDisableDialog");
    check("thermal toggle on by default", toggle.checked);
    const beforeToggle = toggleCalls().length;
    toggle.click();
    await sleep(30);
    check("disable opens warning dialog", disableDialog.open, String(disableDialog.open));
    check("warning mentions GPU load and liability", /GPU/.test(disableDialog.textContent) && /liability|Haftung/i.test(disableDialog.textContent), disableDialog.textContent);
    check("toggle stays on while warning open", toggle.checked);
    check("no setting saved before confirmation", toggleCalls().length === beforeToggle, String(toggleCalls().length));
    document.querySelector("#thermalDisableCancelBtn").click();
    await sleep(30);
    check("cancel closes dialog and keeps toggle on", !disableDialog.open && toggle.checked);
    check("cancel sends no thermal change", toggleCalls().length === beforeToggle, String(toggleCalls().length));
    toggle.click();
    await sleep(30);
    check("warning opens again", disableDialog.open, String(disableDialog.open));
    document.querySelector("#thermalDisableConfirmBtn").click();
    await sleep(120);
    const disableCall = toggleCalls().pop();
    check("confirm sends thermal_monitoring false", disableCall && disableCall.body.thermal_monitoring === false, disableCall && JSON.stringify(disableCall.body));
    check("toggle off after disabling", !toggle.checked);
    const disabledPill = document.querySelector("#thermalText").textContent;
    check("disabled pill label", /Temperature monitoring disabled|Temperaturüberwachung deaktiviert/.test(disabledPill), disabledPill);
    check("disabled pill is not sensor error or pause", !/Sensor error|Sensorfehler|Thermal pause|Thermische Pause|Pausiert/i.test(disabledPill), disabledPill);
    check("thermal details show disabled", /disabled|deaktiviert/i.test(document.querySelector("#thermalDetails").textContent), document.querySelector("#thermalDetails").textContent);
    toggle.click();
    await sleep(120);
    const enableCall = toggleCalls().pop();
    check("enable sends thermal_monitoring true", enableCall && enableCall.body.thermal_monitoring === true, enableCall && JSON.stringify(enableCall.body));
    check("enable does not open warning dialog", !disableDialog.open);
    check("toggle on after enabling", toggle.checked);
    check("pill back to host readings", document.querySelector("#thermalText").textContent.includes("Host-CPU 60 °C"), document.querySelector("#thermalText").textContent);
    window.__failThermalToggle = true;
    toggle.click();
    await sleep(30);
    document.querySelector("#thermalDisableConfirmBtn").click();
    await sleep(120);
    window.__failThermalToggle = false;
    check("toggle server error shown", !document.querySelector("#thermalMonitoringError").hidden && document.querySelector("#thermalMonitoringError").textContent.length > 0, document.querySelector("#thermalMonitoringError").textContent);
    check("toggle reset to on after error", toggle.checked);
    // files tab
    document.querySelector("#tabBtnFiles").click();
    await sleep(120);
    const rows = Array.from(document.querySelectorAll("#fileList .file-item"));
    check("three files listed", rows.length === 3, String(rows.length));
    const zipRow = rows.find((r) => r.dataset.id === "zip1");
    const m4bRow = rows.find((r) => r.dataset.id === "m4b1");
    const wavRow = rows.find((r) => r.dataset.id === "wav1");
    const btnTexts = (row) => Array.from(row.querySelectorAll(".file-actions button")).map((b) => b.textContent);
    check("zip has download+delete only", zipRow && btnTexts(zipRow).length === 2 && !btnTexts(zipRow).some((t) => /Play|Abspielen/i.test(t)), zipRow && JSON.stringify(btnTexts(zipRow)));
    check("zip note shown", zipRow && zipRow.textContent.toLowerCase().includes("zip"));
    check("m4b row present", !!m4bRow && btnTexts(m4bRow).some((t) => /Download|Herunterladen/i.test(t)));
    check("wav keeps three actions", wavRow && btnTexts(wavRow).length === 3, wavRow && JSON.stringify(btnTexts(wavRow)));
    check("m4b supports play in chrome", m4bRow && btnTexts(m4bRow).length === 3, m4bRow && JSON.stringify(btnTexts(m4bRow)));
    // import via file input
    document.querySelector("#tabBtnAudiobook").click();
    const input = document.querySelector("#audiobookFileInput");
    const dt = new DataTransfer();
    dt.items.add(new File(["EPUBDATA"], "Mein Buch ü.epub", { type: "application/epub+zip" }));
    input.files = dt.files;
    input.dispatchEvent(new Event("change"));
    await sleep(200);
    const imp = window.__calls.find((c) => c.url === "/api/audiobook/import");
    check("import raw body", imp && imp.isBlob && imp.blobSize === 8 && imp.blobName === "Mein Buch ü.epub", imp && JSON.stringify({ s: imp.blobSize, n: imp.blobName }));
    check("import X-Filename encoded", imp && imp.headers["X-Filename"] === encodeURIComponent("Mein Buch ü.epub"), imp && imp.headers["X-Filename"]);
    check("import token header", imp && imp.headers["X-App-Token"] === "tok", imp && imp.headers["X-App-Token"]);
    check("imported job selected", document.querySelectorAll("#audiobookList .audiobook-item").length === 2 && document.querySelector("#audiobookTitle").textContent === "Neu", document.querySelector("#audiobookTitle").textContent);
    // cancel deletes the job and its data permanently after one clear confirmation
    const realConfirm = window.confirm;
    let asks = 0;
    let confirmText = "";
    window.confirm = (message) => { asks += 1; confirmText = String(message || ""); return true; };
    const actionsBeforeCancel = window.__calls.filter((c) => c.url === "/api/audiobook/action").length;
    document.querySelector("#audiobookCancelBtn").click();
    await sleep(100);
    const cancelCalls = window.__calls.filter((c) => c.url === "/api/audiobook/action").slice(actionsBeforeCancel);
    const cancelCall = cancelCalls[cancelCalls.length - 1];
    check("cancel sends one action without keep", asks === 1 && cancelCalls.length === 1 && cancelCall &&
      cancelCall.body.action === "cancel" && cancelCall.body.id === "a2" && !("keep" in cancelCall.body),
      cancelCall && JSON.stringify({ body: cancelCall.body, asks, count: cancelCalls.length }));
    check("cancel confirmation names permanent data loss", /permanently delete|dauerhaft l/i.test(confirmText) &&
      /intermediate data|Zwischendaten/i.test(confirmText) && confirmText.includes("Neu"), confirmText);
    check("deleted job removed from list and next job selected", window.__snapshot.audiobooks.length === 1 &&
      document.querySelectorAll("#audiobookList .audiobook-item").length === 1 &&
      document.querySelector("#audiobookTitle").textContent === "Buch",
      document.querySelector("#audiobookTitle").textContent);
    check("actions follow loaded job after deletion", !document.querySelector("#audiobookResumeBtn").hidden &&
      !document.querySelector("#audiobookStopBtn").hidden && !document.querySelector("#audiobookCancelBtn").hidden &&
      document.querySelector("#audiobookStartBtn").hidden,
      JSON.stringify({ resume: document.querySelector("#audiobookResumeBtn").hidden,
        stop: document.querySelector("#audiobookStopBtn").hidden, cancel: document.querySelector("#audiobookCancelBtn").hidden }));
    asks = 0;
    window.confirm = () => { asks += 1; return false; };
    const actionsBeforeRefuse = window.__calls.filter((c) => c.url === "/api/audiobook/action").length;
    document.querySelector("#audiobookCancelBtn").click();
    await sleep(50);
    check("cancel does nothing when confirmation is declined", asks === 1 &&
      window.__calls.filter((c) => c.url === "/api/audiobook/action").length === actionsBeforeRefuse &&
      window.__snapshot.audiobooks.length === 1,
      JSON.stringify({ asks, remaining: window.__snapshot.audiobooks.length }));
    window.confirm = realConfirm;
    window.__snapshot.audiobooks[0].state = "done";
    await sleep(1700);
    check("done state shows files note", !document.querySelector("#audiobookFilesNote").hidden && document.querySelector("#audiobookFilesText").textContent.length > 0, document.querySelector("#audiobookFilesNote").textContent);
    check("done state hides stop hint", document.querySelector("#audiobookStopHint").hidden && document.querySelector("#audiobookStopBtn").hidden);
    // Newly loaded job: list and actions update; cancelled jobs cannot be retried and vanish.
    window.__snapshot.audiobooks.push({ id: "a3", title: "Geladen", author: "", chapters: ["K"], empty_chapters: [],
      state: "imported", chapter: -1, segment: 0, segments: 0, error: "" });
    await sleep(1700);
    check("newly loaded job appears in list", document.querySelectorAll("#audiobookList .audiobook-item").length === 2);
    document.querySelectorAll("#audiobookList .audiobook-item")[1].click();
    await sleep(30);
    check("newly loaded job actions", document.querySelector("#audiobookTitle").textContent === "Geladen" &&
      !document.querySelector("#audiobookStartBtn").hidden && !document.querySelector("#audiobookStartBtn").disabled &&
      !document.querySelector("#audiobookCancelBtn").hidden && document.querySelector("#audiobookStopBtn").hidden &&
      document.querySelector("#audiobookPauseBtn").hidden && document.querySelector("#audiobookResumeBtn").hidden &&
      document.querySelector("#audiobookRetryBtn").hidden,
      JSON.stringify({ start: document.querySelector("#audiobookStartBtn").hidden,
        cancel: document.querySelector("#audiobookCancelBtn").hidden, stop: document.querySelector("#audiobookStopBtn").hidden }));
    window.__snapshot.audiobooks[1].state = "cancelled";
    await sleep(1700);
    const cancelledLabel = document.querySelector("#audiobookStatusState").textContent;
    check("cancelled job offers no retry", /Cancelled|Abgebrochen/.test(cancelledLabel) &&
      document.querySelector("#audiobookRetryBtn").hidden && document.querySelector("#audiobookStartBtn").hidden &&
      document.querySelector("#audiobookCancelBtn").hidden && document.querySelector("#audiobookResumeBtn").hidden,
      JSON.stringify({ label: cancelledLabel, retry: document.querySelector("#audiobookRetryBtn").hidden }));
    window.__snapshot.audiobooks.splice(1, 1);
    await sleep(1700);
    check("deleted job disappears and selection falls back", document.querySelectorAll("#audiobookList .audiobook-item").length === 1 &&
      document.querySelector("#audiobookTitle").textContent === "Buch" && !document.querySelector("#audiobookFilesNote").hidden,
      document.querySelector("#audiobookTitle").textContent);
    // Restored started job keeps server-side chapter selection and format after browser restart.
    window.__snapshot.audiobooks.push({ id: "a4", title: "Restored", author: "", chapters: ["Eins", "Zwei", "Drei"],
      empty_chapters: [], selected_chapters: [0, 2], format: "m4b",
      state: "stopped", chapter: 0, segment: 1, segments: 3, error: "" });
    await sleep(1700);
    document.querySelectorAll("#audiobookList .audiobook-item")[1].click();
    await sleep(30);
    const restoredBoxes = Array.from(document.querySelectorAll("#audiobookChapters input"));
    check("restored job shows stored chapter selection and format", restoredBoxes.length === 3 &&
      restoredBoxes[0].checked && !restoredBoxes[1].checked && restoredBoxes[2].checked &&
      restoredBoxes.every((box) => box.disabled) &&
      document.querySelector("#audiobookFormat").value === "m4b" && document.querySelector("#audiobookFormat").disabled &&
      document.querySelector("#audiobookStopHint").hidden,
      JSON.stringify({ checked: restoredBoxes.map((box) => box.checked), disabled: restoredBoxes.map((box) => box.disabled),
        format: document.querySelector("#audiobookFormat").value, formatDisabled: document.querySelector("#audiobookFormat").disabled,
        hint: document.querySelector("#audiobookStopHint").hidden }));
    document.querySelectorAll("#audiobookList .audiobook-item")[0].click();
    await sleep(30);
    check("finished job selected before open files", document.querySelector("#audiobookTitle").textContent === "Buch" &&
      !document.querySelector("#audiobookFilesNote").hidden && !document.querySelector("#audiobookOpenFilesBtn").hidden,
      document.querySelector("#audiobookTitle").textContent);
    document.querySelector("#audiobookOpenFilesBtn").click();
    await sleep(30);
    check("open files button switches to Files tab", !document.querySelector("#tab-files").hidden);

    // Model Library: Other category (FFmpeg) filtering, selection and active dropdowns.
    document.querySelector("#tabBtnModels").click();
    await sleep(80);
    const otherChip = document.querySelector('.chip[data-filter="other"]');
    check("other filter chip present", !!otherChip && otherChip.textContent.trim().length > 0, otherChip && otherChip.textContent);
    const ffmpegItem = () => document.querySelector('#modelList .model-item[data-id="ffmpeg-win64"]');
    const m1Item = () => document.querySelector('#modelList .model-item[data-id="m1"]');
    check("all filter lists both models", !!ffmpegItem() && !!m1Item());
    const ffmpegSub = ffmpegItem().querySelector(".model-sub").textContent;
    check("other model meta label", ffmpegSub.includes("Others") && !ffmpegSub.includes("Andere") && !/CPU|GPU/.test(ffmpegSub), ffmpegSub);
    otherChip.click();
    await sleep(40);
    check("other filter shows only ffmpeg", !!ffmpegItem() && !m1Item());
    document.querySelector('.chip[data-filter="cpu"]').click();
    await sleep(40);
    check("cpu filter excludes other", !ffmpegItem() && !!m1Item());
    document.querySelector('.chip[data-filter="gpu"]').click();
    await sleep(40);
    check("gpu filter excludes other", !ffmpegItem());
    document.querySelector('.chip[data-filter="all"]').click();
    await sleep(40);
    ffmpegItem().click();
    await sleep(40);
    check("other selection hides activate", document.querySelector("#activateBtn").hidden);
    check("other selection keeps download/verify/delete/info", document.querySelector("#downloadBtn").hidden &&
      !document.querySelector("#verifyBtn").hidden && !document.querySelector("#deleteBtn").hidden &&
      !document.querySelector("#modelInfoBtn").hidden,
      JSON.stringify({ d: document.querySelector("#downloadBtn").hidden, v: document.querySelector("#verifyBtn").hidden,
        x: document.querySelector("#deleteBtn").hidden, i: document.querySelector("#modelInfoBtn").hidden }));
    document.querySelector("#modelInfoBtn").click();
    await sleep(40);
    const infoText = document.querySelector("#modelInfoBody").textContent;
    check("other info dialog shows tool hint without CPU sentence", /M4B/.test(infoText) &&
      !/CPU/.test(infoText) && !/sentence by sentence|Satz für Satz/.test(infoText), infoText);
    document.querySelector("#modelInfoCloseBtn").click();
    const activeValues = Array.from(document.querySelectorAll("#activeModelSelect option")).map((o) => o.value);
    check("active model dropdown excludes other", activeValues.includes("m1") && !activeValues.includes("ffmpeg-win64"),
      JSON.stringify(activeValues));
    const audiobookValues = Array.from(document.querySelectorAll("#audiobookModelSelect option")).map((o) => o.value);
    check("audiobook model dropdown excludes other", audiobookValues.includes("m1") && !audiobookValues.includes("ffmpeg-win64"),
      JSON.stringify(audiobookValues));
  } catch (err) {
    results.push({ name: "harness exception", ok: false, detail: String(err && err.stack || err) });
  }
  const pre = document.createElement("pre");
  pre.id = "uiTestResult";
  pre.textContent = JSON.stringify({ results, errors: window.__errors }, null, 2);
  document.body.append(pre);
});
</script>`;

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://127.0.0.1");
  if (url.pathname === "/") {
    let html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
    html = html.replace("__APP_TOKEN__", "tok").replace("__APP_MODE__", "local");
    html = html.replace('<script src="/static/helpers.js" defer></script>', mockScript + '\n  <script src="/static/helpers.js" defer></script>');
    html = html.replace("</body>", testScript + "\n</body>");
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(html);
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    const file = path.join(STATIC, path.basename(url.pathname));
    if (!fs.existsSync(file)) { res.writeHead(404); res.end(); return; }
    const ext = path.extname(file);
    const type = ext === ".js" ? "text/javascript" : ext === ".css" ? "text/css" : "image/svg+xml";
    res.writeHead(200, { "Content-Type": type + "; charset=utf-8" });
    res.end(fs.readFileSync(file));
    return;
  }
  res.writeHead(404); res.end();
});

server.listen(0, "127.0.0.1", () => {
  const port = server.address().port;
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "realtts-audiobook-ui-"));
  const child = spawn(CHROME, [
    "--headless=new", "--disable-gpu", "--no-sandbox", "--mute-audio",
    "--user-data-dir=" + profile, "--virtual-time-budget=30000",
    "--dump-dom", `http://127.0.0.1:${port}/`
  ], { stdio: ["ignore", "pipe", "pipe"] });
  let out = "", errOut = "";
  child.stdout.on("data", (d) => { out += d.toString(); });
  child.stderr.on("data", (d) => { errOut += d.toString(); });
  child.on("close", (code) => {
    const match = out.match(/<pre id="uiTestResult">([\s\S]*?)<\/pre>/);
    if (!match) {
      console.error("NO RESULT code=" + code + " stderr:", errOut.slice(0, 2000));
      console.error("stdout tail:", out.slice(-3000));
      server.close();
      process.exit(1);
      return;
    }
    const decoded = match[1].replace(/&quot;/g, '"').replace(/&amp;/g, "&").replace(/&lt;/g, "<").replace(/&gt;/g, ">");
    let data;
    try { data = JSON.parse(decoded); } catch (e) { console.error("bad JSON", decoded.slice(0, 2000)); server.close(); process.exit(1); return; }
    let failed = 0;
    for (const r of data.results) {
      if (!r.ok) failed += 1;
      console.log((r.ok ? "PASS " : "FAIL ") + r.name + (r.detail ? " -- " + r.detail : ""));
    }
    if (data.errors && data.errors.length) { console.log("PAGE ERRORS:", JSON.stringify(data.errors)); failed += 1; }
    console.log(`TOTAL ${data.results.length}, FAILED ${failed}`);
    server.close();
    try { fs.rmSync(profile, { recursive: true, force: true }); } catch (e) {}
    process.exit(failed ? 1 : 0);
  });
});


