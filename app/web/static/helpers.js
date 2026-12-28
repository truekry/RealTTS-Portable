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
  function formatMediaTime(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return "0:00";
    const total = Math.floor(value);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const ss = String(secs).padStart(2, "0");
    if (hours > 0) return `${hours}:${String(minutes).padStart(2, "0")}:${ss}`;
    return `${minutes}:${ss}`;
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

  // ---------- version guard (server boot_id) ----------
  // Returns { accept, stateVersion, bootId }: a new server process (boot_id change) resets
  // the client's highest seen state_version so open tabs recover after a restart.
  function nextStateVersion(currentVersion, currentBootId, snap) {
    const version = Number(snap && snap.state_version);
    const rawBoot = snap && snap.boot_id;
    const bootId = rawBoot !== undefined && rawBoot !== null && rawBoot !== "" ? String(rawBoot) : null;
    let stateVersion = Number(currentVersion) || 0;
    let nextBoot = currentBootId !== undefined && currentBootId !== null && currentBootId !== ""
      ? String(currentBootId) : null;
    if (bootId !== null && bootId !== nextBoot) {
      nextBoot = bootId;
      stateVersion = 0;
    }
    if (Number.isFinite(version) && version > 0) {
      if (stateVersion && version < stateVersion) {
        return { accept: false, stateVersion, bootId: nextBoot };
      }
      stateVersion = Math.max(stateVersion, version);
    }
    return { accept: true, stateVersion, bootId: nextBoot };
  }

  // ---------- finish POST retry ----------
  // Calls send() up to delays.length + 1 times, waiting delays[i-1] before retry i.
  // Success requires an accepted===true response (or boolean true); accepted===false stops early.
  async function retryFinish(send, delays, wait) {
    const retries = Array.isArray(delays) ? delays : [];
    const sleep = typeof wait === "function" ? wait : (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    for (let attempt = 0; attempt <= retries.length; attempt += 1) {
      if (attempt > 0) await sleep(Number(retries[attempt - 1]) || 0);
      try {
        const result = await send(attempt);
        if (result === true || (result && result.accepted === true)) return true;
        if (result && result.accepted === false) return false;
      } catch (err) { /* retry */ }
    }
    return false;
  }

  // ---------- English translations of German server messages ----------
  // Suffix appended by core/hardware.py to every GPU detection error; translated once so the
  // hardware patterns below only need to rewrite their prefix.
  const NVIDIA_HINT_DE = "Qwen3-TTS benötigt eine NVIDIA-GPU mit CUDA-12-kompatiblem Treiber. OmniVoice kann auch ohne NVIDIA-GPU über Vulkan oder CPU laufen. Piper läuft ohne GPU auf der CPU und ist als Alternative verfügbar.";
  const NVIDIA_HINT_EN = "Qwen3-TTS requires an NVIDIA GPU with a CUDA-12-compatible driver. OmniVoice can also run without an NVIDIA GPU via Vulkan or CPU. Piper runs on the CPU without a GPU and is available as an alternative.";
  const QWEN_PHASE_EN = { Laden: "load", Synthese: "synthesis", Stimmwechsel: "voice switch" };
  function translateGpuSummary(summary) {
    const text = String(summary || "");
    const match = /^(.+), Treiber (.+), (-?\d+) MB VRAM$/.exec(text);
    if (match) return `${match[1]}, driver ${match[2]}, ${match[3]} MB VRAM`;
    return translateMessage(text);
  }
  const DE_EN_VERBS = { gespeichert: "saved", aktualisiert: "updated", gelöscht: "deleted", importiert: "imported" };
  const DE_EN_EXACT = {
    "Bereit.": "Ready.",
    "Wiedergabe pausiert.": "Playback paused.",
    "Wiedergabe fortgesetzt.": "Playback resumed.",
    "Wiedergabe gestoppt.": "Playback stopped.",
    "Fertig vorgelesen.": "Finished reading.",
    "Modell entladen (Arbeitsspeicher/VRAM freigegeben).": "Model unloaded (memory/VRAM freed).",
    "Download wird vorbereitet …": "Preparing download …",
    "Download wird abgebrochen …": "Cancelling download …",
    "Download abgebrochen. Bereits geladene Daten bleiben erhalten und werden beim nächsten Start fortgesetzt.":
      "Download cancelled. Already loaded data is kept and continues on the next start.",
    "Integritätsprüfung läuft …": "Integrity check running …",
    "Integritätsprüfung läuft (SHA-256) …": "Integrity check running (SHA-256) …",
    "Referenzstimme gelöscht.": "Reference voice deleted.",
    "Gespeicherte Stimme gelöscht.": "Saved voice deleted.",
    "Kein Client hat Audiodaten abgerufen – Wiedergabe wurde beendet.":
      "No client fetched audio data – playback was stopped.",
    "Verbindung zum Server verloren – läuft die Anwendung noch?":
      "Connection to the server lost – is the application still running?",
    "Der Server hat keine Wiedergabe-Kennung geliefert.": "The server did not return a playback ID.",
    "Bitte zuerst einen Text zum Vorlesen eingeben.": "Please enter some text to read aloud first.",
    "Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche weibliche Stimme, ruhig und klar.“":
      "Please enter a voice description, e.g. “A warm, friendly female voice, calm and clear.”",
    "Keine Referenzstimme vorhanden. Bitte zuerst im Bereich Stimmklonung eine Audiodatei hochladen.":
      "No reference voice available. Please upload an audio file in the Voice cloning section first.",
    "Der lokale Server ist nicht erreichbar. Läuft RealTTS Portable noch?":
      "The local server is not reachable. Is RealTTS Portable still running?",
    "Es läuft bereits eine Wiedergabe oder ein Modell wird geladen.":
      "Playback is already running or a model is loading.",
    "Das aktive Modell ist nicht installiert. Bitte zuerst ein Modell herunterladen und aktivieren.":
      "The active model is not installed. Please download and activate a model first.",
    "Für das aktive Modell sind keine Stimmen verfügbar.": "No voices are available for the active model.",
    "Die gewählte Stimme ist für das aktive Modell nicht verfügbar. Bitte erneut auswählen.":
      "The selected voice is not available for the active model. Please select again.",
    "Die gewählte Stimme ist für das aktive Modell nicht verfügbar.":
      "The selected voice is not available for the active model.",
    "Es läuft keine Wiedergabe, die pausiert werden kann.": "No playback is running that can be paused.",
    "Es läuft keine pausierte Wiedergabe.": "No paused playback is running.",
    "Es läuft keine Wiedergabe, die gestoppt werden kann.": "No playback is running that can be stopped.",
    "Stimme und Sprache können nicht während der Wiedergabe oder des Ladens gewechselt werden.":
      "Voice and language cannot be changed during playback or loading.",
    "Kein aktives Modell.": "No active model.",
    "Diese Sprache wird vom aktiven Modell nicht unterstützt.":
      "This language is not supported by the active model.",
    "Für die gewählte Sprache ist keine Stimme verfügbar.": "No voice is available for the selected language.",
    "Modellreparatur ist während Wiedergabe oder Laden nicht möglich.":
      "Model repair is not possible during playback or loading.",
    "Unbekanntes Modell.": "Unknown model.",
    "Dieses Modell ist bereits installiert.": "This model is already installed.",
    "Es läuft bereits ein Download oder eine Integritätsprüfung. Bitte abwarten oder abbrechen.":
      "A download or integrity check is already running. Please wait or cancel it.",
    "Es läuft bereits ein Download oder eine Integritätsprüfung.":
      "A download or integrity check is already running.",
    "Es ist kein Download aktiv.": "No download is active.",
    "Modellwechsel ist während Wiedergabe oder Laden nicht möglich.":
      "Switching models is not possible during playback or loading.",
    "Bitte warten, bis Download oder Integritätsprüfung beendet sind.":
      "Please wait until the download or integrity check has finished.",
    "Das Modell ist noch nicht vollständig installiert. Bitte zuerst herunterladen.":
      "The model is not fully installed yet. Please download it first.",
    "Das Modell ist nicht installiert und kann nicht geprüft werden.":
      "The model is not installed and cannot be verified.",
    "Das Modell ist nicht installiert.": "The model is not installed.",
    "Das aktive Modell kann nicht gelöscht werden. Bitte zuerst ein anderes Modell aktivieren.":
      "The active model cannot be deleted. Please activate another model first.",
    "Löschen ist während Wiedergabe oder Laden nicht möglich.":
      "Deleting is not possible during playback or loading.",
    "Bitte warten, bis Wiedergabe oder Laden beendet sind.":
      "Please wait until playback or loading has finished.",
    "Die Stimm-Anweisung ist zu lang (höchstens 600 Zeichen).":
      "The voice instruction is too long (max. 600 characters).",
    "Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice.":
      "Voice style instructions are only supported by Qwen3-TTS 1.7B CustomVoice.",
    "Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice. Bitte das Feld leeren.":
      "Voice style instructions are only supported by Qwen3-TTS 1.7B CustomVoice. Please clear the field.",
    "Die Audiodatei konnte nicht dekodiert werden.": "The audio file could not be decoded.",
    "Der Text ist zu lang (höchstens 200.000 Zeichen).":
      "The text is too long (max. 200,000 characters).",
    "Die Audiodatei ist zu lang (höchstens 2 Stunden).":
      "The audio file is too long (max. 2 hours).",
    "Nicht genügend freier Speicherplatz für vorbereitete Audiodateien.":
      "Not enough free disk space for prepared audio files.",
    "Freier Speicherplatz für vorbereitete Audiodateien konnte nicht ermittelt werden.":
      "Free disk space for prepared audio files could not be determined.",
    "Speicherkontingent für vorbereitete Audiodateien ist erschöpft.":
      "Storage quota for prepared audio files is exhausted.",
    "Für OmniVoice ist das Transkript der Referenzaufnahme erforderlich (der genaue gesprochene Text der Audiodatei).":
      "For OmniVoice the transcript of the reference recording is required (the exact spoken text of the audio file).",
    "Keine Audioausgabe verfügbar.": "No audio output available.",
    // reference voice upload / clone validation
    "Bitte einen Namen für die Referenzstimme angeben.": "Please enter a name for the reference voice.",
    "Der Name der Referenzstimme darf höchstens 40 Zeichen lang sein.":
      "The reference voice name may be at most 40 characters long.",
    "Das Transkript darf höchstens 2000 Zeichen lang sein.": "The transcript may be at most 2000 characters long.",
    "Die hochgeladene Audiodatei ist leer.": "The uploaded audio file is empty.",
    "Die Audiodatei ist zu groß (erlaubt sind höchstens 25 MB).": "The audio file is too large (max. 25 MB).",
    "Nur WAV-, FLAC- und OGG-Audiodateien werden unterstützt (kein MP3).":
      "Only WAV, FLAC and OGG audio files are supported (no MP3).",
    "Die Audiodatei enthält keine gültigen Audiodaten.": "The audio file does not contain valid audio data.",
    "Bitte eine Mono- oder Stereo-Aufnahme verwenden.": "Please use a mono or stereo recording.",
    "Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).":
      "The reference recording is too short (at least 1 second required).",
    "Die Referenzaufnahme ist zu lang (höchstens 60 Sekunden).":
      "The reference recording is too long (max. 60 seconds).",
    "Diese Referenzstimme existiert nicht (mehr).": "This reference voice no longer exists.",
    "Ungültiges Sprechtempo.": "Invalid speaking speed.",
    "Die Audiodatei der Referenzstimme ist ungültig.": "The reference voice's audio file is invalid.",
    "Die Audiodatei der Referenzstimme fehlt.": "The reference voice's audio file is missing.",
    "Die Audiodatei der Referenzstimme ist zu groß für den Export.":
      "The reference voice's audio file is too large to export.",
    "Ungültige Stimmendatei (JSON-Objekt erwartet).": "Invalid voice file (JSON object expected).",
    "Ungültige Stimmendatei (Format „realtts-clone“ erwartet).":
      "Invalid voice file (“realtts-clone” format expected).",
    "Nicht unterstützte Version der Stimmendatei.": "Unsupported voice file version.",
    "Die Stimmendatei enthält keine Audiodaten.": "The voice file contains no audio data.",
    "Die Audiodaten in der Stimmendatei konnten nicht dekodiert werden.":
      "The audio data in the voice file could not be decoded.",
    "Die Stimmendatei ist beschädigt (Prüfsumme stimmt nicht).":
      "The voice file is corrupted (checksum mismatch).",
    "Ungültiges Sprechtempo in der Stimmendatei.": "Invalid speaking speed in the voice file.",
    "Referenzstimmen können nur mit dem aktiven Voice-Cloning-Modell (Qwen3-TTS 1.7B Base oder OmniVoice) hochgeladen werden. Bitte dieses Modell zuerst herunterladen und aktivieren.":
      "Reference voices can only be uploaded with the active voice-cloning model (Qwen3-TTS 1.7B Base or OmniVoice). Please download and activate that model first.",
    "Referenzstimmen können nur mit dem aktiven Voice-Cloning-Modell (OmniVoice oder Qwen3-TTS 1.7B Base) importiert werden. Bitte dieses Modell zuerst aktivieren.":
      "Reference voices can only be imported with the active voice-cloning model (OmniVoice or Qwen3-TTS 1.7B Base). Please activate that model first.",
    "Stimmen können nur mit dem aktiven VoiceDesign-Modell (OmniVoice oder Qwen3-TTS 1.7B VoiceDesign) gespeichert werden. Bitte dieses Modell zuerst herunterladen und aktivieren.":
      "Voices can only be saved with the active VoiceDesign model (OmniVoice or Qwen3-TTS 1.7B VoiceDesign). Please download and activate that model first.",
    // saved voice profiles (designs)
    "Bitte einen Namen für die gespeicherte Stimme angeben.": "Please enter a name for the saved voice.",
    "Der Name darf höchstens 40 Zeichen lang sein.": "The name may be at most 40 characters long.",
    "Die Stimmbeschreibung darf höchstens 600 Zeichen lang sein.":
      "The voice description may be at most 600 characters long.",
    "Eine gespeicherte Stimme mit diesem Namen existiert bereits.":
      "A saved voice with this name already exists.",
    "Diese gespeicherte Stimme existiert nicht (mehr).": "This saved voice no longer exists.",
    "Bitte zuerst eine Stimmbeschreibung eingeben, bevor du sie speicherst.":
      "Please enter a voice description first before saving.",
    "Die Referenzstimmen-Liste hat ein ungültiges Format.": "The reference voice list has an invalid format.",
    "Die Liste gespeicherter Stimmen hat ein ungültiges Format.": "The saved voice list has an invalid format.",
    // playback / task runtime messages
    "Das aktive Modell wird gerade heruntergeladen oder repariert. Bitte warten, bis der Vorgang beendet ist.":
      "The active model is currently being downloaded or repaired. Please wait until the operation has finished.",
    "Das geladene Modell konnte nicht vor der Reparatur entladen werden. Bitte erneut versuchen.":
      "The loaded model could not be unloaded before the repair. Please try again.",
    "Modell-Laden abgebrochen: Stopp angefordert.": "Model loading cancelled: stop requested.",
    "Dieser Browser unterstützt keine Audiowiedergabe (Web Audio API fehlt).":
      "This browser does not support audio playback (Web Audio API missing).",
    "utterance fehlt.": "utterance is missing.",
    "utterance_id fehlt.": "utterance_id is missing.",
    "Ungültiger after-Wert.": "Invalid after value.",
    "siehe Details": "see details",
    "Ungültiger Wert für repair (true oder false erwartet).":
      "Invalid value for repair (true or false expected).",
    "Ungültiger Wert für thermal_monitoring (true oder false erwartet).":
      "Invalid value for thermal_monitoring (true or false expected).",
    // Qwen3-TTS engine messages
    "Die vorherige Qwen-Synthese läuft nach dem Stopp noch. Bitte kurz warten und dann erneut vorlesen.":
      "The previous Qwen synthesis is still running after the stop. Please wait a moment and then read aloud again.",
    "Modellkatalog enthält keine Qwen-Modelldateien (Talker/Codec).":
      "The model catalog contains no Qwen model files (talker/codec).",
    "Qwen-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.":
      "Qwen model files are missing. Please download the model in the model manager.",
    "Qwen-Modell ist nicht geladen.": "The Qwen model is not loaded.",
    "Qwen-Synthese wurde vom Backend abgelehnt.": "Qwen synthesis was rejected by the backend.",
    "Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice. Für das 0.6B-Modell das Feld leer lassen.":
      "Voice style instructions are only supported by Qwen3-TTS 1.7B CustomVoice. Leave the field empty for the 0.6B model.",
    "Keine Referenzstimme verfügbar. Bitte im Bereich Stimmklonung eine Referenzdatei (WAV, FLAC oder OGG) hochladen.":
      "No reference voice available. Please upload a reference file (WAV, FLAC or OGG) in the Voice cloning section.",
    // OmniVoice engine messages
    "Die Referenz-Audiodatei der gewählten Stimme fehlt.":
      "The reference audio file of the selected voice is missing.",
    "OmniVoice-Modell ist nicht geladen.": "The OmniVoice model is not loaded.",
    "OmniVoice-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.":
      "OmniVoice model files are missing. Please download the model in the model manager.",
    "OmniVoice benötigt ein Transkript der Referenzaufnahme. Bitte die Referenzstimme mit dem gesprochenen Text neu hochladen.":
      "OmniVoice requires a transcript of the reference recording. Please upload the reference voice again with the spoken text.",
    "OmniVoice-Syntheseprozess wurde nicht beendet (kein Exit-Code verfügbar).":
      "The OmniVoice synthesis process did not exit (no exit code available).",
    "OmniVoice-Synthese wurde ohne gültige WAV-Ausgabe beendet (Exit-Code 0).":
      "OmniVoice synthesis ended without valid WAV output (exit code 0).",
    "OmniVoice-Synthese wurde ohne Audiodaten beendet (Exit-Code 0).":
      "OmniVoice synthesis ended without audio data (exit code 0).",
    "OmniVoice lieferte keine gültige WAV-Ausgabe.": "OmniVoice did not produce valid WAV output.",
    "OmniVoice-WAV-Kopf ist unerwartet groß.": "The OmniVoice WAV header is unexpectedly large.",
    "OmniVoice-Stimmvorgabe ungültig. Bitte eine der vorgefertigten Stimmen wählen.":
      "OmniVoice voice instruction is invalid. Please choose one of the preset voices.",
    // Piper engine messages
    "Modellkatalog enthält keine Piper-Modelldatei (.onnx).":
      "The model catalog contains no Piper model file (.onnx).",
    "Piper-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.":
      "Piper model files are missing. Please download the model in the model manager.",
    "Piper-Modell ist nicht geladen.": "The Piper model is not loaded.",
    // Audiobook export tool (FFmpeg from Model Library > Others)
    "FFmpeg ist nicht installiert. Bitte zuerst in der Modellbibliothek unter „Andere“ FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg.":
      "FFmpeg is not installed. Please download FFmpeg first in the Model Library under “Others”. WAV as ZIP archive also works without FFmpeg.",
    "FFprobe ist nicht installiert. Bitte zuerst in der Modellbibliothek unter „Andere“ FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg.":
      "FFprobe is not installed. Please download FFmpeg first in the Model Library under “Others”. WAV as ZIP archive also works without FFmpeg.",
    "Dieses Werkzeug kann nicht als aktives TTS-Modell geladen werden. Es wird nur für den M4B-Export benötigt.":
      "This tool cannot be loaded as the active TTS model. It is only needed for M4B export.",
  };
  const DE_EN_PATTERNS = [
    [/^Synthese wird vorbereitet\s*(?:…|\.\.\.|\.)?$/, "Preparing synthesis …"],
    [/^Wiedergabe wird gestoppt\s*(?:…|\.\.\.|\.)?$/, "Stopping playback …"],
    [/^Lade Modell „(.+?)“\s*(?:…|\.\.\.|\.)?\s*\(einmalig, bitte warten\)$/, "Loading model “$1” … (one-time, please wait)"],
    [/^Modell „(.+?)“ geladen in (.+) \(bleibt warm, bis das Modell wechselt\)\.$/,
      "Model “$1” loaded in $2 (stays warm until the model changes)."],
    [/^Modell „(.+?)“ geladen\.$/, "Model “$1” loaded."],
    [/^Modell „(.+?)“ installiert und per SHA-256 geprüft\.$/, "Model “$1” installed and verified (SHA-256)."],
    [/^Modell „(.+?)“ gelöscht\.$/, "Model “$1” deleted."],
    [/^Modell konnte nicht gelöscht werden: (.+)$/, "Model could not be deleted: $1"],
    [/^Download gestartet: (.+)$/, "Download started: $1"],
    [/^Reparatur gestartet: (.+)$/, "Repair started: $1"],
    [/^Download fehlgeschlagen: (.+)$/, (m, rest) => `Download failed: ${translateMessage(rest)}`],
    [/^Integritätsprüfung „(.+?)“: alle Dateien in Ordnung \(SHA-256 stimmt\)\.$/,
      "Integrity check “$1”: all files OK (SHA-256 matches)."],
    [/^Integritätsprüfung „(.+?)“ läuft\s*(?:…|\.\.\.|\.)?$/, "Integrity check for “$1” running …"],
    [/^Integritätsprüfung „(.+?)“ fehlgeschlagen: (.+)$/,
      (m, name, rest) => `Integrity check “${name}” failed: ${translateVerifyMessage(rest)}`],
    [/^Vorlesen mit (.+?) …$/, "Reading with $1 …"],
    [/^Referenzstimme „(.+?)“ gespeichert \((.+)\)\.$/, "Reference voice “$1” saved ($2)."],
    [/^Referenzstimme „(.+?)“ (gespeichert|aktualisiert|gelöscht|importiert)\.$/,
      (m, name, verb) => `Reference voice “${name}” ${DE_EN_VERBS[verb]}.`],
    [/^Stimme „(.+?)“ (gespeichert|aktualisiert)\.$/,
      (m, name, verb) => `Voice “${name}” ${DE_EN_VERBS[verb]}.`],
    [/^Die Audiodatei konnte nicht gelesen werden: (.*)$/, "The audio file could not be read: $1"],
    [/^Ungültiger Wert für (.+)\.$/, "Invalid value for $1."],
    [/^Die Referenzstimmen-Liste konnte nicht gelesen werden: (.*)$/,
      "The reference voice list could not be read: $1"],
    [/^Die Referenzstimmen-Liste ist beschädigt \(ungültiges JSON\): (.*)$/,
      "The reference voice list is corrupted (invalid JSON): $1"],
    [/^Die Liste gespeicherter Stimmen konnte nicht gelesen werden: (.*)$/,
      "The saved voice list could not be read: $1"],
    [/^Die Liste gespeicherter Stimmen ist beschädigt \(ungültiges JSON\): (.*)$/,
      "The saved voice list is corrupted (invalid JSON): $1"],
    [/^Nicht genügend Speicherplatz für „(.+?)“: benötigt werden noch (.+?) \(inkl\. Reserve\), frei sind (.+?) auf dem Laufwerk von (.+?)\.$/,
      "Not enough disk space for “$1”: still needed $2 (including reserve), free $3 on the drive of $4."],
    [/^Integritätsprüfung fehlgeschlagen für (.+?): Die heruntergeladene Datei ist beschädigt \(SHA-256 stimmt nicht\) und wurde entfernt\. Bitte erneut herunterladen\.$/,
      "Integrity check failed for $1: The downloaded file is corrupted (SHA-256 mismatch) and was removed. Please download again."],
    [/^Download von (.+?) fehlgeschlagen: (.+)$/, "Download of $1 failed: $2"],
    [/^Netzwerkfehler beim Herunterladen von (.+?): (.*?)\. Bitte Internetverbindung prüfen und den Download erneut starten \(er wird fortgesetzt\)\.$/,
      "Network error while downloading $1: $2. Please check the internet connection and restart the download (it will resume)."],
    [/^Download von (.+?) wurde unterbrochen: (.*?)\. Bitte erneut starten \(der Download wird fortgesetzt\)\.$/,
      "Download of $1 was interrupted: $2. Please restart (the download will resume)."],
    [/^Download von (.+?) unvollständig \((.+?) von (.+?)\)\. Bitte erneut starten; der Download wird fortgesetzt\.$/,
      "Download of $1 incomplete ($2 of $3). Please restart; the download will resume."],
    [/^Schreibfehler beim Herunterladen von (.+?): (.*?)\. Möglicherweise ist der Datenträger voll oder nicht beschreibbar\.$/,
      "Write error while downloading $1: $2. The disk may be full or not writable."],
    [/^Downloadfehler: Die Datei (.+?) ist größer als im Katalog angegeben\.$/,
      "Download error: The file $1 is larger than specified in the catalog."],
    [/^Unerwarteter Fehler beim Download: (.+)$/, "Unexpected error during download: $1"],
    // Hardware detection (core/hardware.py): the NVIDIA hint suffix is already English here.
    [/^Keine NVIDIA-GPU erkannt: nvidia-smi wurde nicht gefunden\./, "No NVIDIA GPU detected: nvidia-smi was not found."],
    [/^NVIDIA-Treiber antwortet nicht \(nvidia-smi Zeitüberschreitung\)\./, "NVIDIA driver is not responding (nvidia-smi timeout)."],
    [/^NVIDIA-Treiber konnte nicht abgefragt werden: (.+?)\. Qwen3-TTS requires /,
      (m, detail) => `NVIDIA driver could not be queried: ${detail}. Qwen3-TTS requires `],
    [/^NVIDIA-Treiber nicht nutzbar \(nvidia-smi meldet: (.+?)\)\. Bitte den NVIDIA-Treiber aktualisieren\./,
      (m, detail) => `NVIDIA driver is not usable (nvidia-smi reports: ${detail}). Please update the NVIDIA driver.`],
    [/^Keine NVIDIA-GPU gefunden \(nvidia-smi liefert keine Geräte\)\./, "No NVIDIA GPU found (nvidia-smi reports no devices)."],
    [/^nvidia-smi-Ausgabe nicht lesbar: (.+?)\. Qwen3-TTS requires /,
      (m, line) => `nvidia-smi output not readable: ${line}. Qwen3-TTS requires `],
    // Qwen3-TTS engine messages
    [/^Qwen3-TTS kann nicht geladen werden: (.+)$/, (m, rest) => `Qwen3-TTS could not be loaded: ${translateMessage(rest)}`],
    [/^RealtimeTTS QwenEngine konnte nicht importiert werden: (.+)$/,
      "RealtimeTTS QwenEngine could not be imported: $1"],
    [/^Das geladene Qwen-Modell kennt die Katalog-Stimmen nicht: (.+)$/,
      "The loaded Qwen model does not know the catalog voices: $1"],
    [/^Keine Qwen-Sprache für Stimme (.+) hinterlegt\.$/, "No Qwen language configured for voice $1."],
    [/^Unbekannte Qwen-Stimme: (.+)$/, "Unknown Qwen voice: $1"],
    [/^Stimme konnte nicht vorbereitet werden: (.+)$/, "Voice could not be prepared: $1"],
    [/^Stimmwechsel fehlgeschlagen: (.+)$/, "Voice switch failed: $1"],
    [/^Unbekannter Qwen-Modelltyp: (.+)$/, "Unknown Qwen model type: $1"],
    [/^Nicht genügend GPU-Speicher \(VRAM\) für dieses Qwen3-TTS-Modell\. Bitte andere GPU-Anwendungen schließen, die Q4_K_M-Variante bzw\. das 0\.6B-Modell wählen oder Piper \(CPU\) verwenden\. Details: (.+)$/,
      "Not enough GPU memory (VRAM) for this Qwen3-TTS model. Please close other GPU applications, choose the Q4_K_M variant or the 0.6B model, or use Piper (CPU). Details: $1"],
    [/^Qwen3-TTS konnte nicht auf der NVIDIA-GPU gestartet werden \((.+?); GPU: (.*?)\)\. Möglicherweise ist der NVIDIA-Treiber zu alt oder nicht CUDA-12-kompatibel\. Bitte den NVIDIA-Treiber aktualisieren oder Piper \(CPU\) verwenden\. Details: (.+)$/,
      (m, phase, gpu, details) => `Qwen3-TTS could not be started on the NVIDIA GPU (${QWEN_PHASE_EN[phase] || phase}; GPU: ${translateGpuSummary(gpu)}). The NVIDIA driver may be too old or not CUDA-12 compatible. Please update the NVIDIA driver or use Piper (CPU). Details: ${details}`],
    [/^Qwen3-TTS \((.+?)\) fehlgeschlagen: (.+)$/,
      (m, phase, details) => `Qwen3-TTS (${QWEN_PHASE_EN[phase] || phase}) failed: ${details}`],
    // OmniVoice engine messages
    [/^Referenz-Audiodatei konnte nicht gelesen werden: (.+)$/, "Reference audio file could not be read: $1"],
    [/^OmniVoice-Synthese hat das Zeitlimit von (.+) Sekunden überschritten\.$/,
      "OmniVoice synthesis exceeded the time limit of $1 seconds."],
    [/^OmniVoice-Synthese fehlgeschlagen \(Exit-Code (.+?)\): (.+)$/,
      (m, code, details) => `OmniVoice synthesis failed (exit code ${code}): ${details === "keine Details" ? "no details" : details}`],
    [/^OmniVoice-Referenzstimme konnte nicht verwendet werden: (.+)$/,
      "OmniVoice reference voice could not be used: $1"],
    [/^OmniVoice ist auf der GPU-Laufzeit \(Vulkan\) abgestürzt und auch der CPU-Ausweichweg schlug fehl\. Details: (.+)$/,
      "OmniVoice crashed on the GPU runtime (Vulkan) and the CPU fallback also failed. Details: $1"],
    [/^OmniVoice-Serverfehler während der Ausgabe: (.+)$/, "OmniVoice server error during output: $1"],
    [/^OmniVoice-Konfiguration unvollständig: '(.+)' fehlt\.$/, "OmniVoice configuration incomplete: '$1' is missing."],
    [/^OmniVoice-Laufzeit fehlt: (.+)\. Bitte die Portable-Dateien prüfen\.$/,
      "OmniVoice runtime is missing: $1. Please check the portable files."],
    [/^Keine OmniVoice-Sprache für Stimme (.+) hinterlegt\.$/, "No OmniVoice language configured for voice $1."],
    // Piper engine messages
    [/^Piper-Bibliothek \(piper-tts\) konnte nicht importiert werden: (.+)$/,
      "Piper library (piper-tts) could not be imported: $1"],
    [/^Piper-Modell konnte nicht geladen werden: (.+)$/, "Piper model could not be loaded: $1"],
    [/^Piper-Synthese konnte nicht gestartet werden: (.+)$/, "Piper synthesis could not be started: $1"],
    [/^Piper-Synthese fehlgeschlagen: (.+)$/, "Piper synthesis failed: $1"],
    // Host thermal guard messages
    [/^Pausiert – Temperatur: Abkühlung nicht messbar \((.+)\)$/, "Paused – temperature: cooling cannot be measured ($1)"],
    [/^Pausiert – Temperatur: Abkühlung läuft \((.+)\)$/, "Paused – temperature: cooling in progress ($1)"],
    [/^Pausiert – Temperatur: Abkühlung (\d+)\/(.+) s bei höchstens (.+) °C \(Grenze (.+) °C\)$/,
      "Paused – temperature: cooling $1/$2 s at max. $3 °C (limit $4 °C)"],
    [/^Pausiert – Temperatur: (.+)$/, "Paused – temperature: $1"],
    [/^Sensorfehler: Keine Temperaturwerte verfügbar – Start blockiert\.$/,
      "Sensor error: no temperature readings available – start blocked."],
    [/^Sensorfehler: (.+?) nicht verfügbar – Start blockiert\.$/, "Sensor error: $1 not available – start blocked."],
    [/^Sensorfehler: (.+)$/, "Sensor error: $1"],
    [/^Ungültige Temperaturgrenze: Bitte eine Zahl zwischen (\d+) und (\d+) °C eingeben\.$/,
      "Invalid temperature limit: please enter a number between $1 and $2 °C."],
    [/^Die Temperaturgrenze muss zwischen (\d+) und (\d+) °C liegen\.$/,
      "The temperature limit must be between $1 and $2 °C."],
    [/^Temperaturüberwachung deaktiviert$/, "Temperature monitoring disabled"],
    [/^Anfrage fehlgeschlagen \(HTTP (\d+)\)\.$/, "Request failed (HTTP $1)."],
    [/^Unerwarteter Fehler: (.*)$/, "Unexpected error: $1"],
    [/^Aussprache-Eintrag „(.+?)“ gespeichert\.$/, "Pronunciation entry “$1” saved."],
    [/^Aussprache-Eintrag gelöscht\.$/, "Pronunciation entry deleted."],
    [/^(\d+) Aussprache-Einträge importiert\.$/, "$1 pronunciation entries imported."],
    [/^Bitte ein Wort oder eine Phrase für den Aussprache-Eintrag angeben\.$/,
      "Please enter a word or phrase for the pronunciation entry."],
    [/^Der Aussprache-Eintrag darf höchstens (\d+) Zeichen lang sein\.$/,
      "The pronunciation entry may be at most $1 characters long."],
    [/^Bitte angeben, wie der Eintrag ausgesprochen oder gelesen werden soll\.$/,
      "Please enter how the entry should be pronounced or read."],
    [/^Die Aussprache darf höchstens (\d+) Zeichen lang sein\.$/,
      "The pronunciation may be at most $1 characters long."],
    [/^Dieser Aussprache-Eintrag existiert bereits\.$/, "This pronunciation entry already exists."],
    [/^Dieser Aussprache-Eintrag existiert nicht \(mehr\)\.$/, "This pronunciation entry no longer exists."],
    [/^Ungültige Wörterbuch-Datei \(JSON-Objekt erwartet\)\.$/,
      "Invalid dictionary file (JSON object expected)."],
    [/^Ungültige Wörterbuch-Datei \(Format „realtts-pronunciation“ erwartet\)\.$/,
      "Invalid dictionary file (format “realtts-pronunciation” expected)."],
    [/^Nicht unterstützte Version der Wörterbuch-Datei\.$/, "Unsupported dictionary file version."],
    [/^Die Wörterbuch-Datei enthält keine Eintragsliste\.$/, "The dictionary file contains no entry list."],
    [/^Ungültiger Eintrag in der Wörterbuch-Datei\.$/, "Invalid entry in the dictionary file."],
    [/^Doppelter Eintrag in der Wörterbuch-Datei: (.+)$/, "Duplicate entry in the dictionary file: $1"],
    [/^Das Aussprache-Wörterbuch konnte nicht gelesen werden: (.+)$/,
      "The pronunciation dictionary could not be read: $1"],
    [/^Das Aussprache-Wörterbuch ist beschädigt \(ungültiges JSON\): (.+)$/,
      "The pronunciation dictionary is corrupted (invalid JSON): $1"],
    [/^Das Aussprache-Wörterbuch hat ein ungültiges Format\.$/,
      "The pronunciation dictionary has an invalid format."],
    // chapter preparation, replay and generation options validation
    [/^Ungültige Kapitel-Sitzung \(X-Chapter-Session muss aus genau 32 Hexzeichen bestehen\)\.$/,
      "Invalid chapter session (X-Chapter-Session must be exactly 32 hex characters)."],
    [/^Kapitel ist noch nicht fertig vorbereitet\.$/, "The chapter is not fully prepared yet."],
    [/^Kapitel ist nicht fertig und kann nicht wiedergegeben werden\.$/,
      "The chapter is not complete and cannot be replayed."],
    [/^Kapitel enthält keine fertigen Segmente\.$/, "The chapter contains no completed segments."],
    [/^Kapitel nicht gefunden\.$/, "Chapter not found."],
    [/^Kapitelverzeichnis fehlt\.$/, "The chapter directory is missing."],
    [/^Kapitelvorgang fehlgeschlagen\.$/, "Chapter operation failed."],
    [/^Unbekanntes Kapitel\.$/, "Unknown chapter."],
    [/^Kein Zugriff auf die Wiedergabe dieses Kapitels\.$/, "No access to playback of this chapter."],
    [/^Kapitel wurde bereits begonnen oder ist beendet\.$/, "The chapter was already started or finished."],
    [/^Nur laufende Kapitel können fehlschlagen\.$/, "Only running chapters can fail."],
    [/^Nur wartende oder laufende Kapitel können abgebrochen werden\.$/,
      "Only queued or running chapters can be cancelled."],
    [/^Kapitelabbbruch wird nicht unterstützt\.$/, "Cancelling chapters is not supported."],
    [/^Kapitel ist nicht im Rendering-Zustand\.$/, "The chapter is not in the rendering state."],
    [/^Segment-Checksumme stimmt nicht\.$/, "Segment checksum mismatch."],
    [/^Chunk-Checksumme stimmt nicht\.$/, "Chunk checksum mismatch."],
    [/^Segment enthält keine Audiodaten\.$/, "Segment contains no audio data."],
    [/^Segmentgrenzen passen nicht zur Segmentierung\.$/, "Segment boundaries do not match the segmentation."],
    [/^Audiochunk ist nicht an s16le-Rahmen ausgerichtet \(ungerade Bytezahl\)\.$/,
      "Audio chunk is not aligned to s16le frames (odd byte count)."],
    [/^Ungültige Pauseneinstellungen \(Objekt erwartet\)\.$/, "Invalid pause settings (object expected)."],
    [/^Unbekannte Pauseneinstellung: '(.+?)'\.$/, "Unknown pause setting: '$1'."],
    [/^Pause „(.+?)“ muss eine ganze Zahl in Millisekunden sein\.$/,
      "Pause “$1” must be an integer in milliseconds."],
    [/^Pause „(.+?)“ muss zwischen 0 und (\d+) ms liegen\.$/,
      "Pause “$1” must be between 0 and $2 ms."],
    [/^Ungültige Generierungseinstellungen\.$/, "Invalid generation settings."],
    [/^generation muss ein Objekt(?: \(dict\))? sein$/, "generation must be an object"],
    [/^Unbekannte Generierungseinstellung: '(.+?)'$/, "Unknown generation setting: '$1'"],
    [/^seed muss eine ganze Zahl sein$/, "seed must be an integer"],
    [/^seed muss zwischen (-?\d+) und (-?\d+) liegen$/, "seed must be between $1 and $2"],
    [/^Ungültiger Ursprung \(origin muss eine nichtnegative ganze Zahl sein\)\.$/,
      "Invalid origin (origin must be a non-negative integer)."],
    [/^Ungültiger Segmentindex\.$/, "Invalid segment index."],
    [/^Ungültiger (lead|pending|gaps|last_seq|report_seq|suspended)-Wert\.$/, "Invalid $1 value."],
    [/^Ungültiger (last_seq|report_seq)\.$/, "Invalid $1."],
    [/^chapter_id fehlt\.$/, "chapter_id is missing."],
    [/^owner muss ein nicht leeres Token sein\.$/, "owner must be a non-empty token."],
    [/^chapter_id muss eine Zeichenkette sein\.$/, "chapter_id must be a string."],
  ];
  // Verify detail strings look like "<file>: Datei fehlt" / "<file>: OK" joined by "; ".
  function translateVerifyMessage(message, lang) {
    const text = message === null || message === undefined ? "" : String(message);
    if (!text || lang === "de") return text;
    return text.split("; ").map((part) => {
      const match = /^([^:]+): (.*)$/.exec(part);
      if (!match) return translateOneVerifyDetail(part);
      return `${match[1]}: ${translateOneVerifyDetail(match[2])}`;
    }).join("; ");
  }
  function translateOneVerifyDetail(detail) {
    if (detail === "OK") return "OK";
    if (detail === "Datei fehlt") return "file missing";
    if (detail === "SHA-256 stimmt nicht (Datei beschädigt)") return "SHA-256 mismatch (file corrupted)";
    const size = /^falsche Größe \((.*) statt (.*)\)$/.exec(detail);
    if (size) return `wrong size (${size[1]} instead of ${size[2]})`;
    return detail;
  }
  function translateMessage(message, lang) {
    const raw = message === null || message === undefined ? "" : String(message);
    if (!raw || lang === "de") return raw;
    if (Object.prototype.hasOwnProperty.call(DE_EN_EXACT, raw)) return DE_EN_EXACT[raw];
    const text = raw.includes(NVIDIA_HINT_DE) ? raw.split(NVIDIA_HINT_DE).join(NVIDIA_HINT_EN) : raw;
    for (const [pattern, replacement] of DE_EN_PATTERNS) {
      if (pattern.test(text)) return text.replace(pattern, replacement);
    }
    return text;
  }

  // Error banner policy: a locally shown error stays visible across state refreshes until
  // dismissed or cleared by a successful action; server errors show unless dismissed.
  function errorBannerView(localError, serverError, dismissedError) {
    const local = String(localError || "");
    if (local) return { visible: true, message: local, source: "local" };
    const server = String(serverError || "");
    if (server && server !== String(dismissedError || "")) {
      return { visible: true, message: server, source: "server" };
    }
    return { visible: false, message: "", source: "" };
  }

  // ---------- polling cadence ----------
  // Poll slowly while idle; stay fast while a model is loading, playing, or a task runs.
  function pollDelay(snap) {
    if (!snap) return 350;
    const active = snap.state !== "idle" || !!snap.task || !!snap.task_active;
    return active ? 350 : 1500;
  }

  // ---------- audio scheduler decisions (pure, DOM/AudioContext-free) ----------
  function countOf(value) {
    if (typeof value === "number") return value;
    if (value && typeof value.size === "number") return value.size;
    if (Array.isArray(value)) return value.length;
    return 0;
  }
  // Before pulling the next chunk: "wait" (paused or enough audio scheduled), "stop", or "fetch".
  function audioPumpAction(state) {
    const st = state || {};
    if (st.paused) return "wait";
    if (!st.hasContext) return "stop";
    const lead = st.nextTime > 0 ? st.nextTime - (Number(st.currentTime) || 0) : 0;
    if (lead > (st.leadLimit || 2.0)) return "wait";
    return "fetch";
  }
  // After one /api/audio/next response. Actions: ignore | stop | error | continue | done | chunk.
  function audioResponseAction(res, state) {
    const st = state || {};
    if (st.aborted || st.superseded) return { action: "ignore" };
    if (!res) return { action: "continue" };
    if (res.stale) return { action: "stop" };
    if (res.pending) return { action: "continue" };
    if (res.done) {
      if (res.error) return { action: "error", error: res.error };
      if (res.cancelled) return { action: "stop" };
      const pending = countOf(st.pendingBuffers);
      const sources = countOf(st.sources);
      return {
        action: "done",
        flushPrebuffer: pending > 0,
        finishNow: pending === 0 && sources === 0,
      };
    }
    return { action: "chunk" };
  }
  // For a decoded chunk: ignore when stale/aborted, else queue in the prebuffer or schedule now.
  function audioBufferDecision(state, chunkDuration) {
    const st = state || {};
    if (st.aborted || st.superseded) return { ignore: true, queue: false, flush: false };
    if (st.preBufferTarget > 0 && !st.started) {
      const buffered = (Number(st.bufferedSeconds) || 0) + (Number(chunkDuration) || 0);
      return { ignore: false, queue: true, flush: buffered >= st.preBufferTarget };
    }
    return { ignore: false, queue: false, flush: false };
  }
  // Local player follows the shared paused state (also when another client paused/resumed).
  function playbackPauseDecision(serverPaused, ctxState) {
    const paused = !!serverPaused;
    return {
      paused,
      suspend: paused && ctxState === "running",
      resume: !paused && ctxState === "suspended",
    };
  }
  // What a server snapshot means for the local player: "stop", "sync-pause" or "none".
  function snapshotPlayerAction(snap, hasPlayer) {
    if (!snap || !hasPlayer) return "none";
    if (snap.state === "idle" || snap.state === "shutdown") return "stop";
    if (snap.state === "playing") return "sync-pause";
    return "none";
  }
  // Finish POST guard: skip duplicate, concurrent, aborted, or superseded finishes.
  function shouldSendFinish(state, isCurrent) {
    if (!state || !isCurrent) return false;
    return !(state.finishedSent || state.finishing || state.aborted);
  }

  // ---------- model list / voice control signatures ----------
  // Model buttons only need a rebuild when the visible entries themselves change. Download
  // progress (have/part_files/task) is synced into existing badges in place.
  function modelListSignature(models) {
    const list = Array.isArray(models) ? models : [];
    return JSON.stringify(list.map((m) => [m && m.id, m && m.size, m && m.engine]));
  }

  // Only the selected language's voices matter for the language/voice controls; the server
  // sends voices filtered by selection, so this stays small. Clone/design identities cover
  // uploads, deletes and renames.
  function voicesSignature(info, language) {
    if (!info || !info.id) return "";
    const lang = String(language || "");
    const voices = (Array.isArray(info.voices) ? info.voices : [])
      .filter((v) => v && v.language === lang)
      .map((v) => [v.id, v.label, v.speed]);
    const clones = (Array.isArray(info.clones) ? info.clones : []).map((c) => [c && c.id, c && c.name]);
    const designs = (Array.isArray(info.designs) ? info.designs : []).map((d) => [d && d.id, d && d.name]);
    return JSON.stringify([info.id, lang, clones, designs, voices.length, voices]);
  }

  // ---------- model category / library filter ----------
  function modelIsOther(model) {
    return !!model && typeof model === "object" && model.category === "other";
  }
  function modelMatches(model, filter, query, snap) {
    const entry = model && typeof model === "object" ? model : {};
    const caps = entry.capabilities || {};
    const other = modelIsOther(entry);
    if (filter === "installed" && !entry.installed) return false;
    if (filter === "other" && !other) return false;
    if ((filter === "cpu" || filter === "gpu") && other) return false;
    if (filter === "gpu" && !(caps.gpu || entry.engine === "qwen" || entry.engine === "omnivoice")) return false;
    if (filter === "cpu" && !(!caps.gpu || entry.engine === "piper")) return false;
    const term = query === null || query === undefined ? "" : String(query).trim().toLowerCase();
    if (term) {
      const snapObj = snap && typeof snap === "object" ? snap : {};
      const globalDe = snapObj.language_labels || {};
      const globalEn = snapObj.language_labels_en || {};
      const langNames = (entry.languages || []).flatMap((code) => [globalDe[code], globalEn[code]]).filter(Boolean);
      const haystack = [
        entry.name, entry.name_en, entry.description, entry.description_en,
        entry.id, entry.engine, entry.category, ...(entry.language_labels || []),
        ...(entry.language_labels_en || []), ...(entry.languages || []), ...langNames,
      ].join(" ").toLowerCase();
      if (!haystack.includes(term)) return false;
    }
    return true;
  }

  // ---------- model detail panel signature ----------
  // Changes only when the detail DOM content (or its language/labels) must be rebuilt.
  function modelDetailSignature(model, snap, lang) {
    if (!model) return null;
    const task = snap && snap.task ? snap.task : null;
    const vr = snap && snap.verify_result && snap.verify_result.model_id === model.id
      ? snap.verify_result : null;
    return JSON.stringify([
      model.id, lang || "", !!model.installed, Number(model.have) || 0,
      task ? [task.kind || "", task.model_id || ""] : null,
      vr ? [vr.model_id || "", !!vr.ok, (vr.messages || []).join("; ")] : null,
    ]);
  }

  // ---------- edited clone/design default speed ----------
  // Returns the new speed when the edited clone/design is the currently selected voice; else null.
  // edit: { kind: "clone"|"design", id, instruction?, speed }
  // selection: { engine?, mode?, voiceId?, instruct? }
  function editedVoiceSpeedTarget(edit, selection) {
    const e = edit || {};
    const speed = Number(e.speed);
    if (!Number.isFinite(speed) || speed <= 0) return null;
    const sel = selection || {};
    const voiceId = String(sel.voiceId || "");
    if (e.kind === "clone") {
      return voiceId.startsWith(`clone:${e.id}:`) ? speed : null;
    }
    if (e.kind === "design") {
      if (String(sel.engine || "") === "omnivoice") {
        return voiceId.startsWith(`design:${e.id}:`) ? speed : null;
      }
      if (sel.mode === "voice_design") {
        const current = String(sel.instruct || "").trim();
        const target = String(e.instruction || "").trim();
        return target && current === target ? speed : null;
      }
    }
    return null;
  }

  // ---------- browser-side chapters, cursor ranges, paces and adaptive plans ----------
  const PAUSE_KEYS = ["sentence", "line", "paragraph"];
  const MAX_PAUSE_MS = 10000;
  // Python str.strip() whitespace set (str.isspace), so browser ranges align with AppService.speak.
  const PY_WS = /^[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]$/;
  function isPyWhitespace(ch) { return !!ch && PY_WS.test(ch); }

  // CRLF / bare CR imports are kept in the textarea's LF-normalized representation.
  function normalizeNewlines(text) { return String(text ?? "").replace(/\r\n?/g, "\n"); }

  function selectionLeftEdge(selectionStart, selectionEnd) {
    const a = Number(selectionStart);
    const b = Number(selectionEnd);
    const start = Number.isFinite(a) ? Math.max(0, Math.trunc(a)) : 0;
    const end = Number.isFinite(b) ? Math.max(0, Math.trunc(b)) : start;
    return Math.min(start, end);
  }

  // Counts Unicode code points in the UTF-16 prefix text.slice(0, index).
  function utf16ToCp(text, index) {
    const source = String(text ?? "");
    const limit = Math.max(0, Math.min(source.length, Math.trunc(Number(index) || 0)));
    let count = 0;
    for (let i = 0; i < limit; i += 1) {
      const code = source.charCodeAt(i);
      if (code >= 0xD800 && code <= 0xDBFF && i + 1 < source.length) {
        const next = source.charCodeAt(i + 1);
        if (next >= 0xDC00 && next <= 0xDFFF) i += 1;
      }
      count += 1;
    }
    return count;
  }

  // Pure cursor range helper: returns the trimmed suffix and its UTF-16 base in the original text.
  // Returns null when the cursor is at the end or only whitespace follows.
  function selectionSuffix(full, startIndex = 0) {
    const source = String(full ?? "");
    const requested = Number(startIndex);
    let start = Number.isFinite(requested) ? Math.max(0, Math.min(source.length, Math.trunc(requested))) : 0;
    if (start > 0 && start < source.length) {
      const previous = source.charCodeAt(start - 1);
      const here = source.charCodeAt(start);
      if (previous >= 0xD800 && previous <= 0xDBFF && here >= 0xDC00 && here <= 0xDFFF) start -= 1;
    }
    let end = source.length;
    while (end > start && isPyWhitespace(source[end - 1])) end -= 1;
    let base = start;
    while (base < end && isPyWhitespace(source[base])) base += 1;
    if (base >= end) return null;
    return { text: source.slice(base, end), base, start: base, end };
  }

  // 32 lowercase hex characters, kept only in the browser tab's memory.
  function makeChapterSession(cryptoObj) {
    const bytes = new Uint8Array(16);
    const source = cryptoObj || (typeof globalThis !== "undefined" ? globalThis.crypto : null);
    let filled = false;
    if (source && typeof source.getRandomValues === "function") {
      try { source.getRandomValues(bytes); filled = true; } catch (err) { filled = false; }
    }
    if (!filled) {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    let out = "";
    for (let i = 0; i < bytes.length; i += 1) out += bytes[i].toString(16).padStart(2, "0");
    return out;
  }

  function makeRequestId(cryptoObj) {
    return makeChapterSession(cryptoObj);
  }

  // Download name for a prepared file: server filename first, then safe title/id fallback.
  function preparedFileName(file) {
    const entry = file && typeof file === "object" ? file : {};
    const raw = String(entry.filename || entry.title || entry.id || "audio").trim();
    const cleaned = raw.replace(/[\\/:*?"<>|\x00-\x1f]+/g, "_").replace(/\s+/g, " ").slice(0, 80).trim() || "audio";
    return /\.(wav|m4b|zip)$/i.test(cleaned) ? cleaned : `${cleaned}.wav`;
  }

  // ---------- audiobook, thermal and files helpers (pure, Node-testable) ----------
  function isEpubFile(file) {
    if (!file || typeof file !== "object") return false;
    return /\.epub$/i.test(String(file.name || "").trim());
  }

  // Prepared files are distinguished by their existing filename / extension.
  function fileKind(file) {
    const entry = file && typeof file === "object" ? file : {};
    const name = String(entry.filename || entry.title || "").trim().toLowerCase();
    if (name.endsWith(".zip")) return "zip";
    if (name.endsWith(".m4b")) return "m4b";
    return "wav";
  }

  function fileCapabilities(file, canPlayM4b) {
    const kind = fileKind(file);
    if (kind === "zip") return { kind, playable: false, download: true, note: "zip" };
    if (kind === "m4b") {
      return canPlayM4b
        ? { kind, playable: true, download: true, note: "" }
        : { kind, playable: false, download: true, note: "m4b_unsupported" };
    }
    return { kind, playable: true, download: true, note: "" };
  }

  function temperatureValue(value) {
    if (typeof value === "number") return Number.isFinite(value) ? value : null;
    if (typeof value === "string" && value.trim() !== "") {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
  }

  // Missing readings stay "–" and are never shown as 0 °C.
  function formatTemperature(value, lang) {
    const parsed = temperatureValue(value);
    if (parsed === null) return "–";
    const rounded = Math.round(parsed * 10) / 10;
    const text = Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
    return `${lang === "de" ? text.replace(".", ",") : text} °C`;
  }

  function thermalReadings(thermal) {
    if (!thermal || typeof thermal !== "object" || Array.isArray(thermal)) return null;
    const gpusRaw = thermal.gpus && typeof thermal.gpus === "object" && !Array.isArray(thermal.gpus)
      ? thermal.gpus : {};
    const gpus = Object.keys(gpusRaw).map((id) => ({ id, temp: temperatureValue(gpusRaw[id]) }));
    return {
      cpu: temperatureValue(thermal.cpu),
      gpus,
      limit: temperatureValue(thermal.limit),
      state: String(thermal.state ?? ""),
      reason: String(thermal.reason ?? ""),
    };
  }

  // Classifies the host thermal state; missing/unknown states are never treated as safe.
  function thermalBlocking(thermal) {
    const readings = thermalReadings(thermal);
    if (!readings) return { present: false, blocked: false, kind: "ok", reason: "", state: "", readings: null };
    const state = readings.state.trim().toLowerCase();
    let kind = "ok";
    if (state === "disabled") kind = "disabled";
    else if (/sensor|error|fail|missing|unavailable|stale|lost/.test(state)) kind = "sensor_error";
    else if (/cool|hyster|wait/.test(state)) kind = "cooldown";
    else if (/paus|block|limit|hot|overheat|thermal|throttl|suspend/.test(state)) kind = "paused";
    else if (!state || ["ok", "normal", "ready", "active", "monitoring", "idle", "running", "healthy", "good"].includes(state)) kind = "ok";
    else kind = "paused";
    return { present: true, blocked: kind !== "ok" && kind !== "disabled", kind, reason: readings.reason, state: readings.state, readings };
  }

  // Matches the host thermal service range (30–110 °C, default 87 °C, resume at limit − 20 °C).
  const TEMPERATURE_LIMIT_DEFAULT = 87;
  const TEMPERATURE_LIMIT_MIN = 30;
  const TEMPERATURE_LIMIT_MAX = 110;
  const TEMPERATURE_RESUME_DROP = 20;

  function validateTemperatureLimit(raw) {
    let value;
    if (typeof raw === "number") {
      value = raw;
    } else if (typeof raw === "string") {
      const text = raw.trim();
      if (!/^-?(?:\d+\.?\d*|\.\d+)$/.test(text)) return { ok: false, error: "invalid" };
      value = Number(text);
    } else {
      return { ok: false, error: "invalid" };
    }
    if (!Number.isFinite(value)) return { ok: false, error: "invalid" };
    if (value < TEMPERATURE_LIMIT_MIN || value > TEMPERATURE_LIMIT_MAX) return { ok: false, error: "range" };
    return { ok: true, value };
  }

  function numericIndex(value) {
    if (typeof value === "number" && Number.isFinite(value) && Number.isInteger(value)) return value;
    if (typeof value === "string" && /^-?\d+$/.test(value.trim())) return Number(value);
    return null;
  }

  // Snapshot job -> reading status. chapter is the 0-based chapter index (display 1-based);
  // segment is the count of completed segments in that chapter (0..segments). Progress uses
  // completed units only, never an ETA.
  function audiobookProgress(job) {
    const entry = job && typeof job === "object" ? job : {};
    const chapters = Array.isArray(entry.chapters) ? entry.chapters : [];
    const totalChapters = chapters.length;
    const state = String(entry.state || "imported");
    let chapterIndex = numericIndex(entry.chapter);
    if (chapterIndex !== null && chapterIndex < 0) chapterIndex = null;
    const chapterTitle = chapterIndex !== null && chapterIndex < totalChapters
      ? String(chapters[chapterIndex] ?? "") : "";
    const chapterNumber = chapterIndex !== null && totalChapters > 0
      ? Math.min(totalChapters, chapterIndex + 1) : null;
    const segmentsValue = numericIndex(entry.segments);
    const totalSegments = segmentsValue !== null && segmentsValue > 0 ? segmentsValue : null;
    let segmentDone = numericIndex(entry.segment);
    if (segmentDone !== null && segmentDone < 0) segmentDone = null;
    const segmentNumber = segmentDone !== null && totalSegments !== null
      ? Math.min(totalSegments, segmentDone) : null;
    let percent = null;
    if (state === "done") {
      percent = 100;
    } else if (state === "exporting") {
      percent = null;
    } else if (totalChapters > 0 && chapterIndex !== null) {
      const completedSegments = segmentDone !== null && totalSegments !== null
        ? Math.min(segmentDone, totalSegments) : 0;
      const fraction = totalSegments ? completedSegments / totalSegments : 0;
      const completedChapters = Math.min(chapterIndex, totalChapters);
      percent = Math.max(0, Math.min(100, ((completedChapters + fraction) / totalChapters) * 100));
    }
    return {
      state, totalChapters, chapterIndex, chapterNumber, chapterTitle,
      totalSegments, segmentIndex: segmentDone, segmentNumber, percent,
    };
  }

  function audiobookActions(job) {
    const state = String((job && job.state) || "imported");
    const active = ["queued", "generating", "paused", "exporting"].includes(state);
    const unfinished = active || ["imported", "stopping", "stopped", "error"].includes(state);
    return {
      editable: state === "imported",
      start: state === "imported",
      pause: ["queued", "generating", "exporting"].includes(state),
      stop: active,
      resume: state === "paused" || state === "stopped",
      cancel: unfinished,
      retry: state === "error",
    };
  }

  // empty_chapters holds 0-based chapter indices that contain no readable text.
  function emptyChapterIndices(job) {
    const chapters = job && Array.isArray(job.chapters) ? job.chapters : [];
    const raw = job && Array.isArray(job.empty_chapters) ? job.empty_chapters : [];
    const out = [];
    for (const item of raw) {
      const index = numericIndex(item);
      if (index !== null && index >= 0 && index < chapters.length && !out.includes(index)) out.push(index);
    }
    out.sort((a, b) => a - b);
    return out;
  }

  function audiobookChapterItems(job) {
    const chapters = job && Array.isArray(job.chapters) ? job.chapters : [];
    const empty = new Set(emptyChapterIndices(job));
    return chapters.map((title, index) => ({
      index,
      title: String(title ?? ""),
      empty: empty.has(index),
    }));
  }

  // Keeps only valid, non-empty chapter indices in ascending order.
  function normalizeAudiobookSelection(job, selected) {
    const items = audiobookChapterItems(job);
    const allowed = new Set(items.filter((item) => !item.empty).map((item) => item.index));
    const raw = Array.isArray(selected) ? selected : [];
    const out = [];
    for (const item of raw) {
      const index = numericIndex(item);
      if (index !== null && allowed.has(index) && !out.includes(index)) out.push(index);
    }
    out.sort((a, b) => a - b);
    return out;
  }

  function defaultAudiobookSelection(job) {
    return audiobookChapterItems(job).filter((item) => !item.empty).map((item) => item.index);
  }

  // Builds POST /api/audiobook/start from the selected 0-based chapter indices and Read parameters.
  function buildAudiobookStartPayload(id, chapters, format, params) {
    const jobId = id === null || id === undefined ? "" : String(id).trim();
    if (!jobId) return { ok: false, error: "id" };
    if (format !== "zip" && format !== "m4b") return { ok: false, error: "format" };
    const raw = Array.isArray(chapters) ? chapters : [];
    const selected = [];
    for (const item of raw) {
      if (typeof item !== "number" || !Number.isInteger(item) || item < 0) return { ok: false, error: "chapters" };
      if (!selected.includes(item)) selected.push(item);
    }
    selected.sort((a, b) => a - b);
    if (!selected.length) return { ok: false, error: "chapters" };
    const source = params && typeof params === "object" ? params : {};
    const payload = { id: jobId, chapters: selected, format };
    if (source.voice_id !== undefined) {
      payload.voice_id = source.voice_id === null || source.voice_id === "" ? null : String(source.voice_id);
    }
    if (source.instruct !== undefined) payload.instruct = String(source.instruct ?? "");
    if (source.speed !== undefined) {
      const speed = Number(source.speed);
      if (!Number.isFinite(speed)) return { ok: false, error: "params" };
      payload.speed = speed;
    }
    if (source.volume !== undefined) {
      const volume = Number(source.volume);
      if (!Number.isFinite(volume)) return { ok: false, error: "params" };
      payload.volume = volume;
    }
    if (source.pauses_ms !== undefined) payload.pauses_ms = source.pauses_ms;
    if (source.generation !== undefined) payload.generation = source.generation;
    return { ok: true, payload };
  }

  // Installed models and leftover partial downloads can be cleaned; active/busy checks stay in the UI.
  function modelCleanupState(model) {
    const entry = model && typeof model === "object" ? model : {};
    const installed = !!entry.installed;
    const have = Math.max(0, Number(entry.have) || 0);
    const partFiles = Math.max(0, Math.trunc(Number(entry.part_files) || 0));
    const partial = !installed && (have > 0 || partFiles > 0);
    return { visible: installed || partial, partial, installed, have, partFiles };
  }

  function parsePauseMillis(raw) {
    if (typeof raw === "number") {
      if (!Number.isFinite(raw) || !Number.isInteger(raw)) return null;
      return raw >= 0 && raw <= MAX_PAUSE_MS ? raw : null;
    }
    if (typeof raw === "string") {
      const text = raw.trim();
      if (!/^\d+$/.test(text)) return null;
      const value = Number(text);
      return Number.isSafeInteger(value) && value >= 0 && value <= MAX_PAUSE_MS ? value : null;
    }
    return null;
  }

  // Missing fields mean zero; unknown keys, booleans, fractions, NaN/Infinity and out-of-range reject.
  function parsePauses(input) {
    if (input === null || input === undefined) return { sentence: 0, line: 0, paragraph: 0 };
    if (typeof input !== "object" || Array.isArray(input)) return null;
    for (const key of Object.keys(input)) {
      if (!PAUSE_KEYS.includes(key)) return null;
    }
    const out = {};
    for (const key of PAUSE_KEYS) {
      if (!Object.prototype.hasOwnProperty.call(input, key) || input[key] === undefined) {
        out[key] = 0;
        continue;
      }
      if (typeof input[key] !== "number") return null;
      const value = parsePauseMillis(input[key]);
      if (value === null) return null;
      out[key] = value;
    }
    return out;
  }

  function serializePauseSettings(pauses) {
    const parsed = parsePauses(pauses);
    if (!parsed) return null;
    return JSON.stringify({ version: 1, sentence: parsed.sentence, line: parsed.line, paragraph: parsed.paragraph });
  }

  function parseStoredPauseSettings(raw) {
    const zero = { sentence: 0, line: 0, paragraph: 0 };
    if (raw === null || raw === undefined || raw === "") return zero;
    let parsed = raw;
    if (typeof raw === "string") {
      try { parsed = JSON.parse(raw); } catch (err) { return zero; }
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) || parsed.version !== 1) return zero;
    const { version, ...rest } = parsed;
    return parsePauses(rest) || zero;
  }

  function generationCapabilitiesFor(snap, modelId) {
    const caps = snap && snap.generation_capabilities;
    if (!caps || typeof caps !== "object") return {};
    const value = caps[modelId];
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  }

  // Only controls with a verified capability entry are shown.
  function visibleAdvancedControls(caps) {
    const out = [];
    if (caps && typeof caps === "object" && caps.seed && typeof caps.seed === "object") {
      const min = Number(caps.seed.min);
      const max = Number(caps.seed.max);
      if (Number.isInteger(min) && Number.isInteger(max) && min <= max) {
        out.push({ id: "seed", type: "integer", min, max });
      }
    }
    return out;
  }

  function validateGeneration(input, caps) {
    const gen = input === null || input === undefined ? {} : input;
    if (typeof gen !== "object" || Array.isArray(gen)) return { ok: false, error: "invalid", key: "" };
    const controls = visibleAdvancedControls(caps);
    const allowed = new Set(controls.map((control) => control.id));
    for (const key of Object.keys(gen)) {
      if (!allowed.has(key)) return { ok: false, error: "unsupported", key };
    }
    const out = {};
    const seedControl = controls.find((control) => control.id === "seed");
    const rawSeed = Object.prototype.hasOwnProperty.call(gen, "seed") ? gen.seed : undefined;
    if (rawSeed === undefined || rawSeed === null || rawSeed === "") {
      return { ok: true, generation: out };
    }
    if (!seedControl) return { ok: false, error: "unsupported", key: "seed" };
    if (typeof rawSeed !== "number" || !Number.isFinite(rawSeed) || !Number.isInteger(rawSeed)) {
      return { ok: false, error: "invalid", key: "seed" };
    }
    if (rawSeed < seedControl.min || rawSeed > seedControl.max) {
      return { ok: false, error: "range", key: "seed" };
    }
    out.seed = rawSeed;
    return { ok: true, generation: out };
  }

  // Startup policy: OmniVoice/Qwen use the configured prebuffer when enabled; other engines ignore it.
  function startupPlan(input) {
    const st = input || {};
    const engine = String(st.engine || "");
    const supportsPrebuffer = engine === "omnivoice" || engine === "qwen";
    const prebuffer = !!st.prebuffer;
    const bufferSeconds = Math.min(12, Math.max(4, Math.round(Number(st.bufferSeconds) || 4)));
    const baseLead = engine === "omnivoice" ? 8.0 : 2.0;
    const useBuffer = supportsPrebuffer && prebuffer;
    return {
      useBuffer,
      preBufferTarget: useBuffer ? bufferSeconds : 0,
      leadLimit: useBuffer ? Math.max(baseLead, bufferSeconds + 1.0) : baseLead,
    };
  }

  // Positive shortfall of a chosen scheduled start after the prior scheduled end.
  function scheduleGap(prevEnd, startAt, silence = false) {
    if (silence) return 0;
    if (prevEnd === null || prevEnd === undefined) return 0;
    const prev = Number(prevEnd);
    const start = Number(startAt);
    if (!Number.isFinite(prev) || !Number.isFinite(start)) return 0;
    const diff = start - prev;
    return diff > 0.001 ? diff : 0;
  }

  return {
    decodePcmBase64, isTextFile, formatBytes, formatSeconds, formatMediaTime, highlightRange, nextVoiceForLanguage,
    translateMessage, translateVerifyMessage, errorBannerView,
    nextStateVersion, retryFinish,
    pollDelay, audioPumpAction, audioResponseAction, audioBufferDecision,
    playbackPauseDecision, snapshotPlayerAction, shouldSendFinish,
    modelDetailSignature, modelIsOther, modelMatches, editedVoiceSpeedTarget,
    modelListSignature, voicesSignature,
    cpToUtf16, utf16ToCp, normalizeNewlines, selectionLeftEdge, selectionSuffix,
    makeChapterSession, makeRequestId, modelCleanupState,
    preparedFileName,
    parsePauseMillis, parsePauses,
    serializePauseSettings, parseStoredPauseSettings,
    generationCapabilitiesFor, visibleAdvancedControls, validateGeneration,
    startupPlan, scheduleGap,
    isEpubFile, fileKind, fileCapabilities,
    temperatureValue, formatTemperature, thermalReadings, thermalBlocking,
    TEMPERATURE_LIMIT_DEFAULT, TEMPERATURE_LIMIT_MIN, TEMPERATURE_LIMIT_MAX, TEMPERATURE_RESUME_DROP,
    validateTemperatureLimit,
    audiobookProgress, audiobookActions,
    emptyChapterIndices, audiobookChapterItems, normalizeAudiobookSelection, defaultAudiobookSelection,
    buildAudiobookStartPayload,
  };
});
