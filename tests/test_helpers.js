// Node self-tests for app/web/static/helpers.js (run: node --test tests/test_helpers.js)
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  decodePcmBase64,
  isTextFile,
  formatBytes,
  formatSeconds,
  formatMediaTime,
  highlightRange,
  nextVoiceForLanguage,
  translateMessage,
  translateVerifyMessage,
  errorBannerView,
  nextStateVersion,
  retryFinish,
  pollDelay,
  audioPumpAction,
  audioResponseAction,
  audioBufferDecision,
  playbackPauseDecision,
  snapshotPlayerAction,
  shouldSendFinish,
  modelDetailSignature,
  modelIsOther,
  modelMatches,
  editedVoiceSpeedTarget,
  modelListSignature,
  voicesSignature,
  cpToUtf16,
  utf16ToCp,
  normalizeNewlines,
  selectionLeftEdge,
  selectionSuffix,
  makeChapterSession,
  makeRequestId,
  modelCleanupState,
  preparedFileName,
  parsePauseMillis,
  parsePauses,
  serializePauseSettings,
  parseStoredPauseSettings,
  generationCapabilitiesFor,
  visibleAdvancedControls,
  validateGeneration,
  startupPlan,
  scheduleGap,
  isEpubFile,
  fileKind,
  fileCapabilities,
  temperatureValue,
  formatTemperature,
  thermalReadings,
  thermalBlocking,
  TEMPERATURE_LIMIT_DEFAULT,
  TEMPERATURE_LIMIT_MIN,
  TEMPERATURE_LIMIT_MAX,
  TEMPERATURE_RESUME_DROP,
  validateTemperatureLimit,
  audiobookProgress,
  audiobookActions,
  emptyChapterIndices,
  audiobookChapterItems,
  normalizeAudiobookSelection,
  defaultAudiobookSelection,
  buildAudiobookStartPayload,
} = require("../app/web/static/helpers.js");

function pcmBase64(int16Values) {
  const buf = Buffer.alloc(int16Values.length * 2);
  int16Values.forEach((value, i) => buf.writeInt16LE(value, i * 2));
  return buf.toString("base64");
}

test("decodePcmBase64 decodes little-endian signed 16-bit samples", () => {
  const samples = decodePcmBase64(pcmBase64([0, 1, -1, 256, -32768, 32767]));
  assert.ok(samples instanceof Float32Array);
  assert.equal(samples.length, 6);
  assert.equal(samples[0], 0);
  assert.equal(samples[1], 1 / 32768);
  assert.equal(samples[2], -1 / 32768);
  assert.equal(samples[3], 256 / 32768);
  assert.equal(samples[4], -1);
  assert.equal(samples[5], 32767 / 32768);
});

test("decodePcmBase64 ignores a trailing odd byte", () => {
  const b64 = Buffer.from([0x00, 0x01, 0xFF]).toString("base64");
  const samples = decodePcmBase64(b64);
  assert.equal(samples.length, 1);
  assert.equal(samples[0], 256 / 32768);
});

test("formatBytes formats bytes with German decimals", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(512), "512 B");
  assert.equal(formatBytes(1023), "1023 B");
  assert.equal(formatBytes(1024), "1 KB");
  assert.equal(formatBytes(1536), "1,5 KB");
  assert.equal(formatBytes(1024 * 1024), "1 MB");
  assert.equal(formatBytes(1024 ** 3), "1 GB");
  assert.equal(formatBytes(1024 ** 4), "1 TB");
  assert.equal(formatBytes(undefined), "0 B");
});

test("formatSeconds formats sub-second and second values", () => {
  assert.equal(formatSeconds(null), "–");
  assert.equal(formatSeconds(undefined), "–");
  assert.equal(formatSeconds("abc"), "–");
  assert.equal(formatSeconds(0), "0 ms");
  assert.equal(formatSeconds(0.25), "250 ms");
  assert.equal(formatSeconds(1), "1,00 s");
  assert.equal(formatSeconds(2.345), "2,35 s");
});

test("formatMediaTime formats player times and clamps invalid input to 0:00", () => {
  assert.equal(formatMediaTime(-5), "0:00");
  assert.equal(formatMediaTime(NaN), "0:00");
  assert.equal(formatMediaTime("abc"), "0:00");
  assert.equal(formatMediaTime(null), "0:00");
  assert.equal(formatMediaTime(undefined), "0:00");
  assert.equal(formatMediaTime(0), "0:00");
  assert.equal(formatMediaTime(5), "0:05");
  assert.equal(formatMediaTime(59.9), "0:59");
  assert.equal(formatMediaTime(60), "1:00");
  assert.equal(formatMediaTime(3599), "59:59");
  assert.equal(formatMediaTime(3600), "1:00:00");
  assert.equal(formatMediaTime(3725), "1:02:05");
});

test("isTextFile accepts text MIME types and known extensions", () => {
  assert.equal(isTextFile(null), false);
  assert.equal(isTextFile({ type: "text/plain", name: "a" }), true);
  assert.equal(isTextFile({ type: "application/json", name: "a" }), true);
  assert.equal(isTextFile({ type: "application/xml", name: "a" }), true);
  assert.equal(isTextFile({ type: "application/x-yaml", name: "a" }), true);
  assert.equal(isTextFile({ type: "", name: "Notes.MD" }), true);
  assert.equal(isTextFile({ type: "application/octet-stream", name: "book.srt" }), true);
});

test("isTextFile rejects binary and unknown files", () => {
  assert.equal(isTextFile({ type: "image/png", name: "photo.png" }), false);
  assert.equal(isTextFile({ type: "audio/wav", name: "voice.wav" }), false);
  assert.equal(isTextFile({ type: "application/octet-stream", name: "archive.zip" }), false);
  assert.equal(isTextFile({}), false);
});

test("highlightRange uses offset from the spoken full text when unchanged", () => {
  const full = "Hello world. Second sentence.";
  const range = highlightRange(full, { start: 13, end: 29, text: "Second sentence." }, full, 0);
  assert.deepEqual(range, { start: 13, end: 29 });
});

test("highlightRange adds the base offset of the spoken selection", () => {
  const full = "Intro. Hello world.";
  const range = highlightRange(full, { start: 0, end: 12, text: "Hello world." }, full, 7);
  assert.deepEqual(range, { start: 7, end: 19 });
});

test("highlightRange clamps to the full text bounds", () => {
  const full = "Short text";
  assert.deepEqual(highlightRange(full, { start: -5, end: 4 }, full, 0), { start: 0, end: 4 });
  assert.deepEqual(highlightRange(full, { start: 0, end: 999 }, full, 0), { start: 0, end: 10 });
  assert.deepEqual(highlightRange(full, { start: 0, end: 5 }, full, -10), { start: 0, end: 0 });
  assert.deepEqual(highlightRange(full, { start: 8, end: 3 }, full, 0), { start: 8, end: 8 });
});

test("highlightRange falls back to searching meta.text when the text changed", () => {
  const range = highlightRange("New intro. Second sentence.", { start: 0, end: 5, text: "Second sentence." }, "Old text", 0);
  assert.deepEqual(range, { start: 11, end: 27 });
});

test("highlightRange returns null when the sentence cannot be located", () => {
  assert.equal(highlightRange("Full text", null, "Full text", 0), null);
  assert.equal(highlightRange("Changed text", { start: 0, end: 4, text: "Missing" }, "Original", 0), null);
  assert.equal(highlightRange("Changed text", { start: 0, end: 4 }, "Original", 0), null);
  assert.equal(highlightRange("Changed text", { start: 0, end: 4, text: "" }, "Original", 0), null);
});

test("highlightRange converts code-point offsets to UTF-16 when emoji precede the sentence", () => {
  const full = "😀 Hallo Welt. Zweiter Satz.";
  // Python code points: "😀 Hallo Welt." = 0..13, "Zweiter Satz." = 14..27
  const first = highlightRange(full, { start: 0, end: 13 }, full, 0);
  assert.deepEqual(first, { start: 0, end: 14 });
  assert.equal(full.slice(first.start, first.end), "😀 Hallo Welt.");
  const second = highlightRange(full, { start: 14, end: 27 }, full, 0);
  assert.deepEqual(second, { start: 15, end: 28 });
  assert.equal(full.slice(second.start, second.end), "Zweiter Satz.");
});

test("highlightRange converts code-point offsets when emoji are inside the sentence", () => {
  const full = "Hi 😀 there. Next.";
  // Python code points: "Hi 😀 there." = 0..11 (11 code points, 12 UTF-16 units)
  const first = highlightRange(full, { start: 0, end: 11 }, full, 0);
  assert.deepEqual(first, { start: 0, end: 12 });
  assert.equal(full.slice(first.start, first.end), "Hi 😀 there.");
  const second = highlightRange(full, { start: 12, end: 17 }, full, 0);
  assert.deepEqual(second, { start: 13, end: 18 });
  assert.equal(full.slice(second.start, second.end), "Next.");
});

test("highlightRange applies the base offset with emoji before and inside the selection", () => {
  const full = "😀 Intro. Hi 😀 there.";
  const base = full.indexOf("Hi");
  assert.equal(base, 10);
  const range = highlightRange(full, { start: 0, end: 11 }, full, base);
  assert.deepEqual(range, { start: 10, end: 22 });
  assert.equal(full.slice(range.start, range.end), "Hi 😀 there.");
});

test("highlightRange falls back to meta.text with emoji when the text changed", () => {
  const range = highlightRange("Neu 😀 Hallo Welt.", { start: 0, end: 6, text: "Hallo Welt." }, "Alt", 0);
  assert.deepEqual(range, { start: 7, end: 18 });
});

test("nextVoiceForLanguage keeps a cloned voice identity across languages", () => {
  const voices = [
    { id: "qwen:vivian:en", language: "en", speaker: "Vivian" },
    { id: "clone:b:en", language: "en", speaker: "" },
    { id: "clone:a:en", language: "en", speaker: "" },
    { id: "clone:a:de", language: "de", speaker: "" },
    { id: "clone:b:de", language: "de", speaker: "" },
  ];
  const next = nextVoiceForLanguage(voices, "clone:b:de", "en");
  assert.equal(next.id, "clone:b:en");
});

test("nextVoiceForLanguage keeps a design voice identity across languages", () => {
  const voices = [
    { id: "preset:en:1", language: "en", speaker: "" },
    { id: "design:d1:en", language: "en", speaker: "" },
    { id: "design:d2:en", language: "en", speaker: "" },
    { id: "design:d2:de", language: "de", speaker: "" },
  ];
  const next = nextVoiceForLanguage(voices, "design:d2:de", "en");
  assert.equal(next.id, "design:d2:en");
});

test("nextVoiceForLanguage matches the speaker for presets, then falls back to the first voice", () => {
  const voices = [
    { id: "qwen:serena:en", language: "en", speaker: "Serena" },
    { id: "qwen:vivian:en", language: "en", speaker: "Vivian" },
    { id: "qwen:vivian:de", language: "de", speaker: "Vivian" },
    { id: "qwen:serena:de", language: "de", speaker: "Serena" },
  ];
  assert.equal(nextVoiceForLanguage(voices, "qwen:vivian:de", "en").id, "qwen:vivian:en");
  assert.equal(nextVoiceForLanguage(voices, "qwen:unknown:de", "en").id, "qwen:serena:en");
  assert.equal(nextVoiceForLanguage(voices, "", "en").id, "qwen:serena:en");
  const noSpeaker = voices.map((v) => ({ ...v, speaker: "" }));
  assert.equal(nextVoiceForLanguage(noSpeaker, "qwen:vivian:de", "en").id, "qwen:serena:en");
});

test("nextVoiceForLanguage returns null when the language has no voices", () => {
  const voices = [{ id: "qwen:vivian:de", language: "de", speaker: "Vivian" }];
  assert.equal(nextVoiceForLanguage(voices, "qwen:vivian:de", "fr"), null);
  assert.equal(nextVoiceForLanguage(null, "x", "en"), null);
});

test("translateMessage translates German validation errors and leaves German mode untouched", () => {
  assert.equal(translateMessage("Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).", "en"),
    "The reference recording is too short (at least 1 second required).");
  assert.equal(translateMessage("Die Audiodatei ist zu groß (erlaubt sind höchstens 25 MB).", "en"),
    "The audio file is too large (max. 25 MB).");
  assert.equal(translateMessage("Bitte einen Namen für die gespeicherte Stimme angeben.", "en"),
    "Please enter a name for the saved voice.");
  assert.equal(translateMessage("Eine gespeicherte Stimme mit diesem Namen existiert bereits.", "en"),
    "A saved voice with this name already exists.");
  assert.equal(translateMessage("Die Audiodatei konnte nicht gelesen werden: kaputt", "en"),
    "The audio file could not be read: kaputt");
  assert.equal(translateMessage("Für OmniVoice ist das Transkript der Referenzaufnahme erforderlich (der genaue gesprochene Text der Audiodatei).", "en"),
    "For OmniVoice the transcript of the reference recording is required (the exact spoken text of the audio file).");
  assert.equal(translateMessage("Ungültiges Sprechtempo.", "en"), "Invalid speaking speed.");
assert.equal(translateMessage("Der Text ist zu lang (höchstens 200.000 Zeichen).", "en"),
  "The text is too long (max. 200,000 characters).");
assert.equal(translateMessage("Die Audiodatei ist zu lang (höchstens 2 Stunden).", "en"),
  "The audio file is too long (max. 2 hours).");
  // German UI keeps the original text.
  assert.equal(translateMessage("Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).", "de"),
    "Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).");
  // Unknown German text passes through unchanged.
  assert.equal(translateMessage("Unbekannter Text.", "en"), "Unbekannter Text.");
});

test("translateMessage translates manager download and verify messages", () => {
  assert.equal(
    translateMessage("Nicht genügend Speicherplatz für „Test“: benötigt werden noch 2,0 GB (inkl. Reserve), frei sind 1,0 GB auf dem Laufwerk von C:\\RealTTS.", "en"),
    "Not enough disk space for “Test”: still needed 2,0 GB (including reserve), free 1,0 GB on the drive of C:\\RealTTS.",
  );
  assert.equal(
    translateMessage("Integritätsprüfung fehlgeschlagen für talker.gguf: Die heruntergeladene Datei ist beschädigt (SHA-256 stimmt nicht) und wurde entfernt. Bitte erneut herunterladen.", "en"),
    "Integrity check failed for talker.gguf: The downloaded file is corrupted (SHA-256 mismatch) and was removed. Please download again.",
  );
  assert.equal(
    translateMessage("Integritätsprüfung „Test“ fehlgeschlagen: talker.gguf: Datei fehlt; codec.gguf: OK", "en"),
    "Integrity check “Test” failed: talker.gguf: file missing; codec.gguf: OK",
  );
  assert.equal(
    translateMessage("Integritätsprüfung „Test“: alle Dateien in Ordnung (SHA-256 stimmt).", "en"),
    "Integrity check “Test”: all files OK (SHA-256 matches).",
  );
  assert.equal(
    translateMessage("Download fehlgeschlagen: Download von talker.gguf fehlgeschlagen: HTTP 404 Not Found (https://x)", "en"),
    "Download failed: Download of talker.gguf failed: HTTP 404 Not Found (https://x)",
  );
});

test("translateVerifyMessage translates verify detail lines", () => {
  assert.equal(translateVerifyMessage("talker.gguf: Datei fehlt", "en"), "talker.gguf: file missing");
  assert.equal(translateVerifyMessage("talker.gguf: falsche Größe (1 KB statt 2 KB)", "en"),
    "talker.gguf: wrong size (1 KB instead of 2 KB)");
  assert.equal(translateVerifyMessage("talker.gguf: SHA-256 stimmt nicht (Datei beschädigt)", "en"),
    "talker.gguf: SHA-256 mismatch (file corrupted)");
  assert.equal(translateVerifyMessage("talker.gguf: OK", "en"), "talker.gguf: OK");
  assert.equal(
    translateVerifyMessage("a.bin: Datei fehlt; b.bin: falsche Größe (1 B statt 2 B); c.bin: OK", "en"),
    "a.bin: file missing; b.bin: wrong size (1 B instead of 2 B); c.bin: OK",
  );
  assert.equal(translateVerifyMessage("talker.gguf: Datei fehlt", "de"), "talker.gguf: Datei fehlt");
});

test("nextStateVersion rejects stale snapshots and resets on a new server boot_id", () => {
  let state = { stateVersion: 0, bootId: null };
  const apply = (snap) => {
    const d = nextStateVersion(state.stateVersion, state.bootId, snap);
    if (d.accept) state = { stateVersion: d.stateVersion, bootId: d.bootId };
    return d.accept;
  };
  assert.equal(apply({ boot_id: "boot-a", state_version: 5 }), true);
  assert.equal(state.stateVersion, 5);
  assert.equal(state.bootId, "boot-a");
  assert.equal(apply({ boot_id: "boot-a", state_version: 4 }), false);
  assert.equal(state.stateVersion, 5);
  assert.equal(apply({ boot_id: "boot-a", state_version: 6 }), true);
  assert.equal(state.stateVersion, 6);
  // Server restart: lower version with a new boot_id is accepted and resets the guard.
  assert.equal(apply({ boot_id: "boot-b", state_version: 1 }), true);
  assert.equal(state.stateVersion, 1);
  assert.equal(state.bootId, "boot-b");
  assert.equal(apply({ boot_id: "boot-b", state_version: 2 }), true);
  assert.equal(state.stateVersion, 2);
  // Older servers without boot_id keep the previous monotonic behavior.
  assert.equal(apply({ state_version: 99 }), true);
  assert.equal(state.stateVersion, 99);
  assert.equal(apply({ state_version: 1 }), false);
});

test("retryFinish retries a failed finish request until accepted", async () => {
  let calls = 0;
  const waits = [];
  const ok = await retryFinish(() => {
    calls += 1;
    if (calls === 1) throw new Error("network");
    return { ok: true, accepted: true };
  }, [400, 1200], async (ms) => { waits.push(ms); });
  assert.equal(ok, true);
  assert.equal(calls, 2);
  assert.deepEqual(waits, [400]);

  let rejectedCalls = 0;
  const notAccepted = await retryFinish(() => {
    rejectedCalls += 1;
    return { ok: true, accepted: false };
  }, [10, 20], async () => {});
  assert.equal(notAccepted, false);
  assert.equal(rejectedCalls, 1);

  let failingCalls = 0;
  const failed = await retryFinish(() => {
    failingCalls += 1;
    throw new Error("offline");
  }, [10, 20], async () => {});
  assert.equal(failed, false);
  assert.equal(failingCalls, 3);
});

test("retryFinish retries when the server closes the connection, then accepts", async () => {
  let calls = 0;
  const waits = [];
  const ok = await retryFinish(() => {
    calls += 1;
    if (calls <= 2) throw new TypeError("Failed to fetch");
    return { ok: true, accepted: true };
  }, [400, 1200], async (ms) => { waits.push(ms); });
  assert.equal(ok, true);
  assert.equal(calls, 3);
  assert.deepEqual(waits, [400, 1200]);

  // Connection stays closed on every attempt: gives up after all retries.
  let closedCalls = 0;
  const closed = await retryFinish(() => {
    closedCalls += 1;
    return Promise.reject(new TypeError("Failed to fetch"));
  }, [400, 1200], async () => {});
  assert.equal(closed, false);
  assert.equal(closedCalls, 3);
});

const NVIDIA_HINT_DE = "Qwen3-TTS benötigt eine NVIDIA-GPU mit CUDA-12-kompatiblem Treiber. OmniVoice kann auch ohne NVIDIA-GPU über Vulkan oder CPU laufen. Piper läuft ohne GPU auf der CPU und ist als Alternative verfügbar.";
const NVIDIA_HINT_EN = "Qwen3-TTS requires an NVIDIA GPU with a CUDA-12-compatible driver. OmniVoice can also run without an NVIDIA GPU via Vulkan or CPU. Piper runs on the CPU without a GPU and is available as an alternative.";
const GERMAN_LEFTOVERS = /Keine|benötigt|läuft|verfügbar|Bitte|wurde|konnte|nicht|genügend|Möglicherweise|aktualisieren|Stimme|Referenz|Synthese|Modell|Stopp|Sekunden|Zeitlimit|Laufzeit|abgestürzt|Ausweichweg|ungültig|vorgefertigten|wählen|Transkript|Referenzaufnahme|hochladen|angefordert|Laden|fehlen|fehlt|enthalten|ausgegeben|beendet|Treiber|Zeitüberschreitung|Geräte|lesbar|geprüft|gelöscht|gespeichert/;

const ROUND5_MESSAGES = [
  // hardware.py (real suffix messages)
  ["Keine NVIDIA-GPU erkannt: nvidia-smi wurde nicht gefunden. " + NVIDIA_HINT_DE,
    "No NVIDIA GPU detected: nvidia-smi was not found. " + NVIDIA_HINT_EN],
  ["NVIDIA-Treiber antwortet nicht (nvidia-smi Zeitüberschreitung). " + NVIDIA_HINT_DE,
    "NVIDIA driver is not responding (nvidia-smi timeout). " + NVIDIA_HINT_EN],
  ["NVIDIA-Treiber konnte nicht abgefragt werden: [WinError 2] The system cannot find the file specified. " + NVIDIA_HINT_DE,
    "NVIDIA driver could not be queried: [WinError 2] The system cannot find the file specified. " + NVIDIA_HINT_EN],
  ["NVIDIA-Treiber nicht nutzbar (nvidia-smi meldet: Failed to initialize NVML). Bitte den NVIDIA-Treiber aktualisieren. " + NVIDIA_HINT_DE,
    "NVIDIA driver is not usable (nvidia-smi reports: Failed to initialize NVML). Please update the NVIDIA driver. " + NVIDIA_HINT_EN],
  ["Keine NVIDIA-GPU gefunden (nvidia-smi liefert keine Geräte). " + NVIDIA_HINT_DE,
    "No NVIDIA GPU found (nvidia-smi reports no devices). " + NVIDIA_HINT_EN],
  ["nvidia-smi-Ausgabe nicht lesbar: NVIDIA GeForce RTX 4090, 560.94. " + NVIDIA_HINT_DE,
    "nvidia-smi output not readable: NVIDIA GeForce RTX 4090, 560.94. " + NVIDIA_HINT_EN],
  // qwen_adapter.py
  ["Die vorherige Qwen-Synthese läuft nach dem Stopp noch. Bitte kurz warten und dann erneut vorlesen.",
    "The previous Qwen synthesis is still running after the stop. Please wait a moment and then read aloud again."],
  ["Nicht genügend GPU-Speicher (VRAM) für dieses Qwen3-TTS-Modell. Bitte andere GPU-Anwendungen schließen, die Q4_K_M-Variante bzw. das 0.6B-Modell wählen oder Piper (CPU) verwenden. Details: CUDA out of memory",
    "Not enough GPU memory (VRAM) for this Qwen3-TTS model. Please close other GPU applications, choose the Q4_K_M variant or the 0.6B model, or use Piper (CPU). Details: CUDA out of memory"],
  ["Qwen3-TTS konnte nicht auf der NVIDIA-GPU gestartet werden (Laden; GPU: NVIDIA GeForce RTX 3060, Treiber 560.94, 12288 MB VRAM). Möglicherweise ist der NVIDIA-Treiber zu alt oder nicht CUDA-12-kompatibel. Bitte den NVIDIA-Treiber aktualisieren oder Piper (CPU) verwenden. Details: no kernel image is available",
    "Qwen3-TTS could not be started on the NVIDIA GPU (load; GPU: NVIDIA GeForce RTX 3060, driver 560.94, 12288 MB VRAM). The NVIDIA driver may be too old or not CUDA-12 compatible. Please update the NVIDIA driver or use Piper (CPU). Details: no kernel image is available"],
  ["Qwen3-TTS konnte nicht auf der NVIDIA-GPU gestartet werden (Synthese; GPU: siehe Details). Möglicherweise ist der NVIDIA-Treiber zu alt oder nicht CUDA-12-kompatibel. Bitte den NVIDIA-Treiber aktualisieren oder Piper (CPU) verwenden. Details: cublas failure",
    "Qwen3-TTS could not be started on the NVIDIA GPU (synthesis; GPU: see details). The NVIDIA driver may be too old or not CUDA-12 compatible. Please update the NVIDIA driver or use Piper (CPU). Details: cublas failure"],
  ["Qwen3-TTS (Laden) fehlgeschlagen: boom", "Qwen3-TTS (load) failed: boom"],
  ["Qwen3-TTS (Synthese) fehlgeschlagen: boom", "Qwen3-TTS (synthesis) failed: boom"],
  ["Qwen3-TTS (Stimmwechsel) fehlgeschlagen: boom", "Qwen3-TTS (voice switch) failed: boom"],
  ["Qwen3-TTS kann nicht geladen werden: Keine NVIDIA-GPU erkannt: nvidia-smi wurde nicht gefunden. " + NVIDIA_HINT_DE,
    "Qwen3-TTS could not be loaded: No NVIDIA GPU detected: nvidia-smi was not found. " + NVIDIA_HINT_EN],
  ["RealtimeTTS QwenEngine konnte nicht importiert werden: DLL load failed",
    "RealtimeTTS QwenEngine could not be imported: DLL load failed"],
  ["Modellkatalog enthält keine Qwen-Modelldateien (Talker/Codec).",
    "The model catalog contains no Qwen model files (talker/codec)."],
  ["Qwen-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.",
    "Qwen model files are missing. Please download the model in the model manager."],
  ["Das geladene Qwen-Modell kennt die Katalog-Stimmen nicht: Vivian",
    "The loaded Qwen model does not know the catalog voices: Vivian"],
  ["Qwen-Modell ist nicht geladen.", "The Qwen model is not loaded."],
  ["Keine Qwen-Sprache für Stimme 'qwen:vivian:xx' hinterlegt.",
    "No Qwen language configured for voice 'qwen:vivian:xx'."],
  ["Unbekannte Qwen-Stimme: 'nobody'", "Unknown Qwen voice: 'nobody'"],
  ["Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice. Für das 0.6B-Modell das Feld leer lassen.",
    "Voice style instructions are only supported by Qwen3-TTS 1.7B CustomVoice. Leave the field empty for the 0.6B model."],
  ["Keine Referenzstimme verfügbar. Bitte im Bereich Stimmklonung eine Referenzdatei (WAV, FLAC oder OGG) hochladen.",
    "No reference voice available. Please upload a reference file (WAV, FLAC or OGG) in the Voice cloning section."],
  ["Stimme konnte nicht vorbereitet werden: bad ref", "Voice could not be prepared: bad ref"],
  ["Stimmwechsel fehlgeschlagen: bad voice", "Voice switch failed: bad voice"],
  ["Unbekannter Qwen-Modelltyp: 'weird'", "Unknown Qwen model type: 'weird'"],
  ["Qwen-Synthese wurde vom Backend abgelehnt.", "Qwen synthesis was rejected by the backend."],
  // omnivoice_adapter.py
  ["Die Referenz-Audiodatei der gewählten Stimme fehlt.",
    "The reference audio file of the selected voice is missing."],
  ["Referenz-Audiodatei konnte nicht gelesen werden: [Errno 2] No such file",
    "Reference audio file could not be read: [Errno 2] No such file"],
  ["OmniVoice-Synthese fehlgeschlagen (Exit-Code 1): keine Details",
    "OmniVoice synthesis failed (exit code 1): no details"],
  ["OmniVoice-Synthese fehlgeschlagen (Exit-Code 3221225477): fatal error",
    "OmniVoice synthesis failed (exit code 3221225477): fatal error"],
  ["OmniVoice-Referenzstimme konnte nicht verwendet werden: ref wav missing",
    "OmniVoice reference voice could not be used: ref wav missing"],
  ["OmniVoice ist auf der GPU-Laufzeit (Vulkan) abgestürzt und auch der CPU-Ausweichweg schlug fehl. Details: access violation",
    "OmniVoice crashed on the GPU runtime (Vulkan) and the CPU fallback also failed. Details: access violation"],
  ["OmniVoice-Synthese hat das Zeitlimit von 300 Sekunden überschritten.",
    "OmniVoice synthesis exceeded the time limit of 300 seconds."],
  ["OmniVoice-Syntheseprozess wurde nicht beendet (kein Exit-Code verfügbar).",
    "The OmniVoice synthesis process did not exit (no exit code available)."],
  ["OmniVoice-Synthese wurde ohne gültige WAV-Ausgabe beendet (Exit-Code 0).",
    "OmniVoice synthesis ended without valid WAV output (exit code 0)."],
  ["OmniVoice-Synthese wurde ohne Audiodaten beendet (Exit-Code 0).",
    "OmniVoice synthesis ended without audio data (exit code 0)."],
  ["OmniVoice lieferte keine gültige WAV-Ausgabe.", "OmniVoice did not produce valid WAV output."],
  ["OmniVoice-WAV-Kopf ist unerwartet groß.", "The OmniVoice WAV header is unexpectedly large."],
  ["OmniVoice-Stimmvorgabe ungültig. Bitte eine der vorgefertigten Stimmen wählen.",
    "OmniVoice voice instruction is invalid. Please choose one of the preset voices."],
  ["OmniVoice-Serverfehler während der Ausgabe: HTTP 500: failed",
    "OmniVoice server error during output: HTTP 500: failed"],
  ["OmniVoice-Konfiguration unvollständig: 'model' fehlt.",
    "OmniVoice configuration incomplete: 'model' is missing."],
  ["OmniVoice-Laufzeit fehlt: C:\\RealTTS\\bin\\omnivoice\\tts.exe. Bitte die Portable-Dateien prüfen.",
    "OmniVoice runtime is missing: C:\\RealTTS\\bin\\omnivoice\\tts.exe. Please check the portable files."],
  ["OmniVoice-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.",
    "OmniVoice model files are missing. Please download the model in the model manager."],
  ["OmniVoice-Modell ist nicht geladen.", "The OmniVoice model is not loaded."],
  ["Keine OmniVoice-Sprache für Stimme 'preset:en:1' hinterlegt.",
    "No OmniVoice language configured for voice 'preset:en:1'."],
  ["OmniVoice benötigt ein Transkript der Referenzaufnahme. Bitte die Referenzstimme mit dem gesprochenen Text neu hochladen.",
    "OmniVoice requires a transcript of the reference recording. Please upload the reference voice again with the spoken text."],
  // load cancel, service and browser runtime messages
  ["Modell-Laden abgebrochen: Stopp angefordert.", "Model loading cancelled: stop requested."],
  ["Das aktive Modell wird gerade heruntergeladen oder repariert. Bitte warten, bis der Vorgang beendet ist.",
    "The active model is currently being downloaded or repaired. Please wait until the operation has finished."],
  ["Das geladene Modell konnte nicht vor der Reparatur entladen werden. Bitte erneut versuchen.",
    "The loaded model could not be unloaded before the repair. Please try again."],
  ["Dieser Browser unterstützt keine Audiowiedergabe (Web Audio API fehlt).",
    "This browser does not support audio playback (Web Audio API missing)."],
  ["utterance fehlt.", "utterance is missing."],
  ["utterance_id fehlt.", "utterance_id is missing."],
  ["Ungültiger after-Wert.", "Invalid after value."],
  ["Ungültiger Wert für repair (true oder false erwartet).",
    "Invalid value for repair (true or false expected)."],
];

test("translateMessage translates Round-5 hardware, Qwen, OmniVoice and runtime errors", () => {
  for (const [de, en] of ROUND5_MESSAGES) {
    const translated = translateMessage(de, "en");
    assert.equal(translated, en, de);
    assert.equal(GERMAN_LEFTOVERS.test(translated), false, `German left in: ${translated}`);
    assert.equal(translateMessage(de, "de"), de);
  }
  // Already-covered messages still translate.
  assert.equal(translateMessage("Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).", "en"),
    "The reference recording is too short (at least 1 second required).");
  assert.equal(translateMessage("Modell „Test“ gelöscht.", "en"), "Model “Test” deleted.");
});

test("pollDelay polls slowly while idle and fast while busy or a task runs", () => {
  assert.equal(pollDelay(null), 350);
  assert.equal(pollDelay({ state: "idle" }), 1500);
  assert.equal(pollDelay({ state: "idle", task: null, task_active: false }), 1500);
  assert.equal(pollDelay({ state: "idle", task: { kind: "download", model_id: "m" } }), 350);
  assert.equal(pollDelay({ state: "idle", task_active: true }), 350);
  assert.equal(pollDelay({ state: "loading" }), 350);
  assert.equal(pollDelay({ state: "playing" }), 350);
});

test("audioPumpAction decides when to fetch, wait or stop", () => {
  assert.equal(audioPumpAction({ paused: true, hasContext: true, nextTime: 0, currentTime: 0 }), "wait");
  assert.equal(audioPumpAction({ paused: false, hasContext: false }), "stop");
  assert.equal(audioPumpAction({ paused: false, hasContext: true, nextTime: 10, currentTime: 7, leadLimit: 2.0 }), "wait");
  assert.equal(audioPumpAction({ paused: false, hasContext: true, nextTime: 10, currentTime: 8.5, leadLimit: 2.0 }), "fetch");
  assert.equal(audioPumpAction({ paused: false, hasContext: true, nextTime: 0, currentTime: 5 }), "fetch");
});

test("audioResponseAction flushes the prebuffer when done arrives with pending buffers", () => {
  // done arrives while 2 buffers are still waiting in the prebuffer and nothing is scheduled yet.
  const flush = audioResponseAction({ done: true }, { pendingBuffers: [1, 2], sources: new Set() });
  assert.equal(flush.action, "done");
  assert.equal(flush.flushPrebuffer, true);
  assert.equal(flush.finishNow, false);
  // done arrives while pending buffers exist and earlier sources are still playing.
  const both = audioResponseAction({ done: true }, { pendingBuffers: [1], sources: new Set(["a"]) });
  assert.equal(both.flushPrebuffer, true);
  assert.equal(both.finishNow, false);
  // done arrives with nothing pending and nothing playing: finish immediately.
  const empty = audioResponseAction({ done: true }, { pendingBuffers: [], sources: new Set() });
  assert.equal(empty.flushPrebuffer, false);
  assert.equal(empty.finishNow, true);
  // done arrives while the last scheduled source is still playing: wait for its onended.
  const playing = audioResponseAction({ done: true }, { pendingBuffers: [], sources: new Set(["a"]) });
  assert.equal(playing.finishNow, false);
});

test("audioResponseAction handles stale, pending, error, cancelled and chunk responses", () => {
  assert.equal(audioResponseAction({ stale: true }, {}).action, "stop");
  assert.equal(audioResponseAction({ pending: true }, {}).action, "continue");
  assert.equal(audioResponseAction({ done: true, error: "Synthese fehlgeschlagen" }, {}).action, "error");
  assert.equal(audioResponseAction({ done: true, error: "boom" }, {}).error, "boom");
  assert.equal(audioResponseAction({ done: true, cancelled: true }, {}).action, "stop");
  const chunk = audioResponseAction({ seq: 3, pcm: "AA==" }, { pendingBuffers: [], sources: new Set() });
  assert.equal(chunk.action, "chunk");
});

test("audioBufferDecision ignores buffers after stop/abort and prebuffers until the target", () => {
  assert.deepEqual(audioBufferDecision({ aborted: true, preBufferTarget: 4, started: false }, 1),
    { ignore: true, queue: false, flush: false });
  assert.deepEqual(audioBufferDecision({ superseded: true }, 1),
    { ignore: true, queue: false, flush: false });
  // Prebuffer: stays queued below target, flushes once the target is reached.
  assert.deepEqual(audioBufferDecision({ preBufferTarget: 4, started: false, bufferedSeconds: 1 }, 1.5),
    { ignore: false, queue: true, flush: false });
  assert.deepEqual(audioBufferDecision({ preBufferTarget: 4, started: false, bufferedSeconds: 3 }, 1.5),
    { ignore: false, queue: true, flush: true });
  // After start (or without prebuffer) chunks are scheduled immediately.
  assert.deepEqual(audioBufferDecision({ preBufferTarget: 4, started: true, bufferedSeconds: 0 }, 1.5),
    { ignore: false, queue: false, flush: false });
  assert.deepEqual(audioBufferDecision({ preBufferTarget: 0, started: false, bufferedSeconds: 0 }, 1.5),
    { ignore: false, queue: false, flush: false });
});

test("pause/resume state is shared across clients through the snapshot decision", () => {
  assert.deepEqual(playbackPauseDecision(true, "running"), { paused: true, suspend: true, resume: false });
  assert.deepEqual(playbackPauseDecision(true, "suspended"), { paused: true, suspend: false, resume: false });
  assert.deepEqual(playbackPauseDecision(false, "suspended"), { paused: false, suspend: false, resume: true });
  assert.deepEqual(playbackPauseDecision(false, "running"), { paused: false, suspend: false, resume: false });
  assert.deepEqual(playbackPauseDecision(true, null), { paused: true, suspend: false, resume: false });
  // Two clients follow the same shared server snapshot (client A pauses, client B sees it too).
  const clients = [{ ctxState: "running" }, { ctxState: "running" }];
  const pausedSnap = { state: "playing", paused: true };
  for (const client of clients) {
    assert.equal(snapshotPlayerAction(pausedSnap, true), "sync-pause");
    const decision = playbackPauseDecision(pausedSnap.paused, client.ctxState);
    assert.equal(decision.paused, true);
    assert.equal(decision.suspend, true);
    client.ctxState = "suspended";
  }
  const resumedSnap = { state: "playing", paused: false };
  for (const client of clients) {
    const decision = playbackPauseDecision(resumedSnap.paused, client.ctxState);
    assert.equal(decision.paused, false);
    assert.equal(decision.resume, true);
    client.ctxState = "running";
  }
});

test("snapshotPlayerAction stops local audio on idle/shutdown and keeps it during loading", () => {
  assert.equal(snapshotPlayerAction({ state: "idle" }, true), "stop");
  assert.equal(snapshotPlayerAction({ state: "shutdown" }, true), "stop");
  assert.equal(snapshotPlayerAction({ state: "playing" }, true), "sync-pause");
  assert.equal(snapshotPlayerAction({ state: "loading" }, true), "none");
  assert.equal(snapshotPlayerAction({ state: "idle" }, false), "none");
  assert.equal(snapshotPlayerAction({ state: "playing" }, false), "none");
  assert.equal(snapshotPlayerAction(null, true), "none");
});

test("shouldSendFinish skips duplicate, concurrent, aborted and superseded finishes", () => {
  assert.equal(shouldSendFinish({}, true), true);
  assert.equal(shouldSendFinish({ finishedSent: true }, true), false);
  assert.equal(shouldSendFinish({ finishing: true }, true), false);
  assert.equal(shouldSendFinish({ aborted: true }, true), false);
  assert.equal(shouldSendFinish({}, false), false);
  assert.equal(shouldSendFinish(null, true), false);
});

test("modelDetailSignature ignores poll-only changes like task progress", () => {
  const model = { id: "qwen-a", installed: false, have: 100 };
  const snap = { task: { kind: "download", model_id: "qwen-a", percent: 10 }, verify_result: null };
  const base = modelDetailSignature(model, snap, "en");
  assert.ok(base);
  assert.equal(modelDetailSignature(model, { ...snap, task: { ...snap.task, percent: 55 } }, "en"), base);
  assert.notEqual(modelDetailSignature(model, { ...snap, task: { kind: "verify", model_id: "qwen-a" } }, "en"), base);
  assert.notEqual(modelDetailSignature(model, { ...snap, task: null }, "en"), base);
  assert.notEqual(modelDetailSignature(model, { ...snap, verify_result: { model_id: "qwen-a", ok: false, messages: ["a.bin: Datei fehlt"] } }, "en"), base);
  assert.notEqual(modelDetailSignature(model, snap, "de"), base);
  assert.notEqual(modelDetailSignature({ ...model, installed: true }, snap, "en"), base);
  assert.notEqual(modelDetailSignature({ ...model, have: 200 }, snap, "en"), base);
  assert.notEqual(modelDetailSignature({ ...model, id: "qwen-b" }, snap, "en"), base);
  // Verify result for another model does not affect this model's detail signature.
  assert.equal(modelDetailSignature(model, { ...snap, verify_result: { model_id: "other", ok: false, messages: [] } }, "en"), base);
  assert.equal(modelDetailSignature(null, snap, "en"), null);
});

test("editedVoiceSpeedTarget applies the new speed only to the selected voice", () => {
  // Clone currently selected in any language.
  assert.equal(editedVoiceSpeedTarget(
    { kind: "clone", id: "c1", speed: 1.3 },
    { voiceId: "clone:c1:de", mode: "base", engine: "qwen" },
  ), 1.3);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "clone", id: "c1", speed: 1.3 },
    { voiceId: "clone:c2:de" },
  ), null);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "clone", id: "c1", speed: 1.3 },
    { voiceId: "qwen:vivian:de" },
  ), null);
  // OmniVoice design voice id prefix design:<id>:.
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d1", instruction: "female, low pitch", speed: 0.9 },
    { voiceId: "design:d1:en", engine: "omnivoice", mode: "voice_design" },
  ), 0.9);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d1", instruction: "female, low pitch", speed: 0.9 },
    { voiceId: "design:d2:en", engine: "omnivoice" },
  ), null);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d1", instruction: "female, low pitch", speed: 0.9 },
    { voiceId: "preset:en:1", engine: "omnivoice" },
  ), null);
  // Qwen VoiceDesign selection is the active instruction.
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d3", instruction: "warm female voice", speed: 1.2 },
    { engine: "qwen", mode: "voice_design", voiceId: "", instruct: "warm female voice" },
  ), 1.2);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d3", instruction: "warm female voice", speed: 1.2 },
    { engine: "qwen", mode: "voice_design", voiceId: "", instruct: "other voice" },
  ), null);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d3", instruction: "warm female voice", speed: 1.2 },
    { engine: "qwen", mode: "voice_design", voiceId: "", instruct: "" },
  ), null);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d3", instruction: "", speed: 1.2 },
    { engine: "qwen", mode: "voice_design", voiceId: "", instruct: "" },
  ), null);
  assert.equal(editedVoiceSpeedTarget(
    { kind: "design", id: "d3", instruction: "warm female voice", speed: 1.2 },
    { engine: "qwen", mode: "custom_voice", voiceId: "qwen:vivian:en", instruct: "warm female voice" },
  ), null);
  // Invalid speeds are ignored.
  assert.equal(editedVoiceSpeedTarget({ kind: "clone", id: "c1", speed: 0 }, { voiceId: "clone:c1:de" }), null);
  assert.equal(editedVoiceSpeedTarget({ kind: "clone", id: "c1", speed: "abc" }, { voiceId: "clone:c1:de" }), null);
});

test("selectionSuffix trims the cursor suffix and keeps the UTF-16 base", () => {
  assert.deepEqual(selectionSuffix("  Hello world.  ", 0), {
    text: "Hello world.", base: 2, start: 2, end: 14,
  });
  const middle = selectionSuffix("Hello world.", 6);
  assert.equal(middle.text, "world.");
  assert.equal(middle.base, 6);
  // Leading whitespace after the cursor moves the base without touching the document.
  const afterSpace = selectionSuffix("Hi.   Next sentence.  ", 4);
  assert.equal(afterSpace.text, "Next sentence.");
  assert.equal(afterSpace.base, 6);
  // Non-breaking spaces and Python whitespace are trimmed like AppService.speak.
  const nbsp = selectionSuffix("A.\u00a0Next.\u00a0", 2);
  assert.equal(nbsp.text, "Next.");
  assert.equal(nbsp.base, 3);
  const pySpace = selectionSuffix("A\u001cB", 1);
  assert.equal(pySpace.text, "B");
  assert.equal(pySpace.base, 2);
  // Python strip() does not treat BOM as whitespace.
  assert.equal(selectionSuffix("\ufeffHello", 0).text, "\ufeffHello");
  // Cursor at the end or whitespace-only suffix returns null (no request).
  assert.equal(selectionSuffix("abc", 3), null);
  assert.equal(selectionSuffix("   ", 0), null);
  assert.equal(selectionSuffix("abc   ", 3), null);
  assert.equal(selectionSuffix("abc", 99), null);
  assert.equal(selectionSuffix("   abc", 0).base, 3);
});

test("selectionSuffix handles repeated text and emoji without splitting surrogate pairs", () => {
  const repeated = "Echo. Echo.";
  const second = repeated.indexOf("Echo.", repeated.indexOf("Echo.") + 1);
  const suffix = selectionSuffix(repeated, second);
  assert.equal(suffix.text, "Echo.");
  assert.equal(suffix.base, second);
  assert.notEqual(suffix.base, 0);
  // Emoji before the cursor stays intact and only the suffix is returned.
  const emoji = "😀 Echo. Echo.";
  const emojiSecond = emoji.indexOf("Echo.", emoji.indexOf("Echo.") + 1);
  assert.equal(selectionSuffix(emoji, emojiSecond).base, emojiSecond);
  assert.equal(selectionSuffix(emoji, emojiSecond).text, "Echo.");
  // Cursor index between the surrogate halves moves back to the start of the pair.
  assert.deepEqual(selectionSuffix("😀 x", 1), { text: "😀 x", base: 0, start: 0, end: 4 });
  assert.equal(selectionSuffix("😀 x", 2).base, 3);
  assert.equal(utf16ToCp("😀a", 3), 2);
  assert.equal(utf16ToCp("😀a", 2), 1);
  assert.equal(cpToUtf16("😀a", 0, 2), 3);
});

test("selectionLeftEdge uses the left edge for normal and reverse selections", () => {
  assert.equal(selectionLeftEdge(2, 9), 2);
  assert.equal(selectionLeftEdge(9, 2), 2);
  assert.equal(selectionLeftEdge(4, 4), 4);
  assert.equal(selectionLeftEdge(-3, 5), 0);
  assert.equal(selectionLeftEdge(undefined, 5), 0);
  assert.equal(selectionLeftEdge(5, undefined), 5);
});

test("normalizeNewlines converts CRLF and CR imports to LF", () => {
  assert.equal(normalizeNewlines("a\r\nb\rc\n"), "a\nb\nc\n");
  assert.equal(normalizeNewlines(null), "");
  const imported = normalizeNewlines("Erste Zeile.\r\nZweite Zeile.\r\n");
  const suffix = selectionSuffix(imported, imported.indexOf("Zweite"));
  assert.equal(suffix.text, "Zweite Zeile.");
  assert.equal(imported.includes("\r"), false);
});

test("selectionSuffix handles a 200k document without scanning from the front", () => {
  const big = "Der Wind wehte über das Feld. Am Abend kam der Regen.\n".repeat(3000);
  assert.ok(big.length > 150000);
  const start = big.indexOf("Am Abend", 120000);
  const suffix = selectionSuffix(big, start);
  assert.ok(suffix);
  assert.equal(suffix.base, start);
  assert.ok(suffix.text.startsWith("Am Abend kam der Regen."));
  assert.equal(suffix.text.endsWith("\n"), false);
  const full = selectionSuffix(big, 0);
  assert.equal(full.base, 0);
  assert.equal(full.text, big.slice(0, big.trimEnd().length));
});

test("makeChapterSession returns 32 hex chars from crypto.getRandomValues", () => {
  let used = false;
  const bytes = new Uint8Array(16);
  const session = makeChapterSession({
    getRandomValues(array) {
      used = true;
      for (let i = 0; i < array.length; i += 1) array[i] = i;
      return array;
    },
  });
  assert.equal(used, true);
  assert.equal(session, "000102030405060708090a0b0c0d0e0f");
  assert.equal(session.length, 32);
  assert.match(session, /^[0-9a-f]{32}$/);
  assert.match(makeChapterSession(null), /^[0-9a-f]{32}$/);
});

test("makeRequestId returns distinct 32-hex ids from crypto.getRandomValues", () => {
  const requestId = makeRequestId({
    getRandomValues(array) {
      for (let i = 0; i < array.length; i += 1) array[i] = 0xA0 + i;
      return array;
    },
  });
  assert.equal(requestId, "a0a1a2a3a4a5a6a7a8a9aaabacadaeaf");
  assert.match(requestId, /^[0-9a-f]{32}$/);
  const ids = new Set(Array.from({ length: 50 }, () => makeRequestId(null)));
  assert.equal(ids.size, 50);
  for (const id of ids) assert.match(id, /^[0-9a-f]{32}$/);
});

test("modelCleanupState shows cleanup for installed models and leftover partial downloads only", () => {
  assert.deepEqual(modelCleanupState({ installed: true, have: 100, part_files: 0 }),
    { visible: true, partial: false, installed: true, have: 100, partFiles: 0 });
  assert.deepEqual(modelCleanupState({ installed: false, have: 60, part_files: 1 }),
    { visible: true, partial: true, installed: false, have: 60, partFiles: 1 });
  assert.deepEqual(modelCleanupState({ installed: false, have: 4, part_files: 0 }),
    { visible: true, partial: true, installed: false, have: 4, partFiles: 0 });
  assert.deepEqual(modelCleanupState({ installed: false, have: 0, part_files: 2 }),
    { visible: true, partial: true, installed: false, have: 0, partFiles: 2 });
  assert.deepEqual(modelCleanupState({ installed: false, have: 0, part_files: 0 }),
    { visible: false, partial: false, installed: false, have: 0, partFiles: 0 });
  assert.deepEqual(modelCleanupState({ installed: false, have: -5, part_files: "x" }),
    { visible: false, partial: false, installed: false, have: 0, partFiles: 0 });
  assert.deepEqual(modelCleanupState(null),
    { visible: false, partial: false, installed: false, have: 0, partFiles: 0 });
});

test("pause parsing validates integers, missing fields, unknown keys and range", () => {
  assert.equal(parsePauseMillis(0), 0);
  assert.equal(parsePauseMillis(10000), 10000);
  assert.equal(parsePauseMillis(" 200 "), 200);
  assert.equal(parsePauseMillis(""), null);
  assert.equal(parsePauseMillis("1.5"), null);
  assert.equal(parsePauseMillis(1.5), null);
  assert.equal(parsePauseMillis(-1), null);
  assert.equal(parsePauseMillis(10001), null);
  assert.equal(parsePauseMillis(true), null);
  assert.equal(parsePauseMillis(NaN), null);
  assert.equal(parsePauseMillis(Infinity), null);
  assert.equal(parsePauseMillis(null), null);

  assert.deepEqual(parsePauses(null), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parsePauses({}), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parsePauses({ line: 100, paragraph: 200 }), { sentence: 0, line: 100, paragraph: 200 });
  assert.deepEqual(parsePauses({ sentence: 0, line: 10000, paragraph: 250 }), { sentence: 0, line: 10000, paragraph: 250 });
  assert.equal(parsePauses({ extra: 1 }), null);
  assert.equal(parsePauses({ sentence: -1 }), null);
  assert.equal(parsePauses({ sentence: 1.5 }), null);
  assert.equal(parsePauses({ sentence: true }), null);
  assert.equal(parsePauses({ sentence: "100" }), null);
  assert.equal(parsePauses({ sentence: 10001 }), null);
  assert.equal(parsePauses({ sentence: NaN }), null);
  assert.equal(parsePauses({ sentence: Infinity }), null);
});

test("pause preferences round-trip with version 1 and reject stale or corrupt storage", () => {
  const pauses = { sentence: 50, line: 100, paragraph: 200 };
  const stored = serializePauseSettings(pauses);
  assert.equal(stored, '{"version":1,"sentence":50,"line":100,"paragraph":200}');
  assert.deepEqual(parseStoredPauseSettings(stored), pauses);
  assert.equal(serializePauseSettings({ sentence: -5 }), null);
  assert.equal(serializePauseSettings({ bad: 1 }), null);
  assert.deepEqual(parseStoredPauseSettings(null), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parseStoredPauseSettings("not json"), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parseStoredPauseSettings('{"version":2,"line":100}'), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parseStoredPauseSettings('{"version":1,"line":100,"x":1}'), { sentence: 0, line: 0, paragraph: 0 });
  assert.deepEqual(parseStoredPauseSettings('{"version":1,"line":100}'), { sentence: 0, line: 100, paragraph: 0 });
});

test("generation capabilities expose only verified controls and validate seeds", () => {
  const caps = { seed: { min: -5, max: 42 } };
  assert.deepEqual(visibleAdvancedControls(caps), [{ id: "seed", type: "integer", min: -5, max: 42 }]);
  assert.deepEqual(visibleAdvancedControls({}), []);
  assert.deepEqual(visibleAdvancedControls({ seed: { min: 10, max: 5 } }), []);
  assert.deepEqual(visibleAdvancedControls({ seed: { min: 0.5, max: 5 } }), []);
  assert.deepEqual(visibleAdvancedControls({ steps: { min: 1, max: 64 } }), []);
  assert.deepEqual(visibleAdvancedControls(null), []);

  assert.deepEqual(validateGeneration({}, caps), { ok: true, generation: {} });
  assert.deepEqual(validateGeneration({ seed: 0 }, caps), { ok: true, generation: { seed: 0 } });
  assert.deepEqual(validateGeneration({ seed: -5 }, caps), { ok: true, generation: { seed: -5 } });
  assert.deepEqual(validateGeneration({ seed: 42 }, caps), { ok: true, generation: { seed: 42 } });
  assert.deepEqual(validateGeneration({ seed: null }, caps), { ok: true, generation: {} });
  assert.equal(validateGeneration({ seed: 43 }, caps).error, "range");
  assert.equal(validateGeneration({ seed: -6 }, caps).error, "range");
  assert.equal(validateGeneration({ seed: 1.5 }, caps).error, "invalid");
  assert.equal(validateGeneration({ seed: NaN }, caps).error, "invalid");
  assert.equal(validateGeneration({ seed: Infinity }, caps).error, "invalid");
  assert.equal(validateGeneration({ seed: true }, caps).error, "invalid");
  assert.equal(validateGeneration({ seed: "5" }, caps).error, "invalid");
  assert.equal(validateGeneration({ steps: 10 }, caps).error, "unsupported");
  assert.equal(validateGeneration({ seed: 5 }, {}).error, "unsupported");
  assert.equal(validateGeneration({ seed: 5 }, { seed: { min: 10, max: 5 } }).error, "unsupported");
  assert.equal(validateGeneration(null, caps).ok, true);
});

test("generationCapabilitiesFor reads the model map", () => {
  const snap = { generation_capabilities: { modelA: { seed: { min: 0, max: 9 } }, modelB: {} } };
  assert.deepEqual(generationCapabilitiesFor(snap, "modelA"), { seed: { min: 0, max: 9 } });
  assert.deepEqual(generationCapabilitiesFor(snap, "modelB"), {});
  assert.deepEqual(generationCapabilitiesFor(snap, "missing"), {});
  assert.deepEqual(generationCapabilitiesFor({}, "modelA"), {});
  assert.deepEqual(generationCapabilitiesFor(null, "modelA"), {});
});

test("startupPlan enables the prebuffer only for OmniVoice and Qwen", () => {
  const qwen = startupPlan({ engine: "qwen", prebuffer: true, bufferSeconds: 4 });
  assert.deepEqual(qwen, { useBuffer: true, preBufferTarget: 4, leadLimit: 5 });
  const omni = startupPlan({ engine: "omnivoice", prebuffer: true, bufferSeconds: 8 });
  assert.equal(omni.useBuffer, true);
  assert.equal(omni.preBufferTarget, 8);
  assert.equal(omni.leadLimit, 9);
  // OmniVoice keeps its 8 s base lead even with a smaller buffer.
  const omniSmall = startupPlan({ engine: "omnivoice", prebuffer: true, bufferSeconds: 4 });
  assert.equal(omniSmall.preBufferTarget, 4);
  assert.equal(omniSmall.leadLimit, 8);
  const piper = startupPlan({ engine: "piper", prebuffer: true, bufferSeconds: 4 });
  assert.deepEqual(piper, { useBuffer: false, preBufferTarget: 0, leadLimit: 2 });
  const other = startupPlan({ engine: "other", prebuffer: true, bufferSeconds: 4 });
  assert.deepEqual(other, { useBuffer: false, preBufferTarget: 0, leadLimit: 2 });
  const noBuffer = startupPlan({ engine: "qwen", prebuffer: false, bufferSeconds: 4 });
  assert.deepEqual(noBuffer, { useBuffer: false, preBufferTarget: 0, leadLimit: 2 });
  // Buffer seconds are rounded and clamped to 4..12.
  const clampedHigh = startupPlan({ engine: "qwen", prebuffer: true, bufferSeconds: 30 });
  assert.equal(clampedHigh.preBufferTarget, 12);
  assert.equal(clampedHigh.leadLimit, 13);
  const clampedLow = startupPlan({ engine: "qwen", prebuffer: true, bufferSeconds: 1 });
  assert.equal(clampedLow.preBufferTarget, 4);
  assert.equal(clampedLow.leadLimit, 5);
  const rounded = startupPlan({ engine: "qwen", prebuffer: true, bufferSeconds: 6.6 });
  assert.equal(rounded.preBufferTarget, 7);
  assert.equal(rounded.leadLimit, 8);
  assert.deepEqual(startupPlan(null), { useBuffer: false, preBufferTarget: 0, leadLimit: 2 });
});

test("scheduleGap reports real shortfalls including the scheduling margin but not silence", () => {
  assert.equal(scheduleGap(null, 10), 0);
  assert.equal(scheduleGap(10, 10), 0);
  assert.equal(scheduleGap(10, 9.5), 0);
  assert.ok(Math.abs(scheduleGap(10, 10.06) - 0.06) < 1e-9);
  assert.equal(scheduleGap(10, 10.06, true), 0);
  assert.equal(scheduleGap(10, NaN), 0);
  assert.equal(scheduleGap(NaN, 10), 0);
  assert.equal(scheduleGap(10, 10.0005), 0);
});

test("translateMessage covers new chapter, pause and generation validation messages", () => {
  assert.equal(translateMessage("Ungültige Kapitel-Sitzung (X-Chapter-Session muss aus genau 32 Hexzeichen bestehen).", "en"),
    "Invalid chapter session (X-Chapter-Session must be exactly 32 hex characters).");
  assert.equal(translateMessage("Kapitel ist noch nicht fertig vorbereitet.", "en"),
    "The chapter is not fully prepared yet.");
  assert.equal(translateMessage("Unbekanntes Kapitel.", "en"), "Unknown chapter.");
  assert.equal(translateMessage("Kein Zugriff auf die Wiedergabe dieses Kapitels.", "en"),
    "No access to playback of this chapter.");
  assert.equal(translateMessage("Ungültige Pauseneinstellungen (Objekt erwartet).", "en"),
    "Invalid pause settings (object expected).");
  assert.equal(translateMessage("Unbekannte Pauseneinstellung: 'speed'.", "en"),
    "Unknown pause setting: 'speed'.");
  assert.equal(translateMessage("Pause „sentence“ muss eine ganze Zahl in Millisekunden sein.", "en"),
    "Pause “sentence” must be an integer in milliseconds.");
  assert.equal(translateMessage("Pause „line“ muss zwischen 0 und 10000 ms liegen.", "en"),
    "Pause “line” must be between 0 and 10000 ms.");
  assert.equal(translateMessage("Ungültiger Ursprung (origin muss eine nichtnegative ganze Zahl sein).", "en"),
    "Invalid origin (origin must be a non-negative integer).");
  assert.equal(translateMessage("Unbekannte Generierungseinstellung: 'steps'", "en"),
    "Unknown generation setting: 'steps'");
  assert.equal(translateMessage("seed muss zwischen 0 und 2147483647 liegen", "en"),
    "seed must be between 0 and 2147483647");
  assert.equal(translateMessage("Ungültiger gaps-Wert.", "en"), "Invalid gaps value.");
  assert.equal(translateMessage("Ungültiger last_seq.", "en"), "Invalid last_seq.");
  // German mode stays untouched.
  assert.equal(translateMessage("Unbekanntes Kapitel.", "de"), "Unbekanntes Kapitel.");
});

test("static UI exposes icon transport, files tab and audiobook tab without playback-mode remnants", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const dir = path.join(__dirname, "..", "app", "web", "static");
  const html = fs.readFileSync(path.join(dir, "index.html"), "utf8");
  const app = fs.readFileSync(path.join(dir, "app.js"), "utf8");
  const css = fs.readFileSync(path.join(dir, "styles.css"), "utf8");
  const helpers = fs.readFileSync(path.join(dir, "helpers.js"), "utf8");

  for (const selector of ["chapterCard", "chapterList", "chapterOffer", "chapterStatus"]) {
    assert.equal(html.includes(selector), false, `index.html still contains ${selector}`);
    assert.equal(app.includes(selector), false, `app.js still contains ${selector}`);
  }
  assert.equal(css.includes(".chapter-card"), false);

  const readStart = html.indexOf('id="tab-read"');
  const audiobookStart = html.indexOf('id="tab-audiobook"');
  const modelsStart = html.indexOf('id="tab-models"');
  const voicesStart = html.indexOf('id="tab-voices"');
  const settingsStart = html.indexOf('id="tab-settings"');
  const advancedIndex = html.indexOf('id="advancedPanel"');
  const storageNoteIndex = html.indexOf('data-i18n="settings.storageNote"');
  assert.ok(readStart > 0 && audiobookStart > readStart && modelsStart > audiobookStart && voicesStart > modelsStart && settingsStart > voicesStart,
    "tab panels must be ordered read, audiobook, models, voices, settings");
  assert.ok(advancedIndex > settingsStart && advancedIndex > storageNoteIndex,
    "advancedPanel must live inside #tab-settings after the storage note");
  assert.ok(html.slice(settingsStart).includes('id="advancedPanel"'),
    "advancedPanel missing from the Settings tab");
  assert.equal(html.slice(readStart, modelsStart).includes("advancedPanel"), false,
    "advancedPanel must not remain in the Read tab");
  assert.ok(html.includes('<section id="advancedPanel" class="advanced-panel settings-section" hidden>'),
    "advancedPanel must be a normal section");
  assert.equal(html.includes("<details"), false, "index.html must not contain <details>");
  assert.equal(html.includes("<summary"), false, "index.html must not contain <summary>");
  const advancedSlice = html.slice(advancedIndex, html.indexOf("</section>", html.indexOf("advanced.hint")));
  assert.equal(advancedSlice.includes("advancedPanel") && advancedSlice.includes("advancedControls"), true);
  assert.ok(html.slice(advancedIndex).includes("</section>") && !html.slice(advancedIndex).includes("<details"),
    "advancedPanel section must not wrap a details element");
  assert.equal(css.includes(".advanced-panel summary"), false, "CSS still styles .advanced-panel summary");
  assert.equal(/\.advanced-panel\s*\{[^}]*dashed/.test(css), false, "advanced-panel must not use dashed box look");
  assert.equal(html.includes('id="tab-settings"') && html.indexOf('id="advancedPanel"') > html.indexOf('data-i18n="settings.storageNote"'),
    true, "advancedPanel must sit at the end of the Settings card");

  const readSlice = html.slice(readStart, audiobookStart);
  for (const marker of ["modelList", "modelSearch", "librarySummary", "sidebar", "<aside"]) {
    assert.equal(readSlice.includes(marker), false, `Read tab still contains model library marker ${marker}`);
  }
  assert.ok(readSlice.includes('id="activeModelSelect"'), "activeModelSelect missing from Read tab");
  assert.equal(html.includes("activeModelName"), false, "activeModelName must be removed");
  assert.equal(app.includes("activeModelName"), false, "app.js still references activeModelName");

  const readBtnIndex = html.indexOf('id="tabBtnRead"');
  const audiobookBtnIndex = html.indexOf('id="tabBtnAudiobook"');
  const modelsBtnIndex = html.indexOf('id="tabBtnModels"');
  const voicesBtnIndex = html.indexOf('id="tabBtnVoices"');
  assert.ok(readBtnIndex > 0 && audiobookBtnIndex > readBtnIndex && modelsBtnIndex > audiobookBtnIndex && voicesBtnIndex > modelsBtnIndex,
    "tab buttons must be ordered read, audiobook, models, voices");
  assert.ok(html.includes('id="tabBtnAudiobook"') && html.includes('data-tab="audiobook"')
    && html.includes('aria-controls="tab-audiobook"'), "Audiobook tab button attributes missing");
  assert.ok(html.includes('id="tabBtnModels"') && html.includes('data-tab="models"')
    && html.includes('aria-controls="tab-models"'), "Model Library tab button attributes missing");
  const modelsSlice = html.slice(modelsStart, voicesStart);
  for (const id of ["modelList", "modelSearch", "librarySummary", "taskBox", "downloadBtn", "activateBtn", "verifyBtn", "deleteBtn", "modelInfoBtn"]) {
    assert.ok(modelsSlice.includes(`id="${id}"`), `#tab-models missing ${id}`);
  }
  const filterChips = [...modelsSlice.matchAll(/data-filter="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(filterChips, ["all", "installed", "cpu", "gpu", "other"], "filter chips must be all/installed/cpu/gpu/other");
  assert.equal(modelsSlice.includes("detailToggle") || modelsSlice.includes('id="modelDetail"'), false,
    "old inline detail toggle must be gone");
  assert.ok(html.includes('id="modelInfoDialog"') && html.includes('id="modelInfoCloseBtn"')
    && html.includes('id="modelInfoTitle"') && html.includes('id="modelInfoBody"'),
    "model info dialog missing");
  assert.equal(html.includes("detailToggle") || html.includes('id="modelDetail"'), false,
    "old inline detail toggle markup must be removed");
  assert.equal(app.includes("detailToggle") || app.includes("detailsOpen") || app.includes("applyDetailVisibility"),
    false, "app.js still references old inline detail toggle");
  assert.ok(app.includes("modelInfoDialog") && app.includes("modelInfoBtn") && app.includes("modelInfoCloseBtn"),
    "app.js missing model info dialog wiring");
  assert.ok(html.includes('id="activeModelSelect"') && modelsSlice.includes("id=\"modelList\""));

  const renderAdvancedSlice = app.slice(app.indexOf("function renderAdvancedPanel()"));
  const renderAdvancedEnd = renderAdvancedSlice.indexOf("\n  }");
  const renderAdvancedBody = renderAdvancedSlice.slice(0, renderAdvancedEnd > 0 ? renderAdvancedEnd : 2000);
  assert.ok(renderAdvancedBody.includes("loaded_model"), "renderAdvancedPanel must use loaded_model");
  assert.ok(renderAdvancedBody.includes("generationCapabilitiesFor") && renderAdvancedBody.includes("visibleAdvancedControls"),
    "renderAdvancedPanel must check generation capabilities of the loaded model");
  assert.equal(renderAdvancedBody.includes("active_model"), false,
    "renderAdvancedPanel must not rely on active_model alone");

  for (const key of ["nav.read", "nav.models", "filter.cpu", "filter.gpu", "filter.other", "meta.other", "feat.other"]) {
    assert.ok(app.includes(`"${key}"`), `missing i18n key ${key}`);
  }
  assert.ok(app.includes('"nav.read": "Read"') && app.includes('"nav.read": "Vorlesen"'),
    "nav.read must be EN Read / DE Vorlesen");
  assert.ok(app.includes('"nav.models": "Model Library"') && app.includes('"nav.models": "Modellbibliothek"'),
    "nav.models i18n missing");
  assert.ok(app.includes('"filter.cpu": "CPU"') && app.includes('"filter.gpu": "GPU"'),
    "filter.cpu/gpu i18n missing");
  assert.ok(app.includes('"filter.other": "Others"') && app.includes('"filter.other": "Andere"'),
    "filter.other i18n missing");
  assert.ok(app.includes('"meta.other": "Others"') && app.includes('"meta.other": "Andere"')
    && app.includes("modelIsOther"), "other category UI missing");
  assert.equal(app.includes('"filter.piper"') || app.includes('"filter.cloning"'),
    false, "old piper/cloning filter keys must be removed");

  assert.equal(html.includes("modeSelect"), false);
  assert.equal(app.includes("modeSelect"), false);
  assert.ok(app.includes("audiobook") && html.includes('id="tab-audiobook"'), "Audiobook tab must be present");
  assert.equal(css.includes("#modeField"), false);
  assert.equal(html.includes("pauseLabel"), false);

  for (const dead of ["modeToggle", "realtts-playback-mode", "mode.liveShort", "mode.balancedShort",
    "balanced", "feedbackReport", "/api/feedback"]) {
    assert.equal(html.includes(dead), false, `index.html still contains ${dead}`);
    assert.equal(app.includes(dead), false, `app.js still contains ${dead}`);
    assert.equal(helpers.includes(dead), false, `helpers.js still contains ${dead}`);
  }
  assert.equal(html.includes('role="switch"'), false, "index.html still contains role=switch");
  assert.ok(html.includes('id="themeToggle"'), "themeToggle missing from topbar");
  assert.ok(html.includes('data-tab="files"') && html.includes('id="tab-files"') && html.includes('id="fileList"'));

  const transportStart = html.indexOf('<div class="transport">');
  const transportEnd = html.indexOf("</div>", transportStart);
  const transport = html.slice(transportStart, transportEnd);
  assert.ok(transport.includes('id="speakBtn"') && transport.includes('id="prepareBtn"'));
  assert.ok(transport.includes('id="pauseBtn"') && transport.includes('id="stopBtn"'));
  const transportOrder = ['id="speakBtn"', 'id="pauseBtn"', 'id="stopBtn"', 'id="prepareBtn"']
    .map((needle) => transport.indexOf(needle));
  assert.ok(transportOrder.every((pos, i) => pos >= 0 && (i === 0 || pos > transportOrder[i - 1])),
    "transport order must be Play, Pause, Stop, Render");
  assert.ok(/\.transport #prepareBtn\s*\{[^}]*margin-left:\s*auto/.test(css),
    "Render button must be right-aligned");
  assert.ok(/\.transport \.btn\s*\{\s*flex:\s*0 0 auto/.test(css),
    "transport buttons must keep their natural width");
  assert.ok(transport.includes('data-i18n-aria-label="transport.read"'));
  assert.ok(transport.includes('data-i18n-aria-label="transport.pause"'));
  assert.ok(transport.includes('data-i18n-aria-label="transport.stop"'));
  assert.equal(/id="speakBtn"[\s\S]*?data-i18n="transport\.read"/.test(transport), false);
  assert.equal(/id="pauseBtn"[\s\S]*?data-i18n="transport\.pause"/.test(transport), false);
  assert.equal(/id="stopBtn"[\s\S]*?data-i18n="transport\.stop"/.test(transport), false);
  assert.ok(transport.includes('data-i18n="chapter.prepare"'));
  assert.ok(transport.includes('data-i18n="chapter.prepare">Render</button>'));
  assert.equal((html.match(/id="speakBtn"/g) || []).length, 1, "exactly one speakBtn expected");
  const speakStart = transport.indexOf('<button id="speakBtn"');
  const speakButton = transport.slice(speakStart, transport.indexOf("</button>", speakStart));
  assert.ok(speakButton.includes('class="btn primary big icon-only"'), "speakBtn must stay icon-only");
  assert.ok(/<svg[^>]*aria-hidden="true"><path d="M7 4\.8/.test(speakButton), "speakBtn must keep the play icon");
  assert.equal(/<span|transport\.readHere|speakHere/.test(speakButton), false,
    "speakBtn must not contain a visible label or old read-from-here markup");
  for (const dead of ["speakHereBtn", "onSpeakHere", "transport.readHere", "error.noTextAfterCursor", "Read from here", "Ab hier vorlesen"]) {
    assert.equal(html.includes(dead), false, `index.html still contains ${dead}`);
    assert.equal(app.includes(dead), false, `app.js still contains ${dead}`);
  }
  const onSpeakStart = app.indexOf("async function onSpeak()");
  const onSpeakEnd = app.indexOf("async function playPronunciation", onSpeakStart);
  assert.ok(onSpeakStart > 0 && onSpeakEnd > onSpeakStart, "onSpeak function missing");
  const onSpeakBody = app.slice(onSpeakStart, onSpeakEnd);
  assert.ok(onSpeakBody.includes("selectionLeftEdge(input.selectionStart, input.selectionEnd)"),
    "onSpeak must read from the caret position");
  assert.ok(/selectionSuffix\(full,\s*startIndex\)\s*\|\|\s*selectionSuffix\(full,\s*0\)/.test(onSpeakBody),
    "onSpeak must fall back to the start when no readable suffix follows the caret");
  assert.ok(/speakBtn"\)\.addEventListener\("mousedown",\s*\(event\)\s*=>\s*event\.preventDefault\(\)\)/.test(app),
    "speakBtn mousedown must preserve editor focus and caret");
  const prepareStart = app.indexOf("async function onPrepareChapter()");
  const prepareEnd = app.indexOf("\n  }", prepareStart);
  assert.ok(prepareStart > 0 && prepareEnd > prepareStart, "onPrepareChapter function missing");
  assert.ok(app.slice(prepareStart, prepareEnd).includes("selectionSuffix(full, 0)"),
    "Render must keep rendering the whole text from 0");
  assert.ok(/\.text-input\s*\{[^}]*caret-color:\s*var\(--danger\)/.test(css),
    "text area must show a red caret via caret-color");

  for (const key of ["nav.files", "files.title", "files.hint", "files.empty", "files.loading",
    "files.play", "files.download", "files.delete", "files.deleteConfirm", "files.deleted", "files.error",
    "advanced.title", "advanced.seedRange"]) {
    assert.ok(app.includes(`"${key}"`), `missing i18n key ${key}`);
  }
  assert.ok(app.includes('"advanced.seedPlaceholder": "Random (each generation)"'));
  assert.ok(app.includes('"advanced.seedEffectiveDefault": "Effective: random per generation"'));
  assert.ok(app.includes('"advanced.hint": "Only options verified for the active model and backend are shown. Leave the seed empty to use a random seed for each generation; enter an integer to send a fixed seed."'));
  assert.ok(app.includes('"advanced.seedPlaceholder": "Zufällig (jede Generierung)"'));
  assert.ok(app.includes('"advanced.seedEffectiveDefault": "Wirksam: zufällig pro Generierung"'));
  assert.ok(app.includes('"advanced.hint": "Es werden nur geprüfte Optionen für das aktive Modell und Backend angezeigt. Seed leer lassen für einen zufälligen Seed bei jeder Generierung; eine Ganzzahl setzt einen festen Seed."'));
  assert.equal(app.includes('"advanced.seedPlaceholder": "Engine default"'), false);
  assert.equal(app.includes('"advanced.seedEffectiveDefault": "Effective: engine default"'), false);
  assert.ok(app.includes('"chapter.prepare": "Render"') && app.includes('"chapter.prepare": "Rendern"'),
    "chapter.prepare must be EN Render / DE Rendern");
  assert.ok(app.includes('"chapter.preparing": "Rendering …"') && app.includes('"chapter.preparing": "Wird gerendert …"'),
    "chapter.preparing must be EN Rendering … / DE Wird gerendert …");
  assert.ok(app.includes('"chapter.preparedToast": "Rendering started."') && app.includes('"chapter.preparedToast": "Rendern gestartet."'),
    "chapter.preparedToast must be EN Rendering started. / DE Rendern gestartet.");
  assert.equal(app.includes('"Prepare text"') || app.includes('"Text vorbereiten"'),
    false, "old Prepare text labels must be removed");
  assert.ok(app.includes('data-i18n-aria-label'));
  assert.ok(app.includes("/api/files"));
  assert.ok(app.includes("/api/files/audio"));
  assert.ok(app.includes("/api/files/delete"));
  assert.ok(app.includes('"X-App-Token": TOKEN'));
  assert.ok(css.includes(".file-item") && css.includes(".btn.icon-only"));
  assert.equal(css.includes(".mode-toggle"), false, "styles.css still contains .mode-toggle");
  // Files tab shared player bar (static, before the file list and outside the rows).
  const filesStart = html.indexOf('id="tab-files"');
  const fileListIndex = html.indexOf('id="fileList"');
  const filesPlayerSlice = html.slice(filesStart, fileListIndex);
  for (const id of ["filePlayer", "filePlayerTitle", "filePauseBtn", "fileStopBtn", "fileSeek",
    "fileTimeCurrent", "fileTimeTotal", "fileVolume", "fileVolumeValue"]) {
    assert.ok(filesPlayerSlice.includes(`id="${id}"`), `#tab-files player bar missing ${id}`);
  }
  assert.ok(filesPlayerSlice.includes('id="filePlayer"') && /id="filePlayer"[^>]*role="group"/.test(filesPlayerSlice),
    "file player bar must be a role=group");
  assert.ok(filesPlayerSlice.includes('data-i18n-aria-label="files.player"'), "file player aria-label key missing");
  assert.ok(/id="fileSeek"[^>]*data-i18n-aria-label="files\.seek"/.test(filesPlayerSlice), "file seek aria-label key missing");
  assert.ok(/id="fileSeek"[^>]*type="range"[^>]*min="0"/.test(filesPlayerSlice), "fileSeek must be a range input");
  assert.ok(/id="fileSeek"[^>]*max="0"[^>]*value="0"[^>]*disabled/.test(filesPlayerSlice), "fileSeek must start disabled at 0");
  assert.ok(/id="filePauseBtn"[^>]*disabled/.test(filesPlayerSlice), "filePauseBtn must start disabled");
  assert.ok(/id="fileStopBtn"[^>]*disabled/.test(filesPlayerSlice), "fileStopBtn must start disabled");
  assert.ok(/id="fileVolume"[^>]*min="0"[^>]*max="100"[^>]*step="5"[^>]*value="100"/.test(filesPlayerSlice),
    "fileVolume must default to 100 % and start enabled");
  assert.equal(/id="fileVolume"[^>]*disabled/.test(filesPlayerSlice), false, "fileVolume must start enabled");
  assert.ok(css.includes(".file-player"), "styles.css missing .file-player styles");
  for (const key of ["files.player", "files.playerIdle", "files.seek"]) {
    assert.ok(app.includes(`"${key}"`), `missing i18n key ${key}`);
  }
  assert.ok(app.includes('"files.player": "File playback"') && app.includes('"files.player": "Dateiwiedergabe"'),
    "files.player must be EN File playback / DE Dateiwiedergabe");
  assert.ok(app.includes('"files.playerIdle": "No file playing"') && app.includes('"files.playerIdle": "Keine Datei wird abgespielt"'),
    "files.playerIdle must be EN/DE");
  assert.ok(app.includes('"files.seek": "Playback position"') && app.includes('"files.seek": "Wiedergabeposition"'),
    "files.seek must be EN/DE");
  for (const marker of ["filePauseBtn", "fileStopBtn", "fileSeek", "fileVolume", "renderFilePlayer", "seekFilePlayback",
    "toggleFilePause", "setFileVolume"]) {
    assert.ok(app.includes(marker), `app.js missing Files player wiring ${marker}`);
  }
  const renderFilesStart = app.indexOf("function renderFiles()");
  const renderFilesBody = app.slice(renderFilesStart, app.indexOf("async function loadFiles()", renderFilesStart));
  const actionOrder = ['t("files.play")', 't("files.download")', 't("files.delete")']
    .map((needle) => renderFilesBody.indexOf(needle));
  assert.ok(actionOrder.every((pos, i) => pos >= 0 && (i === 0 || pos > actionOrder[i - 1])),
    "file rows must keep Play, Download, Delete order");
  assert.equal((renderFilesBody.match(/t\("files\.play"\)/g) || []).length, 1,
    "Play button must only be rendered in the file row");
  // Prepared WAVs already contain speed and pauses; the Files player must not re-scale them.
  assert.equal(app.includes("playbackRate"), false, "app.js must not set playbackRate");
  const playFileBody = app.slice(app.indexOf("async function playFile("), app.indexOf("async function downloadFile("));
  assert.ok(playFileBody.includes("/api/files/audio") || playFileBody.includes("fileAudioUrl"));
  assert.equal(playFileBody.includes("response.blob"), false, "playFile must stream via server URL, not blob");
  assert.equal(playFileBody.includes("createObjectURL"), false, "playFile must not create a blob URL");
  assert.ok(playFileBody.includes("audio.src = url"), "playFile must point the audio element at the server URL");
  assert.equal(/playbackRate|preservesPitch|pauses_ms|settings\.speed/.test(playFileBody), false,
    "playFile must play the stored WAV without speed/pause re-application");
  const downloadFileBody = app.slice(app.indexOf("async function downloadFile("), app.indexOf("async function deleteFile("));
  assert.ok(downloadFileBody.includes("fileAudioUrl") || downloadFileBody.includes("/api/files/audio"));
  assert.equal(downloadFileBody.includes("createObjectURL"), false, "download must not create a blob URL");
  assert.ok(downloadFileBody.includes("download=1") || downloadFileBody.includes("fileAudioUrl(file.id, true)"),
    "download must request download=1");
  assert.ok(app.includes("fileAudioUrl") && app.includes("token=${encodeURIComponent(TOKEN)}"),
    "file audio URLs must carry the app token as query parameter");
  assert.ok(playFileBody.includes("audio.volume") || playFileBody.includes("filePlayer.volume"),
    "playFile must apply the file player volume");
  assert.ok(playFileBody.includes("renderFilePlayer"), "playFile must update the player bar");
  const renderFilePlayerBody = app.slice(app.indexOf("function renderFilePlayer()"), app.indexOf("function stopFilePlayback()"));
  assert.ok(renderFilePlayerBody.includes("seek.value = String(time.current)"),
    "renderFilePlayer must sync fileSeek from playback time");
  assert.equal(renderFilePlayerBody.includes("document.activeElement !== seek"), false,
    "renderFilePlayer must sync fileSeek even while it is focused");
  // File playback stops Read TTS first, Quit/pagehide stop file audio, dragging is guarded,
  // and blocked browser storage must not break server-mode login.
  assert.ok(playFileBody.includes("stopLocalPlayback") && /stopOwnedStarts|\/api\/stop/.test(playFileBody),
    "playFile must stop local TTS and ask the server to stop");
  const shutdownBody = app.slice(
    app.indexOf('$("shutdownBtn").addEventListener'),
    app.indexOf('document.addEventListener("keydown"', app.indexOf('$("shutdownBtn").addEventListener')),
  );
  assert.ok(shutdownBody.includes("stopFilePlayback()"), "Quit must stop file playback");
  assert.ok(renderFilePlayerBody.includes("filePlayer.dragging")
    && app.includes('fileSeek.addEventListener("pointerdown"')
    && app.includes('window.addEventListener("pointerup"'),
    "fileSeek must skip time updates only while dragging");
  assert.ok(/handleAuthExpired\(\)\s*\{\s*TOKEN = "";\s*try \{ localStorage\.removeItem/.test(app),
    "handleAuthExpired must tolerate blocked storage");
  const authSubmit = app.slice(
    app.indexOf('$("authForm").addEventListener'),
    app.indexOf("// ---------- polling ----------"),
  );
  assert.ok(/try \{ localStorage\.setItem\(TOKEN_KEY, TOKEN\); \} catch/.test(authSubmit),
    "login must tolerate blocked storage");
});

test("preparedFileName prefers server filename and falls back to safe title or id", () => {
  assert.equal(
    preparedFileName({ filename: "2026_12_22_1234.wav", title: "Kapiteltext", id: "file-0000000000000000" }),
    "2026_12_22_1234.wav",
  );
  assert.equal(preparedFileName({ title: "Mein Kapitel", id: "f1" }), "Mein Kapitel.wav");
  assert.equal(preparedFileName({ id: "file-0000000000000000" }), "file-0000000000000000.wav");
  assert.equal(preparedFileName({ filename: 'bad"name\r\n.wav' }), "bad_name_.wav");
  assert.equal(preparedFileName({ filename: "../evil.wav" }), ".._evil.wav");
  assert.equal(preparedFileName(null), "audio.wav");
});

test("errorBannerView keeps local errors visible over server errors until dismissed", () => {
  assert.deepEqual(errorBannerView("local boom", "", ""),
    { visible: true, message: "local boom", source: "local" });
  assert.deepEqual(errorBannerView("local boom", "server boom", ""),
    { visible: true, message: "local boom", source: "local" });
  assert.deepEqual(errorBannerView("", "server boom", ""),
    { visible: true, message: "server boom", source: "server" });
  assert.deepEqual(errorBannerView("", "server boom", "server boom"),
    { visible: false, message: "", source: "" });
  assert.deepEqual(errorBannerView("", "server changed", "server boom"),
    { visible: true, message: "server changed", source: "server" });
  assert.deepEqual(errorBannerView("", "", ""), { visible: false, message: "", source: "" });
  assert.deepEqual(errorBannerView(null, undefined, null), { visible: false, message: "", source: "" });
});

test("static UI separates local errors from snapshot errors and clears them on success", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const app = fs.readFileSync(path.join(__dirname, "..", "app", "web", "static", "app.js"), "utf8");

  assert.ok(app.includes("localError: \"\""));
  assert.ok(app.includes("errorBannerView(ui.localError, serverError, ui.dismissedError)"));
  const showStart = app.indexOf("function showError(message)");
  const showBody = app.slice(showStart, app.indexOf("function hideError()", showStart));
  assert.ok(showBody.includes("ui.localError = String(message)"));
  assert.ok(showBody.includes("renderErrorBanner()"));
  const applyStart = app.indexOf("function applySnapshot(snap)");
  const applyBody = app.slice(applyStart, app.indexOf("function translateStatus(", applyStart));
  assert.ok(applyBody.includes("renderErrorBanner()"));
  const actionStart = app.indexOf("async function action(path, body = {})");
  const actionBody = app.slice(actionStart, app.indexOf("// ---------- owned starts", actionStart));
  assert.ok(actionBody.includes('ui.localError = ""'));
  assert.ok(actionBody.indexOf('ui.localError = ""') < actionBody.indexOf("await refreshState()"));
  // showError followed by refreshState keeps the local error visible.
  assert.ok(actionBody.indexOf("showError(err.message)") < actionBody.indexOf("await refreshState()", actionBody.indexOf("showError(err.message)")));
});

test("static UI lazy-loads the pronunciation dictionary from /api/pronunciation", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const app = fs.readFileSync(path.join(__dirname, "..", "app", "web", "static", "app.js"), "utf8");

  assert.ok(app.includes('"pron.loading": "Loading entries …"'));
  assert.ok(app.includes('"pron.loading": "Einträge werden geladen …"'));
  const loadStart = app.indexOf("async function loadPronunciation()");
  const applyResStart = app.indexOf("function applyPronunciationResult(result)");
  const renderStart = app.indexOf("function renderPronunciation(snap)");
  const cloneRenderStart = app.indexOf("function renderCloneList(", renderStart);
  assert.ok(loadStart > 0 && applyResStart > loadStart && renderStart > applyResStart && cloneRenderStart > renderStart);
  const loadBody = app.slice(loadStart, applyResStart);
  assert.ok(loadBody.includes('api("/api/pronunciation")'));
  assert.ok(loadBody.includes("ui.pronEntries = Array.isArray(result && result.pronunciation)"));
  assert.ok(loadBody.includes("ui.pronLoaded = true"));
  const loadCatchStart = loadBody.indexOf("} catch (err) {");
  assert.ok(loadCatchStart > 0, "loadPronunciation must keep its error path");
  const loadCatch = loadBody.slice(loadCatchStart);
  assert.ok(loadCatch.includes("ui.pronLoaded = false"));
  assert.ok(loadCatch.includes("ui.pronLoadFailed = true"));
  assert.equal(loadCatch.includes("ui.pronLoaded = true"), false);
  assert.ok(loadBody.includes("handleAuthExpired()") && loadBody.includes("showError("));
  const applyResBody = app.slice(applyResStart, renderStart);
  assert.ok(applyResBody.includes("ui.pronEntries = result.pronunciation"));
  assert.ok(applyResBody.includes("ui.pronLoaded = true"));
  assert.ok(applyResBody.includes("loadPronunciation()"));
  const renderBody = app.slice(renderStart, cloneRenderStart);
  assert.ok(renderBody.includes("ui.pronEntries"));
  assert.equal(renderBody.includes("snap.pronunciation"), false);
  assert.ok(renderBody.includes("ui.pronLoaded"));
  assert.ok(renderBody.includes("importBtn.disabled = !ui.pronLoaded || ui.pronLoading"),
    "import button must stay disabled until the dictionary loaded successfully");
  assert.ok(renderBody.includes("ui.pronLoading") && renderBody.includes("ui.pronLoadFailed"),
    "renderPronunciation signature must track loading and failure state");
  // No snapshot-carried pronunciation list remains in the UI.
  assert.equal(/snap\.pronunciation|ui\.snapshot\.pronunciation/.test(app), false);
  // Actions apply the returned list (or reload) for delete, add and import.
  assert.equal((app.match(/applyPronunciationResult\(result\);/g) || []).length, 3);
  const switchStart = app.indexOf("function switchTab(tab)");
  const switchBody = app.slice(switchStart, app.indexOf("function setUiLanguage(", switchStart));
  assert.ok(switchBody.includes('tab === "pronunciation"') && switchBody.includes("loadPronunciation()"));
  const applyStart = app.indexOf("function applySnapshot(snap)");
  const applyBody = app.slice(applyStart, app.indexOf("function translateStatus(", applyStart));
  assert.ok(applyBody.includes('ui.tab === "pronunciation"') && applyBody.includes("loadPronunciation()"));
  assert.ok(applyBody.includes("!ui.pronLoaded && !ui.pronLoading && !ui.pronLoadFailed"));
  const pronImportStart = app.indexOf('$("pronImportFile").addEventListener("change"');
  const pronImportBody = app.slice(pronImportStart, app.indexOf("// ---------- language / voice / instruct inputs ----------", pronImportStart));
  assert.ok(pronImportBody.includes("(ui.pronEntries || []).length"));
  // The import starts disabled and is guarded even if a change event arrives early.
  assert.ok(app.includes("pronImportBtn.disabled = true"));
  assert.ok(pronImportBody.includes("!ui.pronLoaded || ui.pronLoading"));
  assert.ok(pronImportBody.indexOf("!ui.pronLoaded || ui.pronLoading") < pronImportBody.indexOf("/api/pronunciation/import"));
  assert.ok(app.includes('"pron.notLoaded"') && app.includes('"pron.loadFailed"'));
});

test("static UI enforces text limits and JSON import size caps before requests", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const dir = path.join(__dirname, "..", "app", "web", "static");
  const app = fs.readFileSync(path.join(dir, "app.js"), "utf8");
  const helpers = fs.readFileSync(path.join(dir, "helpers.js"), "utf8");

  // Read and Render reject text over the documented 200,000-character limit before the API call.
  assert.ok(app.includes("const MAX_TEXT_CHARS = 200000;"));
  assert.ok(app.includes('const TEXT_TOO_LONG_MESSAGE = "Der Text ist zu lang (höchstens 200.000 Zeichen).";'));
  const speakTextStart = app.indexOf("async function speakText(");
  const onSpeakStart = app.indexOf("async function onSpeak()");
  const speakTextBody = app.slice(speakTextStart, onSpeakStart);
  assert.ok(speakTextBody.includes('String(text ?? "").length > MAX_TEXT_CHARS'));
  assert.ok(speakTextBody.indexOf("MAX_TEXT_CHARS") < speakTextBody.indexOf("/api/speak"));
  const onSpeakBody = app.slice(onSpeakStart, app.indexOf("async function playPronunciation", onSpeakStart));
  assert.ok(onSpeakBody.includes("suffix.text.length > MAX_TEXT_CHARS"));
  assert.ok(onSpeakBody.indexOf("MAX_TEXT_CHARS") < onSpeakBody.indexOf("speakText("));
  const prepareStart = app.indexOf("async function prepareChapter(");
  const onPrepareStart = app.indexOf("async function onPrepareChapter()");
  const prepareBody = app.slice(prepareStart, onPrepareStart);
  assert.ok(prepareBody.includes("suffix.text.length > MAX_TEXT_CHARS"));
  assert.ok(prepareBody.indexOf("MAX_TEXT_CHARS") < prepareBody.indexOf("/api/prepare"));
  const onPrepareBody = app.slice(onPrepareStart, app.indexOf("// ---------- persistent prepared files ----------", onPrepareStart));
  assert.ok(onPrepareBody.includes("full.length > MAX_TEXT_CHARS || suffix.text.length > MAX_TEXT_CHARS"));
  assert.ok(onPrepareBody.indexOf("MAX_TEXT_CHARS") < onPrepareBody.indexOf("prepareChapter(suffix)"));
  // Preview uses the same speakText guard; pronunciation preview texts stay far below the limit.
  assert.ok(onSpeakBody.includes('selectionSuffix(full, startIndex) || selectionSuffix(full, 0)'));

  // Import dialogs reject oversized files before file.text() reads them into memory.
  assert.ok(app.includes("const MAX_IMPORT_BYTES = 25 * 1024 * 1024;"));
  assert.ok(app.includes("const MAX_CLONE_IMPORT_BYTES = 35 * 1024 * 1024;"));
  assert.ok(app.includes('"import.tooLarge": "The file is too large (max. 25 MB)."'));
  assert.ok(app.includes('"import.tooLarge": "Die Datei ist zu groß (höchstens 25 MB)."'));
  assert.ok(app.includes('"clone.importTooLarge": "The clone export file is too large (max. 35 MB)."'));
  assert.ok(app.includes('"clone.importTooLarge": "Die Exportdatei der Stimmklone ist zu groß (höchstens 35 MB)."'));
  const cloneImportStart = app.indexOf("async function importCloneFile(");
  const cloneImportBody = app.slice(cloneImportStart, app.indexOf("async function updateDesignSpeed(", cloneImportStart));
  assert.ok(cloneImportBody.includes("file.size > MAX_CLONE_IMPORT_BYTES"));
  assert.ok(cloneImportBody.indexOf("file.size > MAX_CLONE_IMPORT_BYTES") < cloneImportBody.indexOf("await file.text()"));
  const pronImportStart = app.indexOf('$("pronImportFile").addEventListener("change"');
  const pronImportBody = app.slice(pronImportStart, app.indexOf("// ---------- language / voice / instruct inputs ----------", pronImportStart));
  assert.ok(pronImportBody.includes("file.size > MAX_IMPORT_BYTES"));
  assert.ok(pronImportBody.indexOf("file.size > MAX_IMPORT_BYTES") < pronImportBody.indexOf("await file.text()"));
  assert.ok(pronImportBody.indexOf('input.value = ""') < pronImportBody.indexOf("file.size > MAX_IMPORT_BYTES"));

  // Dead chapter replay helpers and exports stay removed.
  for (const dead of ["isChapterCompatibleResponse", "normalizePronunciation", "staleChapterSnapshotIds",
    "chapterRequestKey", "chapterMatchesRequest", "chapterSnapshot", "chapterUsable", "findChapterSegment",
    "cursorChapterOffset", "findChapterForCursor", "chapterMetaRange", "canonicalGeneration",
    "pausesAreZero", "shouldOfferPreparation", "estimateRemainingSeconds"]) {
    assert.equal(helpers.includes(dead), false, `helpers.js still contains ${dead}`);
    assert.equal(app.includes(dead), false, `app.js still references ${dead}`);
  }
  for (const dead of ["submittedCp", "processedCp", "submittedText"]) {
    assert.equal(app.includes(dead), false, `app.js still contains dead player field ${dead}`);
  }
});

test("modelListSignature ignores download progress fields", () => {
  const model = { id: "m1", size: 1000, engine: "qwen", installed: false, have: 100, part_files: 1 };
  const base = modelListSignature([model]);
  assert.equal(modelListSignature([{ ...model, have: 900, part_files: 3 }]), base);
  assert.equal(modelListSignature([{ ...model, installed: true, active: true, loaded: true }]), base);
  assert.notEqual(modelListSignature([{ ...model, id: "m2" }]), base);
  assert.notEqual(modelListSignature([{ ...model, size: 2000 }]), base);
  assert.notEqual(modelListSignature([{ ...model, engine: "piper" }]), base);
  assert.equal(modelListSignature([]), "[]");
  assert.equal(modelListSignature(null), "[]");
});

test("voicesSignature tracks the selected language and clone/design identities", () => {
  const info = {
    id: "omnivoice",
    voices: [
      { id: "clone:c1:de", label: "Clone DE", language: "de", speed: null },
      { id: "clone:c1:en", label: "Clone EN", language: "en", speed: 1.1 },
      { id: "preset:de:1", label: "Preset DE", language: "de", speed: null },
    ],
    clones: [{ id: "c1", name: "Clone" }],
    designs: [{ id: "d1", name: "Design" }],
  };
  const base = voicesSignature(info, "de");
  assert.ok(base);
  // Other-language voices are not part of the active-language signature.
  assert.equal(voicesSignature({ ...info, voices: info.voices.map((v) => (
    v.language === "en" ? { ...v, label: "Changed EN", speed: 2 } : v
  )) }, "de"), base);
  // Active-language voice changes and language switches rebuild the controls.
  assert.notEqual(voicesSignature({ ...info, voices: info.voices.map((v) => (
    v.id === "clone:c1:de" ? { ...v, label: "Renamed" } : v
  )) }, "de"), base);
  assert.notEqual(voicesSignature({ ...info, voices: info.voices.filter((v) => v.language !== "de") }, "de"), base);
  assert.notEqual(voicesSignature(info, "en"), base);
  assert.notEqual(voicesSignature({ ...info, clones: [{ id: "c1", name: "Renamed" }] }, "de"), base);
  assert.notEqual(voicesSignature({ ...info, designs: [{ id: "d2", name: "Design" }] }, "de"), base);
  assert.notEqual(voicesSignature({ ...info, id: "other" }, "de"), base);
  assert.equal(voicesSignature(null, "de"), "");
  assert.equal(voicesSignature({ voices: [] }, "de"), "");
});

test("static UI syncs instruct, filters voices per language and updates model badges in place", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const app = fs.readFileSync(path.join(__dirname, "..", "app", "web", "static", "app.js"), "utf8");

  const controlsStart = app.indexOf("function renderControls(snap)");
  const controlsBody = app.slice(controlsStart, app.indexOf("function rebuildVoiceOptions()", controlsStart));
  assert.ok(controlsBody.includes("voicesSignature(info, selectedLanguage)"));
  assert.equal(/\(info\.voices \|\| \[\]\)\.map\(\(v\) => v\.id\)\.join/.test(controlsBody), false);
  assert.ok(controlsBody.includes("else if (!busy(snap))"));
  assert.ok(controlsBody.includes('(sel.instruct || "") !== ui.instruct'));
  assert.ok(controlsBody.includes('document.activeElement !== $("instructInput")'));
  assert.ok(controlsBody.includes('ui.instruct = sel.instruct || ""'));
  assert.ok(controlsBody.includes("if (document.activeElement !== input && input.value !== ui.instruct) input.value = ui.instruct;"));
  assert.ok(controlsBody.includes("updateInstructExampleState(idle)"));

  const langStart = app.indexOf('$("languageSelect").addEventListener("change"');
  const langBody = app.slice(langStart, app.indexOf('$("voiceSelect").addEventListener("change"', langStart));
  assert.ok(langBody.includes("const result = await pushSelection({ language: lang, voice_id: ui.voiceId || null });"));
  const afterPush = langBody.slice(langBody.indexOf("const result = await pushSelection"));
  assert.ok(afterPush.includes("activeInfo()"));
  assert.ok(afterPush.includes("ui.snapshot && ui.snapshot.selection"));
  assert.ok(afterPush.includes("rebuildVoiceOptions()"));
  assert.ok(afterPush.includes("applyVoiceSpeed("));
  assert.ok(afterPush.indexOf("rebuildVoiceOptions()") < afterPush.indexOf("applyVoiceSpeed("));

  const renderStart = app.indexOf("function renderModels()");
  const stateStart = app.indexOf("function modelStateSignature(");
  const renderBody = app.slice(renderStart, stateStart);
  assert.ok(renderBody.includes("modelListSignature(visible)"));
  assert.equal(renderBody.includes("m.have"), false, "model list signature must not use have");
  assert.equal(renderBody.includes("part_files"), false, "model list signature must not use part_files");
  assert.equal(renderBody.includes("snap.task_active"), false, "model list signature must not use task_active");
  assert.equal(renderBody.includes("activeTask.kind"), false, "model list rebuild must not depend on task kind");
  assert.ok(renderBody.includes("syncModelStateBadges(list, visible, activeTask)"));
  const badgesBody = app.slice(stateStart, app.indexOf("function syncModelStateBadges(", stateStart));
  assert.ok(badgesBody.includes("badge.partial") && badgesBody.includes("badge.loading") && badgesBody.includes("badge.verifying"));
  const syncStart = app.indexOf("function syncModelStateBadges(");
  const syncBody = app.slice(syncStart, app.indexOf("function markSelectedModel(", syncStart));
  assert.ok(syncBody.includes('item.querySelector(".model-state")'));
  assert.ok(syncBody.includes("replaceChildren(...modelStateBadges(model, activeTask))"));
  assert.equal(syncBody.includes("list.replaceChildren"), false, "badge sync must not rebuild the list");
  const rebuildPart = renderBody.slice(renderBody.indexOf("if (sig !== ui.modelListSig)"), renderBody.indexOf("syncModelStateBadges(list, visible, activeTask)"));
  assert.ok(rebuildPart.includes("list.replaceChildren()"));
});

test("preparedFileName keeps ZIP and M4B extensions and file helpers classify by existing name", () => {
  assert.equal(preparedFileName({ filename: "Die Reise.zip", title: "x", id: "f1" }), "Die Reise.zip");
  assert.equal(preparedFileName({ filename: "Die Reise.m4b", title: "x", id: "f1" }), "Die Reise.m4b");
  assert.equal(preparedFileName({ filename: "Die Reise.M4B" }), "Die Reise.M4B");
  assert.equal(preparedFileName({ filename: "Kapitel 1.wav" }), "Kapitel 1.wav");
  assert.equal(preparedFileName({ title: "Die Reise" }), "Die Reise.wav");
  assert.equal(isEpubFile({ name: "Buch.epub" }), true);
  assert.equal(isEpubFile({ name: "Buch.EPUB" }), true);
  assert.equal(isEpubFile({ name: "Buch.zip" }), false);
  assert.equal(isEpubFile(null), false);
  assert.equal(fileKind({ filename: "Die Reise.zip" }), "zip");
  assert.equal(fileKind({ filename: "Die Reise.M4B" }), "m4b");
  assert.equal(fileKind({ filename: "2026_12_22_1234.wav" }), "wav");
  assert.equal(fileKind({ title: "Alt.wav" }), "wav");
  assert.deepEqual(fileCapabilities({ filename: "Die Reise.zip" }, true),
    { kind: "zip", playable: false, download: true, note: "zip" });
  assert.deepEqual(fileCapabilities({ filename: "Die Reise.m4b" }, true),
    { kind: "m4b", playable: true, download: true, note: "" });
  assert.deepEqual(fileCapabilities({ filename: "Die Reise.m4b" }, false),
    { kind: "m4b", playable: false, download: true, note: "m4b_unsupported" });
  assert.deepEqual(fileCapabilities({ filename: "Kapitel.wav" }, false),
    { kind: "wav", playable: true, download: true, note: "" });
});

test("host temperature readings never turn missing sensors into 0 °C", () => {
  assert.equal(temperatureValue(null), null);
  assert.equal(temperatureValue(undefined), null);
  assert.equal(temperatureValue(""), null);
  assert.equal(temperatureValue("kalt"), null);
  assert.equal(temperatureValue(0), 0);
  assert.equal(temperatureValue("52.5"), 52.5);
  assert.equal(formatTemperature(null, "en"), "–");
  assert.equal(formatTemperature(undefined, "de"), "–");
  assert.equal(formatTemperature(0, "en"), "0 °C");
  assert.equal(formatTemperature(52, "en"), "52 °C");
  assert.equal(formatTemperature(52.46, "en"), "52.5 °C");
  assert.equal(formatTemperature(52.46, "de"), "52,5 °C");
  assert.equal(thermalReadings(null), null);
  assert.equal(thermalReadings({ state: "ok" }).cpu, null);
  assert.deepEqual(thermalReadings({ state: "ok" }).gpus, []);
  const readings = thermalReadings({
    cpu: 55, gpus: { "0": 61, "1": null, "2": "70" }, state: "ok", reason: "", limit: 87,
  });
  assert.equal(readings.cpu, 55);
  assert.deepEqual(readings.gpus, [{ id: "0", temp: 61 }, { id: "1", temp: null }, { id: "2", temp: 70 }]);
  assert.equal(readings.limit, 87);
  assert.equal(thermalBlocking(undefined).present, false);
  assert.equal(thermalBlocking({ state: "ok" }).blocked, false);
  assert.equal(thermalBlocking({ state: "monitoring" }).kind, "ok");
  assert.equal(thermalBlocking({ state: "paused", reason: "Temperaturgrenze" }).kind, "paused");
  assert.equal(thermalBlocking({ state: "paused", reason: "x" }).blocked, true);
  assert.equal(thermalBlocking({ state: "cooling" }).kind, "cooldown");
  assert.equal(thermalBlocking({ state: "sensor_error", reason: "kein Sensor" }).kind, "sensor_error");
  assert.equal(thermalBlocking({ state: "irgendwas" }).blocked, true, "unknown thermal state must not count as safe");
  const disabled = thermalBlocking({
    cpu: null, gpus: {}, state: "disabled", reason: "Temperaturüberwachung deaktiviert", limit: 87,
  });
  assert.equal(disabled.present, true);
  assert.equal(disabled.blocked, false);
  assert.equal(disabled.kind, "disabled");
  assert.equal(disabled.state, "disabled");
  assert.equal(translateMessage("Temperaturüberwachung deaktiviert", "en"), "Temperature monitoring disabled");
  assert.equal(translateMessage("Ungültiger Wert für thermal_monitoring (true oder false erwartet).", "en"),
    "Invalid value for thermal_monitoring (true or false expected).");
  // Existing blocking kinds are unchanged by the disabled state.
  assert.equal(thermalBlocking({ state: "paused" }).blocked, true);
  assert.equal(thermalBlocking({ state: "cooling" }).kind, "cooldown");
  assert.equal(thermalBlocking({ state: "sensor_error" }).blocked, true);
});

test("temperature limit validation matches the host thermal range and rejects invalid input", () => {
  assert.equal(TEMPERATURE_LIMIT_DEFAULT, 87);
  assert.equal(TEMPERATURE_RESUME_DROP, 20);
  assert.equal(TEMPERATURE_LIMIT_MIN, 30);
  assert.equal(TEMPERATURE_LIMIT_MAX, 110);
  assert.deepEqual(validateTemperatureLimit(87), { ok: true, value: 87 });
  assert.deepEqual(validateTemperatureLimit(" 75 "), { ok: true, value: 75 });
  assert.deepEqual(validateTemperatureLimit(30), { ok: true, value: 30 });
  assert.deepEqual(validateTemperatureLimit(110), { ok: true, value: 110 });
  assert.deepEqual(validateTemperatureLimit(75.5), { ok: true, value: 75.5 });
  assert.deepEqual(validateTemperatureLimit("75.5"), { ok: true, value: 75.5 });
  assert.equal(validateTemperatureLimit(29).ok, false);
  assert.equal(validateTemperatureLimit(29).error, "range");
  assert.equal(validateTemperatureLimit(111).ok, false);
  assert.equal(validateTemperatureLimit("111").error, "range");
  assert.equal(validateTemperatureLimit("abc").error, "invalid");
  assert.equal(validateTemperatureLimit("").error, "invalid");
  assert.equal(validateTemperatureLimit(null).error, "invalid");
  assert.equal(validateTemperatureLimit(true).error, "invalid");
  assert.equal(validateTemperatureLimit(NaN).error, "invalid");
  assert.equal(validateTemperatureLimit(Infinity).error, "invalid");
  assert.equal(translateMessage("Pausiert – Temperatur: CPU 88 °C ≥ 87 °C", "en"),
    "Paused – temperature: CPU 88 °C ≥ 87 °C");
  assert.equal(translateMessage("Sensorfehler: CPU-Sensor nicht verfügbar – Start blockiert.", "en"),
    "Sensor error: CPU-Sensor not available – start blocked.");
  assert.equal(translateMessage("Die Temperaturgrenze muss zwischen 30 und 110 °C liegen.", "en"),
    "The temperature limit must be between 30 and 110 °C.");
});

test("audiobook progress uses 0-based chapter index and completed segment count, no ETA", () => {
  const job = {
    id: "a1", title: "Buch", author: "Autor",
    chapters: ["Kapitel 1", "Kapitel 2", "Kapitel 3", "Kapitel 4"],
    empty_chapters: [], state: "generating", chapter: 1, segment: 2, segments: 5,
  };
  const p = audiobookProgress(job);
  assert.equal(p.totalChapters, 4);
  assert.equal(p.chapterIndex, 1);
  assert.equal(p.chapterNumber, 2);
  assert.equal(p.chapterTitle, "Kapitel 2");
  assert.equal(p.totalSegments, 5);
  assert.equal(p.segmentIndex, 2);
  assert.equal(p.segmentNumber, 2);
  assert.ok(Math.abs(p.percent - 35) < 1e-9);
  assert.equal("eta" in p, false);
  assert.equal("remaining" in p, false);
  assert.equal(audiobookProgress({ chapters: job.chapters, state: "imported", chapter: -1, segment: 0, segments: 0 }).chapterNumber, null);
  assert.equal(audiobookProgress({ chapters: job.chapters, state: "imported", chapter: -1, segment: 0, segments: 0 }).segmentNumber, null);
  assert.equal(audiobookProgress({ chapters: job.chapters, state: "generating", chapter: 0, segment: 0, segments: 5 }).segmentNumber, 0);
  const done = audiobookProgress({ chapters: job.chapters, state: "done", chapter: 3, segment: 5, segments: 5 });
  assert.equal(done.percent, 100);
  assert.equal(done.segmentNumber, 5);
  assert.equal(audiobookProgress({ chapters: job.chapters, state: "exporting", chapter: 3, segment: 5, segments: 5 }).percent, null);
  assert.equal(audiobookProgress({ chapters: job.chapters, state: "generating", chapter: 9, segment: 0, segments: 0 }).chapterNumber, 4);
  assert.equal(audiobookProgress({ chapters: ["A"], empty_chapters: [0], state: "generating", chapter: 0, segment: 0, segments: 0 }).percent, 0);
  assert.equal(audiobookProgress({ chapters: ["A", "B"], state: "paused", chapter: "1", segment: "3", segments: "4" }).segmentNumber, 3);
  assert.equal(audiobookProgress({ chapters: ["A", "B"], state: "generating", chapter: 0, segment: 9, segments: 4 }).segmentNumber, 4);
});

test("audiobook actions reflect job state and empty chapters are excluded from selection", () => {
  const states = {
    imported: { start: true, editable: true, pause: false, stop: false, resume: false, cancel: true, retry: false },
    queued: { start: false, editable: false, pause: true, stop: true, resume: false, cancel: true, retry: false },
    generating: { start: false, editable: false, pause: true, stop: true, resume: false, cancel: true, retry: false },
    paused: { start: false, editable: false, pause: false, stop: true, resume: true, cancel: true, retry: false },
    exporting: { start: false, editable: false, pause: true, stop: true, resume: false, cancel: true, retry: false },
    stopping: { start: false, editable: false, pause: false, stop: false, resume: false, cancel: true, retry: false },
    stopped: { start: false, editable: false, pause: false, stop: false, resume: true, cancel: true, retry: false },
    error: { start: false, editable: false, pause: false, stop: false, resume: false, cancel: true, retry: true },
    cancelled: { start: false, editable: false, pause: false, stop: false, resume: false, cancel: false, retry: false },
    done: { start: false, editable: false, pause: false, stop: false, resume: false, cancel: false, retry: false },
  };
  for (const [state, expected] of Object.entries(states)) {
    assert.deepEqual(audiobookActions({ state }), { ...expected, editable: expected.editable });
  }
  const job = {
    id: "b1", chapters: ["Eins", "", "Zwei", "", "Drei"],
    empty_chapters: [1, 3, 99, -1, "x"], state: "imported",
  };
  assert.deepEqual(emptyChapterIndices(job), [1, 3]);
  assert.deepEqual(audiobookChapterItems(job).map((item) => [item.index, item.title, item.empty]), [
    [0, "Eins", false], [1, "", true], [2, "Zwei", false], [3, "", true], [4, "Drei", false],
  ]);
  assert.deepEqual(defaultAudiobookSelection(job), [0, 2, 4]);
  assert.deepEqual(normalizeAudiobookSelection(job, [4, 1, 0, 3, 2, 2, -1, 99, "2", "x"]), [0, 2, 4]);
  assert.deepEqual(defaultAudiobookSelection({ chapters: ["", ""], empty_chapters: [0, 1] }), []);
  assert.deepEqual(defaultAudiobookSelection({}), []);
});

test("buildAudiobookStartPayload sends selected 0-based chapters, format and Read parameters", () => {
  const params = {
    voice_id: "clone:c1:de", instruct: "ruhig", speed: 1.15, volume: 0.8,
    pauses_ms: { sentence: 0, line: 100, paragraph: 200 }, generation: { seed: 7 },
    language: "de", unknown: "ignored",
  };
  const built = buildAudiobookStartPayload("job-1", [2, 0, 2, 1], "m4b", params);
  assert.deepEqual(built, {
    ok: true,
    payload: {
      id: "job-1", chapters: [0, 1, 2], format: "m4b",
      voice_id: "clone:c1:de", instruct: "ruhig", speed: 1.15, volume: 0.8,
      pauses_ms: { sentence: 0, line: 100, paragraph: 200 }, generation: { seed: 7 },
    },
  });
  assert.deepEqual(buildAudiobookStartPayload("job-2", [1], "zip", { voice_id: "", instruct: "", speed: 1, volume: 1, pauses_ms: {}, generation: {} }).payload, {
    id: "job-2", chapters: [1], format: "zip", voice_id: null, instruct: "", speed: 1, volume: 1, pauses_ms: {}, generation: {},
  });
  assert.equal(buildAudiobookStartPayload("", [0], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [0], "wav", params).error, "format");
  assert.equal(buildAudiobookStartPayload("job", [0], "ZIP", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [-1], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [1.5], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", ["1"], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [true], "zip", params).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [0], "zip", { speed: NaN }).ok, false);
  assert.equal(buildAudiobookStartPayload("job", [0], "zip", { volume: "laut" }).ok, false);
});

test("static UI wires Audiobook tab, host thermal status, temperature limit and file kinds", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const dir = path.join(__dirname, "..", "app", "web", "static");
  const html = fs.readFileSync(path.join(dir, "index.html"), "utf8");
  const app = fs.readFileSync(path.join(dir, "app.js"), "utf8");
  const css = fs.readFileSync(path.join(dir, "styles.css"), "utf8");

  assert.ok(html.includes('id="tabBtnAudiobook"') && html.includes('data-tab="audiobook"'));
  assert.ok(html.includes('id="tab-audiobook"'));
  for (const id of [
    "audiobookDropZone", "audiobookChooseBtn", "audiobookFileInput", "audiobookList",
    "audiobookDetail", "audiobookStartBtn", "audiobookPauseBtn", "audiobookStopBtn", "audiobookStopHint",
    "audiobookResumeBtn", "audiobookRetryBtn", "audiobookCancelBtn", "audiobookStatusState", "audiobookStatusTitle",
    "audiobookStatusChapter", "audiobookStatusChapterPos", "audiobookStatusSegment",
    "audiobookStatusTemps", "audiobookStatusPause", "audiobookStatusProgress",
    "audiobookProgressBar", "audiobookError", "audiobookChapters", "audiobookSelectAllBtn",
    "audiobookSelectNoneBtn", "audiobookFormat", "audiobookModelSelect", "audiobookLanguageSelect",
    "audiobookVoiceSelect", "audiobookSpeedSlider", "audiobookVolumeSlider", "audiobookInstructInput",
    "audiobookSeedInput", "audiobookFilesNote", "audiobookOpenFilesBtn",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `index.html missing ${id}`);
  }
  assert.ok(/<input id="audiobookFileInput"[^>]*accept="\.epub,application\/epub\+zip"[^>]*multiple/.test(html));
  assert.ok(html.includes('option value="zip"') && html.includes('option value="m4b"'));
  const audiobookOptionsIndex = html.indexOf('class="options-card audiobook-options"');
  const audiobookChaptersIndex = html.indexOf('id="audiobookChapters"');
  assert.ok(audiobookOptionsIndex > 0 && audiobookChaptersIndex > 0 &&
    html.indexOf('id="audiobookDropZone"') < audiobookOptionsIndex &&
    audiobookOptionsIndex < audiobookChaptersIndex,
    "Voice and output settings must come after the EPUB area and before the chapter list");
  assert.ok(html.includes('id="thermalPill"') && html.includes('id="thermalText"'));
  assert.ok(html.includes("Host-CPU") && html.includes("Host-GPU"));
  const settingsStart = html.indexOf('id="tab-settings"');
  const tempIndex = html.indexOf('id="temperatureLimitInput"');
  assert.ok(tempIndex > settingsStart, "temperature limit must be in Settings tab");
  assert.ok(html.includes('id="temperatureLimitSaveBtn"') && html.includes('id="temperatureLimitResetBtn"'));
  assert.ok(/id="temperatureLimitInput"[^>]*type="number"[^>]*min="30"[^>]*max="110"[^>]*value="87"/.test(html));
  assert.ok(html.includes('id="thermalDetails"') && html.includes('id="temperatureLimitHint"'));

  // Import uses raw EPUB body with encoded X-Filename; start/action are JSON endpoints.
  assert.ok(app.includes('fetch("/api/audiobook/import"'));
  assert.ok(app.includes('"X-Filename": encodeURIComponent(file.name)'));
  assert.ok(app.includes("body: file"));
  assert.ok(!app.slice(app.indexOf('async function apiImportAudiobook'), app.indexOf('async function importAudiobooks')).includes("JSON.stringify"));
  assert.ok(app.includes('"/api/audiobook/start"'));
  assert.ok(app.includes('"/api/audiobook/action"'));
  assert.ok(app.includes('{ id: String(job.id), action: name }'));
  assert.equal(/\/api\/audiobook\/action[^\n]*keep/.test(app), false, "audiobook actions must not send keep");
  assert.equal(app.includes("askAudiobookCancelKeep") || app.includes("cancelKeepConfirm") || app.includes("cancelDeleteConfirm"),
    false, "cancel must have a single confirmation without a keep option");
  assert.ok(app.includes('t("audiobook.cancelConfirm"'));
  const actionsStart = html.indexOf('class="studio-actions audiobook-actions"');
  const actionsSlice = html.slice(actionsStart, html.indexOf("</div>", actionsStart));
  const actionOrder = ['id="audiobookPauseBtn"', 'id="audiobookStopBtn"', 'id="audiobookCancelBtn"']
    .map((needle) => actionsSlice.indexOf(needle));
  assert.ok(actionOrder.every((pos) => pos >= 0) && actionOrder[1] > actionOrder[0] && actionOrder[1] < actionOrder[2],
    "Stop button must sit between Pause and Cancel");
  const stopButton = (actionsSlice.match(/<button[^>]*id="audiobookStopBtn"[^>]*>[\s\S]*?<\/button>/) || [""])[0];
  assert.ok(stopButton.includes('data-i18n="audiobook.stop"'), "Stop button i18n key missing");
  assert.equal(stopButton.replace(/<[^>]+>/g, "").trim(), "Stop", "Stop button must be labelled exactly Stop");
  const stopHintTag = (html.match(/<p[^>]*id="audiobookStopHint"[^>]*>/) || [""])[0];
  assert.ok(stopHintTag.includes('data-i18n="audiobook.stopHint"') && /\bhidden\b/.test(stopHintTag),
    "Stop hint must be hidden initially and use its i18n key");
  for (const key of ["audiobook.stop", "audiobook.stopHint", "audiobook.cancelConfirm",
    "audiobook.state.stopping", "audiobook.state.stopped"]) {
    assert.ok(app.includes(`"${key}":`), `missing i18n key ${key}`);
  }
  assert.ok(/if \(stopHint\) stopHint\.hidden = !actions\.stop;/.test(app),
    "Stop hint must only be shown while Stop is available");
  assert.ok(app.includes('buildAudiobookStartPayload(job.id, chapters, draft.format, collected.params)'));
  assert.ok(app.includes("job.selected_chapters") && app.includes('job.format === "m4b"') && app.includes('job.format === "wav_zip"'),
    "locked audiobook jobs must use server selected_chapters and format");
  assert.ok(app.includes("emptyChapterIndices") && app.includes("defaultAudiobookSelection") && app.includes("normalizeAudiobookSelection"));
  assert.ok(app.includes("input.disabled = item.empty || !editable"));
  assert.ok(app.includes('t("audiobook.emptyChapter")'));
  assert.ok(app.includes("normalizeAudiobookSelection(job, draft.selected)"));
  const audiobookSlice = app.slice(app.indexOf("// ---------- audiobook jobs ----------"), app.indexOf("// ---------- transport buttons ----------"));
  assert.equal(audiobookSlice.includes("createElement(\"a\")") || audiobookSlice.includes("link.click"), false,
    "audiobook tab must not trigger automatic downloads or manual download anchors");
  assert.ok(audiobookSlice.includes('filesNote.hidden = audiobookState(job) !== "done"'));
  assert.ok(app.includes('$("audiobookOpenFilesBtn").addEventListener("click", () => switchTab("files"))'),
    "done state should only point to the Files tab");
  assert.ok(audiobookSlice.includes("instr.supported"), "instruction control must be hidden when unsupported");
  assert.ok(audiobookSlice.includes("seedControl"), "seed control must be hidden when unsupported");

  // Files tab: ZIP without play button, M4B with browser check, existing WAV behavior unchanged.
  const filesSlice = app.slice(app.indexOf("function renderFiles()"), app.indexOf("async function loadFiles()"));
  assert.ok(filesSlice.includes("fileCapabilities(file, browserSupportsM4b())"));
  assert.ok(filesSlice.includes("if (caps.playable)"));
  assert.ok(filesSlice.includes('t("files.m4bUnsupported")'));
  assert.ok(filesSlice.includes('t("files.zipNoPlay")'));
  assert.ok(app.includes("function browserSupportsM4b()"));

  // Thermal status and limit persistence.
  assert.ok(app.includes("function renderThermal()") && app.includes("renderThermal();"));
  assert.ok(app.includes("function renderTemperatureSettings("));
  assert.ok(app.includes('api("/api/settings", { temperature_limit: parsed.value })'));
  assert.ok(app.includes("TEMPERATURE_LIMIT_DEFAULT"));
  assert.ok(html.includes('data-i18n="settings.temperatureReset"'));
  assert.ok(app.includes("saveTemperatureLimit(TEMPERATURE_LIMIT_DEFAULT)"));
  assert.ok(app.includes('t("thermal.labelCpu")') && app.includes('t("thermal.labelGpu")'));
  assert.ok(css.includes(".audiobook-item") && css.includes(".audiobook-chapters") && css.includes(".thermal-pill"));
  const audiobookChaptersRule = css.match(/\.audiobook-chapters\s*\{[^}]*\}/);
  assert.ok(audiobookChaptersRule && /overflow-y:\s*(?:auto|scroll)/.test(audiobookChaptersRule[0]) &&
    /flex:\s*1/.test(audiobookChaptersRule[0]) && /min-height:/.test(audiobookChaptersRule[0]),
    "chapter list must stay flexible and scrollable");
  const audiobookChaptersSectionRule = css.match(/\.audiobook-chapters-section\s*\{[^}]*\}/);
  assert.ok(audiobookChaptersSectionRule && /display:\s*flex/.test(audiobookChaptersSectionRule[0]) &&
    /flex-direction:\s*column/.test(audiobookChaptersSectionRule[0]) &&
    /flex:\s*1/.test(audiobookChaptersSectionRule[0]) && /min-height:\s*0/.test(audiobookChaptersSectionRule[0]),
    "chapter section must use the available flex space without pushing out settings");
  assert.ok(css.includes(".pill.danger .dot"));
  // Temperature monitoring toggle with a real confirmation dialog and liability warning.
  for (const id of [
    "thermalMonitoringToggle", "thermalMonitoringError", "thermalDisableDialog",
    "thermalDisableConfirmBtn", "thermalDisableCancelBtn", "thermalDisableCloseBtn",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `index.html missing ${id}`);
  }
  assert.ok(/<input id="thermalMonitoringToggle"[^>]*type="checkbox"[^>]*checked/.test(html));
  assert.ok(html.includes('id="thermalDisableDialog"') && html.includes("<dialog"));
  assert.ok(html.indexOf('id="thermalMonitoringToggle"') > settingsStart);
  assert.ok(app.includes('api("/api/settings", { thermal_monitoring: !!enabled })'));
  assert.ok(app.includes("openThermalDisableDialog") && app.includes("closeThermalDisableDialog"));
  assert.ok(app.includes("thermalDisableDialog") && app.includes("showModal"));
  assert.ok(app.includes("saveThermalMonitoring(false)") && app.includes("saveThermalMonitoring(true)"));
  assert.ok(app.includes('t("thermal.disabled")'));
  assert.ok(css.includes(".thermal-dialog-warning") && css.includes(".thermal-dialog-actions"));
  for (const key of ["nav.audiobook", "audiobook.pauseManual", "audiobook.pauseThermal", "audiobook.pauseSensor",
    "settings.temperatureLimit", "thermal.sensorError", "files.m4bUnsupported",
    "thermal.disabled", "settings.thermalToggle", "settings.thermalDisableTitle",
    "settings.thermalDisableWarning", "settings.thermalDisableConfirm", "settings.thermalDisableCancel"]) {
    assert.ok(app.includes(`"${key}":`), `missing i18n key ${key}`);
  }
  assert.ok(app.includes('"nav.audiobook": "Audiobook"') && app.includes('"nav.audiobook": "Hörbuch"'));
  assert.ok(app.includes('"thermal.disabled": "Temperature monitoring disabled"'));
  assert.ok(app.includes('"thermal.disabled": "Temperaturüberwachung deaktiviert"'));
  assert.ok(app.includes('"settings.thermalDisableWarning": "Without temperature monitoring'));
  assert.ok(app.includes('"settings.thermalDisableWarning": "Ohne Temperaturüberwachung'));
});

test("modelMatches keeps other-category tools out of CPU/GPU filters", () => {
  const snap = { language_labels: { de: "Deutsch" }, language_labels_en: { de: "German" } };
  const piper = {
    id: "piper-de-kerstin-medium", engine: "piper", category: "tts", name: "Piper",
    installed: true, capabilities: { gpu: false }, languages: ["de"],
  };
  const qwen = {
    id: "qwen3-tts-0.6b", engine: "qwen", category: "tts", name: "Qwen",
    installed: false, capabilities: { gpu: true }, languages: ["de"],
  };
  const ffmpeg = {
    id: "ffmpeg-win64", engine: "ffmpeg", category: "other", name: "FFmpeg (Windows x64)",
    description: "FFmpeg/FFprobe für den M4B-Export", installed: true,
    capabilities: { gpu: false, streaming: false }, languages: [],
  };
  assert.equal(modelIsOther(ffmpeg), true);
  assert.equal(modelIsOther(piper), false);
  assert.equal(modelIsOther({ id: "legacy", engine: "piper" }), false);
  assert.equal(modelIsOther(null), false);

  for (const filter of ["all", "installed", "other"]) {
    assert.equal(modelMatches(ffmpeg, filter, "", snap), true, `${filter} must list other models`);
  }
  for (const filter of ["cpu", "gpu"]) {
    assert.equal(modelMatches(ffmpeg, filter, "", snap), false, `${filter} must not list other models`);
  }
  assert.equal(modelMatches(ffmpeg, "installed", "", snap), true);
  ffmpeg.installed = false;
  assert.equal(modelMatches(ffmpeg, "installed", "", snap), false);
  ffmpeg.installed = true;

  assert.equal(modelMatches(piper, "all", "", snap), true);
  assert.equal(modelMatches(piper, "installed", "", snap), true);
  assert.equal(modelMatches(piper, "cpu", "", snap), true);
  assert.equal(modelMatches(piper, "gpu", "", snap), false);
  assert.equal(modelMatches(piper, "other", "", snap), false);
  assert.equal(modelMatches(qwen, "gpu", "", snap), true);
  assert.equal(modelMatches(qwen, "cpu", "", snap), false);
  assert.equal(modelMatches(qwen, "installed", "", snap), false);
  assert.equal(modelMatches(qwen, "all", "deutsch", snap), true);

  assert.equal(modelMatches(ffmpeg, "other", "ffmpeg", snap), true);
  assert.equal(modelMatches(ffmpeg, "all", "m4b", snap), true);
  assert.equal(modelMatches(ffmpeg, "other", "piper", snap), false);

  const legacy = { id: "old-piper", engine: "piper", name: "Old", installed: true, capabilities: { gpu: false } };
  assert.equal(modelMatches(legacy, "cpu", "", snap), true);
  assert.equal(modelMatches(legacy, "other", "", snap), false);
});

test("translateMessage translates missing FFmpeg and FFprobe hints", () => {
  const ffmpegDe = "FFmpeg ist nicht installiert. Bitte zuerst in der Modellbibliothek unter „Andere“ " +
    "FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg.";
  const ffmpegEn = "FFmpeg is not installed. Please download FFmpeg first in the Model Library under " +
    "“Others”. WAV as ZIP archive also works without FFmpeg.";
  const ffprobeDe = "FFprobe ist nicht installiert. Bitte zuerst in der Modellbibliothek unter „Andere“ " +
    "FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg.";
  const ffprobeEn = "FFprobe is not installed. Please download FFmpeg first in the Model Library under " +
    "“Others”. WAV as ZIP archive also works without FFmpeg.";
  assert.equal(translateMessage(ffmpegDe, "en"), ffmpegEn);
  assert.equal(translateMessage(ffprobeDe, "en"), ffprobeEn);
  assert.equal(translateMessage(ffmpegDe, "de"), ffmpegDe);
  assert.equal(translateMessage(ffmpegEn, "en"), ffmpegEn);
  assert.equal(
    translateMessage("Dieses Werkzeug kann nicht als aktives TTS-Modell geladen werden. " +
      "Es wird nur für den M4B-Export benötigt.", "en"),
    "This tool cannot be loaded as the active TTS model. It is only needed for M4B export.");
});

test("static UI hides activation for other models and filters them from active dropdowns", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const app = fs.readFileSync(path.join(__dirname, "..", "app", "web", "static", "app.js"), "utf8");
  const css = fs.readFileSync(path.join(__dirname, "..", "app", "web", "static", "styles.css"), "utf8");
  assert.ok(app.includes("modelIsOther, modelMatches"));
  assert.ok(app.includes("modelMatches(m, ui.filter, query, snap)"));
  assert.ok(app.includes('t("meta.other")'));
  assert.ok(app.includes("svgIcon(other ? ICONS.other : (gpu ? ICONS.gpu : ICONS.cpu))"));
  assert.ok(app.includes("activateBtn.hidden = !model.installed || other;"));
  assert.ok(app.includes("activateBtn.disabled = other || activeLoaded || !idle || taskActive;"));
  assert.equal((app.match(/filter\(\(m\) => m\.installed && !modelIsOther\(m\)\)/g) || []).length, 2,
    "both active-model dropdowns must exclude other models");
  assert.ok(app.includes("if (!model || modelIsOther(model)) return;"));
  assert.ok(app.includes("if (modelIsOther(model)) {") && app.includes('features.push(t("feat.other"))'));
  assert.ok(css.includes('.model-item[data-engine="ffmpeg"] .model-icon'));
});
