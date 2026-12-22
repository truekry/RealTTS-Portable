/* RealTTS Portable 1.3.1 - browser frontend: client-side Web Audio playback, light/dark themes */
(() => {
  "use strict";

  const {
    decodePcmBase64, isTextFile, formatBytes, formatSeconds, highlightRange, nextVoiceForLanguage,
    translateMessage: translateMessageForLang, translateVerifyMessage: translateVerifyForLang,
    nextStateVersion, retryFinish, pollDelay, audioPumpAction, audioResponseAction,
    audioBufferDecision, playbackPauseDecision, snapshotPlayerAction, shouldSendFinish,
    modelDetailSignature, editedVoiceSpeedTarget,
  } = globalThis.RealTTSHelpers;

  let TOKEN = "";
  const TOKEN_KEY = "realtts-token";
  const LANG_KEY = "realtts-ui-lang";

  // ---------- bilingual UI (English default, German optional) ----------
  const I18N = {
    en: {
      "auth.title": "Access protected",
      "auth.desc": "This RealTTS instance runs in server mode. Please enter the access token. It is shown in the server console or in config/access_token.txt.",
      "auth.token": "Access token",
      "auth.login": "Sign in",
      "brand.sub": "Natural reading – local, offline, no account",
      "header.shutdown": "Quit",
      "nav.read": "Read aloud",
      "nav.voices": "Clone & Design",
      "nav.pronunciation": "Pronunciation Dictionary",
      "nav.settings": "Settings",
      "github.title": "RealTTS Portable on GitHub",
      "library.title": "Model library",
      "library.search": "Search models …",
      "library.summary": "{total} models · {installed} installed · {active}",
      "library.activeOne": "1 active",
      "library.noActive": "no active model",
      "library.visible": "{visible} of {total} shown",
      "library.empty": "No models match the search/filter. Adjust the search or filter.",
      "filter.all": "All",
      "filter.installed": "Installed",
      "filter.gpu": "GPU (Qwen/OmniVoice)",
      "filter.piper": "Piper (CPU)",
      "filter.cloning": "Voice Cloning",
      "badge.active": "active",
      "badge.installed": "installed",
      "badge.partial": "partially loaded",
      "badge.loading": "loading …",
      "badge.verifying": "verifying",
      "meta.languages": "{count} languages",
      "meta.voiceDesign": "Voice design",
      "meta.voiceStyle": "Voice style",
      "model.cancel": "Cancel download",
      "model.download": "Download",
      "model.activate": "Load as active",
      "model.verify": "Verify",
      "model.repair": "Repair (download again)",
      "model.delete": "Delete",
      "model.activeBtn": "Active model",
      "model.loadBtn": "Load model",
      "model.detailNone": "No model selected.",
      "detail.show": "Show details & license",
      "detail.hide": "Hide details & license",
      "detail.languages": "Languages",
      "detail.size": "Size",
      "detail.features": "Features",
      "detail.license": "License",
      "detail.note": "Note",
      "detail.requires": "Requirements",
      "detail.source": "Source",
      "detail.loaded": "({size} loaded)",
      "feat.gpu": "NVIDIA GPU (CUDA 12)",
      "feat.cpu": "CPU",
      "feat.chunked": "chunk streaming",
      "feat.sentence": "sentence by sentence",
      "feat.speed": "speaking speed",
      "feat.cloning": "Voice Cloning",
      "feat.design": "Voice design by description",
      "feat.style": "Voice style instructions",
      "task.verify": "Verifying integrity: {name}",
      "task.download": "Download …",
      "verify.ok": "Integrity check: all files OK (SHA-256 matches).",
      "verify.failed": "Integrity check failed: {details}",
      "reader.active": "Active model",
      "reader.noModel": "No active model",
      "reader.noModelState": "No model active – download and activate a model on the left.",
      "reader.notInstalledState": "The active model is not installed – please download it.",
      "reader.ready": "Ready.",
      "state.paused": "Paused",
      "state.playing": "Playing …",
      "state.loading": "Please wait – model is loading or synthesis is starting …",
      "metric.first": "First tone",
      "metric.total": "Total",
      "metric.audio": "Audio",
      "gpu.none": "No NVIDIA GPU detected – Qwen3-TTS needs one; OmniVoice may still work via Vulkan/CPU, Piper runs on CPU",
      "gpu.tooltip": "Driver {driver} · NVIDIA GPU detected (required for Qwen3-TTS CUDA 12); OmniVoice can also use Vulkan/CPU",
      "theme.toDark": "Switch to dark theme",
      "theme.toLight": "Switch to light theme",
      "editor.label": "Text to read",
      "editor.placeholder": "Type or paste the text you want to read aloud, or drop a text file here …",
      "editor.chars": "{count} characters",
      "drop.overlay": "Drop text file here",
      "drop.loaded": "Text file “{name}” loaded ({count} characters).",
      "drop.loadedMany": "{count} text files loaded ({characters} characters).",
      "drop.invalid": "Please drop a text file (.txt, .md, .csv, .json, .log, …).",
      "drop.tooLarge": "The text file is too large (max. 2 MB).",
      "drop.empty": "The text file is empty.",
      "drop.readError": "The text file could not be read.",
      "editor.shortcutRead": "= Read",
      "editor.shortcutStop": "= Stop",
      "transport.read": "Read aloud",
      "transport.pause": "Pause",
      "transport.resume": "Resume",
      "transport.stop": "Stop",
      "options.language": "Language",
      "options.voice": "Voice",
      "options.speed": "Speaking speed",
      "options.volume": "Volume",
      "instruct.styleOptional": "Voice style (optional)",
      "instruct.description": "Voice description",
      "instruct.required": "* required",
      "instruct.templateUsed": "Template in use: “{text}”",
      "instruct.customUsed": "Custom description in use – example templates are greyed out.",
      "instruct.inactiveHint": "A description is already entered – clear the field to use this template.",
      "clone.title": "Voice cloning",
      "clone.desc": "Upload a short, clean recording (1–60 s, WAV/FLAC/OGG). A transcript is optional for Qwen and required for OmniVoice.",
      "clone.name": "Voice name",
      "clone.namePlaceholder": "e.g. My narration voice",
      "clone.transcriptPlaceholder": "Exact spoken text of the recording",
      "clone.transcript": "Transcript (required for OmniVoice)",
      "clone.file": "Audio file",
      "clone.upload": "Upload reference voice",
      "clone.uploading": "Uploading …",
      "clone.empty": "No reference voice yet – upload an audio file below.",
      "clone.notCapable": "Activate a voice-cloning model (OmniVoice or Qwen3-TTS Base) to add reference voices.",
      "clone.sub": "{duration} s · {rate} Hz · {transcript}",
      "clone.withTranscript": "with transcript",
      "clone.withoutTranscript": "without transcript",
      "clone.deleteTitle": "Delete reference voice",
      "clone.deleteAria": "Delete reference voice {name}",
      "clone.deleteConfirm": "Delete this reference voice?",
      "clone.saved": "Reference voice “{name}” saved.",
      "clone.deleted": "Reference voice deleted.",
      "clone.export": "Export",
      "clone.exported": "Cloned voice “{name}” exported.",
      "clone.exportFailed": "Export failed.",
      "clone.import": "Import voice",
      "clone.imported": "Cloned voice “{name}” imported.",
      "clone.importInvalid": "Invalid voice file (JSON export expected).",
      "clone.needName": "Please enter a name for the reference voice.",
      "clone.needFile": "Please choose an audio file (WAV, FLAC or OGG).",
      "clone.tooLarge": "The audio file is too large (max. 25 MB).",
      "clone.readError": "The file could not be read.",
      "design.title": "Voice design",
      "design.noteOmni": "OmniVoice is active: build a voice from attributes and save it as a profile.",
      "design.noteQwen": "Qwen VoiceDesign is active: describe the voice in words and save it as a profile.",
      "design.noteOther": "Activate an OmniVoice model or Qwen3-TTS 1.7B VoiceDesign to create voice profiles.",
      "design.startingPoints": "Starting points",
      "design.startingHint": "Pick a starting point and fine-tune the details below.",
      "design.gender": "Gender",
      "design.age": "Age",
      "design.pitch": "Pitch",
      "design.style": "Style",
      "design.accent": "English accent",
      "design.dialect": "Chinese dialect",
      "design.tags": "Voice tags:",
      "design.profileName": "Profile name",
      "design.profileNamePlaceholder": "e.g. Warm narrator",
      "design.defaultSpeed": "Default speaking speed",
      "design.saveProfile": "Save as voice profile",
      "design.description": "Describe the voice",
      "design.descriptionPlaceholder": "e.g. A warm, friendly female voice, calm and clear.",
      "design.savedProfiles": "Saved profiles",
      "design.savedCount": "{count} saved · stored on the server",
      "design.savedHint": "Create a profile above and save it here.",
      "design.empty": "No profile saved yet. Create a voice above and save it under a name to reuse it later.",
      "design.use": "Use",
      "design.active": "Active",
      "design.deleteTitle": "Delete saved voice",
      "design.deleteAria": "Delete saved voice {name}",
      "design.deleteConfirm": "Delete saved voice {name}?",
      "design.saved": "Voice “{name}” saved.",
      "design.deleted": "Saved voice deleted.",
      "design.used": "Voice “{name}” selected.",
      "design.needName": "Please enter a name for the profile.",
      "design.needTags": "Please choose at least one voice attribute.",
      "design.needInstruction": "Please enter a voice description first.",
      "opt.auto": "Auto",
      "opt.male": "Male",
      "opt.female": "Female",
      "opt.child": "Child",
      "opt.teenager": "Teenager",
      "opt.youngAdult": "Young adult",
      "opt.middleAged": "Middle-aged",
      "opt.elderly": "Elderly",
      "opt.veryLow": "Very low",
      "opt.low": "Low",
      "opt.moderate": "Moderate",
      "opt.high": "High",
      "opt.veryHigh": "Very high",
      "opt.whisper": "Whisper",
      "opt.american": "American",
      "opt.british": "British",
      "opt.australian": "Australian",
      "opt.canadian": "Canadian",
      "opt.indian": "Indian",
      "opt.chinese": "Chinese",
      "opt.japanese": "Japanese",
      "opt.korean": "Korean",
      "opt.portuguese": "Portuguese",
      "opt.russian": "Russian",
      "opt.dialectNone": "None",
      "opt.sichuan": "Sichuan",
      "opt.henan": "Henan",
      "opt.shaanxi": "Shaanxi",
      "opt.guizhou": "Guizhou",
      "opt.yunnan": "Yunnan",
      "opt.guilin": "Guilin",
      "opt.jinan": "Jinan",
      "opt.shijiazhuang": "Shijiazhuang",
      "opt.gansu": "Gansu",
      "opt.ningxia": "Ningxia",
      "opt.qingdao": "Qingdao",
      "opt.dongbei": "Northeast China",
      "starter.narrator": "Narrator",
      "starter.casual": "Casual",
      "starter.news": "News anchor",
      "starter.corporate": "Corporate",
      "starter.energetic": "Energetic",
      "starter.storyteller": "Storyteller",
      "starter.child": "Excited child",
      "starter.whisper": "Whisper",
      "starter.surprise": "Surprised",
      "starter.elderly": "Elderly",
      "starter.sichuan": "Sichuan",
      "settings.title": "Settings",
      "settings.language": "Interface language",
      "pron.title": "Pronunciation Dictionary",
      "pron.desc": "Define how words or phrases should be read aloud. Replacements are applied on the server before synthesis.",
      "pron.import": "Import dictionary",
      "pron.export": "Export dictionary",
      "pron.word": "Word / phrase",
      "pron.wordPlaceholder": "e.g. SQL",
      "pron.say": "Read as",
      "pron.sayPlaceholder": "e.g. Sequel",
      "pron.caseSensitive": "Match case",
      "pron.add": "Add entry",
      "pron.saved": "Saved entries",
      "pron.empty": "No pronunciation entries yet.",
      "pron.savedCount": "{count} entries",
      "pron.caseOn": "Case-sensitive",
      "pron.caseOff": "Case-insensitive",
      "pron.deleteTitle": "Delete entry",
      "pron.playAria": "Play pronunciation of {name}",
      "pron.deleteConfirm": "Delete pronunciation entry “{name}”?",
      "pron.deletedToast": "Pronunciation entry deleted.",
      "pron.addedToast": "Pronunciation entry “{name}” saved.",
      "pron.needWord": "Please enter a word or phrase.",
      "pron.needReplacement": "Please enter how the entry should be read.",
      "pron.importConfirm": "Replace the current pronunciation dictionary with the imported entries?",
      "pron.importInvalid": "Invalid pronunciation dictionary file (JSON expected).",
      "pron.importedToast": "{count} pronunciation entries imported.",
      "settings.prebuffer": "Playback buffer (OmniVoice / Qwen3-TTS)",
      "settings.prebufferHint": "Prebuffers audio before playback starts so upcoming sentences are ready without pauses; choose the buffer size below.",
      "settings.bufferSize": "Buffer size",
      "settings.bufferSizeHint": "Prebuffer/lead time from 4 to 12 seconds; only active when the playback buffer is enabled.",
      "settings.storageNote": "Interface settings are stored in this browser. Generated voices (clones and profiles) are stored on the server in the portable folder.",
      "toast.prebufferOn": "Playback buffer enabled (start slightly later, sentences without pauses).",
      "toast.prebufferOff": "Playback buffer disabled.",
      "toast.langChanged": "Interface language changed to English.",
      "confirm.shutdown": "Shut down RealTTS Portable? Playback stops and the server closes.",
      "shutdown.ended": "Application stopped",
      "shutdown.state": "The server has stopped. You can close this browser window.",
      "shutdown.status": "RealTTS Portable has stopped.",
      "model.loadingToast": "Loading “{name}” …",
      "model.deleteConfirm": "Delete model “{name}” with all downloaded files permanently?",
      "model.deletedToast": "“{name}” deleted.",
      "error.playback": "Audio playback failed: {error}",
    },
    de: {
      "auth.title": "Zugriff geschützt",
      "auth.desc": "Diese RealTTS-Instanz läuft im Server-Modus. Bitte das Zugriffstoken eingeben. Es steht in der Konsole des Servers oder in config/access_token.txt.",
      "auth.token": "Zugriffstoken",
      "auth.login": "Anmelden",
      "brand.sub": "Natürliches Vorlesen – lokal, offline, ohne Konto",
      "header.shutdown": "Beenden",
      "nav.read": "Vorlesen",
      "nav.voices": "Klonen & Design",
      "nav.pronunciation": "Phonetisches Wörterbuch",
      "nav.settings": "Einstellungen",
      "github.title": "RealTTS Portable auf GitHub",
      "library.title": "Modellbibliothek",
      "library.search": "Modell suchen (z. B. OmniVoice, Deutsch, Kerstin) …",
      "library.summary": "{total} Modelle · {installed} installiert · {active}",
      "library.activeOne": "1 aktiv",
      "library.noActive": "kein aktives Modell",
      "library.visible": "{visible} von {total} angezeigt",
      "library.empty": "Keine Modelle für Suche/Filter gefunden. Suchbegriff oder Filter anpassen.",
      "filter.all": "Alle",
      "filter.installed": "Installiert",
      "filter.gpu": "GPU (Qwen/OmniVoice)",
      "filter.piper": "Piper (CPU)",
      "filter.cloning": "Voice Cloning",
      "badge.active": "aktiv",
      "badge.installed": "installiert",
      "badge.partial": "teilweise geladen",
      "badge.loading": "lädt …",
      "badge.verifying": "prüft",
      "meta.languages": "{count} Sprachen",
      "meta.voiceDesign": "Stimmdesign",
      "meta.voiceStyle": "Stimmstil",
      "model.cancel": "Download abbrechen",
      "model.download": "Herunterladen",
      "model.activate": "Als aktiv laden",
      "model.verify": "Prüfen",
      "model.repair": "Reparieren (neu herunterladen)",
      "model.delete": "Löschen",
      "model.activeBtn": "Aktives Modell",
      "model.loadBtn": "Modell laden",
      "model.detailNone": "Kein Modell ausgewählt.",
      "detail.show": "Details & Lizenz anzeigen",
      "detail.hide": "Details & Lizenz ausblenden",
      "detail.languages": "Sprachen",
      "detail.size": "Größe",
      "detail.features": "Eigenschaften",
      "detail.license": "Lizenz",
      "detail.note": "Hinweis",
      "detail.requires": "Voraussetzung",
      "detail.source": "Quelle",
      "detail.loaded": "({size} geladen)",
      "feat.gpu": "NVIDIA-GPU (CUDA 12)",
      "feat.cpu": "CPU",
      "feat.chunked": "Chunk-Streaming",
      "feat.sentence": "satzweise",
      "feat.speed": "Sprechtempo",
      "feat.cloning": "Voice Cloning",
      "feat.design": "Stimmdesign per Beschreibung",
      "feat.style": "Stimmstil-Anweisungen",
      "task.verify": "Prüfe Integrität: {name}",
      "task.download": "Download …",
      "verify.ok": "Integritätsprüfung: alle Dateien in Ordnung (SHA-256 stimmt).",
      "verify.failed": "Integritätsprüfung fehlgeschlagen: {details}",
      "reader.active": "Aktives Modell",
      "reader.noModel": "Kein Modell aktiv",
      "reader.noModelState": "Kein Modell aktiv – bitte links ein Modell herunterladen und aktivieren.",
      "reader.notInstalledState": "Das aktive Modell ist nicht installiert – bitte herunterladen.",
      "reader.ready": "Bereit.",
      "state.paused": "Pausiert",
      "state.playing": "Wiedergabe läuft …",
      "state.loading": "Bitte warten – Modell wird geladen bzw. Synthese startet …",
      "metric.first": "Erster Ton",
      "metric.total": "Gesamt",
      "metric.audio": "Audio",
      "gpu.none": "Keine NVIDIA-GPU erkannt – Qwen3-TTS benötigt eine; OmniVoice kann weiterhin über Vulkan/CPU laufen, Piper läuft auf der CPU",
      "gpu.tooltip": "Treiber {driver} · NVIDIA-GPU erkannt (nötig für Qwen3-TTS CUDA 12); OmniVoice kann auch Vulkan/CPU nutzen",
      "theme.toDark": "Zum dunklen Thema wechseln",
      "theme.toLight": "Zum hellen Thema wechseln",
      "editor.label": "Text zum Vorlesen",
      "editor.placeholder": "Text eingeben, einfügen oder Textdatei hier ablegen …",
      "editor.chars": "{count} Zeichen",
      "drop.overlay": "Textdatei hier ablegen",
      "drop.loaded": "Textdatei „{name}“ geladen ({count} Zeichen).",
      "drop.loadedMany": "{count} Textdateien geladen ({characters} Zeichen).",
      "drop.invalid": "Bitte eine Textdatei ablegen (.txt, .md, .csv, .json, .log, …).",
      "drop.tooLarge": "Die Textdatei ist zu groß (höchstens 2 MB).",
      "drop.empty": "Die Textdatei ist leer.",
      "drop.readError": "Die Textdatei konnte nicht gelesen werden.",
      "editor.shortcutRead": "= Vorlesen",
      "editor.shortcutStop": "= Stopp",
      "transport.read": "Vorlesen",
      "transport.pause": "Pause",
      "transport.resume": "Fortsetzen",
      "transport.stop": "Stopp",
      "options.language": "Sprache",
      "options.voice": "Stimme",
      "options.speed": "Sprechtempo",
      "options.volume": "Lautstärke",
      "instruct.styleOptional": "Stimmstil (optional)",
      "instruct.description": "Stimmbeschreibung",
      "instruct.required": "* erforderlich",
      "instruct.templateUsed": "Vorlage wird verwendet: „{text}“",
      "instruct.customUsed": "Eigene Beschreibung wird verwendet – die Beispiel-Vorlagen sind ausgegraut.",
      "instruct.inactiveHint": "Eine Beschreibung ist bereits eingegeben – Feld leeren, um diese Vorlage zu wählen.",
      "clone.title": "Stimmklonung – Referenzstimmen",
      "clone.desc": "Lade eine kurze, saubere Sprachaufnahme (1–60 s, WAV/FLAC/OGG) hoch. Für Qwen optional, für OmniVoice ist das exakte Transkript erforderlich.",
      "clone.name": "Name der Stimme",
      "clone.namePlaceholder": "z. B. Meine Erzählstimme",
      "clone.transcriptPlaceholder": "Wörtlich gesprochener Text der Aufnahme",
      "clone.transcript": "Transkript (für OmniVoice erforderlich)",
      "clone.file": "Audiodatei",
      "clone.upload": "Referenzstimme hochladen",
      "clone.uploading": "Lade hoch …",
      "clone.empty": "Noch keine Referenzstimme vorhanden – bitte unten eine Audiodatei hochladen.",
      "clone.notCapable": "Aktiviere ein Voice-Cloning-Modell (OmniVoice oder Qwen3-TTS Base), um Referenzstimmen hinzuzufügen.",
      "clone.sub": "{duration} s · {rate} Hz · {transcript}",
      "clone.withTranscript": "mit Transkript",
      "clone.withoutTranscript": "ohne Transkript",
      "clone.deleteTitle": "Referenzstimme löschen",
      "clone.deleteAria": "Referenzstimme {name} löschen",
      "clone.deleteConfirm": "Diese Referenzstimme wirklich löschen?",
      "clone.saved": "Referenzstimme „{name}“ gespeichert.",
      "clone.deleted": "Referenzstimme gelöscht.",
      "clone.export": "Exportieren",
      "clone.exported": "Klonstimme „{name}“ exportiert.",
      "clone.exportFailed": "Export fehlgeschlagen.",
      "clone.import": "Stimme importieren",
      "clone.imported": "Klonstimme „{name}“ importiert.",
      "clone.importInvalid": "Ungültige Stimmendatei (JSON-Export erwartet).",
      "clone.needName": "Bitte einen Namen für die Referenzstimme angeben.",
      "clone.needFile": "Bitte eine Audiodatei (WAV, FLAC oder OGG) auswählen.",
      "clone.tooLarge": "Die Audiodatei ist zu groß (erlaubt sind höchstens 25 MB).",
      "clone.readError": "Datei konnte nicht gelesen werden.",
      "design.title": "Stimme designen",
      "design.noteOmni": "OmniVoice ist aktiv: Stimme aus Attributen zusammenstellen und als Profil speichern.",
      "design.noteQwen": "Qwen VoiceDesign ist aktiv: Stimme in Worten beschreiben und als Profil speichern.",
      "design.noteOther": "Aktiviere ein OmniVoice-Modell oder Qwen3-TTS 1.7B VoiceDesign, um Stimmprofile zu erstellen.",
      "design.startingPoints": "Ausgangspunkte",
      "design.startingHint": "Wähle einen Ausgangspunkt und passe die Details unten an.",
      "design.gender": "Geschlecht",
      "design.age": "Alter",
      "design.pitch": "Tonhöhe",
      "design.style": "Stil",
      "design.accent": "Englischer Akzent",
      "design.dialect": "Chinesischer Dialekt",
      "design.tags": "Stimm-Tags:",
      "design.profileName": "Profilname",
      "design.profileNamePlaceholder": "z. B. Warme Erzählerin",
      "design.defaultSpeed": "Standard-Sprechtempo",
      "design.saveProfile": "Als Sprachprofil speichern",
      "design.description": "Beschreibe die Stimme",
      "design.descriptionPlaceholder": "z. B. Eine warme, freundliche weibliche Stimme, ruhig und klar.",
      "design.savedProfiles": "Gespeicherte Profile",
      "design.savedCount": "{count} gespeichert · bleiben auf dem Server erhalten",
      "design.savedHint": "Profil oben erstellen und hier speichern.",
      "design.empty": "Noch kein Profil gespeichert. Erstelle oben eine Stimme und speichere sie unter einem Namen.",
      "design.use": "Verwenden",
      "design.active": "Aktiv",
      "design.deleteTitle": "Gespeicherte Stimme löschen",
      "design.deleteAria": "Gespeicherte Stimme {name} löschen",
      "design.deleteConfirm": "Gespeicherte Stimme{name} wirklich löschen?",
      "design.saved": "Stimme „{name}“ gespeichert.",
      "design.deleted": "Gespeicherte Stimme gelöscht.",
      "design.used": "Stimme „{name}“ ausgewählt.",
      "design.needName": "Bitte einen Namen für das Profil angeben.",
      "design.needTags": "Bitte mindestens ein Stimm-Attribut wählen.",
      "design.needInstruction": "Bitte zuerst eine Stimmbeschreibung eingeben.",
      "opt.auto": "Automatisch",
      "opt.male": "Männlich",
      "opt.female": "Weiblich",
      "opt.child": "Kind",
      "opt.teenager": "Jugendlich",
      "opt.youngAdult": "Junger Erwachsener",
      "opt.middleAged": "Mittleren Alters",
      "opt.elderly": "Älter",
      "opt.veryLow": "Sehr tief",
      "opt.low": "Tief",
      "opt.moderate": "Mittel",
      "opt.high": "Hoch",
      "opt.veryHigh": "Sehr hoch",
      "opt.whisper": "Flüstern",
      "opt.american": "Amerikanisch",
      "opt.british": "Britisch",
      "opt.australian": "Australisch",
      "opt.canadian": "Kanadisch",
      "opt.indian": "Indisch",
      "opt.chinese": "Chinesisch",
      "opt.japanese": "Japanisch",
      "opt.korean": "Koreanisch",
      "opt.portuguese": "Portugiesisch",
      "opt.russian": "Russisch",
      "opt.dialectNone": "Keiner",
      "opt.sichuan": "Sichuan",
      "opt.henan": "Henan",
      "opt.shaanxi": "Shaanxi",
      "opt.guizhou": "Guizhou",
      "opt.yunnan": "Yunnan",
      "opt.guilin": "Guilin",
      "opt.jinan": "Jinan",
      "opt.shijiazhuang": "Shijiazhuang",
      "opt.gansu": "Gansu",
      "opt.ningxia": "Ningxia",
      "opt.qingdao": "Qingdao",
      "opt.dongbei": "Nordostchina",
      "starter.narrator": "Erzähler",
      "starter.casual": "Lässig",
      "starter.news": "Nachrichten",
      "starter.corporate": "Unternehmen",
      "starter.energetic": "Energisch",
      "starter.storyteller": "Geschichten",
      "starter.child": "Aufgeregtes Kind",
      "starter.whisper": "Flüstern",
      "starter.surprise": "Überrascht",
      "starter.elderly": "Älter",
      "starter.sichuan": "Sichuan",
      "settings.title": "Einstellungen",
      "settings.language": "Sprache der Oberfläche",
      "pron.title": "Phonetisches Wörterbuch",
      "pron.desc": "Lege fest, wie Wörter oder Phrasen vorgelesen werden. Die Ersetzungen werden auf dem Server vor der Synthese angewendet.",
      "pron.import": "Wörterbuch importieren",
      "pron.export": "Wörterbuch exportieren",
      "pron.word": "Wort / Phrase",
      "pron.wordPlaceholder": "z. B. SQL",
      "pron.say": "Aussprache / Lesweise",
      "pron.sayPlaceholder": "z. B. Sequel",
      "pron.caseSensitive": "Groß-/Kleinschreibung beachten",
      "pron.add": "Eintrag hinzufügen",
      "pron.saved": "Gespeicherte Einträge",
      "pron.empty": "Noch keine Aussprache-Einträge vorhanden.",
      "pron.savedCount": "{count} Einträge",
      "pron.caseOn": "Groß-/Kleinschreibung beachten",
      "pron.caseOff": "Ohne Beachtung der Groß-/Kleinschreibung",
      "pron.deleteTitle": "Eintrag löschen",
      "pron.playAria": "{name} anhören",
      "pron.deleteConfirm": "Aussprache-Eintrag „{name}“ löschen?",
      "pron.deletedToast": "Aussprache-Eintrag gelöscht.",
      "pron.addedToast": "Aussprache-Eintrag „{name}“ gespeichert.",
      "pron.needWord": "Bitte ein Wort oder eine Phrase eingeben.",
      "pron.needReplacement": "Bitte angeben, wie der Eintrag ausgesprochen oder gelesen werden soll.",
      "pron.importConfirm": "Das aktuelle Aussprache-Wörterbuch durch die importierten Einträge ersetzen?",
      "pron.importInvalid": "Ungültige Wörterbuch-Datei (JSON erwartet).",
      "pron.importedToast": "{count} Aussprache-Einträge importiert.",
      "settings.prebuffer": "Vorlese-Puffer (OmniVoice / Qwen3-TTS)",
      "settings.prebufferHint": "Puffert Audio vor dem Wiedergabestart, damit die nächsten Sätze ohne Pausen bereitstehen; Puffergröße unten wählen.",
      "settings.bufferSize": "Puffergröße",
      "settings.bufferSizeHint": "Vorlaufzeit von 4 bis 12 Sekunden; nur aktiv, wenn der Vorlese-Puffer eingeschaltet ist.",
      "settings.storageNote": "Oberflächen-Einstellungen werden in diesem Browser gespeichert. Erzeugte Stimmen (Klone und Profile) werden auf dem Server im Portable-Ordner gespeichert.",
      "toast.prebufferOn": "Vorlese-Puffer eingeschaltet (Start etwas später, Sätze ohne Pausen).",
      "toast.prebufferOff": "Vorlese-Puffer ausgeschaltet.",
      "toast.langChanged": "Sprache der Oberfläche auf Deutsch umgestellt.",
      "confirm.shutdown": "RealTTS Portable beenden? Die Wiedergabe stoppt und der Server wird geschlossen.",
      "shutdown.ended": "Anwendung beendet",
      "shutdown.state": "Der Server wurde beendet. Dieses Browserfenster kann geschlossen werden.",
      "shutdown.status": "RealTTS Portable wurde beendet.",
      "model.loadingToast": "„{name}“ wird geladen …",
      "model.deleteConfirm": "Modell „{name}“ mit allen heruntergeladenen Dateien dauerhaft löschen?",
      "model.deletedToast": "„{name}“ gelöscht.",
      "error.playback": "Audiowiedergabe fehlgeschlagen: {error}",
    },
  };

  let UI_LANG = "en";
  // Labels come from the server snapshot (language_labels / language_labels_en); code is the fallback.
  function langLabel(code, fallback, labelEn) {
    const key = String(code || "");
    const snap = ui.snapshot;
    const labels = (snap && snap.language_labels) || {};
    const labelsEn = (snap && snap.language_labels_en) || {};
    if (UI_LANG === "de") return labels[key] || fallback || key;
    return labelsEn[key] || labelEn || labels[key] || fallback || key;
  }
  function modelLanguageLabels(model) {
    const codes = (model && model.languages) || [];
    const de = (model && Array.isArray(model.language_labels) && model.language_labels) || [];
    const en = (model && Array.isArray(model.language_labels_en) && model.language_labels_en) || [];
    return codes.map((code, i) => langLabel(code, (UI_LANG === "de" ? de[i] : en[i]) || de[i], en[i]));
  }
  function translateMessage(message) { return translateMessageForLang(message, UI_LANG); }
  function translateVerifyMessage(message) { return translateVerifyForLang(message, UI_LANG); }
  function t(key, vars) {
    const dict = I18N[UI_LANG] || I18N.en;
    let text = dict[key] ?? I18N.en[key] ?? key;
    if (vars) for (const [name, value] of Object.entries(vars)) text = text.split(`{${name}}`).join(String(value));
    return text;
  }
  function applyI18n() {
    document.documentElement.lang = UI_LANG;
    for (const node of document.querySelectorAll("[data-i18n]")) {
      const value = t(node.dataset.i18n);
      if (value !== node.dataset.i18n) node.textContent = value;
    }
    for (const node of document.querySelectorAll("[data-i18n-placeholder]")) {
      node.setAttribute("placeholder", t(node.dataset.i18nPlaceholder));
    }
    for (const node of document.querySelectorAll("[data-i18n-title]")) {
      node.setAttribute("title", t(node.dataset.i18nTitle));
    }
    const editorWrap = $("textEditorWrap");
    if (editorWrap) editorWrap.dataset.dropLabel = t("drop.overlay");
    applyTheme(document.documentElement.dataset.theme || effectiveTheme());
  }

  // ---------- tiny DOM helpers ----------
  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs = {}, children = []) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key === "dataset") Object.assign(node.dataset, value);
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else if (value === true) node.setAttribute(key, "");
      else node.setAttribute(key, String(value));
    }
    for (const child of [].concat(children)) {
      if (child === null || child === undefined) continue;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  };
  const svgIcon = (paths, extra = {}) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const [k, v] of Object.entries(extra)) svg.setAttribute(k, v);
    svg.innerHTML = paths;
    return svg;
  };
  const ICONS = {
    gpu: '<rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>',
    cpu: '<rect x="6" y="6" width="12" height="12" rx="2.5"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',
    waveform: '<path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/>',
    trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6"/>',
    play: '<path d="M7 4.8v14.4a1 1 0 0 0 1.5.86l11.6-7.2a1 1 0 0 0 0-1.72L8.5 3.94A1 1 0 0 0 7 4.8z"/>',
  };

  // ---------- formatting ----------
  function fmtSpeed(v) { return `${Number(v).toFixed(2).replace(".", ",")}×`; }
  function pct(v) { return `${Number(v).toFixed(1).replace(".", ",")} %`; }

  // ---------- theme ----------
  const THEME_KEY = "realtts-theme";
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function storedTheme() {
    try {
      const stored = localStorage.getItem(THEME_KEY);
      return stored === "light" || stored === "dark" ? stored : null;
    } catch (err) { return null; }
  }
  function effectiveTheme() {
    const stored = storedTheme();
    if (stored) return stored;
    return media && media.matches ? "dark" : "light";
  }
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const btn = $("themeToggle");
    if (btn) btn.setAttribute("aria-label", theme === "dark" ? t("theme.toLight") : t("theme.toDark"));
  }
  try { UI_LANG = localStorage.getItem(LANG_KEY) === "de" ? "de" : "en"; } catch (err) { UI_LANG = "en"; }
  applyTheme(effectiveTheme());
  if (media) {
    media.addEventListener?.("change", () => { if (!storedTheme()) applyTheme(effectiveTheme()); });
  }
  $("themeToggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    try { localStorage.setItem(THEME_KEY, next); } catch (err) { /* storage may be blocked */ }
    applyTheme(next);
  });

  // ---------- state ----------
  const ui = {
    snapshot: null,
    selectedModelId: null,
    filter: "all",
    search: "",
    language: "",
    voiceId: "",
    instruct: "",
    speedHold: null,
    activeModelRendered: null,
    voicesSig: "",
    modelListSig: "",
    modelDetailSig: "",
    cloneSig: "",
    designSig: "",
    dismissedError: "",
    bootId: null,
    stateVersion: 0,
    polling: false,
    pollTimer: null,
    uploading: false,
    uploadText: "",
    shutdown: false,
    loadRetries: 0,
    detailsOpen: false,
    prebuffer: true,
    bufferSeconds: 4,
    pronSig: "",
    tab: "read",
    designInit: false,
    design: { gender: "", age: "", pitch: "", style: "", accent: "", dialect: "" },
    spokenFullText: "",
    spokenBase: 0,
  };
  try { ui.detailsOpen = localStorage.getItem("realtts-details-open") === "1"; } catch (err) { ui.detailsOpen = false; }
  try { ui.prebuffer = localStorage.getItem("realtts-prebuffer") !== "0"; } catch (err) { ui.prebuffer = true; }
  try {
    const storedBuffer = Number(localStorage.getItem("realtts-buffer-seconds"));
    if (Number.isFinite(storedBuffer)) ui.bufferSeconds = Math.min(12, Math.max(4, Math.round(storedBuffer)));
  } catch (err) { ui.bufferSeconds = 4; }
  try {
    const storedTab = localStorage.getItem("realtts-tab");
    if (storedTab === "read" || storedTab === "voices" || storedTab === "pronunciation" || storedTab === "settings") ui.tab = storedTab;
  } catch (err) { /* ignore */ }

  function activeModel(snap = ui.snapshot) {
    if (!snap || !snap.active_model) return null;
    return snap.models.find((m) => m.id === snap.active_model) || null;
  }
  function selectedModel(snap = ui.snapshot) {
    if (!snap || !ui.selectedModelId) return null;
    return snap.models.find((m) => m.id === ui.selectedModelId) || null;
  }
  function activeInfo(snap = ui.snapshot) { return snap?.active_model_info || null; }
  function voicesForLanguage(info, language) {
    if (!info) return [];
    return (info.voices || []).filter((v) => v.language === language);
  }
  function showVoiceField(info, language) {
    if (!info || info.mode === "voice_design") return false;
    const voices = voicesForLanguage(info, language);
    // Cloning models always show the selector (even for one saved reference voice) so the
    // active reference voice is visible; Piper/custom-voice hide it when there is no choice.
    if (info.cloning) return voices.length > 0;
    return voices.length > 1;
  }
  function busy(snap = ui.snapshot) { return !snap || snap.state !== "idle"; }
  // Server flag can_stop is false during pure activation preload; fall back for older servers.
  function canStop(snap = ui.snapshot) {
    if (!snap) return false;
    if (typeof snap.can_stop === "boolean") return snap.can_stop;
    return snap.state === "playing" || snap.state === "loading";
  }

  // ---------- error banner / toast ----------
  function showError(message) {
    if (!message) return;
    ui.dismissedError = "";
    $("errorText").textContent = translateMessage(String(message));
    $("errorBanner").hidden = false;
  }
  function hideError() {
    $("errorBanner").hidden = true;
  }
  $("dismissError").addEventListener("click", () => {
    ui.dismissedError = (ui.snapshot && (ui.snapshot.error || ui.snapshot.voice_library_error))
      || $("errorText").textContent;
    hideError();
  });
  let toastTimer = null;
  function showToast(message) {
    const toast = $("toast");
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 3800);
  }

  // ---------- API ----------
  async function api(path, body = null, opts = {}) {
    const options = { method: body === null ? "GET" : "POST", headers: { "X-App-Token": TOKEN } };
    if (opts.signal) options.signal = opts.signal;
    if (body !== null) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch (err) {
      if (err && err.name === "AbortError") throw err;
      throw new Error(translateMessage("Der lokale Server ist nicht erreichbar. Läuft RealTTS Portable noch?"));
    }
    let data = null;
    try { data = await response.json(); } catch (err) { data = null; }
    if (!response.ok || !data || data.ok === false) {
      const error = new Error(translateMessage((data && data.error) || `Anfrage fehlgeschlagen (HTTP ${response.status}).`));
      error.status = response.status;
      throw error;
    }
    return data;
  }
  async function action(path, body = {}) {
    try {
      const result = await api(path, body);
      await refreshState();
      return result;
    } catch (err) {
      if (err.status === 403) { handleAuthExpired(); return null; }
      showError(err.message);
      await refreshState();
      return null;
    }
  }

  // ---------- authentication (server mode) ----------
  function showAuthGate(message) {
    ui.polling = false;
    clearTimeout(ui.pollTimer);
    $("errorText").textContent = "";
    $("errorBanner").hidden = true;
    $("authError").textContent = message || "";
    $("authError").hidden = !message;
    $("authGate").hidden = false;
    $("authToken").value = "";
    setTimeout(() => { try { $("authToken").focus(); } catch (err) { /* ignore */ } }, 60);
  }
  function handleAuthExpired() {
    TOKEN = "";
    localStorage.removeItem(TOKEN_KEY);
    stopLocalPlayback(false);
    showAuthGate("Ungültiges oder abgelaufenes Zugriffstoken. Bitte erneut eingeben.");
  }
  $("authForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const value = $("authToken").value.trim();
    if (!value) return;
    TOKEN = value;
    try {
      const snap = await api("/api/state");
      localStorage.setItem(TOKEN_KEY, TOKEN);
      $("authGate").hidden = true;
      applySnapshot(snap);
      schedulePoll();
    } catch (err) {
      if (err.status === 403) {
        TOKEN = "";
        showAuthGate("Ungültiges Zugriffstoken. Bitte prüfen und erneut versuchen.");
      } else {
        showAuthGate("Server nicht erreichbar: " + err.message);
      }
    }
  });

  // ---------- polling ----------
  function schedulePoll(delay = pollDelay(ui.snapshot)) {
    clearTimeout(ui.pollTimer);
    if (ui.shutdown) return;
    ui.pollTimer = setTimeout(poll, delay);
  }
  async function poll() {
    if (ui.polling || ui.shutdown) return;
    ui.polling = true;
    try {
      const snap = await api("/api/state");
      ui.loadRetries = 0;
      applySnapshot(snap);
    } catch (err) {
      if (err.status === 403) { handleAuthExpired(); return; }
      ui.loadRetries += 1;
      if (ui.loadRetries >= 3) {
        setStatus("Verbindung zum Server verloren – läuft die Anwendung noch?");
      }
    } finally {
      ui.polling = false;
      if (TOKEN && !ui.shutdown) schedulePoll();
    }
  }
  async function refreshState() {
    if (ui.shutdown) return;
    try {
      const snap = await api("/api/state");
      applySnapshot(snap);
    } catch (err) {
      if (err.status === 403) handleAuthExpired();
    }
  }

  // ---------- snapshot application ----------
  function applySnapshot(snap) {
    if (!snap) return;
    // Ignore out-of-order snapshots (a stale poll that read idle before a newer speak/pause action).
    // A changed boot_id means the server restarted: reset the version guard so the page recovers.
    const versionDecision = nextStateVersion(ui.stateVersion, ui.bootId, snap);
    if (!versionDecision.accept) return;
    ui.stateVersion = versionDecision.stateVersion;
    ui.bootId = versionDecision.bootId;
    ui.snapshot = snap;
    ui.shutdown = snap.state === "shutdown";
    // Server idle/shutdown: stop local audio (during "loading" the utterance is still on its
    // way, so keep the player state). Playing: follow the shared paused state across clients.
    const playerAction = snapshotPlayerAction(snap, !!player.current);
    if (playerAction === "stop") {
      stopLocalPlayback(false);
    } else if (playerAction === "sync-pause") {
      syncPlayerPaused(!!snap.paused);
    }
    // error banner (server error or voice library read failure)
    const bannerError = snap.error || snap.voice_library_error || "";
    if (bannerError) {
      if (bannerError !== ui.dismissedError) {
        $("errorText").textContent = translateMessage(bannerError);
        $("errorBanner").hidden = false;
      }
    } else {
      ui.dismissedError = "";
      hideError();
    }
    if (!ui.selectedModelId || !snap.models.some((m) => m.id === ui.selectedModelId)) {
      ui.selectedModelId = snap.active_model || (snap.models.find((m) => m.installed) || snap.models[0] || {}).id || null;
    }
    renderHeader();
    renderModels();
    renderSelectedModel();
    renderActive();
    renderControls(snap);
    renderTransport(snap);
    renderStudio(snap);
    renderPronunciation(snap);
    setStatus(snap.status_message || "");
  }

  // German strings from the server (status + errors) are translated in helpers.js.
  function translateStatus(message) {
    return translateMessage(message || "");
  }
  function setStatus(message) {
    const text = translateStatus(message || "");
    const cli = $("cliStatusText");
    if (cli) cli.textContent = text;
  }

  function renderHeader() {
    const snap = ui.snapshot;
    const gpu = snap.hardware?.gpu || {};
    const pill = $("gpuPill");
    pill.classList.toggle("ok", !!gpu.available);
    pill.classList.toggle("warn", !gpu.available);
    const gpuPrefix = UI_LANG === "de" ? "NVIDIA-GPU" : "NVIDIA GPU";
    $("gpuText").textContent = gpu.available
      ? `${gpuPrefix}: ${gpu.name} · ${gpu.memory_mb} MB VRAM`
      : t("gpu.none");
    pill.title = gpu.available
      ? t("gpu.tooltip", { driver: gpu.driver })
      : t("gpu.none");
  }

  // ---------- model library ----------
  function modelName(model) {
    if (!model) return "";
    return (UI_LANG === "en" && model.name_en) || model.name || "";
  }
  function modelDescription(model) {
    if (!model) return "";
    return (UI_LANG === "en" && model.description_en) || model.description || "";
  }
  function modelMatches(model, filter, query) {
    const caps = model.capabilities || {};
    if (filter === "installed" && !model.installed) return false;
    if (filter === "gpu" && model.engine !== "qwen" && model.engine !== "omnivoice") return false;
    if (filter === "piper" && model.engine !== "piper") return false;
    if (filter === "cloning" && !caps.voice_cloning) return false;
    if (query) {
      const snap = ui.snapshot || {};
      const globalDe = snap.language_labels || {};
      const globalEn = snap.language_labels_en || {};
      const langNames = (model.languages || []).flatMap((code) => [globalDe[code], globalEn[code]]).filter(Boolean);
      const haystack = [
        model.name, model.name_en, model.description, model.description_en,
        model.id, model.engine, ...(model.language_labels || []), ...(model.language_labels_en || []),
        ...(model.languages || []), ...langNames,
      ].join(" ").toLowerCase();
      if (!haystack.includes(query)) return false;
    }
    return true;
  }

  function renderModels() {
    const snap = ui.snapshot;
    const query = ui.search.trim().toLowerCase();
    const visible = snap.models.filter((m) => modelMatches(m, ui.filter, query));
    const installed = snap.models.filter((m) => m.installed).length;
    $("librarySummary").textContent = t("library.summary", {
      total: snap.models.length, installed,
      active: snap.active_model ? t("library.activeOne") : t("library.noActive"),
    });
    $("visibleCount").textContent = t("library.visible", { visible: visible.length, total: snap.models.length });

    // Keep the selection on a visible model (active model first, otherwise the first visible).
    const previousSelected = ui.selectedModelId;
    if (visible.length) {
      if (!visible.some((m) => m.id === ui.selectedModelId)) {
        ui.selectedModelId = (visible.find((m) => m.active) || visible[0]).id;
      }
    } else {
      ui.selectedModelId = null;
    }
    const selectionChanged = previousSelected !== ui.selectedModelId;

    const list = $("modelList");
    const activeTask = snap.task || null;
    const sig = JSON.stringify([
      visible.map((m) => [m.id, m.installed, m.active, m.loaded, m.part_files, m.size,
        activeTask && activeTask.model_id === m.id ? activeTask.kind : "", snap.task_active, snap.state]),
    ]);
    if (sig !== ui.modelListSig) {
      ui.modelListSig = sig;
      list.replaceChildren();
      if (!visible.length) {
        list.append(el("div", { class: "empty-state", text: t("library.empty") }));
      }
      for (const model of visible) {
        const caps = model.capabilities || {};
        const gpu = !!caps.gpu;
        const stateBadges = [];
        if (model.active) stateBadges.push(el("span", { class: "badge active", text: t("badge.active") }));
        if (model.installed) stateBadges.push(el("span", { class: "badge installed", text: "✓", title: t("badge.installed"), "aria-label": t("badge.installed") }));
        else if (model.part_files > 0) stateBadges.push(el("span", { class: "badge warn", text: "…", title: t("badge.partial"), "aria-label": t("badge.partial") }));
        if (activeTask && activeTask.model_id === model.id) {
          stateBadges.push(el("span", { class: "badge warn", text: activeTask.kind === "download" ? t("badge.loading") : t("badge.verifying") }));
        }
        const langLabels = modelLanguageLabels(model);
        const shownLangs = langLabels.length ? langLabels : (model.language_labels || []);
        const langs = shownLangs.length <= 2
          ? shownLangs.join(", ")
          : t("meta.languages", { count: shownLangs.length });
        const meta = [gpu ? "GPU" : "CPU", langs, formatBytes(model.size)];
        if (caps.voice_cloning) meta.push("Voice Cloning");
        else if (caps.voice_design) meta.push(t("meta.voiceDesign"));
        else if (caps.instruction_control) meta.push(t("meta.voiceStyle"));
        const selected = model.id === ui.selectedModelId;
        list.append(el("button", {
          class: "model-item",
          type: "button",
          role: "option",
          "aria-selected": selected ? "true" : "false",
          dataset: { id: model.id, engine: model.engine },
          title: `${modelName(model)} – ${modelDescription(model)}`,
          onclick: () => selectModel(model.id),
        }, [
          el("span", { class: "model-icon" }, [svgIcon(gpu ? ICONS.gpu : ICONS.cpu)]),
          el("span", { class: "model-item-main" }, [
            el("span", { class: "model-name-row" }, [
              el("span", { class: "model-name", text: modelName(model) }),
              el("span", { class: "model-state" }, stateBadges),
            ]),
            el("span", { class: "model-sub", text: meta.join(" · ") }),
          ]),
        ]));
      }
      markSelectedModel(list, true);
    } else {
      markSelectedModel(list, selectionChanged);
    }
    for (const chip of document.querySelectorAll(".chip")) {
      chip.classList.toggle("active", chip.dataset.filter === ui.filter);
    }
  }

  function markSelectedModel(list, scroll = false) {
    for (const item of list.querySelectorAll(".model-item")) {
      const selected = item.dataset.id === ui.selectedModelId;
      item.classList.toggle("selected", selected);
      item.setAttribute("aria-selected", selected ? "true" : "false");
      if (selected && scroll) item.scrollIntoView({ block: "nearest" });
    }
  }

  function selectModel(id, focusAfter = false) {
    if (!id) return;
    ui.selectedModelId = id;
    renderModels();
    renderSelectedModel();
    markSelectedModel($("modelList"), true);
    if (focusAfter) {
      const node = document.querySelector(`#modelList .model-item[data-id="${id}"]`);
      if (node) node.focus({ preventScroll: true });
    }
  }

  function renderSelectedModel() {
    const snap = ui.snapshot;
    const model = selectedModel();
    const detail = $("modelDetail");
    const downloadBtn = $("downloadBtn");
    const activateBtn = $("activateBtn");
    const verifyBtn = $("verifyBtn");
    const deleteBtn = $("deleteBtn");
    const repairBtn = $("repairBtn");
    const taskBox = $("taskBox");
    const verifyNote = $("verifyNote");
    if (!model) {
      const emptySig = `none|${UI_LANG}`;
      if (ui.modelDetailSig !== emptySig) {
        ui.modelDetailSig = emptySig;
        detail.replaceChildren(el("p", { text: t("model.detailNone") }));
      }
      $("detailToggle").hidden = true;
      detail.hidden = true;
      for (const b of [downloadBtn, activateBtn, verifyBtn, deleteBtn, repairBtn]) b.hidden = true;
      taskBox.hidden = !snap.task;
      verifyNote.hidden = true;
      return;
    }
    $("detailToggle").hidden = false;
    applyDetailVisibility();
    // Rebuild the license/details DOM only when its content changed (keeps text selection).
    const detailSig = modelDetailSignature(model, snap, UI_LANG);
    if (detailSig !== ui.modelDetailSig) {
      ui.modelDetailSig = detailSig;
      const caps = model.capabilities || {};
      const features = [];
      features.push(caps.gpu ? t("feat.gpu") : t("feat.cpu"));
      features.push(caps.streaming === "chunked" ? t("feat.chunked") : t("feat.sentence"));
      if (caps.speed_control) features.push(t("feat.speed"));
      if (caps.voice_cloning) features.push(t("feat.cloning"));
      if (caps.voice_design) features.push(t("feat.design"));
      if (caps.instruction_control) features.push(t("feat.style"));
      const sizeText = `${formatBytes(model.size)}${model.installed ? "" : model.have > 0 ? ` ${t("detail.loaded", { size: formatBytes(model.have) })}` : ""}`;
      const licenseNote = (UI_LANG === "en" && model.license_note_en) || model.license_note;
      const requiresNotes = (UI_LANG === "en" && model.requires?.notes_en) || model.requires?.notes;
      const rows = [
        [t("detail.languages"), modelLanguageLabels(model).join(", ") || (model.language_labels || []).join(", ")],
        [t("detail.size"), sizeText],
        [t("detail.features"), features.join(" · ")],
        [t("detail.license"), model.license],
        [t("detail.note"), licenseNote],
        [t("detail.requires"), requiresNotes || "–"],
        [t("detail.source"), `${model.source} (Revision ${String(model.revision || "").slice(0, 12)}…)`],
      ];
      const dl = el("dl", { class: "detail-grid" });
      for (const [k, v] of rows) {
        dl.append(el("dt", { text: k }), el("dd", { text: v || "–" }));
      }
      detail.replaceChildren(
        el("h3", { text: modelName(model) }),
        el("p", { class: "detail-desc", text: modelDescription(model) }),
        dl,
      );
    }

    const idle = snap.state === "idle";
    const taskActive = !!snap.task_active || !!snap.task;
    downloadBtn.hidden = !!model.installed;
    downloadBtn.disabled = !!model.installed || taskActive || !!snap.task;
    activateBtn.hidden = !model.installed;
    const activeLoaded = !!model.active && !!model.loaded;
    activateBtn.disabled = activeLoaded || !idle || taskActive;
    activateBtn.textContent = activeLoaded ? t("model.activeBtn") : (model.active ? t("model.loadBtn") : t("model.activate"));
    verifyBtn.hidden = !model.installed;
    verifyBtn.disabled = !model.installed || taskActive;
    deleteBtn.hidden = !model.installed;
    deleteBtn.disabled = !model.installed || !!model.active || !idle || taskActive;

    // task box
    const task = snap.task;
    if (task) {
      taskBox.hidden = false;
      const taskModel = snap.models.find((m) => m.id === task.model_id);
      $("taskLabel").textContent = task.kind === "verify"
        ? t("task.verify", { name: taskModel ? modelName(taskModel) : task.model_id })
        : task.label || t("task.download");
      const cancelBtn = $("cancelBtn");
      cancelBtn.hidden = task.kind !== "download";
      const bar = $("taskBar");
      if (task.kind === "download" && typeof task.percent === "number") {
        bar.classList.remove("indeterminate");
        bar.style.width = `${Math.max(0, Math.min(100, task.percent))}%`;
        $("taskPercent").textContent = pct(task.percent);
        $("taskProgress").setAttribute("aria-valuenow", String(Math.round(task.percent)));
      } else {
        bar.classList.add("indeterminate");
        $("taskPercent").textContent = "";
        $("taskProgress").removeAttribute("aria-valuenow");
      }
    } else {
      taskBox.hidden = true;
    }

    // verification / download result note for the selected model
    const vr = snap.verify_result;
    if (vr && vr.model_id === model.id) {
      verifyNote.hidden = false;
      verifyNote.textContent = vr.ok
        ? t("verify.ok")
        : t("verify.failed", { details: (vr.messages || []).map((m) => translateVerifyMessage(m)).join("; ") });
      verifyNote.style.color = vr.ok ? "var(--success)" : "var(--danger)";
      // Failed verification offers a repair (redownload) action; hidden while busy, matching Delete/Activate.
      const repairAvailable = !vr.ok && !!vr.model_id;
      repairBtn.hidden = !repairAvailable;
      repairBtn.disabled = !repairAvailable || taskActive || !!snap.task || !idle || !model.installed;
    } else {
      verifyNote.hidden = true;
      repairBtn.hidden = true;
      repairBtn.disabled = true;
    }
  }

  function applyDetailVisibility() {
    const open = !!ui.detailsOpen;
    const detail = $("modelDetail");
    const toggle = $("detailToggle");
    if (detail) detail.hidden = !open;
    if (toggle) {
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      $("detailToggleLabel").textContent = open ? t("detail.hide") : t("detail.show");
    }
  }

  // ---------- active model / now card ----------
  function renderActive() {
    const snap = ui.snapshot;
    const model = activeModel();
    const info = activeInfo();
    const infoName = (UI_LANG === "en" && info && info.name_en) || "";
    $("activeModelName").textContent = model ? (infoName || modelName(model)) : (infoName || t("reader.noModel"));
    const badge = $("engineBadge");
    if (model) {
      badge.hidden = false;
      const gpuEngine = model.engine === "qwen" || model.engine === "omnivoice";
      badge.textContent = model.engine === "qwen" ? "Qwen3-TTS · GPU"
        : model.engine === "omnivoice" ? "OmniVoice · GPU" : "Piper · CPU";
      badge.className = `badge ${gpuEngine ? "gpu" : "cpu"}`;
    } else {
      badge.hidden = true;
    }
    const dot = $("stateDot");
    let stateKey = snap.state;
    let text;
    if (snap.state === "playing") {
      stateKey = snap.paused ? "paused" : "playing";
      text = snap.paused ? t("state.paused") : t("state.playing");
    } else if (snap.state === "loading") {
      text = t("state.loading");
    } else if (!model) {
      text = t("reader.noModelState");
    } else if (!model.installed) {
      text = t("reader.notInstalledState");
    } else {
      text = t("reader.ready");
    }
    dot.dataset.state = stateKey;
    $("stateText").textContent = text;

    const m = snap.last_metrics;
    $("metricFirst").textContent = m && !m.cancelled ? formatSeconds(m.first_audio_seconds) : "–";
    $("metricTotal").textContent = m ? formatSeconds(m.total_seconds) : "–";
    $("metricAudio").textContent = m ? formatSeconds(m.audio_seconds) : "–";
  }

  // ---------- controls: language / voice / instruct ----------
  function renderControls(snap) {
    const info = activeInfo();
    const model = activeModel();
    const idle = snap.state === "idle";
    const langSelect = $("languageSelect");
    const voiceSelect = $("voiceSelect");
    const voiceField = $("voiceField");
    const instructField = $("instructField");
    const voicesSig = info
      ? `${info.id}|${(info.voices || []).map((v) => v.id).join(",")}|${(info.clones || []).map((c) => c.id).join(",")}|${(info.designs || []).map((d) => d.id).join(",")}`
      : "";
    const modelChanged = ui.activeModelRendered !== (info ? info.id : null) || ui.voicesSig !== voicesSig;

    if (!info || !model) {
      ui.activeModelRendered = null;
      ui.voicesSig = "";
      langSelect.replaceChildren();
      voiceSelect.replaceChildren();
      langSelect.disabled = true;
      voiceSelect.disabled = true;
      voiceField.hidden = true;
      instructField.hidden = true;
      return;
    }

    if (modelChanged) {
      ui.activeModelRendered = info.id;
      ui.voicesSig = voicesSig;
      ui.language = snap.selection.language || (info.languages[0] && info.languages[0].code) || "";
      ui.voiceId = snap.selection.voice_id || "";
      ui.instruct = snap.selection.instruct || "";
      langSelect.replaceChildren();
      for (const lang of info.languages || []) {
        langSelect.append(el("option", { value: lang.code, text: langLabel(lang.code, lang.label, lang.label_en) }));
      }
      langSelect.value = ui.language;
      rebuildVoiceOptions();
      renderInstructField();
    } else if (!busy(snap)) {
      // keep selections in sync with server (e.g. after upload/delete of voices)
      const sel = snap.selection;
      if (sel.language && sel.language !== ui.language) {
        ui.language = sel.language;
        langSelect.value = ui.language;
        rebuildVoiceOptions();
      }
      if ((sel.voice_id || "") !== ui.voiceId) {
        ui.voiceId = sel.voice_id || "";
        voiceSelect.value = ui.voiceId;
        voiceField.hidden = !showVoiceField(info, ui.language);
      }
    }

    langSelect.disabled = !idle;
    voiceSelect.disabled = !idle;
    voiceField.hidden = !showVoiceField(info, ui.language);

    // instruct field (Qwen custom voice style / voice design description)
    const instr = info.instruction || {};
    if (instr.supported) {
      instructField.hidden = false;
      $("instructLabel").textContent = instr.label || (instr.required ? t("instruct.description") : t("instruct.styleOptional"));
      $("instructRequired").hidden = !instr.required;
      $("instructRequired").textContent = t("instruct.required");
      const input = $("instructInput");
      input.disabled = !idle;
      input.placeholder = instr.placeholder || "";
      if (document.activeElement !== input && input.value !== ui.instruct) input.value = ui.instruct;
      $("instructHint").textContent = instr.hint || "";
      const examples = $("instructExamples");
      const exSig = (instr.examples || []).join("|");
      if (examples.dataset.sig !== exSig) {
        examples.dataset.sig = exSig;
        examples.replaceChildren();
        for (const text of instr.examples || []) {
          examples.append(el("button", {
            class: "example-chip", type: "button", text,
            onclick: () => setInstruct(text === ui.instruct ? "" : text),
          }));
        }
      }
      updateInstructExampleState(idle);
    } else {
      instructField.hidden = true;
    }
  }

  function rebuildVoiceOptions() {
    const info = activeInfo();
    const voiceSelect = $("voiceSelect");
    voiceSelect.replaceChildren();
    if (!info) return;
    const voices = voicesForLanguage(info, ui.language);
    for (const voice of voices) {
      voiceSelect.append(el("option", { value: voice.id, text: voice.label }));
    }
    if (!voices.some((v) => v.id === ui.voiceId)) {
      ui.voiceId = voices.length ? voices[0].id : "";
    }
    voiceSelect.value = ui.voiceId;
  }

  function renderInstructField() {
    const info = activeInfo();
    const input = $("instructInput");
    input.value = ui.instruct || "";
    const examples = $("instructExamples");
    examples.dataset.sig = "";
    examples.replaceChildren();
    ui.designSig = "";
    input.classList.remove("has-custom");
    $("instructState").hidden = true;
    $("instructState").textContent = "";
    if (info && info.instruction) {
      $("instructLabel").textContent = info.instruction.label || t("instruct.styleOptional");
      $("instructRequired").hidden = !info.instruction.required;
      $("instructRequired").textContent = t("instruct.required");
      input.placeholder = info.instruction.placeholder || "";
      $("instructHint").textContent = info.instruction.hint || "";
    }
  }

  // ---------- clone & design studio ----------
  const DESIGN_OPTIONS = {
    gender: [["", "opt.auto"], ["male", "opt.male"], ["female", "opt.female"]],
    age: [["", "opt.auto"], ["child", "opt.child"], ["teenager", "opt.teenager"], ["young adult", "opt.youngAdult"],
          ["middle-aged", "opt.middleAged"], ["elderly", "opt.elderly"]],
    pitch: [["", "opt.auto"], ["very low pitch", "opt.veryLow"], ["low pitch", "opt.low"],
            ["moderate pitch", "opt.moderate"], ["high pitch", "opt.high"], ["very high pitch", "opt.veryHigh"]],
    style: [["", "opt.auto"], ["whisper", "opt.whisper"]],
    accent: [["", "opt.auto"], ["american accent", "opt.american"], ["british accent", "opt.british"],
             ["australian accent", "opt.australian"], ["canadian accent", "opt.canadian"],
             ["indian accent", "opt.indian"], ["chinese accent", "opt.chinese"],
             ["japanese accent", "opt.japanese"], ["korean accent", "opt.korean"],
             ["portuguese accent", "opt.portuguese"], ["russian accent", "opt.russian"]],
    dialect: [["", "opt.dialectNone"], ["四川话", "opt.sichuan"], ["河南话", "opt.henan"], ["陕西话", "opt.shaanxi"],
              ["贵州话", "opt.guizhou"], ["云南话", "opt.yunnan"], ["桂林话", "opt.guilin"], ["济南话", "opt.jinan"],
              ["石家庄话", "opt.shijiazhuang"], ["甘肃话", "opt.gansu"], ["宁夏话", "opt.ningxia"],
              ["青岛话", "opt.qingdao"], ["东北话", "opt.dongbei"]],
  };
  const DESIGN_STARTERS = [
    { id: "narrator", key: "starter.narrator", tags: { age: "middle-aged", pitch: "low pitch" } },
    { id: "casual", key: "starter.casual", tags: { age: "young adult", pitch: "moderate pitch" } },
    { id: "news", key: "starter.news", tags: { age: "middle-aged", pitch: "moderate pitch", accent: "american accent" } },
    { id: "corporate", key: "starter.corporate", tags: { age: "middle-aged", pitch: "moderate pitch" } },
    { id: "energetic", key: "starter.energetic", tags: { age: "young adult", pitch: "high pitch" } },
    { id: "storyteller", key: "starter.storyteller", tags: { age: "middle-aged", pitch: "moderate pitch", accent: "british accent" } },
    { id: "child", key: "starter.child", tags: { age: "child", pitch: "high pitch" } },
    { id: "whisper", key: "starter.whisper", tags: { style: "whisper" } },
    { id: "surprise", key: "starter.surprise", tags: { age: "young adult", pitch: "very high pitch" } },
    { id: "elderly", key: "starter.elderly", tags: { age: "elderly", pitch: "low pitch" } },
    { id: "sichuan", key: "starter.sichuan", tags: { gender: "female", age: "young adult", pitch: "moderate pitch", dialect: "四川话" } },
  ];

  function initDesignBuilder() {
    if (ui.designInit) return;
    ui.designInit = true;
    for (const field of Object.keys(DESIGN_OPTIONS)) {
      const id = "design" + field.charAt(0).toUpperCase() + field.slice(1);
      const sel = $(id);
      sel.addEventListener("change", () => { ui.design[field] = sel.value; refreshDesignPreview(); });
    }
    const starters = $("designStarters");
    for (const starter of DESIGN_STARTERS) {
      const btn = el("button", {
        class: "starter-chip", type: "button", text: t(starter.key),
        onclick: () => {
          ui.design = { gender: "", age: "", pitch: "", style: "", accent: "", dialect: "" };
          Object.assign(ui.design, starter.tags);
          populateDesignSelects();
          refreshDesignPreview();
        },
      });
      btn.dataset.starter = starter.id;
      starters.append(btn);
    }
    $("profileSpeed").addEventListener("input", () => {
      $("profileSpeedValue").textContent = fmtSpeed($("profileSpeed").value / 100);
    });
    $("profileSpeedValue").textContent = fmtSpeed($("profileSpeed").value / 100);
    populateDesignSelects();
    refreshDesignPreview();
  }

  function populateDesignSelects() {
    if (!ui.designInit) return;
    for (const field of Object.keys(DESIGN_OPTIONS)) {
      const id = "design" + field.charAt(0).toUpperCase() + field.slice(1);
      const sel = $(id);
      sel.replaceChildren();
      for (const [value, key] of DESIGN_OPTIONS[field]) {
        sel.append(el("option", { value, text: t(key) }));
      }
      sel.value = ui.design[field] || "";
    }
    for (const chip of $("designStarters").querySelectorAll(".starter-chip")) {
      const starter = DESIGN_STARTERS.find((s) => s.id === chip.dataset.starter);
      if (starter) chip.textContent = t(starter.key);
    }
    refreshDesignPreview();
  }

  function designTags() {
    return Object.values(ui.design).filter(Boolean).join(", ");
  }

  function refreshDesignPreview() {
    const tags = designTags();
    $("designTagsPreview").textContent = tags || "–";
    for (const chip of $("designStarters").querySelectorAll(".starter-chip")) {
      const starter = DESIGN_STARTERS.find((s) => s.id === chip.dataset.starter);
      if (!starter) continue;
      const match = Object.keys(DESIGN_OPTIONS).every((field) => (ui.design[field] || "") === (starter.tags[field] || ""));
      chip.classList.toggle("active", match);
    }
  }

  function renderStudio(snap) {
    const info = activeInfo();
    const model = activeModel();
    const idle = snap.state === "idle";
    const cloning = !!(info && info.cloning);
    $("cloneNote").textContent = cloning ? "" : t("clone.notCapable");
    const uploadBtn = $("cloneUploadBtn");
    uploadBtn.textContent = ui.uploading ? (ui.uploadText || t("clone.uploading")) : t("clone.upload");
    uploadBtn.disabled = !idle || ui.uploading || !cloning;
    $("cloneImportBtn").disabled = !idle || ui.uploading || !cloning;
    for (const input of $("cloneForm").querySelectorAll("input")) input.disabled = !idle || ui.uploading || !cloning;
    renderCloneList(info, idle, cloning);

    const mode = (!info || !model) ? "other" : (info.engine === "omnivoice" ? "omni"
      : (info.mode === "voice_design" ? "qwen" : "other"));
    $("omniBuilder").hidden = mode !== "omni";
    $("designProse").hidden = mode !== "qwen";
    $("savedProfiles").hidden = mode === "other";
    $("designModelNote").textContent = t(mode === "omni" ? "design.noteOmni" : mode === "qwen" ? "design.noteQwen" : "design.noteOther");
    if (!ui.designInit) initDesignBuilder();
    for (const id of ["profileName", "profileSpeed", "profileSaveBtn", "designName", "designInstruction", "designSaveBtn"]) {
      const node = $(id);
      if (node) node.disabled = !idle;
    }
    renderDesignList(info, mode, idle);
  }

  function renderPronunciation(snap) {
    const list = $("pronList");
    if (!list) return;
    const entries = snap.pronunciation || [];
    const canPlay = snap.state === "idle" && !!snap.active_model;
    const sig = JSON.stringify([UI_LANG, canPlay, entries.map((e) => [e.id, e.word, e.replacement, !!e.case_sensitive])]);
    if (sig === ui.pronSig) return;
    ui.pronSig = sig;
    const hint = $("pronHint");
    if (hint) hint.textContent = entries.length ? t("pron.savedCount", { count: entries.length }) : "";
    list.replaceChildren();
    if (!entries.length) {
      list.append(el("p", { class: "small muted", text: t("pron.empty") }));
      return;
    }
    for (const entry of entries) {
      list.append(el("div", { class: "pron-item" }, [
        el("div", { class: "pron-pair" }, [
          el("span", { class: "pron-word", text: entry.word }),
          el("span", { class: "pron-arrow", text: "→" }),
          el("span", { class: "pron-replacement", text: entry.replacement }),
        ]),
        el("div", { class: "voice-row-controls" }, [
          el("button", {
            class: "icon-btn small", type: "button",
            title: t("pron.playAria", { name: entry.word }),
            "aria-label": t("pron.playAria", { name: entry.word }),
            disabled: !canPlay,
            onclick: () => playPronunciation(entry),
          }, [svgIcon(ICONS.play, { width: "16", height: "16" })]),
          el("span", {
            class: `badge ${entry.case_sensitive ? "warn" : ""}`.trim(),
            text: entry.case_sensitive ? t("pron.caseOn") : t("pron.caseOff"),
          }),
          el("button", {
            class: "icon-btn small", type: "button", title: t("pron.deleteTitle"),
            "aria-label": t("pron.deleteConfirm", { name: entry.word }),
            onclick: () => deletePronunciation(entry),
          }, [svgIcon(ICONS.trash, { width: "16", height: "16" })]),
        ]),
      ]));
    }
  }

  function renderCloneList(info, idle, cloning) {
    const list = $("cloneList");
    const clones = (info && info.clones) || [];
    const sig = JSON.stringify([cloning, idle, ui.uploading, clones.map((c) => [c.id, c.name, c.ref_text, c.duration_s, c.sample_rate, c.speed])]);
    if (sig === ui.cloneSig) return;
    ui.cloneSig = sig;
    list.replaceChildren();
    if (!clones.length) {
      list.append(el("p", { class: "small muted", text: t("clone.empty") }));
      return;
    }
    for (const clone of clones) {
      const sub = t("clone.sub", {
        duration: clone.duration_s ? String(clone.duration_s).replace(".", ",") : "?",
        rate: clone.sample_rate || "?",
        transcript: clone.ref_text ? t("clone.withTranscript") : t("clone.withoutTranscript"),
      });
      const speed = Number(clone.speed || 1.0);
      const output = el("output", { text: fmtSpeed(speed) });
      const speedInput = el("input", {
        type: "range", min: "50", max: "200", step: "5", value: String(Math.round(speed * 100)),
        "aria-label": t("design.defaultSpeed"), disabled: !idle || ui.uploading,
      });
      speedInput.addEventListener("input", () => { output.textContent = fmtSpeed(Number(speedInput.value) / 100); });
      speedInput.addEventListener("change", () => { updateCloneSpeed(clone.id, Number(speedInput.value) / 100); });
      list.append(el("div", { class: "clone-item" }, [
        el("div", { class: "clone-meta" }, [
          el("div", { class: "clone-name", text: clone.name }),
          el("div", { class: "clone-sub", text: sub }),
        ]),
        el("div", { class: "voice-row-controls" }, [
          el("span", { class: "voice-speed" }, [speedInput, output]),
          el("button", {
            class: "btn small", type: "button", text: t("clone.export"),
            onclick: () => exportClone(clone),
          }),
          el("button", {
            class: "icon-btn small", type: "button", title: t("clone.deleteTitle"),
            "aria-label": t("clone.deleteAria", { name: clone.name }), disabled: !idle || ui.uploading,
            onclick: () => deleteClone(clone.id),
          }, [svgIcon(ICONS.trash, { width: "16", height: "16" })]),
        ]),
      ]));
    }
  }

  function renderDesignList(info, mode, idle) {
    const list = $("designList");
    const all = (info && info.designs) || [];
    const designs = all.filter((d) => (d.engine || "qwen") === (mode === "omni" ? "omnivoice" : "qwen"));
    const currentVoice = ui.voiceId || "";
    const sig = JSON.stringify([mode, idle, UI_LANG, currentVoice, (info && info.instruct) || ui.instruct,
      designs.map((d) => [d.id, d.name, d.instruction, d.speed])]);
    if (sig === ui.designSig) return;
    ui.designSig = sig;
    $("designHint").textContent = designs.length ? t("design.savedCount", { count: designs.length }) : t("design.savedHint");
    list.replaceChildren();
    if (!designs.length) {
      list.append(el("p", { class: "small muted", text: t("design.empty") }));
      return;
    }
    for (const design of designs) {
      const active = mode === "omni"
        ? currentVoice.startsWith(`design:${design.id}:`)
        : (mode === "qwen" && ((info && info.instruct) || ui.instruct || "").trim() === String(design.instruction).trim());
      const speed = Number(design.speed || 1.0);
      const output = el("output", { text: fmtSpeed(speed) });
      const speedInput = el("input", {
        type: "range", min: "50", max: "200", step: "5", value: String(Math.round(speed * 100)),
        "aria-label": t("design.defaultSpeed"), disabled: !idle,
      });
      speedInput.addEventListener("input", () => { output.textContent = fmtSpeed(Number(speedInput.value) / 100); });
      speedInput.addEventListener("change", () => { updateDesignSpeed(design.id, Number(speedInput.value) / 100); });
      list.append(el("div", {
        class: `design-item${active ? " active" : ""}`, dataset: { id: design.id, instruction: design.instruction },
      }, [
        el("div", { class: "design-item-main" }, [
          el("div", { class: "design-item-name", text: design.name }),
          el("div", { class: "design-item-desc", text: design.instruction }),
        ]),
        el("div", { class: "voice-row-controls" }, [
          el("span", { class: "voice-speed" }, [speedInput, output]),
          el("button", {
            class: "btn small design-use-btn", type: "button", text: active ? t("design.active") : t("design.use"),
            disabled: !idle, onclick: () => applyDesign(design),
          }),
          el("button", {
            class: "icon-btn small", type: "button", title: t("design.deleteTitle"),
            "aria-label": t("design.deleteAria", { name: design.name }), disabled: !idle,
            onclick: () => deleteDesign(design.id),
          }, [svgIcon(ICONS.trash, { width: "16", height: "16" })]),
        ]),
      ]));
    }
  }

  function updateDesignActive() {
    const current = (ui.instruct || "").trim();
    for (const item of $("designList").querySelectorAll(".design-item")) {
      const active = (item.dataset.instruction || "").trim() === current && current !== "";
      item.classList.toggle("active", active);
      const useBtn = item.querySelector(".design-use-btn");
      if (useBtn) useBtn.textContent = active ? t("design.active") : t("design.use");
    }
  }

  async function applyDesign(design) {
    if (!design) return;
    const info = activeInfo();
    if (info && info.engine === "omnivoice") {
      const voice = (info.voices || []).find((v) => v.id === `design:${design.id}:${ui.language}`)
        || (info.voices || []).find((v) => v.id.startsWith(`design:${design.id}:`));
      if (!voice) { showError("Voice profile is not available for the active model."); return; }
      ui.language = voice.language;
      ui.voiceId = voice.id;
      await pushSelection({ language: voice.language, voice_id: voice.id });
      await applyVoiceSpeed(voice);
      switchTab("read");
      showToast(t("design.used", { name: design.name }));
      return;
    }
    setInstruct(design.instruction, true);
    await applyVoiceSpeed(design);
    switchTab("read");
    showToast(t("design.used", { name: design.name }));
  }

  async function deleteDesign(designId) {
    const design = ((activeInfo() || {}).designs || []).find((d) => d.id === designId);
    const label = design ? ` „${design.name}“` : "";
    const ok = window.confirm(t("design.deleteConfirm", { name: label }));
    if (!ok) return;
    const result = await action("/api/voices/designs/delete", { design_id: designId });
    if (!result) return;
    ui.designSig = "";
    await refreshState();
    showToast(t("design.deleted"));
  }

  async function updateCloneSpeed(cloneId, speed) {
    const result = await action("/api/voices/update", { clone_id: cloneId, speed });
    ui.cloneSig = "";
    await refreshState();
    if (!result) return;
    const info = activeInfo();
    const target = editedVoiceSpeedTarget(
      { kind: "clone", id: cloneId, speed },
      { engine: info?.engine, mode: info?.mode, voiceId: ui.voiceId, instruct: ui.instruct },
    );
    if (target !== null) await applyVoiceSpeed({ speed: target });
  }

  async function exportClone(clone) {
    try {
      const result = await api("/api/voices/export", { clone_id: clone.id });
      if (!result || !result.export) throw new Error(t("clone.exportFailed"));
      const blob = new Blob([JSON.stringify(result.export, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      const safe = String(clone.name || "voice").replace(/[^\w\-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "voice";
      anchor.href = url;
      anchor.download = `${safe}.realtts-clone.json`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
      showToast(t("clone.exported", { name: clone.name }));
    } catch (err) {
      showError(err.message);
    }
  }

  async function importCloneFile(file) {
    if (!file) return;
    try {
      let parsed;
      try {
        parsed = JSON.parse(await file.text());
      } catch (err) {
        throw new Error(t("clone.importInvalid"));
      }
      const result = await api("/api/voices/import", { export: parsed });
      ui.cloneSig = "";
      await refreshState();
      if (result && result.clone) showToast(t("clone.imported", { name: result.clone.name }));
    } catch (err) {
      showError(err.message);
    }
  }

  async function updateDesignSpeed(designId, speed) {
    const result = await action("/api/voices/designs/update", { design_id: designId, speed });
    ui.designSig = "";
    await refreshState();
    if (!result) return;
    const info = activeInfo();
    const design = ((info && info.designs) || []).find((d) => d.id === designId) || result.design || {};
    const target = editedVoiceSpeedTarget(
      { kind: "design", id: designId, instruction: design.instruction || result.design?.instruction || "", speed },
      { engine: info?.engine, mode: info?.mode, voiceId: ui.voiceId, instruct: ui.instruct },
    );
    if (target !== null) await applyVoiceSpeed({ speed: target });
  }

  async function applyVoiceSpeed(voice) {
    if (!voice) return;
    const speed = Number(voice.speed);
    if (!Number.isFinite(speed) || speed <= 0) return;
    const value = Math.max(50, Math.min(200, Math.round(speed * 100)));
    const target = value / 100;
    // Hold the template speed until the server snapshot confirms it; the 350 ms poll
    // can still deliver a snapshot captured before this request.
    ui.speedHold = target;
    $("speedSlider").value = String(value);
    $("speedValue").textContent = fmtSpeed(target);
    try {
      const result = await api("/api/settings", { speed: target });
      if (ui.snapshot && result.settings) ui.snapshot.settings.speed = result.settings.speed;
    } catch (err) {
      ui.speedHold = null;
      if (err.status === 403) handleAuthExpired(); else showError(err.message);
    }
  }

  function switchTab(tab) {
    ui.tab = tab;
    for (const btn of document.querySelectorAll(".tab-btn")) {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
    for (const panel of document.querySelectorAll(".tab-panel")) {
      panel.hidden = panel.id !== `tab-${tab}`;
    }
    try { localStorage.setItem("realtts-tab", tab); } catch (err) { /* ignore */ }
    if (tab === "settings") $("uiLangSelect").value = UI_LANG;
  }

  function setUiLanguage(lang) {
    UI_LANG = lang === "de" ? "de" : "en";
    try { localStorage.setItem(LANG_KEY, UI_LANG); } catch (err) { /* ignore */ }
    applyI18n();
    $("uiLangSelect").value = UI_LANG;
    populateDesignSelects();
    if (ui.snapshot) {
      ui.modelListSig = "";
      ui.modelDetailSig = "";
      ui.cloneSig = "";
      ui.designSig = "";
      ui.voicesSig = "";
      ui.activeModelRendered = null;
      renderHeader();
      renderModels();
      renderSelectedModel();
      renderActive();
      renderControls(ui.snapshot);
      renderTransport(ui.snapshot);
      renderStudio(ui.snapshot);
      renderPronunciation(ui.snapshot);
      setStatus(ui.snapshot.status_message || "");
      updateInstructExampleState(ui.snapshot.state === "idle");
      applyDetailVisibility();
    }
    showToast(t("toast.langChanged"));
  }

  function updateInstructExampleState(idle) {
    const input = $("instructInput");
    if (!input) return;
    const value = (input.value || "").trim();
    const chips = Array.from(document.querySelectorAll("#instructExamples .example-chip"));
    let activeText = "";
    for (const chip of chips) {
      const text = (chip.textContent || "").trim();
      const active = !!value && text === value;
      const inactive = !!value && !active;
      chip.classList.toggle("active", active);
      chip.classList.toggle("inactive", inactive);
      chip.disabled = !idle || inactive;
      chip.setAttribute("aria-pressed", active ? "true" : "false");
      if (active) activeText = text;
      chip.title = inactive ? t("instruct.inactiveHint") : "";
    }
    input.classList.toggle("has-custom", !!value && !activeText);
    const state = $("instructState");
    if (!state) return;
    if (!value) {
      state.hidden = true;
      state.textContent = "";
      state.classList.remove("template");
    } else if (activeText) {
      state.hidden = false;
      state.classList.add("template");
      state.textContent = t("instruct.templateUsed", { text: activeText });
    } else {
      state.hidden = false;
      state.classList.remove("template");
      state.textContent = t("instruct.customUsed");
    }
  }

  function setInstruct(value, pushNow = false) {
    const input = $("instructInput");
    input.value = value;
    ui.instruct = value;
    if (pushNow) {
      clearTimeout(instructTimer);
      pushSelection();
    } else {
      pushSelectionDebounced();
    }
    updateInstructExampleState(ui.snapshot ? ui.snapshot.state === "idle" : true);
    updateDesignActive();
  }

  let instructTimer = null;
  function pushSelectionDebounced() {
    clearTimeout(instructTimer);
    instructTimer = setTimeout(() => { pushSelection(); }, 600);
  }
  async function pushSelection(extra = {}) {
    const info = activeInfo();
    if (!info) return null;
    const body = { language: ui.language, voice_id: ui.voiceId || null, instruct: ui.instruct || "", ...extra };
    try {
      const result = await api("/api/selection", body);
      if (result.selection) {
        ui.language = result.selection.language || ui.language;
        ui.voiceId = result.selection.voice_id || "";
        ui.instruct = result.selection.instruct || "";
      }
      await refreshState();
      return result;
    } catch (err) {
      showError(err.message);
      await refreshState();
      return null;
    }
  }

  async function deleteClone(cloneId) {
    const ok = window.confirm(t("clone.deleteConfirm"));
    if (!ok) return;
    const result = await action("/api/voices/delete", { clone_id: cloneId });
    if (!result) return;
    ui.cloneSig = "";
    await refreshState();
    showToast(t("clone.deleted"));
  }

  // ---------- client-side audio player (Web Audio API, plays on the client PC) ----------
  const player = { ctx: null, gain: null, current: null, pausedFlag: false };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function ensureAudio() {
    if (!player.ctx) {
      const AudioCtor = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtor) throw new Error("Dieser Browser unterstützt keine Audiowiedergabe (Web Audio API fehlt).");
      player.ctx = new AudioCtor();
      player.gain = player.ctx.createGain();
      player.gain.gain.value = Number($("volumeSlider").value) / 100;
      player.gain.connect(player.ctx.destination);
    }
    return player.ctx;
  }

  function setAudioState(state) { document.documentElement.dataset.audio = state; }

  // Applies the server-confirmed paused state to the local player so pause/resume stays shared.
  function syncPlayerPaused(paused) {
    const ctx = player.ctx;
    const decision = playbackPauseDecision(paused, ctx ? ctx.state : null);
    player.pausedFlag = decision.paused;
    if (!ctx) return;
    try {
      if (decision.suspend) ctx.suspend().catch(() => {});
      else if (decision.resume) ctx.resume().catch(() => {});
    } catch (err) { /* audio context may be closed */ }
  }

  // ---------- current-sentence highlight (mirror backdrop behind the textarea) ----------
  const HIGHLIGHT_NAME = "realtts-sentence";
  const supportsCustomHighlight = typeof CSS !== "undefined" && CSS.highlights && typeof Highlight !== "undefined";
  let activeHighlightRange = null;
  let highlightScrollFrame = 0;
  let fallbackHighlight = null;

  function clearSentenceHighlight() {
    if (supportsCustomHighlight) {
      try { CSS.highlights.delete(HIGHLIGHT_NAME); } catch (err) { /* highlight API unavailable */ }
    }
    activeHighlightRange = null;
    if (highlightScrollFrame) {
      if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(highlightScrollFrame);
      highlightScrollFrame = 0;
    }
    fallbackHighlight = null;
    const box = $("textHighlight");
    if (box) {
      box.replaceChildren();
      box.scrollTop = 0;
      box.scrollLeft = 0;
    }
  }

  function syncHighlightScroll() {
    const ta = $("textInput");
    const box = $("textHighlight");
    if (ta && box) {
      box.scrollTop = ta.scrollTop;
      box.scrollLeft = ta.scrollLeft;
    }
  }

  function showSentenceHighlight(st, meta) {
    if (!meta) return;
    const full = $("textInput").value;
    const hr = highlightRange(full, meta, st.highlightFull, st.highlightBase);
    if (!hr) { clearSentenceHighlight(); return; }
    const box = $("textHighlight");
    if (!box) return;
    if (supportsCustomHighlight) {
      let node = box.firstChild;
      if (!node || node.nodeType !== Node.TEXT_NODE || box.childNodes.length !== 1 || node.data !== full) {
        box.textContent = full;
        node = box.firstChild;
        if (!node) { box.append(document.createTextNode("")); node = box.firstChild; }
      }
      const range = document.createRange();
      range.setStart(node, hr.start);
      range.setEnd(node, hr.end);
      activeHighlightRange = range;
      try {
        CSS.highlights.set(HIGHLIGHT_NAME, new Highlight(range));
      } catch (err) { activeHighlightRange = null; }
    } else {
      if (!fallbackHighlight || fallbackHighlight.box !== box || fallbackHighlight.mark.parentNode !== box) {
        const before = document.createTextNode("");
        const mark = document.createElement("mark");
        const after = document.createTextNode("");
        box.replaceChildren(before, mark, after);
        fallbackHighlight = { box, before, mark, after };
      }
      fallbackHighlight.before.data = full.slice(0, hr.start);
      fallbackHighlight.mark.textContent = full.slice(hr.start, hr.end);
      fallbackHighlight.after.data = full.slice(hr.end);
      const range = document.createRange();
      range.selectNodeContents(fallbackHighlight.mark);
      activeHighlightRange = range;
    }
    syncHighlightScroll();
    scheduleEnsureHighlightVisible();
  }

  function ensureHighlightVisible() {
    highlightScrollFrame = 0;
    const ta = $("textInput");
    const box = $("textHighlight");
    if (!ta || !box || !activeHighlightRange) return;
    if (!activeHighlightRange.startContainer || !activeHighlightRange.startContainer.isConnected) return;
    const markRect = activeHighlightRange.getBoundingClientRect();
    const boxRect = box.getBoundingClientRect();
    const top = markRect.top - boxRect.top + box.scrollTop;
    const bottom = markRect.bottom - boxRect.top + box.scrollTop;
    const marginTop = 24;
    const marginBottom = 32;
    const viewTop = ta.scrollTop;
    const viewBottom = viewTop + ta.clientHeight;
    if (top >= viewTop + marginTop && bottom <= viewBottom - marginBottom) return;
    const height = bottom - top;
    let target;
    if (height > ta.clientHeight - marginTop - marginBottom) {
      target = top - marginTop;
    } else {
      target = top - Math.max(marginTop, (ta.clientHeight - height) * 0.38);
    }
    ta.scrollTop = Math.max(0, Math.round(target));
    syncHighlightScroll();
  }

  function scheduleEnsureHighlightVisible() {
    if (highlightScrollFrame) return;
    if (typeof requestAnimationFrame !== "function") {
      ensureHighlightVisible();
      return;
    }
    highlightScrollFrame = requestAnimationFrame(() => {
      highlightScrollFrame = 0;
      ensureHighlightVisible();
    });
  }

  function updateSentenceHighlight(st) {
    const ctx = player.ctx;
    if (!ctx || player.current !== st || st.aborted || ctx.state !== "running") return;
    const now = ctx.currentTime;
    let chosen = null;
    let chosenIndex = -1;
    for (let i = 0; i < st.highlightEvents.length; i += 1) {
      if (st.highlightEvents[i].time <= now + 0.02) {
        chosen = st.highlightEvents[i];
        chosenIndex = i;
      } else {
        break;
      }
    }
    if (!chosen) return;
    if (chosen !== st.activeHighlight) {
      st.activeHighlight = chosen;
      showSentenceHighlight(st, chosen.meta);
    }
    if (chosenIndex > 0) st.highlightEvents.splice(0, chosenIndex);
  }

  function stopHighlightLoop(st) {
    if (st && st.highlightTimer) {
      clearInterval(st.highlightTimer);
      st.highlightTimer = null;
    }
    clearSentenceHighlight();
  }

  function cleanupPlayer(st) {
    for (const src of Array.from(st.sources)) {
      try { src.onended = null; src.stop(); } catch (err) { /* may already be stopped */ }
    }
    st.sources.clear();
  }

  function stopLocalPlayback(resumeContext = true) {
    const st = player.current;
    if (st) {
      st.aborted = true;
      stopHighlightLoop(st);
      try { st.controller.abort(); } catch (err) { /* ignore */ }
      cleanupPlayer(st);
    } else {
      clearSentenceHighlight();
    }
    player.current = null;
    player.pausedFlag = false;
    if (player.ctx && resumeContext && player.ctx.state === "suspended") {
      player.ctx.resume().catch(() => {});
    }
    setAudioState("idle");
  }

  const FINISH_RETRY_DELAYS = [400, 1200];
  function clearFinishedPlayer(st) {
    stopHighlightLoop(st);
    player.current = null;
    player.pausedFlag = false;
    setAudioState("idle");
  }
  async function finishClientPlayback(st) {
    if (!shouldSendFinish(st, player.current === st)) return;
    st.finishing = true;
    let accepted = false;
    try {
      accepted = await retryFinish(
        () => api("/api/audio/finished", { utterance_id: st.id }),
        FINISH_RETRY_DELAYS, sleep,
      );
    } finally {
      st.finishing = false;
    }
    // Keep the player until the server confirms the finish; only then mark it sent.
    if (!accepted) {
      if (player.current === st) clearFinishedPlayer(st);
      await refreshState();
      return;
    }
    st.finishedSent = true;
    if (player.current === st) clearFinishedPlayer(st);
    await refreshState();
  }

  function startClientPlayback(utteranceId, highlight = true) {
    stopLocalPlayback(false);
    const ctx = ensureAudio();
    if (ctx.state === "suspended") ctx.resume().catch(() => {});
    const engine = activeInfo()?.engine;
    const isOmni = engine === "omnivoice";
    const supportsPrebuffer = isOmni || engine === "qwen";
    const bufferSeconds = Math.min(12, Math.max(4, Math.round(Number(ui.bufferSeconds) || 4)));
    const useBuffer = supportsPrebuffer && ui.prebuffer;
    const baseLead = isOmni ? 8.0 : 2.0;
    const st = {
      id: utteranceId,
      lastSeq: 0,
      nextTime: 0,
      // Keep enough audio scheduled ahead so the next sentence is ready before the current one ends.
      leadLimit: useBuffer ? Math.max(baseLead, bufferSeconds + 1.0) : baseLead,
      // Optional pre-roll: wait until the configured playback buffer is ready before the first sound.
      preBufferTarget: useBuffer ? bufferSeconds : 0.0,
      bufferedSeconds: 0,
      pendingBuffers: [],
      started: false,
      sources: new Set(),
      awaitEnd: false,
      finishedSent: false,
      finishing: false,
      aborted: false,
      controller: new AbortController(),
      highlightEvents: [],
      activeHighlight: null,
      lastScheduledSegment: null,
      highlightFull: ui.spokenFullText || $("textInput").value,
      highlightBase: Number(ui.spokenBase) || 0,
      highlightTimer: null,
    };
    player.current = st;
    player.pausedFlag = false;
    setAudioState("playing");
    if (highlight) {
      st.highlightTimer = setInterval(() => updateSentenceHighlight(st), 80);
    } else {
      clearSentenceHighlight();
    }
    pumpAudio(st);
  }

  function schedulePlayerBuffer(st, buffer, meta = null) {
    const ctx = player.ctx;
    if (!ctx || player.current !== st || st.aborted) return;
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(player.gain);
    const startAt = Math.max(ctx.currentTime + 0.06, st.nextTime || 0);
    st.nextTime = startAt + buffer.duration;
    if (meta && typeof meta.index === "number" && meta.index !== st.lastScheduledSegment) {
      st.lastScheduledSegment = meta.index;
      st.highlightEvents.push({ time: startAt, meta });
    }
    src.onended = () => {
      st.sources.delete(src);
      try { src.disconnect(); } catch (err) { /* ignore */ }
      if (st.awaitEnd && st.sources.size === 0) finishClientPlayback(st);
    };
    st.sources.add(src);
    src.start(startAt);
  }

  function flushPrebuffer(st) {
    st.started = true;
    const pending = st.pendingBuffers;
    st.pendingBuffers = [];
    st.bufferedSeconds = 0;
    for (const item of pending) schedulePlayerBuffer(st, item.buffer, item.meta || null);
  }

  async function pumpAudio(st) {
    try {
      while (player.current === st && !st.aborted) {
        const ctx = player.ctx;
        const pumpAction = audioPumpAction({
          paused: player.pausedFlag,
          hasContext: !!ctx,
          nextTime: st.nextTime,
          currentTime: ctx ? ctx.currentTime : 0,
          leadLimit: st.leadLimit,
        });
        if (pumpAction === "wait") { await sleep(player.pausedFlag ? 80 : 70); continue; }
        if (pumpAction === "stop") { stopLocalPlayback(); return; }
        let res;
        try {
          res = await api(`/api/audio/next?utterance=${encodeURIComponent(st.id)}&after=${st.lastSeq}&timeout=20`,
            null, { signal: st.controller.signal });
        } catch (err) {
          if (err && err.name === "AbortError") return;
          if (err.status === 403) { handleAuthExpired(); return; }
          if (player.current !== st) return;
          showError(err.message);
          stopLocalPlayback();
          return;
        }
        st.superseded = player.current !== st;
        const decision = audioResponseAction(res, st);
        if (decision.action === "ignore") return;
        if (decision.action === "stop") { stopLocalPlayback(); return; }
        if (decision.action === "error") { showError(decision.error); stopLocalPlayback(); return; }
        if (decision.action === "continue") continue;
        if (decision.action === "done") {
          if (decision.flushPrebuffer) flushPrebuffer(st);
          st.awaitEnd = true;
          if (decision.finishNow) finishClientPlayback(st);
          return; // the last scheduled source reports the real playback end
        }
        st.lastSeq = res.seq;
        const samples = decodePcmBase64(res.pcm);
        if (!samples.length) continue;
        if (!player.ctx) return;
        const buffer = player.ctx.createBuffer(1, samples.length, res.sample_rate || 24000);
        buffer.getChannelData(0).set(samples);
        const bufDecision = audioBufferDecision(st, buffer.duration);
        if (bufDecision.ignore) return;
        if (bufDecision.queue) {
          st.pendingBuffers.push({ buffer, meta: res.segment || null });
          st.bufferedSeconds += buffer.duration;
          if (!bufDecision.flush) continue;
          flushPrebuffer(st);
        } else {
          schedulePlayerBuffer(st, buffer, res.segment || null);
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      console.error("Audiowiedergabe fehlgeschlagen", err);
      if (player.current === st) {
        showError(t("error.playback", { error: err && err.message ? err.message : err }));
        stopLocalPlayback();
      }
    }
  }

  // ---------- transport buttons ----------
  function renderTransport(snap) {
    const info = activeInfo();
    const model = activeModel();
    const idle = snap.state === "idle";
    const text = $("textInput").value.trim();
    const needsClone = !!(info && info.cloning) && (info.voices || []).length === 0;
    $("speakBtn").disabled = !idle || !model || !model.installed || !text || needsClone;
    $("pauseBtn").disabled = snap.state !== "playing";
    $("stopBtn").disabled = !canStop(snap);
    $("pauseLabel").textContent = snap.paused ? t("transport.resume") : t("transport.pause");
    const pauseSvg = $("pauseBtn").querySelector("svg");
    if (pauseSvg) {
      pauseSvg.innerHTML = snap.paused
        ? '<path d="M8 5.2v13.6a1 1 0 0 0 1.5.86l10.6-6.8a1 1 0 0 0 0-1.72L9.5 4.34A1 1 0 0 0 8 5.2z"/>'
        : '<rect x="6" y="5" width="4.4" height="14" rx="1.2"/><rect x="13.6" y="5" width="4.4" height="14" rx="1.2"/>';
    }
    // keep user edits of the text area, only update counter & button
    $("charCount").textContent = t("editor.chars", { count: $("textInput").value.length });

    // sliders + labels (do not fight with a slider the user is dragging)
    const speedSlider = $("speedSlider");
    const volumeSlider = $("volumeSlider");
    const serverSpeed = Number(snap.settings.speed);
    if (ui.speedHold != null && Math.abs(serverSpeed - ui.speedHold) < 0.005) ui.speedHold = null;
    const shownSpeed = ui.speedHold != null ? ui.speedHold : serverSpeed;
    if (document.activeElement !== speedSlider) speedSlider.value = String(Math.round(shownSpeed * 100));
    if (document.activeElement !== volumeSlider) volumeSlider.value = String(Math.round(snap.settings.volume * 100));
    $("speedValue").textContent = fmtSpeed(speedSlider.value / 100);
    $("volumeValue").textContent = `${volumeSlider.value} %`;
    if (player.gain && player.ctx && document.activeElement !== volumeSlider) {
      player.gain.gain.value = volumeSlider.value / 100;
    }
  }

  async function speakText(text, sourceFull = null) {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle") return;
    const info = activeInfo();
    if (!info) return;
    const instr = info.instruction?.supported ? ($("instructInput").value || "").trim() : "";
    if (info.instruction?.required && !instr) {
      showError("Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche weibliche Stimme, ruhig und klar.“");
      $("instructInput").focus();
      return;
    }
    if (info.cloning && !(info.voices || []).length) {
      showError("Keine Referenzstimme vorhanden. Bitte zuerst im Bereich Stimmklonung eine Audiodatei hochladen.");
      return;
    }
    let ctx;
    try { ctx = ensureAudio(); } catch (err) { showError(err.message); return; }
    try { if (ctx.state === "suspended") await ctx.resume(); } catch (err) { /* ignore */ }
    stopLocalPlayback(false);
    clearTimeout(instructTimer);
    ui.instruct = instr;
    const payload = {
      text,
      voice_id: ui.voiceId || null,
      instruct: instr,
      speed: Number($("speedSlider").value) / 100,
      volume: Number($("volumeSlider").value) / 100,
    };
    const result = await action("/api/speak", payload);
    if (result && result.utterance_id) {
      if (sourceFull !== null) {
        ui.spokenFullText = sourceFull;
        ui.spokenBase = Math.max(0, sourceFull.indexOf(text));
      } else {
        ui.spokenFullText = text;
        ui.spokenBase = 0;
      }
      startClientPlayback(result.utterance_id, sourceFull !== null);
    } else if (result) {
      showError("Der Server hat keine Wiedergabe-Kennung geliefert.");
    }
  }

  async function onSpeak() {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle") return;
    const text = $("textInput").value.trim();
    if (!text) { showError("Bitte zuerst einen Text zum Vorlesen eingeben."); return; }
    await speakText(text, $("textInput").value);
  }

  async function playPronunciation(entry) {
    if (!entry || !entry.word) return;
    if (!ui.snapshot || ui.snapshot.state !== "idle") return;
    await speakText(entry.word, null);
  }
  async function onPauseToggle() {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "playing") return;
    // Send first; the confirmed snapshot applies pausedFlag/AudioContext (shared across clients).
    await action(snap.paused ? "/api/resume" : "/api/pause", {});
  }
  async function onStop() {
    const snap = ui.snapshot;
    if (!canStop(snap)) return;
    stopLocalPlayback();
    await action("/api/stop", {});
  }

  // ---------- sliders ----------
  let settingsTimer = null;
  function pushSettingsDebounced() {
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(async () => {
      const volume = Number($("volumeSlider").value) / 100;
      const speed = Number($("speedSlider").value) / 100;
      try { await api("/api/settings", { volume, speed }); } catch (err) { if (err.status === 403) handleAuthExpired(); else showError(err.message); }
    }, 120);
  }
  $("speedSlider").addEventListener("input", () => {
    ui.speedHold = null;
    $("speedValue").textContent = fmtSpeed($("speedSlider").value / 100);
    $("speakBtn").disabled = true; // avoid double start while dragging
    pushSettingsDebounced();
  });
  $("volumeSlider").addEventListener("input", () => {
    $("volumeValue").textContent = `${$("volumeSlider").value} %`;
    if (player.gain && player.ctx) player.gain.gain.value = Number($("volumeSlider").value) / 100;
    pushSettingsDebounced();
  });
  $("speedSlider").addEventListener("change", () => { refreshState(); });
  $("volumeSlider").addEventListener("change", () => { refreshState(); });
  const prebufferToggle = $("prebufferToggle");
  const bufferSlider = $("bufferSlider");
  const bufferValue = $("bufferValue");
  function syncBufferControl() {
    const value = Math.min(12, Math.max(4, Math.round(Number(ui.bufferSeconds) || 4)));
    ui.bufferSeconds = value;
    if (bufferSlider) {
      bufferSlider.value = String(value);
      bufferSlider.disabled = !ui.prebuffer;
    }
    if (bufferValue) bufferValue.textContent = `${value} s`;
  }
  prebufferToggle.checked = !!ui.prebuffer;
  syncBufferControl();
  prebufferToggle.addEventListener("change", () => {
    ui.prebuffer = prebufferToggle.checked;
    try { localStorage.setItem("realtts-prebuffer", ui.prebuffer ? "1" : "0"); } catch (err) { /* ignore */ }
    syncBufferControl();
    showToast(ui.prebuffer ? t("toast.prebufferOn") : t("toast.prebufferOff"));
  });
  if (bufferSlider) {
    bufferSlider.addEventListener("input", () => {
      if (!ui.prebuffer) return;
      const value = Math.min(12, Math.max(4, Math.round(Number(bufferSlider.value) || 4)));
      ui.bufferSeconds = value;
      if (bufferValue) bufferValue.textContent = `${value} s`;
      try { localStorage.setItem("realtts-buffer-seconds", String(value)); } catch (err) { /* ignore */ }
    });
  }
  const uiLangSelect = $("uiLangSelect");
  uiLangSelect.value = UI_LANG;
  uiLangSelect.addEventListener("change", () => { setUiLanguage(uiLangSelect.value); });
  for (const btn of document.querySelectorAll(".tab-btn")) {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  }

  // ---------- model actions ----------
  $("downloadBtn").addEventListener("click", async () => {
    const model = selectedModel();
    if (!model) return;
    await action("/api/models/download", { model_id: model.id });
  });
  $("cancelBtn").addEventListener("click", async () => {
    await action("/api/models/cancel", {});
  });
  $("activateBtn").addEventListener("click", async () => {
    const model = selectedModel();
    if (!model) return;
    const result = await action("/api/models/activate", { model_id: model.id });
    if (result) showToast(t("model.loadingToast", { name: modelName(model) }));
  });
  $("verifyBtn").addEventListener("click", async () => {
    const model = selectedModel();
    if (!model) return;
    await action("/api/models/verify", { model_id: model.id });
  });
  $("repairBtn").addEventListener("click", async () => {
    const snap = ui.snapshot;
    const vr = snap && snap.verify_result;
    if (!snap || snap.state !== "idle" || canStop(snap)) return;
    if (!vr || vr.ok || !vr.model_id) return;
    if (snap.task_active || snap.task) return;
    const model = (snap.models || []).find((m) => m.id === vr.model_id);
    if (!model || !model.installed) return;
    await action("/api/models/download", { model_id: vr.model_id, repair: true });
  });
  $("deleteBtn").addEventListener("click", async () => {
    const model = selectedModel();
    if (!model) return;
    const ok = window.confirm(t("model.deleteConfirm", { name: modelName(model) }));
    if (!ok) return;
    const result = await action("/api/models/delete", { model_id: model.id });
    if (result) showToast(t("model.deletedToast", { name: modelName(model) }));
  });

  // ---------- clone form ----------
  $("cloneForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (ui.uploading) return;
    const name = $("cloneName").value.trim();
    const transcript = $("cloneTranscript").value.trim();
    const file = $("cloneFile").files[0];
    if (!name) { showError(t("clone.needName")); return; }
    if (!file) { showError(t("clone.needFile")); return; }
    if (file.size > 25 * 1024 * 1024) { showError(t("clone.tooLarge")); return; }
    ui.uploading = true;
    ui.uploadText = t("clone.uploading");
    $("cloneUploadBtn").textContent = ui.uploadText;
    $("cloneUploadBtn").disabled = true;
    try {
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = () => reject(new Error(t("clone.readError")));
        reader.readAsDataURL(file);
      });
      const base64 = dataUrl.includes(",") ? dataUrl.slice(dataUrl.indexOf(",") + 1) : dataUrl;
      const result = await api("/api/voices/upload", { name, transcript, filename: file.name, data: base64 });
      $("cloneForm").reset();
      ui.cloneSig = "";
      if (result.clone) showToast(t("clone.saved", { name: result.clone.name }));
      await refreshState();
    } catch (err) {
      showError(err.message);
    } finally {
      ui.uploading = false;
      ui.uploadText = "";
      await refreshState();
    }
  });

  const cloneImportBtn = $("cloneImportBtn");
  cloneImportBtn.addEventListener("click", () => { if (!cloneImportBtn.disabled) $("cloneImportFile").click(); });
  $("cloneImportFile").addEventListener("change", async () => {
    const input = $("cloneImportFile");
    const file = input.files && input.files[0];
    input.value = "";
    await importCloneFile(file);
  });

  // ---------- pronunciation dictionary ----------
  async function deletePronunciation(entry) {
    if (!entry) return;
    if (!window.confirm(t("pron.deleteConfirm", { name: entry.word }))) return;
    const result = await action("/api/pronunciation/delete", { entry_id: entry.id });
    if (!result) return;
    showToast(t("pron.deletedToast"));
  }

  $("pronForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const word = $("pronWord").value.trim();
    const replacement = $("pronReplacement").value.trim();
    if (!word) { showError(t("pron.needWord")); $("pronWord").focus(); return; }
    if (!replacement) { showError(t("pron.needReplacement")); $("pronReplacement").focus(); return; }
    const result = await action("/api/pronunciation/add", {
      word,
      replacement,
      case_sensitive: $("pronCase").checked,
    });
    if (!result) return;
    $("pronForm").reset();
    showToast(t("pron.addedToast", { name: word }));
  });

  $("pronExportBtn").addEventListener("click", async () => {
    try {
      const result = await api("/api/pronunciation/export", {});
      if (!result || !result.export) throw new Error(t("pron.importInvalid"));
      const blob = new Blob([JSON.stringify(result.export, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = "realtts-pronunciation.json";
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      if (err.status === 403) handleAuthExpired(); else showError(err.message);
    }
  });

  $("pronImportBtn").addEventListener("click", () => { if (!$("pronImportBtn").disabled) $("pronImportFile").click(); });
  $("pronImportFile").addEventListener("change", async () => {
    const input = $("pronImportFile");
    const file = input.files && input.files[0];
    input.value = "";
    if (!file) return;
    let payload;
    try {
      payload = JSON.parse(await file.text());
    } catch (err) {
      showError(t("pron.importInvalid"));
      return;
    }
    const current = ((ui.snapshot && ui.snapshot.pronunciation) || []).length;
    if (current > 0 && !window.confirm(t("pron.importConfirm"))) return;
    const result = await action("/api/pronunciation/import", { export: payload });
    if (!result) return;
    showToast(t("pron.importedToast", { count: (result.pronunciation || []).length }));
  });

  // ---------- language / voice / instruct inputs ----------
  $("languageSelect").addEventListener("change", async () => {
    const lang = $("languageSelect").value;
    ui.language = lang;
    const info = activeInfo();
    // Keep clone/design identity first, then speaker (Qwen CustomVoice), then first voice.
    const nextVoice = info ? nextVoiceForLanguage(info.voices || [], ui.voiceId, lang) : null;
    ui.voiceId = nextVoice ? nextVoice.id : "";
    rebuildVoiceOptions();
    $("voiceField").hidden = !showVoiceField(info, lang);
    await pushSelection({ language: lang, voice_id: ui.voiceId || null });
    await applyVoiceSpeed(nextVoice);
  });
  $("voiceSelect").addEventListener("change", async () => {
    ui.voiceId = $("voiceSelect").value;
    const info = activeInfo();
    const chosen = info ? (info.voices || []).find((v) => v.id === ui.voiceId) : null;
    await pushSelection({ voice_id: ui.voiceId || null });
    await applyVoiceSpeed(chosen);
  });
  $("instructInput").addEventListener("input", () => {
    ui.instruct = $("instructInput").value;
    updateInstructExampleState(ui.snapshot ? ui.snapshot.state === "idle" : true);
    updateDesignActive();
    pushSelectionDebounced();
  });
  $("designForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const info = activeInfo();
    if (!info || info.engine !== "qwen" || info.mode !== "voice_design") return;
    const name = $("designName").value.trim();
    const instruction = ($("designInstruction").value || "").trim();
    if (!instruction) { showError(t("design.needInstruction")); $("designInstruction").focus(); return; }
    if (!name) { showError(t("design.needName")); $("designName").focus(); return; }
    const result = await action("/api/voices/designs/add", { name, instruction, speed: 1.0 });
    if (result) {
      $("designName").value = "";
      $("designInstruction").value = "";
      ui.designSig = "";
      await refreshState();
      if (result.design) showToast(t("design.saved", { name: result.design.name }));
    }
  });
  $("profileForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const info = activeInfo();
    if (!info || info.engine !== "omnivoice") return;
    const name = $("profileName").value.trim();
    const tags = designTags();
    if (!tags) { showError(t("design.needTags")); return; }
    if (!name) { showError(t("design.needName")); $("profileName").focus(); return; }
    const speed = Number($("profileSpeed").value) / 100;
    const result = await action("/api/voices/designs/add", { name, instruction: tags, speed });
    if (result) {
      $("profileName").value = "";
      ui.designSig = "";
      await refreshState();
      if (result.design) showToast(t("design.saved", { name: result.design.name }));
    }
  });
  // ---------- text editor: typing, scroll sync, drag & drop of text files ----------
  const MAX_TEXT_DROP_BYTES = 2 * 1024 * 1024;

  async function loadDroppedTextFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (!files.every(isTextFile)) { showError(t("drop.invalid")); return; }
    if (files.some((file) => file.size > MAX_TEXT_DROP_BYTES)) { showError(t("drop.tooLarge")); return; }
    const texts = [];
    try {
      for (const file of files) {
        let text = await file.text();
        if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1);
        texts.push(text);
      }
    } catch (err) {
      showError(t("drop.readError"));
      return;
    }
    const combined = texts.join("\n\n");
    if (!combined.trim()) { showError(t("drop.empty")); return; }
    const input = $("textInput");
    input.value = combined;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
    syncHighlightScroll();
    if (files.length === 1) showToast(t("drop.loaded", { name: files[0].name, count: combined.length }));
    else showToast(t("drop.loadedMany", { count: files.length, characters: combined.length }));
  }

  function dragHasFiles(event) {
    const dt = event.dataTransfer;
    if (!dt) return false;
    if (dt.types) return Array.from(dt.types).includes("Files");
    return !!(dt.files && dt.files.length);
  }

  const editorCard = $("editorCard");
  let editorDragDepth = 0;
  editorCard.addEventListener("dragenter", (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    editorDragDepth += 1;
    editorCard.classList.add("dragging");
  });
  editorCard.addEventListener("dragover", (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    editorCard.classList.add("dragging");
  });
  editorCard.addEventListener("dragleave", () => {
    if (!editorCard.classList.contains("dragging")) return;
    editorDragDepth = Math.max(0, editorDragDepth - 1);
    if (editorDragDepth === 0) editorCard.classList.remove("dragging");
  });
  editorCard.addEventListener("drop", async (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    event.stopPropagation();
    editorDragDepth = 0;
    editorCard.classList.remove("dragging");
    const files = event.dataTransfer ? event.dataTransfer.files : null;
    if (files && files.length) await loadDroppedTextFiles(files);
  });

  $("textInput").addEventListener("input", () => {
    renderTransport(ui.snapshot || { settings: { speed: 1, volume: 0.8 }, state: "idle" });
    syncHighlightScroll();
  });
  $("textInput").addEventListener("scroll", syncHighlightScroll);
  window.addEventListener("resize", syncHighlightScroll);

  // ---------- global controls ----------
  $("speakBtn").addEventListener("click", onSpeak);
  $("pauseBtn").addEventListener("click", onPauseToggle);
  $("stopBtn").addEventListener("click", onStop);
  $("modelSearch").addEventListener("input", (e) => { ui.search = e.target.value || ""; renderModels(); renderSelectedModel(); });
  for (const chip of document.querySelectorAll(".chip")) {
    chip.addEventListener("click", () => { ui.filter = chip.dataset.filter; renderModels(); renderSelectedModel(); });
  }
  $("modelList").addEventListener("keydown", (event) => {
    const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
    if (!keys.includes(event.key)) return;
    const items = Array.from(document.querySelectorAll("#modelList .model-item"));
    if (!items.length) return;
    event.preventDefault();
    let index = items.findIndex((item) => item.dataset.id === ui.selectedModelId);
    if (index < 0) index = 0;
    if (event.key === "ArrowDown") index = Math.min(items.length - 1, index + 1);
    else if (event.key === "ArrowUp") index = Math.max(0, index - 1);
    else if (event.key === "Home") index = 0;
    else index = items.length - 1;
    selectModel(items[index].dataset.id, true);
  });
  $("detailToggle").addEventListener("click", () => {
    ui.detailsOpen = !ui.detailsOpen;
    try { localStorage.setItem("realtts-details-open", ui.detailsOpen ? "1" : "0"); } catch (err) { /* ignore */ }
    applyDetailVisibility();
  });
  $("shutdownBtn").addEventListener("click", async () => {
    const ok = window.confirm(t("confirm.shutdown"));
    if (!ok) return;
    stopLocalPlayback(false);
    try { await api("/api/shutdown", {}); } catch (err) { /* server may close the connection */ }
    ui.shutdown = true;
    clearTimeout(ui.pollTimer);
    $("activeModelName").textContent = t("shutdown.ended");
    $("stateText").textContent = t("shutdown.state");
    $("stateDot").dataset.state = "idle";
    setStatus(t("shutdown.status"));
    for (const b of document.querySelectorAll("button, select, input, textarea")) b.disabled = true;
  });
  document.addEventListener("keydown", (event) => {
    if (event.ctrlKey && event.key === "Enter") {
      event.preventDefault();
      if (!$("speakBtn").disabled) onSpeak();
    } else if (event.key === "Escape" && ui.snapshot && ui.snapshot.state === "playing") {
      event.preventDefault();
      onStop();
    } else if (event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey) {
      const target = event.target;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.tagName === "SELECT" || target.isContentEditable)) return;
      event.preventDefault();
      $("modelSearch").focus();
      $("modelSearch").select();
    }
  });
  // Best effort: stop server-side playback when the tab is closed while playing.
  window.addEventListener("pagehide", () => {
    if (TOKEN && canStop(ui.snapshot)) {
      stopLocalPlayback(false);
      try {
        fetch("/api/stop", {
          method: "POST", keepalive: true,
          headers: { "X-App-Token": TOKEN, "Content-Type": "application/json" },
          body: "{}",
        }).catch(() => {});
      } catch (err) { /* ignore */ }
    }
  });

  // ---------- boot ----------
  async function boot() {
    const metaToken = document.querySelector('meta[name="app-token"]')?.content || "";
    const url = new URL(window.location.href);
    const queryToken = url.searchParams.get("token") || "";
    if (queryToken) {
      try { localStorage.setItem(TOKEN_KEY, queryToken); } catch (err) { /* ignore */ }
      url.searchParams.delete("token");
      const clean = url.pathname + (url.search ? url.search : "") + (url.hash || "");
      try { history.replaceState(null, "", clean); } catch (err) { /* ignore */ }
    }
    TOKEN = queryToken || metaToken || "";
    if (!TOKEN) {
      try { TOKEN = localStorage.getItem(TOKEN_KEY) || ""; } catch (err) { TOKEN = ""; }
    }
    if (!TOKEN) {
      showAuthGate("");
      return;
    }
    try {
      const snap = await api("/api/state");
      $("authGate").hidden = true;
      applySnapshot(snap);
      schedulePoll();
    } catch (err) {
      if (err.status === 403) {
        TOKEN = "";
        try { localStorage.removeItem(TOKEN_KEY); } catch (removeErr) { /* ignore */ }
        showAuthGate(metaToken
          ? "Ungültiges Zugriffstoken. Bitte die Seite über die in der Server-Konsole angezeigte Adresse neu laden."
          : "Bitte das Zugriffstoken eingeben.");
      } else {
        showError(err.message);
        schedulePoll();
      }
    }
  }
  setAudioState("idle");
  applyI18n();
  $("uiLangSelect").value = UI_LANG;
  switchTab(ui.tab);
  initDesignBuilder();
  boot();
})();
