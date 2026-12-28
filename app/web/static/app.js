/* RealTTS Portable 1.5.1 - browser frontend: client-side Web Audio playback, light/dark themes */
(() => {
  "use strict";

  const {
    decodePcmBase64, isTextFile, formatBytes, formatSeconds, formatMediaTime, highlightRange, nextVoiceForLanguage,
    translateMessage: translateMessageForLang, translateVerifyMessage: translateVerifyForLang,
    errorBannerView,
    nextStateVersion, retryFinish, pollDelay, audioPumpAction, audioResponseAction,
    audioBufferDecision, playbackPauseDecision, snapshotPlayerAction, shouldSendFinish,
    modelDetailSignature, modelIsOther, modelMatches, editedVoiceSpeedTarget,
    modelListSignature, voicesSignature,
    normalizeNewlines, selectionLeftEdge, selectionSuffix, makeChapterSession,
    makeRequestId, modelCleanupState, preparedFileName,
    parsePauseMillis, parsePauses, serializePauseSettings, parseStoredPauseSettings,
    generationCapabilitiesFor, visibleAdvancedControls, validateGeneration,
    startupPlan, scheduleGap,
    isEpubFile, fileKind, fileCapabilities,
    temperatureValue, formatTemperature, thermalReadings, thermalBlocking,
    TEMPERATURE_LIMIT_DEFAULT, TEMPERATURE_LIMIT_MIN, TEMPERATURE_LIMIT_MAX, TEMPERATURE_RESUME_DROP,
    validateTemperatureLimit,
    audiobookProgress, audiobookActions,
    emptyChapterIndices, audiobookChapterItems, normalizeAudiobookSelection, defaultAudiobookSelection,
    buildAudiobookStartPayload,
  } = globalThis.RealTTSHelpers;

  let TOKEN = "";
  const TOKEN_KEY = "realtts-token";
  const LANG_KEY = "realtts-ui-lang";
  const PAUSE_KEY = "realtts-pauses-v1";
  // Tab-only chapter session (32 hex chars); never persisted.
  const CHAPTER_SESSION = makeChapterSession(globalThis.crypto);

  // ---------- bilingual UI (English default, German optional) ----------
  const I18N = {
    en: {
      "auth.title": "Access protected",
      "auth.desc": "This RealTTS instance runs in server mode. Please enter the access token. It is shown in the server console or in config/access_token.txt.",
      "auth.token": "Access token",
      "auth.login": "Sign in",
      "brand.sub": "Natural reading – local, offline, no account",
      "header.shutdown": "Quit",
      "nav.read": "Read",
      "nav.models": "Model Library",
      "nav.voices": "Clone & Design",
      "nav.pronunciation": "Pronunciation Dictionary",
      "nav.files": "Files",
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
      "filter.cpu": "CPU",
      "filter.gpu": "GPU",
      "filter.other": "Others",
      "meta.other": "Others",
      "feat.other": "Tool for M4B audiobook export (not a TTS voice)",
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
      "model.info": "Info",
      "model.infoClose": "Close",
      "model.verify": "Verify",
      "model.repair": "Repair (download again)",
      "model.delete": "Delete",
      "model.activeBtn": "Active model",
      "model.loadBtn": "Load model",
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
      "reader.noModel": "No model loaded",
      "reader.noModelState": "Select a model in the Active model dropdown or in the Model Library.",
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
      "import.tooLarge": "The file is too large (max. 25 MB).",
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
      "clone.importTooLarge": "The clone export file is too large (max. 35 MB).",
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
      "pron.loading": "Loading entries …",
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
      "pron.notLoaded": "The pronunciation dictionary is not loaded yet. Please wait and try again.",
      "pron.loadFailed": "The pronunciation dictionary could not be loaded. Switch to another tab and back to retry.",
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
      "model.cleanup": "Remove partial download",
      "model.cleanupConfirm": "Remove leftover download files of “{name}”? Files shared with other models are kept.",
      "model.cleanupToast": "Partial download of “{name}” removed.",
      "error.playback": "Audio playback failed: {error}",
      "editor.pauseSummary": "Pauses: sentence {sentence} ms · line {line} ms · paragraph {paragraph} ms",
      "advanced.title": "Advanced voice settings",
      "advanced.hint": "Only options verified for the active model and backend are shown. Leave the seed empty to use a random seed for each generation; enter an integer to send a fixed seed.",
      "advanced.reset": "Reset",
      "advanced.seed": "Seed (fixed random seed)",
      "advanced.seedPlaceholder": "Random (each generation)",
      "advanced.seedRange": "Allowed: {min} to {max} (integer)",
      "advanced.seedEffectiveDefault": "Effective: random per generation",
      "advanced.seedEffective": "Effective: seed {seed}",
      "error.seedInvalid": "The seed must be an integer between {min} and {max}.",
      "error.seedUnsupported": "The active model does not support a custom seed.",
      "error.pauseInvalid": "Pause values must be whole milliseconds from 0 to 10,000.",
      "error.noActiveModel": "No active model.",
      "error.noPlaybackId": "The server did not return a playback ID.",
      "settings.pauses": "Reading pauses",
      "settings.pausesHint": "Adds silence after sentence, line and paragraph boundaries. Natural engine silence stays; values are added, never trimmed.",
      "settings.pauseSentence": "Sentence end (.)",
      "settings.pauseLine": "Line end",
      "settings.pauseParagraph": "Paragraph",
      "settings.pausesRange": "Whole milliseconds from 0 to 10,000 per boundary. Paragraph overrides line, line overrides sentence; values are not added together.",
      "settings.pauseReset": "Reset pauses",
      "settings.pauseExample": "Use example (line 100, paragraph 200)",
      "settings.pauseMs": "ms",
      "chapter.prepare": "Render",
      "chapter.preparing": "Rendering …",
      "chapter.preparedToast": "Rendering started.",
      "chapter.noId": "The server did not return a chapter ID.",
      "files.title": "Prepared files",
      "files.hint": "Prepared audio files are stored on the server and can be replayed or downloaded later.",
      "files.empty": "No prepared files yet.",
      "files.loading": "Loading files …",
      "files.play": "Play",
      "files.download": "Download",
      "files.delete": "Delete",
      "files.deleteConfirm": "Delete prepared file “{title}”?",
      "files.deleted": "Prepared file deleted.",
      "files.error": "File action failed: {error}",
      "files.unknownTitle": "Untitled",
      "files.player": "File playback",
      "files.playerIdle": "No file playing",
      "files.seek": "Playback position",
      "files.kindZip": "ZIP archive · download only",
      "files.kindM4b": "M4B audiobook",
      "files.m4bUnsupported": "Playback of M4B is not supported by this browser. You can still download the file.",
      "files.zipNoPlay": "ZIP archives can only be downloaded.",
      "nav.audiobook": "Audiobook",
      "audiobook.eyebrow": "Audiobook",
      "audiobook.idle": "No audiobook job selected.",
      "audiobook.importTitle": "Add EPUB books",
      "audiobook.importHint": "Choose one or more EPUB files or drop them here. Books are queued and processed one after another.",
      "audiobook.choose": "Choose EPUB …",
      "audiobook.dropHint": "Drop EPUB files here",
      "audiobook.jobs": "Books",
      "audiobook.jobsAria": "Audiobook jobs",
      "audiobook.empty": "No EPUB imported yet.",
      "audiobook.importing": "Importing {current}/{total}: {name} …",
      "audiobook.imported": "EPUB imported: {title}",
      "audiobook.importedMany": "{count} EPUB files added to the queue.",
      "audiobook.importSummary": "{count} EPUB files added, {failed} failed.",
      "audiobook.invalidFile": "Please choose EPUB files (.epub).",
      "audiobook.tooLarge": "The EPUB file is too large (max. 128 MB).",
      "audiobook.tooManyChapters": "Chapter selection contains invalid indices.",
      "audiobook.start": "Start",
      "audiobook.pause": "Pause",
      "audiobook.resume": "Resume",
      "audiobook.stop": "Stop",
      "audiobook.retry": "Retry",
      "audiobook.cancel": "Cancel",
      "audiobook.stopHint": "Stop finishes the current chunk first. The job can be resumed even after a restart.",
      "audiobook.cancelConfirm": "Cancel audiobook job “{title}” and permanently delete all associated intermediate data?",
      "audiobook.state.imported": "Imported",
      "audiobook.state.queued": "Queued",
      "audiobook.state.generating": "Generating",
      "audiobook.state.paused": "Paused",
      "audiobook.state.pausedManual": "Paused – manual",
      "audiobook.state.pausedThermal": "Paused – temperature",
      "audiobook.state.pausedSensor": "Paused – sensor error",
      "audiobook.state.exporting": "Exporting",
      "audiobook.state.stopping": "Stopping",
      "audiobook.state.stopped": "Stopped",
      "audiobook.state.error": "Error",
      "audiobook.state.cancelled": "Cancelled",
      "audiobook.state.done": "Done",
      "audiobook.chapterCount": "{count} chapters",
      "audiobook.emptyCount": "{count} empty",
      "audiobook.untitledChapter": "Untitled chapter",
      "audiobook.emptyChapter": "Empty",
      "audiobook.chapters": "Chapters",
      "audiobook.chaptersHint": "Deselect chapters you do not want to synthesize. Empty chapters are marked and cannot be selected.",
      "audiobook.selectAll": "Select all",
      "audiobook.selectNone": "Select none",
      "audiobook.statusChapter": "Chapter: {title}",
      "audiobook.statusChapterPos": "Chapter {current}/{total}",
      "audiobook.statusSegment": "Segment {current}/{total}",
      "audiobook.statusTemps": "Host-CPU {cpu} · {gpus}",
      "audiobook.statusPause": "Pause reason: {reason}",
      "audiobook.statusProgress": "{percent} %",
      "audiobook.pauseManual": "Paused manually",
      "audiobook.pauseThermal": "Temperature limit reached",
      "audiobook.pauseSensor": "Temperature sensor unavailable",
      "audiobook.pauseCooldown": "Cooling down",
      "audiobook.settingsTitle": "Voice and output",
      "audiobook.format": "Output format",
      "audiobook.formatZip": "WAV per chapter (ZIP archive)",
      "audiobook.formatM4b": "M4B audiobook with chapter marks",
      "audiobook.settingsNote": "Voice model, voice and parameters are fixed for the job when it starts.",
      "audiobook.lockedNote": "Settings are locked while the job is active.",
      "audiobook.needChapters": "Please select at least one chapter.",
      "audiobook.busy": "Another audiobook action is still running. Please wait.",
      "audiobook.filesNote": "Finished audiobooks appear in the Files tab. Download them there manually.",
      "audiobook.filesNoteZip": "The ZIP archive is available for manual download in the Files tab; ZIP archives have no audio preview.",
      "audiobook.filesNoteM4b": "The M4B audiobook is available in the Files tab for playback (if supported) and manual download.",
      "audiobook.openFiles": "Open Files",
      "audiobook.untitled": "Untitled",
      "audiobook.unknownAuthor": "Unknown author",
      "audiobook.noModel": "No model loaded",
      "thermal.labelCpu": "Host-CPU",
      "thermal.labelGpu": "Host-GPU",
      "thermal.generating": "Generating",
      "thermal.paused": "Thermal pause",
      "thermal.cooldown": "Cooling down",
      "thermal.sensorError": "Sensor error",
      "thermal.disabled": "Temperature monitoring disabled",
      "thermal.disabledTooltip": "Temperature monitoring disabled · No temperature sensors are read.",
      "thermal.detailsDisabled": "Temperature monitoring disabled – no temperatures are read and there are no thermal pauses.",
      "thermal.limit": "Limit {limit} °C",
      "thermal.resumeAt": "Resume from {limit} °C",
      "thermal.tooltip": "{state} · Limit {limit} °C · Resume from {resume} °C · Sensors are read on the host computer only.",
      "thermal.details": "Host status: {state} · Host-CPU {cpu} · {gpus} · Limit {limit} °C · Resume from {resume} °C",
      "settings.thermal": "Temperature monitoring",
      "settings.thermalHint": "The host CPU/GPU temperature limit applies to all demanding tasks. Sensors are read on the host computer only; automatic resume happens after cooling to limit − 20 °C for 30 seconds.",
      "settings.thermalToggle": "Temperature monitoring active",
      "settings.thermalToggleHint": "When disabled, no temperatures are read and there are no thermal pauses; all tasks run without temperature checks.",
      "settings.thermalToggleFailed": "Temperature monitoring could not be changed.",
      "settings.thermalEnabledToast": "Temperature monitoring enabled.",
      "settings.thermalDisabledToast": "Temperature monitoring disabled.",
      "settings.thermalDisableTitle": "Disable temperature monitoring?",
      "settings.thermalDisableWarning": "Without temperature monitoring, CPU and GPU temperatures are not read and there are no automatic thermal pauses. Long or continuous tasks can put heavy load on the GPU and may cause overheating or damage. No liability is accepted for hardware damage, data loss or other damages.",
      "settings.thermalDisableConfirm": "Disable monitoring",
      "settings.thermalDisableCancel": "Cancel",
      "settings.temperatureLimit": "CPU/GPU temperature limit (°C)",
      "settings.temperatureRange": "Allowed: numbers from 30 to 110 °C. Default: 87 °C.",
      "settings.temperatureInvalid": "Please enter a number between 30 and 110 °C.",
      "settings.temperatureSave": "Save",
      "settings.temperatureReset": "Reset to default",
      "settings.temperatureSaved": "Temperature limit saved: {value} °C.",
    },
    de: {
      "auth.title": "Zugriff geschützt",
      "auth.desc": "Diese RealTTS-Instanz läuft im Server-Modus. Bitte das Zugriffstoken eingeben. Es steht in der Konsole des Servers oder in config/access_token.txt.",
      "auth.token": "Zugriffstoken",
      "auth.login": "Anmelden",
      "brand.sub": "Natürliches Vorlesen – lokal, offline, ohne Konto",
      "header.shutdown": "Beenden",
      "nav.read": "Vorlesen",
      "nav.models": "Modellbibliothek",
      "nav.voices": "Klonen & Design",
      "nav.pronunciation": "Phonetisches Wörterbuch",
      "nav.files": "Dateien",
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
      "filter.cpu": "CPU",
      "filter.gpu": "GPU",
      "filter.other": "Andere",
      "meta.other": "Andere",
      "feat.other": "Werkzeug für den M4B-Export (keine TTS-Stimme)",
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
      "model.info": "Info",
      "model.infoClose": "Schließen",
      "model.verify": "Prüfen",
      "model.repair": "Reparieren (neu herunterladen)",
      "model.delete": "Löschen",
      "model.activeBtn": "Aktives Modell",
      "model.loadBtn": "Modell laden",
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
      "reader.noModel": "Kein Modell geladen",
      "reader.noModelState": "Bitte im Dropdown „Aktives Modell“ oder in der Modellbibliothek ein Modell auswählen.",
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
      "import.tooLarge": "Die Datei ist zu groß (höchstens 25 MB).",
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
      "clone.importTooLarge": "Die Exportdatei der Stimmklone ist zu groß (höchstens 35 MB).",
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
      "pron.loading": "Einträge werden geladen …",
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
      "pron.notLoaded": "Das Aussprache-Wörterbuch ist noch nicht geladen. Bitte warten und erneut versuchen.",
      "pron.loadFailed": "Das Aussprache-Wörterbuch konnte nicht geladen werden. Zum Wiederholen zu einem anderen Tab und zurück wechseln.",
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
      "model.cleanup": "Teil-Download entfernen",
      "model.cleanupConfirm": "Heruntergeladene Reste von „{name}“ entfernen? Mit anderen Modellen gemeinsam genutzte Dateien bleiben erhalten.",
      "model.cleanupToast": "Teil-Download von „{name}“ entfernt.",
      "error.playback": "Audiowiedergabe fehlgeschlagen: {error}",
      "editor.pauseSummary": "Pausen: Satz {sentence} ms · Zeile {line} ms · Absatz {paragraph} ms",
      "advanced.title": "Erweiterte Stimm-Einstellungen",
      "advanced.hint": "Es werden nur geprüfte Optionen für das aktive Modell und Backend angezeigt. Seed leer lassen für einen zufälligen Seed bei jeder Generierung; eine Ganzzahl setzt einen festen Seed.",
      "advanced.reset": "Zurücksetzen",
      "advanced.seed": "Seed (fester Zufallswert)",
      "advanced.seedPlaceholder": "Zufällig (jede Generierung)",
      "advanced.seedRange": "Erlaubt: {min} bis {max} (Ganzzahl)",
      "advanced.seedEffectiveDefault": "Wirksam: zufällig pro Generierung",
      "advanced.seedEffective": "Wirksam: Seed {seed}",
      "error.seedInvalid": "Der Seed muss eine Ganzzahl zwischen {min} und {max} sein.",
      "error.seedUnsupported": "Das aktive Modell unterstützt keinen eigenen Seed.",
      "error.pauseInvalid": "Pausenwerte müssen ganze Millisekunden von 0 bis 10.000 sein.",
      "error.noActiveModel": "Kein aktives Modell.",
      "error.noPlaybackId": "Der Server hat keine Wiedergabe-Kennung geliefert.",
      "settings.pauses": "Lesepausen",
      "settings.pausesHint": "Ergänzt Stille nach Satz-, Zeilen- und Absatzgrenzen. Natürliche Stille der Engine bleibt erhalten; Werte werden addiert, nie gekürzt.",
      "settings.pauseSentence": "Satzende (.)",
      "settings.pauseLine": "Zeilenende",
      "settings.pauseParagraph": "Absatz",
      "settings.pausesRange": "Ganze Millisekunden von 0 bis 10.000 pro Grenze. Absatz überschreibt Zeile, Zeile überschreibt Satz; Werte werden nicht addiert.",
      "settings.pauseReset": "Pausen zurücksetzen",
      "settings.pauseExample": "Beispiel verwenden (Zeile 100, Absatz 200)",
      "settings.pauseMs": "ms",
      "chapter.prepare": "Rendern",
      "chapter.preparing": "Wird gerendert …",
      "chapter.preparedToast": "Rendern gestartet.",
      "chapter.noId": "Der Server hat keine Kapitel-Kennung geliefert.",
      "files.title": "Vorbereitete Dateien",
      "files.hint": "Vorbereitete Audiodateien werden auf dem Server gespeichert und können später erneut abgespielt oder heruntergeladen werden.",
      "files.empty": "Noch keine vorbereiteten Dateien.",
      "files.loading": "Dateien werden geladen …",
      "files.play": "Abspielen",
      "files.download": "Herunterladen",
      "files.delete": "Löschen",
      "files.deleteConfirm": "Vorbereitete Datei „{title}“ löschen?",
      "files.deleted": "Vorbereitete Datei gelöscht.",
      "files.error": "Dateiaktion fehlgeschlagen: {error}",
      "files.unknownTitle": "Ohne Titel",
      "files.player": "Dateiwiedergabe",
      "files.playerIdle": "Keine Datei wird abgespielt",
      "files.seek": "Wiedergabeposition",
      "files.kindZip": "ZIP-Archiv · nur Download",
      "files.kindM4b": "M4B-Hörbuch",
      "files.m4bUnsupported": "Die Wiedergabe von M4B wird von diesem Browser nicht unterstützt. Der Download ist weiterhin möglich.",
      "files.zipNoPlay": "ZIP-Archive können nur heruntergeladen werden.",
      "nav.audiobook": "Hörbuch",
      "audiobook.eyebrow": "Hörbuch",
      "audiobook.idle": "Kein Hörbuch-Auftrag ausgewählt.",
      "audiobook.importTitle": "EPUB-Bücher hinzufügen",
      "audiobook.importHint": "Eine oder mehrere EPUB-Dateien auswählen oder hier ablegen. Bücher werden in die Warteschlange gestellt und nacheinander verarbeitet.",
      "audiobook.choose": "EPUB wählen …",
      "audiobook.dropHint": "EPUB-Dateien hier ablegen",
      "audiobook.jobs": "Bücher",
      "audiobook.jobsAria": "Hörbuch-Aufträge",
      "audiobook.empty": "Noch kein EPUB importiert.",
      "audiobook.importing": "Importiere {current}/{total}: {name} …",
      "audiobook.imported": "EPUB importiert: {title}",
      "audiobook.importedMany": "{count} EPUB-Dateien zur Warteschlange hinzugefügt.",
      "audiobook.importSummary": "{count} EPUB-Dateien hinzugefügt, {failed} fehlgeschlagen.",
      "audiobook.invalidFile": "Bitte EPUB-Dateien (.epub) auswählen.",
      "audiobook.tooLarge": "Die EPUB-Datei ist zu groß (höchstens 128 MB).",
      "audiobook.tooManyChapters": "Die Kapitelauswahl enthält ungültige Indizes.",
      "audiobook.start": "Start",
      "audiobook.pause": "Pause",
      "audiobook.resume": "Fortsetzen",
      "audiobook.stop": "Stop",
      "audiobook.retry": "Wiederholen",
      "audiobook.cancel": "Abbrechen",
      "audiobook.stopHint": "Stop speichert den aktuellen Chunk noch vollständig. Der Auftrag kann auch nach einem Neustart fortgesetzt werden.",
      "audiobook.cancelConfirm": "Hörbuchauftrag „{title}“ abbrechen und alle zugehörigen Zwischendaten dauerhaft löschen?",
      "audiobook.state.imported": "Importiert",
      "audiobook.state.queued": "Warteschlange",
      "audiobook.state.generating": "Generiert",
      "audiobook.state.paused": "Pausiert",
      "audiobook.state.pausedManual": "Pausiert – manuell",
      "audiobook.state.pausedThermal": "Pausiert – Temperatur",
      "audiobook.state.pausedSensor": "Pausiert – Sensorfehler",
      "audiobook.state.exporting": "Exportiert",
      "audiobook.state.stopping": "Wird gestoppt",
      "audiobook.state.stopped": "Gestoppt",
      "audiobook.state.error": "Fehler",
      "audiobook.state.cancelled": "Abgebrochen",
      "audiobook.state.done": "Fertig",
      "audiobook.chapterCount": "{count} Kapitel",
      "audiobook.emptyCount": "{count} leer",
      "audiobook.untitledChapter": "Kapitel ohne Titel",
      "audiobook.emptyChapter": "Leer",
      "audiobook.chapters": "Kapitel",
      "audiobook.chaptersHint": "Kapitel abwählen, die nicht synthetisiert werden sollen. Leere Kapitel sind gekennzeichnet und nicht auswählbar.",
      "audiobook.selectAll": "Alle auswählen",
      "audiobook.selectNone": "Keine auswählen",
      "audiobook.statusChapter": "Kapitel: {title}",
      "audiobook.statusChapterPos": "Kapitel {current}/{total}",
      "audiobook.statusSegment": "Segment {current}/{total}",
      "audiobook.statusTemps": "Host-CPU {cpu} · {gpus}",
      "audiobook.statusPause": "Pausengrund: {reason}",
      "audiobook.statusProgress": "{percent} %",
      "audiobook.pauseManual": "Manuell pausiert",
      "audiobook.pauseThermal": "Temperaturgrenze erreicht",
      "audiobook.pauseSensor": "Temperatursensor nicht verfügbar",
      "audiobook.pauseCooldown": "Kühlt ab",
      "audiobook.settingsTitle": "Stimme und Ausgabe",
      "audiobook.format": "Ausgabeformat",
      "audiobook.formatZip": "WAV pro Kapitel (ZIP-Archiv)",
      "audiobook.formatM4b": "M4B-Hörbuch mit Kapitelmarken",
      "audiobook.settingsNote": "Stimmmodell, Stimme und Parameter werden beim Start für den Auftrag festgeschrieben.",
      "audiobook.lockedNote": "Einstellungen sind gesperrt, solange der Auftrag aktiv ist.",
      "audiobook.needChapters": "Bitte mindestens ein Kapitel auswählen.",
      "audiobook.busy": "Eine andere Hörbuch-Aktion läuft noch. Bitte warten.",
      "audiobook.filesNote": "Fertige Hörbücher erscheinen im Tab Dateien. Bitte dort manuell herunterladen.",
      "audiobook.filesNoteZip": "Das ZIP-Archiv steht im Tab Dateien nur zum manuellen Download bereit; ZIP-Archive haben keine Audiowiedergabe.",
      "audiobook.filesNoteM4b": "Das M4B-Hörbuch steht im Tab Dateien zur Wiedergabe (falls unterstützt) und zum manuellen Download bereit.",
      "audiobook.openFiles": "Dateien öffnen",
      "audiobook.untitled": "Ohne Titel",
      "audiobook.unknownAuthor": "Unbekannter Autor",
      "audiobook.noModel": "Kein Modell geladen",
      "thermal.labelCpu": "Host-CPU",
      "thermal.labelGpu": "Host-GPU",
      "thermal.generating": "Generierung",
      "thermal.paused": "Thermische Pause",
      "thermal.cooldown": "Kühlt ab",
      "thermal.sensorError": "Sensorfehler",
      "thermal.disabled": "Temperaturüberwachung deaktiviert",
      "thermal.disabledTooltip": "Temperaturüberwachung deaktiviert · Es werden keine Temperatursensoren gelesen.",
      "thermal.detailsDisabled": "Temperaturüberwachung deaktiviert – es werden keine Temperaturen gelesen und es gibt keine Temperaturpausen.",
      "thermal.limit": "Grenze {limit} °C",
      "thermal.resumeAt": "Fortsetzung ab {limit} °C",
      "thermal.tooltip": "{state} · Grenze {limit} °C · Fortsetzung ab {resume} °C · Sensoren werden ausschließlich auf dem Host-Computer gelesen.",
      "thermal.details": "Host-Status: {state} · Host-CPU {cpu} · {gpus} · Grenze {limit} °C · Fortsetzung ab {resume} °C",
      "settings.thermal": "Temperaturüberwachung",
      "settings.thermalHint": "Die CPU-/GPU-Temperaturgrenze des Hosts gilt für alle rechenintensiven Aufgaben. Sensoren werden ausschließlich auf dem Host-Computer gelesen; die automatische Fortsetzung erfolgt nach Abkühlung auf Grenze − 20 °C für 30 Sekunden.",
      "settings.thermalToggle": "Temperaturüberwachung aktiv",
      "settings.thermalToggleHint": "Ist die Überwachung deaktiviert, werden keine Temperaturen gelesen und es gibt keine Temperaturpausen; alle Aufgaben laufen ohne Temperaturprüfung.",
      "settings.thermalToggleFailed": "Temperaturüberwachung konnte nicht geändert werden.",
      "settings.thermalEnabledToast": "Temperaturüberwachung aktiviert.",
      "settings.thermalDisabledToast": "Temperaturüberwachung deaktiviert.",
      "settings.thermalDisableTitle": "Temperaturüberwachung deaktivieren?",
      "settings.thermalDisableWarning": "Ohne Temperaturüberwachung werden CPU- und GPU-Temperaturen nicht gelesen und es gibt keine automatischen Temperaturpausen. Lange oder dauerhafte Aufgaben können die GPU stark belasten und zu Überhitzung oder Schäden führen. Für Schäden an Hardware, Datenverlust oder sonstige Schäden wird keine Haftung übernommen.",
      "settings.thermalDisableConfirm": "Überwachung deaktivieren",
      "settings.thermalDisableCancel": "Abbrechen",
      "settings.temperatureLimit": "CPU-/GPU-Temperaturgrenze (°C)",
      "settings.temperatureRange": "Erlaubt: Zahlen von 30 bis 110 °C. Standard: 87 °C.",
      "settings.temperatureInvalid": "Bitte eine Zahl zwischen 30 und 110 °C eingeben.",
      "settings.temperatureSave": "Speichern",
      "settings.temperatureReset": "Auf Standard zurücksetzen",
      "settings.temperatureSaved": "Temperaturgrenze gespeichert: {value} °C.",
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
    for (const node of document.querySelectorAll("[data-i18n-aria-label]")) {
      node.setAttribute("aria-label", t(node.dataset.i18nAriaLabel));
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
    other: '<path d="M14.7 6.3a4 4 0 0 0-5 5L3 18l3 3 6.7-6.7a4 4 0 0 0 5-5l-2.6 2.6-2.4-.6-.6-2.4z"/>',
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
    modelInfoSig: "",
    activeSelectSig: "",
    cloneSig: "",
    designSig: "",
    dismissedError: "",
    localError: "",
    bootId: null,
    stateVersion: 0,
    polling: false,
    pollTimer: null,
    uploading: false,
    uploadText: "",
    shutdown: false,
    loadRetries: 0,
    prebuffer: true,
    bufferSeconds: 4,
    pronSig: "",
    pronEntries: [],
    pronLoaded: false,
    pronLoading: false,
    pronLoadFailed: false,
    tab: "read",
    designInit: false,
    design: { gender: "", age: "", pitch: "", style: "", accent: "", dialect: "" },
    spokenFullText: "",
    spokenBase: 0,
    pauses: { sentence: 0, line: 0, paragraph: 0 },
    chapters: [],
    chaptersLoaded: false,
    chaptersAvailable: null,
    chaptersRefreshing: false,
    chapterRefreshPending: false,
    chapterStates: new Map(),
    preparingChapter: false,
    preparingRequestId: "",
    advancedSeedByModel: {},
    advancedSig: "",
    files: [],
    filesLoaded: false,
    filesLoading: false,
    filesReloadPending: false,
    audiobooks: [],
    selectedAudiobookId: null,
    audiobookDrafts: {},
    audiobookListSig: "",
    audiobookChaptersSig: "",
    audiobookModelSig: "",
    audiobookLanguageSig: "",
    audiobookVoiceSig: "",
    audiobookSeedSig: "",
    audiobookStartError: "",
    audiobookImporting: false,
    audiobookBusy: false,
    audiobookSeedByModel: {},
    temperatureHold: null,
  };
  const filePlayer = { audio: null, url: "", id: "", token: 0, title: "", paused: false, volume: 1, duration: 0, dragging: false };
  try { ui.prebuffer = localStorage.getItem("realtts-prebuffer") !== "0"; } catch (err) { ui.prebuffer = true; }
  try {
    const storedBuffer = Number(localStorage.getItem("realtts-buffer-seconds"));
    if (Number.isFinite(storedBuffer)) ui.bufferSeconds = Math.min(12, Math.max(4, Math.round(storedBuffer)));
  } catch (err) { ui.bufferSeconds = 4; }
  try {
    const storedTab = localStorage.getItem("realtts-tab");
    if (storedTab === "read" || storedTab === "audiobook" || storedTab === "models" || storedTab === "voices" || storedTab === "pronunciation" || storedTab === "files" || storedTab === "settings") ui.tab = storedTab;
  } catch (err) { /* ignore */ }
  try { ui.pauses = parseStoredPauseSettings(localStorage.getItem(PAUSE_KEY)); } catch (err) {
    ui.pauses = { sentence: 0, line: 0, paragraph: 0 };
  }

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
  function serverBannerError() {
    const snap = ui.snapshot;
    return (snap && (snap.error || snap.voice_library_error)) || "";
  }
  function renderErrorBanner() {
    const serverError = serverBannerError();
    if (!serverError) ui.dismissedError = "";
    const view = errorBannerView(ui.localError, serverError, ui.dismissedError);
    if (!view.visible) { hideError(); return; }
    $("errorText").textContent = translateMessage(view.message);
    $("errorBanner").hidden = false;
  }
  function showError(message) {
    if (!message) return;
    ui.localError = String(message);
    renderErrorBanner();
  }
  function hideError() {
    $("errorBanner").hidden = true;
  }
  $("dismissError").addEventListener("click", () => {
    const serverError = serverBannerError();
    if (ui.localError) {
      ui.localError = "";
      if (serverError) ui.dismissedError = serverError;
    } else if (serverError) {
      ui.dismissedError = serverError;
    }
    renderErrorBanner();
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
    const options = {
      method: body === null ? "GET" : "POST",
      headers: { "X-App-Token": TOKEN, "X-Chapter-Session": CHAPTER_SESSION },
    };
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
      ui.localError = "";
      renderErrorBanner();
      await refreshState();
      return result;
    } catch (err) {
      if (err.status === 403) { handleAuthExpired(); return null; }
      showError(err.message);
      await refreshState();
      return null;
    }
  }

  // ---------- owned starts: request ids, epoch guard and prepare heartbeat ----------
  const PREPARE_HEARTBEAT_MS = 5000;
  const ownedStarts = new Map();
  let startEpoch = 0;
  let prepareHeartbeatTimer = null;

  function nextStartEpoch() { startEpoch += 1; return startEpoch; }
  function startIsCurrent(start) {
    return !!start && start.epoch === startEpoch && ownedStarts.get(start.request_id) === start;
  }
  function hasPendingOwnStart() {
    for (const start of ownedStarts.values()) if (start.pending) return true;
    return false;
  }
  function registerOwnedStart(kind) {
    const start = {
      request_id: makeRequestId(globalThis.crypto),
      kind,
      epoch: nextStartEpoch(),
      pending: true,
      chapter_id: "",
      prepare_seen: false,
      utterance_id: "",
    };
    ownedStarts.set(start.request_id, start);
    if (kind === "prepare") startPrepareHeartbeat();
    return start;
  }
  function retireOwnedStart(start) {
    if (!start) return;
    ownedStarts.delete(start.request_id);
    let hasPrepare = false;
    for (const item of ownedStarts.values()) if (item.kind === "prepare") { hasPrepare = true; break; }
    if (!hasPrepare) stopPrepareHeartbeat();
  }
  function takeOwnedStartsForStop() {
    nextStartEpoch();
    const owned = Array.from(ownedStarts.values());
    for (const start of owned) retireOwnedStart(start);
    return owned;
  }
  function retireOwnedByUtterance(utteranceId) {
    const id = String(utteranceId || "");
    if (!id) return;
    for (const start of Array.from(ownedStarts.values())) {
      if ((start.kind === "speak" || start.kind === "replay") && start.utterance_id === id) retireOwnedStart(start);
    }
  }
  function retireIdleOwnedStarts() {
    for (const start of Array.from(ownedStarts.values())) {
      if (!start.pending && start.kind !== "prepare") retireOwnedStart(start);
    }
  }
  function settlePrepareStarts(chapters) {
    const list = Array.isArray(chapters) ? chapters : [];
    for (const start of Array.from(ownedStarts.values())) {
      if (start.kind !== "prepare" || start.pending || !start.chapter_id) continue;
      const item = list.find((chapter) => chapter && String(chapter.chapter_id || "") === start.chapter_id);
      if (item) {
        start.prepare_seen = true;
        const state = String(item.state || "");
        if (state !== "queued" && state !== "rendering") retireOwnedStart(start);
      } else if (start.prepare_seen) {
        retireOwnedStart(start);
      }
    }
  }
  function stopPrepareHeartbeat() {
    if (prepareHeartbeatTimer !== null) {
      clearInterval(prepareHeartbeatTimer);
      prepareHeartbeatTimer = null;
    }
  }
  function startPrepareHeartbeat() {
    if (prepareHeartbeatTimer !== null) return;
    // Keeps the server-side prepare lease alive independently of the selected mode.
    prepareHeartbeatTimer = setInterval(() => {
      let live = false;
      for (const start of ownedStarts.values()) if (start.kind === "prepare") { live = true; break; }
      if (!live) { stopPrepareHeartbeat(); return; }
      if (!TOKEN || ui.shutdown) return;
      refreshChapters(true);
    }, PREPARE_HEARTBEAT_MS);
  }
  async function stopOwnedStarts(owned) {
    let failure = null;
    try {
      for (const start of owned) await api("/api/stop", { request_id: start.request_id });
    } catch (err) {
      if (err && err.status === 403) { handleAuthExpired(); return; }
      failure = err;
    }
    if (failure) showError(failure.message);
    await refreshState();
  }

  // ---------- authentication (server mode) ----------
  function showAuthGate(message) {
    ui.polling = false;
    clearTimeout(ui.pollTimer);
    ui.localError = "";
    ui.pronEntries = [];
    ui.pronLoaded = false;
    ui.pronLoading = false;
    ui.pronLoadFailed = false;
    ui.pronSig = "";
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
    try { localStorage.removeItem(TOKEN_KEY); } catch (err) { /* storage may be blocked */ }
    nextStartEpoch();
    ownedStarts.clear();
    stopPrepareHeartbeat();
    stopLocalPlayback(false);
    stopFilePlayback();
    ui.audiobooks = [];
    ui.selectedAudiobookId = null;
    ui.audiobookDrafts = {};
    ui.audiobookListSig = "";
    ui.audiobookChaptersSig = "";
    ui.audiobookImporting = false;
    ui.audiobookBusy = false;
    showAuthGate("Ungültiges oder abgelaufenes Zugriffstoken. Bitte erneut eingeben.");
  }
  $("authForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const value = $("authToken").value.trim();
    if (!value) return;
    TOKEN = value;
    try {
      const snap = await api("/api/state");
      try { localStorage.setItem(TOKEN_KEY, TOKEN); } catch (err) { /* storage may be blocked; keep in-memory token */ }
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
    if (snap.state === "idle") retireIdleOwnedStarts();
    if (playerAction === "stop") {
      stopLocalPlayback(false);
    } else if (playerAction === "sync-pause") {
      syncPlayerPaused(!!snap.paused);
    }
    // error banner (local UI error or server error / voice library read failure)
    renderErrorBanner();
    if (!ui.selectedModelId || !snap.models.some((m) => m.id === ui.selectedModelId)) {
      ui.selectedModelId = snap.active_model
        || (snap.models.find((m) => m.installed && !modelIsOther(m))
          || snap.models.find((m) => !modelIsOther(m)) || snap.models[0] || {}).id || null;
    }
    renderHeader();
    renderModels();
    renderSelectedModel();
    renderActive();
    renderControls(snap);
    renderTransport(snap);
    renderStudio(snap);
    renderPronunciation(snap);
    renderThermal();
    renderAudiobook(snap);
    renderTemperatureSettings(snap);
    setStatus(snap.status_message || "");
    maybeRefreshChapters();
    if (ui.tab === "files" && !ui.filesLoaded && !ui.filesLoading) loadFiles();
    if (ui.tab === "pronunciation" && !ui.pronLoaded && !ui.pronLoading && !ui.pronLoadFailed) loadPronunciation();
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

  // ---------- global host thermal status and settings ----------
  function snapshotTemperatureLimit(snap = ui.snapshot) {
    const settingsValue = temperatureValue(snap && snap.settings && snap.settings.temperature_limit);
    if (settingsValue !== null) return settingsValue;
    const thermalLimit = temperatureValue(snap && snap.thermal && snap.thermal.limit);
    return thermalLimit !== null ? thermalLimit : TEMPERATURE_LIMIT_DEFAULT;
  }
  function temperatureNumberText(value) {
    const text = formatTemperature(value, UI_LANG);
    return text === "–" ? "–" : text.slice(0, -3).trim();
  }
  function globalWorkLabel(snap = ui.snapshot) {
    if (!snap) return "";
    if (snap.state === "playing" || snap.state === "loading") return t("thermal.generating");
    const jobs = Array.isArray(snap.audiobooks) ? snap.audiobooks : [];
    if (jobs.some((job) => job && (job.state === "generating" || job.state === "exporting"))) return t("thermal.generating");
    if (jobs.some((job) => job && job.state === "queued")) return t("audiobook.state.queued");
    return "";
  }
  function thermalDisplay(snap = ui.snapshot) {
    const info = thermalBlocking(snap && snap.thermal);
    if (!info.present) return null;
    const readings = info.readings;
    const cpuText = `${t("thermal.labelCpu")} ${formatTemperature(readings.cpu, UI_LANG)}`;
    const gpuTexts = readings.gpus.length
      ? readings.gpus.map((gpu) => {
        const label = readings.gpus.length > 1 ? `${t("thermal.labelGpu")} ${gpu.id}` : t("thermal.labelGpu");
        return `${label} ${formatTemperature(gpu.temp, UI_LANG)}`;
      })
      : [`${t("thermal.labelGpu")} ${formatTemperature(null, UI_LANG)}`];
    const limit = snapshotTemperatureLimit(snap);
    const resume = limit - TEMPERATURE_RESUME_DROP;
    let stateLabel = "";
    let tone = "ok";
    if (info.kind === "paused") {
      stateLabel = translateMessage(info.reason) || t("thermal.paused");
      tone = "warn";
    } else if (info.kind === "cooldown") {
      stateLabel = translateMessage(info.reason) || t("thermal.cooldown");
      tone = "warn";
    } else if (info.kind === "sensor_error") {
      stateLabel = translateMessage(info.reason) || t("thermal.sensorError");
      tone = "danger";
    } else if (info.kind === "disabled") {
      stateLabel = t("thermal.disabled");
      tone = "warn";
    }
    return {
      readings, cpuText, gpuTexts, gpusText: gpuTexts.join(" · "),
      stateLabel, tone, kind: info.kind, limit, resume,
      stateText: stateLabel || t("thermal.ok"),
    };
  }
  function renderThermal() {
    const pill = $("thermalPill");
    const text = $("thermalText");
    if (!pill || !text) return;
    const view = thermalDisplay();
    if (!view) {
      pill.hidden = true;
      return;
    }
    pill.hidden = false;
    pill.classList.toggle("ok", view.tone === "ok");
    pill.classList.toggle("warn", view.tone === "warn");
    pill.classList.toggle("danger", view.tone === "danger");
    const parts = [];
    if (view.kind === "disabled") {
      parts.push(view.stateLabel);
    } else {
      if (view.stateLabel) parts.push(view.stateLabel);
      else {
        const work = globalWorkLabel();
        if (work) parts.push(work);
      }
      parts.push(view.cpuText, ...view.gpuTexts);
    }
    text.textContent = parts.join(" · ");
    pill.title = view.kind === "disabled" ? t("thermal.disabledTooltip") : t("thermal.tooltip", {
      state: view.stateText,
      limit: temperatureNumberText(view.limit),
      resume: temperatureNumberText(view.resume),
    });
  }
  function showTemperatureError(message) {
    const node = $("temperatureError");
    if (!node) return;
    node.hidden = !message;
    node.textContent = message || "";
  }
  function showThermalMonitoringError(message) {
    const node = $("thermalMonitoringError");
    if (!node) return;
    node.hidden = !message;
    node.textContent = message || "";
  }
  function renderTemperatureSettings(snap = ui.snapshot) {
    const input = $("temperatureLimitInput");
    if (!input) return;
    input.min = String(TEMPERATURE_LIMIT_MIN);
    input.max = String(TEMPERATURE_LIMIT_MAX);
    const toggle = $("thermalMonitoringToggle");
    if (toggle) {
      toggle.checked = !(snap && snap.settings && snap.settings.thermal_monitoring === false);
    }
    const persisted = snapshotTemperatureLimit(snap);
    if (ui.temperatureHold !== null && Math.abs(Number(ui.temperatureHold) - persisted) < 0.001) ui.temperatureHold = null;
    const shown = ui.temperatureHold !== null ? ui.temperatureHold : persisted;
    if (document.activeElement !== input) input.value = String(shown);
    const hint = $("temperatureLimitHint");
    if (hint) hint.textContent = t("settings.temperatureRange");
    const details = $("thermalDetails");
    if (details) {
      const view = thermalDisplay(snap);
      if (view && view.kind === "disabled") details.textContent = t("thermal.detailsDisabled");
      else details.textContent = view ? t("thermal.details", {
        state: view.stateText,
        cpu: formatTemperature(view.readings.cpu, UI_LANG),
        gpus: view.gpusText,
        limit: temperatureNumberText(view.limit),
        resume: temperatureNumberText(view.resume),
      }) : "";
    }
  }
  function openThermalDisableDialog() {
    const dialog = $("thermalDisableDialog");
    if (!dialog) return;
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
  }
  function closeThermalDisableDialog() {
    const dialog = $("thermalDisableDialog");
    if (!dialog) return;
    if (typeof dialog.close === "function") {
      if (dialog.open) dialog.close();
    } else {
      dialog.removeAttribute("open");
    }
  }
  async function saveThermalMonitoring(enabled) {
    showThermalMonitoringError("");
    let authExpired = false;
    try {
      const response = await api("/api/settings", { thermal_monitoring: !!enabled });
      if (ui.snapshot && ui.snapshot.settings && response && response.settings
          && response.settings.thermal_monitoring !== undefined) {
        ui.snapshot.settings.thermal_monitoring = !!response.settings.thermal_monitoring;
      }
      showToast(t(enabled ? "settings.thermalEnabledToast" : "settings.thermalDisabledToast"));
    } catch (err) {
      if (err && err.status === 403) {
        authExpired = true;
        handleAuthExpired();
      } else {
        showThermalMonitoringError(err && err.message ? err.message : t("settings.thermalToggleFailed"));
      }
    } finally {
      if (!authExpired) {
        await refreshState();
        renderTemperatureSettings(ui.snapshot);
      }
    }
  }
  async function saveTemperatureLimit(raw) {
    const parsed = validateTemperatureLimit(raw);
    if (!parsed.ok) {
      showTemperatureError(t("settings.temperatureInvalid"));
      return;
    }
    showTemperatureError("");
    ui.temperatureHold = parsed.value;
    let authExpired = false;
    try {
      const response = await api("/api/settings", { temperature_limit: parsed.value });
      if (ui.snapshot && ui.snapshot.settings && response && response.settings
          && response.settings.temperature_limit !== undefined) {
        ui.snapshot.settings.temperature_limit = response.settings.temperature_limit;
      }
      showToast(t("settings.temperatureSaved", { value: parsed.value }));
    } catch (err) {
      if (err && err.status === 403) {
        authExpired = true;
        handleAuthExpired();
      } else {
        showTemperatureError(err && err.message ? err.message : t("settings.temperatureInvalid"));
      }
    } finally {
      ui.temperatureHold = null;
      if (!authExpired) {
        await refreshState();
        renderTemperatureSettings(ui.snapshot);
      }
    }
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
  function renderModels() {
    const snap = ui.snapshot;
    const query = ui.search.trim().toLowerCase();
    const visible = snap.models.filter((m) => modelMatches(m, ui.filter, query, snap));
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
    const sig = modelListSignature(visible);
    if (sig !== ui.modelListSig) {
      ui.modelListSig = sig;
      list.replaceChildren();
      if (!visible.length) {
        list.append(el("div", { class: "empty-state", text: t("library.empty") }));
      }
      for (const model of visible) {
        const caps = model.capabilities || {};
        const other = modelIsOther(model);
        const gpu = !!caps.gpu;
        const langLabels = modelLanguageLabels(model);
        const shownLangs = langLabels.length ? langLabels : (model.language_labels || []);
        const langs = shownLangs.length <= 2
          ? shownLangs.join(", ")
          : t("meta.languages", { count: shownLangs.length });
        const meta = other
          ? [t("meta.other"), formatBytes(model.size)]
          : [gpu ? "GPU" : "CPU", langs, formatBytes(model.size)];
        if (!other) {
          if (caps.voice_cloning) meta.push("Voice Cloning");
          else if (caps.voice_design) meta.push(t("meta.voiceDesign"));
          else if (caps.instruction_control) meta.push(t("meta.voiceStyle"));
        }
        const selected = model.id === ui.selectedModelId;
        list.append(el("button", {
          class: "model-item",
          type: "button",
          role: "option",
          "aria-selected": selected ? "true" : "false",
          dataset: { id: model.id, engine: model.engine, stateSig: modelStateSignature(model, activeTask) },
          title: `${modelName(model)} – ${modelDescription(model)}`,
          onclick: () => selectModel(model.id),
        }, [
          el("span", { class: "model-icon" }, [svgIcon(other ? ICONS.other : (gpu ? ICONS.gpu : ICONS.cpu))]),
          el("span", { class: "model-item-main" }, [
            el("span", { class: "model-name-row" }, [
              el("span", { class: "model-name", text: modelName(model) }),
              el("span", { class: "model-state" }, modelStateBadges(model, activeTask)),
            ]),
            el("span", { class: "model-sub", text: meta.join(" · ") }),
          ]),
        ]));
      }
      markSelectedModel(list, true);
    } else {
      markSelectedModel(list, selectionChanged);
    }
    syncModelStateBadges(list, visible, activeTask);
    for (const chip of document.querySelectorAll(".chip")) {
      chip.classList.toggle("active", chip.dataset.filter === ui.filter);
    }
  }

  function modelStateSignature(model, activeTask) {
    const partial = !model.installed && modelCleanupState(model).partial;
    const taskKind = activeTask && activeTask.model_id === model.id ? (activeTask.kind || "") : "";
    return JSON.stringify([!!model.active, !!model.installed, partial, taskKind]);
  }

  function modelStateBadges(model, activeTask) {
    const badges = [];
    if (model.active) badges.push(el("span", { class: "badge active", text: t("badge.active") }));
    if (model.installed) badges.push(el("span", { class: "badge installed", text: "✓", title: t("badge.installed"), "aria-label": t("badge.installed") }));
    else if (modelCleanupState(model).partial) badges.push(el("span", { class: "badge warn", text: "…", title: t("badge.partial"), "aria-label": t("badge.partial") }));
    if (activeTask && activeTask.model_id === model.id) {
      badges.push(el("span", { class: "badge warn", text: activeTask.kind === "download" ? t("badge.loading") : t("badge.verifying") }));
    }
    return badges;
  }

  function syncModelStateBadges(list, visible, activeTask) {
    const modelsById = new Map(visible.map((m) => [m.id, m]));
    for (const item of list.querySelectorAll(".model-item")) {
      const model = modelsById.get(item.dataset.id);
      if (!model) continue;
      const sig = modelStateSignature(model, activeTask);
      if (item.dataset.stateSig === sig) continue;
      item.dataset.stateSig = sig;
      const state = item.querySelector(".model-state");
      if (state) state.replaceChildren(...modelStateBadges(model, activeTask));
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
    const downloadBtn = $("downloadBtn");
    const activateBtn = $("activateBtn");
    const infoBtn = $("modelInfoBtn");
    const verifyBtn = $("verifyBtn");
    const deleteBtn = $("deleteBtn");
    const repairBtn = $("repairBtn");
    const taskBox = $("taskBox");
    const verifyNote = $("verifyNote");
    if (!model) {
      for (const b of [downloadBtn, activateBtn, infoBtn, verifyBtn, deleteBtn, repairBtn]) b.hidden = true;
      taskBox.hidden = !snap.task;
      verifyNote.hidden = true;
      return;
    }
    infoBtn.hidden = false;
    infoBtn.disabled = false;

    const idle = snap.state === "idle";
    const taskActive = !!snap.task_active || !!snap.task;
    const other = modelIsOther(model);
    downloadBtn.hidden = !!model.installed;
    downloadBtn.disabled = !!model.installed || taskActive || !!snap.task;
    activateBtn.hidden = !model.installed || other;
    const activeLoaded = !!model.active && !!model.loaded;
    activateBtn.disabled = other || activeLoaded || !idle || taskActive;
    activateBtn.textContent = activeLoaded ? t("model.activeBtn") : (model.active ? t("model.loadBtn") : t("model.activate"));
    verifyBtn.hidden = !model.installed;
    verifyBtn.disabled = !model.installed || taskActive;
    const cleanup = modelCleanupState(model);
    deleteBtn.hidden = !cleanup.visible;
    deleteBtn.disabled = !cleanup.visible || !!model.active || !idle || taskActive;
    deleteBtn.textContent = cleanup.partial ? t("model.cleanup") : t("model.delete");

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

  function fillModelInfo(model) {
    const body = $("modelInfoBody");
    const title = $("modelInfoTitle");
    if (!body || !title || !model) return;
    const snap = ui.snapshot;
    const detailSig = modelDetailSignature(model, snap, UI_LANG);
    if (detailSig === ui.modelInfoSig) return;
    ui.modelInfoSig = detailSig;
    title.textContent = modelName(model);
    const caps = model.capabilities || {};
    const features = [];
    if (modelIsOther(model)) {
      features.push(t("feat.other"));
    } else {
      features.push(caps.gpu ? t("feat.gpu") : t("feat.cpu"));
      features.push(caps.streaming === "chunked" ? t("feat.chunked") : t("feat.sentence"));
      if (caps.speed_control) features.push(t("feat.speed"));
      if (caps.voice_cloning) features.push(t("feat.cloning"));
      if (caps.voice_design) features.push(t("feat.design"));
      if (caps.instruction_control) features.push(t("feat.style"));
    }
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
    body.replaceChildren(
      el("p", { class: "detail-desc", text: modelDescription(model) }),
      dl,
    );
  }

  function openModelInfo() {
    const model = selectedModel();
    const dialog = $("modelInfoDialog");
    if (!model || !dialog) return;
    fillModelInfo(model);
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
  }

  function closeModelInfo() {
    const dialog = $("modelInfoDialog");
    if (!dialog) return;
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  }

  // ---------- active model / now card ----------
  function renderActive() {
    const snap = ui.snapshot;
    const model = activeModel();
    const select = $("activeModelSelect");
    if (select) {
      const installed = (snap.models || []).filter((m) => m.installed && !modelIsOther(m));
      const optSig = JSON.stringify([UI_LANG, installed.map((m) => [m.id, modelName(m)])]);
      if (optSig !== ui.activeSelectSig) {
        ui.activeSelectSig = optSig;
        select.replaceChildren(
          el("option", { value: "", text: t("reader.noModel") }),
          ...installed.map((m) => el("option", { value: m.id, text: modelName(m) })),
        );
      }
      select.value = snap.loaded_model || "";
      select.disabled = snap.state !== "idle" || !!snap.task_active || !!snap.task || !installed.length;
    }
    const loadedModel = snap.loaded_model ? (snap.models || []).find((m) => m.id === snap.loaded_model) : null;
    const badge = $("engineBadge");
    if (loadedModel) {
      badge.hidden = false;
      const gpuEngine = loadedModel.engine === "qwen" || loadedModel.engine === "omnivoice";
      badge.textContent = loadedModel.engine === "qwen" ? "Qwen3-TTS · GPU"
        : loadedModel.engine === "omnivoice" ? "OmniVoice · GPU" : "Piper · CPU";
      badge.className = `badge ${gpuEngine ? "gpu" : "cpu"}`;
    } else {
      badge.hidden = true;
      badge.textContent = "";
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

  async function onActiveModelChange() {
    const select = $("activeModelSelect");
    const modelId = select ? select.value : "";
    if (!modelId) return;
    const snap = ui.snapshot;
    const model = snap && (snap.models || []).find((m) => m.id === modelId);
    if (!snap || !model || modelIsOther(model) || !model.installed || snap.state !== "idle" || snap.task_active || snap.task) {
      renderActive();
      return;
    }
    select.disabled = true;
    const result = await action("/api/models/activate", { model_id: modelId });
    if (result) showToast(t("model.loadingToast", { name: modelName(model) }));
    else await refreshState();
    renderActive();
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
    const selectedLanguage = (snap.selection && snap.selection.language) || ui.language || "";
    const voicesSig = info ? voicesSignature(info, selectedLanguage) : "";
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
      // Sync the shared voice description without overwriting local typing.
      if ((sel.instruct || "") !== ui.instruct && document.activeElement !== $("instructInput")) {
        ui.instruct = sel.instruct || "";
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

  async function loadPronunciation() {
    if (!TOKEN || ui.shutdown || ui.pronLoading) return;
    ui.pronLoading = true;
    ui.pronLoadFailed = false;
    ui.pronSig = "";
    if (ui.snapshot) renderPronunciation(ui.snapshot);
    try {
      const result = await api("/api/pronunciation");
      ui.pronEntries = Array.isArray(result && result.pronunciation) ? result.pronunciation : [];
      ui.pronLoaded = true;
    } catch (err) {
      if (err && err.status === 403) { handleAuthExpired(); return; }
      ui.pronEntries = [];
      ui.pronLoaded = false;
      ui.pronLoadFailed = true;
      showError(err && err.message ? err.message : String(err));
    } finally {
      ui.pronLoading = false;
      ui.pronSig = "";
      if (ui.snapshot) renderPronunciation(ui.snapshot);
    }
  }

  function applyPronunciationResult(result) {
    if (result && Array.isArray(result.pronunciation)) {
      ui.pronEntries = result.pronunciation;
      ui.pronLoaded = true;
      ui.pronLoadFailed = false;
      ui.pronSig = "";
      if (ui.snapshot) renderPronunciation(ui.snapshot);
      return;
    }
    loadPronunciation();
  }

  function renderPronunciation(snap) {
    const list = $("pronList");
    if (!list) return;
    const entries = ui.pronEntries || [];
    const importBtn = $("pronImportBtn");
    if (importBtn) importBtn.disabled = !ui.pronLoaded || ui.pronLoading;
    const canPlay = snap.state === "idle" && !!snap.active_model;
    const sig = JSON.stringify([UI_LANG, canPlay, ui.pronLoaded, ui.pronLoading, ui.pronLoadFailed,
      entries.map((e) => [e.id, e.word, e.replacement, !!e.case_sensitive])]);
    if (sig === ui.pronSig) return;
    ui.pronSig = sig;
    const hint = $("pronHint");
    if (hint) hint.textContent = ui.pronLoaded && entries.length ? t("pron.savedCount", { count: entries.length }) : "";
    list.replaceChildren();
    if (!ui.pronLoaded) {
      list.append(el("p", { class: "small muted", text: t(ui.pronLoadFailed ? "pron.loadFailed" : "pron.loading") }));
      return;
    }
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
    if (file.size > MAX_CLONE_IMPORT_BYTES) { showError(t("clone.importTooLarge")); return; }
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
    if (ui.tab === "files" && tab !== "files") stopFilePlayback();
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
    if (tab === "settings") {
      $("uiLangSelect").value = UI_LANG;
      renderTemperatureSettings(ui.snapshot);
    }
    if (tab === "audiobook" && ui.snapshot) renderAudiobook(ui.snapshot);
    if (tab === "files") loadFiles();
    if (tab === "pronunciation") loadPronunciation();
  }

  function setUiLanguage(lang) {
    UI_LANG = lang === "de" ? "de" : "en";
    try { localStorage.setItem(LANG_KEY, UI_LANG); } catch (err) { /* ignore */ }
    applyI18n();
    $("uiLangSelect").value = UI_LANG;
    populateDesignSelects();
    if (ui.snapshot) {
      ui.modelListSig = "";
      ui.modelInfoSig = "";
      ui.activeSelectSig = "";
      ui.cloneSig = "";
      ui.designSig = "";
      ui.voicesSig = "";
      ui.advancedSig = "";
      ui.audiobookListSig = "";
      ui.audiobookChaptersSig = "";
      ui.audiobookModelSig = "";
      ui.audiobookLanguageSig = "";
      ui.audiobookVoiceSig = "";
      ui.audiobookSeedSig = "";
      ui.activeModelRendered = null;
      showTemperatureError("");
      showThermalMonitoringError("");
      setAudiobookStartError("");
      renderHeader();
      renderModels();
      renderSelectedModel();
      renderActive();
      renderControls(ui.snapshot);
      renderTransport(ui.snapshot);
      renderStudio(ui.snapshot);
      renderPronunciation(ui.snapshot);
      renderThermal();
      renderAudiobook(ui.snapshot);
      renderTemperatureSettings(ui.snapshot);
      setStatus(ui.snapshot.status_message || "");
      updateInstructExampleState(ui.snapshot.state === "idle");
      renderFiles();
    } else {
      renderPauseSummary();
      renderFiles();
      renderThermal();
      renderTemperatureSettings(ui.snapshot);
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
    // Suppress stale highlighting when the document changed after the utterance snapshot.
    const current = $("textInput").value;
    if (current !== st.highlightFull) { clearSentenceHighlight(); return; }
    const full = st.highlightFull;
    const hr = highlightRange(full, meta, full, st.highlightBase);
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
      if (chosen.clear || !chosen.meta) clearSentenceHighlight();
      else showSentenceHighlight(st, chosen.meta);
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

  // Local-only timing log (no source text, bounded, never persisted). Disabled by default;
  // opt in from the console/loopback driver with window.realttsEnableDiagnostics(true).
  const playbackEvents = [];
  let playbackDiagnosticsEnabled = false;
  function recordPlaybackEvent(type, utteranceId = "", extra = null) {
    if (!playbackDiagnosticsEnabled) return;
    const now = typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();
    const entry = { type, utterance_id: String(utteranceId || ""), wall_ms: Math.round(now * 10) / 10 };
    if (extra && typeof extra === "object") {
      for (const key of [
        "elapsed_ms", "at", "ctx", "silence", "source", "mode", "latency",
        "start_at", "gap_seconds", "gaps", "gap_total", "wall_estimate_ms",
      ]) {
        if (extra[key] !== undefined) entry[key] = extra[key];
      }
    }
    playbackEvents.push(entry);
    if (playbackEvents.length > 400) playbackEvents.splice(0, playbackEvents.length - 400);
  }
  window.realttsEnableDiagnostics = (enabled) => {
    playbackDiagnosticsEnabled = enabled === true;
    if (!playbackDiagnosticsEnabled) playbackEvents.length = 0;
    return playbackDiagnosticsEnabled;
  };
  window.realttsPlaybackEvents = () => playbackEvents.map((entry) => ({ ...entry }));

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
    retireOwnedByUtterance(st.id);
    if (player.current === st) clearFinishedPlayer(st);
    await refreshState();
  }

  function startClientPlayback(utteranceId, highlight = true, options = {}) {
    stopLocalPlayback(false);
    const ctx = ensureAudio();
    if (ctx.state === "suspended") ctx.resume().catch(() => {});
    const engine = activeInfo()?.engine;
    const plan = startupPlan({
      engine,
      prebuffer: ui.prebuffer,
      bufferSeconds: ui.bufferSeconds,
    });
    const highlightFull = options.highlightFull !== undefined
      ? String(options.highlightFull) : (ui.spokenFullText || $("textInput").value);
    const highlightBase = options.highlightBase !== undefined
      ? Math.max(0, Math.trunc(Number(options.highlightBase) || 0))
      : Math.max(0, Math.trunc(Number(ui.spokenBase) || 0));
    const st = {
      id: utteranceId,
      lastSeq: 0,
      lastScheduledSeq: 0,
      nextTime: 0,
      prevScheduledEnd: null,
      // Keep enough audio scheduled ahead so the next sentence is ready before the current one ends.
      leadLimit: plan.leadLimit,
      // Optional pre-roll: wait until the configured playback buffer is ready before the first sound.
      preBufferTarget: plan.preBufferTarget,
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
      highlightFull,
      highlightBase,
      highlightTimer: null,
      gaps: 0,
      gapSeconds: 0,
      requestStartedAt: Number(options.requestStartedAt) || performance.now(),
      firstPcmLogged: false,
      firstOutputEstimated: false,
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

  function schedulePlayerBuffer(st, buffer, meta = null, seq = null) {
    const ctx = player.ctx;
    if (!ctx || player.current !== st || st.aborted) return;
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(player.gain);
    const silence = !!(meta && meta.silence);
    const startAt = Math.max(ctx.currentTime + 0.06, st.nextTime || 0);
    if (st.prevScheduledEnd !== null) {
      const gap = scheduleGap(st.prevScheduledEnd, startAt, silence);
      if (gap > 0) {
        st.gaps = (Number(st.gaps) || 0) + 1;
        st.gapSeconds = (Number(st.gapSeconds) || 0) + gap;
        recordPlaybackEvent("gap", st.id, {
          gap_seconds: gap, gaps: st.gaps, gap_total: st.gapSeconds,
          at: startAt, ctx: ctx.currentTime,
        });
      }
    }
    st.nextTime = startAt + buffer.duration;
    st.prevScheduledEnd = st.nextTime;
    if (seq !== null && seq !== undefined) st.lastScheduledSeq = Number(seq) || 0;
    recordPlaybackEvent("scheduled_start", st.id, { at: startAt, ctx: ctx.currentTime, silence });
    if (!st.firstOutputEstimated) {
      st.firstOutputEstimated = true;
      const outputLatency = Number(ctx.outputLatency);
      const baseLatency = Number(ctx.baseLatency);
      const latency = Number.isFinite(outputLatency) && outputLatency > 0
        ? outputLatency
        : (Number.isFinite(baseLatency) && baseLatency > 0 ? baseLatency : 0);
      const lead = Math.max(0, startAt - ctx.currentTime);
      const wallEstimate = (typeof performance !== "undefined" && performance.now ? performance.now() : Date.now())
        + (lead + latency) * 1000;
      recordPlaybackEvent("first_output_estimate", st.id, {
        at: startAt + latency,
        ctx: ctx.currentTime,
        start_at: startAt,
        latency,
        wall_estimate_ms: Math.round(wallEstimate * 10) / 10,
      });
    }
    if (silence) {
      st.highlightEvents.push({ time: startAt, meta: null, clear: true });
    } else {
      if (meta && typeof meta.index === "number" && meta.index !== st.lastScheduledSegment) {
        st.lastScheduledSegment = meta.index;
        st.highlightEvents.push({ time: startAt, meta });
      }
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
    for (const item of pending) schedulePlayerBuffer(st, item.buffer, item.meta || null, item.seq ?? null);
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
          recordPlaybackEvent("scheduled_end", st.id, {
            at: st.nextTime || 0, ctx: ctx ? ctx.currentTime : 0,
          });
          st.awaitEnd = true;
          if (decision.finishNow) finishClientPlayback(st);
          return; // the last scheduled source reports the real playback end
        }
        st.lastSeq = res.seq;
        const samples = decodePcmBase64(res.pcm);
        if (!samples.length) continue;
        if (!player.ctx) return;
        if (!st.firstPcmLogged) {
          st.firstPcmLogged = true;
          recordPlaybackEvent("first_pcm", st.id, {
            elapsed_ms: Math.max(0, performance.now() - st.requestStartedAt),
          });
        }
        const buffer = player.ctx.createBuffer(1, samples.length, res.sample_rate || 24000);
        buffer.getChannelData(0).set(samples);
        const bufDecision = audioBufferDecision(st, buffer.duration);
        if (bufDecision.ignore) return;
        if (bufDecision.queue) {
          st.pendingBuffers.push({ buffer, meta: res.segment || null, seq: res.seq });
          st.bufferedSeconds += buffer.duration;
          if (!bufDecision.flush) continue;
          flushPrebuffer(st);
        } else {
          schedulePlayerBuffer(st, buffer, res.segment || null, res.seq);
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

  // ---------- reading pauses, advanced generation ----------
  function syncPauseInputs() {
    for (const [id, key] of [["pauseSentence", "sentence"], ["pauseLine", "line"], ["pauseParagraph", "paragraph"]]) {
      const input = $(id);
      if (input && document.activeElement !== input) input.value = String(ui.pauses[key] ?? 0);
    }
  }

  function showPauseError(show) {
    const node = $("pauseError");
    if (!node) return;
    node.hidden = !show;
    node.textContent = show ? t("error.pauseInvalid") : "";
  }

  function readPausesFromInputs() {
    const values = {};
    for (const [id, key] of [["pauseSentence", "sentence"], ["pauseLine", "line"], ["pauseParagraph", "paragraph"]]) {
      const input = $(id);
      const raw = input ? input.value : "";
      values[key] = raw === "" ? 0 : parsePauseMillis(raw);
      if (values[key] === null) return null;
    }
    return parsePauses(values);
  }

  function updatePausesFromInputs(persist = true) {
    const pauses = readPausesFromInputs();
    if (!pauses) {
      showPauseError(true);
      renderPauseSummary(null);
      return null;
    }
    showPauseError(false);
    ui.pauses = pauses;
    if (persist) {
      try {
        const serialized = serializePauseSettings(pauses);
        if (serialized) localStorage.setItem(PAUSE_KEY, serialized);
      } catch (err) { /* storage may be blocked */ }
    }
    renderPauseSummary();
    return pauses;
  }

  function renderPauseSummary(pauses = ui.pauses) {
    const node = $("pauseSummary");
    if (!node) return;
    if (!pauses) { node.textContent = t("error.pauseInvalid"); return; }
    const parsed = parsePauses(pauses) || { sentence: 0, line: 0, paragraph: 0 };
    node.textContent = t("editor.pauseSummary", {
      sentence: parsed.sentence, line: parsed.line, paragraph: parsed.paragraph,
    });
  }

  function setPauseInputs(pauses) {
    const parsed = parsePauses(pauses) || { sentence: 0, line: 0, paragraph: 0 };
    ui.pauses = parsed;
    for (const [id, key] of [["pauseSentence", "sentence"], ["pauseLine", "line"], ["pauseParagraph", "paragraph"]]) {
      const input = $(id);
      if (input) input.value = String(parsed[key]);
    }
    try {
      const serialized = serializePauseSettings(parsed);
      if (serialized) localStorage.setItem(PAUSE_KEY, serialized);
    } catch (err) { /* ignore */ }
    showPauseError(false);
    renderPauseSummary();
  }

  function currentModelId() { return (ui.snapshot && ui.snapshot.loaded_model) || null; }
  function currentGenerationCaps() {
    const modelId = currentModelId();
    return modelId ? generationCapabilitiesFor(ui.snapshot, modelId) : {};
  }
  function parseSeedInput(raw) {
    const text = String(raw ?? "").trim();
    if (!/^-?\d+$/.test(text)) return null;
    const value = Number(text);
    return Number.isSafeInteger(value) ? value : null;
  }

  function currentGeneration() {
    const modelId = currentModelId();
    const caps = currentGenerationCaps();
    const controls = visibleAdvancedControls(caps);
    const seedControl = controls.find((control) => control.id === "seed");
    if (!modelId || !seedControl) return { ok: true, generation: {} };
    const raw = String(ui.advancedSeedByModel[modelId] ?? "").trim();
    if (raw === "") return { ok: true, generation: {} };
    const seed = parseSeedInput(raw);
    if (seed === null) {
      return { ok: false, message: t("error.seedInvalid", { min: seedControl.min, max: seedControl.max }) };
    }
    const result = validateGeneration({ seed }, caps);
    if (!result.ok) {
      return {
        ok: false,
        message: result.error === "range"
          ? t("error.seedInvalid", { min: seedControl.min, max: seedControl.max })
          : t("error.seedUnsupported"),
      };
    }
    return { ok: true, generation: result.generation };
  }

  function updateAdvancedEffective(controls, caps, modelId) {
    const node = $("advancedEffective");
    if (!node) return;
    const seedControl = controls.find((control) => control.id === "seed");
    if (!seedControl) { node.textContent = ""; return; }
    const raw = String(ui.advancedSeedByModel[modelId] ?? "").trim();
    if (raw === "") { node.textContent = t("advanced.seedEffectiveDefault"); return; }
    const seed = parseSeedInput(raw);
    if (seed === null) {
      node.textContent = t("error.seedInvalid", { min: seedControl.min, max: seedControl.max });
      return;
    }
    const result = validateGeneration({ seed }, caps);
    if (!result.ok) {
      node.textContent = result.error === "range"
        ? t("error.seedInvalid", { min: seedControl.min, max: seedControl.max })
        : t("error.seedUnsupported");
      return;
    }
    node.textContent = t("advanced.seedEffective", { seed: result.generation.seed });
  }

  function renderAdvancedPanel() {
    const panel = $("advancedPanel");
    const host = $("advancedControls");
    if (!panel || !host) return;
    const loadedId = (ui.snapshot && ui.snapshot.loaded_model) || null;
    const caps = loadedId ? generationCapabilitiesFor(ui.snapshot, loadedId) : {};
    const controls = loadedId ? visibleAdvancedControls(caps) : [];
    const modelId = loadedId;
    if (!controls.length) {
      panel.hidden = true;
      host.replaceChildren();
      if (modelId) delete ui.advancedSeedByModel[modelId];
      const effective = $("advancedEffective");
      if (effective) effective.textContent = "";
      ui.advancedSig = "";
      return;
    }
    panel.hidden = false;
    const sig = JSON.stringify([modelId, controls, UI_LANG]);
    if (sig === ui.advancedSig) {
      updateAdvancedEffective(controls, caps, modelId);
      return;
    }
    ui.advancedSig = sig;
    const seedControl = controls.find((control) => control.id === "seed");
    const stored = String(ui.advancedSeedByModel[modelId] ?? "");
    host.replaceChildren();
    const input = el("input", {
      id: "advancedSeed", type: "number", min: String(seedControl.min), max: String(seedControl.max), step: "1",
      value: stored, placeholder: t("advanced.seedPlaceholder"), "aria-label": t("advanced.seed"),
    });
    input.addEventListener("input", () => {
      ui.advancedSeedByModel[modelId] = input.value;
      updateAdvancedEffective(controls, caps, modelId);
    });
    host.append(el("div", { class: "field" }, [
      el("label", { for: "advancedSeed", text: t("advanced.seed") }),
      input,
      el("p", { class: "small muted", text: t("advanced.seedRange", { min: seedControl.min, max: seedControl.max }) }),
    ]));
    updateAdvancedEffective(controls, caps, modelId);
  }

  // Captures validation and immutable per-utterance settings synchronously before any await.
  function collectSpeakSettings(options = {}) {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle") return { ok: false, silent: true };
    const info = activeInfo();
    if (!info) return { ok: false, error: t("error.noActiveModel") };
    const instr = info.instruction?.supported ? ($("instructInput").value || "").trim() : "";
    if (info.instruction?.required && !instr) {
      $("instructInput").focus();
      return { ok: false, error: "Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche weibliche Stimme, ruhig und klar.“" };
    }
    if (info.cloning && !(info.voices || []).length) {
      return { ok: false, error: "Keine Referenzstimme vorhanden. Bitte zuerst im Bereich Stimmklonung eine Audiodatei hochladen." };
    }
    let pauses;
    let generation = {};
    if (options.preview) {
      pauses = { sentence: 0, line: 0, paragraph: 0 };
    } else {
      pauses = readPausesFromInputs();
      if (!pauses) {
        showPauseError(true);
        return { ok: false, error: t("error.pauseInvalid") };
      }
      showPauseError(false);
      const gen = currentGeneration();
      if (!gen.ok) return { ok: false, error: gen.message };
      generation = gen.generation;
    }
    return {
      ok: true,
      info,
      snap,
      instruct: instr,
      pauses,
      generation,
      speed: Number($("speedSlider").value) / 100,
      volume: Number($("volumeSlider").value) / 100,
      model_id: String(snap.active_model || info.id || ""),
      voice_id: String(ui.voiceId || ""),
      language: String(ui.language || ""),
    };
  }

  // ---------- internal prepare completion polling and file refresh ----------
  async function refreshChapters(quiet = true) {
    if (!TOKEN || ui.shutdown) return;
    if (ui.chaptersRefreshing) { ui.chapterRefreshPending = true; return; }
    ui.chaptersRefreshing = true;
    ui.chapterRefreshPending = false;
    let filesChanged = false;
    try {
      const result = await api("/api/chapters");
      ui.chapters = Array.isArray(result && result.chapters) ? result.chapters : [];
      ui.chaptersAvailable = true;
      ui.chaptersLoaded = true;
      const liveIds = new Set();
      for (const chapter of ui.chapters) {
        const id = String((chapter && chapter.chapter_id) || "");
        if (!id) continue;
        liveIds.add(id);
        const state = String(chapter.state || "");
        if (state === "ready" && ui.chapterStates.get(id) !== "ready") filesChanged = true;
        if (state) ui.chapterStates.set(id, state);
      }
      for (const id of Array.from(ui.chapterStates.keys())) {
        if (!liveIds.has(id)) ui.chapterStates.delete(id);
      }
      settlePrepareStarts(ui.chapters);
    } catch (err) {
      if (err && err.status === 403) {
        handleAuthExpired();
      } else if (err && err.status === 404) {
        ui.chaptersAvailable = false;
        ui.chaptersLoaded = true;
      } else if (!quiet && err) {
        showError(err.message);
      }
    } finally {
      ui.chaptersRefreshing = false;
      if (filesChanged) loadFiles();
      if (ui.chapterRefreshPending && TOKEN && !ui.shutdown) {
        ui.chapterRefreshPending = false;
        refreshChapters(true);
      }
    }
  }

  function maybeRefreshChapters() {
    if (!TOKEN || ui.shutdown || ui.chaptersRefreshing) return;
    const busy = ui.chapters.some((chapter) => chapter && (chapter.state === "queued" || chapter.state === "rendering"));
    const need = ui.chapterRefreshPending || busy || !ui.chaptersLoaded;
    if (!need || (ui.chaptersAvailable === false && !ui.chapterRefreshPending)) return;
    ui.chapterRefreshPending = false;
    refreshChapters(true);
  }

  async function prepareChapter(suffix, options = {}) {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle" || ui.preparingChapter) return null;
    if (!suffix) { showError("Bitte zuerst einen Text zum Vorlesen eingeben."); return null; }
    if (suffix.text.length > MAX_TEXT_CHARS) { showError(TEXT_TOO_LONG_MESSAGE); return null; }
    const settings = collectSpeakSettings();
    if (!settings.ok) { if (settings.error) showError(settings.error); return null; }
    const start = registerOwnedStart("prepare");
    const payload = {
      text: suffix.text,
      origin: suffix.base,
      voice_id: settings.voice_id || null,
      instruct: settings.instruct,
      speed: settings.speed,
      volume: settings.volume,
      pauses_ms: settings.pauses,
      generation: settings.generation,
      request_id: start.request_id,
    };
    ui.preparingChapter = true;
    ui.preparingRequestId = start.request_id;
    renderTransport(snap);
    try {
      const result = await api("/api/prepare", payload);
      if (!startIsCurrent(start)) return null;
      if (!result || !result.chapter_id) {
        retireOwnedStart(start);
        showError(t("chapter.noId"));
        return null;
      }
      const id = String(result.chapter_id);
      start.pending = false;
      start.chapter_id = id;
      ui.chapterRefreshPending = true;
      showToast(options.toast || t("chapter.preparedToast"));
      loadFiles();
      await refreshChapters(true);
      return id;
    } catch (err) {
      if (!startIsCurrent(start)) return null;
      retireOwnedStart(start);
      if (err && err.status === 403) { handleAuthExpired(); return null; }
      showError(err.message);
      await refreshState();
      return null;
    } finally {
      if (ui.preparingRequestId === start.request_id) {
        ui.preparingChapter = false;
        ui.preparingRequestId = "";
      }
      if (ui.snapshot) renderTransport(ui.snapshot);
    }
  }

  async function onPrepareChapter() {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle" || hasPendingOwnStart()) return;
    const full = $("textInput").value;
    const suffix = selectionSuffix(full, 0);
    if (!suffix) { showError("Bitte zuerst einen Text zum Vorlesen eingeben."); return; }
    if (full.length > MAX_TEXT_CHARS || suffix.text.length > MAX_TEXT_CHARS) {
      showError(TEXT_TOO_LONG_MESSAGE);
      return;
    }
    await prepareChapter(suffix);
  }

  // ---------- persistent prepared files ----------
  function filePlayerTime() {
    const audio = filePlayer.audio;
    let duration = audio ? Number(audio.duration) : 0;
    if (!Number.isFinite(duration) || duration <= 0) duration = Number(filePlayer.duration) || 0;
    if (!Number.isFinite(duration) || duration < 0) duration = 0;
    let current = audio ? Number(audio.currentTime) : 0;
    if (!Number.isFinite(current) || current < 0) current = 0;
    if (duration > 0) current = Math.min(current, duration);
    return { current, duration };
  }

  function renderFilePlayer() {
    const title = $("filePlayerTitle");
    if (!title) return;
    const active = !!filePlayer.audio;
    title.textContent = active && filePlayer.title ? filePlayer.title : t("files.playerIdle");
    const pauseBtn = $("filePauseBtn");
    const stopBtn = $("fileStopBtn");
    if (pauseBtn) {
      const label = active && filePlayer.paused ? t("transport.resume") : t("transport.pause");
      pauseBtn.disabled = !active;
      pauseBtn.textContent = label;
      pauseBtn.setAttribute("aria-label", label);
      pauseBtn.title = label;
    }
    if (stopBtn) stopBtn.disabled = !active;
    const time = filePlayerTime();
    const seek = $("fileSeek");
    if (seek) {
      seek.disabled = !active;
      seek.max = String(time.duration > 0 ? time.duration : 0);
      // Do not move the thumb under the pointer while the user is dragging it.
      if (!filePlayer.dragging) seek.value = String(time.current);
      const nowText = formatMediaTime(time.current);
      const totalText = formatMediaTime(time.duration);
      seek.setAttribute("aria-valuetext", `${nowText} / ${totalText}`);
    }
    const currentTime = $("fileTimeCurrent");
    if (currentTime) currentTime.textContent = formatMediaTime(time.current);
    const totalTime = $("fileTimeTotal");
    if (totalTime) totalTime.textContent = formatMediaTime(time.duration);
    const volume = $("fileVolume");
    if (volume && document.activeElement !== volume) volume.value = String(Math.round(filePlayer.volume * 100));
    const volumeValue = $("fileVolumeValue");
    if (volumeValue) volumeValue.textContent = `${Math.round(filePlayer.volume * 100)} %`;
  }

  function stopFilePlayback() {
    filePlayer.token += 1;
    const audio = filePlayer.audio;
    filePlayer.audio = null;
    if (audio) {
      try {
        audio.onended = null; audio.onerror = null;
        audio.onloadedmetadata = null; audio.ondurationchange = null;
        audio.ontimeupdate = null; audio.onplay = null; audio.onpause = null;
      } catch (err) { /* ignore */ }
      try { audio.pause(); } catch (err) { /* ignore */ }
      try { audio.removeAttribute("src"); audio.load(); } catch (err) { /* ignore */ }
    }
    if (filePlayer.url) {
      filePlayer.url = "";
    }
    filePlayer.id = "";
    filePlayer.title = "";
    filePlayer.paused = false;
    filePlayer.duration = 0;
    filePlayer.dragging = false;
    renderFilePlayer();
  }

  function seekFilePlayback(value) {
    const audio = filePlayer.audio;
    if (!audio) return;
    const time = filePlayerTime();
    let target = Number(value);
    if (!Number.isFinite(target)) target = 0;
    target = Math.max(0, target);
    if (time.duration > 0) target = Math.min(target, time.duration);
    try { audio.currentTime = target; } catch (err) { /* ignore */ }
    renderFilePlayer();
  }

  function setFileVolume(percent) {
    let value = Number(percent);
    if (!Number.isFinite(value)) value = 100;
    value = Math.min(100, Math.max(0, Math.round(value)));
    filePlayer.volume = value / 100;
    if (filePlayer.audio) {
      try { filePlayer.audio.volume = filePlayer.volume; } catch (err) { /* ignore */ }
    }
    renderFilePlayer();
  }

  function toggleFilePause() {
    const audio = filePlayer.audio;
    if (!audio) return;
    const token = filePlayer.token;
    if (filePlayer.paused || audio.paused) {
      filePlayer.paused = false;
      renderFilePlayer();
      let result;
      try { result = audio.play(); } catch (err) { result = Promise.reject(err); }
      if (result && typeof result.catch === "function") {
        result.catch((err) => {
          if (filePlayer.audio !== audio || token !== filePlayer.token) return;
          if (err && err.name === "AbortError") return;
          stopFilePlayback();
          showError(t("error.playback", { error: (err && err.message) ? err.message : t("files.play") }));
        });
      }
    } else {
      try { audio.pause(); } catch (err) { /* ignore */ }
      filePlayer.paused = true;
      renderFilePlayer();
    }
  }

  function formatFileDate(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    try {
      return date.toLocaleString(UI_LANG === "de" ? "de-DE" : "en-US", { dateStyle: "medium", timeStyle: "short" });
    } catch (err) {
      return date.toISOString();
    }
  }

  function fileDownloadName(file) {
    return preparedFileName(file);
  }

  function fileAudioUrl(id, download = false) {
    const query = `id=${encodeURIComponent(String(id))}${download ? "&download=1" : ""}`;
    const token = TOKEN ? `&token=${encodeURIComponent(TOKEN)}` : "";
    return `/api/files/audio?${query}${token}`;
  }

  let m4bSupport = null;
  function browserSupportsM4b() {
    if (m4bSupport !== null) return m4bSupport;
    try {
      const probe = document.createElement("audio");
      m4bSupport = typeof probe.canPlayType === "function"
        && !!probe.canPlayType('audio/mp4; codecs="mp4a.40.2"');
    } catch (err) {
      m4bSupport = false;
    }
    return m4bSupport;
  }

  function renderFiles() {
    renderFilePlayer();
    const list = $("fileList");
    if (!list) return;
    list.replaceChildren();
    if (ui.filesLoading) {
      list.append(el("p", { class: "small muted", text: t("files.loading") }));
      return;
    }
    const files = Array.isArray(ui.files) ? ui.files : [];
    if (!files.length) {
      list.append(el("p", { class: "small muted", text: t("files.empty") }));
      return;
    }
    for (const file of files) {
      const id = String(file.id || "");
      if (!id) continue;
      const title = String(file.filename || file.title || t("files.unknownTitle"));
      const caps = fileCapabilities(file, browserSupportsM4b());
      const metaParts = [];
      if (caps.kind === "zip") metaParts.push(t("files.kindZip"));
      else if (caps.kind === "m4b") metaParts.push(t("files.kindM4b"));
      if (file.duration_seconds !== undefined && file.duration_seconds !== null) metaParts.push(formatSeconds(file.duration_seconds));
      if (file.size_bytes !== undefined && file.size_bytes !== null) metaParts.push(formatBytes(file.size_bytes));
      const dateText = formatFileDate(file.created_at);
      if (dateText) metaParts.push(dateText);
      const main = [el("div", { class: "file-title", text: title })];
      if (file.preview) main.push(el("div", { class: "file-preview small muted", text: String(file.preview) }));
      if (metaParts.length) main.push(el("div", { class: "file-meta small muted", text: metaParts.join(" · ") }));
      if (caps.note === "m4b_unsupported") {
        main.push(el("div", { class: "file-preview small muted", text: t("files.m4bUnsupported") }));
      } else if (caps.note === "zip") {
        main.push(el("div", { class: "file-preview small muted", text: t("files.zipNoPlay") }));
      }
      const actions = [];
      if (caps.playable) {
        actions.push(el("button", { class: "btn small", type: "button", text: t("files.play"), onclick: () => playFile(file) }));
      }
      actions.push(el("button", { class: "btn small", type: "button", text: t("files.download"), onclick: () => downloadFile(file) }));
      actions.push(el("button", { class: "btn small ghost danger", type: "button", text: t("files.delete"), onclick: () => deleteFile(file) }));
      list.append(el("div", { class: "file-item", dataset: { id, kind: caps.kind } }, [
        el("div", { class: "file-main" }, main),
        el("div", { class: "file-actions" }, actions),
      ]));
    }
  }

  async function loadFiles() {
    if (!TOKEN || ui.shutdown) return;
    if (ui.filesLoading) { ui.filesReloadPending = true; return; }
    ui.filesLoading = true;
    ui.filesReloadPending = false;
    renderFiles();
    try {
      const result = await api("/api/files");
      ui.files = Array.isArray(result && result.files) ? result.files : [];
      ui.filesLoaded = true;
    } catch (err) {
      if (err && err.status === 403) { handleAuthExpired(); return; }
      ui.filesLoaded = true;
      showError(t("files.error", { error: err && err.message ? err.message : String(err) }));
    } finally {
      ui.filesLoading = false;
      renderFiles();
      if (ui.filesReloadPending && TOKEN && !ui.shutdown) {
        ui.filesReloadPending = false;
        loadFiles();
      }
    }
  }

  async function playFile(file) {
    if (!file || !file.id) return;
    const caps = fileCapabilities(file, browserSupportsM4b());
    if (!caps.playable) {
      showError(caps.kind === "zip" ? t("files.zipNoPlay") : t("files.m4bUnsupported"));
      return;
    }
    stopFilePlayback();
    const token = filePlayer.token;
    const id = String(file.id);
    // File playback is a separate audio stream: stop any Read utterance (and ask the server to
    // stop it) so the two cannot overlap. Pressing Read already stops file audio.
    const owned = Array.from(ownedStarts.values()).filter((start) => start.kind !== "prepare");
    for (const start of owned) retireOwnedStart(start);
    stopLocalPlayback(false);
    let stopRequest = Promise.resolve();
    if (owned.length) stopRequest = stopOwnedStarts(owned);
    else if (canStop(ui.snapshot)) stopRequest = action("/api/stop", {});
    try {
      await stopRequest;
      if (token !== filePlayer.token) return;
      const url = fileAudioUrl(id, false);
      const audio = new Audio();
      audio.preload = "auto";
      // The stored WAV already includes speaking speed and configured pauses; play it as-is
      // without re-scaling tempo or inserting pauses again.
      filePlayer.audio = audio;
      filePlayer.url = url;
      filePlayer.id = id;
      filePlayer.title = String(file.filename || file.title || t("files.unknownTitle"));
      filePlayer.paused = false;
      filePlayer.duration = 0;
      try { audio.volume = filePlayer.volume; } catch (err) { /* ignore */ }
      let failed = false;
      const failPlayback = (message) => {
        if (failed) return;
        failed = true;
        if (filePlayer.audio === audio) stopFilePlayback();
        showError(message);
      };
      const syncDuration = () => {
        if (filePlayer.audio !== audio) return;
        const duration = Number(audio.duration);
        filePlayer.duration = Number.isFinite(duration) && duration > 0 ? duration : 0;
        renderFilePlayer();
      };
      audio.onloadedmetadata = syncDuration;
      audio.ondurationchange = syncDuration;
      audio.ontimeupdate = () => { if (filePlayer.audio === audio) renderFilePlayer(); };
      audio.onended = () => { if (filePlayer.audio === audio) stopFilePlayback(); };
      audio.onerror = () => {
        if (filePlayer.audio !== audio) return;
        failPlayback(t("error.playback", { error: t("files.play") }));
      };
      audio.onplay = () => {
        if (filePlayer.audio !== audio) return;
        filePlayer.paused = false;
        renderFilePlayer();
      };
      audio.onpause = () => {
        if (filePlayer.audio !== audio || audio.ended) return;
        filePlayer.paused = true;
        renderFilePlayer();
      };
      audio.src = url;
      audio.load();
      renderFilePlayer();
      try {
        await audio.play();
      } catch (err) {
        if (filePlayer.audio !== audio || token !== filePlayer.token) return;
        if (err && err.name === "AbortError") return;
        failPlayback(t("error.playback", { error: (err && err.message) ? err.message : t("files.play") }));
      }
    } catch (err) {
      if (token !== filePlayer.token) return;
      stopFilePlayback();
      if (err && err.status === 403) handleAuthExpired();
      else showError(t("files.error", { error: err && err.message ? err.message : String(err) }));
    }
  }

  async function downloadFile(file) {
    if (!file || !file.id) return;
    try {
      const link = document.createElement("a");
      link.href = fileAudioUrl(file.id, true);
      link.download = fileDownloadName(file);
      link.rel = "noopener";
      document.body.append(link);
      link.click();
      link.remove();
    } catch (err) {
      showError(t("files.error", { error: err && err.message ? err.message : String(err) }));
    }
  }

  async function deleteFile(file) {
    if (!file || !file.id) return;
    const title = String(file.filename || file.title || t("files.unknownTitle"));
    if (!window.confirm(t("files.deleteConfirm", { title }))) return;
    try {
      await api("/api/files/delete", { file_id: String(file.id) });
      if (filePlayer.id === String(file.id)) stopFilePlayback();
      showToast(t("files.deleted"));
      await loadFiles();
    } catch (err) {
      if (err && err.status === 403) handleAuthExpired();
      else showError(t("files.error", { error: err && err.message ? err.message : String(err) }));
    }
  }

  // ---------- audiobook jobs ----------
  const MAX_EPUB_BYTES = 128 * 1024 * 1024;

  function audiobookState(job) {
    return String((job && job.state) || "imported");
  }
  function audiobookPausedReason(job, snap = ui.snapshot) {
    if (audiobookState(job) !== "paused") return "";
    const info = thermalBlocking(snap && snap.thermal);
    if (info.kind === "sensor_error") {
      return translateMessage(info.reason) || t("audiobook.pauseSensor");
    }
    if (info.blocked) {
      return translateMessage(info.reason)
        || (info.kind === "cooldown" ? t("audiobook.pauseCooldown") : t("audiobook.pauseThermal"));
    }
    return t("audiobook.pauseManual");
  }
  function audiobookStateInfo(job, snap = ui.snapshot) {
    const state = audiobookState(job);
    if (state === "paused") {
      const info = thermalBlocking(snap && snap.thermal);
      const reason = audiobookPausedReason(job, snap);
      if (info.kind === "sensor_error") {
        return { key: "sensor", label: t("audiobook.state.pausedSensor"), tone: "warn", dot: "paused", reason };
      }
      if (info.blocked) {
        return { key: "thermal", label: t("audiobook.state.pausedThermal"), tone: "warn", dot: "paused", reason };
      }
      return { key: "manual", label: t("audiobook.state.pausedManual"), tone: "warn", dot: "paused", reason };
    }
    const labels = {
      imported: [t("audiobook.state.imported"), "feature", "idle"],
      queued: [t("audiobook.state.queued"), "warn", "loading"],
      generating: [t("audiobook.state.generating"), "active", "playing"],
      exporting: [t("audiobook.state.exporting"), "warn", "loading"],
      stopping: [t("audiobook.state.stopping"), "warn", "loading"],
      stopped: [t("audiobook.state.stopped"), "feature", "idle"],
      error: [t("audiobook.state.error"), "danger", "error"],
      cancelled: [t("audiobook.state.cancelled"), "feature", "idle"],
      done: [t("audiobook.state.done"), "installed", "done"],
    };
    const found = labels[state];
    if (found) return { key: state, label: found[0], tone: found[1], dot: found[2], reason: "" };
    return { key: state, label: state || t("audiobook.state.imported"), tone: "feature", dot: "idle", reason: "" };
  }
  function selectedAudiobook(snap = ui.snapshot) {
    const list = Array.isArray(snap && snap.audiobooks) ? snap.audiobooks : [];
    if (!ui.selectedAudiobookId) return null;
    return list.find((job) => job && String(job.id) === ui.selectedAudiobookId) || null;
  }
  function audiobookDraft(job) {
    if (!job || job.id === undefined || job.id === null || !String(job.id)) return { selected: [], format: "zip" };
    const key = String(job.id);
    let draft = ui.audiobookDrafts[key];
    if (!draft) {
      draft = ui.audiobookDrafts[key] = { selected: defaultAudiobookSelection(job), format: "zip" };
    } else {
      draft.selected = normalizeAudiobookSelection(job, draft.selected);
      if (draft.format !== "zip" && draft.format !== "m4b") draft.format = "zip";
    }
    // Started jobs keep the server-side selection and format after a browser restart.
    if (audiobookState(job) !== "imported") {
      const selected = Array.isArray(job.selected_chapters)
        ? normalizeAudiobookSelection(job, job.selected_chapters) : draft.selected;
      const format = job.format === "m4b" ? "m4b"
        : (job.format === "wav_zip" || job.format === "zip") ? "zip" : draft.format;
      return { selected, format };
    }
    return draft;
  }
  function setAudiobookStartError(message) {
    ui.audiobookStartError = message || "";
    const node = $("audiobookStartError");
    if (!node) return;
    node.hidden = !ui.audiobookStartError;
    node.textContent = ui.audiobookStartError;
  }
  function selectAudiobook(id) {
    const key = String(id || "");
    if (!key || ui.selectedAudiobookId === key) return;
    ui.selectedAudiobookId = key;
    setAudiobookStartError("");
    renderAudiobook(ui.snapshot);
  }

  async function apiImportAudiobook(file) {
    let response;
    try {
      response = await fetch("/api/audiobook/import", {
        method: "POST",
        headers: {
          "X-App-Token": TOKEN,
          "X-Filename": encodeURIComponent(file.name),
          "Content-Type": "application/epub+zip",
        },
        body: file,
      });
    } catch (err) {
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
  async function importAudiobooks(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length || ui.audiobookImporting) return;
    if (!files.every(isEpubFile)) { showError(t("audiobook.invalidFile")); return; }
    if (files.some((file) => Number(file.size) > MAX_EPUB_BYTES)) { showError(t("audiobook.tooLarge")); return; }
    ui.audiobookImporting = true;
    let imported = 0;
    let failed = 0;
    let lastTitle = "";
    let lastId = null;
    let authExpired = false;
    try {
      for (let i = 0; i < files.length; i += 1) {
        const file = files[i];
        const status = $("audiobookImportStatus");
        if (status) status.textContent = t("audiobook.importing", { current: i + 1, total: files.length, name: file.name });
        renderAudiobook(ui.snapshot);
        try {
          const result = await apiImportAudiobook(file);
          const job = (result && (result.audiobook || result.job)) || result || {};
          if (job && job.id !== undefined && job.id !== null && String(job.id)) {
            lastId = String(job.id);
            ui.selectedAudiobookId = lastId;
            lastTitle = String(job.title || "");
          }
          imported += 1;
        } catch (err) {
          if (err && err.status === 403) {
            authExpired = true;
            handleAuthExpired();
            return;
          }
          failed += 1;
          showError(err && err.message ? err.message : String(err));
        }
        if (lastId && TOKEN && !ui.shutdown) await refreshState();
      }
    } finally {
      ui.audiobookImporting = false;
      const status = $("audiobookImportStatus");
      if (status) status.textContent = "";
      if (!authExpired && TOKEN && !ui.shutdown) await refreshState();
      renderAudiobook(ui.snapshot);
    }
    if (failed === 0 && imported === 1) showToast(t("audiobook.imported", { title: lastTitle || files[0].name }));
    else if (failed === 0 && imported > 1) showToast(t("audiobook.importedMany", { count: imported }));
    else if (imported > 0 && failed > 0) showToast(t("audiobook.importSummary", { count: imported, failed }));
  }

  function currentAudiobookGeneration() {
    const snap = ui.snapshot;
    const info = activeInfo();
    const modelId = String((snap && snap.active_model) || (info && info.id) || "");
    const caps = modelId ? generationCapabilitiesFor(snap, modelId) : {};
    const controls = visibleAdvancedControls(caps);
    const seedControl = controls.find((control) => control.id === "seed");
    if (!modelId || !seedControl) return { ok: true, generation: {} };
    const raw = String(ui.audiobookSeedByModel[modelId] ?? "").trim();
    if (raw === "") return { ok: true, generation: {} };
    const seed = parseSeedInput(raw);
    if (seed === null) {
      return { ok: false, message: t("error.seedInvalid", { min: seedControl.min, max: seedControl.max }) };
    }
    const result = validateGeneration({ seed }, caps);
    if (!result.ok) {
      return {
        ok: false,
        message: result.error === "range"
          ? t("error.seedInvalid", { min: seedControl.min, max: seedControl.max })
          : t("error.seedUnsupported"),
      };
    }
    return { ok: true, generation: result.generation };
  }
  function collectAudiobookReadParams() {
    const info = activeInfo();
    const model = activeModel();
    if (!info || !model) return { ok: false, error: t("error.noActiveModel") };
    if (!model.installed) {
      return { ok: false, error: "Das aktive Modell ist nicht installiert. Bitte zuerst ein Modell herunterladen und aktivieren." };
    }
    const instruct = info.instruction?.supported ? ($("audiobookInstructInput").value || "").trim() : "";
    if (info.instruction?.required && !instruct) {
      return { ok: false, error: "Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche weibliche Stimme, ruhig und klar.“" };
    }
    if (info.cloning && !(info.voices || []).length) {
      return { ok: false, error: "Keine Referenzstimme vorhanden. Bitte zuerst im Bereich Stimmklonung eine Audiodatei hochladen." };
    }
    const pauses = readPausesFromInputs();
    if (!pauses) return { ok: false, error: t("error.pauseInvalid") };
    const gen = currentAudiobookGeneration();
    if (!gen.ok) return { ok: false, error: gen.message };
    return {
      ok: true,
      params: {
        voice_id: ui.voiceId || null,
        instruct,
        speed: Number($("audiobookSpeedSlider").value) / 100,
        volume: Number($("audiobookVolumeSlider").value) / 100,
        pauses_ms: pauses,
        generation: gen.generation,
      },
    };
  }

  async function onAudiobookStart() {
    const job = selectedAudiobook();
    if (!job || ui.audiobookBusy || ui.audiobookImporting) return;
    if (audiobookState(job) !== "imported") return;
    const draft = audiobookDraft(job);
    const chapters = normalizeAudiobookSelection(job, draft.selected);
    if (!chapters.length) {
      setAudiobookStartError(t("audiobook.needChapters"));
      renderAudiobook(ui.snapshot);
      return;
    }
    const collected = collectAudiobookReadParams();
    if (!collected.ok) {
      setAudiobookStartError(collected.error);
      renderAudiobook(ui.snapshot);
      return;
    }
    const built = buildAudiobookStartPayload(job.id, chapters, draft.format, collected.params);
    if (!built.ok) {
      setAudiobookStartError(t("audiobook.tooManyChapters"));
      renderAudiobook(ui.snapshot);
      return;
    }
    setAudiobookStartError("");
    ui.audiobookBusy = true;
    renderAudiobook(ui.snapshot);
    try {
      await action("/api/audiobook/start", built.payload);
    } finally {
      ui.audiobookBusy = false;
      renderAudiobook(ui.snapshot);
    }
  }
  async function onAudiobookAction(name) {
    const job = selectedAudiobook();
    if (!job || ui.audiobookBusy) return;
    const actions = audiobookActions(job);
    const allowed = {
      pause: actions.pause, stop: actions.stop, resume: actions.resume,
      cancel: actions.cancel, retry: actions.retry,
    }[name];
    if (!allowed) return;
    if (name === "cancel") {
      const rawTitle = String(job.title || "").trim();
      const shortTitle = rawTitle.length > 60 ? `${rawTitle.slice(0, 57)}…` : rawTitle;
      if (!window.confirm(t("audiobook.cancelConfirm", { title: shortTitle || t("audiobook.untitled") }))) return;
    }
    ui.audiobookBusy = true;
    renderAudiobook(ui.snapshot);
    try {
      await action("/api/audiobook/action", { id: String(job.id), action: name });
    } finally {
      ui.audiobookBusy = false;
      renderAudiobook(ui.snapshot);
    }
  }
  function setAllAudiobookChapters(all) {
    const job = selectedAudiobook();
    if (!job || !audiobookActions(job).editable) return;
    const draft = audiobookDraft(job);
    draft.selected = all ? defaultAudiobookSelection(job) : [];
    setAudiobookStartError("");
    renderAudiobook(ui.snapshot);
  }
  function renderAudiobookList(snap, list) {
    const node = $("audiobookList");
    if (!node) return;
    const thermalKind = thermalBlocking(snap && snap.thermal).kind;
    const sig = JSON.stringify([UI_LANG, ui.selectedAudiobookId, thermalKind, list.map((job) => [
      job && job.id, job && job.title, job && job.author,
      job && Array.isArray(job.chapters) ? job.chapters.length : 0,
      job && Array.isArray(job.empty_chapters) ? job.empty_chapters : [],
      job && job.state, job && job.chapter, job && job.segment, job && job.segments, job && job.error,
    ])]);
    const hint = $("audiobookJobsHint");
    if (hint) hint.textContent = list.length ? String(list.length) : "";
    if (sig === ui.audiobookListSig) return;
    ui.audiobookListSig = sig;
    node.replaceChildren();
    if (!list.length) {
      node.append(el("p", { class: "small muted", text: t("audiobook.empty") }));
      return;
    }
    for (const job of list) {
      if (!job || job.id === undefined || job.id === null) continue;
      const stateInfo = audiobookStateInfo(job, snap);
      const progress = audiobookProgress(job);
      const selected = String(job.id) === ui.selectedAudiobookId;
      const author = String(job.author || "").trim();
      const count = Array.isArray(job.chapters) ? job.chapters.length : 0;
      const parts = [];
      if (author) parts.push(author);
      parts.push(t("audiobook.chapterCount", { count }));
      if (progress.chapterNumber !== null && progress.totalChapters > 0) {
        parts.push(t("audiobook.statusChapterPos", { current: progress.chapterNumber, total: progress.totalChapters }));
      }
      node.append(el("button", {
        class: `audiobook-item${selected ? " selected" : ""}`,
        type: "button", role: "option",
        "aria-selected": selected ? "true" : "false",
        dataset: { id: String(job.id), state: audiobookState(job) },
        onclick: () => selectAudiobook(job.id),
      }, [
        el("span", { class: "audiobook-item-main" }, [
          el("span", { class: "audiobook-item-title", text: String(job.title || "").trim() || t("audiobook.untitled") }),
          el("span", { class: "audiobook-item-sub small muted", text: parts.join(" · ") }),
        ]),
        el("span", { class: `badge ${stateInfo.tone}`, text: stateInfo.label }),
      ]));
    }
  }
  function renderAudiobookChapters(job, draft, editable) {
    const host = $("audiobookChapters");
    if (!host) return;
    const items = audiobookChapterItems(job);
    const selected = new Set(normalizeAudiobookSelection(job, draft.selected));
    const sig = JSON.stringify([job.id, UI_LANG, editable, items.map((item) => [item.index, item.title, item.empty]), Array.from(selected)]);
    if (sig === ui.audiobookChaptersSig) return;
    ui.audiobookChaptersSig = sig;
    host.replaceChildren();
    if (!items.length) {
      host.append(el("p", { class: "small muted", text: t("audiobook.empty") }));
      return;
    }
    for (const item of items) {
      const input = el("input", {
        type: "checkbox",
        dataset: { index: String(item.index) },
        "aria-label": item.title || t("audiobook.untitledChapter"),
      });
      input.checked = !item.empty && selected.has(item.index);
      input.disabled = item.empty || !editable;
      const children = [
        input,
        el("span", { class: "audiobook-chapter-index", text: `${item.index + 1}.` }),
        el("span", { class: "audiobook-chapter-title", text: item.title || t("audiobook.untitledChapter") }),
      ];
      if (item.empty) children.push(el("span", { class: "badge warn", text: t("audiobook.emptyChapter") }));
      host.append(el("label", {
        class: `audiobook-chapter${item.empty ? " empty" : ""}`,
        dataset: { index: String(item.index), empty: item.empty ? "true" : "false" },
      }, children));
    }
  }
  function renderAudiobookOptions(snap, editable) {
    const info = activeInfo();
    const model = activeModel();
    const installed = (snap.models || []).filter((m) => m.installed && !modelIsOther(m));
    const idle = snap.state === "idle";
    const taskActive = !!snap.task_active || !!snap.task;
    const modelSelect = $("audiobookModelSelect");
    if (modelSelect) {
      const optSig = JSON.stringify([UI_LANG, installed.map((m) => [m.id, modelName(m)]), snap.loaded_model]);
      if (optSig !== ui.audiobookModelSig) {
        ui.audiobookModelSig = optSig;
        modelSelect.replaceChildren(
          el("option", { value: "", text: t("audiobook.noModel") }),
          ...installed.map((m) => el("option", { value: m.id, text: modelName(m) })),
        );
      }
      modelSelect.value = snap.loaded_model || "";
      modelSelect.disabled = !editable || !idle || taskActive || !installed.length;
    }
    const langSelect = $("audiobookLanguageSelect");
    const voiceSelect = $("audiobookVoiceSelect");
    const voiceField = $("audiobookVoiceField");
    const instructField = $("audiobookInstructField");
    const selectedLanguage = (snap.selection && snap.selection.language) || ui.language || "";
    if (!ui.language && selectedLanguage) ui.language = selectedLanguage;
    if (!info || !model) {
      if (langSelect) { langSelect.replaceChildren(); langSelect.disabled = true; }
      if (voiceSelect) { voiceSelect.replaceChildren(); voiceSelect.disabled = true; }
      ui.audiobookLanguageSig = "";
      ui.audiobookVoiceSig = "";
      if (voiceField) voiceField.hidden = true;
      if (instructField) instructField.hidden = true;
    } else {
      if (langSelect) {
        const langs = info.languages || [];
        const langSig = JSON.stringify([info.id, UI_LANG, langs.map((lang) => [lang.code, langLabel(lang.code, lang.label, lang.label_en)])]);
        if (langSig !== ui.audiobookLanguageSig) {
          ui.audiobookLanguageSig = langSig;
          langSelect.replaceChildren(...langs.map((lang) => el("option", {
            value: lang.code, text: langLabel(lang.code, lang.label, lang.label_en),
          })));
        }
        if (!langs.some((lang) => lang.code === ui.language)) {
          ui.language = selectedLanguage || ((langs[0] && langs[0].code) || "");
        }
        langSelect.value = ui.language || "";
        langSelect.disabled = !editable || !idle;
      }
      const voices = voicesForLanguage(info, ui.language);
      if (voiceSelect) {
        const voiceSig = JSON.stringify([info.id, ui.language, UI_LANG, voices.map((voice) => [voice.id, voice.label])]);
        if (voiceSig !== ui.audiobookVoiceSig) {
          ui.audiobookVoiceSig = voiceSig;
          voiceSelect.replaceChildren(...voices.map((voice) => el("option", { value: voice.id, text: voice.label })));
        }
        if (!voices.some((voice) => voice.id === ui.voiceId)) ui.voiceId = voices.length ? voices[0].id : "";
        voiceSelect.value = ui.voiceId || "";
        voiceSelect.disabled = !editable || !idle;
      }
      if (voiceField) voiceField.hidden = !showVoiceField(info, ui.language);
      const instr = info.instruction || {};
      if (instructField) {
        if (instr.supported) {
          instructField.hidden = false;
          $("audiobookInstructLabel").textContent = instr.label || (instr.required ? t("instruct.description") : t("instruct.styleOptional"));
          $("audiobookInstructRequired").hidden = !instr.required;
          $("audiobookInstructRequired").textContent = t("instruct.required");
          const input = $("audiobookInstructInput");
          input.disabled = !editable || !idle;
          input.placeholder = instr.placeholder || "";
          if (document.activeElement !== input && input.value !== ui.instruct) input.value = ui.instruct || "";
          $("audiobookInstructHint").textContent = instr.hint || "";
        } else {
          instructField.hidden = true;
        }
      }
    }
    const formatSelect = $("audiobookFormat");
    const job = selectedAudiobook(snap);
    if (formatSelect && job) {
      formatSelect.value = audiobookDraft(job).format;
      formatSelect.disabled = !editable;
    }
    const speedSlider = $("audiobookSpeedSlider");
    const volumeSlider = $("audiobookVolumeSlider");
    const serverSpeed = Number(snap.settings.speed);
    if (ui.speedHold != null && Math.abs(serverSpeed - ui.speedHold) < 0.005) ui.speedHold = null;
    const shownSpeed = ui.speedHold != null ? ui.speedHold : serverSpeed;
    if (speedSlider) {
      if (document.activeElement !== speedSlider) speedSlider.value = String(Math.round(shownSpeed * 100));
      speedSlider.disabled = !editable;
      $("audiobookSpeedValue").textContent = fmtSpeed(speedSlider.value / 100);
    }
    if (volumeSlider) {
      if (document.activeElement !== volumeSlider) volumeSlider.value = String(Math.round(Number(snap.settings.volume) * 100));
      volumeSlider.disabled = !editable;
      $("audiobookVolumeValue").textContent = `${volumeSlider.value} %`;
    }
    const advancedField = $("audiobookAdvancedField");
    const seedInput = $("audiobookSeedInput");
    if (advancedField && seedInput) {
      const modelId = String(snap.active_model || (info && info.id) || "");
      const caps = modelId ? generationCapabilitiesFor(snap, modelId) : {};
      const controls = modelId ? visibleAdvancedControls(caps) : [];
      const seedControl = controls.find((control) => control.id === "seed");
      if (seedControl) {
        advancedField.hidden = false;
        seedInput.min = String(seedControl.min);
        seedInput.max = String(seedControl.max);
        const stored = String(ui.audiobookSeedByModel[modelId] ?? "");
        if (document.activeElement !== seedInput && seedInput.value !== stored) seedInput.value = stored;
        seedInput.placeholder = t("advanced.seedPlaceholder");
        seedInput.disabled = !editable || !idle;
        $("audiobookSeedHint").textContent = t("advanced.seedRange", { min: seedControl.min, max: seedControl.max });
      } else {
        advancedField.hidden = true;
      }
    }
  }
  function renderAudiobook(snap) {
    if (!snap) return;
    const list = Array.isArray(snap.audiobooks) ? snap.audiobooks : [];
    ui.audiobooks = list;
    if (ui.selectedAudiobookId && !list.some((job) => job && String(job.id) === ui.selectedAudiobookId)) {
      ui.selectedAudiobookId = null;
      setAudiobookStartError("");
    }
    if (!ui.selectedAudiobookId && list.length) {
      const first = list.find((job) => job && job.id !== undefined && job.id !== null);
      if (first) ui.selectedAudiobookId = String(first.id);
    }
    const chooseBtn = $("audiobookChooseBtn");
    if (chooseBtn) chooseBtn.disabled = ui.audiobookImporting || ui.shutdown;
    renderAudiobookList(snap, list);
    const job = selectedAudiobook(snap);
    const emptyNode = $("audiobookEmpty");
    const detail = $("audiobookDetail");
    const headTitle = $("audiobookHeadTitle");
    const stateDot = $("audiobookStateDot");
    const stateText = $("audiobookStateText");
    if (!job) {
      if (emptyNode) emptyNode.hidden = false;
      if (detail) detail.hidden = true;
      if (headTitle) headTitle.textContent = "–";
      if (stateDot) stateDot.dataset.state = "idle";
      if (stateText) stateText.textContent = t("audiobook.idle");
      ui.audiobookChaptersSig = "";
      return;
    }
    if (emptyNode) emptyNode.hidden = true;
    if (detail) detail.hidden = false;
    const draft = audiobookDraft(job);
    const actions = audiobookActions(job);
    const editable = actions.editable;
    const stateInfo = audiobookStateInfo(job, snap);
    const progress = audiobookProgress(job);
    const title = String(job.title || "").trim() || t("audiobook.untitled");
    const author = String(job.author || "").trim();
    if (headTitle) headTitle.textContent = title;
    if (stateDot) stateDot.dataset.state = stateInfo.dot;
    if (stateText) stateText.textContent = stateInfo.label;
    $("audiobookTitle").textContent = title;
    const authorNode = $("audiobookAuthor");
    authorNode.hidden = !author;
    authorNode.textContent = author;
    const emptyCount = emptyChapterIndices(job).length;
    const countText = t("audiobook.chapterCount", { count: progress.totalChapters });
    $("audiobookChaptersMeta").textContent = emptyCount > 0
      ? `${countText} · ${t("audiobook.emptyCount", { count: emptyCount })}`
      : countText;

    const busy = ui.audiobookBusy || ui.audiobookImporting;
    const startBtn = $("audiobookStartBtn");
    const pauseBtn = $("audiobookPauseBtn");
    const stopBtn = $("audiobookStopBtn");
    const stopHint = $("audiobookStopHint");
    const resumeBtn = $("audiobookResumeBtn");
    const retryBtn = $("audiobookRetryBtn");
    const cancelBtn = $("audiobookCancelBtn");
    startBtn.hidden = !actions.start;
    startBtn.disabled = !actions.start || busy;
    pauseBtn.hidden = !actions.pause;
    pauseBtn.disabled = !actions.pause || busy;
    stopBtn.hidden = !actions.stop;
    stopBtn.disabled = !actions.stop || busy;
    if (stopHint) stopHint.hidden = !actions.stop;
    resumeBtn.hidden = !actions.resume;
    resumeBtn.disabled = !actions.resume || busy;
    retryBtn.hidden = !actions.retry;
    retryBtn.disabled = !actions.retry || busy;
    cancelBtn.hidden = !actions.cancel;
    cancelBtn.disabled = !actions.cancel || busy;

    const statusState = $("audiobookStatusState");
    statusState.textContent = stateInfo.label;
    statusState.className = `badge ${stateInfo.tone}`;
    $("audiobookStatusTitle").textContent = title;
    const chapterNode = $("audiobookStatusChapter");
    if (progress.chapterTitle) {
      chapterNode.hidden = false;
      chapterNode.textContent = t("audiobook.statusChapter", { title: progress.chapterTitle });
    } else {
      chapterNode.hidden = true;
      chapterNode.textContent = "";
    }
    const chapterPosNode = $("audiobookStatusChapterPos");
    if (progress.chapterNumber !== null && progress.totalChapters > 0) {
      chapterPosNode.hidden = false;
      chapterPosNode.textContent = t("audiobook.statusChapterPos", { current: progress.chapterNumber, total: progress.totalChapters });
    } else {
      chapterPosNode.hidden = true;
      chapterPosNode.textContent = "";
    }
    const segmentNode = $("audiobookStatusSegment");
    if (progress.segmentNumber !== null && progress.totalSegments !== null) {
      segmentNode.hidden = false;
      segmentNode.textContent = t("audiobook.statusSegment", { current: progress.segmentNumber, total: progress.totalSegments });
    } else {
      segmentNode.hidden = true;
      segmentNode.textContent = "";
    }
    const thermal = thermalDisplay(snap);
    const tempsNode = $("audiobookStatusTemps");
    if (thermal && thermal.kind !== "disabled") {
      tempsNode.hidden = false;
      tempsNode.textContent = t("audiobook.statusTemps", {
        cpu: formatTemperature(thermal.readings.cpu, UI_LANG),
        gpus: thermal.gpusText,
      });
    } else {
      tempsNode.hidden = true;
      tempsNode.textContent = "";
    }
    const pauseNode = $("audiobookStatusPause");
    if (stateInfo.reason) {
      pauseNode.hidden = false;
      pauseNode.textContent = t("audiobook.statusPause", { reason: stateInfo.reason });
    } else {
      pauseNode.hidden = true;
      pauseNode.textContent = "";
    }
    const progressNode = $("audiobookStatusProgress");
    if (progress.percent !== null) {
      progressNode.hidden = false;
      progressNode.textContent = t("audiobook.statusProgress", { percent: Math.round(progress.percent) });
    } else {
      progressNode.hidden = true;
      progressNode.textContent = "";
    }
    const progressBar = $("audiobookProgressBar");
    const progressWrap = $("audiobookProgress");
    if (progress.percent !== null) {
      progressBar.classList.remove("indeterminate");
      progressBar.style.width = `${Math.max(0, Math.min(100, progress.percent))}%`;
      progressWrap.setAttribute("aria-valuenow", String(Math.round(progress.percent)));
    } else {
      progressBar.classList.add("indeterminate");
      progressBar.style.width = "";
      progressWrap.removeAttribute("aria-valuenow");
    }
    const errorNode = $("audiobookError");
    if (job.error) {
      errorNode.hidden = false;
      errorNode.textContent = translateMessage(String(job.error));
    } else {
      errorNode.hidden = true;
      errorNode.textContent = "";
    }
    const filesNote = $("audiobookFilesNote");
    if (filesNote) {
      filesNote.hidden = audiobookState(job) !== "done";
      const filesText = $("audiobookFilesText");
      if (filesText) filesText.textContent = filesNote.hidden ? "" : t("audiobook.filesNote");
    }

    $("audiobookSelectAllBtn").disabled = !editable;
    $("audiobookSelectNoneBtn").disabled = !editable;
    const lockNote = $("audiobookLockNote");
    if (lockNote) lockNote.hidden = editable;
    const startError = $("audiobookStartError");
    if (startError) {
      startError.hidden = !ui.audiobookStartError;
      startError.textContent = ui.audiobookStartError || "";
    }
    renderAudiobookChapters(job, draft, editable);
    renderAudiobookOptions(snap, editable);
  }

  // ---------- transport buttons ----------
  function renderTransport(snap) {
    const info = activeInfo();
    const model = activeModel();
    const idle = snap.state === "idle";
    const full = $("textInput").value;
    const suffix = selectionSuffix(full, 0);
    const needsClone = !!(info && info.cloning) && (info.voices || []).length === 0;
    const canSpeak = !!suffix && !!model && !!model.installed && !needsClone;
    $("speakBtn").disabled = !idle || !canSpeak;
    const prepareDisabled = !idle || !canSpeak || !!ui.preparingChapter || ui.chaptersAvailable === false;
    if ($("prepareBtn")) {
      $("prepareBtn").disabled = prepareDisabled;
      $("prepareBtn").textContent = ui.preparingChapter ? t("chapter.preparing") : t("chapter.prepare");
    }
    const pauseBtn = $("pauseBtn");
    pauseBtn.disabled = snap.state !== "playing";
    const pauseText = snap.paused ? t("transport.resume") : t("transport.pause");
    pauseBtn.setAttribute("aria-label", pauseText);
    pauseBtn.title = pauseText;
    $("stopBtn").disabled = !canStop(snap);
    const pauseSvg = pauseBtn.querySelector("svg");
    if (pauseSvg) {
      pauseSvg.innerHTML = snap.paused
        ? '<path d="M8 5.2v13.6a1 1 0 0 0 1.5.86l10.6-6.8a1 1 0 0 0 0-1.72L9.5 4.34A1 1 0 0 0 8 5.2z"/>'
        : '<rect x="6" y="5" width="4.4" height="14" rx="1.2"/><rect x="13.6" y="5" width="4.4" height="14" rx="1.2"/>';
    }
    // keep user edits of the text area, only update counter & button
    $("charCount").textContent = t("editor.chars", { count: full.length });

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
    renderPauseSummary();
    renderAdvancedPanel();
  }

  async function speakText(text, sourceFull = null, base = null, options = {}) {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle") return;
    const info = activeInfo();
    if (!info) return;
    if (String(text ?? "").length > MAX_TEXT_CHARS) { showError(TEXT_TOO_LONG_MESSAGE); return; }
    const preview = !!options.preview;
    const settings = collectSpeakSettings({ preview });
    if (!settings.ok) {
      if (settings.error) showError(settings.error);
      return;
    }
    let ctx;
    try { ctx = ensureAudio(); } catch (err) { showError(err.message); return; }
    const requestStart = performance.now();
    recordPlaybackEvent("play_click", "", { source: preview ? "pronunciation" : "read" });
    try { if (ctx.state === "suspended") await ctx.resume(); } catch (err) { /* ignore */ }
    stopFilePlayback();
    stopLocalPlayback(false);
    clearTimeout(instructTimer);
    ui.instruct = settings.instruct;
    const start = registerOwnedStart("speak");
    const payload = {
      text,
      voice_id: settings.voice_id || null,
      instruct: settings.instruct,
      speed: settings.speed,
      volume: settings.volume,
      pauses_ms: settings.pauses,
      generation: settings.generation,
      request_id: start.request_id,
    };
    const result = await action("/api/speak", payload);
    if (!startIsCurrent(start)) return;
    if (result && result.utterance_id) {
      start.pending = false;
      start.utterance_id = String(result.utterance_id);
      recordPlaybackEvent("speak_response", result.utterance_id, {
        elapsed_ms: Math.max(0, performance.now() - requestStart),
      });
      if (sourceFull !== null) {
        ui.spokenFullText = String(sourceFull);
        ui.spokenBase = base !== null && base !== undefined
          ? Math.max(0, Math.trunc(Number(base) || 0)) : 0;
      } else {
        ui.spokenFullText = String(text);
        ui.spokenBase = 0;
      }
      const highlight = sourceFull !== null && !preview;
      startClientPlayback(result.utterance_id, highlight, {
        highlightFull: ui.spokenFullText,
        highlightBase: ui.spokenBase,
        requestStartedAt: requestStart,
      });
    } else {
      retireOwnedStart(start);
      if (result) showError(t("error.noPlaybackId"));
    }
  }

  async function onSpeak() {
    const snap = ui.snapshot;
    if (!snap || snap.state !== "idle" || hasPendingOwnStart()) return;
    const input = $("textInput");
    const full = input.value;
    const startIndex = selectionLeftEdge(input.selectionStart, input.selectionEnd);
    // Play reads from the caret; an empty suffix at the end falls back to the whole text.
    const suffix = selectionSuffix(full, startIndex) || selectionSuffix(full, 0);
    if (!suffix) { showError("Bitte zuerst einen Text zum Vorlesen eingeben."); return; }
    if (suffix.text.length > MAX_TEXT_CHARS) { showError(TEXT_TOO_LONG_MESSAGE); return; }
    await speakText(suffix.text, full, suffix.base);
  }

  async function playPronunciation(entry) {
    if (!entry || !entry.word) return;
    if (!ui.snapshot || ui.snapshot.state !== "idle" || hasPendingOwnStart()) return;
    await speakText(entry.word, null, null, { preview: true });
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
    const owned = takeOwnedStartsForStop();
    stopLocalPlayback();
    if (owned.length) await stopOwnedStarts(owned);
    else await action("/api/stop", {});
  }

  // ---------- sliders ----------
  let settingsTimer = null;
  function pushSettingsDebounced() {
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(async () => {
      const volume = Number($("volumeSlider").value) / 100;
      const speed = Number($("speedSlider").value) / 100;
      try {
        const result = await api("/api/settings", { volume, speed });
        if (ui.snapshot && result.settings) {
          ui.snapshot.settings.speed = result.settings.speed;
          ui.snapshot.settings.volume = result.settings.volume;
          renderAudiobook(ui.snapshot);
        }
      } catch (err) { if (err.status === 403) handleAuthExpired(); else showError(err.message); }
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
  $("filePauseBtn").addEventListener("click", toggleFilePause);
  $("fileStopBtn").addEventListener("click", stopFilePlayback);
  const fileSeek = $("fileSeek");
  fileSeek.addEventListener("input", () => { seekFilePlayback(fileSeek.value); });
  fileSeek.addEventListener("pointerdown", () => { filePlayer.dragging = true; });
  fileSeek.addEventListener("change", () => {
    filePlayer.dragging = false;
    seekFilePlayback(fileSeek.value);
  });
  window.addEventListener("pointerup", () => {
    if (!filePlayer.dragging) return;
    filePlayer.dragging = false;
    renderFilePlayer();
  });
  window.addEventListener("pointercancel", () => {
    if (!filePlayer.dragging) return;
    filePlayer.dragging = false;
    renderFilePlayer();
  });
  $("fileVolume").addEventListener("input", () => { setFileVolume($("fileVolume").value); });

  // ---------- audiobook tab listeners ----------
  const audiobookFileInput = $("audiobookFileInput");
  $("audiobookChooseBtn").addEventListener("click", () => {
    if (!$("audiobookChooseBtn").disabled && audiobookFileInput) audiobookFileInput.click();
  });
  audiobookFileInput.addEventListener("change", async () => {
    const files = Array.from(audiobookFileInput.files || []);
    audiobookFileInput.value = "";
    await importAudiobooks(files);
  });
  const audiobookDropZone = $("audiobookDropZone");
  let audiobookDragDepth = 0;
  audiobookDropZone.addEventListener("dragenter", (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    audiobookDragDepth += 1;
    audiobookDropZone.classList.add("dragging");
  });
  audiobookDropZone.addEventListener("dragover", (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    audiobookDropZone.classList.add("dragging");
  });
  audiobookDropZone.addEventListener("dragleave", () => {
    if (!audiobookDropZone.classList.contains("dragging")) return;
    audiobookDragDepth = Math.max(0, audiobookDragDepth - 1);
    if (audiobookDragDepth === 0) audiobookDropZone.classList.remove("dragging");
  });
  audiobookDropZone.addEventListener("drop", async (event) => {
    if (!dragHasFiles(event)) return;
    event.preventDefault();
    event.stopPropagation();
    audiobookDragDepth = 0;
    audiobookDropZone.classList.remove("dragging");
    const files = event.dataTransfer ? event.dataTransfer.files : null;
    if (files && files.length) await importAudiobooks(files);
  });
  $("audiobookStartBtn").addEventListener("click", onAudiobookStart);
  $("audiobookPauseBtn").addEventListener("click", () => onAudiobookAction("pause"));
  $("audiobookStopBtn").addEventListener("click", () => onAudiobookAction("stop"));
  $("audiobookResumeBtn").addEventListener("click", () => onAudiobookAction("resume"));
  $("audiobookRetryBtn").addEventListener("click", () => onAudiobookAction("retry"));
  $("audiobookCancelBtn").addEventListener("click", () => onAudiobookAction("cancel"));
  $("audiobookOpenFilesBtn").addEventListener("click", () => switchTab("files"));
  $("audiobookSelectAllBtn").addEventListener("click", () => setAllAudiobookChapters(true));
  $("audiobookSelectNoneBtn").addEventListener("click", () => setAllAudiobookChapters(false));
  $("audiobookFormat").addEventListener("change", () => {
    const job = selectedAudiobook();
    if (!job || !audiobookActions(job).editable) return;
    audiobookDraft(job).format = $("audiobookFormat").value === "m4b" ? "m4b" : "zip";
  });
  $("audiobookChapters").addEventListener("change", (event) => {
    const target = event.target;
    if (!target || target.type !== "checkbox") return;
    const job = selectedAudiobook();
    if (!job || !audiobookActions(job).editable) {
      renderAudiobook(ui.snapshot);
      return;
    }
    const index = Number(target.dataset.index);
    const item = audiobookChapterItems(job)[index];
    if (!item || item.empty) {
      target.checked = false;
      return;
    }
    const draft = audiobookDraft(job);
    const set = new Set(normalizeAudiobookSelection(job, draft.selected));
    if (target.checked) set.add(index);
    else set.delete(index);
    draft.selected = Array.from(set).sort((a, b) => a - b);
    setAudiobookStartError("");
    renderAudiobook(ui.snapshot);
  });
  $("audiobookModelSelect").addEventListener("change", async () => {
    const select = $("audiobookModelSelect");
    const modelId = select ? select.value : "";
    if (!modelId) return;
    const snap = ui.snapshot;
    const model = snap && (snap.models || []).find((m) => m.id === modelId);
    if (!snap || !model || !model.installed || snap.state !== "idle" || snap.task_active || snap.task) {
      renderAudiobook(snap);
      return;
    }
    select.disabled = true;
    const result = await action("/api/models/activate", { model_id: modelId });
    if (result) showToast(t("model.loadingToast", { name: modelName(model) }));
    else await refreshState();
    renderAudiobook(ui.snapshot);
  });
  $("audiobookLanguageSelect").addEventListener("change", async () => {
    const lang = $("audiobookLanguageSelect").value;
    ui.language = lang;
    const info = activeInfo();
    const nextVoice = info ? nextVoiceForLanguage(info.voices || [], ui.voiceId, lang) : null;
    ui.voiceId = nextVoice ? nextVoice.id : "";
    ui.activeModelRendered = null;
    const result = await pushSelection({ language: lang, voice_id: ui.voiceId || null });
    const updated = activeInfo();
    const selection = (ui.snapshot && ui.snapshot.selection) || {};
    const currentLang = selection.language || ui.language;
    ui.language = currentLang;
    const voices = updated ? voicesForLanguage(updated, currentLang) : [];
    const selectedVoice = selection.voice_id || "";
    if (selectedVoice && voices.some((v) => v.id === selectedVoice)) ui.voiceId = selectedVoice;
    else if (!voices.some((v) => v.id === ui.voiceId)) ui.voiceId = voices.length ? voices[0].id : "";
    if (result) await applyVoiceSpeed(voices.find((v) => v.id === ui.voiceId) || null);
    if (ui.snapshot) {
      ui.activeModelRendered = null;
      renderControls(ui.snapshot);
      renderAudiobook(ui.snapshot);
    }
  });
  $("audiobookVoiceSelect").addEventListener("change", async () => {
    ui.voiceId = $("audiobookVoiceSelect").value;
    const info = activeInfo();
    const chosen = info ? (info.voices || []).find((v) => v.id === ui.voiceId) : null;
    ui.activeModelRendered = null;
    await pushSelection({ voice_id: ui.voiceId || null });
    await applyVoiceSpeed(chosen);
    if (ui.snapshot) {
      ui.activeModelRendered = null;
      renderControls(ui.snapshot);
      renderAudiobook(ui.snapshot);
    }
  });
  $("audiobookInstructInput").addEventListener("input", () => {
    ui.instruct = $("audiobookInstructInput").value;
    const readInput = $("instructInput");
    if (readInput && readInput.value !== ui.instruct) readInput.value = ui.instruct;
    updateInstructExampleState(ui.snapshot ? ui.snapshot.state === "idle" : true);
    updateDesignActive();
    pushSelectionDebounced();
  });
  $("audiobookSpeedSlider").addEventListener("input", () => {
    const value = $("audiobookSpeedSlider").value;
    ui.speedHold = null;
    $("speedSlider").value = value;
    $("speedValue").textContent = fmtSpeed(Number(value) / 100);
    $("audiobookSpeedValue").textContent = fmtSpeed(Number(value) / 100);
    $("speakBtn").disabled = true;
    pushSettingsDebounced();
  });
  $("audiobookSpeedSlider").addEventListener("change", () => { refreshState(); });
  $("audiobookVolumeSlider").addEventListener("input", () => {
    const value = $("audiobookVolumeSlider").value;
    $("volumeSlider").value = value;
    $("volumeValue").textContent = `${value} %`;
    $("audiobookVolumeValue").textContent = `${value} %`;
    if (player.gain && player.ctx) player.gain.gain.value = Number(value) / 100;
    pushSettingsDebounced();
  });
  $("audiobookVolumeSlider").addEventListener("change", () => { refreshState(); });
  $("audiobookSeedInput").addEventListener("input", () => {
    const info = activeInfo();
    const modelId = String((ui.snapshot && ui.snapshot.active_model) || (info && info.id) || "");
    if (modelId) ui.audiobookSeedByModel[modelId] = $("audiobookSeedInput").value;
  });

  // ---------- temperature limit settings listeners ----------
  const thermalMonitoringToggle = $("thermalMonitoringToggle");
  if (thermalMonitoringToggle) {
    thermalMonitoringToggle.addEventListener("change", () => {
      showThermalMonitoringError("");
      if (thermalMonitoringToggle.checked) {
        saveThermalMonitoring(true);
        return;
      }
      // Keep the switch on until the user explicitly confirms the warning dialog.
      thermalMonitoringToggle.checked = true;
      openThermalDisableDialog();
    });
  }
  const thermalDisableDialog = $("thermalDisableDialog");
  if (thermalDisableDialog) {
    const cancelThermalDisable = () => {
      closeThermalDisableDialog();
      renderTemperatureSettings(ui.snapshot);
    };
    $("thermalDisableCancelBtn").addEventListener("click", cancelThermalDisable);
    $("thermalDisableCloseBtn").addEventListener("click", cancelThermalDisable);
    $("thermalDisableConfirmBtn").addEventListener("click", () => {
      closeThermalDisableDialog();
      saveThermalMonitoring(false);
    });
    thermalDisableDialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      cancelThermalDisable();
    });
  }
  const temperatureInput = $("temperatureLimitInput");
  $("temperatureLimitSaveBtn").addEventListener("click", () => { saveTemperatureLimit(temperatureInput.value); });
  $("temperatureLimitResetBtn").addEventListener("click", () => {
    temperatureInput.value = String(TEMPERATURE_LIMIT_DEFAULT);
    saveTemperatureLimit(TEMPERATURE_LIMIT_DEFAULT);
  });
  temperatureInput.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    saveTemperatureLimit(temperatureInput.value);
  });
  temperatureInput.addEventListener("input", () => { showTemperatureError(""); });

  // ---------- reading pauses and advanced seed controls ----------
  syncPauseInputs();
  renderPauseSummary();
  for (const id of ["pauseSentence", "pauseLine", "pauseParagraph"]) {
    $(id).addEventListener("input", () => updatePausesFromInputs(true));
  }
  $("pauseResetBtn").addEventListener("click", () => setPauseInputs({ sentence: 0, line: 0, paragraph: 0 }));
  $("pauseExampleBtn").addEventListener("click", () => setPauseInputs({ sentence: 0, line: 100, paragraph: 200 }));
  $("advancedResetBtn").addEventListener("click", () => {
    const modelId = currentModelId();
    if (!modelId) return;
    delete ui.advancedSeedByModel[modelId];
    const input = $("advancedSeed");
    if (input) input.value = "";
    updateAdvancedEffective(visibleAdvancedControls(currentGenerationCaps()), currentGenerationCaps(), modelId);
  });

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
    if (!model || modelIsOther(model)) return;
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
    const cleanup = modelCleanupState(model);
    if (!cleanup.visible) return;
    const ok = window.confirm(t(cleanup.partial ? "model.cleanupConfirm" : "model.deleteConfirm", { name: modelName(model) }));
    if (!ok) return;
    const result = await action("/api/models/delete", { model_id: model.id });
    if (result) showToast(t(cleanup.partial ? "model.cleanupToast" : "model.deletedToast", { name: modelName(model) }));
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
    applyPronunciationResult(result);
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
    applyPronunciationResult(result);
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

  const pronImportBtn = $("pronImportBtn");
  pronImportBtn.disabled = true;
  pronImportBtn.addEventListener("click", () => { if (!pronImportBtn.disabled) $("pronImportFile").click(); });
  $("pronImportFile").addEventListener("change", async () => {
    const input = $("pronImportFile");
    const file = input.files && input.files[0];
    input.value = "";
    if (!file) return;
    if (!ui.pronLoaded || ui.pronLoading) { showError(t("pron.notLoaded")); return; }
    if (file.size > MAX_IMPORT_BYTES) { showError(t("import.tooLarge")); return; }
    let payload;
    try {
      payload = JSON.parse(await file.text());
    } catch (err) {
      showError(t("pron.importInvalid"));
      return;
    }
    const current = (ui.pronEntries || []).length;
    if (current > 0 && !window.confirm(t("pron.importConfirm"))) return;
    const result = await action("/api/pronunciation/import", { export: payload });
    if (!result) return;
    applyPronunciationResult(result);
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
    const result = await pushSelection({ language: lang, voice_id: ui.voiceId || null });
    // The server filters voices by language, so the refreshed snapshot carries the options
    // and chosen voice for the new language.
    const updated = activeInfo();
    const selection = (ui.snapshot && ui.snapshot.selection) || {};
    const currentLang = selection.language || ui.language;
    ui.language = currentLang;
    const voices = updated ? voicesForLanguage(updated, currentLang) : [];
    const selectedVoice = selection.voice_id || "";
    if (selectedVoice && voices.some((v) => v.id === selectedVoice)) ui.voiceId = selectedVoice;
    else if (!voices.some((v) => v.id === ui.voiceId)) ui.voiceId = voices.length ? voices[0].id : "";
    rebuildVoiceOptions();
    $("voiceSelect").value = ui.voiceId;
    $("voiceField").hidden = !showVoiceField(updated, currentLang);
    if (result) await applyVoiceSpeed(voices.find((v) => v.id === ui.voiceId) || null);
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
  // Same max text length as backend AppService (MAX_PREPARED_TEXT_CHARS = 200,000).
  const MAX_TEXT_CHARS = 200000;
  const TEXT_TOO_LONG_MESSAGE = "Der Text ist zu lang (höchstens 200.000 Zeichen).";
  // Reject oversized JSON imports before file.text() loads them; stays below the 36 MB request body limit.
  const MAX_IMPORT_BYTES = 25 * 1024 * 1024;
  // Clone exports embed base64 audio (~4/3 of the 25 MB audio cap), so allow up to 35 MB.
  const MAX_CLONE_IMPORT_BYTES = 35 * 1024 * 1024;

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
        texts.push(normalizeNewlines(text));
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
  $("speakBtn").addEventListener("mousedown", (event) => event.preventDefault());
  $("speakBtn").addEventListener("click", onSpeak);
  $("prepareBtn").addEventListener("click", onPrepareChapter);
  $("pauseBtn").addEventListener("click", onPauseToggle);
  $("stopBtn").addEventListener("click", onStop);
  $("modelSearch").addEventListener("input", (e) => { ui.search = e.target.value || ""; renderModels(); renderSelectedModel(); });
  for (const chip of document.querySelectorAll(".chip")) {
    chip.addEventListener("click", () => { ui.filter = chip.dataset.filter; renderModels(); renderSelectedModel(); });
  }
  $("activeModelSelect").addEventListener("change", onActiveModelChange);
  $("modelInfoBtn").addEventListener("click", openModelInfo);
  $("modelInfoCloseBtn").addEventListener("click", closeModelInfo);
  $("modelInfoDialog").addEventListener("click", (event) => {
    if (event.target === $("modelInfoDialog")) closeModelInfo();
  });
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
  $("shutdownBtn").addEventListener("click", async () => {
    const ok = window.confirm(t("confirm.shutdown"));
    if (!ok) return;
    takeOwnedStartsForStop();
    stopLocalPlayback(false);
    stopFilePlayback();
    try { await api("/api/shutdown", {}); } catch (err) { /* server may close the connection */ }
    ui.shutdown = true;
    clearTimeout(ui.pollTimer);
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
  // Best effort: stop only this tab's own started request(s) when leaving the page.
  window.addEventListener("pagehide", () => {
    stopFilePlayback();
    if (!TOKEN || !ownedStarts.size) return;
    const owned = Array.from(ownedStarts.values());
    nextStartEpoch();
    ownedStarts.clear();
    stopPrepareHeartbeat();
    stopLocalPlayback(false);
    for (const start of owned) {
      try {
        fetch("/api/stop", {
          method: "POST", keepalive: true,
          headers: {
            "X-App-Token": TOKEN,
            "X-Chapter-Session": CHAPTER_SESSION,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ request_id: start.request_id }),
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
  renderFilePlayer();
  $("uiLangSelect").value = UI_LANG;
  switchTab(ui.tab);
  initDesignBuilder();
  boot();
})();
