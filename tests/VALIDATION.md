# Long-form reading: validation record

Starting point: `9e546f0ea10bf6840acbd4692f2ef205be9bf1ee` (1.3.1), clean `main`, matching the work plan. Local working tree only.

Windows 10, RTX 2070 SUPER (8192 MiB VRAM), embedded CPython and Node.js. No model weights installed at baseline. The operator selected the local RTX 2070 SUPER for native testing.

## Before changes

From the repository root, run `.\python_embeded\python.exe tests\test_NAME.py` separately for each Python suite and `node --test tests\test_helpers.js` for the client.

| Suite | Passed | Failed | Skipped |
|---|---:|---:|---:|
| core | 79 | 0 | 0 |
| web | 42 | 0 | 1 |
| qwen_adapter | 3 | 0 | 0 |
| omnivoice | 23 | 0 | 2 |
| main | 7 | 0 | 0 |
| update | 47 | 0 | 0 |
| package_release | 7 | 0 | 0 |
| helpers.js | 36 | 0 | 0 |
| Total | 244 | 0 | 3 |

The skips require an installed model or OmniVoice weights. Test counts are from the individual suite summaries.

### Isolated segmentation

`.\python_embeded\python.exe tests\benchmark_segmentation.py`, median of five calls, milliseconds. The same Windows machine was also running development tasks; absolute times vary with contention. The differential test compares 1,000 seeded examples at each of the two limit pairs, including text and both offsets.

| Input | Segments | Before | After |
|---|---:|---:|---:|
| 50k short lines | 1,852 | 29.32 | 22.16 |
| 50k one paragraph | 1,852 | 3290.30 | 22.90 |
| 50k dense `Ja.` | 12,500 | 17208.06 | 68.15 |
| 200k short lines | 7,408 | 116.44 | 94.22 |
| 200k one paragraph | 7,408 | 48449.71 | 91.49 |

### Controller startup

`.\python_embeded\python.exe tests\benchmark_startup.py --target baseline --repeats 1` uses an isolated snapshot of the pinned revision and deterministic adapters. Elapsed milliseconds from `speak` to the first audio fetch, streaming / complete WAV. Single observations, no native synthesis, network, browser or speaker latency. Both adapters use the Qwen 0.6B CustomVoice Q8 catalog entry for segmentation.

| Baseline input | 5k | 50k | 200k |
|---|---:|---:|---:|
| Prose | 8.2 / 3.4 | 21.8 / 17.3 | 80.1 / 87.4 |
| Dialogue | 6.3 / 4.2 | 23.8 / 22.1 | 101.8 / 97.0 |
| One paragraph | 17.4 / 14.7 | 1187.3 / 1087.5 | 18967.2 / 19060.6 |
| No punctuation | 7.7 / 2.3 | 18.5 / 10.5 | 49.2 / 51.9 |

`--target candidate --repeats 5`, same units, medians. The initial candidate reached 167.5 ms on the first 5k streaming prose trial. After skipping runtime verification for empty overrides the worst of five was 12.2 ms. Small inputs and punctuation-free text can be slower than the single baseline observation. A paired output measurement is still needed.

| Candidate input | 5k | 50k | 200k |
|---|---:|---:|---:|
| Prose | 9.9 / 3.9 | 24.4 / 20.7 | 68.4 / 58.6 |
| Dialogue | 9.8 / 5.0 | 26.7 / 23.0 | 83.7 / 77.3 |
| One paragraph | 10.5 / 3.4 | 25.0 / 11.9 | 64.1 / 62.1 |
| No punctuation | 8.4 / 3.3 | 19.5 / 12.0 | 63.1 / 60.3 |

## Native checks

After the baseline, the built-in ModelManager installed and SHA-256 verified `piper-de-kerstin-medium`, `qwen3-tts-0.6b-customvoice-q8`, and `omnivoice-q8`, including codecs and configuration. `.\python_embeded\python.exe tests\native_smoke.py`: 20 renders, 0 failed checks, 45 GPU samples. Local unpaced adapter output, no playback. Settings file unchanged.

| Path | Voice | First usable PCM for seed 0, two runs (ms) | SHA-256 prefix, seed 0 / 1 / 2147483647 |
|---|---|---|---|
| Qwen b91bca4 CUDA0, ABI 5 | vivian:de | 265.8 / 262.4 | `aedc563bacfc` / `9c0429afeee0` / `e0ac5431a254` |
| OmniVoice 040c8b3 resident | narrator_female:de | 1825.9 / 1878.4 | `39ee5d9ba3cf` / `96bd219debdf` / `fc5c230d46e1` |
| OmniVoice 040c8b3 CLI | narrator_female:de | 3328.6 / 2957.8 | `39ee5d9ba3cf` / `96bd219debdf` / `fc5c230d46e1` |
| Piper CPU | kerstin | 50.4 / 51.9 (defaults) | No overrides |

Seed 0 reproduced identical PCM within each supported path. Qwen restored its default `-1` after each override. Qwen and Piper default renders varied. OmniVoice default PCM matched before/after and across both paths; the adapter reported automatic device selection, actual backend unknown. Qwen identified the RTX 2070 SUPER directly. No additional sampler controls, repeat variation, postprocessing or silence trimming were verified. The resident result already exceeds one second before browser buffering.

### Native controller timing and lossless replay

`.\python_embeded\python.exe tests\benchmark_native.py --repeats 30 --prepare-replay`. Each model used a separate process, a 34-character German phrase, Live, 1×, no added pauses. Time to first PCM fetch in ms, using an unpaced local consumer. Replay columns show two complete reads after unloading the model. Both reads were byte-identical for each take.

| Model | Cold | Warm median | Warm p95 | Warm worst | Replay 1 / 2 |
|---|---:|---:|---:|---:|---:|
| Qwen 0.6B Q8 | 5339.7 | 290.3 | 324.7 | 423.9 | 9.4 / 3.7 |
| OmniVoice Q8 | 3696.0 | 1212.5 | 1269.1 | 1303.0 | 8.6 / 3.1 |
| Piper Kerstin | 803.6 | 80.2 | 93.7 | 102.4 | 10.5 / 4.9 |

### Scheduling decision

`tests/test_pacing.py` simulates 900 four-second outputs. With only the 68 s ceiling, the fast trace had 122.2 s uninterrupted work and the temporary/sustained slowdowns lost 0/56 s. Fixed 16→10 s yielded 26.0 s and 6/114 s; 30→24 s yielded 52.0 s and 0/100 s. Experimental pacing yielded 52.0 s and 0/100 s. The extra 44 s of starvation disqualifies it. Discretionary production waits and shortened startup for unverified voices remain disabled. Balanced collects scheduling feedback. No claim of energy savings or thermal improvement.

## Integrated checks before the independent review

Local working tree on `9e546f0`, no release commit or version change. Run from the repository root:

```powershell
Get-ChildItem tests\test_*.py | ForEach-Object {
    & .\python_embeded\python.exe $_.FullName
    if ($LASTEXITCODE) { throw $_.Name }
}
node --test tests\test_helpers.js
.\python_embeded\python.exe tests\browser_smoke.py
git diff --check
```

Final run: 373 Python tests (chapter store 48, core 90, main 7, OmniVoice 35, pacing 32, packaging 9, performance 20, playback features 21, Qwen 10, update 49, web 52) and 60 Node tests passed with zero failures or skips. Whitespace check passed. The pause fixture produced 6,000 / 2,400 / 4,800 added frames at 0.5×, 1× and 2×. Deterministic live and replay chunks matched including metadata.

Headless Chrome 159 on loopback with a deterministic voice and muted audio: 13 passed, zero failures or skips. Includes duplicate text, emoji, cursor inside a segment, chapter replay with changed pauses, a delayed response across stop/restart and German UI. An interim run reported four failures; repeated local runs passed. Keep the timing sensitivity in mind when rerunning on a busy machine.

`package_release.py --source repo --dest out\RealTTS-Portable` succeeded in a disposable Git staging copy with the real embedded interpreter. Import checks passed; private fixtures, models and chapter audio stayed out. This was an intermediate directory build; the separate measurement JSON was outside that staging copy. ZIP behavior was tested with fixtures. The real packager requires a clean commit containing all new files. No release was published.

Rollback: switch to Live, reset pauses and generation options and turn off diagnostics as described in the README. For complete code rollback, close the app and use a separate extraction of the original 1.3.1 package. Keep the current folder for settings, models and personal voices. Reopening the browser tab loses access to temporary chapters.

## Version 1.4 regression checks

After the review fixes and version bump, all 435 Python tests across 12 `test_*.py` files, 63 Node tests and 22 headless Chrome scenarios passed (no failures or skips). The browser run used the real local HTTP service and a deterministic voice. Coverage includes delayed start and replay responses, tab ownership, preparation cancellation on reload, reference changes and partial download cleanup in English and German.

On the reviewed code before the version bump, 20 native renders passed: two Piper, six Qwen CUDA, six resident OmniVoice and six CLI OmniVoice. With one short chapter per engine, two controller replays after unloading the model produced byte-identical PCM per engine without another synthesis or model load. A separate 7,408-segment fixture took 1.745 s to return the first replay data, including 1.703 s for integrity verification. The one-second target remains open for large chapters.

In a separate comparison the resident OmniVoice server identified its language-model backend as Vulkan on the RTX 2070 SUPER. With the same 30 sentences and reversed test order, Qwen CUDA delivered 4.11–4.15 seconds of speech per active second and OmniVoice Vulkan 2.00–2.04. Native generation accounted for 96.6–96.7% of the OmniVoice time. These are different models; the comparison cannot isolate the effect of the GPU backend.

Eight randomized Piper recordings compared 1.3.1 and 1.4 with two German sentences and two takes per sentence and version. All eight were valid mono 16-bit PCM at 22,050 Hz. One sample reached +32767 without a sustained plateau; the largest absolute mean was 0.0065% of full scale. These signal checks cannot assess pronunciation or listening quality. Code comparison found unchanged default Qwen and OmniVoice generation parameters.

### Browser timing with Piper

Muted Chrome, warm Piper Kerstin on CPU, 1×, identical opening, 30 starts per length. Time from click to the first PCM sample above −30.1 dBFS before the muted gain stage was estimated with `getOutputTimestamp()`. No audio device was recorded.

| Characters | Median | p95 | Worst |
|---:|---:|---:|---:|
| 5,000 | 528 ms | 785 ms | 825 ms |
| 50,000 | 668 ms | 832 ms | 887 ms |
| 200,000 | 734 ms | 888 ms | 908 ms |

All 90 starts succeeded. The median buffer offset to the threshold was 249–250 ms. Runs were grouped by length under changing CPU load (system p95 100%). Pairing by run number gave an extra 180 ms from 5k to 200k, above the 100 ms target. The test cannot separate length from competing work. An earlier deterministic test voice showed 36 ms extra. Neither measurement verifies physical output latency.

### Accelerated Piper playback

Six of eight planned Chrome runs finished before the time limit was revised. All six delivered every fetched audio buffer, highlighted the final segment and returned to idle. Five passed the gap check, including 200k characters of prose in a background tab at 1×. The first 50k prose run at 1× showed two scheduling gaps of 3.358 and 1.098 seconds on a 10× accelerated audio clock. These are not measurements of audible gaps at normal speed. The 1.5× runs used a 5× clock. Chrome background timer throttling was disabled for the accelerated tests.

The 50k single-line run at 1.5× was interrupted and the 200k prose run at 1.5× was not started. The suite did not pass overall.

## Physical release gates

**Release blocked: Qwen CUDA endurance failure.** On the RTX 2070 SUPER the 180-second preliminary Live run completed without gaps. The first 60-minute run terminated after about 40.5 minutes and 367 completed segments. Qwen 0.6B CustomVoice Q8 with `vivian:de`, default generation and 1× playback reported an illegal CUDA memory access at `ggml_backend_cuda_synchronize` in native build `b91bca4`. The process exited with `0xC0000409`. The synchronization call is where the error surfaced; the failing operation has not been identified.

The external monitor recorded 8,659 valid samples, a peak of 76 °C and 55–63 °C near the crash. The 80 °C cutoff did not trigger. The incomplete run lost its in-memory gap list. Runs two and three were suspended. No sustained stability or energy improvement is claimed.

The same sentence completed twice earlier in the run. Windows recorded NVIDIA event 153 in the same second as the failure, with no recorded display-driver reset during the run. These observations do not establish the cause or whether this is a regression from 1.3.1.

**Timing limitation:** Qwen can continue synthesizing while the controller waits for space in the audio buffer. Subtracting the entire buffer wait understated the production-time ratio in this run (0.0666 versus 0.2389 from native producer timings). Use producer timing for this comparison. Experimental waits remain disabled.

The revised test budget is 20 minutes of wall time for the entire test round, including warm-up and cooldown. The hour-long trials have been discontinued. A short passing run cannot rule out the observed failure after 40 minutes. Physical loopback, blind listening, cloned-voice comparisons and full long-form coverage remain unverified.

## Isolated CUDA candidate – 2026-12-22

**Release blocked.** The single 300.547-second round on local build `f0b0f52` stopped before GPU preflight. Python: 507 of 513 methods passed, two skipped for missing OmniVoice weights, four affected (one package assertion, one playback test with four failing subtests and two Qwen fixture errors). Nine of twelve Python suites passed. Node passed 63/63 and Chrome passed 22/22 with a deterministic test voice. The earlier results above predate this candidate.

The offline upgrade simulation reported two marker differences, both involving `.realtts-commit`. Rollback after a simulated write failure passed. The internal ZIP built successfully with 4,436 files and a local-only commit marker. Do not distribute it. Neither the previous Qwen crash nor the actual OmniVoice CUDA backend has been verified on this build.

- **`python_embeded` cache filtering:** the candidate `python_embeded/` contained 141 `.pyc` files in 21 `__pycache__` directories (all with source files present) and 0 `.part` files at inspection. `package_release.py` now ignores `__pycache__`, `.pytest_cache`, `*.pyc`, `*.pyo` and `*.part` while copying `python_embeded` and while filtering tracked files; source files and the source folder stay unchanged. The release archive therefore no longer receives local cache artifacts.
- **Optional DLL bundles (contract):** `bin/qwen/runtime/` must contain exactly `qwen.dll`, `ggml.dll`, `ggml-base.dll`, `ggml-cpu.dll` and `ggml-cuda.dll`; `bin/omnivoice/cuda/` must contain exactly `ggml-cuda.dll`. No subfolders, symlinks or junctions. A bundle is validated automatically as soon as files exist in its folder (tracked or untracked) or when forced with `--with-qwen-cuda` / `--with-omnivoice-cuda`. Partial bundles (missing expected files), unknown extra files, subfolders, empty/invalid pins and hash mismatches abort before a destination is created.
- **Trusted hashes:** `app/core/generation.py` contains the five Qwen candidate hashes and the OmniVoice plugin hash. `package_release.py` reads these literals without executing the source. The build hashes were checked against the binaries before packaging.
- **Explicit candidate selection (documented in README):** `REALTTS_QWEN_CANDIDATE=1` is test/A-B only and requires a fresh process plus hash pre-check; the original Qwen runtime in `python_embeded/` remains the default and there is no automatic Qwen switch. If the variable is set while candidate files are missing, extra, unpinned or mismatched, loading fails closed with an error (no silent fallback). `REALTTS_OMNIVOICE_BACKEND` accepts `auto` (default Vulkan → CPU), `vulkan`, `cpu` and `cuda`; the OmniVoice CUDA plugin is never selected automatically and requires the verified `bin/omnivoice/cuda/ggml-cuda.dll` plus the planned test target (compute capability 7.5 / RTX 2070 SUPER; broader hardware is unverified). The original Qwen runtime continues to use CUDA; only the optional Qwen candidate and OmniVoice CUDA plugin are opt-in. Original `bin/omnivoice/shared/` files and `checksums.sha256` remain unchanged; no second cuBLAS copy. Rollback: unset `REALTTS_QWEN_CANDIDATE` and set `REALTTS_OMNIVOICE_BACKEND=auto` (or `vulkan`/`cpu`) in a fresh process; do not delete bundled DLLs manually because the updater does not re-download unchanged files (restore from the archive or use a fresh extraction if files were removed); full 1.4 → 1.3.1 rollback keeps `python_embeded/` and user data and restores the 1.3.1 program files and marker (details in README).
- **New tests in `tests/test_package_release.py`:** cache/part filtering in `python_embeded`; forcing flags and CLI; empty pins block Qwen and OmniVoice bundles; complete verified bundles are packaged; partial Qwen bundle rejected; unknown tracked and untracked extra files rejected; bundle subfolder rejected; hash mismatch rejected; pin source parsed as literal only without executing code; Qwen pin names must match the bundle exactly. Tests use `sys.executable` and test fixtures for `app/core/generation.py`, so they run with the bundled interpreter:

```powershell
python_embeded\python.exe tests\test_package_release.py
```

- **Open:** verification of post-round corrections, upgrade marker, native loading, stability, audio quality and performance. No follow-up run was authorized.

## OmniVoice Fast validation – 2026-12-22

**Fast validation passed; release remains blocked pending integrated software/packaging tests and human listening.** No software or GPU tests were run during this integration step.

- **Integrated build:** separate opt-in EXEs under `bin/omnivoice/runtime/`, build `omnivoice.cpp df5059a (2026-12-22)`, GGML `d5152bf4`; `bin/omnivoice/shared/` (21 files and manifest) stayed byte-identical (B2). A separate isolated copy (`fast-candidate`) and the validated round used the same six files plus six-entry `checksums.sha256`; Fast pins and manifest pin are confirmed in `app/core/generation.py`.
- **Opt-in and trust:** only `REALTTS_OMNIVOICE_FAST=1` in a fresh process selects the Fast pair. Without it the original build is unchanged. Generation and adapter share a fresh verification of both directories, six file hashes, six manifest entries, original manifest and optional CUDA plugin; the child working directory and cleaned `PATH` point to `bin/omnivoice/shared`. Invalid Fast files/pins fail closed with a clear error and no silent fallback.
- **10-sentence pre-check (`round10-20261222-194044`):** complete comparison run with no open or invalid phases; all valid phase pairs were byte-identical. Used as a quick check before the 30-sentence round.
- **30-sentence A/B (`round30f-20261222-195228`):** 8/8 phases and 32/32 contracts passed; 30/30 warm and cold PCM byte-identical for both original vs Fast orders in Vulkan and CUDA; no open or invalid phases. Auto quality comparison found 0 hard/0 soft deviations in both orders. Hearing samples were collected; human listening remains open.
- **Performance (corrected active time, pooled over both orders):** Vulkan +69.99% and CUDA +88.43% for Fast vs original. Per-order gains: Vulkan 63.71% / 76.28%, CUDA 89.73% / 87.13%. Values are offline, anonymized measurements with synthetic thermal-gate timing; they are not a substitute for audible loopback or broad hardware claims.
- **Thermal/safety:** maximum 80.0 °C against the 90.0 °C hard limit of this round (3,451 samples, 0 samples at/above 90 °C, no safety stop; 74→68 °C cooling and 68 °C start threshold unchanged), peak VRAM 2,219 MB, 0 sample errors.
- **Operator decision on Qwen:** the single earlier Qwen CUDA crash (around 40 minutes, build `b91bca4`) is treated by the operator as a non-reproducible exception and not a release blocker, provided the final software test round shows no further Qwen CUDA crash. Long-term Qwen stability remains unproven; the 20-minute round is not an endurance proof.
- **Open:** run the integrated software test suites and package/upgrade simulation (including the extended `check_upgrade_1_4.py` Fast checks) on the committed candidate; complete human listening; verify broader quantizations, languages, voice cloning and long-form runs. No push or release is claimed.

## Playback mode removal – 1.4.2 preparation

The experimental Balanced playback mode and its entire pacing/feedback machinery were removed in the 1.4.2 preparation; only the previous Live behavior remains (on-demand synthesis with the existing audio buffer, pause handling, chapter replay and diagnostics). `app/core/pacing.py`, `tests/test_pacing.py`, the `/api/feedback` route, `AppService.feedback`, `PlaybackController.feedback` and the `mode` option on `/api/speak` / `PlaybackController.speak` no longer exist. The historical sections above describe earlier builds and are kept unchanged; replay metrics still carry `"mode": "replay"` as a metric label only.
