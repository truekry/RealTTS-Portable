# RealTTS Portable

**Version 1.3.1** · Portable Windows text-to-speech application with a browser interface and client-side audio playback.<br>
License: MIT (see [`LICENSE`](LICENSE)) for the original RealTTS Portable source code; third-party components and models keep their own licenses.

RealTTS Portable bundles a Python runtime, native TTS engines, and a local web UI in one folder. It runs offline after the models are downloaded, needs no account, and sends no telemetry. Audio is always played in the browser of the client PC that has the web interface open (Web Audio API), so the server itself does not need an audio output device.

## Features

- **Four-tab browser UI** with a left navigation menu:
  - **Read aloud** - pick a model, language, voice, enter text, and start/pause/stop playback. Includes speaking speed, volume, and optional voice-style/design instructions for Qwen models.
  - **Clone & Design** - manage reference voices and voice profiles, upload recordings for voice cloning, build OmniVoice voice profiles from attributes (gender, age, pitch, style, accent, Chinese dialect), and set a default speaking speed per created voice that is applied automatically when the voice is selected.
  - **Pronunciation Dictionary** - define server-side word/phrase replacements for pronunciation, with optional case sensitivity, per-entry audio test, deletion, and JSON export/import.
  - **Settings** - interface language (English default, German selectable) and the playback pre-buffer switch. UI preferences are stored in the browser.
- **Bilingual interface** (English / German) with light and dark themes.
- **GitHub link & version** - the sidebar shows the GitHub link together with the current application version.
- **Client-side playback** - the server produces 24 kHz mono PCM chunks; the browser pulls them via long-poll and plays them with the Web Audio API. Pause, resume, stop, volume, and pitch-preserving WSOLA speed changes work during playback.
- **Current sentence highlight** - while reading aloud, the sentence currently being spoken is highlighted in the text editor, following actual audio playback (including pause/resume), and cleared when playback stops or finishes.
- **Drag & drop text files** - drop one or more text files (`.txt`, `.md`, `.csv`, `.json`, `.log`, script/source text, etc., max. 2 MB each) onto the text editor to load their content; multiple files are joined with a blank line and non-text files are rejected with a message.
- **Built-in GitHub updater** - `Update.bat` (separate from `Start.bat`) resolves the latest commit on `main` to an exact commit SHA, verifies TLS using the Windows certificate store plus the bundled Mozilla CA bundle (`app/cacert.pem`, with verified Windows `curl.exe` as fallback and HTTPS only including redirects), stages the changed managed files for that commit, verifies each downloaded file's Git blob hash before installing anything, and preserves all user data, settings, models, voices, and the embedded Python runtime.
- **Streaming and sentence handling** - sentence-wise synthesis with a resident OmniVoice server and optional pre-buffer (about 4 s of audio) for OmniVoice and Qwen3-TTS to avoid pauses between sentences.
- **Voice cloning** – upload a clean reference recording (WAV/FLAC/OGG, 1–60 s, max 25 MB) with optional transcript for Qwen (required for OmniVoice). Cloned voices can be exported to and imported from portable JSON files (`.realtts-clone.json`, audio embedded as Base64). Designed voice profiles are stored on the server as well, but are not exportable.
- **Model library** – search, filter, download with progress and resume, SHA-256 verification, activate, unload/switch, and delete models directly in the UI.
- **Local or LAN server mode** – localhost-only by default, or shared in the local network via `config/config.yaml` with access-token login.

## Included engines and models

Model weights are **not** bundled in this repository. They are downloaded on demand through the Model Library from pinned Hugging Face URLs and verified by SHA-256.

| Engine | Models in the catalog | Languages / voices | Runtime |
| --- | --- | --- | --- |
| **OmniVoice** (k2-fsa/OmniVoice) | 4 variants: BF16, Q8_0, Q4_K_M, F32 | 20 languages exposed in the UI, 6 voice presets, Voice Cloning and voice profiles | Native `omnivoice.cpp` (Vulkan or CPU), 24 kHz mono |
| **Qwen3-TTS** | 5 variants: 0.6B CustomVoice Q8, 1.7B CustomVoice Q4/Q8, 1.7B VoiceDesign Q4, 1.7B Base Q4 | 10 languages; CustomVoice speakers, voice design, voice cloning | Native `qwentts.cpp` via RealtimeTTS (NVIDIA CUDA 12) |
| **Piper** (backup, CPU) | 6 voices: Kerstin & Thorsten (German), Kristin & Joe (English), Claude (Spanish), Siwis (French) | 4 languages, single voices, 22.05 kHz | `piper-tts` + ONNX Runtime |

OmniVoice Q8_0 is the recommended default; BF16 offers higher precision, Q4_K_M is the smallest variant, and F32 is intended for reference/debugging. The native OmniVoice runtime binaries are included under `bin/omnivoice/`; model files are stored under `models/`.

## Requirements

- Windows 10/11 x64, a modern browser with Web Audio API, and speakers/headphones on the client PC.
- About 1.3 GB free space for the extracted portable folder, plus space for the models you choose (Piper ~60–110 MB each, OmniVoice ~659 MB–3.19 GB, Qwen ~1.2–2.3 GB).
- **Piper:** CPU only, no special GPU required.
- **OmniVoice:** a Vulkan-capable GPU is recommended (NVIDIA/AMD/Intel), with a CPU fallback. No PyTorch or CUDA toolkit is needed.
- **Qwen3-TTS:** NVIDIA GPU with Compute Capability 7.5 or newer and a CUDA-12-capable driver. AVX2/FMA/F16C/BMI2 CPU is required. No CUDA toolkit or compiler is needed.

## Quick start

1. Extract or clone this folder to a writable location.
2. Double-click `Start.bat`. A console window shows the local address (default `http://127.0.0.1:8765/`) and opens it in the default browser. Keep the console window open while using the app. Only one instance can run per portable folder: a second `Start.bat` reports that RealTTS is already running and exits instead of starting a second server; if the configured port is busy, the start fails with a message instead of silently choosing another port (only `port: 0` in `config/config.yaml` selects a free port automatically).
3. In **Read aloud**, select a model in the Model Library, click **Download**, and then **Load as active**.
4. Choose language and voice, enter text, and click **Read aloud**.
5. Use the **Clone & Design** tab to add reference voices or create voice profiles, and **Settings** to switch the interface language or toggle the playback buffer.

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

Build a clean release folder from the Git-tracked files plus `python_embeded` (runtime data, secrets, settings, logs, cache, model and voice files are excluded; tracked `.gitkeep` files and `config/models.json` / `config/config.yaml` are kept; a fresh `.realtts-commit` from the current Git `HEAD` is written for the updater):

```powershell
python_embeded\python.exe package_release.py --dest ..\RealTTS-Portable-1.3.1
python_embeded\python.exe package_release.py --dest ..\RealTTS-Portable-1.3.1 --zip
```

- The packager refuses to build when tracked files have uncommitted changes (`git status --porcelain --untracked-files=no` is non-empty), so the release always matches its `.realtts-commit` marker. Commit or discard local edits first.
- `app/cacert.pem` (the Mozilla CA bundle used by the updater) must be tracked in Git; the packager refuses to build a release ZIP without it.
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
- `config/settings.json` – runtime settings created on first start (active model, volume, speed, selections). Not part of the release.
- `voices/` – uploaded reference voices and saved voice profiles on the server (not part of the release).
- `models/` – downloaded model weights and `.part` files for resumable downloads (not part of the release).
- `logs/`, `cache/` – runtime logs and caches (created on start); `cache/realtts.lock` is the single-instance lock held while the app runs.
- `.realtts-commit` – commit marker of the last installed GitHub update (ignored by Git).
- Browser `localStorage` – UI language and playback-buffer preference; the access token in server mode.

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
│  ├─ core/                   # Settings, playback worker, audio processing, clones, designs
│  ├─ engines/                # Piper, Qwen3-TTS, OmniVoice adapters
│  ├─ model_manager/          # Catalog validation, resumable downloads, SHA-256 verification
│  └─ web/                    # HTTP API and static browser UI (HTML/CSS/JS, no framework)
├─ bin/omnivoice/             # Native omnivoice.cpp runtime binaries (MIT) for Windows x64
├─ config/
│  ├─ config.yaml             # Server configuration
│  └─ models.json             # Model catalog
├─ python_embeded/            # Embedded Python 3.12 runtime and dependencies (in release archive; excluded from Git)
└─ tests/                     # Self-tests (core, web API, OmniVoice, network/integration checks)
```

## Tests

Run with the bundled interpreter from the portable folder:

```powershell
python_embeded\python.exe tests\test_core.py
python_embeded\python.exe tests\test_web.py
python_embeded\python.exe tests\test_omnivoice.py
python_embeded\python.exe tests\test_update.py
python_embeded\python.exe tests\test_main.py
python_embeded\python.exe tests\test_qwen_adapter.py
python_embeded\python.exe tests\test_package_release.py
node --test tests\test_helpers.js
```

The `test_helpers.js` test uses Node.js (v18 or newer) and checks the pure browser helpers in `app/web/static/helpers.js` (PCM decoding, formatting, text-file detection, sentence highlight range).

Optional checks requiring downloaded models and/or internet access:

```powershell
python_embeded\python.exe tests\network_download_check.py
python_embeded\python.exe tests\integration_check.py
```

The core, web, and OmniVoice tests skip model-dependent checks when the corresponding models or weights are not installed. Tests use temporary folders for settings, voice libraries, logs and downloads, so they do not modify real user voices, installed models or settings.

## Credits and sources

This project builds on and integrates the work of these open-source projects and model publishers:

### Models and engines

- **Serveurperso/Qwen3-TTS-GGUF** – GGUF conversions of Qwen3-TTS: <https://huggingface.co/Serveurperso/Qwen3-TTS-GGUF> (revision `b7ee2e8c7459c3bea99da23e3d178125a7d1713c`)
- **Qwen3-TTS** (Qwen / Alibaba) – base models: <https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice> and related repositories (Apache-2.0)
- **Serveurperso/OmniVoice-GGUF** – GGUF conversions of OmniVoice: <https://huggingface.co/Serveurperso/OmniVoice-GGUF> (revision `017094167b5c9ed565a5076ac9b3b93c5ecf5c73`)
- **k2-fsa/OmniVoice** – upstream OmniVoice model: <https://huggingface.co/k2-fsa/OmniVoice>
- **omnivoice.cpp** – native C++/GGML inference runtime: <https://github.com/ServeurpersoCom/omnivoice.cpp> (MIT)
- **Higgs Audio v2 tokenizer** – audio codec used by OmniVoice: <https://huggingface.co/bosonai/higgs-audio-v2-tokenizer> (Apache-2.0)
- **rhasspy/piper-voices** – Piper voices: <https://huggingface.co/rhasspy/piper-voices> (revision `496a42ec36e99a5b544de784a102fbbb35b9967d`); voice datasets under their respective licenses, including **Siwis (CC-BY 4.0, attribution required)**
- **piper-tts / piper1-gpl** – Piper runtime: <https://github.com/OHF-Voice/piper1-gpl> (GPL-3.0-or-later)

### Runtime and libraries

- **Python 3.12.10 Embeddable Package** - <https://www.python.org/> (PSF License)
- **Mozilla CA Root Certificates (bundled as `app/cacert.pem`)** - extracted by curl from Mozilla's CA root store: <https://curl.se/docs/caextract.html> <https://curl.se/ca/cacert.pem>
- **RealtimeTTS 0.8.10** – <https://github.com/KoljaB/RealtimeTTS> (MIT, with `LICENSING_ADDENDUM.md`)
- **realtimetts-qwen-native / qwentts.cpp 0.2.0** – <https://pypi.org/project/realtimetts-qwen-native/> (MIT, CUDA 12 wheel)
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
- OmniVoice runtime `omnivoice.cpp`: MIT. Higgs Audio v2 codec: Apache-2.0.
- Piper runtime `piper-tts`: GPL-3.0-or-later; Piper voice licenses vary per voice (e.g. CC0, Public Domain, Apache-2.0, CC-BY 4.0 for Siwis).
- NVIDIA CUDA runtime components: NVIDIA CUDA Toolkit EULA; the NVIDIA driver is not included.
- Model weights are not included in this repository and are downloaded separately by the user.

This is not legal advice. Anyone redistributing or publishing the application or models must check and comply with the applicable licenses themselves.

Only clone voices with the explicit permission of the voice owner. Do not use the software for unauthorized voice cloning, impersonation, fraud, or any illegal or unethical activity.
