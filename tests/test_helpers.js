// Node self-tests for app/web/static/helpers.js (run: node --test tests/test_helpers.js)
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  decodePcmBase64,
  isTextFile,
  formatBytes,
  formatSeconds,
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
