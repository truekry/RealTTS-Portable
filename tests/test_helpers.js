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
  editedVoiceSpeedTarget,
  cpToUtf16,
  utf16ToCp,
  normalizeNewlines,
  selectionLeftEdge,
  selectionSuffix,
  makeChapterSession,
  makeRequestId,
  isChapterCompatibleResponse,
  modelCleanupState,
  preparedFileName,
  parsePauseMillis,
  parsePauses,
  pausesAreZero,
  serializePauseSettings,
  parseStoredPauseSettings,
  generationCapabilitiesFor,
  visibleAdvancedControls,
  validateGeneration,
  canonicalGeneration,
  startupPlan,
  scheduleGap,
  shouldOfferPreparation,
  estimateRemainingSeconds,
  chapterMatchesRequest,
  chapterSnapshot,
  chapterUsable,
  findChapterSegment,
  cursorChapterOffset,
  findChapterForCursor,
  chapterMetaRange,
  normalizePronunciation,
  staleChapterSnapshotIds,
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

test("isChapterCompatibleResponse accepts only an explicit compatible true", () => {
  assert.equal(isChapterCompatibleResponse({ ok: true, compatible: true }), true);
  assert.equal(isChapterCompatibleResponse({ compatible: true }), true);
  assert.equal(isChapterCompatibleResponse({ compatible: false }), false);
  assert.equal(isChapterCompatibleResponse({ compatible: "true" }), false);
  assert.equal(isChapterCompatibleResponse({ compatible: 1 }), false);
  assert.equal(isChapterCompatibleResponse({ ok: true }), false);
  assert.equal(isChapterCompatibleResponse(null), false);
  assert.equal(isChapterCompatibleResponse(undefined), false);
  assert.equal(isChapterCompatibleResponse(true), false);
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
  assert.equal(pausesAreZero({ sentence: 0, line: 0, paragraph: 0 }), true);
  assert.equal(pausesAreZero({}), true);
  assert.equal(pausesAreZero({ line: 1 }), false);
  assert.equal(pausesAreZero({ bad: 1 }), false);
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

test("canonicalGeneration produces stable identities and generationCapabilitiesFor reads the model map", () => {
  assert.equal(canonicalGeneration({ seed: 7 }), '{"seed":7}');
  assert.equal(canonicalGeneration({ seed: 7 }), canonicalGeneration({ seed: 7, extra: undefined }));
  assert.equal(canonicalGeneration(null), "{}");
  assert.equal(canonicalGeneration({ a: 1, b: 2 }), canonicalGeneration({ b: 2, a: 1 }));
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
  assert.equal(shouldOfferPreparation(0), false);
  assert.equal(shouldOfferPreparation(1), false);
  assert.equal(shouldOfferPreparation(2), true);
  assert.equal(shouldOfferPreparation(3), true);
  assert.equal(shouldOfferPreparation(NaN), false);
});

test("estimateRemainingSeconds extrapolates from processed code points", () => {
  assert.equal(estimateRemainingSeconds({ totalChars: 100, processedChars: 40, elapsedSeconds: 20 }), 30);
  assert.equal(estimateRemainingSeconds({ totalChars: 100, processedChars: 100, elapsedSeconds: 20 }), 0);
  assert.equal(estimateRemainingSeconds({ totalChars: 100, processedChars: 0, elapsedSeconds: 20 }), null);
  assert.equal(estimateRemainingSeconds({ totalChars: 0, processedChars: 10, elapsedSeconds: 20 }), null);
  assert.equal(estimateRemainingSeconds({ totalChars: 100, processedChars: 10, elapsedSeconds: -1 }), null);
  assert.equal(estimateRemainingSeconds(null), null);
});

test("chapter identity matches text, model, voice, language, instruction and canonical generation", () => {
  const request = {
    full: "  Echo. Echo.  ",
    trimmed: "Echo. Echo.",
    origin: 2,
    model_id: "model-a",
    voice_id: "voice-a",
    instruct: " warm ",
    language: "de",
    generation: { seed: 7 },
  };
  const snapshot = chapterSnapshot("c1", request, 4);
  assert.equal(snapshot.chapter_id, "c1");
  assert.equal(snapshot.order, 4);
  assert.equal(snapshot.instruct, "warm");
  assert.equal(snapshot.origin, 2);
  assert.notEqual(snapshot.generation, request.generation);
  assert.equal(chapterMatchesRequest(snapshot, request), true);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, instruct: "warm" }), true);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, voice_id: "voice-b" }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, model_id: "model-b" }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, full: "Other" }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, trimmed: "Echo." }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, origin: 0 }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, language: "en" }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, instruct: "other" }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, generation: { seed: 8 } }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, generation: {} }), false);
  assert.equal(chapterMatchesRequest(snapshot, null), false);
  assert.equal(chapterMatchesRequest(null, request), false);
});

test("chapterUsable and findChapterSegment require committed audio and exact boundaries", () => {
  assert.equal(chapterUsable({ chapter_id: "c1", state: "ready", segments: 2 }), true);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "ready", segments: 0 }), false);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "rendering", segments: 1 }), false);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "rendering", segments: 0 }), false);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "queued", segments: 5 }), false);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "failed", segments: 5 }), false);
  assert.equal(chapterUsable({ chapter_id: "c1", state: "cancelled", segments: 5 }), false);
  assert.equal(chapterUsable({ state: "ready" }), false);
  assert.equal(chapterUsable(null), false);

  assert.equal(findChapterSegment([0, 5, 10], 0), 0);
  assert.equal(findChapterSegment([0, 5, 10], 5), 1);
  assert.equal(findChapterSegment([0, 5, 10], 10), 2);
  assert.equal(findChapterSegment([0, 5, 10], 6), -1);
  assert.equal(findChapterSegment([0, 5, 10], -1), -1);
  assert.equal(findChapterSegment([0, 5, 10], 1.5), -1);
  assert.equal(findChapterSegment(null, 0), -1);
});

test("cursorChapterOffset maps a UTF-16 cursor to code points relative to the trimmed text", () => {
  const full = "  😀 Intro. Echo.  ";
  const suffix = selectionSuffix(full, 0);
  const snapshot = chapterSnapshot("c1", {
    full, trimmed: suffix.text, origin: suffix.base,
    model_id: "m", voice_id: "v", instruct: "", language: "en", generation: {},
  }, 1);
  assert.equal(snapshot.trimmed, "😀 Intro. Echo.");
  assert.equal(snapshot.origin, 2);
  const echoUtf16 = full.indexOf("Echo.");
  assert.equal(cursorChapterOffset(snapshot, full, echoUtf16), 9);
  assert.equal(cursorChapterOffset(snapshot, full, suffix.base), 0);
  assert.equal(cursorChapterOffset(snapshot, full, 0), null);
  assert.equal(cursorChapterOffset(snapshot, full, full.length), null);
  assert.equal(cursorChapterOffset(snapshot, "changed", echoUtf16), null);
  assert.equal(cursorChapterOffset(null, full, echoUtf16), null);
});

test("findChapterForCursor binds exact text, voice, model, generation and verified starts", () => {
  const full = "Echo. Echo.";
  const suffix = selectionSuffix(full, 0);
  const request = {
    full, trimmed: suffix.text, origin: suffix.base,
    model_id: "m1", voice_id: "v1", instruct: "", language: "en", generation: { seed: 7 },
  };
  const snapshot = chapterSnapshot("c1", request, 1);
  const chapters = [{ chapter_id: "c1", state: "ready", segments: 2, starts: [0, 6] }];
  const second = full.indexOf("Echo.", 1);
  const cpSecond = utf16ToCp(full, second);
  const hit = findChapterForCursor({ chapters, snapshots: [snapshot], request, cursorCp: cpSecond });
  assert.ok(hit);
  assert.equal(hit.chapter_id, "c1");
  assert.equal(hit.segment_index, 1);
  assert.equal(hit.snapshot, snapshot);
  // Mid-segment positions never guess a sample offset.
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request, cursorCp: cpSecond + 2 }), null);
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request, cursorCp: 3 }), null);
  // Stale takes (text/model/voice/generation) are not reused automatically.
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request: { ...request, model_id: "m2" }, cursorCp: cpSecond }), null);
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request: { ...request, voice_id: "v2" }, cursorCp: cpSecond }), null);
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request: { ...request, generation: { seed: 8 } }, cursorCp: cpSecond }), null);
  assert.equal(findChapterForCursor({ chapters, snapshots: [snapshot], request: { ...request, full: "Echo! Echo.", trimmed: "Echo! Echo." }, cursorCp: cpSecond }), null);
  // Queued/rendering/failed chapters are not usable for automatic replay; only a ready take is.
  assert.equal(findChapterForCursor({
    chapters: [{ ...chapters[0], state: "queued" }], snapshots: [snapshot], request, cursorCp: cpSecond,
  }), null);
  assert.equal(findChapterForCursor({
    chapters: [{ ...chapters[0], state: "rendering", segments: 2 }], snapshots: [snapshot], request, cursorCp: cpSecond,
  }), null);
  assert.equal(findChapterForCursor({
    chapters: [{ ...chapters[0], state: "failed", segments: 2 }], snapshots: [snapshot], request, cursorCp: cpSecond,
  }), null);
  assert.equal(findChapterForCursor({
    chapters: [{ ...chapters[0], state: "ready", segments: 1, starts: [0] }], snapshots: [snapshot], request, cursorCp: cpSecond,
  }), null);
  // Latest matching take wins when several exist.
  const older = chapterSnapshot("c-old", request, 1);
  const newer = chapterSnapshot("c-new", request, 2);
  const both = findChapterForCursor({
    chapters: [{ chapter_id: "c-old", state: "ready", segments: 2, starts: [0, 6] },
      { chapter_id: "c-new", state: "ready", segments: 2, starts: [0, 6] }],
    snapshots: [older, newer], request, cursorCp: cpSecond,
  });
  assert.equal(both.chapter_id, "c-new");
});

test("chapterMetaRange maps whole-prepared-text code-point spans from the snapshot origin", () => {
  const full = "  😀 Intro. Echo.  ";
  const suffix = selectionSuffix(full, 0);
  const snapshot = chapterSnapshot("c1", {
    full, trimmed: suffix.text, origin: suffix.base,
    model_id: "m", voice_id: "v", instruct: "", language: "en", generation: {},
  }, 1);
  // "Echo." is code points 9..14 relative to the prepared trimmed text, also for segment_index > 0.
  const range = chapterMetaRange(snapshot, { index: 1, start: 9, end: 14, text: "Echo." });
  assert.deepEqual(range, { start: 12, end: 17 });
  assert.equal(full.slice(range.start, range.end), "Echo.");
  assert.equal(chapterMetaRange(snapshot, { index: 2, start: 0, end: 5, silence: true }), null);
  assert.equal(chapterMetaRange(null, { start: 0, end: 5 }), null);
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

test("normalizePronunciation keeps effective dictionary rules in compile order", () => {
  const entries = [
    { id: "pron-b", word: "KI", replacement: "K I", case_sensitive: false },
    { id: "pron-a", word: "SQL", replacement: "Sequel", case_sensitive: true },
    { id: "pron-c", word: "  ", replacement: "ignored" },
    { id: "pron-d", word: "KI", replacement: "Künstliche Intelligenz", case_sensitive: false },
  ];
  const normalized = normalizePronunciation(entries);
  assert.deepEqual(normalized, [
    { word: "SQL", replacement: "Sequel", case_sensitive: true },
    { word: "KI", replacement: "K I", case_sensitive: false },
    { word: "KI", replacement: "Künstliche Intelligenz", case_sensitive: false },
  ]);
  // Entry IDs do not matter; equal-length rule order is stable and matters.
  assert.deepEqual(normalizePronunciation([
    { id: "other-id", word: "SQL", replacement: "Sequel", case_sensitive: true },
    { id: "x", word: "KI", replacement: "K I", case_sensitive: false },
    { id: "y", word: "KI", replacement: "Künstliche Intelligenz", case_sensitive: false },
  ]), normalized);
  assert.notDeepEqual(normalizePronunciation([
    { word: "KI", replacement: "Künstliche Intelligenz", case_sensitive: false },
    { word: "KI", replacement: "K I", case_sensitive: false },
    { word: "SQL", replacement: "Sequel", case_sensitive: true },
  ]), normalized);
  assert.deepEqual(normalizePronunciation(null), []);
});

test("chapter identity includes the pronunciation dictionary snapshot", () => {
  const dictionaryA = [
    { id: "pron-1", word: "SQL", replacement: "Sequel", case_sensitive: false },
    { id: "pron-2", word: "Dr.", replacement: "Doktor", case_sensitive: true },
  ];
  const request = {
    full: "SQL von Dr. Meyer.",
    trimmed: "SQL von Dr. Meyer.",
    origin: 0,
    model_id: "m1",
    voice_id: "v1",
    instruct: "",
    language: "de",
    generation: {},
    pronunciation: dictionaryA,
  };
  const snapshot = chapterSnapshot("c1", request, 1);
  assert.equal(chapterMatchesRequest(snapshot, request), true);
  // Same rules and effective order with fresh entry IDs still match.
  assert.equal(chapterMatchesRequest(snapshot, {
    ...request,
    pronunciation: [{ id: "new-a", word: "SQL", replacement: "Sequel", case_sensitive: false },
      { id: "new-b", word: "Dr.", replacement: "Doktor", case_sensitive: true }],
  }), true);
  // Changing a replacement, case sensitivity, adding or removing a rule invalidates the take.
  assert.equal(chapterMatchesRequest(snapshot, {
    ...request,
    pronunciation: [{ ...dictionaryA[0], replacement: "Ess Cue Ell" }, dictionaryA[1]],
  }), false);
  assert.equal(chapterMatchesRequest(snapshot, {
    ...request,
    pronunciation: [{ ...dictionaryA[0], case_sensitive: true }, dictionaryA[1]],
  }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, pronunciation: [dictionaryA[0]] }), false);
  assert.equal(chapterMatchesRequest(snapshot, {
    ...request,
    pronunciation: [...dictionaryA, { id: "pron-3", word: "Meyer", replacement: "Maier", case_sensitive: true }],
  }), false);
  assert.equal(chapterMatchesRequest(snapshot, { ...request, pronunciation: [] }), false);
  // The snapshot stores its own copy of the dictionary rules.
  dictionaryA[0].replacement = "Mutated later";
  assert.equal(snapshot.pronunciation[0].replacement, "Sequel");
  assert.equal(snapshot.pronunciation[1].replacement, "Doktor");
});

test("staleChapterSnapshotIds releases evicted, cancelled and failed texts but keeps prepare races", () => {
  const snapshots = [
    { chapter_id: "evicted-old", full: "a", order: 1 },
    { chapter_id: "evicted-new", full: "b", order: 5 },
    { chapter_id: "cancelled", full: "c", order: 2 },
    { chapter_id: "failed", full: "d", order: 3 },
    { chapter_id: "ready", full: "e", order: 4 },
    { chapter_id: "rendering", full: "f", order: 6 },
    { chapter_id: "queued", full: "g", order: 7 },
  ];
  const chapters = [
    { chapter_id: "cancelled", state: "cancelled", segments: 0 },
    { chapter_id: "failed", state: "failed", segments: 0 },
    { chapter_id: "ready", state: "ready", segments: 2 },
    { chapter_id: "rendering", state: "rendering", segments: 0 },
    { chapter_id: "queued", state: "queued", segments: 0 },
  ];
  // A refresh that started at order 4: old missing snapshot is evicted, order 5 prepare raced it.
  assert.deepEqual(
    staleChapterSnapshotIds(snapshots, chapters, 4).sort(),
    ["cancelled", "evicted-old", "failed"],
  );
  // When the refresh started after order 5, the evicted chapter is also released.
  assert.deepEqual(
    staleChapterSnapshotIds(snapshots, chapters, 5).sort(),
    ["cancelled", "evicted-new", "evicted-old", "failed"],
  );
  assert.deepEqual(staleChapterSnapshotIds([], chapters, 0), []);
  assert.deepEqual(staleChapterSnapshotIds(snapshots, [], Infinity).sort(),
    ["cancelled", "evicted-new", "evicted-old", "failed", "queued", "ready", "rendering"]);
});

test("static UI exposes icon transport and files tab without audiobook or playback-mode remnants", () => {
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
  const modelsStart = html.indexOf('id="tab-models"');
  const voicesStart = html.indexOf('id="tab-voices"');
  const settingsStart = html.indexOf('id="tab-settings"');
  const advancedIndex = html.indexOf('id="advancedPanel"');
  const storageNoteIndex = html.indexOf('data-i18n="settings.storageNote"');
  assert.ok(readStart > 0 && modelsStart > readStart && voicesStart > modelsStart && settingsStart > voicesStart,
    "tab panels must be ordered read, models, voices, settings");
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

  const readSlice = html.slice(readStart, modelsStart);
  for (const marker of ["modelList", "modelSearch", "librarySummary", "sidebar", "<aside"]) {
    assert.equal(readSlice.includes(marker), false, `Read tab still contains model library marker ${marker}`);
  }
  assert.ok(readSlice.includes('id="activeModelSelect"'), "activeModelSelect missing from Read tab");
  assert.equal(html.includes("activeModelName"), false, "activeModelName must be removed");
  assert.equal(app.includes("activeModelName"), false, "app.js still references activeModelName");

  const readBtnIndex = html.indexOf('id="tabBtnRead"');
  const modelsBtnIndex = html.indexOf('id="tabBtnModels"');
  const voicesBtnIndex = html.indexOf('id="tabBtnVoices"');
  assert.ok(readBtnIndex > 0 && modelsBtnIndex > readBtnIndex && voicesBtnIndex > modelsBtnIndex,
    "tabBtnModels must sit directly after tabBtnRead and before tabBtnVoices");
  assert.equal(html.slice(html.indexOf("</button>", readBtnIndex), html.lastIndexOf("<button", modelsBtnIndex)).includes('role="tab"'), false,
    "no other tab button may sit between tabBtnRead and tabBtnModels");
  assert.ok(html.includes('id="tabBtnModels"') && html.includes('data-tab="models"')
    && html.includes('aria-controls="tab-models"'), "Model Library tab button attributes missing");
  const modelsSlice = html.slice(modelsStart, voicesStart);
  for (const id of ["modelList", "modelSearch", "librarySummary", "taskBox", "downloadBtn", "activateBtn", "verifyBtn", "deleteBtn", "modelInfoBtn"]) {
    assert.ok(modelsSlice.includes(`id="${id}"`), `#tab-models missing ${id}`);
  }
  const filterChips = [...modelsSlice.matchAll(/data-filter="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(filterChips, ["all", "installed", "cpu", "gpu"], "filter chips must be all/installed/cpu/gpu");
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

  for (const key of ["nav.read", "nav.models", "filter.cpu", "filter.gpu"]) {
    assert.ok(app.includes(`"${key}"`), `missing i18n key ${key}`);
  }
  assert.ok(app.includes('"nav.read": "Read"') && app.includes('"nav.read": "Vorlesen"'),
    "nav.read must be EN Read / DE Vorlesen");
  assert.ok(app.includes('"nav.models": "Model Library"') && app.includes('"nav.models": "Modellbibliothek"'),
    "nav.models i18n missing");
  assert.ok(app.includes('"filter.cpu": "CPU"') && app.includes('"filter.gpu": "GPU"'),
    "filter.cpu/gpu i18n missing");
  assert.equal(app.includes('"filter.piper"') || app.includes('"filter.cloning"'),
    false, "old piper/cloning filter keys must be removed");

  assert.equal(html.includes("modeSelect"), false);
  assert.equal(app.includes("modeSelect"), false);
  assert.equal(app.includes("audiobook"), false);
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
  assert.ok(playFileBody.includes("/api/files/audio") || playFileBody.includes("fetchFileBlob"));
  assert.equal(/playbackRate|preservesPitch|pauses_ms|settings\.speed/.test(playFileBody), false,
    "playFile must play the stored WAV without speed/pause re-application");
  assert.ok(playFileBody.includes("audio.volume") || playFileBody.includes("filePlayer.volume"),
    "playFile must apply the file player volume");
  assert.ok(playFileBody.includes("renderFilePlayer"), "playFile must update the player bar");
  const renderFilePlayerBody = app.slice(app.indexOf("function renderFilePlayer()"), app.indexOf("function stopFilePlayback()"));
  assert.ok(renderFilePlayerBody.includes("seek.value = String(time.current)"),
    "renderFilePlayer must sync fileSeek from playback time");
  assert.equal(renderFilePlayerBody.includes("document.activeElement !== seek"), false,
    "renderFilePlayer must sync fileSeek even while it is focused");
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
