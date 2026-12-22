# RealTTS Portable

**Version 1.4** · Portable Windows text-to-speech application with a browser interface and client-side audio playback.<br>
License: MIT (see [`LICENSE`](LICENSE)) for the original RealTTS Portable source code; third-party components and models keep their own licenses.

RealTTS Portable bundles a Python runtime, native TTS engines, and a local web UI in one folder. It runs offline after the models are downloaded, needs no account, and sends no telemetry. Audio is always played in the browser of the client PC that has the web interface open (Web Audio API), so the server itself does not need an audio output device.

## Features

- **Six-tab browser UI** with a left navigation menu (English / German):
  - **Read** (*Vorlesen*) - **Active model** dropdown listing all locally installed models (empty at start; no model is loaded or activated automatically at startup - loading happens on Play/Prepare, when selecting a model in the dropdown, or via **Load as active** in the Model Library), text editor, symbol-only Play/Pause/Stop buttons, **Read from here**, **Prepare text**, speaking speed, volume, language, voice and voice style, with the current status shown in the status bar. The Read tab has no separate chapter list.
  - **Model Library** (*Modellbibliothek*) - own tab with search, filters **All / Installed / CPU / GPU**, model list, **Download**, **Load as active**, **Info**, **Verify**, **Delete** and **Repair (download again)**. The Info dialog shows size, languages, features (e.g. Voice Cloning), license, note, requirements and source.
  - **Clone & Design** - manage reference voices and voice profiles, upload recordings for voice cloning, build OmniVoice voice profiles from attributes (gender, age, pitch, style, accent, Chinese dialect), and set a default speaking speed per created voice that is applied automatically when the voice is selected.
  - **Pronunciation Dictionary** - define server-side word/phrase replacements for pronunciation, with optional case sensitivity, per-entry audio test, deletion, and JSON export/import.
  - **Files** (*Dateien*) - persistent prepared audio files under `cache/prepared_files` that survive a restart, shown with filename, preview, duration, size and date; **Play** plays the stored WAV unchanged, **Download** saves it under its filename, **Delete** asks for confirmation. The access token is sent only in the `X-App-Token` header; the Content Security Policy allows `media-src 'self' blob:`.
  - **Settings** (*Einstellungen*) - interface language (English default, German selectable), playback pre-buffer switch and size, reading pauses for sentence, line and paragraph boundaries, and the **Advanced voice settings** section at the bottom. UI preferences are stored in the browser.
- **Bilingual interface** (English / German) with light and dark themes.
- **GitHub link & version** - the sidebar shows the GitHub link together with the current application version.
- **Client-side playback** - the server produces 24 kHz mono PCM chunks; the browser pulls them via long-poll and plays them with the Web Audio API. Pause, resume, stop, volume, and pitch-preserving WSOLA speed changes work during playback.
- **Playback modes** - a **Live / Balanced** switch next to the theme toggle. **Live** is the default on-demand synthesis; **Balanced** is experimental and adds no extra GPU waits. Switching mode never happens silently. See [Long-form reading](#long-form-reading).
- **Long-form reading and prepared files** - **Read from here** starts at the caret or selection; **Prepare text** synthesizes paragraph by paragraph (each whole paragraph in one synthesis call) and writes the configured speaking speed (WSOLA) and reading pauses at existing paragraph boundaries into a stored WAV file named `YYYY_MM_DD_<first 4 seed digits>.wav` (e.g. `2026_12_22_1234.wav`). The Files player plays that WAV unchanged, so speed and pauses are never applied twice. See [Long-form reading](#long-form-reading).
- **Opt-in local diagnostics** - off by default; enable local timing and optional GPU counter logs with `REALTTS_PERFORMANCE_LOG=1`, disable GPU sampling with `REALTTS_PERFORMANCE_GPU=0`. GPU logging includes the GPU UUID for device attribution; review local log files before sharing them.
- **Backend selection and opt-in components** - OmniVoice GPU models default to CUDA with Vulkan fallback (CPU only when explicitly selected); a Qwen candidate DLL set under `bin/qwen-cuda/` (test-only, `REALTTS_QWEN_CANDIDATE=1`) and a separate OmniVoice Fast EXE pair under `bin/omnivoice-fast/` (explicit `REALTTS_OMNIVOICE_FAST=1`) stay opt-in. `bin/omnivoice/` stays byte-identical. See [Backend selection and optional candidates](#backend-selection-and-optional-candidates).
- **Current sentence highlight** - while reading aloud, the sentence currently being spoken is highlighted in the text editor, following actual audio playback (including pause/resume), and cleared when playback stops or finishes.
- **Drag & drop text files** - drop one or more text files (`.txt`, `.md`, `.csv`, `.json`, `.log`, script/source text, etc., max. 2 MB each) onto the text editor to load their content; multiple files are joined with a blank line and non-text files are rejected with a message.
- **Built-in GitHub updater** - `Update.bat` (separate from `Start.bat`) resolves the latest commit on `main` to an exact commit SHA, verifies TLS using the Windows certificate store plus the bundled Mozilla CA bundle (`app/cacert.pem`, with verified Windows `curl.exe` as fallback and HTTPS only including redirects), stages the changed managed files for that commit, verifies each downloaded file's Git blob hash before installing anything, and preserves all user data, settings, models, voices, and the embedded Python runtime.
- **Streaming and sentence handling** - sentence-wise synthesis with a resident OmniVoice server and optional pre-buffer (about 4 s of audio) for OmniVoice and Qwen3-TTS to avoid pauses between sentences.
- **Voice cloning** – upload a clean reference recording (WAV/FLAC/OGG, 1–60 s, max 25 MB) with optional transcript for Qwen (required for OmniVoice). Cloned voices can be exported to and imported from portable JSON files (`.realtts-clone.json`, audio embedded as Base64). Designed voice profiles are stored on the server as well, but are not exportable.
- **Model library** – own **Model Library** tab with search, filters All / Installed / CPU / GPU, download with progress and resume, SHA-256 verification, load as active, repair and delete, plus an Info dialog.
- **Local or LAN server mode** – localhost-only by default, or shared in the local network via `config/config.yaml` with access-token login.
- **Privacy** – no telemetry; runtime data (cache, logs, settings, access token, voices) stays local. Release packages contain no private data; local build paths were removed from the seven release binaries (generic build path), while `bin/omnivoice/` may contain upstream CI paths (`runneradmin`) and is not a local build path.

## Long-form reading

The reading workspace adds cursor starts, reading pauses, **Prepare text** for persistent prepared files, and two explicit playback modes. Live stays the default; switching mode never happens silently. Existing manual buffering, voice and playback preferences keep working.

### Read from here (cursor)

- **Play** reads from the start of the editor text. **Read from here** / **Ab hier vorlesen** starts at the caret; with a selection it starts at the selection's left edge and reads to the end of the document.
- Clicking in the editor only moves the caret; playback starts only on an explicit button or the existing keyboard shortcut.
- Leading and trailing whitespace is trimmed from the submitted suffix, while highlight positions map back to the original document. If the cursor is at the end or only whitespace follows, the UI reports "No text after cursor." and sends no request.
- Stop leaves the editor content, selection and scroll position untouched.

### Playback modes

- **Live (default)** keeps the existing on-demand synthesis, manual buffer switch/size and voice preferences unchanged.
- **Balanced (experimental)** is selected with the **Live / Balanced** switch next to the theme toggle and sends scheduling feedback to the local server once per second during playback. Playback continues if feedback fails. This build retains the configured startup buffer for all voices and disables extra GPU waits: the sustained slowdown simulation showed additional gaps. See [`tests/VALIDATION.md`](tests/VALIDATION.md).
- Persistent audio is produced only by **Prepare text** and replayed in the **Files** tab; the Read tab has no chapter list.

### Reading pauses

Settings → Reading pauses adds silence after sentence, line and paragraph boundaries in whole milliseconds (0–10,000 ms; default 0). One boundary yields exactly one pause, with priority paragraph over line over sentence — values are never summed. Zero means no added silence; there is no leading or trailing pause. Only a real period sentence boundary (including closing quotes) counts, so question marks, exclamation marks, ellipses, abbreviations, decimals and artificial length splits do not add the sentence pause. A single newline between non-empty lines is a line boundary; a blank or whitespace-only line is a paragraph boundary. Natural engine silence is preserved; this setting only adds silence and never trims it. Speed changes do not stretch pauses. Pause settings are stored per browser. For **Prepare text**, pauses are written into the stored WAV only at actual paragraph boundaries (see below); for live playback they are applied during streaming.

### Prepare text and prepared files

- **Prepare text** / **Text vorbereiten** synthesizes the editor text paragraph by paragraph: each whole paragraph is sent as one synthesis call. The configured **Speaking speed** (WSOLA) and the configured reading pauses are baked into the stored WAV. Pauses are inserted only at actual segment/paragraph boundaries; sentence or line pauses inside a paragraph are not inserted because synthesis works per paragraph.
- The prepared file is saved under `cache/prepared_files` and survives a restart. Its filename is `YYYY_MM_DD_<first 4 seed digits>.wav` (local date), for example `2026_12_22_1234.wav`. The seed is either the explicitly entered seed or a random seed per prepare job; for seed-capable models (OmniVoice, Qwen) the seed is also passed to synthesis.
- The **Files** tab lists prepared files with filename, preview, duration, size and date. **Play** plays the stored WAV unchanged (no second speed or pause pass), **Download** saves it under its filename, and **Delete** asks for confirmation before removing it.
- Prepared file requests send the access token only in the `X-App-Token` header; the server Content Security Policy allows `media-src 'self' blob:` for playback.

### Advanced voice settings

**Advanced voice settings** is a normal section at the bottom of the Settings tab (always expanded, no toggle) and is shown only when the **loaded** model supports seeds (OmniVoice and Qwen; Piper exposes none). It offers a fixed **Seed** (integer 0–2147483647). Leaving the seed empty uses a random seed for each generation; entering an integer sends that fixed seed. **Reset** clears the input. Invalid values (fractions, booleans, out-of-range numbers) are rejected before queueing, and unsupported options are not exposed. Other sampler fields, repeated-line variation, postprocessing, silence trimming and other unverified controls are not exposed.

### Backend selection and optional candidates

Qwen continues to use its bundled `qwentts.cpp` 0.2.0 (ABI 5) CUDA runtime from `python_embeded/`. OmniVoice GPU models default to CUDA with Vulkan fallback (`auto`), using the verified `bin/omnivoice-cuda/ggml-cuda.dll` and the device check; CPU is selected only explicitly (`REALTTS_OMNIVOICE_BACKEND=cpu`) or for CPU models. There is no automatic CPU fallback for GPU models: if CUDA and Vulkan both fail, synthesis stops with a clear error. The Qwen candidate and OmniVoice Fast remain explicit opt-ins.

- **Qwen candidate (test/A-B only):** `bin/qwen-cuda/` contains exactly five DLLs: `qwen.dll`, `ggml.dll`, `ggml-base.dll`, `ggml-cpu.dll` and `ggml-cuda.dll`. The adapter passes `QwenEngine(library_path=...)` only in a fresh test process started with `REALTTS_QWEN_CANDIDATE=1` and only after all five files pass the separately pinned SHA-256 pre-check. Without the variable, the original runtime is used. If `REALTTS_QWEN_CANDIDATE=1` is set but any of the five files is missing, extra, unpinned or mismatched, candidate loading fails with an error (fail-closed); there is no silent fallback to the original runtime. Unset the variable and start a fresh process to return to the original. Do not delete bundled DLLs manually: the updater does not re-download unchanged files, so a removed file must be restored from the release archive or a fresh extraction. `python_embeded/` is never modified.
- **OmniVoice backend:** `REALTTS_OMNIVOICE_BACKEND` accepts `auto` (default), `vulkan`, `cpu` and `cuda`. `auto` and `cuda` try CUDA first (only when `bin/omnivoice-cuda/ggml-cuda.dll` matches its separately pinned SHA-256 and the device qualifies; planned target compute capability 7.5, e.g. RTX 2070 SUPER, broader hardware unverified), then Vulkan; both require the verified plugin/device path. `vulkan` uses Vulkan only; `cpu` uses CPU only. There is **no automatic CPU fallback** for GPU models; if CUDA and Vulkan both fail, a clear error is raised. A failed backend is skipped for the rest of the session. The original files under `bin/omnivoice/` and its `checksums.sha256` stay byte-identical; the shared NVIDIA runtime remains in `python_embeded/` (no second cuBLAS copy). Return to the default by setting `REALTTS_OMNIVOICE_BACKEND=auto` (CUDA then Vulkan) or explicitly `vulkan`/`cpu` in a fresh process; do not delete bundled DLLs manually (the updater does not re-download unchanged files).
- **OmniVoice Fast (opt-in, variant B):** `bin/omnivoice-fast/` contains exactly two separately built EXEs (`omnivoice-tts-windows-x86_64.exe`, `tts-server-windows-x86_64.exe`), four VC runtime DLLs (`msvcp140.dll`, `vcruntime140.dll`, `vcruntime140_1.dll`, `vcomp140.dll`) byte-identical to `bin/omnivoice/`, and a six-entry `checksums.sha256`. Provenance: `omnivoice.cpp df5059a (2026-12-22)` and GGML `d5152bf4`. Start a fresh process with `REALTTS_OMNIVOICE_FAST=1` to select this pair; without the variable every path stays on the original `bin/omnivoice/` build. With the variable, generation and adapter share one freshly verified path pair: Fast pins, six manifest entries, exact directory contents for Fast **and** original folders, plus the CUDA plugin check when selected. Child processes use `bin/omnivoice/` as working directory and prepend it to the cleaned `PATH` so shared GGML/Vulkan/CPU modules load from the unchanged originals. An invalid Fast installation, extra/linked file, missing/mismatched pin or manifest, or unconfirmed `checksums.sha256` fails with a clear error and no Fast process starts; there is no silent fallback to the original or to another backend on trust errors. `bin/omnivoice/` (21 files) and its manifest remain byte-identical and are required; no second cuBLAS copy is added. To roll back, unset `REALTTS_OMNIVOICE_FAST` and start a fresh process; do not delete Fast or original DLLs manually (the updater does not re-download unchanged files).
- **Limits:** The Qwen candidate is not a default and is intended for controlled A/B tests only. OmniVoice Fast is opt-in; CUDA is the OmniVoice default only with the verified plugin and supported device, with Vulkan fallback and no automatic CPU fallback; only compute capability 7.5 (RTX 2070 SUPER) is the planned CUDA test target, and broader hardware support, other quantizations/languages and long-form stability are unverified. Fast validation covers 10- and 30-sentence comparisons with byte-identical PCM in both backend orders (30-sentence A/B: +88.43 % CUDA and +69.99 % Vulkan corrected active time); human listening and broader GPU/model coverage remain open (see [`tests/VALIDATION.md`](tests/VALIDATION.md)). Empty or unconfirmed SHA-256 pins disable the optional component (fail-closed); no hash is taken from a bundle manifest. Existing models, voices and settings are not migrated or changed.
- **Qwen environment variables:** Unset `QWENTTS_CPP_CUDA_LIBRARY_PATH` before starting either Qwen build. The original build also requires `QWENTTS_CPP_LIBRARY` and `QWEN_LIBRARY_PATH` to be unset. The candidate uses an explicit library path and ignores those two variables.
- **Package build:** optional bundles are validated by `package_release.py` automatically when files exist under `bin/qwen-cuda/`, `bin/omnivoice-cuda/` or `bin/omnivoice-fast/`, or when forced with `--with-qwen-cuda`, `--with-omnivoice-cuda` or `--with-omnivoice-fast`. Expected content is exactly the five Qwen DLLs, `bin/omnivoice-cuda/ggml-cuda.dll`, or the seven Fast entries (two EXEs, four VC runtime DLLs and `checksums.sha256`); no subfolders, symlinks or junctions. Missing, unknown or mismatched files, an activated bundle without valid pins, or a Fast manifest whose six entries disagree with the EXE/DLL pins abort the build. Pins come from the single trusted source `app/core/generation.py` (`QWEN_CANDIDATE_SHA256`, `OMNIVOICE_CUDA_PLUGIN_SHA256`, `OMNIVOICE_FAST_BINARY_SHA256`, `OMNIVOICE_FAST_MANIFEST_SHA256`), read only as simple literal constants via AST without importing or executing the source file. `python_embeded/` is copied without `__pycache__`, `.pytest_cache`, `.pyc`, `.pyo` and `.part`.

### Session chapter store, prepared files and protected starts

- Each browser tab creates a random 32-hex chapter session token in memory; it is never written to localStorage, sessionStorage or disk.
- Reloading or closing a tab asks the server to stop that tab's own job. If the tab disappears without sending the request, the server cancels its browser-initiated preparation after five minutes without a check-in. A suspended tab may also miss this deadline. Pressing Stop manually in another tab can still stop the current job.
- Prepared WAV files are persistent: they are stored under `cache/prepared_files` and remain listed in the **Files** tab after a restart. Temporary session chapter data is stored under `cache/chapter_store/session-*` for the current server session and is removed on shutdown or cleared at the next start. If a file is locked, cleanup may have to wait until a later start.
- Session chapter APIs require the tab's session header (`X-Chapter-Session`). Foreign sessions cannot list, replay, cancel or delete another tab's session chapters, and replay audio/finish requests are bound to the owning session; foreign chapters behave like unknown ones. Prepared file requests send the access token only in the `X-App-Token` header.
- Allow about 173 MB per hour for 24 kHz mono PCM. Completed session takes across all tabs share a 4 GiB budget. A new render can temporarily use another 4 GiB and requires 512 MiB of free space to remain. A successful preparation may evict older unused session takes from any tab. A failed preparation leaves previous takes available.
- Starts are guarded: server startup keeps the single-instance lock per portable folder, refuses a busy port instead of silently choosing another, and server mode keeps token authentication. Playback never starts merely from a click in the editor, and modes never switch silently.

### Privacy, stop and cancellation

- No telemetry is sent externally. Runtime data (cache, logs, settings, access token, voices) stays local. The optional local diagnostics record numeric timings/counters, safe opaque utterance IDs and, while GPU sampling is active, the GPU UUID for device attribution; source text, spoken text, reference recordings, credentials, voice instructions and file paths are deliberately excluded. Review local log files before sharing them.
- Browser timing is off by default. In the browser console, `window.realttsEnableDiagnostics(true)` enables a 400-event in-memory log for this tab. `window.realttsPlaybackEvents()` returns a copy. `window.realttsEnableDiagnostics(false)` stops recording and clears it. `first_output_estimate` uses the Web Audio clock and reported device latency. Confirm audible timing with loopback.
- **Stop** aborts local Web Audio scheduling and the server job, clears highlights and keeps the editor text/selection/scroll. **Delete** in the Files tab removes a prepared file after confirmation. Stopping a live job does not delete prepared files.
- By default diagnostics and prepared files use `logs/` and `cache/`. Keep these folders in place during playback. Use the Files tab to delete individual prepared files or shut down the app before cleaning up files.

### Diagnostics

Diagnostics are off by default and start no external process while off. Enable or disable them with environment variables before `Start.bat`:

```powershell
# PowerShell: write bounded local diagnostics to logs\performance.jsonl
$env:REALTTS_PERFORMANCE_LOG = "1"
# optional: disable the 1 Hz read-only GPU sampler
$env:REALTTS_PERFORMANCE_GPU = "0"
.\Start.bat

# turn diagnostics off again (0, false, no, off, or unset)
$env:REALTTS_PERFORMANCE_LOG = "0"
```

```bat
:: cmd.exe equivalent
set REALTTS_PERFORMANCE_LOG=1
set REALTTS_PERFORMANCE_GPU=0
Start.bat
```

`REALTTS_PERFORMANCE_LOG=1` writes `logs/performance.jsonl` (rotated at 2 MB to `performance.jsonl.1`); a file or directory path is also accepted. `REALTTS_PERFORMANCE_LOG=0` or unset disables recording. GPU sampling is read-only (`nvidia-smi` counters), starts lazily only after diagnostics are enabled, and is disabled with `REALTTS_PERFORMANCE_GPU=0`. While GPU sampling is active, each `gpu_sample` entry includes the GPU UUID (`gpu_uuid`) for device attribution; this is not a numeric-only log. The log stays local and is never sent externally; review the log files before sharing them. Missing counters or driver failures are ignored, and the sampler never changes clocks, fan or power limits.

### Disabling features and rollback

- **Live default:** switch Playback mode back to Live; no data migration is involved. Balanced is experimental and adds no extra GPU waits in this build. The mode choice is only a browser preference (`localStorage` key `realtts-playback-mode`).
- **Reading pauses:** click Reset pauses (0/0/0) or clear the browser preference (`realtts-pauses-v1`).
- **Advanced seed:** click Reset or leave the seed empty; it is kept in tab memory only, and an empty field means a random seed per generation.
- **Prepared files:** delete individual files in the **Files** tab (with confirmation); temporary session chapters are removed automatically. Disabling diagnostics or switching modes never deletes saved voices, models, prepared files or settings.
- **Optional components and backend routing:** start a fresh process with `REALTTS_QWEN_CANDIDATE` and `REALTTS_OMNIVOICE_FAST` unset. `REALTTS_OMNIVOICE_BACKEND=auto` selects CUDA (verified plugin/device required) then Vulkan; set `vulkan` or `cpu` explicitly to force that backend. `python_embeded/` and `bin/omnivoice/` stay unchanged. Do not delete bundled DLLs manually: the updater does not re-download unchanged files, so a removed file must be restored from the release archive or a fresh extraction.
- **OmniVoice Fast rollback:** unset `REALTTS_OMNIVOICE_FAST` and start a fresh process. Without the variable the original `bin/omnivoice/` pair is selected again; `bin/omnivoice/` and `bin/omnivoice-fast/` stay unchanged, and no file needs to be deleted.
- **Updater rollback:** the updater keeps backups under `cache/update-*/backup` and restores changed files if applying an update fails; if restoration is incomplete it keeps the backup folder and names it in the error. For a manual rollback, close the app, restore the previous release files (`app/`, `bin/`, `tests/`, launchers) from the previous release ZIP or backup while keeping `config/`, `voices/`, `models/` and user data, then start `Start.bat`.
- **Full 1.4 rollback to 1.3.1:** close RealTTS, stop own servers, and reopen the previous 1.3.1 folder or a fresh extraction of the 1.3.1 ZIP (recommended; a clean byte-level 1.3.1 tree is easiest this way). For an in-place rollback, restore `app/`, `bin/`, `tests/`, `README.md`, `Start.bat`, `Update.bat`, `package_release.py`, `config/models.json` and `LICENSE` from the 1.3.1 ZIP, keep `config/config.yaml`, `config/settings.json`, `config/access_token.txt`, `models/`, `voices/`, `logs/` and `cache/`, and set `.realtts-commit` to `9e546f0ea10bf6840acbd4692f2ef205be9bf1ee` if the updater will be used again. Extra 1.4-only `bin/` folders are not used by 1.3.1; do not delete individual DLLs manually, because the updater does not re-download unchanged files. `python_embeded/` was never changed. Delete `config/access_token.txt` to rotate the token before sharing a folder.
- Validation evidence, baseline numbers and outstanding physical release gates are recorded in [`tests/VALIDATION.md`](tests/VALIDATION.md). Software timing is not a substitute for audible loopback or native GPU measurements.

## Included engines and models

Model weights are **not** bundled in this repository. They are downloaded on demand through the Model Library from pinned Hugging Face URLs and verified by SHA-256.

| Engine | Models in the catalog | Languages / voices | Runtime |
| --- | --- | --- | --- |
| **OmniVoice** (k2-fsa/OmniVoice) | 4 variants: BF16, Q8_0, Q4_K_M, F32 | 20 languages exposed in the UI, 6 voice presets, Voice Cloning and voice profiles | Native `omnivoice.cpp` (CUDA default with Vulkan fallback; CPU only explicitly; optional Fast EXE pair), 24 kHz mono |
| **Qwen3-TTS** | 5 variants: 0.6B CustomVoice Q8, 1.7B CustomVoice Q4/Q8, 1.7B VoiceDesign Q4, 1.7B Base Q4 | 10 languages; CustomVoice speakers, voice design, voice cloning | Native `qwentts.cpp` via RealtimeTTS (NVIDIA CUDA 12; optional `bin/qwen-cuda/` candidate only for controlled tests) |
| **Piper** (backup, CPU) | 6 voices: Kerstin & Thorsten (German), Kristin & Joe (English), Claude (Spanish), Siwis (French) | 4 languages, single voices, 22.05 kHz | `piper-tts` + ONNX Runtime |

OmniVoice Q8_0 is the recommended default; BF16 offers higher precision, Q4_K_M is the smallest variant, and F32 is intended for reference/debugging. The native OmniVoice runtime binaries are included under `bin/omnivoice/`; model files are stored under `models/`.

## Requirements

- Windows 10/11 x64, a modern browser with Web Audio API, and speakers/headphones on the client PC.
- Allow 1.5 GB for the extracted portable folder, plus room for the ZIP, prepared files and the models you choose (Piper ~60–110 MB each, OmniVoice ~659 MB–3.19 GB, Qwen ~1.2–2.3 GB).
- **Piper:** CPU only, no special GPU required.
- **OmniVoice:** NVIDIA GPU with a compatible driver and the verified `bin/omnivoice-cuda/ggml-cuda.dll` is the default CUDA path (planned target compute capability 7.5, e.g. RTX 2070 SUPER), with Vulkan fallback; CPU is selected only explicitly (`REALTTS_OMNIVOICE_BACKEND=cpu`) and there is no automatic CPU fallback for GPU models. No CUDA toolkit or PyTorch is needed. The separate Fast EXE pair under `bin/omnivoice-fast/` is opt-in only (`REALTTS_OMNIVOICE_FAST=1` in a fresh process) and keeps the original `bin/omnivoice/` files unchanged.
- **Qwen3-TTS:** NVIDIA GPU with Compute Capability 7.5 or newer and a CUDA-12-capable driver. AVX2/FMA/F16C/BMI2 CPU is required. No CUDA toolkit or compiler is needed. The optional `bin/qwen-cuda/` candidate is for controlled tests only (`REALTTS_QWEN_CANDIDATE=1`) and is never activated automatically.

## Quick start

1. Extract or clone this folder to a writable location.
2. Double-click `Start.bat`. A console window shows the local address (default `http://127.0.0.1:8765/`) and opens it in the default browser. Keep the console window open while using the app. Only one instance can run per portable folder: a second `Start.bat` reports that RealTTS is already running and exits instead of starting a second server; if the configured port is busy, the start fails with a message instead of silently choosing another port (only `port: 0` in `config/config.yaml` selects a free port automatically).
3. Open the **Model Library** tab, select a model, click **Download**, and then **Load as active** (or pick an installed model in the **Active model** dropdown on the **Read** tab; nothing is loaded automatically at startup).
4. Choose language and voice, enter text, and click the Play button (or place the cursor and click **Read from here**). Use **Prepare text** to render a persistent WAV file that appears in the **Files** tab.
5. Use the **Clone & Design** tab to add reference voices or create voice profiles, **Settings** to switch the interface language, toggle the playback buffer, configure reading pauses or set the advanced seed (shown only when the loaded model supports seeds), and the **Files** tab to replay or download prepared audio.

No system Python installation is required; `Start.bat` uses the bundled `python_embeded\python.exe`.

> **Repository note:** `python_embeded/` is present in the release folder and in the release archive, but it is excluded from Git via `.gitignore` because two bundled DLLs (NVIDIA cuBLAS and llvmlite) exceed GitHub's 100 MB per-file limit. To run from a fresh clone, extract the portable release archive next to `Start.bat`, or use Git LFS for those DLLs.

### Updating from GitHub

Close RealTTS Portable, then double-click `Update.bat` (or run `Update.bat --check` to only check without installing, or `Update.bat --yes` to install without prompting).

- Queries the latest commit on `main` of `https://github.com/truekry/RealTTS-Portable`, resolves it to an exact commit SHA, and compares that SHA with the local `.realtts-commit` marker via the GitHub compare API. The compare call and all downloaded files are pinned to that exact commit SHA, not a moving branch name.
- **Verified TLS only:** Python verifies HTTPS connections using the Windows certificate store plus the bundled Mozilla CA bundle at `app/cacert.pem` (sourced from <https://curl.se/ca/cacert.pem>). If Python's trust chain fails, the updater falls back to Windows `curl.exe` with certificate and hostname verification enabled. Only HTTPS URLs are allowed, including redirects (`--proto =https --proto-redir =https`); `-k`, `--insecure`, and unverified SSL contexts are never used. If no verified connection can be established, the updater aborts with a clear error and links to the manual download on GitHub Releases.
- **Strictly newer only:** updates are installed only when GitHub `main` is a newer descendant of the local commit (`status: ahead`). If the remote is the same, older (`behind`), or history diverged, or the marker is missing/invalid, nothing is downloaded and no files are overwritten.
- **Minimal download with integrity check:** only files changed between the local commit and the target commit that are part of the managed source scope (`app/`, `bin/`, `tests/`, `config/models.json`, `config/config.yaml`, `README.md`, `Start.bat`, `Update.bat`, `package_release.py`, `LICENSE`) are downloaded individually from `raw.githubusercontent.com` at the exact commit SHA. Unchanged files are never downloaded. All downloads are staged in a temporary folder under `cache/update-*/` and checked against the Git blob SHA-1 reported by GitHub before any target file is replaced; an interrupted download, missing commit/hash, or hash mismatch aborts with all local files and the marker unchanged.
- **Config preservation:** `config/config.yaml` is only installed when it does not exist locally; an existing `config.yaml` is always skipped so local settings are never overwritten by an update.
- **Safe rollback:** if applying a file fails, all changed files are rolled back best-effort (files already matching their backup are skipped, newly created files are removed again, and the marker is restored). If a file cannot be restored (for example because it is locked), the remaining files are still processed and the backup folder under `cache/update-*/backup` is kept and named in the error message instead of being deleted.
- **Commit marker last:** `.realtts-commit` is updated only after every downloaded file has been verified and all file replacements/removals have succeeded.
- **Self-update:** the updater also replaces `Update.bat` and `package_release.py`. `Update.bat` replaces itself while running: the current updater window finishes with the old lines, and the next `Update.bat` run uses the new version. If Windows blocks replacing the running batch file, the update reports an error and rolls back.
- Preserves user data: `config/settings.json`, `config/access_token.txt`, `config/config.yaml` (existing), `voices/`, `models/`, `logs/`, `cache/` (except temporary update staging), `python_embeded/`, and `.git/`.
- The embedded Python runtime (`python_embeded/`) is never replaced by `Update.bat`. A 1.3.1 installation updated in place to 1.4 keeps its original Qwen runtime; new optional DLL bundles under `bin/` (if present in the target commit) are added as separate files. Use the fresh 1.4 release ZIP for an exact 1.4 installation and keep the previous folder for rollback.
- Requires an internet connection; `--check` only reports the remote commit and the list of changed managed files and never modifies files.

#### Manual update (including upgrading from 1.2 or 1.3)

The updater shipped with RealTTS Portable 1.2 and 1.3 could fall back to an unverified TLS connection. Do not use that old `Update.bat` to upgrade from 1.2 or 1.3. Instead, perform a manual ZIP update:

1. Close RealTTS Portable completely (close the `Start.bat` console window).
2. Download the corrected release ZIP (`RealTTS-Portable-<version>-win64.zip`) from the [GitHub Releases page](https://github.com/truekry/RealTTS-Portable/releases/latest) in your browser.
3. Extract the ZIP into a **new, empty folder**; do not extract it over the old folder.
4. Copy your existing user data from the old folder into the same paths in the new folder:
   - `config/settings.json` (active model, volume, speed, and other runtime settings)
   - `config/access_token.txt` (if present; otherwise a new token is generated on first start)
   - `config/config.yaml` **only if you customized it** (for example server mode, bind address, port, or a fixed access token); otherwise keep the new default
   - `voices/` (uploaded reference voices, saved voice profiles, and `pronunciation.json`)
   - `models/` (downloaded model weights; you can move instead of copy to avoid using extra disk space)
   - optionally `logs/` if you want to keep old logs
5. Leave `app/`, `bin/`, `tests/`, `Update.bat`, `package_release.py`, `README.md`, `Start.bat`, `python_embeded/`, and `.realtts-commit` from the new ZIP in place. Do not copy `cache/`, `.realtts-commit`, or the old program files from the old folder.
6. Start the new folder with `Start.bat`, check that your voices and models are listed and your settings are applied, then remove the old folder when you no longer need it.

Browser-stored UI preferences (interface language and playback buffer) stay in the browser's `localStorage` for the same server address; they do not need to be copied.

### Creating a clean release package

Do not copy or zip the working/release folder directly; a clean release must be built with `package_release.py`. After the first start the folder contains local runtime data such as `config/access_token.txt`, `config/settings.json`, `logs/`, saved voices and profile JSON in `voices/`, and downloaded models in `models/`.

Build a clean release folder from the Git-tracked files plus `python_embeded` (runtime data, secrets, settings, logs, cache, model and voice files are excluded; `python_embeded` cache folders `__pycache__`/`.pytest_cache` and `.pyc`/`.pyo`/`.part` files are skipped during the copy; tracked `.gitkeep` files and `config/models.json` / `config/config.yaml` are kept; a fresh `.realtts-commit` from the current Git `HEAD` is written for the updater):

```powershell
python_embeded\python.exe package_release.py --dest ..\RealTTS-Portable-1.4
python_embeded\python.exe package_release.py --dest ..\RealTTS-Portable-1.4 --zip
# optional: force and verify the optional bundles explicitly
python_embeded\python.exe package_release.py --dest ..\RealTTS-Portable-1.4 --zip --with-qwen-cuda --with-omnivoice-cuda --with-omnivoice-fast
```

- The packager refuses to build when tracked files have uncommitted changes (`git status --porcelain --untracked-files=no` is non-empty), so the release always matches its `.realtts-commit` marker. Commit or discard local edits first.
- `app/cacert.pem` (the Mozilla CA bundle used by the updater), the new core modules (`app/core/chapter_store.py`, `pacing.py`, `performance.py`, `generation.py`) and the static UI files under `app/web/static/` must be tracked in Git; the packager refuses to build a release without them.
- **Optional DLL bundles:** `bin/qwen-cuda/` must contain exactly `qwen.dll`, `ggml.dll`, `ggml-base.dll`, `ggml-cpu.dll` and `ggml-cuda.dll`; `bin/omnivoice-cuda/` must contain exactly `ggml-cuda.dll`; `bin/omnivoice-fast/` must contain exactly `omnivoice-tts-windows-x86_64.exe`, `tts-server-windows-x86_64.exe`, `msvcp140.dll`, `vcruntime140.dll`, `vcruntime140_1.dll`, `vcomp140.dll` and `checksums.sha256`. No subfolders, symlinks or junctions are allowed. A bundle is validated automatically as soon as files exist in its folder (tracked or untracked), or forced with `--with-qwen-cuda` / `--with-omnivoice-cuda` / `--with-omnivoice-fast`. Missing expected files (partial bundle), unknown extra files, subfolders, missing/invalid pins, or a hash mismatch abort the build before a destination is created. For the Fast bundle the six manifest entries are additionally checked against the six file pins.
- **Trusted hashes (single source):** SHA-256 pins live only in `app/core/generation.py` as `QWEN_CANDIDATE_SHA256` (dict of the five DLL names to SHA-256), `OMNIVOICE_CUDA_PLUGIN_SHA256` (string), `OMNIVOICE_FAST_BINARY_SHA256` (dict of all six Fast file names to SHA-256, including the four VC runtime DLLs) and `OMNIVOICE_FAST_MANIFEST_SHA256` (string for the six-entry `checksums.sha256`). `package_release.py` reads only these simple literal constants via `ast.literal_eval` when a bundle is present; it never imports or executes the source file, and it never reads hashes from the bundle folder or a manifest shipped with it. Empty, missing or malformed pins block an activated bundle (fail-closed). Pins are filled only from confirmed build manifests after independent verification. Candidate Fast values: `OMNIVOICE_FAST_BUILD = "omnivoice.cpp df5059a (2026-12-22)"`, `OMNIVOICE_FAST_MANIFEST_SHA256 = 05e53f9d82c9e6bc1690d53f1f634dbc910fcc0f40a9d4e1744dec3fbeee4a4f`.
- **Cache filtering:** while copying `python_embeded`, `__pycache__` and `.pytest_cache` directories and `.pyc`, `.pyo` and `.part` files are ignored, so local test caches do not enter the release archive. The source folder is not modified.
- The target folder must not exist as a non-empty directory, and the source folder (including its runtime secrets, user data and models) is never modified or deleted. The new folder is assembled in a temporary sibling directory and only renamed into place after all copies and the marker succeed; with `--zip`, the archive is written to a temporary file and only then replaces an existing `<dest>.zip`. A failed run therefore leaves no partial destination and keeps any previous archive.
- If this folder has already been copied or shared with its runtime data, rotate the access token: delete `config/access_token.txt` (and clear any fixed `access-token` in `config/config.yaml`) so a new token is generated on the next start.

### Server mode (LAN)

Edit `config/config.yaml`:

```yaml
server-mode: true
bind: "0.0.0.0"
port: 8765
access-token: ""   # empty = generate and store in config/access_token.txt
```

Other PCs open the address shown in the console (`http://<host>:8765/?token=…` or enter the token on the login page). Audio is played on each client PC. This is a single-user app: all clients share the same playback and selection state. HTTP is used without TLS; the token is transmitted in plain text on the local network.

## Configuration and data

- `config/config.yaml` – server mode, bind address, port, access token, open-browser behavior.
- `config/models.json` – pinned model catalog (URLs, revisions, sizes, SHA-256 checksums, licenses, capabilities).
- `config/settings.json` – active model, volume, speed and selections. UTF-8 files with or without a BOM are supported. Before replacing unreadable settings, RealTTS saves a copy as `config/settings.json.corrupt-<timestamp>`. If that backup fails, the original is preserved. To recover values, close the app and copy the valid entries from the backup into the current settings file. Keep these files private; temporary and recovery copies are excluded from release packages.
- `voices/` – uploaded reference voices and saved voice profiles on the server (not part of the release).
- `models/` – downloaded model weights and `.part` files for resumable downloads (not part of the release).
- `logs/`, `cache/` – runtime logs and caches (created on start); `cache/realtts.lock` is the single-instance lock held while the app runs. Prepared WAV files are persistent under `cache/prepared_files` (with a JSON index) and survive a restart until deleted in the **Files** tab. Temporary session chapters are stored under `cache/chapter_store/session-*` and are removed on shutdown or cleared at the next start. Optional diagnostics write `logs/performance.jsonl` (rotated to `performance.jsonl.1` at 2 MB) only when `REALTTS_PERFORMANCE_LOG` is enabled.
- `.realtts-commit` – commit marker of the last installed GitHub update (ignored by Git).
- Browser `localStorage` – UI language, theme, active tab, playback mode, reading pauses (`realtts-pauses-v1`), playback-buffer preference and size, and the access token in server mode. The chapter session token is kept only in tab memory and is never persisted.

## Repository layout

```text
RealTTS-Portable/
├─ Start.bat                  # Launcher for the portable Python runtime
├─ Update.bat                 # Separate updater launcher (checks GitHub main)
├─ package_release.py         # Builds a clean release folder/zip from Git files + python_embeded
├─ app/
│  ├─ main.py                 # Local HTTP server + browser UI launcher
│  ├─ update.py               # GitHub source updater (stdlib only, verified TLS)
│  ├─ cacert.pem              # Bundled Mozilla CA bundle for updater TLS verification
│  ├─ version.py              # Application version
│  ├─ core/                   # Settings, playback worker, audio processing, prepared files, chapters, pacing, diagnostics, generation, clones, designs
│  ├─ engines/                # Piper, Qwen3-TTS, OmniVoice adapters
│  ├─ model_manager/          # Catalog validation, resumable downloads, SHA-256 verification
│  └─ web/                    # HTTP API and static browser UI (HTML/CSS/JS, no framework)
├─ bin/omnivoice/             # Native omnivoice.cpp runtime binaries (MIT) for Windows x64
├─ bin/omnivoice-fast/        # Optional explicit OmniVoice Fast EXE pair + VC runtime DLLs + manifest (opt-in)
├─ bin/omnivoice-cuda/        # Optional explicit OmniVoice CUDA plugin (only when verified and pinned)
├─ bin/qwen-cuda/             # Optional Qwen A/B candidate DLL set (test-only, hash-pinned)
├─ bin/licenses/              # Bundled third-party license texts (MIT; see Licensing notes)
├─ config/
│  ├─ config.yaml             # Server configuration
│  └─ models.json             # Model catalog
├─ python_embeded/            # Embedded Python 3.12 runtime and dependencies (in release archive; excluded from Git)
└─ tests/                     # Self-tests, benchmarks and optional smoke checks
```

## Tests

Run with the bundled interpreter from the portable folder:

```powershell
python_embeded\python.exe tests\test_core.py
python_embeded\python.exe tests\test_web.py
python_embeded\python.exe tests\test_omnivoice.py
python_embeded\python.exe tests\test_update.py
python_embeded\python.exe tests\test_settings_recovery.py
python_embeded\python.exe tests\test_main.py
python_embeded\python.exe tests\test_qwen_adapter.py
python_embeded\python.exe tests\test_package_release.py
python_embeded\python.exe tests\test_performance.py
python_embeded\python.exe tests\test_omnivoice_fast.py
python_embeded\python.exe tests\test_chapter_store.py
python_embeded\python.exe tests\test_playback_features.py
python_embeded\python.exe tests\test_pacing.py
node --test tests\test_helpers.js
```

The `test_helpers.js` test uses Node.js (v18 or newer) and checks the pure browser helpers in `app/web/static/helpers.js` (PCM decoding, formatting, text-file detection, sentence highlight range, cursor ranges, pause validation, generation capability checks, startup/feedback planning and chapter mapping).

Focused diagnostics, session-chapter, playback-feature and pacing tests run without models or network; they use deterministic fake adapters, temporary folders and synthetic traces. Their results and the pre-change baseline are summarized in [`tests/VALIDATION.md`](tests/VALIDATION.md).

Benchmarks and optional smoke checks:

```powershell
python_embeded\python.exe tests\benchmark_segmentation.py
python_embeded\python.exe tests\benchmark_startup.py --target both --repeats 1
python_embeded\python.exe tests\browser_smoke.py
python_embeded\python.exe tests\native_smoke.py
python_embeded\python.exe tests\benchmark_native.py --repeats 30 --prepare-replay
python_embeded\python.exe tests\benchmark_engines.py --weights-root . --dry-run
```

- `benchmark_segmentation.py` times segmentation, the first pause boundary and all boundaries separately. Fixtures cover 5k, 50k, 200k and 2M characters in short lines, a single paragraph, dense punctuation and a single long token. No models or audio are required.
- `benchmark_startup.py --target both --repeats 1` snapshots the pinned baseline commit via `git archive` and the current working tree into temporary directories and compares controller-to-first-audio-fetch timing with deterministic adapters. It measures software startup only: no native synthesis, network, browser or speaker latency, and it enforces no CI thresholds.
- `browser_smoke.py` starts an isolated local server with a deterministic fake voice and drives headless Chrome via Node.js 22 and CDP (`--mute-audio`). It checks Play, Stop, Pause/Resume, cursor starts, highlighting, reading pauses and chapter replay. Exit code 0 means no failures, 1 means failure or crash, 2 means a prerequisite is missing.
- `native_smoke.py` is an optional native-runtime smoke check; it requires installed models/native runtimes and is not part of the offline deterministic test set.
- `benchmark_native.py` measures cold and warm controller-to-PCM times and compares two replays of a prepared take after unloading each engine. Install OmniVoice Q8, Qwen 0.6B CustomVoice Q8 and Piper Kerstin first. Browser scheduling and speaker latency are outside this measurement.
- `benchmark_engines.py` is an optional Qwen vs OmniVoice engine comparison. It requires installed models and an NVIDIA GPU, reads weights from `--weights-root`, writes temporary files under its base directory and an optional JSON report to `--json`, and uses read-only `nvidia-smi` monitoring with thermal and time-budget limits. Run `--dry-run` first to check prerequisites without loading a model.

Optional checks requiring downloaded models and/or internet access:

```powershell
python_embeded\python.exe tests\network_download_check.py
python_embeded\python.exe tests\integration_check.py
```

The core, web, and OmniVoice tests skip model-dependent checks when the corresponding models or weights are not installed. Tests use temporary folders for settings, voice libraries, logs, chapters and downloads, so they do not modify real user voices, installed models or settings. The 1.4 software round passed with 548 Python tests, 65 Node tests, 26/26 headless Chrome scenarios, the offline upgrade check and the package build. Native GPU/model runs, loopback audio measurements and human listening checks remain open; see [`tests/VALIDATION.md`](tests/VALIDATION.md).

## Credits and sources

This project builds on and integrates the work of these open-source projects and model publishers:

### Models and engines

- **Serveurperso/Qwen3-TTS-GGUF** – GGUF conversions of Qwen3-TTS: <https://huggingface.co/Serveurperso/Qwen3-TTS-GGUF> (revision `b7ee2e8c7459c3bea99da23e3d178125a7d1713c`)
- **Qwen3-TTS** (Qwen / Alibaba) – base models: <https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice> and related repositories (Apache-2.0)
- **Serveurperso/OmniVoice-GGUF** – GGUF conversions of OmniVoice: <https://huggingface.co/Serveurperso/OmniVoice-GGUF> (revision `017094167b5c9ed565a5076ac9b3b93c5ecf5c73`)
- **k2-fsa/OmniVoice** – upstream OmniVoice model: <https://huggingface.co/k2-fsa/OmniVoice>
- **omnivoice.cpp** – native C++/GGML inference runtime: <https://github.com/ServeurpersoCom/omnivoice.cpp> (MIT); license text for the original runtime and the Fast build [`bin/licenses/omnivoice.txt`](bin/licenses/omnivoice.txt); Fast EXE build revision `df5059a` (2026-12-22), GGML `d5152bf4348453068aa8de0d479caef40a613b9d`
- **ggml (MIT, Copyright (c) 2023-2026 The ggml authors)** - license text for the separate OmniVoice CUDA plugin `bin/omnivoice-cuda/ggml-cuda.dll`: [`bin/licenses/ggml-omnivoice.txt`](bin/licenses/ggml-omnivoice.txt); ggml source revision `d5152bf4348453068aa8de0d479caef40a613b9d` (omnivoice.cpp/ggml)
- **Higgs Audio v2 tokenizer** – audio codec used by OmniVoice: <https://huggingface.co/bosonai/higgs-audio-v2-tokenizer> (Apache-2.0)
- **rhasspy/piper-voices** – Piper voices: <https://huggingface.co/rhasspy/piper-voices> (revision `496a42ec36e99a5b544de784a102fbbb35b9967d`); voice datasets under their respective licenses, including **Siwis (CC-BY 4.0, attribution required)**
- **piper-tts / piper1-gpl** – Piper runtime: <https://github.com/OHF-Voice/piper1-gpl> (GPL-3.0-or-later)

### Runtime and libraries

- **Python 3.12.10 Embeddable Package** - <https://www.python.org/> (PSF License)
- **Mozilla CA Root Certificates (bundled as `app/cacert.pem`)** - extracted by curl from Mozilla's CA root store: <https://curl.se/docs/caextract.html> <https://curl.se/ca/cacert.pem>
- **RealtimeTTS 0.8.10** – <https://github.com/KoljaB/RealtimeTTS> (MIT, with `LICENSING_ADDENDUM.md`)
- **realtimetts-qwen-native / qwentts.cpp 0.2.0** – <https://pypi.org/project/realtimetts-qwen-native/> (MIT, CUDA 12 wheel)
- **Qwen CUDA candidate (five rebuilt DLLs under `bin/qwen-cuda/`, controlled tests only)** - `qwentts.cpp` revision `b91bca43f9adc5df839161ce4c88b0f6743b27ff` (MIT; license text [`bin/licenses/qwentts.txt`](bin/licenses/qwentts.txt)); `ggml` revision `c044c6f03892f9d5e98213b05f8afea1f8b0d3c9` (MIT; license text identical to [`bin/licenses/ggml-omnivoice.txt`](bin/licenses/ggml-omnivoice.txt)) with backport patch SHA-256 `353a246efe2f82d01ca99a13f06a8fef747c3c15e084447ee162b7cc3fb0c6a4`. Candidate only for controlled A/B tests; no stability or broader hardware claim.
- **ONNX Runtime 1.32.0** – <https://github.com/microsoft/onnxruntime> (MIT)
- **PyYAML 6.0.5** - <https://pyyaml.org/> (MIT)
- **NVIDIA CUDA Runtime, cuBLAS and nvrtc 12.9.x** - via PyPI `nvidia-*-cu12` packages, under the NVIDIA CUDA Toolkit EULA (proprietary)
- Other transitive Python dependencies (NumPy, SoundFile, etc.) under their respective BSD/MIT/Apache licenses; license details are in the package `.dist-info` folders under `python_embeded/Lib/site-packages/`.

### Inspiration and reference

- **VoiceStudio** by debpalash – <https://github.com/debpalash/VoiceStudio> (AGPL-3.0 application): reference for the native OmniVoice integration approach and the voice-design attribute taxonomy/presets. Its bundled demo assets and user data are not part of this repository.

### AI-assisted development

This project was created with the help of AI, specifically **DeepSeek**. AI was used for code, UI text, documentation, and testing support.

## Licensing notes and disclaimer

The original source code of RealTTS Portable is licensed under the **MIT License** (see [`LICENSE`](LICENSE)).

Bundled third-party components, runtime binaries, and model weights remain under their own licenses and are not covered by the MIT License:

- Qwen3-TTS base models and GGUF conversions: Apache-2.0 (see model repositories).
- OmniVoice weights and GGUF conversions: **CC-BY-NC 4.0 (non-commercial)**. The upstream code is Apache-2.0, but the trained weights carry non-commercial terms; review them before commercial use or redistribution.
- OmniVoice runtime `omnivoice.cpp`: MIT. Higgs Audio v2 codec: Apache-2.0. The original `bin/omnivoice/` binaries and the separate Fast EXE pair `bin/omnivoice-fast/` (build `omnivoice.cpp df5059a (2026-12-22)`, GGML `d5152bf4348453068aa8de0d479caef40a613b9d`) are MIT; the license text is bundled at [`bin/licenses/omnivoice.txt`](bin/licenses/omnivoice.txt) (Copyright (c) 2023-2026 The omnivoice.cpp authors). The four VC runtime DLLs in `bin/omnivoice-fast/` are byte-identical copies from `bin/omnivoice/`; they add no new third-party component. The separate CUDA plugin `bin/omnivoice-cuda/ggml-cuda.dll` contains ggml under the MIT License (Copyright (c) 2023-2026 The ggml authors); the license text is bundled at [`bin/licenses/ggml-omnivoice.txt`](bin/licenses/ggml-omnivoice.txt) for ggml source revision `d5152bf4348453068aa8de0d479caef40a613b9d`.
- Qwen CUDA candidate `bin/qwen-cuda/` (five rebuilt DLLs, controlled tests only): `qwentts.cpp` at revision `b91bca43f9adc5df839161ce4c88b0f6743b27ff` (MIT; license text [`bin/licenses/qwentts.txt`](bin/licenses/qwentts.txt)); `ggml` at revision `c044c6f03892f9d5e98213b05f8afea1f8b0d3c9` (MIT; license text identical to [`bin/licenses/ggml-omnivoice.txt`](bin/licenses/ggml-omnivoice.txt)) with backport patch SHA-256 `353a246efe2f82d01ca99a13f06a8fef747c3c15e084447ee162b7cc3fb0c6a4`. No stability or broader hardware claim is made for this candidate.
- Piper runtime `piper-tts`: GPL-3.0-or-later; Piper voice licenses vary per voice (e.g. CC0, Public Domain, Apache-2.0, CC-BY 4.0 for Siwis).
- NVIDIA CUDA runtime components: NVIDIA CUDA Toolkit EULA; the NVIDIA driver is not included.
- Model weights are not included in this repository and are downloaded separately by the user.

This is not legal advice. Anyone redistributing or publishing the application or models must check and comply with the applicable licenses themselves.

Only clone voices with the explicit permission of the voice owner. Do not use the software for unauthorized voice cloning, impersonation, fraud, or any illegal or unethical activity.
