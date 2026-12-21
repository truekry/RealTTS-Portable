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
