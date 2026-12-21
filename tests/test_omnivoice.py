"""Self-tests for the OmniVoice adapter. Run: python tests/test_omnivoice.py"""

from __future__ import annotations

import http.server
import json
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

from core import clones, designs  # noqa: E402
from engines.base import Voice  # noqa: E402
from engines.omnivoice_adapter import (  # noqa: E402
    OmniVoiceAdapter,
    _GpuCrash,
    _RunError,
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
        self.assertTrue((ROOT / omni["binary"]).is_file(), f"runtime missing: {omni['binary']}")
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

    def __init__(self, server: _FakeResidentServer | None = None) -> None:
        self.server = server
        self.terminated = threading.Event()
        self._dead = False

    def poll(self):
        return 0 if self._dead else None

    def terminate(self) -> None:
        self._dead = True
        self.terminated.set()
        if self.server is not None:
            self.server.abort.set()

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout=None):
        return 0 if self._dead else None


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
            start.assert_called_once_with(root)
        self.assertFalse(self.adapter._server_dirty)
        self.assertTrue(self.adapter._server_active)

        self.adapter._server_active = True
        self.adapter._server_dirty = True
        self.adapter._server_binary = None
        self.adapter._ensure_server()
        self.assertFalse(self.adapter._server_dirty)
        self.assertFalse(self.adapter._server_active)

    def test_synthesize_stream_restarts_dirty_server_before_use(self) -> None:
        adapter = self.adapter
        adapter._loaded = True
        adapter._binary = Path(sys.executable)
        adapter._base = Path(sys.executable)
        adapter._tokenizer = Path(sys.executable)
        adapter._root = self.store.root
        adapter._server_active = True
        adapter._server_dirty = True
        voice = next(v for v in adapter.list_voices() if v.id == "preset:narrator_female:de")
        calls: list[Path] = []

        def fake_start(root: Path) -> bool:
            calls.append(root)
            return False  # restart failed -> CLI fallback

        with mock.patch.object(adapter, "_start_server", side_effect=fake_start), \
                mock.patch.object(adapter, "_run_once", return_value=iter(())):
            list(adapter.synthesize_stream("Hallo.", voice, threading.Event()))
        self.assertEqual(calls, [self.store.root])
        self.assertFalse(adapter._server_active)


if __name__ == "__main__":
    unittest.main(verbosity=2)
