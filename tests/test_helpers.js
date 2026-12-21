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
