<p align="center">
  <img src="app/web/static/favicon.svg" width="72" alt="">
</p>

<h1 align="center">RealTTS Portable</h1>

<p align="center">
  Read text aloud and save narration as WAV files on Windows.<br>
  Built on <a href="https://github.com/KoljaB/RealtimeTTS">RealtimeTTS</a> by KoljaB.<br>
  <strong>Offline after model download · No account · No telemetry</strong>
</p>

<p align="center">
  <a href="https://github.com/truekry/RealTTS-Portable/releases/latest"><strong>Download for Windows x64</strong></a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#choose-a-model">Models</a> ·
  <a href="#updating-and-rollback">Updating</a> ·
  <a href="https://github.com/truekry/RealTTS-Portable/issues">Report a bug</a>
</p>

![RealTTS Portable reading a short story with OmniVoice and highlighting the current sentence](docs/screenshots/read.png)

**Version 1.5** adds the Audiobook tab for converting EPUB books into chaptered audio and a global host temperature guard that pauses heavy CPU and GPU work at the configured limit.

## What's new in 1.5

- **Audiobook tab:** Import EPUB 2 and EPUB 3 books through the file picker or drag-and-drop. Multiple books can be queued and are processed one after another in the background. Title, author, chapter overview and chapter selection (with empty chapters marked and disabled) are shown; voice, engine, language, output format and supported Read parameters are collected above the chapter list.
- **Chaptered export:** Create `<title>.zip` with one WAV per selected chapter (`<title>_<chapter>.wav`), or `<title>.m4b` with title, author and chapter marks derived from the actual audio sample positions. Audiobook segmentation matches rendered-WAV paragraph segmentation; configured sentence, line and paragraph pauses are applied when chapters are assembled. WAV/ZIP works without FFmpeg.
- **Managed FFmpeg:** A new **Others** / **Andere** category in **Model Library** provides FFmpeg (GyanD/codexffmpeg 9.1 Windows x64 build, GPL-3.0-or-later) with Download, progress, Resume, Verify, Info and Delete like a model. It is not a TTS model and cannot be activated as the active voice model. M4B export uses only the managed copy under `models/ffmpeg/`; system FFmpeg, `PATH`, environment variables, `bin/ffmpeg` and disk searches are never used. Trying M4B before downloading it shows a clear message pointing to **Model Library → Others/Andere**.
- **Background jobs and recovery:** Audiobook jobs run in the background with Pause, Resume, Cancel (keep or delete temporary data) and Retry. Engine use is coordinated with Read and model tasks; one audiobook worker runs at a time, reuses validated segments within the running session, and retries failed segments a bounded number of times. Temporary job data—including the imported EPUB, manifest, segments and intermediate WAVs—is deleted after completion and discarded/deleted at the next app start; only finished M4B/ZIP files and their index remain in **Files**.
- **Files integration:** Finished audiobooks appear in **Files**; ZIP archives are download-only, M4B files can be played if the browser supports AAC and can always be downloaded. Nothing is downloaded automatically, existing files are not overwritten without confirmation, and incomplete exports are never published.
- **Global temperature guard:** A host-side service monitors CPU and GPU temperatures and applies one shared thermal lock to Read/streaming, rendered WAVs, prepared files, voice previews, model loading and downloads, Audiobook synthesis and export. Default limit **87 °C**, configurable in **Settings → Temperature monitoring** (30–110 °C, reset to 87 °C, persisted); automatic resume after 30 s at or below limit − 20 °C (67 °C by default), 2 s polling interval. NVIDIA GPUs use `nvidia-smi`; additional GPU/CPU sensors can come from LibreHardwareMonitor/OpenHardwareMonitor WMI, with an ACPI CPU fallback. CPU sensor is optional; GPU sensors are required for involved GPUs; missing or stale readings are never treated as 0 °C. Thermal pauses are applied at safe segment/paragraph boundaries and never written as silence into exported audio. A global status pill reports host temperatures and thermal state in every tab.
- **Temperature monitoring can be disabled:** **Settings → Temperature monitoring** includes a switch to turn the guard off completely. A warning dialog explains that long, sustained tasks can heavily load the GPU, cause overheating/damage or data loss and that no liability is accepted. After confirmation no sensors are read and no task is blocked or paused by the guard; the status pill shows **Temperature monitoring disabled**. Re-enabling starts with fresh readings.
- **Model library and settings:** New **Others/Andere** category and filter for tools such as FFmpeg; version **1.5** throughout the app and packaging. Existing 1.4.3 installations can update with `Update.bat` once 1.5 is on `main`.

## Quick start

1. Download **`RealTTS-Portable-1.5-win64.zip`** from [Releases](https://github.com/truekry/RealTTS-Portable/releases/latest). Choose the Windows asset: GitHub's automatic source archives omit the embedded Python runtime.
2. Extract the ZIP to a writable folder and double-click **`Start.bat`**. Keep the console open. Your browser opens at `http://127.0.0.1:8765/` by default.
3. Open **Model Library**, choose a model, click **Download**, then **Load as active**. On later launches, pick an installed model from **Active model** in **Read**.
4. Paste text or drop a text file into the editor. Press **Ctrl + Enter** to listen, or choose **Render** to save a WAV in **Files**.

**Requirements:** Windows 10/11 x64, a modern browser with Web Audio, and about 1.5 GB of free space for the app, plus models and recordings. Python is included. The interface supports English and German, with light and dark themes.

## Choose a model

| Start with | Best for | Hardware | Download |
| --- | --- | --- | ---: |
| **Piper** | A quick first listen. Voices in English, German, French and Spanish. | CPU | 63–114 MB per voice |
| **OmniVoice Q8_0** | Multilingual narration, voice profiles and cloning. Recommended for personal use. | CUDA or Vulkan; CPU by request | 945 MB |
| **Qwen3-TTS** | Preset speakers, voice design or cloning, depending on the model variant. | NVIDIA GPU with a CUDA 12 compatible driver | 1.26–2.34 GB |

Open **Info** in the library for languages, features, source and license. Tools that are not TTS models, such as FFmpeg for M4B export, are listed under **Others** (German: **Andere**) and cannot be loaded as the active model. Other OmniVoice variants range from 660 MB to 3.19 GB. **OmniVoice weights are licensed for non-commercial use only.** Check individual voice licenses before publishing audio.

| Model Library | Files |
| :---: | :---: |
| [![Browse available models and check installation status](docs/screenshots/models.png)](docs/screenshots/models.png) | [![Play a rendered WAV, seek and adjust volume](docs/screenshots/files.png)](docs/screenshots/files.png) |

## Reading and recording

| Action | What happens |
| --- | --- |
| **Play** or **Ctrl + Enter** | Starts at the red caret. If no readable text follows, playback starts at the beginning. The current sentence is highlighted. |
| **Pause** or **Stop** | Pause and resume with the transport buttons. Press **Esc** to stop. |
| **Render** | Saves the entire text from the beginning, including speaking speed and pauses, as a 24 kHz mono WAV. |
| **Files** | Play, seek, download or delete saved recordings. Playback uses the original WAV even if you change the voice or speed later. |

- **Clone & Design:** upload a reference recording or build a voice profile using supported models. Set a default speed per voice and import or export cloned voices as JSON. Only clone voices with the owner's explicit permission.
- **Pronunciation Dictionary:** teach the reader a name, abbreviation or phrase. Preview a replacement, set case sensitivity and export your dictionary before replacing it with an import.
- **Settings:** adjust sentence, line and paragraph pauses or pre-buffer audio for smoother playback. With OmniVoice or Qwen loaded, enter a seed under **Advanced voice settings** to repeat a take, or leave it blank for a random seed.

> **Storage limits:** Up to 200,000 characters per text and two hours per render. Saved audio has a 4 GiB quota with 512 MiB of free disk space reserved. If a render would exceed the limits, download and remove older recordings in **Files**, or split the text into shorter sections.

## Audiobook

Open the **Audiobook** tab, choose or drop one or more EPUB files (EPUB 2 and EPUB 3), select chapters, voice/engine, speed and the supported Read parameters, then choose an output format and press **Start**. Multiple books are processed one after another in the background; **Pause**, **Resume**, **Cancel** (keep or delete intermediate data) and **Retry** are available from the status bar. Validated audio segments are reused after a pause or an error within the running app as long as the EPUB and voice settings did not change. Temporary job data, including the imported EPUB, manifest, segments and intermediate WAVs, is deleted after completion and at the next app start; only finished M4B/ZIP files remain.

- **WAV as ZIP:** one WAV per selected chapter inside `<title>.zip`, using names such as `Die Reise_Kapitel 1.wav`.
- **M4B:** one chaptered audiobook file `<title>.m4b` with title, author and chapter marks derived from the actual audio samples. M4B export requires FFmpeg and FFprobe; download them in **Model Library → Others** (German: **Andere**) and check them with **Verify** like a model. RealTTS uses only this managed copy under `models/ffmpeg/` and never a system, `PATH`, or `REALTTS_FFMPEG`/`REALTTS_FFPROBE` FFmpeg. The download is the [GyanD/codexffmpeg](https://github.com/GyanD/codexffmpeg) 9.1 Windows x64 build based on [FFmpeg](https://github.com/FFmpeg/FFmpeg) 9.1 and is licensed under **GPL-3.0-or-later** (source code and build scripts are available at those repositories; the license text is extracted to `models/ffmpeg/LICENSE.txt`). WAV/ZIP export works without FFmpeg.
- Finished files appear only in the **Files** tab: ZIP archives are download-only, M4B files can be played if the browser supports AAC and can always be downloaded. Nothing is downloaded automatically; existing files are never overwritten without confirmation.
- DRM-protected, damaged or unsupported EPUBs are rejected with a message. EPUB content is never downloaded from the network, and the book text is not shortened, rewritten or sent to an LLM.

## Temperature guard

The backend monitors the temperature of the **host PC** (where RealTTS runs) and pauses all compute work — reading, rendered WAVs, voice previews, model loading and Audiobook jobs — at the configured limit. The default is **87 °C**; it can be changed under **Settings → Temperature monitoring** (allowed range 30–110 °C, reset to 87 °C). Work resumes automatically once all monitored sensors stay at or below **limit − 20 °C** (67 °C by default) for **30 seconds**. The state and sensor values are delivered by the host to every browser client.

- **Sensors:** NVIDIA GPUs via `nvidia-smi`; AMD/Intel GPUs and CPU package/core temperature via the WMI namespaces of a running LibreHardwareMonitor/OpenHardwareMonitor (`root/LibreHardwareMonitor` or `root/OpenHardwareMonitor`); CPU fallback via the ACPI thermal zone (`MSAcpi_ThermalZoneTemperature`, usually requires administrator rights and may be unavailable).
- **Missing or stale sensor values are never treated as 0 °C.** The CPU sensor is optional: without one, Host-CPU stays `–` and CPU temperature cannot trigger a pause. GPU sensors are required for every involved GPU; a missing or stale GPU reading blocks the start (or pauses a running job) and the reason is shown. CPU-only engines such as Piper do not require a GPU sensor; GPU engines require a reading for the involved GPU.
- The guard is an application-level threshold, not a replacement for hardware/driver protection. It does not control fans or clocks and does not insert thermal pauses into exported audio files.
- **Disabling:** Under **Settings → Temperature monitoring**, the switch **Temperature monitoring active** turns the guard off completely. A confirmation dialog warns first: long or continuous tasks can heavily load the GPU and may cause overheating or damage; no liability is accepted for hardware damage, data loss or other damages. After confirmation, no CPU/GPU sensors are read and no task is paused or blocked by the guard; the status pill shows **Temperature monitoring disabled**. Re-enabling starts sensor polling again with fresh readings and resets any previous thermal lock or cooldown.

## Updating and rollback

Close RealTTS and back up your data before updating. For an exact release and easy rollback, extract the new ZIP into a **new folder** and keep the previous one.

| Installed version | How to update |
| --- | --- |
| **1.3.1, 1.4, 1.4.1, 1.4.2 or 1.4.3** | Run **`Update.bat`** for the latest commit on `main`. It shows download progress, checks integrity and rolls back failed updates. It preserves user data and the embedded Python runtime. |
| **1.2 or 1.3** | **Use a fresh ZIP.** The old updater could fall back to an unverified TLS connection. |

For a fresh installation, copy the following from the closed app. To roll back, reopen the previous folder. Keep the new `config/models.json` with its corresponding program version.

| Keep | Contains |
| --- | --- |
| `config/settings.json`, `config/config.yaml`, `config/access_token.txt` | Settings, server configuration and private access token |
| `voices/` | Reference audio, voice profiles and pronunciation dictionary |
| `models/` | Downloaded model weights and resumable partial downloads |
| **`cache/prepared_files/`** | **Saved recordings. Copy this whole folder, including `index.json` and the WAVs.** |

If `index.json` goes missing, RealTTS leaves the WAVs in place and blocks new saves. Restore the matching index from backup, or move the recordings to a safe folder before rendering again.

## Troubleshooting

<details>
<summary><strong>Nothing plays, the page won't open, or a model won't load</strong></summary>

- Check the address in the console. Only one instance can run per folder. If the port is busy, change `port` in `config/config.yaml` or use `0` to choose a free port.
- No model loads automatically. Pick one in **Read**. For a damaged download, use **Verify** and **Repair** in **Model Library**. Downloads use pinned Hugging Face URLs and SHA-256 checks.
- Audio plays in the browser that opened the page. Check its output device, tab mute and volume. The server needs no audio device.
- Missing or altered native runtime files can prevent loading. Restore a fresh release ZIP; the updater may skip unchanged files.

</details>

<details>
<summary><strong>Run OmniVoice on CPU or Vulkan</strong></summary>

By default, OmniVoice tries CUDA, then Vulkan. The `cuda` setting also allows Vulkan fallback. Use `vulkan` for Vulkan only. CPU mode requires an explicit choice. In PowerShell, from the extracted folder:

```powershell
$env:REALTTS_OMNIVOICE_BACKEND = "cpu"
.\Start.bat
```

In Command Prompt, run `set REALTTS_OMNIVOICE_BACKEND=cpu` before `Start.bat`. Close that terminal to discard the setting.

</details>

<details>
<summary><strong>LAN access, privacy and diagnostics</strong></summary>

RealTTS listens on localhost by default. To share the interface on a trusted LAN, set `server-mode: true` in `config/config.yaml`. Clients share one playback and control state. **HTTP is unencrypted:** anyone able to observe the connection can read the token, text and audio. Keep the service off the public internet.

Leave `access-token` empty to generate a token. To rotate it, close RealTTS, remove `config/access_token.txt` and restart. Custom tokens require at least 12 characters using letters A–Z, a–z, digits, `_` or `-`. Browser preferences and the server-mode token are stored in local storage when available.

Logs stay under `logs/`. Optional local performance logging (`REALTTS_PERFORMANCE_LOG=1`) can include the GPU UUID. Set `REALTTS_PERFORMANCE_GPU=0` to disable GPU sampling. Review logs before sharing. Keep your working folder private.

</details>

<details>
<summary><strong>Testing and packaging</strong></summary>

From the portable folder in PowerShell, with Node.js 22 and Chrome for browser tests:

```powershell
foreach ($test in Get-ChildItem tests\test_*.py) {
    & .\python_embeded\python.exe $test.FullName
    if ($LASTEXITCODE) { throw $test.Name }
}
node --test tests\test_helpers.js
.\python_embeded\python.exe tests\browser_smoke.py
```

Some Python checks need installed weights. Browser smoke tests use a deterministic test voice. See `tests/native_smoke.py`, `tests/integration_check.py` and `tests/network_download_check.py` for real engine, HTTP and download checks.

Build releases with [`package_release.py`](package_release.py) from a clean Git checkout containing `python_embeded/`. It validates native bundles, copies tracked files and the embedded runtime, excludes private runtime data and records the commit in `.realtts-commit`. Never distribute a ZIP of your working folder.

</details>

## Licensing and credits

RealTTS Portable is based on [RealtimeTTS by KoljaB](https://github.com/KoljaB/RealtimeTTS), licensed under Apache 2.0. Thank you to KoljaB and the RealtimeTTS contributors for making this project possible.

The original contributions to RealTTS Portable are [MIT licensed](LICENSE) and were created with AI assistance (DeepSeek). Models, voices and bundled components have their own terms.

- **OmniVoice:** k2-fsa/OmniVoice and Serveurperso/OmniVoice-GGUF weights under **CC BY-NC 4.0**. [omnivoice.cpp](bin/licenses/omnivoice.txt) (`df5059a`) and [GGML](bin/licenses/ggml-omnivoice.txt) (`d5152bf4`, including the CUDA plugin) under MIT. Higgs Audio v2 tokenizer under Apache-2.0.
- **Qwen3-TTS:** base models and Serveurperso/Qwen3-TTS-GGUF conversions under Apache-2.0. [qwentts.cpp](bin/licenses/qwentts.txt) and GGML under MIT.
- **Piper:** `piper-tts` / `piper1-gpl` under GPL-3.0-or-later. Voices from rhasspy/piper-voices have individual licenses, including Siwis under CC BY 4.0.
- **Runtime:** Python 3.12 embeddable (PSF), ONNX Runtime and PyYAML (MIT), NVIDIA CUDA Runtime/cuBLAS/nvrtc 12.9 (NVIDIA CUDA Toolkit EULA; driver excluded), Mozilla CA bundle and dependencies including NumPy and SoundFile. See `python_embeded/Lib/site-packages/*.dist-info/` for package notices.
- **Inspiration:** VoiceStudio by debpalash (AGPL-3.0), referenced for attribute taxonomy and presets. No assets included.

Redistributors must verify the applicable license terms. Do not use RealTTS for unauthorized voice cloning, impersonation, fraud or other illegal activity.
