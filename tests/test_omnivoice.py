"""Self-tests for the OmniVoice adapter. Run: python tests/test_omnivoice.py"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import clones, designs, generation, performance  # noqa: E402
from engines.base import AudioChunk, EngineError, LoadCancelled, Voice  # noqa: E402
from engines.omnivoice_adapter import (  # noqa: E402
    OmniVoiceAdapter,
    _GpuCrash,
    _RunError,
    _ServerUnavailable,
    _cuda_device_supported,
    _is_native_crash,
)
from model_manager.manager import ModelManager  # noqa: E402

def _model() -> dict:
    return ModelManager().get("omnivoice-q8")


def _temp_root_model() -> dict:
    """Model with absolute runtime/weight paths so load() can use a temp log root."""
    model = dict(_model())
    omni = dict(model["omnivoice"])
    for key in ("binary", "base", "tokenizer", "server_binary"):
        value = omni.get(key)
        if value:
            omni[key] = str((ROOT / value).resolve())
    model["omnivoice"] = omni
    return model


class _IsolatedVoiceStore:
    """Temporary clones/designs registries so tests never read or write real voices."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-test-")
        self.root = Path(self._tmp.name)
        self.clones_dir = self.root / "voices" / "qwen" / "clones"
        self.clones_dir.mkdir(parents=True)
        self.clones_file = self.root / "voices" / "qwen" / "clones.json"
        self.designs_file = self.root / "voices" / "qwen" / "designs.json"
        self._patches = [
            mock.patch.object(clones, "CLONES_DIR", self.clones_dir),
            mock.patch.object(clones, "CLONES_FILE", self.clones_file),
            mock.patch.object(clones, "rel", lambda path: str(path)),
            mock.patch.object(clones, "resolve_relative", lambda value: Path(value)),
            mock.patch.object(designs, "DESIGNS_FILE", self.designs_file),
        ]
        for patch in self._patches:
            patch.start()
        self.with_transcript = self._add_clone("clone-with", "Hallo, das ist eine Referenz.")
        self.without_transcript = self._add_clone("clone-without", "")
        self.clones_file.write_text(
            json.dumps({"clones": [self.with_transcript, self.without_transcript]}),
            encoding="utf-8",
        )

    def _add_clone(self, clone_id: str, ref_text: str) -> dict:
        audio = self.clones_dir / f"{clone_id}.wav"
        audio.write_bytes(b"RIFF")  # list_clones only checks that the file exists
        return {
            "id": clone_id,
            "name": clone_id,
            "ref_text": ref_text,
            "file": str(audio),
            "speed": 1.0,
        }

    def close(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        self._tmp.cleanup()


class OmniVoiceCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)

    def test_catalog_entry_and_capabilities(self) -> None:
        model = _model()
        self.assertEqual(model["engine"], "omnivoice")
        self.assertTrue(model["capabilities"]["voice_cloning"])
        self.assertEqual(len(model["files"]), 2)
        omni = model["omnivoice"]
        fast_binary = ROOT / "bin" / "omnivoice" / "runtime" / Path(omni["binary"]).name
        self.assertTrue(fast_binary.is_file(), f"runtime missing: {fast_binary}")
        self.assertTrue(str(omni["base"]).endswith(".gguf"))
        self.assertTrue(str(omni["tokenizer"]).endswith(".gguf"))
        names = {l["code"]: l["name"] for l in omni["languages"]}
        self.assertEqual(names["de"], "German")
        self.assertEqual(names["en"], "English")
        self.assertGreaterEqual(len(omni["voices"]), 4)

    def test_all_quant_variants_are_offered(self) -> None:
        manager = ModelManager()
        expected = {
            "omnivoice-bf16": "BF16",
            "omnivoice-q8": "Q8_0",
            "omnivoice-q4": "Q4_K_M",
            "omnivoice-f32": "F32",
        }
        seen_paths: set[str] = set()
        for model_id, quant in expected.items():
            self.assertTrue(manager.has(model_id), model_id)
            model = manager.get(model_id)
            self.assertEqual(model["engine"], "omnivoice")
            self.assertEqual(len(model["files"]), 2)
            self.assertGreaterEqual(model["segmentation"]["first_max_chars"], 400)
            self.assertGreaterEqual(model["segmentation"]["max_chars"], 400)
            self.assertGreaterEqual(model.get("playback_buffer_seconds", 0), 12.0)
            self.assertEqual(Path(model["omnivoice"]["base"]).name, f"omnivoice-base-{quant}.gguf")
            self.assertEqual(Path(model["omnivoice"]["tokenizer"]).name, f"omnivoice-tokenizer-{quant}.gguf")
            for entry in model["files"]:
                self.assertTrue(entry["url"].split("/")[-1].endswith(f"-{quant}.gguf"))
            for entry in model["files"]:
                self.assertNotIn(entry["path"], seen_paths)
                seen_paths.add(entry["path"])
        self.assertEqual(len(seen_paths), 8)

    def test_voice_list_contains_presets_and_saved_clones(self) -> None:
        adapter = OmniVoiceAdapter(_model())
        voices = adapter.list_voices()
        ids = {v.id for v in voices}
        self.assertIn("preset:narrator_female:de", ids)
        preset = next(v for v in voices if v.id == "preset:narrator_female:de")
        self.assertEqual(preset.language_name, "German")
        self.assertEqual(preset.speaker, "female, middle-aged, low pitch")
        voice_id = "clone:clone-with:de"
        self.assertIn(voice_id, ids)
        voice = next(v for v in voices if v.id == voice_id)
        self.assertEqual(Path(voice.ref_audio), self.store.clones_dir / "clone-with.wav")
        self.assertEqual(voice.ref_text, "Hallo, das ist eine Referenz.")
        self.assertNotIn("clone:clone-without:de", ids)
        self.assertFalse(any(v.id.startswith("clone:clone-without:") for v in voices))

    def test_missing_reference_transcript_is_rejected(self) -> None:
        model = _temp_root_model()
        omni = model["omnivoice"]
        if not all(Path(omni[k]).is_file() for k in ("binary", "base", "tokenizer")):
            self.skipTest("OmniVoice runtime or weights are not installed")
        real_log = ROOT / "logs" / "omnivoice-server.log"
        before = real_log.stat().st_size if real_log.is_file() else None
        with tempfile.TemporaryDirectory(prefix="realtts-omni-root-") as temp:
            temp_root = Path(temp)
            adapter = OmniVoiceAdapter(model)
            try:
                adapter.load(temp_root)
                reference = next((v for v in adapter.list_voices() if v.ref_audio), None)
                self.assertIsNotNone(reference)
                voice = Voice(
                    id="clone:x:de", label="x", language="de", language_name="German",
                    ref_audio=str(reference.ref_audio), ref_text="",
                )
                with self.assertRaises(Exception) as ctx:
                    list(adapter.synthesize_stream("Hallo.", voice, threading.Event()))
                self.assertIn("Transkript", str(ctx.exception))
                self.assertTrue((temp_root / "logs").is_dir())
            finally:
                adapter.unload()
        after = real_log.stat().st_size if real_log.is_file() else None
        self.assertEqual(before, after)


class OmniVoiceHelperTests(unittest.TestCase):
    def test_wav_header_parser(self) -> None:
        header = b"RIFF" + (0).to_bytes(4, "little") + b"WAVE" + b"fmt " + (16).to_bytes(4, "little") + b"\x00" * 16
        data = b"data" + (0xFFFFFFFF).to_bytes(4, "little")
        parse = OmniVoiceAdapter._parse_wav_header
        self.assertIsNone(parse(bytearray(header[:10])))
        self.assertEqual(parse(bytearray(header + data)), len(header) + 8)
        with self.assertRaises(_RunError):
            parse(bytearray(b"NOPE" + b"\x00" * 16))

    def test_gpu_crash_classification(self) -> None:
        self.assertTrue(_is_native_crash(0xC0000005))
        self.assertTrue(_is_native_crash(0xC0000005 - (1 << 32)))
        self.assertFalse(_is_native_crash(1))
        self.assertFalse(_is_native_crash(None))
        self.assertTrue(issubclass(_GpuCrash, _RunError))


class OmniVoiceSynthesisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        omni = _temp_root_model()["omnivoice"]
        if not all(Path(omni[k]).is_file() for k in ("binary", "base", "tokenizer")):
            self.skipTest("OmniVoice-Laufzeit oder -Gewichte nicht installiert")

    def test_synthesize_stream_german_preset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-root-") as temp:
            temp_root = Path(temp)
            adapter = OmniVoiceAdapter(_temp_root_model())
            pcm = bytearray()
            rates = set()
            try:
                adapter.load(temp_root)
                voice = next(v for v in adapter.list_voices() if v.id == "preset:narrator_female:de")
                for chunk in adapter.synthesize_stream(
                    "Hallo! Das ist ein kurzer Test.", voice, threading.Event()
                ):
                    pcm.extend(chunk.pcm)
                    rates.add(chunk.sample_rate)
                self.assertTrue((temp_root / "logs").is_dir())
            finally:
                adapter.unload()
        self.assertGreater(len(pcm), 24000)  # > 0.5 s at 24 kHz s16le
        self.assertEqual(rates, {24000})
        self.assertEqual(len(pcm) % 2, 0)


class OmniVoiceCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        self.adapter = OmniVoiceAdapter(_model())
        self.adapter._binary = Path(sys.executable)  # only used as process cwd
        self.adapter._attempt_backend = "cpu"

    def test_cli_partial_audio_then_nonzero_exit_raises(self) -> None:
        script = (
            "import sys; data = b'\\x01\\x02' * 3000; "
            "header = (b'RIFF' + (36 + len(data)).to_bytes(4, 'little') + b'WAVE' + "
            "b'fmt ' + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + "
            "(1).to_bytes(2, 'little') + (24000).to_bytes(4, 'little') + "
            "(48000).to_bytes(4, 'little') + (2).to_bytes(2, 'little') + "
            "(16).to_bytes(2, 'little') + b'data' + len(data).to_bytes(4, 'little')); "
            "sys.stdout.buffer.write(header + data); sys.stdout.buffer.flush(); sys.exit(3)"
        )
        chunks = []
        with self.assertRaises(_RunError) as ctx:
            for chunk in self.adapter._run_once(
                [sys.executable, "-c", script], "Hallo.", threading.Event(), False
            ):
                chunks.append(chunk)
        self.assertGreater(len(chunks), 0)
        self.assertEqual(sum(len(c.pcm) for c in chunks), 6000)
        self.assertIn("Exit-Code 3", str(ctx.exception))

    def test_cli_exit_zero_without_output_raises(self) -> None:
        with self.assertRaises(_RunError) as ctx:
            list(self.adapter._run_once(
                [sys.executable, "-c", "pass"], "Hallo.", threading.Event(), False
            ))
        self.assertIn("ohne gültige WAV-Ausgabe", str(ctx.exception))

    def test_cli_exit_zero_with_empty_wav_raises(self) -> None:
        script = (
            "import sys; header = b'RIFF' + (36).to_bytes(4, 'little') + b'WAVE' + "
            "b'fmt ' + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + "
            "(1).to_bytes(2, 'little') + (24000).to_bytes(4, 'little') + "
            "(48000).to_bytes(4, 'little') + (2).to_bytes(2, 'little') + "
            "(16).to_bytes(2, 'little') + b'data' + (0).to_bytes(4, 'little'); "
            "sys.stdout.buffer.write(header); sys.stdout.buffer.flush()"
        )
        with self.assertRaises(_RunError) as ctx:
            list(self.adapter._run_once(
                [sys.executable, "-c", script], "Hallo.", threading.Event(), False
            ))
        self.assertIn("ohne Audiodaten", str(ctx.exception))

    def test_cli_timeout_terminates_hung_process(self) -> None:
        created: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spy(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            created.append(proc)
            return proc

        started = time.monotonic()
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", new=spy), \
                mock.patch("engines.omnivoice_adapter._RUN_TIMEOUT", 0.5):
            with self.assertRaises(_RunError) as ctx:
                list(self.adapter._run_once(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    "Hallo.", threading.Event(), False,
                ))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertIn("Zeitlimit", str(ctx.exception))
        self.assertEqual(len(created), 1)
        self.assertIsNotNone(created[0].poll())
        self.assertEqual(self.adapter._procs, [])


class _FakeResidentServer:
    """Loopback HTTP server that holds POST requests until aborted."""

    def __init__(self, response: bytes = b"RIFF", block: bool = True) -> None:
        self.response = response
        self.block = block
        self.abort = threading.Event()
        self.started = threading.Event()
        self.idle = threading.Event()
        self.lock = threading.Lock()
        self.active = 0
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                with owner.lock:
                    owner.active += 1
                    owner.started.set()
                try:
                    if owner.block:
                        owner.abort.wait(10.0)
                finally:
                    with owner.lock:
                        owner.active -= 1
                        if owner.active == 0:
                            owner.idle.set()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(owner.response)))
                    self.end_headers()
                    self.wfile.write(owner.response)
                except OSError:
                    pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "_FakeResidentServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.abort.set()
        self.httpd.shutdown()
        self.httpd.server_close()


class _FakeServerProc:
    """Minimal Popen stand-in; terminate() aborts the fake server's request."""

    def __init__(self, server: _FakeResidentServer | None = None,
                 on_terminate=None) -> None:
        self.server = server
        self.on_terminate = on_terminate
        self.terminated = threading.Event()
        self._dead = False

    def poll(self):
        return 0 if self._dead else None

    def terminate(self) -> None:
        self._dead = True
        self.terminated.set()
        if self.server is not None:
            self.server.abort.set()
        if self.on_terminate is not None:
            self.on_terminate()

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout=None):
        return 0 if self._dead else None


def _fake_omni_model(root: Path) -> dict:
    """Minimal catalog entry with dummy runtime files under ``root`` (no weights)."""
    for name in ("omnivoice.exe", "base.gguf", "tokenizer.gguf", "tts-server.exe"):
        (root / name).write_bytes(b"fake")
    return {
        "id": "omnivoice-fake", "name": "Fake", "engine": "omnivoice",
        "omnivoice": {
            "binary": "omnivoice.exe",
            "base": "base.gguf",
            "tokenizer": "tokenizer.gguf",
            "server_binary": "tts-server.exe",
            "languages": [{"code": "de", "name": "German"}],
            "voices": [{"id": "narrator_female", "label": "Narrator",
                        "instruct": "female, middle-aged, low pitch", "seed": 4242}],
        },
    }


def _wav_bytes(payload: bytes = b"\x01\x02" * 50) -> bytes:
    header = (
        b"RIFF" + (36 + len(payload)).to_bytes(4, "little") + b"WAVE"
        + b"fmt " + (16).to_bytes(4, "little") + (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little") + (24000).to_bytes(4, "little")
        + (48000).to_bytes(4, "little") + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little") + b"data" + len(payload).to_bytes(4, "little")
    )
    return header + payload


class _StuckProcess:
    """Fake CLI process whose stdout ends but which never reports an exit code."""

    def __init__(self, output: bytes) -> None:
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        try:
            os.write(out_w, output)
        finally:
            os.close(out_w)
            os.close(err_w)
        self.stdout = os.fdopen(out_r, "rb", buffering=0)
        self.stderr = os.fdopen(err_r, "rb", buffering=0)
        self.stdin = io.BytesIO()
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired("stuck", timeout)


class OmniVoiceResidentCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        self.adapter = OmniVoiceAdapter(_model())
        self.adapter._server_active = True

    def test_cancel_aborts_inflight_request_before_next_request(self) -> None:
        server = _FakeResidentServer(block=True).start()
        self.addCleanup(server.stop)
        proc = _FakeServerProc(server)
        self.adapter._server_proc = proc
        self.adapter._server_port = server.port

        cancel = threading.Event()
        result: list[bytes | None] = []
        worker = threading.Thread(
            target=lambda: result.append(
                self.adapter._server_request("/v1/audio/speech", {"input": "Hallo"}, 10.0, cancel)
            ),
            daemon=True,
        )
        worker.start()
        self.assertTrue(server.started.wait(2.0), "request never reached fake server")
        self.assertEqual(server.active, 1)

        cancel.set()
        worker.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [None])
        self.assertTrue(proc.terminated.is_set())
        self.assertIsNone(self.adapter._server_proc)
        self.assertIsNone(self.adapter._server_port)
        self.assertTrue(self.adapter._server_dirty)
        self.assertTrue(server.idle.wait(2.0), "cancelled request was still running")
        self.assertEqual(server.active, 0)

        next_server = _FakeResidentServer(response=b"RIFF-ok", block=False).start()
        self.addCleanup(next_server.stop)
        next_proc = _FakeServerProc(next_server)
        self.adapter._server_proc = next_proc
        self.adapter._server_port = next_server.port
        body = self.adapter._server_request(
            "/v1/audio/speech", {"input": "Hallo"}, 5.0, threading.Event()
        )
        self.assertEqual(body, b"RIFF-ok")
        self.assertEqual(next_server.active, 0)

    def test_dirty_server_restarts_before_next_use_or_falls_back(self) -> None:
        root = self.store.root
        self.adapter._root = root
        self.adapter._server_active = True
        self.adapter._server_dirty = True
        with mock.patch.object(self.adapter, "_start_server", return_value=True) as start:
            self.adapter._ensure_server()
            start.assert_called_once_with(root, cancel=None, warmup=False)
        self.assertFalse(self.adapter._server_dirty)
        self.assertTrue(self.adapter._server_active)

        self.adapter._server_active = True
        self.adapter._server_dirty = True
        self.adapter._server_binary = None
        self.adapter._ensure_server()
        self.assertFalse(self.adapter._server_dirty)
        self.assertFalse(self.adapter._server_active)

    def test_synthesize_stream_dirty_restart_failure_tries_each_backend_once(self) -> None:
        adapter = self.adapter
        adapter._loaded = True
        adapter._binary = Path(sys.executable)
        adapter._base = Path(sys.executable)
        adapter._tokenizer = Path(sys.executable)
        adapter._root = self.store.root
        adapter._server_active = True
        adapter._server_dirty = True
        voice = next(v for v in adapter.list_voices() if v.id == "preset:narrator_female:de")
        calls: list[str | None] = []

        def fake_start(root: Path, cancel=None, warmup: bool = True) -> bool:
            calls.append(adapter._attempt_backend)
            return False

        with mock.patch.object(adapter, "_start_server", side_effect=fake_start), \
                mock.patch.object(adapter, "_run_once", side_effect=AssertionError("kein CLI-Retry")):
            with self.assertRaises(Exception):
                list(adapter.synthesize_stream("Hallo.", voice, threading.Event()))
        self.assertEqual(calls, ["vulkan"])
        self.assertEqual(adapter._failed_backends, {"cuda", "vulkan"})
        self.assertFalse(adapter._server_active)
        self.assertFalse(adapter._force_cpu)


class _DeadServerProc:
    """Fake resident server process that already exited with a given return code."""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.terminated = True

    def wait(self, timeout=None):
        return self.returncode


class OmniVoiceDeadServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-fake-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.adapter = OmniVoiceAdapter(_fake_omni_model(self.root))
        self.addCleanup(self.adapter._stop_server)
        self.adapter._binary = self.root / "omnivoice.exe"
        self.adapter._base = self.root / "base.gguf"
        self.adapter._tokenizer = self.root / "tokenizer.gguf"
        self.adapter._server_binary = self.root / "tts-server.exe"
        self.adapter._root = self.root
        self.adapter._loaded = True
        self.adapter._server_active = True
        self.voice = next(v for v in self.adapter.list_voices() if v.id == "preset:narrator_female:de")

    def test_server_error_log_does_not_echo_response_detail(self) -> None:
        adapter = self.adapter
        adapter._server_proc = _FakeServerProc()
        adapter._server_port = 12345
        adapter._server_dirty = False
        secret = "SECRET-BOOK-TEXT-123"
        with mock.patch.dict(os.environ, {"REALTTS_OMNIVOICE_BACKEND": "vulkan"}, clear=False), \
                mock.patch.object(
                    adapter, "_synthesize_via_server",
                    side_effect=_ServerUnavailable(f"HTTP 500: {secret}"),
                ), \
                mock.patch.object(adapter, "_run_once", return_value=iter(())), \
                self.assertLogs(level="WARNING") as logs:
            adapter._server_confirmed_backend = "vulkan"
            with self.assertRaises(Exception):
                list(adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
        joined = "\n".join(logs.output)
        self.assertNotIn(secret, joined)
        self.assertIn("Backend-Fallback", joined)
        self.assertIn("HTTP 500", joined)
        self.assertIn("vulkan", adapter._failed_backends)

    def test_server_start_failure_log_does_not_echo_exception_detail(self) -> None:
        adapter = self.adapter
        secret = "SECRET-INSTRUCTION-REFERENCE-777"
        with mock.patch.dict(os.environ, {"REALTTS_OMNIVOICE_BACKEND": "cpu"}, clear=False), \
                mock.patch(
                    "engines.omnivoice_adapter.subprocess.Popen",
                    side_effect=RuntimeError(secret),
                ), \
                self.assertLogs(level="WARNING") as logs:
            self.assertFalse(adapter._start_server(self.root))
        joined = "\n".join(logs.output)
        self.assertNotIn(secret, joined)
        self.assertIn("Backend-Fallback", joined)

    def test_dead_server_falls_back_to_next_backend_on_next_segment(self) -> None:
        adapter = self.adapter
        dead = _DeadServerProc(1)
        dead_log = io.BytesIO()
        adapter._server_proc = dead
        adapter._server_port = 12345
        adapter._server_log = dead_log
        adapter._server_dirty = False
        new_proc = _FakeServerProc()
        starts: list[tuple[Path, bool, str | None]] = []

        def fake_start(root: Path, cancel=None, warmup: bool = True) -> bool:
            starts.append((root, warmup, adapter._attempt_backend))
            adapter._server_proc = new_proc
            adapter._server_port = 23456
            adapter._server_backend = adapter._attempt_backend
            return True

        chunk = AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)
        with mock.patch.object(adapter, "_start_server", side_effect=fake_start), \
                mock.patch.object(adapter, "_synthesize_via_server", return_value=iter([chunk])), \
                mock.patch.object(adapter, "_run_once", side_effect=AssertionError("CLI darf nicht laufen")):
            chunks = list(adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
        self.assertTrue(chunks and chunks == [chunk])
        self.assertEqual(starts, [(self.root, False, "vulkan")])
        self.assertFalse(adapter._force_cpu)
        self.assertIn("cuda", adapter._failed_backends)
        self.assertTrue(dead_log.closed)
        self.assertIs(adapter._server_proc, new_proc)
        self.assertEqual(adapter._server_port, 23456)
        self.assertFalse(adapter._server_dirty)
        self.assertTrue(adapter._server_active)

    def test_dead_gpu_crashed_server_restarts_on_vulkan(self) -> None:
        adapter = self.adapter
        dead = _DeadServerProc(0xC0000005)
        adapter._server_proc = dead
        adapter._server_port = 12345
        adapter._server_dirty = False
        created: dict = {}
        popen_kwargs: dict = {}

        def fake_popen(*args, **kwargs):
            proc = _FakeServerProc()
            created["proc"] = proc
            popen_kwargs.update(kwargs)
            return proc

        def fake_http(method, path, payload, timeout):
            if method == "GET" and path == "/v1/models":
                return json.dumps({"data": [{"id": "base.gguf"}]}).encode("utf-8")
            if method == "GET" and path == "/v1/audio/voices":
                return b"{}"
            if method == "POST" and path == "/v1/audio/speech":
                return _wav_bytes()
            raise AssertionError(f"Unerwarteter HTTP-Aufruf: {method} {path}")

        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", side_effect=fake_popen), \
                mock.patch.object(adapter, "_http", side_effect=fake_http):
            chunks = list(adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
        self.assertFalse(adapter._force_cpu)
        self.assertEqual(popen_kwargs["env"]["GGML_BACKEND"], "Vulkan0")
        self.assertIn("cuda", adapter._failed_backends)
        self.assertIs(adapter._server_proc, created["proc"])
        self.assertIsNotNone(adapter._server_port)
        self.assertFalse(adapter._server_dirty)
        self.assertTrue(adapter._server_active)
        self.assertEqual(b"".join(c.pcm for c in chunks), b"\x01\x02" * 50)

    def test_server_unavailable_falls_back_then_restarts_next_segment(self) -> None:
        adapter = self.adapter
        old_proc = _FakeServerProc()
        adapter._server_proc = old_proc
        adapter._server_port = 12345
        adapter._server_dirty = False
        adapter._server_backend = "cuda"
        adapter._server_confirmed_backend = "cuda"
        chunk = AudioChunk(pcm=b"\x03\x04" * 10, sample_rate=24000)
        starts: list[tuple[Path, bool, str | None]] = []
        calls: list[int] = []

        def fake_server_synth(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise _ServerUnavailable("kaputt")
            return iter([chunk])

        def fake_start(root: Path, cancel=None, warmup: bool = True) -> bool:
            starts.append((root, warmup, adapter._attempt_backend))
            if len(calls) >= 1:
                adapter._server_proc = _FakeServerProc()
                adapter._server_port = 23456
                adapter._server_backend = adapter._attempt_backend
            return True

        with mock.patch.object(adapter, "_start_server", side_effect=fake_start), \
                mock.patch.object(adapter, "_synthesize_via_server", side_effect=fake_server_synth), \
                mock.patch.object(adapter, "_run_once", side_effect=AssertionError("CLI darf nicht laufen")):
            chunks = list(adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
        self.assertEqual(chunks, [chunk])
        self.assertTrue(old_proc.terminated.is_set())
        self.assertIn("cuda", adapter._failed_backends)
        self.assertFalse(adapter._force_cpu)
        self.assertEqual(starts, [(self.root, False, "vulkan")])
        self.assertEqual(adapter._server_port, 23456)
        self.assertFalse(adapter._server_dirty)
        self.assertTrue(adapter._server_active)

        # Next segment uses the restarted Vulkan server without touching the failed backend.
        with mock.patch.object(adapter, "_start_server", side_effect=AssertionError("kein Neustart")), \
                mock.patch.object(adapter, "_synthesize_via_server", return_value=iter([chunk])), \
                mock.patch.object(adapter, "_run_once", side_effect=AssertionError("CLI darf nicht laufen")):
            again = list(adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
        self.assertEqual(again, [chunk])


class _CancelDuringWarmupHttp:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self.warmup_started = threading.Event()
        self.release = threading.Event()

    def __call__(self, method: str, path: str, payload, timeout: float) -> bytes:
        if method == "GET" and path == "/v1/models":
            return json.dumps({"data": [{"id": self.model_id}]}).encode("utf-8")
        if method == "GET" and path == "/v1/audio/voices":
            return b"{}"
        if method == "POST" and path == "/v1/audio/speech":
            self.warmup_started.set()
            self.release.wait(5.0)
            raise _ServerUnavailable("abgebrochen")
        raise AssertionError(f"Unerwarteter HTTP-Aufruf: {method} {path}")


_FAST_EXE_CLI = "omnivoice-tts-windows-x86_64.exe"
_FAST_EXE_SERVER = "tts-server-windows-x86_64.exe"
_FAST_DLL_NAMES = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "vcomp140.dll")
_FAST_FILE_DATA = {
    _FAST_EXE_CLI: b"fast-cli",
    _FAST_EXE_SERVER: b"fast-server",
    **{name: b"vc-runtime-" + name.encode("ascii") for name in _FAST_DLL_NAMES},
}


def _fast_pins() -> tuple[dict[str, str], str]:
    import hashlib
    file_hashes = {
        name: hashlib.sha256(data).hexdigest() for name, data in _FAST_FILE_DATA.items()
    }
    manifest_bytes = "".join(
        f"{file_hashes[name]}  {name}\n" for name in sorted(_FAST_FILE_DATA)
    ).encode("utf-8")
    return file_hashes, hashlib.sha256(manifest_bytes).hexdigest()


def _install_fast_pins(testcase: unittest.TestCase) -> None:
    file_hashes, manifest_hash = _fast_pins()
    patches = [
        mock.patch.object(generation, "OMNIVOICE_FAST_BINARY_SHA256", file_hashes),
        mock.patch.object(generation, "OMNIVOICE_FAST_MANIFEST_SHA256", manifest_hash),
        mock.patch.object(generation, "OMNIVOICE_FAST_BUILD", "fixture fast build"),
        mock.patch.dict(generation._omnivoice_cache, {}, clear=True),
        mock.patch.dict(generation._hash_cache, {}, clear=True),
    ]
    for patch in patches:
        patch.start()
        testcase.addCleanup(patch.stop)


def _write_fast_bundle(fast_dir: Path) -> None:
    fast_dir.mkdir(parents=True, exist_ok=True)
    for name, data in _FAST_FILE_DATA.items():
        (fast_dir / name).write_bytes(data)
    file_hashes, _ = _fast_pins()
    lines = [f"{file_hashes[name]}  {name}" for name in sorted(_FAST_FILE_DATA)]
    (fast_dir / "checksums.sha256").write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


class OmniVoiceLoadAndRestartCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        _install_fast_pins(self)

    def _model_root(self) -> tuple[tempfile.TemporaryDirectory, Path, dict]:
        tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-fake-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        model, _omni_dir, _plugin = _layout_omni(root)
        return tmp, root, model

    def test_load_preset_cancel_raises_before_setup(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        cancel = threading.Event()
        cancel.set()
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen:
            with self.assertRaises(LoadCancelled) as ctx:
                adapter.load(root, cancel=cancel)
        popen.assert_not_called()
        self.assertFalse(adapter._loaded)
        self.assertFalse((root / "logs").exists())
        self.assertIn("abgebrochen", str(ctx.exception).lower())

    def test_load_cancel_during_server_readiness_cleans_up(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        cancel = threading.Event()
        created: dict = {}

        def fake_popen(*args, **kwargs):
            proc = _FakeServerProc()
            created["proc"] = proc
            created["log"] = kwargs["stdout"]
            return proc

        def fake_http(method, path, payload, timeout):
            cancel.set()
            raise _ServerUnavailable("noch nicht bereit")

        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", side_effect=fake_popen), \
                mock.patch.object(adapter, "_http", side_effect=fake_http), \
                mock.patch("engines.omnivoice_adapter._SERVER_READY_TIMEOUT", 5.0):
            with self.assertRaises(LoadCancelled):
                adapter.load(root, cancel=cancel)
        self.assertTrue(created["proc"].terminated.is_set())
        self.assertTrue(created["log"].closed)
        self.assertFalse(adapter._loaded)
        self.assertIsNone(adapter._server_proc)
        self.assertIsNone(adapter._server_log)
        self.assertIsNone(adapter._root)
        self.assertFalse(adapter._server_active)
        self.assertFalse(adapter._server_dirty)

    def test_load_cancel_during_warmup_aborts_server(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        cancel = threading.Event()
        http = _CancelDuringWarmupHttp(Path(model["omnivoice"]["base"]).name)
        created: dict = {}

        def fake_popen(*args, **kwargs):
            proc = _FakeServerProc(on_terminate=http.release.set)
            created["proc"] = proc
            created["log"] = kwargs["stdout"]
            return proc

        outcome: list[object] = []

        def run_load() -> None:
            try:
                adapter.load(root, cancel=cancel)
                outcome.append("loaded")
            except BaseException as exc:  # noqa: BLE001 - forwarded to the test
                outcome.append(exc)

        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", side_effect=fake_popen), \
                mock.patch.object(adapter, "_http", side_effect=http):
            worker = threading.Thread(target=run_load, daemon=True)
            worker.start()
            self.assertTrue(http.warmup_started.wait(3.0), "Warm-up wurde nicht erreicht")
            cancel.set()
            worker.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], LoadCancelled)
        self.assertTrue(created["proc"].terminated.is_set())
        self.assertTrue(created["log"].closed)
        self.assertFalse(adapter._loaded)
        self.assertIsNone(adapter._server_proc)
        self.assertIsNone(adapter._server_log)
        self.assertFalse(adapter._server_active)
        self.assertFalse(adapter._server_dirty)

    def test_restart_after_cancel_checks_cancel_and_skips_warmup(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        adapter._binary = root / "omnivoice.exe"
        adapter._base = root / "base.gguf"
        adapter._tokenizer = root / "tokenizer.gguf"
        adapter._server_binary = root / "tts-server.exe"
        adapter._root = root
        adapter._loaded = True
        adapter._server_active = True
        adapter._server_dirty = True
        cancel = threading.Event()
        calls: list[tuple[str, str]] = []
        created: dict = {}

        def fake_popen(*args, **kwargs):
            proc = _FakeServerProc()
            created["proc"] = proc
            created["log"] = kwargs["stdout"]
            return proc

        def fake_http(method, path, payload, timeout):
            calls.append((method, path))
            cancel.set()
            raise _ServerUnavailable("noch nicht bereit")

        started = time.monotonic()
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", side_effect=fake_popen), \
                mock.patch.object(adapter, "_http", side_effect=fake_http), \
                mock.patch("engines.omnivoice_adapter._SERVER_READY_TIMEOUT", 10.0):
            adapter._ensure_server(cancel)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(calls, [("GET", "/v1/models")])
        self.assertTrue(created["proc"].terminated.is_set())
        self.assertTrue(created["log"].closed)
        self.assertIsNone(adapter._server_proc)
        self.assertIsNone(adapter._server_log)
        self.assertTrue(adapter._server_dirty, "Neustart muss für den nächsten Satz vorgemerkt bleiben")
        self.assertTrue(adapter._server_active)

    def test_restart_without_cancel_skips_warmup(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter._stop_server)
        adapter._binary = root / "omnivoice.exe"
        adapter._base = root / "base.gguf"
        adapter._tokenizer = root / "tokenizer.gguf"
        adapter._server_binary = root / "tts-server.exe"
        adapter._root = root
        adapter._loaded = True
        adapter._server_active = True
        adapter._server_dirty = True
        created: dict = {}

        def fake_popen(*args, **kwargs):
            proc = _FakeServerProc()
            created["proc"] = proc
            created["log"] = kwargs["stdout"]
            return proc

        def fake_http(method, path, payload, timeout):
            if method == "GET" and path == "/v1/models":
                return json.dumps({"data": [{"id": "base.gguf"}]}).encode("utf-8")
            if method == "GET" and path == "/v1/audio/voices":
                return b"{}"
            raise AssertionError("Warm-up darf beim Neustart nicht laufen")

        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", side_effect=fake_popen), \
                mock.patch.object(adapter, "_http", side_effect=fake_http):
            adapter._ensure_server(threading.Event())
        self.assertTrue(adapter._server_active)
        self.assertFalse(adapter._server_dirty)
        self.assertIs(adapter._server_proc, created["proc"])
        self.assertFalse(created["proc"].terminated.is_set())
        self.assertFalse(created["log"].closed)

    def test_restart_preset_cancel_does_not_start_process(self) -> None:
        _tmp, root, model = self._model_root()
        adapter = OmniVoiceAdapter(model)
        adapter._root = root
        adapter._loaded = True
        adapter._server_active = True
        adapter._server_dirty = True
        cancel = threading.Event()
        cancel.set()
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen, \
                mock.patch.object(adapter, "_start_server") as start:
            adapter._ensure_server(cancel)
        popen.assert_not_called()
        start.assert_not_called()
        self.assertTrue(adapter._server_dirty)


class OmniVoiceErrorPathTests(unittest.TestCase):
    def test_popen_failure_closes_server_log_handle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-fake-") as temp:
            root = Path(temp)
            adapter = OmniVoiceAdapter(_fake_omni_model(root))
            adapter._binary = root / "omnivoice.exe"
            adapter._base = root / "base.gguf"
            adapter._tokenizer = root / "tokenizer.gguf"
            adapter._server_binary = root / "tts-server.exe"
            adapter._root = root
            adapter._loaded = True
            adapter._attempt_backend = "cpu"
            with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                            side_effect=OSError("Start fehlgeschlagen")) as popen:
                started = adapter._start_server(root)
            self.assertFalse(started)
            handle = popen.call_args.kwargs["stdout"]
            self.assertTrue(handle.closed)
            self.assertIsNone(adapter._server_proc)
            self.assertIsNone(adapter._server_log)

    def test_run_once_missing_exit_code_raises_run_error(self) -> None:
        adapter = OmniVoiceAdapter(_model())
        adapter._binary = Path(sys.executable)
        adapter._attempt_backend = "cpu"
        proc = _StuckProcess(_wav_bytes())
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen", return_value=proc):
            with self.assertRaises(_RunError) as ctx:
                list(adapter._run_once(["fake"], "Hallo.", threading.Event(), False))
        self.assertIn("Exit-Code", str(ctx.exception))
        self.assertTrue(proc.terminated)
        self.assertEqual(adapter._procs, [])


class OmniVoiceGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-gen-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.adapter = OmniVoiceAdapter(_model())
        self.addCleanup(self.adapter._stop_server)
        self.adapter._binary = self.root / "omnivoice.exe"
        self.adapter._base = self.root / "base.gguf"
        self.adapter._tokenizer = self.root / "tokenizer.gguf"
        self.adapter._server_binary = self.root / "tts-server.exe"
        self.adapter._root = self.root
        self.adapter._loaded = True
        self.adapter._server_active = True
        self.voice = next(v for v in self.adapter.list_voices() if v.id == "preset:narrator_female:de")

    def _use_server(self) -> None:
        self.adapter._server_proc = _FakeServerProc()
        self.adapter._server_port = 12345
        self.adapter._server_dirty = False
        self.adapter._server_backend = "cuda"
        self.adapter._server_confirmed_backend = "cuda"

    def test_server_uses_random_seed_by_default_and_override(self) -> None:
        self._use_server()
        payloads: list[dict] = []

        def fake_request(path, payload, timeout, cancel):
            payloads.append(dict(payload))
            return _wav_bytes()

        with mock.patch("engines.omnivoice_adapter.secrets") as fake_secrets, \
                mock.patch.object(self.adapter, "_server_request", side_effect=fake_request):
            fake_secrets.randbelow.side_effect = [101, 202]
            chunks = list(self.adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
            self.assertTrue(chunks)
            list(self.adapter.synthesize_stream("Hallo.", self.voice, threading.Event(), generation={}))
            list(self.adapter.synthesize_stream(
                "Hallo.", self.voice, threading.Event(), generation={"seed": 777}
            ))
            list(self.adapter.synthesize_stream(
                "Hallo.", self.voice, threading.Event(), generation={"seed": 0}
            ))
        self.assertEqual([p["seed"] for p in payloads], [101, 202, 777, 0])
        self.assertEqual(fake_secrets.randbelow.call_args_list, [
            mock.call(generation.SEED_MAX + 1), mock.call(generation.SEED_MAX + 1),
        ])
        self.assertEqual(payloads[0]["language"], "German")
        self.assertEqual(payloads[0]["response_format"], "wav")

    def test_cli_uses_random_seed_by_default_and_override(self) -> None:
        argv_seen: list[list[str]] = []

        def fake_run_once(argv, text, cancel, cpu):
            argv_seen.append(list(argv))
            return iter([AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)])

        with mock.patch("engines.omnivoice_adapter.secrets") as fake_secrets, \
                mock.patch.object(self.adapter, "_run_once", side_effect=fake_run_once):
            fake_secrets.randbelow.side_effect = [303]
            list(self.adapter.synthesize_stream("Hallo.", self.voice, threading.Event()))
            list(self.adapter.synthesize_stream(
                "Hallo.", self.voice, threading.Event(), generation={"seed": 777}
            ))
            list(self.adapter.synthesize_stream(
                "Hallo.", self.voice, threading.Event(), generation={"seed": 0}
            ))
        seeds = [argv[argv.index("--seed") + 1] for argv in argv_seen]
        self.assertEqual(seeds, ["303", "777", "0"])
        self.assertEqual(fake_secrets.randbelow.call_args_list, [mock.call(generation.SEED_MAX + 1)])

    def test_invalid_generation_rejected_before_request(self) -> None:
        self._use_server()
        with mock.patch.object(self.adapter, "_server_request") as request:
            with self.assertRaises(Exception) as ctx:
                list(self.adapter.synthesize_stream(
                    "Hallo.", self.voice, threading.Event(), generation={"seed": -1}
                ))
            self.assertIn("seed", str(ctx.exception))
        request.assert_not_called()

    def test_backend_status_marks_confirmed_unknown(self) -> None:
        self.assertEqual(self.adapter.backend_status(), {
            "requested": "auto", "selected": "unknown", "confirmed": "unknown",
            "codec": "unknown", "fallback_reason": "none",
        })
        self.adapter._force_cpu = True
        self.assertEqual(self.adapter.backend_status(), {
            "requested": "auto", "selected": "unknown", "confirmed": "unknown",
            "codec": "unknown", "fallback_reason": "none",
        })


class OmniVoicePerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        performance.reset()
        self.store = _IsolatedVoiceStore()
        self.addCleanup(self.store.close)
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-perf-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log_path = self.root / "performance.jsonl"
        self.env = mock.patch.dict(
            os.environ,
            {
                performance.ENV_VAR: str(self.log_path),
                performance.GPU_ENV_VAR: "0",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(performance.reset)
        self.adapter = OmniVoiceAdapter(_model())
        self.addCleanup(self.adapter._stop_server)
        self.adapter._binary = self.root / "omnivoice.exe"
        self.adapter._base = self.root / "base.gguf"
        self.adapter._tokenizer = self.root / "tokenizer.gguf"
        self.adapter._server_binary = self.root / "tts-server.exe"
        self.adapter._root = self.root
        self.adapter._loaded = True
        self.adapter._server_active = True
        self.voice = next(v for v in self.adapter.list_voices() if v.id == "preset:narrator_female:de")

    def test_server_request_and_wav_arrival_events(self) -> None:
        self.adapter._server_proc = _FakeServerProc()
        self.adapter._server_port = 12345
        self.adapter._server_dirty = False
        self.adapter._server_confirmed_backend = "cuda"
        with mock.patch.object(self.adapter, "_server_request", return_value=_wav_bytes()):
            chunks = list(self.adapter.synthesize_stream(
                "Hallo.", self.voice, threading.Event(), generation={"seed": 777}
            ))
        self.assertTrue(chunks)
        by_name = {event["event"]: event for event in performance.events()}
        self.assertIn("omnivoice_request_start", by_name)
        self.assertEqual(by_name["omnivoice_request_start"]["seed"], 777)
        self.assertIn("omnivoice_wav_arrival", by_name)
        arrival = by_name["omnivoice_wav_arrival"]
        self.assertEqual(arrival["seed"], 777)
        self.assertGreater(arrival["wav_bytes"], 0)
        self.assertGreater(arrival["pcm_bytes"], 0)
        self.assertGreater(arrival["audio_seconds"], 0)
        self.assertGreaterEqual(arrival["duration_ms"], 0)
        self.assertEqual(arrival["force_cpu"], 0)

    def test_reference_registration_and_cache_hit_events(self) -> None:
        ref_path = self.root / "ref.wav"
        ref_path.write_bytes(b"RIFF-fake")
        ref_wav = self.root / "prepared.wav"
        ref_wav.write_bytes(b"RIFF-prepared")
        self.adapter._server_voice_cache = {}
        self.adapter._server_voices = {}
        voice = Voice(
            id="clone:x:de", label="x", language="de", language_name="German",
            ref_audio=str(ref_path), ref_text="Hallo Referenz.",
        )
        calls: list[tuple[str, dict]] = []

        def fake_request(path, payload, timeout, cancel):
            calls.append((path, dict(payload)))
            return b"{}"

        with mock.patch.object(self.adapter, "_prepare_wav", return_value=ref_wav), \
                mock.patch.object(self.adapter, "_server_request", side_effect=fake_request):
            first = self.adapter._server_voice(voice, [], threading.Event())
            second = self.adapter._server_voice(voice, [], threading.Event())
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/v1/audio/voices")
        names = [e["event"] for e in performance.events()]
        self.assertIn("omnivoice_reference_register", names)
        self.assertIn("omnivoice_reference_cache", names)
        register = next(e for e in performance.events() if e["event"] == "omnivoice_reference_register")
        self.assertEqual(register["registered"], 1)
        self.assertEqual(register["ref_bytes"], len(b"RIFF-prepared"))

    def test_restart_reason_records_without_auto_force_cpu(self) -> None:
        self.adapter._server_proc = _DeadServerProc(0xC0000005)
        self.adapter._server_port = 12345
        self.adapter._server_dirty = False
        with mock.patch.object(self.adapter, "_start_server", return_value=True):
            self.adapter._check_dead_server()
            self.adapter._ensure_server(threading.Event())
        events = performance.events()
        restart = next(e for e in events if e["event"] == "omnivoice_server_restart")
        self.assertEqual(restart["reason_code"], 4)  # gpu_crash
        self.assertEqual(restart["force_cpu"], 0)
        self.assertFalse(self.adapter._force_cpu)
        self.assertIn("cuda", self.adapter._failed_backends)
        self.assertFalse(any(e["event"] == "omnivoice_force_cpu" for e in events))

    def test_cli_launch_and_done_events(self) -> None:
        script = (
            "import sys; data = b'\\x01\\x02' * 3000; "
            "header = (b'RIFF' + (36 + len(data)).to_bytes(4, 'little') + b'WAVE' + "
            "b'fmt ' + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + "
            "(1).to_bytes(2, 'little') + (24000).to_bytes(4, 'little') + "
            "(48000).to_bytes(4, 'little') + (2).to_bytes(2, 'little') + "
            "(16).to_bytes(2, 'little') + b'data' + len(data).to_bytes(4, 'little')); "
            "sys.stdout.buffer.write(header + data); sys.stdout.buffer.flush()"
        )
        self.adapter._binary = Path(sys.executable)
        self.adapter._force_cpu = True
        chunks = list(self.adapter._run_once(
            [sys.executable, "-c", script], "Hallo.", threading.Event(), True
        ))
        self.assertTrue(chunks)
        by_name = {e["event"]: e for e in performance.events()}
        self.assertIn("omnivoice_cli_launch", by_name)
        launch = by_name["omnivoice_cli_launch"]
        self.assertEqual(launch["cpu"], 1)
        self.assertEqual(launch["forced_cpu"], 1)
        self.assertEqual(launch["confirmed_cpu"], -1)
        self.assertEqual(launch["backend_known"], 0)
        done = by_name["omnivoice_cli_done"]
        self.assertGreater(done["chunks"], 0)
        self.assertGreater(done["pcm_bytes"], 0)
        self.assertGreaterEqual(done["first_chunk_ms"], 0)
        self.assertEqual(done["returncode"], 0)


def _layout_omni(root: Path, *, with_server: bool = True) -> tuple[dict, Path, Path]:
    """Create the standard layout bin/omnivoice/{runtime,shared,cuda} under root."""
    shared_dir = root / "bin" / "omnivoice" / "shared"
    fast_dir = root / "bin" / "omnivoice" / "runtime"
    plugin_dir = root / "bin" / "omnivoice" / "cuda"
    shared_dir.mkdir(parents=True, exist_ok=True)
    plugin_dir.mkdir(parents=True, exist_ok=True)
    _write_fast_bundle(fast_dir)
    (shared_dir / "base.gguf").write_bytes(b"base")
    (shared_dir / "tokenizer.gguf").write_bytes(b"token")
    plugin = plugin_dir / "ggml-cuda.dll"
    plugin.write_bytes(b"cuda-plugin")
    for package, names in (
        ("cublas", ("cublas64_12.dll", "cublasLt64_12.dll")),
        ("cuda_runtime", ("cudart64_12.dll",)),
    ):
        bin_dir = root / "python_embeded" / "Lib" / "site-packages" / "nvidia" / package / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            (bin_dir / name).write_bytes(b"nvidia-runtime")
    model = dict(_model())
    omni = dict(model["omnivoice"])
    omni["binary"] = "bin/omnivoice/runtime/omnivoice-tts-windows-x86_64.exe"
    omni["server_binary"] = "bin/omnivoice/runtime/tts-server-windows-x86_64.exe"
    omni["base"] = str(shared_dir / "base.gguf")
    omni["tokenizer"] = str(shared_dir / "tokenizer.gguf")
    model["omnivoice"] = omni
    return model, shared_dir, plugin


def _load_cli_only(adapter: OmniVoiceAdapter, root: Path) -> None:
    layout = generation.omnivoice_runtime_layout(adapter.model, root=root)
    adapter._binary = Path(layout["binary"])
    adapter._server_binary = None
    adapter._base = (root / adapter._omni["base"]).resolve()
    adapter._tokenizer = (root / adapter._omni["tokenizer"]).resolve()
    adapter._runtime_cwd = Path(layout["cwd"])
    adapter._root = root
    adapter._loaded = True


def _wav_script(stderr_line: str = "") -> str:
    return (
        "import sys; "
        f"sys.stderr.write({stderr_line!r}); sys.stderr.flush(); "
        "data = b'\\x01\\x02' * 3000; "
        "header = (b'RIFF' + (36 + len(data)).to_bytes(4, 'little') + b'WAVE' + "
        "b'fmt ' + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + "
        "(1).to_bytes(2, 'little') + (24000).to_bytes(4, 'little') + "
        "(48000).to_bytes(4, 'little') + (2).to_bytes(2, 'little') + "
        "(16).to_bytes(2, 'little') + b'data' + len(data).to_bytes(4, 'little')); "
        "sys.stdout.buffer.write(header + data); sys.stdout.buffer.flush()"
    )


class OmniVoiceBackendContractTests(unittest.TestCase):
    """Simulated E/F contract tests; no native runtime, GPU or network is touched."""

    def setUp(self) -> None:
        _install_fast_pins(self)
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-contract-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.keep_dir = self.root / "keep_path"
        self.qwen_dir = self.root / "python_embeded" / "Lib" / "site-packages" / "qwentts_cpp" / "lib"
        self.toolkit_dir = self.root / "toolchain" / "cuda-12.9.1" / "bin"
        for directory in (self.keep_dir, self.qwen_dir, self.toolkit_dir):
            directory.mkdir(parents=True, exist_ok=True)
        (self.qwen_dir / "qwen.dll").write_bytes(b"qwen")
        (self.qwen_dir / "ggml-cuda.dll").write_bytes(b"qwen-ggml")
        original_path = os.environ.get("PATH", "")
        test_path = os.pathsep.join((str(self.qwen_dir), str(self.toolkit_dir), str(self.keep_dir)))
        env_patch = mock.patch.dict(
            os.environ,
            {"PATH": test_path + (os.pathsep + original_path if original_path else "")},
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for key in ("REALTTS_OMNIVOICE_BACKEND", "GGML_BACKEND_PATH", "GGML_BACKEND", "CUDA_PATH"):
            os.environ.pop(key, None)
        self.model, self.omni_dir, self.plugin = _layout_omni(self.root)
        verify_patch = mock.patch.object(
            generation, "verified_omnivoice_cuda", return_value=self.plugin,
        )
        self.verify = verify_patch.start()
        self.addCleanup(verify_patch.stop)
        gpu_patch = mock.patch(
            "engines.omnivoice_adapter._cuda_device_supported", return_value=True,
        )
        self.gpu = gpu_patch.start()
        self.addCleanup(gpu_patch.stop)

    @staticmethod
    def _line_for_env(env: dict[str, str]) -> bytes:
        mode = env.get("GGML_BACKEND")
        if mode == "CUDA0":
            return b"[Load] LM backend: CUDA0 (CPU threads: 4)\n"
        if mode == "CPU":
            return b"[Load] LM backend: CPU (CPU threads: 4)\n"
        return b"[Load] LM backend: Vulkan0 (CPU threads: 4)\n"

    def _server_popen(self, captured: list[dict], line_for=None):
        def fake_popen(argv, **kwargs):
            env = dict(kwargs.get("env") or {})
            index = len(captured)
            captured.append({
                "argv": list(argv), "env": env, "cwd": kwargs.get("cwd"),
                "stdout": kwargs.get("stdout"),
            })
            line = line_for(index, env) if line_for is not None else self._line_for_env(env)
            if line and kwargs.get("stdout") is not None:
                kwargs["stdout"].write(line)
                kwargs["stdout"].flush()
            return _FakeServerProc()
        return fake_popen

    @staticmethod
    def _http_ok(model_id: str = "base.gguf"):
        def fake_http(method: str, path: str, payload, timeout: float) -> bytes:
            if method == "GET" and path == "/v1/models":
                return json.dumps({"data": [{"id": model_id}]}).encode("utf-8")
            if method == "GET" and path == "/v1/audio/voices":
                return b"{}"
            if method == "POST" and path == "/v1/audio/speech":
                return _wav_bytes()
            raise AssertionError(f"Unerwarteter HTTP-Aufruf: {method} {path}")
        return fake_http

    def _voice(self, adapter: OmniVoiceAdapter) -> Voice:
        preset = next(
            (item for item in adapter._presets if item.get("id") == "narrator_female"),
            adapter._presets[0],
        )
        return Voice(
            id=f"preset:{preset['id']}:de", label=str(preset.get("label", preset["id"])),
            language="de", language_name="German",
            speaker=str(preset.get("instruct", "")),
        )

    def test_auto_prefers_cuda_with_verified_plugin_and_device(self) -> None:
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            chunks = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertTrue(chunks)
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "CUDA0")
        self.assertIn("GGML_BACKEND_PATH", env)
        self.assertEqual(captured[0]["cwd"], str(self.omni_dir.resolve()))
        self.verify.assert_called_once_with(self.root)
        self.gpu.assert_called_once()
        entries = env["PATH"].split(os.pathsep)
        expected_front = [
            str(self.omni_dir.resolve()),
            str(self.plugin.parent.resolve()),
            str((self.root / "python_embeded" / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin").resolve()),
            str((self.root / "python_embeded" / "Lib" / "site-packages" / "nvidia" / "cuda_runtime" / "bin").resolve()),
        ]
        self.assertEqual(entries[:4], expected_front)
        path_entries = [entry.lower() for entry in entries]
        self.assertNotIn(str(self.qwen_dir).lower(), path_entries)
        self.assertNotIn(str(self.toolkit_dir).lower(), path_entries)
        self.assertIn(str(self.keep_dir).lower(), path_entries)
        self.assertEqual(adapter.chapter_backend, "cuda")
        self.assertEqual(adapter.backend_status(), {
            "requested": "auto", "selected": "cuda", "confirmed": "cuda",
            "codec": "unknown", "fallback_reason": "none",
        })

    def test_auto_falls_back_from_cuda_to_vulkan_without_cpu(self) -> None:
        self.verify.return_value = None
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch.dict(os.environ, {"REALTTS_OMNIVOICE_BACKEND": "auto"}, clear=False), \
                mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                           side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()), \
                self.assertLogs(level="INFO") as logs:
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", env)
        self.gpu.assert_not_called()
        self.assertIn("cuda", adapter._failed_backends)
        self.assertNotIn("cpu", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "vulkan")
        self.assertEqual(adapter.backend_status(), {
            "requested": "auto", "selected": "vulkan", "confirmed": "vulkan",
            "codec": "unknown", "fallback_reason": "cuda:plugin",
        })
        joined = "\n".join(logs.output)
        self.assertIn("modus=auto ausgewählt=vulkan bestätigt=vulkan", joined)
        self.assertNotIn("angefordert", joined)

    def test_backend_logs_requested_mode_selected_confirmed_once(self) -> None:
        for mode, selected in (("auto", "cuda"), ("cuda", "cuda")):
            with self.subTest(mode=mode), mock.patch.dict(
                os.environ, {"REALTTS_OMNIVOICE_BACKEND": mode}, clear=False,
            ):
                captured: list[dict] = []
                adapter = OmniVoiceAdapter(self.model)
                self.addCleanup(adapter.unload)
                with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                                side_effect=self._server_popen(captured)), \
                        mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
                    with self.assertLogs(level="INFO") as logs:
                        adapter.load(self.root)
                        for _ in range(3):
                            list(adapter.synthesize_stream(
                                "Hallo.", self._voice(adapter), threading.Event(),
                            ))
                output = "\n".join(logs.output)
                confirmed_lines = [
                    line for line in logs.output if "OmniVoice-Backend confirmed:" in line
                ]
                self.assertEqual(len(confirmed_lines), 1, output)
                expected = f"modus={mode} ausgewählt={selected} bestätigt={selected}"
                self.assertIn(expected, confirmed_lines[0])
                ready_lines = [line for line in logs.output if "Resident-Server bereit" in line]
                self.assertEqual(len(ready_lines), 1, output)
                self.assertIn(expected, ready_lines[0])
                self.assertNotIn("angefordert", output)
                adapter.unload()
                self.assertIsNone(adapter._last_backend_log)

    def test_explicit_cuda_env_verification_and_confirmation(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        os.environ["GGML_BACKEND_PATH"] = "C:\\inherited\\bogus.dll"
        os.environ["GGML_BACKEND"] = "CPU"
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            chunks = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertTrue(chunks)
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "CUDA0")
        if str(self.plugin.resolve()).isascii():
            self.assertEqual(env["GGML_BACKEND_PATH"], str(self.plugin.resolve()))
        else:
            self.assertEqual(
                (self.omni_dir.resolve() / env["GGML_BACKEND_PATH"]).resolve(),
                self.plugin.resolve(),
            )
        entries = env["PATH"].split(os.pathsep)
        expected_front = [
            str(self.omni_dir.resolve()),
            str(self.plugin.parent.resolve()),
            str((self.root / "python_embeded" / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin").resolve()),
            str((self.root / "python_embeded" / "Lib" / "site-packages" / "nvidia" / "cuda_runtime" / "bin").resolve()),
        ]
        self.assertEqual(entries[:4], expected_front)
        lowered = [entry.lower() for entry in entries]
        self.assertNotIn(str(self.qwen_dir).lower(), lowered)
        self.assertNotIn(str(self.toolkit_dir).lower(), lowered)
        self.assertEqual(captured[0]["cwd"], str(self.omni_dir.resolve()))
        self.verify.assert_called_once_with(self.root)
        self.assertEqual(self.gpu.call_count, 1)
        # Parent environment stays untouched.
        self.assertEqual(os.environ["GGML_BACKEND_PATH"], "C:\\inherited\\bogus.dll")
        self.assertEqual(os.environ["GGML_BACKEND"], "CPU")
        self.assertEqual(adapter.chapter_backend, "cuda")
        self.assertEqual(adapter.backend_status(), {
            "requested": "cuda", "selected": "cuda", "confirmed": "cuda",
            "codec": "unknown", "fallback_reason": "none",
        })

    def test_unicode_install_root_uses_ascii_relative_plugin_path(self) -> None:
        unicode_root = self.root / "Portable ÄÖÜ mit Leerzeichen"
        model, omni_dir, plugin = _layout_omni(unicode_root)
        self.verify.return_value = plugin
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(unicode_root)
        env = captured[0]["env"]
        relative = env["GGML_BACKEND_PATH"]
        expected = os.path.relpath(str(plugin.resolve()), str(omni_dir.resolve()))
        self.assertEqual(relative, expected)
        self.assertTrue(relative.isascii())
        self.assertEqual((omni_dir.resolve() / relative).resolve(), plugin.resolve())
        self.assertEqual(captured[0]["cwd"], str(omni_dir.resolve()))

    def test_missing_or_rejected_plugin_skips_cuda_without_loading_it(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        self.verify.return_value = None
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", env)
        self.assertNotIn(str(self.plugin.parent.resolve()).lower(),
                         [entry.lower() for entry in env["PATH"].split(os.pathsep)])
        self.gpu.assert_not_called()
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "vulkan")
        self.assertEqual(adapter.backend_status(), {
            "requested": "cuda", "selected": "vulkan", "confirmed": "vulkan",
            "codec": "unknown", "fallback_reason": "cuda:plugin",
        })

    def test_unsupported_gpu_skips_cuda(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        self.gpu.return_value = False
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", env)
        self.verify.assert_called_once()
        self.gpu.assert_called_once()
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "vulkan")
        self.assertEqual(adapter.backend_status()["requested"], "cuda")
        self.assertEqual(adapter.backend_status()["fallback_reason"], "cuda:gpu")

    def test_explicit_vulkan_and_cpu_keep_clean_environment(self) -> None:
        for mode, expected in (("vulkan", "Vulkan0"), ("cpu", "CPU")):
            with self.subTest(mode=mode):
                os.environ["REALTTS_OMNIVOICE_BACKEND"] = mode
                os.environ["GGML_BACKEND_PATH"] = "C:\\inherited\\bogus.dll"
                self.verify.reset_mock()
                self.gpu.reset_mock()
                captured: list[dict] = []
                adapter = OmniVoiceAdapter(self.model)
                with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                                side_effect=self._server_popen(captured)), \
                        mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
                    adapter.load(self.root)
                    list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
                try:
                    env = captured[0]["env"]
                    self.assertEqual(env["GGML_BACKEND"], expected)
                    self.assertNotIn("GGML_BACKEND_PATH", env)
                    entries = [entry.lower() for entry in env["PATH"].split(os.pathsep)]
                    self.assertNotIn(str(self.plugin.parent.resolve()).lower(), entries)
                    self.assertNotIn(str(self.toolkit_dir).lower(), entries)
                    self.assertNotIn(str(self.qwen_dir).lower(), entries)
                    self.verify.assert_not_called()
                    self.gpu.assert_not_called()
                    self.assertEqual(adapter.backend_status()["confirmed"],
                                     "vulkan" if mode == "vulkan" else "cpu")
                finally:
                    adapter.unload()

    def test_device_switch_marks_cuda_failed_and_uses_vulkan(self) -> None:
        model, omni_dir, plugin = _layout_omni(self.root / "noserver", with_server=False)
        self.verify.return_value = plugin
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        _load_cli_only(adapter, self.root / "noserver")
        calls: list[str] = []

        def fake_run(argv, text, cancel, cpu):
            backend = adapter._attempt_backend
            calls.append(backend)
            adapter._attempt_backend_info["backend"] = backend
            yield AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)

        self.gpu.side_effect = [True, False]
        with mock.patch.object(adapter, "_run_once", side_effect=fake_run):
            first = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
            self.assertEqual(first and adapter.chapter_backend, "cuda")
            second = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertTrue(second)
        self.assertEqual(calls, ["cuda", "vulkan"])
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "vulkan")
        self.assertEqual(adapter.backend_status()["requested"], "cuda")

    def test_both_gpu_paths_failed_raise_without_cpu_fallback(self) -> None:
        model, omni_dir, plugin = _layout_omni(self.root / "bothfail", with_server=False)
        self.verify.return_value = plugin
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "auto"
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        _load_cli_only(adapter, self.root / "bothfail")
        calls: list[str] = []
        envs: list[dict[str, str]] = []

        def fake_run(argv, text, cancel, cpu):
            backend = adapter._attempt_backend
            calls.append(backend)
            envs.append(dict(adapter._attempt_env or {}))
            if backend in {"cuda", "vulkan"}:
                raise _GpuCrash("boom")
            raise AssertionError("CPU darf für GPU-Modelle nicht automatisch laufen")

        with mock.patch.object(adapter, "_run_once", side_effect=fake_run):
            with self.assertRaises(EngineError) as first_ctx:
                list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
            with self.assertRaises(EngineError):
                list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(calls, ["cuda", "vulkan"])
        self.assertEqual(envs[0]["GGML_BACKEND"], "CUDA0")
        self.assertIn("GGML_BACKEND_PATH", envs[0])
        self.assertEqual(envs[1]["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", envs[1])
        self.assertEqual(adapter._failed_backends, {"cuda", "vulkan"})
        self.assertFalse(adapter._force_cpu)
        self.assertEqual(adapter.chapter_backend, "unknown")
        self.assertIn("Vulkan", str(first_ctx.exception))
        self.assertIn("boom", str(first_ctx.exception))
        self.assertEqual(adapter.backend_status(), {
            "requested": "auto", "selected": "vulkan", "confirmed": "unknown",
            "codec": "unknown", "fallback_reason": "vulkan:gpu_crash",
        })

    def test_server_unconfirmed_cuda_log_triggers_fallback(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        captured: list[dict] = []

        def line_for(index: int, env: dict[str, str]) -> bytes:
            if index == 0:
                return b"[Load] LM backend: Vulkan0 (CPU threads: 4)\n"
            return self._line_for_env(env)

        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured, line_for=line_for)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["env"]["GGML_BACKEND"], "CUDA0")
        self.assertEqual(captured[1]["env"]["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", captured[1]["env"])
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter._server_backend, "vulkan")
        self.assertEqual(adapter.chapter_backend, "vulkan")

    def test_server_log_confirmation_ignores_stale_previous_process_lines(self) -> None:
        log_dir = self.root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "omnivoice-server.log").write_bytes(b"[Load] LM backend: CUDA0 (CPU threads: 4)\n")
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "vulkan"
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
            self.assertEqual(adapter.chapter_backend, "vulkan")

            # A restarted process without a log line must not inherit the old confirmation.
            adapter._stop_server()
            adapter._server_active = True
            with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                            side_effect=self._server_popen([], line_for=lambda index, env: b"")), \
                    mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
                self.assertTrue(adapter._start_server(self.root, warmup=False))
                list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
            self.assertEqual(adapter.chapter_backend, "unknown")

            # A CPU confirmation is not accepted for a GPU-only Vulkan selection.
            adapter._stop_server()
            adapter._server_active = True

            def cpu_line(index: int, env: dict[str, str]) -> bytes:
                return b"[Load] LM backend: CPU (CPU threads: 4)\n"

            with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                            side_effect=self._server_popen([], line_for=cpu_line)), \
                    mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
                self.assertFalse(adapter._start_server(self.root, warmup=False))
            self.assertIsNone(adapter._server_proc)
            self.assertEqual(adapter.chapter_backend, "unknown")

    def test_cli_stderr_confirmation_parsed_and_unknown_without_line(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        adapter._root = self.root
        adapter._binary = Path(sys.executable)
        adapter._attempt_backend = "cuda"
        info = {"backend": "unknown"}
        adapter._attempt_backend_info = info
        chunks = list(adapter._run_once(
            [sys.executable, "-c", _wav_script("[Load] LM backend: CUDA0 (CPU threads: 4)\n")],
            "Hallo.", threading.Event(), False,
        ))
        self.assertTrue(chunks)
        self.assertEqual(info["backend"], "cuda")

        adapter._attempt_backend_info = {"backend": "unknown"}
        info2 = adapter._attempt_backend_info
        chunks = list(adapter._run_once(
            [sys.executable, "-c", _wav_script()], "Hallo.", threading.Event(), False,
        ))
        self.assertTrue(chunks)
        self.assertEqual(info2["backend"], "unknown")

    def test_cancel_does_not_mark_backend_or_retry(self) -> None:
        model, omni_dir, plugin = _layout_omni(self.root / "cancel", with_server=False)
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        _load_cli_only(adapter, self.root / "cancel")
        calls: list[str] = []

        def fake_run(argv, text, cancel, cpu):
            calls.append(adapter._attempt_backend)
            adapter._attempt_backend_info["backend"] = adapter._attempt_backend
            yield AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)
            yield AudioChunk(pcm=b"\x03\x04" * 10, sample_rate=24000)

        cancel = threading.Event()
        with mock.patch.object(adapter, "_run_once", side_effect=fake_run):
            stream = adapter.synthesize_stream("Hallo.", self._voice(adapter), cancel)
            first = next(stream)
            self.assertTrue(first.pcm)
            cancel.set()
            rest = list(stream)
            self.assertEqual(rest, [])
            self.assertEqual(calls, ["cuda"])
            self.assertEqual(adapter._failed_backends, set())
            again = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertTrue(again)
        self.assertEqual(calls, ["cuda", "cuda"])
        self.assertEqual(adapter.chapter_backend, "cuda")

    def test_text_or_model_error_is_not_repeated_on_another_backend(self) -> None:
        model, omni_dir, plugin = _layout_omni(self.root / "texterr", with_server=False)
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        _load_cli_only(adapter, self.root / "texterr")
        calls: list[str] = []

        def fake_run(argv, text, cancel, cpu):
            calls.append(adapter._attempt_backend)
            if len(calls) == 1:
                raise _RunError(
                    "OmniVoice-Stimmvorgabe ungültig. Bitte eine der vorgefertigten Stimmen wählen."
                )
            adapter._attempt_backend_info["backend"] = adapter._attempt_backend
            yield AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)

        with mock.patch.object(adapter, "_run_once", side_effect=fake_run):
            with self.assertRaises(EngineError):
                list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
            self.assertEqual(calls, ["cuda"])
            self.assertEqual(adapter._failed_backends, set())
            chunks = list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertTrue(chunks)
        self.assertEqual(calls, ["cuda", "cuda"])

    def test_audio_already_yielded_is_never_duplicated_on_crash(self) -> None:
        model, omni_dir, plugin = _layout_omni(self.root / "dup", with_server=False)
        adapter = OmniVoiceAdapter(model)
        self.addCleanup(adapter.unload)
        _load_cli_only(adapter, self.root / "dup")
        calls: list[str] = []
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"

        def fake_run(argv, text, cancel, cpu):
            calls.append(adapter._attempt_backend)
            adapter._attempt_backend_info["backend"] = adapter._attempt_backend
            yield AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)
            raise _GpuCrash("crash after audio")

        received: list[AudioChunk] = []
        with mock.patch.object(adapter, "_run_once", side_effect=fake_run):
            with self.assertRaises(EngineError):
                for chunk in adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()):
                    received.append(chunk)
        self.assertEqual(len(received), 1)
        self.assertEqual(calls, ["cuda"])
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "cuda")

    def test_server_audio_already_yielded_is_not_repeated_by_fallback(self) -> None:
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
        chunk = AudioChunk(pcm=b"\x01\x02" * 10, sample_rate=24000)
        calls: list[int] = []

        def failing_server_synth(*args, **kwargs):
            calls.append(1)
            yield chunk
            raise _ServerUnavailable("mid-stream")

        received: list[AudioChunk] = []
        with mock.patch.object(adapter, "_synthesize_via_server", side_effect=failing_server_synth), \
                mock.patch.object(adapter, "_run_once", side_effect=AssertionError("kein Retry")):
            with self.assertRaises(EngineError):
                for item in adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()):
                    received.append(item)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(received), 1)
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.chapter_backend, "cuda")

    def test_directory_check_rejects_before_server_and_cli_start(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch.object(generation, "check_omnivoice_directory",
                               side_effect=ValueError("fremdes Plugin")) as check, \
                mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen:
            with self.assertRaises(EngineError):
                adapter.load(self.root)
        check.assert_called_once_with(self.omni_dir.resolve())
        popen.assert_not_called()

        adapter2 = OmniVoiceAdapter(dict(self.model, omnivoice=dict(
            self.model["omnivoice"],
            binary=str(self.omni_dir / "omnivoice-tts-windows-x86_64.exe"),
            base=str(self.omni_dir / "base.gguf"),
            tokenizer=str(self.omni_dir / "tokenizer.gguf"),
        )))
        adapter2._root = self.root
        adapter2._binary = self.omni_dir / "omnivoice-tts-windows-x86_64.exe"
        adapter2._attempt_backend = "cpu"
        adapter2._attempt_env = adapter2._build_child_env("cpu", self.root)
        with mock.patch.object(generation, "check_omnivoice_directory",
                               side_effect=ValueError("fremdes Plugin")) as check2, \
                mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen2:
            with self.assertRaises(EngineError):
                list(adapter2._run_once(["fake"], "Hallo.", threading.Event(), True))
        check2.assert_called_once_with(self.omni_dir.resolve())
        popen2.assert_not_called()

    def test_directory_check_runs_before_every_new_child_process(self) -> None:
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        adapter._binary = self.omni_dir / "omnivoice-tts-windows-x86_64.exe"
        adapter._base = self.omni_dir / "base.gguf"
        adapter._tokenizer = self.omni_dir / "tokenizer.gguf"
        adapter._server_binary = self.omni_dir / "tts-server-windows-x86_64.exe"
        adapter._root = self.root
        adapter._loaded = True
        with mock.patch.object(generation, "check_omnivoice_directory",
                               wraps=generation.check_omnivoice_directory) as check, \
                mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                           side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            self.assertTrue(adapter._start_server(self.root))
            self.assertTrue(adapter._start_server(self.root))
        self.assertEqual(check.call_count, 2)
        self.assertEqual(len(captured), 2)

    def test_missing_nvidia_dll_skips_cuda(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        cudart = (
            self.root / "python_embeded" / "Lib" / "site-packages"
            / "nvidia" / "cuda_runtime" / "bin" / "cudart64_12.dll"
        )
        cudart.unlink()
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
            list(adapter.synthesize_stream("Hallo.", self._voice(adapter), threading.Event()))
        self.assertEqual(len(captured), 1)
        env = captured[0]["env"]
        self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", env)
        self.assertIn("cuda", adapter._failed_backends)
        self.gpu.assert_not_called()
        self.assertEqual(adapter.backend_status(), {
            "requested": "cuda", "selected": "vulkan", "confirmed": "vulkan",
            "codec": "unknown", "fallback_reason": "cuda:nvidia",
        })

    def test_nvidia_dll_in_exe_dir_blocks_cuda(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        (self.omni_dir / "cublas64_12.dll").write_bytes(b"foreign-cublas")
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                        side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["env"]["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", captured[0]["env"])
        self.assertIn("cuda", adapter._failed_backends)
        self.gpu.assert_not_called()
        self.assertEqual(adapter.backend_status()["fallback_reason"], "cuda:nvidia")

    def test_multiple_gpus_or_visible_devices_block_cuda_probe(self) -> None:
        def probe(stdout: str) -> bool:
            completed = subprocess.CompletedProcess(args=["nvidia-smi"], returncode=0,
                                                    stdout=stdout, stderr="")
            with mock.patch("engines.omnivoice_adapter.subprocess.run", return_value=completed):
                return _cuda_device_supported()

        os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        self.assertTrue(probe("7.5\n"))
        self.assertFalse(probe("7.5\n7.5\n"))
        os.environ["CUDA_VISIBLE_DEVICES"] = "0"
        self.assertFalse(probe("7.5\n"))
        os.environ["CUDA_VISIBLE_DEVICES"] = "GPU-00000000-0000-0000-0000-000000000000"
        self.assertFalse(probe("7.5\n"))
        os.environ.pop("CUDA_VISIBLE_DEVICES", None)

    def test_final_server_start_failure_cleans_up_and_raises(self) -> None:
        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch(
                    "engines.omnivoice_adapter.subprocess.Popen",
                    side_effect=OSError("start kaputt"),
                ) as popen, \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            with self.assertRaises(EngineError) as ctx:
                adapter.load(self.root)
        self.assertEqual(popen.call_count, 2)
        self.assertIn("konnte mit keinem Backend gestartet werden", str(ctx.exception))
        self.assertFalse(adapter._loaded)
        self.assertIsNone(adapter._root)
        self.assertIsNone(adapter._binary)
        self.assertIsNone(adapter._server_binary)
        self.assertIsNone(adapter._base)
        self.assertIsNone(adapter._tokenizer)
        self.assertFalse(adapter._server_active)
        self.assertIsNone(adapter._server_proc)
        self.assertIsNone(adapter._server_log)
        self.assertEqual(adapter._failed_backends, {"cuda", "vulkan"})
        self.assertEqual(adapter.backend_status(), {
            "requested": "auto", "selected": "vulkan", "confirmed": "unknown",
            "codec": "unknown", "fallback_reason": "vulkan:start",
        })
        self.assertNotIn("CLI", adapter.backend_status()["fallback_reason"])

    def test_warmup_failure_is_not_ready(self) -> None:
        for warmup_result in ("raise", "no-riff"):
            with self.subTest(warmup_result=warmup_result):
                captured: list[dict] = []
                adapter = OmniVoiceAdapter(self.model)
                self.addCleanup(adapter.unload)
                adapter._binary = self.omni_dir / "omnivoice-tts-windows-x86_64.exe"
                adapter._base = self.omni_dir / "base.gguf"
                adapter._tokenizer = self.omni_dir / "tokenizer.gguf"
                adapter._server_binary = self.omni_dir / "tts-server-windows-x86_64.exe"
                adapter._root = self.root
                adapter._loaded = True

                def fake_http(method: str, path: str, payload, timeout: float) -> bytes:
                    if method == "GET" and path == "/v1/models":
                        return json.dumps({"data": [{"id": "base.gguf"}]}).encode("utf-8")
                    if method == "GET" and path == "/v1/audio/voices":
                        return b"{}"
                    if method == "POST" and path == "/v1/audio/speech":
                        if warmup_result == "raise":
                            raise _ServerUnavailable("Warm-up kaputt")
                        return b"NOT-A-WAV"
                    raise AssertionError(f"Unerwarteter HTTP-Aufruf: {method} {path}")

                with mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                                side_effect=self._server_popen(captured)), \
                        mock.patch.object(adapter, "_http", side_effect=fake_http):
                    self.assertFalse(adapter._start_server(self.root))
                self.assertEqual(len(captured), 1)
                self.assertTrue(captured[0]["stdout"].closed)
                self.assertIsNone(adapter._server_proc)
                self.assertIsNone(adapter._server_log)
                self.assertIsNone(adapter._server_backend)
                self.assertEqual(adapter.chapter_backend, "unknown")
                self.assertEqual(adapter.codec_backend, "unknown")

    def test_symlinked_or_redirected_nvidia_dir_blocks_cuda(self) -> None:
        os.environ["REALTTS_OMNIVOICE_BACKEND"] = "cuda"
        cublas_bin = (
            self.root / "python_embeded" / "Lib" / "site-packages"
            / "nvidia" / "cublas" / "bin"
        )
        real_target = self.root / "redirected_cublas"
        cublas_bin.rename(real_target)

        def is_dir_link(path: Path) -> bool:
            try:
                if path.is_symlink():
                    return True
                is_junction = getattr(os.path, "isjunction", None)
                return bool(is_junction(path)) if is_junction is not None else False
            except OSError:
                return False

        def remove_link(path: Path) -> None:
            try:
                if is_dir_link(path):
                    os.rmdir(path)
            except OSError:
                try:
                    path.unlink()
                except OSError:
                    pass

        mechanism = ""
        link_created = False
        try:
            os.symlink(real_target, cublas_bin, target_is_directory=True)
            link_created = is_dir_link(cublas_bin)
            mechanism = "symlink"
        except (OSError, NotImplementedError):
            pass
        if not link_created:
            if is_dir_link(cublas_bin):
                remove_link(cublas_bin)
            try:
                completed = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(cublas_bin), str(real_target)],
                    capture_output=True, text=True, timeout=10,
                    creationflags=0x08000000 if os.name == "nt" else 0,
                )
                link_created = completed.returncode == 0 and is_dir_link(cublas_bin)
                if link_created:
                    mechanism = "junction"
            except (OSError, subprocess.SubprocessError):
                link_created = False
        if link_created:
            self.addCleanup(remove_link, cublas_bin)
        else:
            # Both real link forms are unavailable: restore the regular directory and
            # simulate only the cublas_bin link check via a targeted Path.is_symlink mock.
            if is_dir_link(cublas_bin):
                remove_link(cublas_bin)
            real_target.rename(cublas_bin)
            mechanism = "simulated-is_symlink"

        captured: list[dict] = []
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        if mechanism == "simulated-is_symlink":
            # Fallback-Simulation: beide echten Linkformen waren nicht verfuegbar.
            original_is_symlink = Path.is_symlink
            target_name = os.path.normcase(os.path.abspath(str(cublas_bin)))

            def fake_is_symlink(path_self: Path) -> bool:
                current = os.path.normcase(os.path.abspath(str(path_self)))
                if current == target_name:
                    return True
                return original_is_symlink(path_self)

            symlink_override = mock.patch.object(Path, "is_symlink", fake_is_symlink)
        else:
            symlink_override = contextlib.nullcontext()
        with symlink_override, \
                mock.patch("engines.omnivoice_adapter.subprocess.Popen",
                           side_effect=self._server_popen(captured)), \
                mock.patch.object(adapter, "_http", side_effect=self._http_ok()):
            adapter.load(self.root)
        self.assertIn(mechanism, {"symlink", "junction", "simulated-is_symlink"})
        self.assertEqual(captured[0]["env"]["GGML_BACKEND"], "Vulkan0")
        self.assertNotIn("GGML_BACKEND_PATH", captured[0]["env"])
        self.assertIn("cuda", adapter._failed_backends)
        self.assertEqual(adapter.backend_status()["fallback_reason"], "cuda:nvidia")


class OmniVoiceRealDirectoryCheckTests(unittest.TestCase):
    """Use the real F directory check with a temporary foreign plugin before every Popen."""

    def setUp(self) -> None:
        _install_fast_pins(self)
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-dircheck-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "layout"
        self.model, self.omni_dir, self.plugin = _layout_omni(self.root)
        (self.omni_dir / "ggml-cuda.dll").write_bytes(b"foreign-plugin")

    def test_load_rejects_foreign_plugin_before_popen(self) -> None:
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen:
            with self.assertRaises(EngineError) as ctx:
                adapter.load(self.root)
        popen.assert_not_called()
        self.assertIn("Plugin", str(ctx.exception))
        self.assertFalse(adapter._loaded)
        self.assertIsNone(adapter._root)

    def test_cli_rejects_foreign_plugin_before_popen(self) -> None:
        adapter = OmniVoiceAdapter(self.model)
        self.addCleanup(adapter.unload)
        adapter._root = self.root
        adapter._binary = self.omni_dir / "omnivoice-tts-windows-x86_64.exe"
        adapter._base = self.omni_dir / "base.gguf"
        adapter._tokenizer = self.omni_dir / "tokenizer.gguf"
        adapter._attempt_backend = "cpu"
        adapter._attempt_env = adapter._build_child_env("cpu", self.root)
        with mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen:
            with self.assertRaises(EngineError):
                list(adapter._run_once(["fake"], "Hallo.", threading.Event(), True))
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
