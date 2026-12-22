"""Self-tests for the Qwen adapter cancel/stop handling. Run: python tests/test_qwen_adapter.py"""

from __future__ import annotations

import os
import queue
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import generation, performance  # noqa: E402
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


class _SeedFakeQwenEngine:
    """Queue-backed engine that records the seed active during synthesize()."""

    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self.queue: "queue.Queue" = queue.Queue()
        self.last_error = None
        self.seed = -1
        self.synth_calls = 0
        self.seen_seeds: list[int] = []
        self.stop_calls = 0
        self._chunks = list(chunks or [b"\x01\x02" * 100])

    def synthesize(self, text: str) -> bool:
        self.synth_calls += 1
        self.seen_seeds.append(self.seed)
        for chunk in self._chunks:
            self.queue.put(chunk)
        return True

    def stop(self) -> None:
        self.stop_calls += 1

    def shutdown(self) -> None:
        self.stop()


class QwenGenerationTests(unittest.TestCase):
    def _adapter(self, engine) -> QwenAdapter:
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        return adapter

    def test_default_call_keeps_engine_seed(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            chunks = list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event()))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(engine.seen_seeds, [-1])
        self.assertEqual(engine.seed, -1)

    def test_empty_generation_keeps_default_seed(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event(), generation={}))
        self.assertEqual(engine.seen_seeds, [-1])
        self.assertEqual(engine.seed, -1)

    def test_seed_override_is_applied_and_restored(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            list(adapter.synthesize_stream(
                "Hallo.", _voice(), threading.Event(), generation={"seed": 12345}
            ))
        self.assertEqual(engine.seen_seeds, [12345])
        self.assertEqual(engine.seed, -1, "override must not leak into the next job")
        self.assertEqual(engine.synth_calls, 1)

    def test_thread_start_failure_does_not_leak_seed_or_producer(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None), \
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start failed")), \
                mock.patch(
                    "engines.qwen_adapter.generation_options.validate_generation",
                    return_value={"seed": 42},
                ):
            with self.assertRaises(RuntimeError):
                list(adapter.synthesize_stream(
                    "Hallo.", _voice(), threading.Event(), generation={"seed": 42}
                ))
        self.assertEqual(engine.seed, -1, "seed override must not leak if the producer never started")
        self.assertIsNone(adapter._producer, "failed start must clear the producer reference")
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event()))
        self.assertEqual(engine.seen_seeds, [-1])
        self.assertEqual(engine.seed, -1)

    def test_invalid_generation_rejected_before_synthesis(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            with self.assertRaises(EngineError):
                list(adapter.synthesize_stream(
                    "Hallo.", _voice(), threading.Event(), generation={"seed": -1}
                ))
            with self.assertRaises(EngineError):
                list(adapter.synthesize_stream(
                    "Hallo.", _voice(), threading.Event(), generation={"steps": 32}
                ))
        self.assertEqual(engine.synth_calls, 0)


class QwenPerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        performance.reset()
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-qwen-perf-")
        self.addCleanup(self.tmp.cleanup)
        self.log_path = Path(self.tmp.name) / "performance.jsonl"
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

    def test_unpaced_sink_records_producer_and_consumer_timings(self) -> None:
        engine = _SeedFakeQwenEngine([b"\x01\x02" * 100, b"\x03\x04" * 100])
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        performance.set_utterance_id("qwen-utt-1")
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            chunks = list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event()))
        self.assertEqual(len(chunks), 2)
        events = performance.events()
        names = [event["event"] for event in events]
        for expected in (
            "qwen_synthesize_start",
            "qwen_producer_start",
            "qwen_producer_return",
            "qwen_first_output",
            "qwen_producer_join",
            "qwen_synthesize_done",
        ):
            self.assertIn(expected, names)
        by_name = {event["event"]: event for event in events}
        self.assertEqual(by_name["qwen_synthesize_start"]["utterance_id"], "qwen-utt-1")
        self.assertEqual(by_name["qwen_producer_start"]["utterance_id"], "qwen-utt-1")
        self.assertEqual(by_name["qwen_producer_return"]["ok"], 1)
        self.assertGreaterEqual(by_name["qwen_producer_return"]["duration_ms"], 0)
        self.assertGreaterEqual(by_name["qwen_first_output"]["elapsed_ms"], 0)
        self.assertIn("queue_depth", by_name["qwen_first_output"])
        self.assertGreaterEqual(by_name["qwen_synthesize_done"]["total_ms"], 0)
        self.assertEqual(by_name["qwen_synthesize_done"]["chunks"], 2)
        self.assertEqual(by_name["qwen_synthesize_done"]["pcm_bytes"], 400)
        self.assertEqual(by_name["qwen_synthesize_done"]["cancelled"], 0)
        self.assertEqual(by_name["qwen_producer_join"]["alive"], 0)

    def test_voice_change_is_recorded(self) -> None:
        class VoiceEngine(_SeedFakeQwenEngine):
            def __init__(self) -> None:
                super().__init__()
                self.speaker_names = ["Anna"]
                self.instruction_control = False

            def set_voice(self, voice) -> None:
                self.last_voice = voice

        class FakeQwenVoice:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        fake_module = types.ModuleType("RealtimeTTS")
        fake_module.QwenVoice = FakeQwenVoice
        engine = VoiceEngine()
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        adapter._speaker_map = {"anna": "Anna"}
        with mock.patch.dict(sys.modules, {"RealtimeTTS": fake_module}):
            adapter._select_voice(_voice(), "")
        events = performance.events()
        self.assertEqual([e["event"] for e in events], ["qwen_voice_change"])
        self.assertEqual(events[0]["changed"], 1)
        self.assertGreaterEqual(events[0]["duration_ms"], 0)

    def test_voice_change_log_omits_instruction_and_reference_text(self) -> None:
        class VoiceEngine(_SeedFakeQwenEngine):
            def __init__(self) -> None:
                super().__init__()
                self.speaker_names = ["Anna"]
                self.instruction_control = True

            def set_voice(self, voice) -> None:
                self.last_voice = voice

        class FakeQwenVoice:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        fake_module = types.ModuleType("RealtimeTTS")
        fake_module.QwenVoice = FakeQwenVoice

        secret_instruction = "SECRET-INSTRUCTION-42"
        engine = VoiceEngine()
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        adapter._speaker_map = {"anna": "Anna"}
        with mock.patch.dict(sys.modules, {"RealtimeTTS": fake_module}):
            with self.assertLogs(level="INFO") as logs:
                adapter._select_voice(_voice(), secret_instruction)
        joined = "\n".join(logs.output)
        self.assertIn("Qwen-Stimme gewechselt", joined)
        self.assertNotIn(secret_instruction, joined)
        self.assertNotIn("anna", joined)

        secret_ref = "SECRET-REFERENCE-TRANSCRIPT-99"
        secret_id = "SECRET-VOICE-ID-7"
        base_model = {
            **_MODEL,
            "qwen": {**_MODEL["qwen"], "mode": "base", "speakers": []},
        }
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-log-") as temp:
            ref = Path(temp) / "reference.wav"
            ref.write_bytes(b"RIFF")
            voice = Voice(
                id=f"clone:{secret_id}:de", label="Clone", language="de",
                language_name="german", ref_audio=str(ref), ref_text=secret_ref,
            )
            engine = VoiceEngine()
            adapter = QwenAdapter(base_model)
            adapter._engine = engine
            with mock.patch.dict(sys.modules, {"RealtimeTTS": fake_module}):
                with self.assertLogs(level="INFO") as logs:
                    adapter._select_voice(voice, "")
        joined = "\n".join(logs.output)
        self.assertIn("Qwen-Stimme gewechselt", joined)
        self.assertNotIn(secret_ref, joined)
        self.assertNotIn(secret_id, joined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
