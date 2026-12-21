/* RealTTS Portable - pure frontend helpers (browser + Node) */
(function (root, factory) {
  "use strict";
  const helpers = factory();
  if (typeof module === "object" && module.exports) module.exports = helpers;
  if (root) root.RealTTSHelpers = helpers;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  // PCM chunks from the server are base64-encoded little-endian signed 16-bit samples.
  function decodePcmBase64(b64) {
    const binary = atob(b64);
    const length = binary.length;
    const bytes = new Uint8Array(length);
    for (let i = 0; i < length; i += 1) bytes[i] = binary.charCodeAt(i);
    const view = new DataView(bytes.buffer);
    const count = Math.floor(length / 2);
    const samples = new Float32Array(count);
    for (let i = 0; i < count; i += 1) samples[i] = view.getInt16(i * 2, true) / 32768;
    return samples;
  }

  const TEXT_EXTENSIONS = new Set([
    ".txt", ".text", ".md", ".markdown", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml",
    ".ini", ".cfg", ".srt", ".vtt", ".sub", ".html", ".htm", ".css", ".js", ".py",
  ]);
  function isTextFile(file) {
    if (!file) return false;
    if (file.type && (file.type.startsWith("text/") || ["application/json", "application/xml", "application/x-yaml"].includes(file.type))) return true;
    const name = String(file.name || "").toLowerCase();
    return Array.from(TEXT_EXTENSIONS).some((ext) => name.endsWith(ext));
  }

  const nf = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1 });
  function formatBytes(bytes) {
    let value = Number(bytes) || 0;
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
    return `${i === 0 ? Math.round(value) : nf.format(value)} ${units[i]}`;
  }
  function formatSeconds(seconds) {
    if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "–";
    const v = Number(seconds);
    if (v < 1) return `${Math.round(v * 1000)} ms`;
    return `${v.toFixed(2).replace(".", ",")} s`;
  }

  // Server offsets count Python code points; JS string indices count UTF-16 units (non-BMP = 2).
  function cpToUtf16(text, base, offset) {
    const cp = Number(offset) || 0;
    if (cp <= 0 || base < 0 || base > text.length) return base + cp;
    let index = base;
    let remaining = cp;
    while (remaining > 0 && index < text.length) {
      const code = text.charCodeAt(index);
      index += code >= 0xD800 && code <= 0xDBFF && index + 1 < text.length ? 2 : 1;
      remaining -= 1;
    }
    return index;
  }

  // Returns the character range to highlight in the editor, or null when it cannot be located.
  function highlightRange(full, meta, highlightFull, highlightBase) {
    if (!meta) return null;
    full = String(full ?? "");
    let start = 0;
    let end = 0;
    if (full === highlightFull) {
      const base = Number(highlightBase) || 0;
      start = cpToUtf16(full, base, meta.start);
      end = cpToUtf16(full, base, meta.end);
    } else if (meta.text) {
      const found = full.indexOf(String(meta.text));
      if (found < 0) return null;
      start = found;
      end = found + String(meta.text).length;
    } else {
      return null;
    }
    start = Math.max(0, Math.min(full.length, start));
    end = Math.max(start, Math.min(full.length, end));
    return { start, end };
  }

  // Stable part of a voice id across languages: "clone:<id>:<lang>" / "design:<id>:<lang>" -> "clone:<id>".
  function voiceIdentity(voiceId) {
    const id = String(voiceId || "");
    if (!id.startsWith("clone:") && !id.startsWith("design:")) return "";
    const last = id.lastIndexOf(":");
    return last > id.indexOf(":") ? id.slice(0, last) : "";
  }

  // Picks the voice for a new language: same clone/design identity, then same speaker, then first voice.
  function nextVoiceForLanguage(voices, currentVoiceId, language) {
    const all = Array.isArray(voices) ? voices : [];
    const inLang = all.filter((v) => v && v.language === language);
    if (!inLang.length) return null;
    const current = all.find((v) => v && v.id === currentVoiceId) || null;
    const identity = voiceIdentity(current ? current.id : currentVoiceId);
    if (identity) {
      const match = inLang.find((v) => voiceIdentity(v.id) === identity);
      if (match) return match;
    }
    if (current && current.speaker) {
      const match = inLang.find((v) => v.speaker === current.speaker);
      if (match) return match;
    }
    return inLang[0];
  }

  return { decodePcmBase64, isTextFile, formatBytes, formatSeconds, highlightRange, nextVoiceForLanguage };
});
