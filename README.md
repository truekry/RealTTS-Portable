# RealTTS Portable

**Version 1.4.1** · Portable Windows x64 text-to-speech app with a browser UI, embedded Python runtime and client-side audio playback. Source: <https://github.com/truekry/RealTTS-Portable> · MIT License for the original source (see [`LICENSE`](LICENSE)).

RealTTS Portable runs offline after models are downloaded, needs no account, and sends no telemetry. Audio is played in the browser of the client PC that has the UI open (Web Audio API), so the server needs no audio output device. The bundled runtime under `python_embeded/` means no system Python installation is required.

## Features

- **Six-tab browser UI** (English/German, light/dark themes, GitHub link and version in the sidebar):
  - **Read** – **Active model** dropdown of locally installed models (empty at start; no model is loaded or activated automatically), text editor with drag & drop for text files, Play/Pause/Stop, **Prepare text**, speaking speed, volume, language, voice and voice style; the current sentence is highlighted during playback. Play (or Ctrl+Enter) reads from the red caret position to the end of the text, or from the start when the caret is at the end or nothing readable follows; **Prepare text** always prepares the whole text from the start.
  - **Model Library** – search, filters **All / Installed / CPU / GPU**, **Download**, **Load as active**, **Info** (size, languages, features, license, note, requirements, source), **Verify**, **Delete** and **Repair (download again)**.
  - **Clone & Design** – reference voices, voice cloning uploads, OmniVoice voice profiles from attributes, default speed per created voice, JSON export/import for cloned voices.
  - **Pronunciation Dictionary** – server-side word/phrase replacements with optional case sensitivity, per-entry audio test, deletion and JSON export/import.
  - **Files** – persistent prepared WAV files under `cache/prepared_files` with preview, duration, size and date; **Play** plays the stored WAV unchanged, **Download**, **Delete** with confirmation.
  - **Settings** – interface language, playback pre-buffer switch and size, reading pauses for sentence/line/paragraph, and **Advanced voice settings** at the bottom of the tab (integer Seed or empty for a random seed per generation), shown only when the loaded model supports seeds (OmniVoice, Qwen).
- **Playback modes** – **Live** (default on-demand synthesis) or **Balanced** (experimental); switching never happens silently.
- **Prepare text** – synthesizes the whole text from the start paragraph by paragraph and bakes speaking speed (WSOLA) and reading pauses into a persistent WAV named `YYYY_MM_DD_<first 4 seed digits>.wav` (e.g. `2026_12_22_1234.wav`); stored files are replayed unchanged.
- **Engines and models** – OmniVoice (24 kHz; OmniVoice Fast runtime under `bin/omnivoice/runtime/` with shared runtime DLLs under `bin/omnivoice/shared/`; CUDA with Vulkan fallback, CPU only when explicitly selected, no automatic CPU fallback), Qwen3-TTS (CUDA 12 runtime under `bin/qwen/runtime/`), Piper (CPU backup). Model weights are not bundled; they are downloaded from pinned Hugging Face URLs and verified by SHA-256.
- **Bundled native runtimes** – OmniVoice Fast (`bin/omnivoice/runtime/` with shared DLLs in `bin/omnivoice/shared/`) and the Qwen CUDA runtime (`bin/qwen/runtime/`) are the fixed defaults and need no environment switch; both are verified against pinned SHA-256 hashes and fail closed on missing, extra or tampered files. The OmniVoice CUDA plugin `bin/omnivoice/cuda/ggml-cuda.dll` is separately verified.
- **Optional local diagnostics** – off by default; enable with `REALTTS_PERFORMANCE_LOG=1` (disable GPU sampling with `REALTTS_PERFORMANCE_GPU=0`). Logs stay local and can include the GPU UUID while GPU sampling is active; review before sharing.
- **GitHub updater** – `Update.bat` (separate from `Start.bat`) updates to the latest commit on `main` with verified TLS, integrity checks and automatic rollback; user data, models, voices, settings and `python_embeded/` are preserved.
- **Access** – localhost only by default; optional LAN server mode in `config/config.yaml` with access-token login (plain HTTP; the token is sent unencrypted on the local network).
- **Privacy and security** – no telemetry is sent; runtime data stays local, and release packages are built from Git-tracked files plus `python_embeded/` with no private data, secrets, models, voices, logs or caches (bundled upstream binaries may contain upstream CI paths). Keep the folder private before sharing; delete `config/access_token.txt` to rotate the token.

## Quick start

1. Extract the release ZIP to a writable folder (about 1.5 GB, plus room for models, which range from ~60 MB to ~3.2 GB).
2. Run `Start.bat`; the console shows and opens the local address (default `http://127.0.0.1:8765/`). Only one instance runs per folder, and a busy port fails with a message.
3. In **Model Library**, download a model and click **Load as active** (or pick it in the Read tab's **Active model** dropdown). OmniVoice Q8_0 is the recommended default.
4. Enter text, place the red caret where playback should start, and press Play (falls back to the start when the caret is at the end), or **Prepare text** to save the whole text as a persistent WAV in **Files**.

Requirements: Windows 10/11 x64 and a modern browser with Web Audio API. OmniVoice and Qwen need a CUDA-capable NVIDIA GPU and driver (OmniVoice falls back to Vulkan; the planned CUDA test target is compute capability 7.5, e.g. RTX 2070 SUPER). Piper runs on CPU.

## Updating and rollback

- **1.3.1/1.4 → 1.4.1:** `Update.bat` can update a 1.3.1 or 1.4 folder in place; program files and the native runtime bundles under `bin/` are delivered as updated files. Use the fresh 1.4.1 release ZIP for an exact installation and keep the previous folder for rollback.
- **Upgrading from 1.2 or 1.3:** do not use the old `Update.bat`, which could fall back to an unverified TLS connection. Close the app, extract the current release ZIP into a new empty folder, and copy `config/settings.json`, `config/access_token.txt`, customized `config/config.yaml`, `voices/` and `models/` (optionally `logs/`) into it; then start the new folder with `Start.bat`. Browser UI preferences stay in `localStorage`.
- **Rollback:** close the app and reopen the previous folder or a fresh extraction of the previous release ZIP, keeping `config/`, `voices/`, `models/` and `logs/`. For an in-place rollback, restore the program files (`app/`, `bin/`, `tests/`, launchers, `README.md`, `package_release.py`, `config/models.json`, `LICENSE`) from the old ZIP and keep user data. Do not delete bundled DLLs manually; the updater does not re-download unchanged files.
- Release packages must be built with `package_release.py` (Git-tracked files plus `python_embeded/`, clean runtime data), not by zipping the working folder.

## Data and storage

- `config/config.yaml` – server mode, bind address, port, access token, open-browser behavior; `config/models.json` – pinned model catalog.
- `config/settings.json` – runtime settings (volume, speed, selections); unreadable files are backed up as `config/settings.json.corrupt-<timestamp>` before replacement.
- `voices/` – uploaded reference voices, saved voice profiles and `pronunciation.json`; `models/` – downloaded weights and `.part` files for resumable downloads.
- `logs/` and `cache/` – runtime logs and caches, single-instance lock `cache/realtts.lock`, persistent prepared files under `cache/prepared_files`; temporary session chapters under `cache/chapter_store/session-*` are removed on shutdown or at the next start.
- `.realtts-commit` – commit marker of the last installed update; browser `localStorage` – UI preferences (language, theme, playback mode, pauses, buffer, access token in server mode).

## Repository layout

```text
RealTTS-Portable/
├─ Start.bat                  # Launches the server and opens the local UI
├─ Update.bat                 # Separate GitHub updater (latest main commit)
├─ package_release.py         # Builds a clean release folder or ZIP
├─ app/                       # Server, updater, core logic, engines and web UI
├─ bin/                       # Per-engine runtimes: omnivoice/{runtime,shared,cuda}, qwen/runtime, licenses
├─ config/                    # config.yaml, models.json (pinned catalog)
├─ voices/                    # User voices, profiles and pronunciation.json (runtime data)
├─ models/                    # Downloaded model weights (runtime data)
├─ python_embeded/            # Embedded Python 3.12 runtime (in release ZIP, excluded from Git)
└─ tests/                     # Offline self-tests, benchmarks and optional smoke checks
```

## Tests and acceptance

Run with the bundled interpreter from the portable folder: `python_embeded\python.exe tests\test_*.py` (core, web, engines, updater, packaging, playback, pacing, chapter store) and `node --test tests\test_helpers.js`. Tests use temporary folders and skip model-dependent checks when weights are absent; optional benchmarks and smoke checks (native runtime, browser smoke, network download) live under `tests/`.

Acceptance for 1.4.1: 548 Python tests, 65 Node tests, 26/26 headless Chrome scenarios, the offline upgrade check and the package build passed. Native GPU/model runs, loopback audio measurements and human listening checks remain open; see [`tests/VALIDATION.md`](tests/VALIDATION.md).

## Licensing, sources and third-party components

- **RealTTS Portable** source: MIT (see [`LICENSE`](LICENSE)); created with AI assistance (DeepSeek).
- **Qwen3-TTS**: base models and Serveurperso/Qwen3-TTS-GGUF conversions under Apache-2.0; native `qwentts.cpp` / RealtimeTTS runtime under MIT.
- **OmniVoice**: weights from k2-fsa/OmniVoice and Serveurperso/OmniVoice-GGUF under **CC-BY-NC 4.0 (non-commercial)**; `omnivoice.cpp` runtime (MIT), Higgs Audio v2 tokenizer (Apache-2.0), optional CUDA plugin `bin/omnivoice/cuda/ggml-cuda.dll` containing ggml (MIT).
- **Piper**: `piper-tts` / `piper1-gpl` runtime under GPL-3.0-or-later; voices from rhasspy/piper-voices under their own licenses (e.g. Siwis CC-BY 4.0).
- **Bundled native runtimes**: `bin/qwen/runtime/` (qwentts.cpp and ggml, MIT, standard Qwen runtime) and `bin/omnivoice/runtime/` (MIT, `omnivoice.cpp df5059a`, GGML `d5152bf4`, standard OmniVoice runtime; its VC runtime DLLs are copies from `bin/omnivoice/shared/`, which keeps the shared GGML/VC support DLLs).
- **Runtime and libraries**: Python 3.12 embeddable (PSF), ONNX Runtime (MIT), PyYAML (MIT), NVIDIA CUDA Runtime/cuBLAS/nvrtc 12.9 (NVIDIA CUDA Toolkit EULA; driver not included), Mozilla CA bundle `app/cacert.pem`, and transitive dependencies (NumPy, SoundFile, etc.) under their own licenses.
- Bundled license texts: [`bin/licenses/omnivoice.txt`](bin/licenses/omnivoice.txt), [`bin/licenses/ggml-omnivoice.txt`](bin/licenses/ggml-omnivoice.txt), [`bin/licenses/qwentts.txt`](bin/licenses/qwentts.txt); other license details are in the `.dist-info` folders under `python_embeded/Lib/site-packages/`.
- Inspiration: VoiceStudio by debpalash (AGPL-3.0 application; attribute taxonomy and presets reference only, no assets included).

Licensing notes are not legal advice; redistributors must check and comply with the applicable licenses themselves. Only clone voices with the explicit permission of the voice owner; do not use the software for unauthorized voice cloning, impersonation, fraud or other illegal activity.
