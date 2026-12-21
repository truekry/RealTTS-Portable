"""Self-tests for the Qwen adapter cancel/stop handling. Run: python tests/test_qwen_adapter.py"""

from __future__ import annotations

import queue
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from engines.base import AudioChunk, EngineError, LoadCancelled, Voice  # noqa: E402
from engines.qwen_adapter import QwenAdapter  # noqa: E402

_MODEL = {
    "id": "qwen-test",
    "name": "Qwen Test",
    "engine": "qwen",
    "qwen": {
        "mode": "custom_voice",
        "model_id": "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice",
        "quant": "Q8_0",
        "languages": [{"code": "de", "name": "german"}],
        "speakers": [{"id": "anna", "label": "Anna"}],
    },
    "files": [],
}

_MODEL_WITH_FILES = {
    **_MODEL,
    "files": [
        {"role": "talker", "path": "talker.gguf"},
        {"role": "codec", "path": "codec.gguf"},
    ],
}


def _voice() -> Voice:
    return Voice(id="anna:de", label="Anna", language="de", language_name="german", speaker="anna")


class _FakeGpu:
    available = True
    error = ""

    def summary(self) -> str:
        return "fake-gpu"


class QwenLoadCancelTests(unittest.TestCase):
    def test_preset_cancel_raises_before_gpu_or_native_load(self) -> None:
        adapter = QwenAdapter(_MODEL)
        cancel = threading.Event()
        cancel.set()
        with mock.patch("core.hardware.detect_gpu", side_effect=AssertionError("GPU-Prüfung darf nicht laufen")):
            with self.assertRaises(LoadCancelled) as ctx:
                adapter.load(ROOT, cancel=cancel)
        self.assertIn("abgebrochen", str(ctx.exception).lower())
        self.assertIsNone(adapter._engine)

    def test_cancel_after_native_construction_shuts_down_engine(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-test-") as temp:
            root = Path(temp)
            (root / "talker.gguf").write_bytes(b"x")
            (root / "codec.gguf").write_bytes(b"x")
            adapter = QwenAdapter(_MODEL_WITH_FILES)
            cancel = threading.Event()
            shutdown_called = threading.Event()
            constructed: list[dict] = []

            class FakeQwenEngine:
                def __init__(self, **kwargs):
                    constructed.append(kwargs)
                    self.speaker_names = ["Anna"]
                    self.last_error = None
                    self.instruction_control = False
                    cancel.set()  # Stopp trifft während des nativen Ladens ein

                def shutdown(self):
                    shutdown_called.set()

            class FakeQwenVoice:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs

            fake_module = types.ModuleType("RealtimeTTS")
            fake_module.QwenEngine = FakeQwenEngine
            fake_module.QwenVoice = FakeQwenVoice
            with mock.patch("core.hardware.detect_gpu", return_value=_FakeGpu()), \
                    mock.patch.dict(sys.modules, {"RealtimeTTS": fake_module}):
                with self.assertRaises(LoadCancelled):
                    adapter.load(root, cancel=cancel)
            self.assertEqual(len(constructed), 1)
            self.assertTrue(shutdown_called.is_set(), "gestopptes Laden muss die native Engine freigeben")
            self.assertIsNone(adapter._engine)


class _SlowFakeQwenEngine:
    """First synthesis ignores stop() and later emits a stale chunk."""

    def __init__(self) -> None:
        self.queue: "queue.Queue" = queue.Queue()
        self.last_error = None
        self.synth_calls = 0
        self.texts: list[str] = []
        self.stop_calls = 0
        self.first_started = threading.Event()
        self.release = threading.Event()

    def synthesize(self, text: str) -> bool:
        self.synth_calls += 1
        self.texts.append(text)
        if self.synth_calls == 1:
            self.first_started.set()
            self.release.wait(10.0)
            self.queue.put(b"\x01\x02" * 2400)  # stale late audio from the cancelled call
            return True
        self.queue.put(b"\x0a\x0b" * 2400)
        return True

    def stop(self) -> None:
        self.stop_calls += 1

    def shutdown(self) -> None:
        self.stop()


class QwenSynthesisGateTests(unittest.TestCase):
    def test_cancelled_producer_blocks_next_synthesis_until_it_exits(self) -> None:
        engine = _SlowFakeQwenEngine()
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        voice = _voice()
        cancel = threading.Event()
        first: list[AudioChunk] = []
        outcome: list[object] = []

        def run_first() -> None:
            try:
                for chunk in adapter.synthesize_stream("Erster Satz.", voice, cancel):
                    first.append(chunk)
                outcome.append("done")
            except BaseException as exc:  # noqa: BLE001 - forwarded to the test
                outcome.append(exc)

        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None), \
                mock.patch("engines.qwen_adapter._PRODUCER_JOIN_TIMEOUT", 0.05):
            worker = threading.Thread(target=run_first, daemon=True)
            worker.start()
            self.assertTrue(engine.first_started.wait(2.0), "Synthese wurde nicht gestartet")
            cancel.set()
            worker.join(2.0)
            self.assertFalse(worker.is_alive(), "Cancel muss trotz hängendem Producer zurückkehren")
            self.assertEqual(outcome, ["done"])
            self.assertEqual(first, [])
            self.assertGreaterEqual(engine.stop_calls, 1)
            stale_thread = adapter._producer
            self.assertIsNotNone(stale_thread)
            self.assertTrue(stale_thread.is_alive())

            # While the old producer is alive, no new synthesis may start.
            with self.assertRaises(EngineError) as ctx:
                list(adapter.synthesize_stream("Zweiter Satz.", voice, threading.Event()))
            self.assertIn("vorherige Qwen-Synthese", str(ctx.exception))
            self.assertEqual(engine.synth_calls, 1)
            self.assertEqual(engine.texts, ["Erster Satz."])

            # Release the old producer: it emits stale audio and cleans up its reference.
            engine.release.set()
            stale_thread.join(2.0)
            self.assertFalse(stale_thread.is_alive())
            self.assertIsNone(adapter._producer)

            # The next utterance works and discards the stale chunks from the old call.
            chunks = list(adapter.synthesize_stream("Zweiter Satz.", voice, threading.Event()))
            self.assertEqual(engine.synth_calls, 2)
            self.assertEqual(engine.texts, ["Erster Satz.", "Zweiter Satz."])
            self.assertEqual(len(chunks), 1)
            self.assertEqual(chunks[0].pcm, b"\x0a\x0b" * 2400)
            self.assertEqual(chunks[0].sample_rate, 24000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
