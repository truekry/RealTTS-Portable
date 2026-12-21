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

  // Returns the character range to highlight in the editor, or null when it cannot be located.
  function highlightRange(full, meta, highlightFull, highlightBase) {
    if (!meta) return null;
    full = String(full ?? "");
    let start = 0;
    let end = 0;
    if (full === highlightFull) {
      start = Number(highlightBase) + Number(meta.start);
      end = Number(highlightBase) + Number(meta.end);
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

  return { decodePcmBase64, isTextFile, formatBytes, formatSeconds, highlightRange };
});
