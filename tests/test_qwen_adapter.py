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

    def test_missing_nvidia_gpu_raises_static_hint_without_details(self) -> None:
        from core.hardware import NVIDIA_REQUIRED_MESSAGE, GpuInfo

        adapter = QwenAdapter(_MODEL_WITH_FILES)
        private = "PRIVATE-GPU-DETAIL D:\\secret\\token"
        gpu = GpuInfo(False, error=private)
        with mock.patch("core.hardware.detect_gpu", return_value=gpu):
            with self.assertRaises(EngineError) as ctx:
                adapter.load(ROOT)
        text = str(ctx.exception)
        self.assertEqual(text, NVIDIA_REQUIRED_MESSAGE)
        self.assertIn("NVIDIA", text)
        self.assertIn("Piper", text)
        self.assertNotIn(private, text)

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
                    self.native_version = "test-native"
                    self.model_type = "custom_voice"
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
            self.assertEqual(
                constructed[0]["library_path"],
                Path(ROOT / "bin" / "qwen" / "runtime" / "qwen.dll").resolve(),
            )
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


class _GatedFakeQwenEngine(_SeedFakeQwenEngine):
    """Blocks native synthesis until released, to test abort/production spans."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def synthesize(self, text: str) -> bool:
        self.started.set()
        self.release.wait(5.0)
        return super().synthesize(text)


class QwenProductionIntervalTests(unittest.TestCase):
    def _adapter(self, engine) -> QwenAdapter:
        adapter = QwenAdapter(_MODEL)
        adapter._engine = engine
        return adapter

    def test_synthesis_records_clipped_production_span_and_successive_segments(self) -> None:
        engine = _SeedFakeQwenEngine([b"\x01\x02" * 100])
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            first_started = time.perf_counter()
            list(adapter.synthesize_stream("Eins.", _voice(), threading.Event()))
            first_ended = time.perf_counter()
            spans = adapter.production_intervals(first_started, first_ended)
            self.assertEqual(len(spans), 1)
            lo, hi = spans[0]
            self.assertLessEqual(first_started, lo)
            self.assertLessEqual(lo, hi)
            self.assertLessEqual(hi, first_ended)

            mid = lo + (hi - lo) / 2.0
            clipped = adapter.production_intervals(lo, mid)
            self.assertEqual(len(clipped), 1)
            self.assertAlmostEqual(clipped[0][0], lo, places=9)
            self.assertAlmostEqual(clipped[0][1], mid, places=9)

            second_started = time.perf_counter()
            list(adapter.synthesize_stream("Zwei.", _voice(), threading.Event()))
            second_ended = time.perf_counter()
            second_spans = adapter.production_intervals(second_started, second_ended)
            self.assertEqual(len(second_spans), 1)
            self.assertGreaterEqual(second_spans[0][0], second_started)
            self.assertLessEqual(second_spans[0][1], second_ended)
            # The first segment's span is not attributed to the following segment.
            self.assertEqual(adapter.production_intervals(second_ended + 1.0, second_ended + 2.0), [])

    def test_new_synthesis_clears_previous_span_after_wait(self) -> None:
        first_engine = _SeedFakeQwenEngine()
        adapter = self._adapter(first_engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            first_started = time.perf_counter()
            list(adapter.synthesize_stream("Eins.", _voice(), threading.Event()))
            first_ended = time.perf_counter()
        self.assertEqual(len(adapter.production_intervals(first_started, first_ended)), 1)

        gated = _GatedFakeQwenEngine()
        adapter._engine = gated
        outcome: list[object] = []

        def run() -> None:
            try:
                list(adapter.synthesize_stream("Zwei.", _voice(), threading.Event()))
                outcome.append("done")
            except BaseException as exc:  # noqa: BLE001 - forwarded to test
                outcome.append(exc)

        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.assertTrue(gated.started.wait(2.0), "second synthesis did not start")
            # The previous segment's span is already cleared while the new call runs.
            self.assertEqual(adapter.production_intervals(first_started, time.perf_counter()), [])
            gated.release.set()
            thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, ["done"])
        now = time.perf_counter()
        self.assertEqual(len(adapter.production_intervals(now - 1.0, now + 1.0)), 1)

    def test_aborted_producer_span_recorded_only_after_native_return(self) -> None:
        engine = _GatedFakeQwenEngine()
        adapter = self._adapter(engine)
        cancel = threading.Event()
        outcome: list[object] = []

        def run() -> None:
            try:
                list(adapter.synthesize_stream("Hallo.", _voice(), cancel))
                outcome.append("done")
            except BaseException as exc:  # noqa: BLE001 - forwarded to test
                outcome.append(exc)

        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None), \
                mock.patch("engines.qwen_adapter._PRODUCER_JOIN_TIMEOUT", 0.05):
            started_at = time.perf_counter()
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            self.assertTrue(engine.started.wait(2.0), "native synthesis did not start")
            cancel.set()
            worker.join(2.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(outcome, ["done"])
            self.assertEqual(adapter.production_intervals(started_at, time.perf_counter()), [],
                             "a still running producer must not be counted yet")
            stale = adapter._producer
            self.assertIsNotNone(stale)
            engine.release.set()
            stale.join(2.0)
            self.assertFalse(stale.is_alive())
        spans = adapter.production_intervals(started_at, time.perf_counter())
        self.assertEqual(len(spans), 1)
        self.assertGreaterEqual(spans[0][0], started_at)
        self.assertGreater(spans[0][1], spans[0][0])

    def test_thread_start_failure_records_no_production_span(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        started_at = time.perf_counter()
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None), \
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start failed")):
            with self.assertRaises(RuntimeError):
                list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event()))
        self.assertIsNone(adapter._producer)
        self.assertEqual(adapter.production_intervals(started_at, time.perf_counter()), [])

    def test_unload_clears_production_spans(self) -> None:
        engine = _SeedFakeQwenEngine()
        adapter = self._adapter(engine)
        with mock.patch.object(QwenAdapter, "_select_voice", lambda self, v, i: None):
            started_at = time.perf_counter()
            list(adapter.synthesize_stream("Hallo.", _voice(), threading.Event()))
            ended_at = time.perf_counter()
        adapter.unload()
        self.assertEqual(adapter.production_intervals(started_at, ended_at), [])


class QwenCandidateLibraryTests(unittest.TestCase):
    def _fake_module(self, captured: list[dict]):
        class FakeQwenEngine:
            def __init__(self, **kwargs):
                captured.append(kwargs)
                self.speaker_names = ["Anna"]
                self.last_error = None
                self.instruction_control = False
                self.native_version = "test-native"
                self.model_type = "custom_voice"

            def shutdown(self):
                pass

        class FakeQwenVoice:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        module = types.ModuleType("RealtimeTTS")
        module.QwenEngine = FakeQwenEngine
        module.QwenVoice = FakeQwenVoice
        return module

    def _load_with_candidate(self, candidate=None, *, side_effect=None):
        captured: list[dict] = []
        module = self._fake_module(captured)
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-candidate-") as temp:
            root = Path(temp)
            (root / "talker.gguf").write_bytes(b"x")
            (root / "codec.gguf").write_bytes(b"x")
            adapter = QwenAdapter(_MODEL_WITH_FILES)
            patches = [
                mock.patch("core.hardware.detect_gpu", return_value=_FakeGpu()),
                mock.patch.dict(sys.modules, {"RealtimeTTS": module}),
                mock.patch.object(
                    generation, "qwen_candidate_library",
                    side_effect=side_effect, return_value=candidate,
                ),
            ]
            for patch in patches:
                patch.start()
            try:
                try:
                    adapter.load(root)
                finally:
                    adapter.unload()
            finally:
                for patch in reversed(patches):
                    patch.stop()
        return captured

    def test_candidate_library_path_is_passed_to_qwen_engine(self) -> None:
        candidate = Path("candidate-runtime") / "qwen.dll"
        captured = self._load_with_candidate(candidate)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["library_path"], candidate)
        # Existing construction arguments stay untouched.
        self.assertEqual(captured[0]["model_id"], "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice")
        self.assertEqual(captured[0]["quant"], "Q8_0")
        self.assertTrue(captured[0]["local_files_only"])
        self.assertTrue(captured[0]["warmup"])

    def test_engine_value_error_for_bad_library_is_wrapped_as_engine_error(self) -> None:
        class FailingQwenEngine:
            def __init__(self, **kwargs):
                raise ValueError("fremde oder fehlende DLL")

        class FakeQwenVoice:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        module = types.ModuleType("RealtimeTTS")
        module.QwenEngine = FailingQwenEngine
        module.QwenVoice = FakeQwenVoice
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-bad-dll-") as temp:
            root = Path(temp)
            (root / "talker.gguf").write_bytes(b"x")
            (root / "codec.gguf").write_bytes(b"x")
            adapter = QwenAdapter(_MODEL_WITH_FILES)
            with mock.patch("core.hardware.detect_gpu", return_value=_FakeGpu()), \
                    mock.patch.dict(sys.modules, {"RealtimeTTS": module}), \
                    mock.patch.object(
                        generation, "qwen_candidate_library",
                        return_value=Path("bin/qwen/runtime/qwen.dll"),
                    ):
                with self.assertRaises(EngineError) as ctx:
                    adapter.load(root)
        self.assertIn("fremde oder fehlende DLL", str(ctx.exception))
        self.assertIsNone(adapter._engine)

    def test_candidate_value_error_is_reported_before_engine_load(self) -> None:
        captured: list[dict] = []
        module = self._fake_module(captured)
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-bad-candidate-") as temp:
            root = Path(temp)
            (root / "talker.gguf").write_bytes(b"x")
            (root / "codec.gguf").write_bytes(b"x")
            adapter = QwenAdapter(_MODEL_WITH_FILES)
            with mock.patch("core.hardware.detect_gpu", return_value=_FakeGpu()), \
                    mock.patch.dict(sys.modules, {"RealtimeTTS": module}), \
                    mock.patch.object(
                        generation, "qwen_candidate_library",
                        side_effect=ValueError("Kandidat fehlt oder liegt außerhalb der Installation"),
                    ):
                with self.assertRaises(EngineError) as ctx:
                    adapter.load(root)
        self.assertIn("Qwen-Laufzeit", str(ctx.exception))
        self.assertIn("Kandidat fehlt", str(ctx.exception))
        self.assertEqual(captured, [], "invalid candidate must be rejected before QwenEngine construction")
        self.assertIsNone(adapter._engine)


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
