"""Optional end-to-end browser smoke test for RealTTS Portable.

Starts the real HTTP AppService + PlaybackController in an isolated temporary root with a
deterministic fake voice (no installed models, no downloads, no user settings/voices/logs,
no network) and drives headless Chrome through CDP via Node 22's built-in WebSocket
(tests/browser_smoke.js). Chrome runs with --mute-audio, so nothing is audible.

Checks Play of "Echo. Echo." (both occurrences and highlights), Stop, Pause/Resume,
cursor-based play with start fallback, configured reading pauses and prepared file
playback. Optional features that are not present yet are reported as SKIP.

Run from the release folder (portable Python is recommended because app/core/audio.py
imports numpy):

    python_embeded\\python.exe tests\\browser_smoke.py

Exit code 0 = no FAIL (SKIPs allowed), 1 = FAIL or crash, 2 = prerequisite missing/skip.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
RELEASE_ROOT = TESTS_DIR.parent
APP_DIR = RELEASE_ROOT / "app"
NODE_SCRIPT = TESTS_DIR / "browser_smoke.js"
DEFAULT_CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
FALLBACK_CHROME = Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")

FAKE_MODEL_ID = "smoke-fake-piper"
FAKE_MODEL_NAME = "Browser Smoke Fake"
FAKE_PARTIAL_MODEL_ID = "smoke-partial-piper"
FAKE_PARTIAL_MODEL_NAME = "Browser Smoke Partial"


def _find_chrome(explicit: str | None) -> Path | None:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("REALTTS_SMOKE_CHROME", "").strip()
    if env:
        candidates.append(Path(env))
    candidates += [DEFAULT_CHROME, FALLBACK_CHROME]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _node_ok(node: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [node, "-e", "process.stdout.write(process.version + ' ' + (typeof WebSocket === 'function' ? 'ws' : 'nows'))"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    out = (proc.stdout or "").strip()
    return proc.returncode == 0 and out.endswith(" ws"), out or (proc.stderr or "").strip()


def _write_catalog(root: Path) -> None:
    model_file = root / "models" / "smoke" / "fake.bin"
    model_file.parent.mkdir(parents=True, exist_ok=True)
    model_file.write_bytes(b"FAKE")
    # Leftovers for the partial-cleanup regression: one complete file and one .part file.
    (root / "models" / "smoke" / "partial-complete.bin").write_bytes(b"PARTIAL!")
    (root / "models" / "smoke" / "partial-rest.bin.part").write_bytes(b"12345")
    partial_model = {
        "id": FAKE_PARTIAL_MODEL_ID,
        "engine": "piper",
        "name": FAKE_PARTIAL_MODEL_NAME,
        "name_en": FAKE_PARTIAL_MODEL_NAME,
        "description": "Deterministic partial-download fixture for the browser smoke test.",
        "description_en": "Deterministic partial-download fixture for the browser smoke test.",
        "languages": ["de"],
        "license": "test-only",
        "license_note": "test-only",
        "license_note_en": "test-only",
        "source": "test-only",
        "revision": "test",
        "requires": {"gpu": False, "notes": "none", "notes_en": "none"},
        "capabilities": {
            "streaming": "sentence",
            "speed_control": True,
            "gpu": False,
            "voice_cloning": False,
            "instruction_control": False,
            "voice_design": False,
        },
        "voices": [{"id": "partial:de", "label": "Partial (DE)", "language": "de"}],
        "piper": {"voice": "partial", "quality": "test"},
        "files": [
            {
                "path": "models/smoke/partial-complete.bin",
                "url": "https://example.invalid/smoke/partial-complete.bin",
                "size": 8,
                "sha256": "0" * 64,
            },
            {
                "path": "models/smoke/partial-rest.bin",
                "url": "https://example.invalid/smoke/partial-rest.bin",
                "size": 16,
                "sha256": "0" * 64,
            },
        ],
    }
    catalog = {
        "schema": 1,
        "models": [{
            "id": FAKE_MODEL_ID,
            "engine": "piper",
            "name": FAKE_MODEL_NAME,
            "name_en": FAKE_MODEL_NAME,
            "description": "Deterministic fake voice for the optional browser smoke test.",
            "description_en": "Deterministic fake voice for the optional browser smoke test.",
            "languages": ["de"],
            "license": "test-only",
            "license_note": "test-only",
            "license_note_en": "test-only",
            "source": "test-only",
            "revision": "test",
            "requires": {"gpu": False, "notes": "none", "notes_en": "none"},
            "capabilities": {
                "streaming": "sentence",
                "speed_control": True,
                "gpu": False,
                "voice_cloning": False,
                "instruction_control": False,
                "voice_design": False,
            },
            "voices": [{"id": "fake:de", "label": "Fake (DE)", "language": "de"}],
            "piper": {"voice": "fake", "quality": "test"},
            "files": [{
                "path": "models/smoke/fake.bin",
                "url": "https://example.invalid/smoke/fake.bin",
                "size": 4,
                "sha256": "0" * 64,
            }],
        }, partial_model],
    }
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "models.json").write_text(json.dumps(catalog, indent=2), encoding="utf-8")


def _isolate_paths(root: Path) -> None:
    """Redirect all runtime paths to the temp root before importing app modules."""
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    import core.paths as paths  # noqa: PLC0415

    paths.ROOT = root
    paths.MODELS_DIR = root / "models"
    paths.VOICES_DIR = root / "voices"
    paths.CONFIG_DIR = root / "config"
    paths.CACHE_DIR = root / "cache"
    paths.LOGS_DIR = root / "logs"
    paths.CATALOG_FILE = root / "config" / "models.json"
    paths.SETTINGS_FILE = root / "config" / "settings.json"
    paths.CONFIG_YAML_FILE = root / "config" / "config.yaml"
    paths.ACCESS_TOKEN_FILE = root / "config" / "access_token.txt"
    paths.LOG_FILE = root / "logs" / "app.log"
    paths.METRICS_FILE = root / "logs" / "metrics.jsonl"
    paths.RUNTIME_DIRS = (
        paths.MODELS_DIR, paths.VOICES_DIR, paths.CONFIG_DIR, paths.CACHE_DIR, paths.LOGS_DIR,
    )
    for directory in paths.RUNTIME_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


def _make_fake_engine(events_path: Path):
    """Deterministic, non-silent PCM engine; logs load/synthesize calls to JSONL."""
    import array
    import threading
    import time
    import zlib

    from engines.base import AudioChunk, Voice

    write_lock = threading.Lock()
    events_file = open(events_path, "a", encoding="utf-8", buffering=1)

    def record(kind: str, **fields) -> None:
        entry = {"type": kind, "t": round(time.time(), 3)}
        entry.update(fields)
        with write_lock:
            events_file.write(json.dumps(entry, ensure_ascii=False) + "\n")
            events_file.flush()

    frames_per_segment = 24_000 * 12 // 10  # 1.2 s per sentence at 24 kHz
    chunk_frames = 4_800                    # 200 ms chunks (streaming)
    chunk_delay = 0.015

    def pcm_for(text: str, frames: int) -> bytes:
        seed = zlib.crc32(text.encode("utf-8")) & 0xFFFF
        # Values 1000..4999: strictly non-zero so inserted pause silence is unambiguous.
        samples = array.array("h", (1000 + ((i * 37 + seed) % 4000) for i in range(frames)))
        return samples.tobytes()

    class FakeEngine:
        engine_id = "fake"

        def __init__(self, model: dict) -> None:
            self.model = model

        def list_voices(self) -> list[Voice]:
            return [Voice(id="fake:de", label="Fake (DE)", language="de", language_name="german")]

        def load(self, root, cancel=None, **kwargs) -> None:
            record("load", model_id=str(self.model.get("id", "")))

        def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event,
                              instruct: str = "", *args, **kwargs):
            record("synthesize", text=str(text), voice=getattr(voice, "id", ""),
                   instruct=str(instruct or ""))
            pcm = pcm_for(str(text), frames_per_segment)
            chunk_bytes = chunk_frames * 2
            for offset in range(0, len(pcm), chunk_bytes):
                if cancel is not None and cancel.is_set():
                    return
                if chunk_delay:
                    time.sleep(chunk_delay)
                yield AudioChunk(pcm=pcm[offset:offset + chunk_bytes], sample_rate=24_000)

        def pause(self) -> None:
            pass

        def resume(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def unload(self) -> None:
            record("unload")

    events = {"file": events_file, "record": record}
    return FakeEngine, events


def _prepare_app(root: Path, events_path: Path):
    """Patch paths/engine first, then import and construct the real AppService."""
    os.environ.pop("REALTTS_PERFORMANCE_LOG", None)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    _isolate_paths(root)

    import engines.registry as registry  # noqa: PLC0415

    # Saved installed choice stays active on boot without preloading; playback loads lazily.
    (root / "config" / "settings.json").write_text(
        json.dumps({"active_model": FAKE_MODEL_ID}), encoding="utf-8",
    )

    FakeEngine, events = _make_fake_engine(events_path)

    def fake_create_engine(model: dict):
        return FakeEngine(model)

    registry.create_engine = fake_create_engine

    import web.service as service_mod  # noqa: PLC0415
    import web.server as server_mod  # noqa: PLC0415
    import core.thermal as thermal_mod  # noqa: PLC0415
    from core.hardware import GpuInfo  # noqa: PLC0415

    service_mod.detect_gpu = lambda: GpuInfo(False, error="GPU detection skipped (browser smoke test).")
    service_mod.create_engine = fake_create_engine
    # The fake engine does no real compute; keep the host temperature guard below its limit.
    thermal_mod.read_cpu_temperature = lambda: 45.0
    thermal_mod.read_gpu_temperatures = lambda: {}

    service = service_mod.AppService()
    server = server_mod.create_server(service, host="127.0.0.1", port=0, server_mode=False)
    original_handle_error = server.handle_error

    def quiet_handle_error(request, client_address) -> None:
        # Chrome closes keep-alive sockets on shutdown; do not dump harmless reset tracebacks.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        original_handle_error(request, client_address)

    server.handle_error = quiet_handle_error
    thread = threading.Thread(target=server.serve_forever, name="browser-smoke-http", daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return service, server, thread, base, server.token, events


def _kill_chrome_for_root(root: Path) -> None:
    """Safety net: stop Chrome processes whose command line still names this temporary profile."""
    if os.name != "nt":
        return
    pattern = str(root / "chrome-profile").replace("'", "''")
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -and $_.CommandLine.Contains('{pattern}') }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       capture_output=True, timeout=15)
    except Exception:  # noqa: BLE001
        pass


def _http_state(base: str, token: str) -> dict:
    req = urllib.request.Request(base + "/api/state", headers={"X-App-Token": token})
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chrome", help="Chrome/Chromium executable")
    parser.add_argument("--node", default="node", help="Node 22+ executable (default: node)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary root/profile")
    parser.add_argument("--timeout", type=float, default=180.0, help="browser script timeout in seconds")
    args = parser.parse_args(argv)

    node = shutil.which(args.node) or args.node
    ok, version = _node_ok(node)
    if not ok:
        print(f"SKIP (prerequisite): Node 22+ with built-in WebSocket required; got: {version!r}")
        return 2
    chrome = _find_chrome(args.chrome)
    if chrome is None:
        print("SKIP (prerequisite): Chrome not found (use --chrome or REALTTS_SMOKE_CHROME).")
        return 2
    if not NODE_SCRIPT.is_file():
        print(f"ERROR: missing {NODE_SCRIPT}")
        return 1

    temp_root = Path(tempfile.mkdtemp(prefix="realtts-browser-smoke-"))
    profile_dir = temp_root / "chrome-profile"
    events_path = temp_root / "engine-events.jsonl"
    events_path.write_text("", encoding="utf-8")
    result_path = temp_root / "result.json"
    service = server = thread = None
    events = None
    exit_code = 1
    try:
        _write_catalog(temp_root)
        service, server, thread, base, token, events = _prepare_app(temp_root, events_path)
        print(f"[smoke] isolated root: {temp_root}")
        print(f"[smoke] fake model: {FAKE_MODEL_ID}; server: {base}")

        cmd = [
            node, str(NODE_SCRIPT),
            "--url", base, "--token", token, "--model-name", FAKE_MODEL_NAME,
            "--events", str(events_path), "--out", str(result_path),
            "--chrome", str(chrome), "--profile-dir", str(profile_dir),
            "--timeout-ms", str(int(args.timeout * 1000)),
        ]
        timed_out = False
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=args.timeout + 30)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            proc = None
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        else:
            stdout, stderr = proc.stdout or "", proc.stderr or ""
        if stdout.strip():
            print(stdout.rstrip())
        if stderr.strip():
            print(stderr.rstrip(), file=sys.stderr)

        result = None
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                print(f"FAIL: browser result file unreadable: {exc}")
        if result is None:
            print("FAIL: browser script produced no result" + (" (timeout)" if timed_out else ""))
            exit_code = 1
        else:
            checks = result.get("checks") or []
            counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
            print("\n=== Browser smoke results ===")
            for check in checks:
                status = str(check.get("status", "FAIL"))
                counts[status] = counts.get(status, 0) + 1
                detail = str(check.get("detail") or "")
                print(f"{status:4} {check.get('id', '?')}: {check.get('title', '')}"
                      + (f" — {detail}" if detail else ""))
            print(f"[smoke] PASS={counts.get('PASS', 0)} FAIL={counts.get('FAIL', 0)} SKIP={counts.get('SKIP', 0)}")
            if result.get("fatal"):
                print(f"[smoke] fatal: {result['fatal']}")
            try:
                state = _http_state(base, token)
                print(f"[smoke] server state after run: {state.get('state')!r}, status={state.get('status_message')!r}")
            except Exception as exc:  # noqa: BLE001
                print(f"[smoke] server state after run unavailable: {exc}")
            synthesised = sum(1 for e in _read_events(events_path) if e.get("type") == "synthesize")
            print(f"[smoke] fake-engine synthesize calls: {synthesised}")
            exit_code = 0 if (proc is not None and proc.returncode == 0 and not result.get("fatal")
                              and counts.get("FAIL", 0) == 0 and checks) else 1
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"[smoke] setup/run failed: {exc}")
        exit_code = 1
    finally:
        if service is not None:
            try:
                service.shutdown()
            except Exception:  # noqa: BLE001
                pass
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None:
            thread.join(timeout=5)
        if events is not None:
            try:
                events["file"].close()
            except Exception:  # noqa: BLE001
                pass
        if profile_dir.exists():
            _kill_chrome_for_root(temp_root)
            time.sleep(0.3)
        if args.keep:
            print(f"[smoke] kept temp root: {temp_root}")
        else:
            for _ in range(12):
                shutil.rmtree(temp_root, ignore_errors=True)
                if not temp_root.exists():
                    break
                time.sleep(0.2)
    return exit_code


def _read_events(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    return events


if __name__ == "__main__":
    sys.exit(main())
