"""Controller integration tests for playback features (steps 3-8) with deterministic fakes.

Run: python tests/test_playback_features.py
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import datetime
import io
import math
import queue
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import audio, chapter_store as real_chapter_store, playback, segmentation  # noqa: E402
from core.playback import PlaybackCallbacks, PlaybackController  # noqa: E402
from engines.base import AudioChunk, Voice  # noqa: E402


def pcm_bytes(value: int, frames: int) -> bytes:
    return value.to_bytes(2, "little", signed=True) * frames


class FakePerformance:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict]] = []
        self.contexts: list[tuple[str | None, str | None]] = []
        self._local = threading.local()

    def current_utterance(self) -> str | None:
        return getattr(self._local, "utterance_id", None)

    @contextmanager
    def utterance(self, utterance_id: str):
        previous = self.current_utterance()
        self.contexts.append((utterance_id, previous))
        self._local.utterance_id = utterance_id
        try:
            yield
        finally:
            self._local.utterance_id = previous

    def record(self, event: str, **fields) -> None:
        for key, value in fields.items():
            if key != "utterance_id":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise AssertionError(f"non-numeric diagnostics field {key}={value!r}")
        entry = dict(fields)
        entry["_context"] = self.current_utterance()
        self.records.append((event, entry))

    def events(self, prefix: str = "") -> list[tuple[str, dict]]:
        return [(name, fields) for name, fields in self.records if name.startswith(prefix)]


class FakePacer:
    def __init__(self, state: dict) -> None:
        self.state = state
        self.should_calls: list[tuple[float, float, bool]] = []
        self.feedback_calls: list[tuple] = []
        self.observe_calls: list[tuple] = []
        self.resets = 0

    def should_wait(self, feed_seconds, capacity_seconds, waiting=False) -> bool:
        self.should_calls.append((feed_seconds, capacity_seconds, waiting))
        if "on_should_wait" in self.state:
            self.state["on_should_wait"]()
        func = self.state.get("should_wait")
        return bool(func(self, feed_seconds, capacity_seconds, waiting)) if func else False

    def feedback(self, report_seq, lead, pending, last_seq, suspended, gaps) -> bool:
        self.feedback_calls.append((report_seq, lead, pending, last_seq, suspended, gaps))
        func = self.state.get("on_feedback")
        if func:
            return bool(func(report_seq, lead, pending, last_seq, suspended, gaps))
        return True

    def observe(self, active_seconds, speech_seconds, first_output_seconds, stall_seconds) -> None:
        self.observe_calls.append((active_seconds, speech_seconds, first_output_seconds, stall_seconds))

    def reset(self) -> None:
        self.resets += 1


class FakePacingModule:
    def __init__(self) -> None:
        self.state: dict = {}
        self.created: list[FakePacer] = []

    def Pacer(self) -> FakePacer:
        pacer = FakePacer(self.state)
        self.created.append(pacer)
        return pacer


class FakeHandle:
    def __init__(self, store: "FakeChapterStore", chapter: dict, segment_index: int) -> None:
        self.store = store
        self.chapter = chapter
        self.segment_index = segment_index
        self.spans = copy.deepcopy(chapter["spans"][segment_index:])
        self.boundaries = list(chapter["boundaries"][segment_index:])
        self.closed = False

    def chunks(self, i: int):
        if self.closed:
            raise ValueError("closed")
        if isinstance(i, bool) or not isinstance(i, int) or i < 0:
            raise ValueError("bad index")
        absolute = self.segment_index + i
        if absolute >= len(self.chapter["segments"]):
            raise ValueError("index out of range")
        return iter(list(self.chapter["segments"][absolute]))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.store.pins[self.chapter["chapter_id"]] = max(
            0, self.store.pins.get(self.chapter["chapter_id"], 0) - 1
        )


_OMITTED = object()


class FakeChapterStore:
    def __init__(self) -> None:
        self.chapters: dict[str, dict] = {}
        self.pins: dict[str, int] = {}
        self.created: list[tuple] = []
        self.begin_calls: list[tuple] = []
        self.finish_calls: list[str] = []
        self.finish_backends: list[tuple] = []
        self.fail_calls: list[tuple[str, str]] = []
        self.cancel_calls: list[tuple] = []
        self.delete_calls: list[tuple] = []
        self.open_calls: list[tuple] = []
        self.open_cancel_calls: list[object] = []
        self.compatible_calls: list[tuple] = []
        self.compatible_backends: list[tuple] = []
        self.on_open_replay = None
        self.handles: list[FakeHandle] = []
        self.shutdown_called = False
        self._counter = 0

    def create(self, owner, origin) -> str:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner")
        copy.deepcopy(origin)  # JSON-like validation approximation
        self._counter += 1
        chapter_id = f"ch-{self._counter}"
        self.chapters[chapter_id] = {
            "chapter_id": chapter_id, "owner": owner, "origin": copy.deepcopy(origin),
            "state": "queued", "identity": None, "spans": [], "boundaries": [],
            "segments": [], "error": "", "deleted": False,
        }
        self.created.append((owner, copy.deepcopy(origin)))
        return chapter_id

    def list(self, owner):
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner")
        return [
            {"chapter_id": cid, "state": c["state"], "segments": len(c["segments"]),
             "bytes": sum(len(chunk[0]) for seg in c["segments"] for chunk in seg),
             "origin": copy.deepcopy(c["origin"]), "error": c["error"]}
            for cid, c in self.chapters.items() if c["owner"] == owner and not c["deleted"]
        ]

    def begin(self, chapter_id, identity, spans, boundaries) -> None:
        chapter = self.chapters[chapter_id]
        if chapter["state"] != "queued":
            raise ValueError("not queued")
        if not isinstance(identity, dict) or not spans or len(boundaries) != len(spans):
            raise ValueError("bad begin")
        chapter["identity"] = copy.deepcopy(identity)
        chapter["spans"] = copy.deepcopy(spans)
        chapter["boundaries"] = list(boundaries)
        chapter["state"] = "rendering"
        self.begin_calls.append((chapter_id, copy.deepcopy(identity), copy.deepcopy(spans), list(boundaries)))

    def append(self, chapter_id, index, chunks) -> None:
        chapter = self.chapters[chapter_id]
        if chapter["state"] != "rendering":
            raise ValueError("not rendering")
        if index != len(chapter["segments"]):
            raise ValueError("index gap")
        materialized = []
        for pcm, rate in chunks:
            if not pcm or len(pcm) % 2 or not isinstance(rate, int) or rate <= 0:
                raise ValueError("bad chunk")
            materialized.append((bytes(pcm), int(rate)))
        if not materialized:
            raise ValueError("empty segment")
        chapter["segments"].append(materialized)

    def finish(self, chapter_id, backend=_OMITTED) -> None:
        chapter = self.chapters[chapter_id]
        if chapter["state"] != "rendering":
            raise ValueError("not rendering")
        chapter["state"] = "ready"
        if backend is not _OMITTED:
            chapter["backend"] = backend
        self.finish_calls.append(chapter_id)
        self.finish_backends.append((chapter_id, backend))

    def fail(self, chapter_id, error) -> None:
        chapter = self.chapters[chapter_id]
        if chapter["state"] not in ("queued", "rendering"):
            raise ValueError("not running")
        text = " ".join(str(error).split())
        chapter["error"] = text[:400]
        chapter["state"] = "failed"
        self.fail_calls.append((chapter_id, chapter["error"]))

    def cancel(self, owner, chapter_id) -> None:
        chapter = self.chapters.get(chapter_id)
        if chapter is None or chapter["owner"] != owner or chapter["deleted"]:
            raise ValueError("not found")
        if chapter["state"] not in ("queued", "rendering"):
            raise ValueError("not cancellable")
        chapter["state"] = "cancelled"
        chapter["segments"] = []
        self.cancel_calls.append((owner, chapter_id))

    def delete(self, owner, chapter_id) -> None:
        chapter = self.chapters.get(chapter_id)
        if chapter is None or chapter["owner"] != owner or chapter["deleted"]:
            raise ValueError("not found")
        chapter["deleted"] = True
        chapter["state"] = "deleted"
        self.chapters.pop(chapter_id, None)
        self.delete_calls.append((owner, chapter_id))

    def open_replay(self, owner, chapter_id, segment_index, *, cancel=None) -> FakeHandle:
        chapter = self.chapters.get(chapter_id)
        if chapter is None or chapter["deleted"] or chapter["owner"] != owner:
            raise ValueError("not found")
        if chapter["state"] != "ready":
            raise ValueError("not ready")
        if isinstance(segment_index, bool) or not isinstance(segment_index, int) or segment_index < 0:
            raise ValueError("bad index")
        if segment_index >= len(chapter["segments"]):
            raise ValueError("index out of range")
        self.open_cancel_calls.append(cancel)
        if self.on_open_replay is not None:
            self.on_open_replay(cancel)
        self.pins[chapter_id] = self.pins.get(chapter_id, 0) + 1
        handle = FakeHandle(self, chapter, segment_index)
        self.handles.append(handle)
        self.open_calls.append((owner, chapter_id, segment_index))
        return handle

    def compatible(self, owner, chapter_id, model, voice_id, backend=_OMITTED) -> bool:
        self.compatible_calls.append((owner, chapter_id, copy.deepcopy(model), voice_id))
        self.compatible_backends.append(
            (owner, chapter_id, backend) if backend is not _OMITTED
            else (owner, chapter_id, _OMITTED)
        )
        chapter = self.chapters.get(chapter_id)
        if backend is not _OMITTED:
            if backend in ("unknown", None):
                return False
            if chapter is None or chapter.get("backend") != backend:
                return False
        return bool(chapter is not None and chapter["owner"] == owner and not chapter["deleted"])

    def shutdown(self) -> None:
        self.shutdown_called = True


class FakeEngineFactory:
    """Builds deterministic fake engines from a mutable config dict."""

    def __init__(self) -> None:
        self.config: dict = {}
        self.instances: list = []

    def make(self, model):
        return FakeEngine(self, model)


class FakeEngine:
    engine_id = "fake"

    def __init__(self, factory: FakeEngineFactory, model: dict) -> None:
        self.factory = factory
        self.model = model
        self.config = dict(factory.config)
        self.chapter_backends = list(self.config.get("chapter_backends", []))
        if "chapter_backend" in self.config:
            self.chapter_backend = self.config["chapter_backend"]
        elif self.chapter_backends:
            self.chapter_backend = "unknown"
        if "engine_id" in self.config:
            self.engine_id = str(self.config["engine_id"])
        self.calls: list[dict] = []
        self.loads = 0
        self.unloads = 0
        self._call_index = 0
        factory.instances.append(self)

    def list_voices(self):
        return list(self.config.get("voices") or [Voice(id="fake:de", label="Fake", language="de")])

    def load(self, root, cancel=None) -> None:
        self.loads += 1
        entered = self.config.get("load_entered")
        if entered is not None:
            entered.set()
        gate = self.config.get("load_gate")
        if gate is not None:
            gate.wait(5.0)
        if cancel is not None and cancel.is_set() and self.config.get("raise_on_load_cancel"):
            raise RuntimeError("load cancelled")

    def synthesize_stream(self, text, voice, cancel, instruct="", **kwargs):
        call = {
            "text": text, "voice": voice, "instruct": instruct,
            "has_generation": "generation" in kwargs,
            "generation": kwargs.get("generation"),
            "yielded": [],
        }
        if self.chapter_backends:
            self.chapter_backend = self.chapter_backends.pop(0)
        self.calls.append(call)
        index = self._call_index
        self._call_index += 1
        error = self.config.get("raise_stream")
        if error is not None:
            raise error
        if self.config.get("emit_adapter_performance"):
            playback.performance.record("adapter.fake", seconds=0.0)
        on_stream = self.config.get("on_stream")
        if on_stream is not None:
            on_stream(text)
        sample_rate = int(self.config.get("sample_rate", 24000))
        frames = int(self.config.get("chunk_frames", 2400))
        count = int(self.config.get("chunks_per_call", 1))
        base = int(self.config.get("base_fill", 0x0011))
        wait_after = self.config.get("wait_for_cancel_after_chunks")
        for chunk_index in range(count):
            if cancel.is_set():
                return
            chunk_gate = (self.config.get("chunk_gates") or {}).get(chunk_index)
            if chunk_gate is not None:
                entered = chunk_gate.get("entered")
                if entered is not None:
                    entered.set()
                gate = chunk_gate.get("gate")
                if gate is not None:
                    while not gate.is_set():
                        if cancel.is_set():
                            return
                        gate.wait(0.01)
            if chunk_index > 0:
                delay = float(self.config.get("chunk_delay", 0.0))
                if delay > 0 and cancel.wait(delay):
                    return
            gate = self.config.get("stream_gate")
            if gate is not None:
                while not gate.is_set():
                    if cancel.is_set():
                        return
                    gate.wait(0.01)
            data = pcm_bytes(base + index * 7 + chunk_index, frames)
            call["yielded"].append((data, sample_rate))
            yield AudioChunk(pcm=data, sample_rate=sample_rate)
            if wait_after is not None and chunk_index + 1 >= int(wait_after):
                waiting = self.config.get("cancel_waiting")
                if waiting is not None:
                    waiting.set()
                cancel.wait(5.0)
                return

    def unload(self) -> None:
        self.unloads += 1

    def production_intervals(self, start, end):
        hook = self.config.get("production_intervals")
        if hook is None:
            return []
        return hook(start, end)


class ParallelProducerEngine(FakeEngine):
    """Deterministic fake with native synthesis running in a producer thread.

    The producer keeps working after queueing its chunks until ``native_gate`` is
    released, mirroring Qwen's behaviour while the controller blocks in feed.push().
    """

    def __init__(self, factory: FakeEngineFactory, model: dict) -> None:
        super().__init__(factory, model)
        self.native_span: tuple[float, float] | None = None

    def synthesize_stream(self, text, voice, cancel, instruct="", **kwargs):
        call = {
            "text": text, "voice": voice, "instruct": instruct,
            "has_generation": "generation" in kwargs,
            "generation": kwargs.get("generation"),
            "yielded": [],
        }
        self.calls.append(call)
        started = time.perf_counter()
        gate = self.config.get("native_gate")
        produced: "queue.Queue[object]" = queue.Queue()
        first = pcm_bytes(0x58, 2400)
        second = pcm_bytes(0x59, 2400)

        def produce() -> None:
            produced.put(AudioChunk(pcm=first, sample_rate=24000))
            produced.put(AudioChunk(pcm=second, sample_rate=24000))
            if gate is not None:
                gate.wait(5.0)
            self.native_span = (started, time.perf_counter())
            produced.put(None)

        worker = threading.Thread(target=produce, name="fake-native-producer", daemon=True)
        worker.start()
        try:
            while True:
                item = produced.get()
                if item is None:
                    break
                if cancel.is_set():
                    return
                call["yielded"].append((item.pcm, item.sample_rate))
                yield item
        finally:
            worker.join(2.0)

    def production_intervals(self, start, end):
        span = self.native_span
        if span is None:
            return []
        lo = max(span[0], start)
        hi = min(span[1], end)
        return [(lo, hi)] if hi > lo else []


class ProductionTimeMeasurementTests(unittest.TestCase):
    """Deterministic interval cases for parallel native production and pauses."""

    @staticmethod
    def measure(start, end, pauses=(), feed_blocks=(), native=()):
        return playback._production_seconds(start, end, pauses, feed_blocks, native)

    def test_full_overlap_counts_parallel_native_production_once(self) -> None:
        active, native = self.measure(0.0, 10.0, feed_blocks=[(2.0, 7.0)], native=[(2.0, 7.0)])
        self.assertAlmostEqual(active, 10.0)
        self.assertAlmostEqual(native, 5.0)

    def test_partial_overlap_adds_only_the_non_buffer_share(self) -> None:
        active, native = self.measure(0.0, 10.0, feed_blocks=[(2.0, 7.0)], native=[(3.0, 5.0)])
        # Controller time outside the feed block is 5 s; native adds 2 s inside it.
        self.assertAlmostEqual(active, 7.0)
        self.assertAlmostEqual(native, 2.0)

        crossing, crossing_native = self.measure(
            0.0, 10.0, feed_blocks=[(2.0, 7.0)], native=[(5.0, 9.0)],
        )
        # Native extends past the feed block but overlaps controller time once.
        self.assertAlmostEqual(crossing, 7.0)
        self.assertAlmostEqual(crossing_native, 4.0)

    def test_missing_overlap_leaves_pure_buffer_wait_excluded(self) -> None:
        active, native = self.measure(0.0, 10.0, feed_blocks=[(2.0, 7.0)], native=[(0.0, 1.0)])
        self.assertAlmostEqual(active, 5.0)
        self.assertAlmostEqual(native, 1.0)

        buffered, buffered_native = self.measure(0.0, 10.0, feed_blocks=[(3.0, 8.0)])
        self.assertAlmostEqual(buffered, 5.0)
        self.assertAlmostEqual(buffered_native, 0.0)

    def test_pause_inside_synthesis_is_excluded_even_when_native_runs(self) -> None:
        active, native = self.measure(
            0.0, 10.0, pauses=[(3.0, 5.0)], feed_blocks=[(5.0, 9.0)], native=[(2.0, 8.0)],
        )
        # Non-paused controller time outside the feed block: [0,3] + [9,10] = 4 s.
        # Native without pause: [2,3] + [5,8] = 4 s.
        self.assertAlmostEqual(active, 7.0)
        self.assertAlmostEqual(native, 4.0)

        in_pause, in_pause_native = self.measure(
            0.0, 10.0, pauses=[(2.0, 4.0)], feed_blocks=[(5.0, 8.0)], native=[(2.0, 4.0)],
        )
        self.assertAlmostEqual(in_pause, 5.0)
        self.assertAlmostEqual(in_pause_native, 0.0)

    def test_fragmented_overlapping_intervals_merge_before_counting(self) -> None:
        active, native = self.measure(
            0.0, 10.0, feed_blocks=[(2.0, 4.0), (4.0, 7.0)],
            native=[(2.0, 4.0), (4.0, 7.0), (2.0, 4.0)],
        )
        self.assertAlmostEqual(active, 10.0)
        self.assertAlmostEqual(native, 5.0)


class PlaybackFeatureTests(unittest.TestCase):
    MODEL = {
        "id": "fake", "name": "Fake", "engine": "omnivoice", "languages": ["de"],
        "playback_buffer_seconds": 5.0,
        "segmentation": {"max_chars": 220, "first_max_chars": 140},
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.events: dict = {}
        self.performance = FakePerformance()
        self.pacing = FakePacingModule()
        self.store = FakeChapterStore()
        self.identity_calls: list[tuple] = []
        fake_store_module = SimpleNamespace(
            ChapterStore=lambda: self.store,
            take_identity=lambda *args: (self.identity_calls.append(args) or {"version": 1, "marker": "fake"}),
        )
        self.factory = FakeEngineFactory()
        self._controllers: list[PlaybackController] = []
        self._chapter_patch = mock.patch.object(playback, "chapter_store", fake_store_module)
        self._patches = [
            mock.patch.object(playback, "create_engine", side_effect=self.factory.make),
            mock.patch.object(playback, "LOGS_DIR", root),
            mock.patch.object(playback, "METRICS_FILE", root / "metrics.jsonl"),
            mock.patch("core.paths.CACHE_DIR", root / "cache"),
            mock.patch.object(playback, "performance", self.performance),
            mock.patch.object(playback, "pacing", self.pacing),
            self._chapter_patch,
            mock.patch.object(playback.pronunciation, "list_entries", return_value=[]),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self) -> None:
        for controller in reversed(self._controllers):
            controller.shutdown()
        for patch in reversed(self._patches):
            patch.stop()
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------------------
    def _controller(self, model: dict | None = None) -> PlaybackController:
        callbacks = PlaybackCallbacks(
            on_state=lambda state: self.events.setdefault("states", []).append(state),
            on_error=lambda message: self.events.setdefault("errors", []).append(message),
            on_status=lambda message: self.events.setdefault("status", []).append(message),
            on_metrics=lambda metrics: self.events.setdefault("metrics", []).append(metrics),
            on_model_loaded=lambda model_id, seconds: self.events.setdefault("loaded", []).append(model_id),
        )
        controller = PlaybackController([dict(model or self.MODEL)], callbacks)
        self._controllers.append(controller)
        return controller

    def _engine(self) -> FakeEngine:
        self.assertGreaterEqual(len(self.factory.instances), 1)
        return self.factory.instances[-1]

    @staticmethod
    def _wait_for(predicate, timeout: float = 4.0, message: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError(f"timeout waiting for {message}")

    @staticmethod
    def _drain(controller: PlaybackController, utterance_id: str, timeout: float = 4.0) -> list[dict]:
        chunks: list[dict] = []
        seq = 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = controller.audio_next(utterance_id, seq, 0.1)
            if result.get("pending"):
                continue
            if result.get("done") or result.get("stale"):
                break
            chunks.append(result)
            seq = result["seq"]
        controller.audio_finished(utterance_id)
        return chunks

    def _wait_chapter(self, owner: str, chapter_id: str, states, timeout: float = 5.0) -> dict:
        target = set(states) if isinstance(states, (set, tuple, list)) else {states}
        found: dict = {}

        def ready() -> bool:
            nonlocal found
            entry = self.store.chapters.get(chapter_id)
            if entry is not None and entry["state"] in target:
                found = entry
                return True
            return False

        self._wait_for(ready, timeout, f"chapter {chapter_id} in {target}")
        return found

    def _wait_done(self, controller: PlaybackController, timeout: float = 5.0) -> None:
        def done() -> bool:
            return controller.state() == "idle" and bool(
                self.events.get("metrics") or self.events.get("errors")
                or {"Wiedergabe gestoppt.", "Fertig vorgelesen."}.intersection(self.events.get("status", []))
            )

        self._wait_for(done, timeout, "controller idle")

    @staticmethod
    def _silence_lengths(chunks: list[dict]) -> list[int]:
        return [len(c["pcm"]) for c in chunks if c.get("meta") == {"silence": True}]

    @staticmethod
    def _speech_chunks(chunks: list[dict]) -> list[dict]:
        return [c for c in chunks if c.get("meta") != {"silence": True}]

    # -- validation / modes ----------------------------------------------------------
    def test_invalid_inputs_raise_value_error_before_queueing(self) -> None:
        controller = self._controller()
        bad_pauses = [
            {"sentence": -1}, {"sentence": 100.5}, {"sentence": True}, {"foo": 1},
            {"paragraph": 10001}, [100], "100",
        ]
        for pauses in bad_pauses:
            with self.subTest(pauses=pauses):
                with self.assertRaises(ValueError):
                    controller.speak("fake", "Hallo.", "fake:de", 1.0, pauses_ms=pauses)
        bad_generations = [
            {"seed": -1}, {"seed": True}, {"seed": 1.5}, {"seed": float("nan")},
            {"other": 1}, {"seed": 0x80000000}, "seed", [1],
        ]
        for generation in bad_generations:
            with self.subTest(generation=generation):
                with self.assertRaises(ValueError):
                    controller.speak("fake", "Hallo.", "fake:de", 1.0, generation=generation)
        with self.assertRaises(ValueError):
            controller.speak("fake", "Hallo.", "fake:de", 1.0, mode="turbo")
        with self.assertRaises(ValueError):
            controller.speak("fake", "Hallo.", "fake:de", float("inf"))
        self.assertEqual(self.factory.instances, [], "invalid requests must not reach the engine")
        with self.assertRaises(ValueError):
            controller.prepare("", {}, "fake", "Hallo.", "fake:de")
        with self.assertRaises(ValueError):
            controller.prepare("owner", {}, "unknown", "Hallo.", "fake:de")
        for bad_speed in (True, float("inf"), float("nan")):
            with self.subTest(bad_speed=bad_speed):
                with self.assertRaises(ValueError):
                    controller.prepare("owner", {}, "fake", "Hallo.", "fake:de", speed=bad_speed)
        with self.assertRaises(ValueError):
            controller.prepare("owner", {}, "fake", "Hallo.", "fake:de", pauses_ms={"sentence": -1})
        with self.assertRaises(ValueError):
            controller.replay("owner", "missing", 0, 1.0, None, "u1")
        with self.assertRaises(ValueError):
            controller.feedback("u1", -1, 0.0, 0.0, 0, False, 0)
        with self.assertRaises(ValueError):
            controller.feedback("u1", 0, float("nan"), 0.0, 0, False, 0)
        with self.assertRaises(ValueError):
            controller.feedback("u1", 0, 0.0, 0.0, 0, 1, 0)

    # -- live playback: pauses, diagnostics, original zero-pause path -----------------
    def test_zero_pauses_use_original_processing_path(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=2, base_fill=0x0022)
        with mock.patch.object(segmentation, "boundaries", side_effect=AssertionError("must not scan")), \
                mock.patch.object(segmentation, "boundary_after", side_effect=AssertionError("must not scan")):
            uid = controller.speak("fake", "Erster Satz. Zweiter Satz.", "fake:de", 1.0)
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        self.assertEqual(self._silence_lengths(chunks), [])
        engine = self._engine()
        self.assertEqual(len(engine.calls), 2)
        self.assertFalse(engine.calls[0]["has_generation"])
        expected = b"".join(pcm for call in engine.calls for pcm, _rate in call["yielded"])
        self.assertEqual(b"".join(c["pcm"] for c in chunks), expected)
        metrics = self.events["metrics"][-1]
        self.assertEqual(metrics["mode"], "live")
        self.assertEqual(metrics["silence_seconds"], 0.0)
        self.assertAlmostEqual(metrics["speech_seconds"], metrics["audio_seconds"], places=3)
        segment_events = self.performance.events("playback.segment")
        self.assertEqual(len(segment_events), 2)
        self.assertTrue(all("active_seconds" in fields for _n, fields in segment_events))
        self.assertTrue(any(name == "playback.utterance" for name, _ in self.performance.records))

    def test_acceptance_fixture_inserts_exact_silence_frames(self) -> None:
        text = "Dr. Meyer kommt. Dann geht er.\nNeue Zeile.\n  \nLetzter Absatz."
        pauses = {"sentence": 250, "line": 100, "paragraph": 200}
        for speed in (0.5, 1.0, 2.0):
            with self.subTest(speed=speed):
                self.events.clear()
                self.factory.config.update(
                    chunk_frames=2400, chunks_per_call=1,
                    base_fill=0x0033 + int(speed * 10),
                )
                controller = self._controller()
                uid = controller.speak("fake", text, "fake:de", speed, pauses_ms=pauses)
                chunks = self._drain(controller, uid)
                self._wait_done(controller)
                self.assertEqual(len(self._engine().calls), 4)
                silence = [c for c in chunks if c.get("meta") == {"silence": True}]
                # 250 ms = 6000 frames, 100 ms = 2400 frames, 200 ms = 4800 frames at 24 kHz
                self.assertEqual([len(c["pcm"]) // 2 for c in silence], [6000, 2400, 4800])
                self.assertEqual(self._silence_lengths(chunks), [12000, 4800, 9600])
                speech = self._speech_chunks(chunks)
                self.assertTrue(speech, "no speech chunks")
                self.assertEqual({c["meta"]["index"] for c in speech}, {0, 1, 2, 3})
                self.assertEqual(chunks[0]["meta"]["index"], 0)
                self.assertNotEqual(chunks[0]["meta"], {"silence": True})
                # Last chunk belongs to segment 3 (final WSOLA tail included), no trailing silence.
                self.assertEqual(chunks[-1]["meta"]["index"], 3)
                self.assertGreater(len(chunks[-1]["pcm"]), 0)
                metas = [c["meta"] for c in chunks]
                silence_count = [m == {"silence": True} for m in metas]
                self.assertEqual(sum(silence_count), 3)
                self.assertFalse(silence_count[0])
                self.assertFalse(silence_count[-1])
                metrics = self.events["metrics"][-1]
                self.assertAlmostEqual(metrics["silence_seconds"], 13200 / 24000, places=3)
                self.assertGreater(metrics["speech_seconds"], 0.0)
                self.assertAlmostEqual(metrics["audio_seconds"],
                                       metrics["speech_seconds"] + metrics["silence_seconds"], places=3)

    def test_pause_priority_zero_override_and_speed_independence(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=1, base_fill=0x0044)
        text = "Eins. Zwei. Drei."
        boundary = lambda _text, _spans, index: ["paragraph", "sentence", ""][index]
        with mock.patch.object(segmentation, "boundary_after", side_effect=boundary):
            uid = controller.speak("fake", text, "fake:de", 2.0,
                                   pauses_ms={"sentence": 100, "line": 500, "paragraph": 0})
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        # Paragraph wins for boundary 0 and its zero value must not fall back to line/sentence.
        self.assertEqual(self._silence_lengths(chunks), [4800])
        silence_positions = [i for i, c in enumerate(chunks) if c["meta"] == {"silence": True}]
        self.assertEqual(len(silence_positions), 1)
        self.assertGreater(silence_positions[0], 0)
        self.assertLess(silence_positions[0], len(chunks) - 1)
        self.assertEqual(self._engine().calls[0]["text"], "Eins.")
        self.assertIsNotNone(controller.current_speed())
        # Flush path at non-unit speed still uses the same exact silence frame count.
        self.events.clear()
        controller2 = self._controller()
        with mock.patch.object(segmentation, "boundary_after", side_effect=boundary):
            uid2 = controller2.speak("fake", text, "fake:de", 0.5,
                                     pauses_ms={"sentence": 100, "line": 500, "paragraph": 200})
            chunks2 = self._drain(controller2, uid2)
            self._wait_done(controller2)
        # paragraph 200 ms wins on boundary 0 (9600 bytes), sentence 100 ms on boundary 1 (4800 bytes)
        self.assertEqual(self._silence_lengths(chunks2), [9600, 4800])

    def test_cancel_during_long_pause_finishes_promptly(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=240, chunks_per_call=1, base_fill=0x0055)
        # Small buffer makes the silence producer block on backpressure while nobody consumes.
        controller._models["fake"]["playback_buffer_seconds"] = 0.05
        uid = controller.speak("fake", "Eins. Zwei.", "fake:de", 1.0,
                               pauses_ms={"sentence": 10000})
        self._wait_for(
            lambda: (controller._feed is not None and controller._feed.buffered_seconds() >= 0.2),
            3.0, "blocked silence producer",
        )
        started = time.monotonic()
        controller.stop()
        self._wait_done(controller, timeout=2.0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn("Wiedergabe gestoppt.", self.events.get("status", []))
        self.assertTrue(self.events["metrics"][-1]["cancelled"])
        self.assertLess(self.events["metrics"][-1]["silence_seconds"], 1.0)
        self.assertEqual(len(self._engine().calls), 1)

    # -- generation + diagnostics ----------------------------------------------------
    def test_generation_overrides_only_passed_when_nonempty_and_frozen(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x0066)
        requested = {"seed": 7}
        uid1 = controller.speak("fake", "Hallo.", "fake:de", 1.0, generation=requested)
        requested["seed"] = 999  # controller must have snapshotted an immutable copy
        self._drain(controller, uid1)
        self._wait_done(controller)
        engine = self._engine()
        self.assertTrue(engine.calls[0]["has_generation"])
        generation = engine.calls[0]["generation"]
        self.assertEqual(generation["seed"], 7)
        with self.assertRaises(TypeError):
            generation["seed"] = 8
        self.events.clear()
        uid2 = controller.speak("fake", "Hallo.", "fake:de", 1.0, generation={})
        self._drain(controller, uid2)
        self._wait_done(controller)
        self.assertFalse(engine.calls[1]["has_generation"])
        self.events.clear()
        uid3 = controller.speak("fake", "Hallo.", "fake:de", 1.0)
        self._drain(controller, uid3)
        self._wait_done(controller)
        self.assertFalse(engine.calls[2]["has_generation"])

    # -- pacing + feedback -----------------------------------------------------------
    def test_balanced_pacing_wait_is_cancelled_by_stop(self) -> None:
        controller = self._controller()
        self.pacing.state["should_wait"] = lambda *_args: True
        uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, mode="balanced")
        self._wait_for(lambda: self.pacing.created and self.pacing.created[-1].should_calls, 3.0, "pacer wait")
        self.assertEqual(self._engine().calls, [])
        started = time.monotonic()
        controller.stop()
        self._wait_done(controller, timeout=2.0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(self._engine().calls, [])
        self.assertTrue(self.events["metrics"][-1]["cancelled"])

    def test_balanced_pacing_releases_observes_and_resets_on_speed_change(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=2400, chunks_per_call=2, base_fill=0x0077,
                                   chunk_delay=0.04)
        release = threading.Event()
        self.pacing.state["should_wait"] = lambda _p, _f, _c, waiting: not release.is_set()
        uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, mode="balanced")
        pacer = self.pacing.created[-1]
        self._wait_for(lambda: len(pacer.should_calls) >= 1, 3.0, "pacing wait entered")
        self.assertFalse(pacer.should_calls[0][2])
        controller.set_speed(1.25)
        self.assertEqual(pacer.resets, 1)
        controller.set_speed(1.25)
        self.assertEqual(pacer.resets, 1)
        release.set()
        chunks = self._drain(controller, uid)
        self._wait_done(controller)
        self.assertGreaterEqual(len(self._speech_chunks(chunks)), 1)
        self.assertGreater(self.events["metrics"][-1]["speech_seconds"], 0.05)
        self.assertTrue(len(pacer.should_calls) >= 2)
        self.assertTrue(pacer.should_calls[0][0] == 0.0)
        self.assertEqual(pacer.should_calls[0][1], 5.0)
        self.assertEqual(len(pacer.observe_calls), 1)
        active, speech, first_output, stall = pacer.observe_calls[0]
        self.assertGreaterEqual(active, 0.0)
        self.assertGreater(speech, 0.0)
        self.assertGreaterEqual(first_output, 0.0)
        self.assertGreaterEqual(stall, 0.02)  # inter-chunk production wait, not feed wait

    def test_feedback_accepts_ordered_reports_rejects_stale_and_out_of_order(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x0088)
        gate = threading.Event()
        self.factory.config["load_gate"] = gate
        uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, mode="balanced")
        pacer = self.pacing.created[-1]
        self.assertTrue(controller.feedback(uid, 0, 0.5, 0.2, 10, False, 0))
        self.assertEqual(pacer.feedback_calls, [(0, 0.5, 0.2, 10, False, 0.0)])
        self.assertFalse(controller.feedback(uid, 0, 0.5, 0.2, 11, False, 0))  # duplicate/out-of-order
        self.assertFalse(controller.feedback("other", 1, 0.5, 0.2, 12, False, 0))  # stale utterance
        self.assertEqual(len(pacer.feedback_calls), 1)
        self.assertTrue(controller.feedback(uid, 1, 0.4, 0.1, 14, True, 1))
        self.assertEqual(pacer.feedback_calls[-1], (1, 0.4, 0.1, 14, True, 1.0))
        self.assertTrue(controller.feedback(uid, 2, 0.3, 0.0, 16, False, 1))
        gate.set()
        self._drain(controller, uid)
        self._wait_done(controller)
        self.assertFalse(controller.feedback(uid, 3, 0.0, 0.0, 16, False, 0))  # session ended

    def test_balanced_with_real_pacer_keeps_experimental_waits_locked(self) -> None:
        from core import pacing as real_pacing

        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=1, base_fill=0x009A)
        gate = threading.Event()
        self.factory.config["load_gate"] = gate
        with mock.patch.object(playback, "pacing", real_pacing):
            uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, mode="balanced")
            pacer = controller._pacer
            self.assertIsNotNone(pacer)
            self.assertFalse(pacer.snapshot()["experimental"])
            self.assertTrue(controller.feedback(uid, 0, 0.1, 0.0, 1, False, 0))
            gate.set()
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        self.assertGreaterEqual(len(self._speech_chunks(chunks)), 1)
        self.assertIsNone(controller._pacer)

    def test_feedback_rejected_by_pacer_does_not_advance_sequence(self) -> None:
        controller = self._controller()
        self.pacing.state["should_wait"] = lambda *_args: False
        self.pacing.state["on_feedback"] = lambda *_args: False
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x0089)
        gate = threading.Event()
        self.factory.config["load_gate"] = gate
        uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, mode="balanced")
        self.assertFalse(controller.feedback(uid, 5, 0.1, 0.0, 1, False, 0))
        self.pacing.state["on_feedback"] = lambda *_args: True
        self.assertTrue(controller.feedback(uid, 5, 0.1, 0.0, 1, False, 0))
        gate.set()
        self._drain(controller, uid)
        self._wait_done(controller)

    # -- chapter preparation + replay -------------------------------------------------
    def test_prepare_stores_raw_chunks_and_replay_reuses_without_generation(self) -> None:
        controller = self._controller()
        self.factory.config.update(sample_rate=16000, chunk_frames=1600, chunks_per_call=2, base_fill=0x0099)
        text = "Eins. Zwei. Drei.\n\nVier. Fünf."
        origin = {"document": "doc-1", "base": 0}
        chapter_id = controller.prepare("owner-a", origin, "fake", text, "fake:de",
                                        instruct="ruhig", generation={"seed": 5})
        chapter = self._wait_chapter("owner-a", chapter_id, "ready")
        engine = self._engine()
        self.assertEqual(len(self.identity_calls), 1)
        model_arg, voice_arg, instruct_arg, lang_arg, text_arg, spoken_arg, generation_arg = self.identity_calls[0]
        self.assertEqual(model_arg["id"], "fake")
        self.assertEqual((voice_arg, instruct_arg, lang_arg, text_arg), ("fake:de", "ruhig", "de", text))
        paragraphs = [s[0] for s in segmentation.split_paragraph_spans(text)]
        self.assertEqual(spoken_arg, paragraphs)
        self.assertEqual(generation_arg, {"seed": 5})
        self.assertEqual(chapter["identity"], {"version": 1, "marker": "fake"})
        self.assertEqual(chapter["boundaries"], ["paragraph", ""])
        self.assertEqual(chapter["boundaries"], segmentation.boundaries(text, segmentation.split_paragraph_spans(text)))
        self.assertEqual(len(chapter["segments"]), 2)
        self.assertEqual(len(engine.calls), 2)
        for index, call in enumerate(engine.calls):
            self.assertEqual(call["text"], paragraphs[index])
            self.assertTrue(call["has_generation"])
            self.assertEqual(call["generation"]["seed"], 5)
            self.assertEqual(len(call["yielded"]), 2)
            self.assertEqual(chapter["segments"][index], call["yielded"])
            self.assertTrue(all(rate == 16000 for _pcm, rate in chapter["segments"][index]))
        self.assertEqual(self.store.finish_calls, [chapter_id])
        self.assertTrue(self.performance.events("playback.prepare"))
        self.assertEqual(self._silence_lengths([]), [])

        # A complete mono s16le WAV of all paragraphs is persisted after prepare; it is
        # processed like playback (24 kHz output, configured speed/pauses), unlike raw chapters.
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        entry = files[0]
        self.assertRegex(entry["id"], r"^file-[0-9a-f]{16}$")
        self.assertEqual(entry["title"], "Eins. Zwei. Drei. Vier. Fünf.")
        self.assertEqual(entry["preview"], "Eins. Zwei. Drei. Vier. Fünf.")
        self.assertEqual(entry["filename"], f"{datetime.now().strftime('%Y_%m_%d')}_0005.wav")
        self.assertEqual(entry["sample_rate"], audio.OUTPUT_RATE)
        self.assertAlmostEqual(entry["duration_seconds"], 0.4, places=6)
        wav = controller.prepared_files.get_audio(entry["id"])
        self.assertIsNotNone(wav)
        self.assertEqual(entry["size_bytes"], len(wav))
        expected_wav_pcm = b"".join(
            audio.resample_pcm16(pcm, rate, audio.OUTPUT_RATE)
            for call in engine.calls for pcm, rate in call["yielded"]
        )
        with wave.open(io.BytesIO(wav), "rb") as reader:
            self.assertEqual((reader.getnchannels(), reader.getsampwidth()), (1, 2))
            self.assertEqual(reader.getframerate(), audio.OUTPUT_RATE)
            self.assertEqual(reader.getnframes(), 9600)
            self.assertEqual(reader.readframes(reader.getnframes()), expected_wav_pcm)

        loads_before = engine.loads
        calls_before = len(engine.calls)
        engines_before = len(self.factory.instances)
        uid = controller.replay("owner-a", chapter_id, 1, 1.0,
                                {"sentence": 100, "line": 0, "paragraph": 0}, "rep-1")
        chunks = self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual(engine.loads, loads_before)
        self.assertEqual(len(engine.calls), calls_before)
        self.assertEqual(len(self.factory.instances), engines_before)
        self.assertEqual(self.store.open_calls[-1], ("owner-a", chapter_id, 1))
        self.assertTrue(self.store.handles[-1].closed)
        self.assertEqual(self.store.pins.get(chapter_id, 0), 0)
        speech = self._speech_chunks(chunks)
        metas = [c["meta"] for c in speech]
        spans = segmentation.split_paragraph_spans(text)
        self.assertEqual([m["index"] for m in metas], [1, 1])
        self.assertTrue(all((m["text"], m["start"], m["end"]) == spans[1] for m in metas))
        # Whole-text offsets: the replayed subset is not rebased to zero.
        self.assertGreater(metas[0]["start"], 0)
        self.assertEqual(self._silence_lengths(chunks), [])  # starting segment omits prior pause
        resampled = [
            audio.resample_pcm16(pcm, rate, audio.OUTPUT_RATE)
            for pcm, rate in engine.calls[1]["yielded"]
        ]
        raw_speech = b"".join(resampled)
        self.assertEqual(b"".join(c["pcm"] for c in speech), raw_speech)
        self.assertEqual(self.events["metrics"][-1]["mode"], "replay")

        # Changing only the pause policy requires zero generation calls again.
        self.events.clear()
        uid2 = controller.replay("owner-a", chapter_id, 0, 1.0, {"paragraph": 100}, "rep-2")
        chunks2 = self._drain(controller, uid2)
        self._wait_done(controller)
        self.assertEqual(len(engine.calls), calls_before)
        self.assertEqual(self._silence_lengths(chunks2), [4800])
        self.assertEqual([c["meta"]["index"] for c in self._speech_chunks(chunks2)], [0, 0, 1, 1])

        with self.assertRaises(ValueError):
            controller.replay("owner-a", chapter_id, 9, 1.0, None, "bad-1")
        with self.assertRaises(ValueError):
            controller.replay("owner-b", chapter_id, 0, 1.0, None, "bad-2")
        with self.assertRaises(ValueError):
            controller.replay("owner-a", chapter_id, 0, float("nan"), None, "bad-3")
        with self.assertRaises(ValueError):
            controller.replay("owner-a", chapter_id, 0, 1.0, {"sentence": -5}, "bad-4")
        self.assertEqual(len(engine.calls), calls_before)

    def test_prepare_applies_speed_to_stored_wav_and_keeps_raw_chapters(self) -> None:
        text = "Eins. Zwei.\n\nDrei. Vier."
        results: dict[float, tuple] = {}
        for speed in (1.0, 2.0):
            controller = self._controller()
            self.factory.config.update(
                sample_rate=24000, chunk_frames=2400, chunks_per_call=2, base_fill=0x0033,
            )
            chapter_id = controller.prepare("owner-sp", {}, "fake", text, "fake:de", speed=speed)
            chapter = self._wait_chapter("owner-sp", chapter_id, "ready")
            entry = controller.prepared_files.list()[0]
            with wave.open(io.BytesIO(controller.prepared_files.get_audio(entry["id"])), "rb") as reader:
                pcm = reader.readframes(reader.getnframes())
            results[speed] = (chapter, pcm, entry, self._engine())
        chapter1, pcm1, entry1, engine1 = results[1.0]
        chapter2, pcm2, entry2, engine2 = results[2.0]
        self.assertEqual(len(pcm1), 2 * 2 * 2400 * 2)
        self.assertLess(len(pcm2), len(pcm1))
        self.assertNotEqual(pcm2, pcm1)
        self.assertLess(entry2["duration_seconds"], entry1["duration_seconds"])
        # Raw chapter audio stays identical for replay (speed is not baked into chapters).
        self.assertEqual(chapter1["segments"], chapter2["segments"])
        self.assertEqual(
            chapter1["segments"][0], engine1.calls[0]["yielded"],
        )
        self.assertEqual(
            chapter2["segments"][0], engine2.calls[0]["yielded"],
        )
        # Replaying the speed=2.0 chapter at 1.0 uses the full raw audio, not the shortened WAV.
        controller = self._controllers[-1]
        raw_speech = b"".join(pcm for call in engine2.calls for pcm, _rate in call["yielded"])
        uid = controller.replay("owner-sp", chapter2["chapter_id"], 0, 1.0, None, "rep-raw")
        chunks = self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual(self._silence_lengths(chunks), [])
        self.assertEqual(b"".join(c["pcm"] for c in self._speech_chunks(chunks)), raw_speech)

    def test_prepare_inserts_exact_paragraph_pause_into_stored_wav(self) -> None:
        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=2400, chunks_per_call=2, base_fill=0x0044,
        )
        text = "Eins. Zwei.\n\nDrei. Vier."
        pauses = {"sentence": 50, "line": 100, "paragraph": 200}
        chapter_id = controller.prepare("owner-pause", {}, "fake", text, "fake:de",
                                        speed=1.0, pauses_ms=pauses)
        chapter = self._wait_chapter("owner-pause", chapter_id, "ready")
        self.assertEqual(chapter["boundaries"], ["paragraph", ""])
        engine = self._engine()
        raw1 = b"".join(pcm for pcm, _rate in engine.calls[0]["yielded"])
        raw2 = b"".join(pcm for pcm, _rate in engine.calls[1]["yielded"])
        self.assertEqual(len(raw1), 4800 * 2)
        entry = controller.prepared_files.list()[0]
        with wave.open(io.BytesIO(controller.prepared_files.get_audio(entry["id"])), "rb") as reader:
            self.assertEqual(reader.getframerate(), audio.OUTPUT_RATE)
            self.assertEqual(reader.getnframes(), 4800 + 4800 + 4800)
            self.assertEqual(
                reader.readframes(reader.getnframes()),
                raw1 + b"\x00" * (48 * 200) + raw2,
            )
        self.assertAlmostEqual(entry["duration_seconds"], 0.6, places=6)

    def test_prepare_synthesizes_whole_paragraph_in_one_adapter_call(self) -> None:
        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=480, chunks_per_call=3, base_fill=0x00E1,
        )
        text = "  Eins. Zwei.\nDrei.  \r\n\r\nVier."
        chapter_id = controller.prepare("owner", {}, "fake", text, "fake:de")
        chapter = self._wait_chapter("owner", chapter_id, "ready")
        engine = self._engine()
        self.assertEqual([call["text"] for call in engine.calls], ["Eins. Zwei. Drei.", "Vier."])
        self.assertEqual(len(chapter["segments"]), 2)
        for index, call in enumerate(engine.calls):
            self.assertEqual(len(call["yielded"]), 3)
            self.assertEqual(chapter["segments"][index], call["yielded"])
        self.assertEqual(chapter["boundaries"], ["paragraph", ""])
        self.assertEqual(
            chapter["spans"],
            segmentation.split_paragraph_spans(text),
        )
        self.assertEqual(len(controller.prepared_files.list()), 1)

    def test_prepare_without_seed_uses_random_seed_for_seed_model_and_filename(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00E3)
        caps = {"seed": {"min": 0, "max": 0x7FFFFFFF}}
        with mock.patch.object(playback.generation_options, "capabilities", return_value=caps), \
                mock.patch.object(playback.secrets, "randbelow", return_value=42) as randbelow:
            chapter_id = controller.prepare("owner", {}, "fake", "Ohne Seed.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "ready")
        randbelow.assert_called_once_with(0x7FFFFFFF + 1)
        engine = self._engine()
        self.assertTrue(engine.calls)
        self.assertTrue(all(call["has_generation"] for call in engine.calls))
        self.assertTrue(all(call["generation"]["seed"] == 42 for call in engine.calls))
        self.assertEqual(self.identity_calls[0][6], {"seed": 42})
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["filename"], f"{datetime.now().strftime('%Y_%m_%d')}_0042.wav")
        self.assertEqual(chapter["segments"][0], engine.calls[0]["yielded"])

    def test_prepare_without_seed_for_non_seed_model_uses_filename_only(self) -> None:
        controller = self._controller({**self.MODEL, "engine": "piper"})
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00E4)
        with mock.patch.object(playback.secrets, "randbelow", return_value=123456):
            chapter_id = controller.prepare("owner", {}, "fake", "Piper Text.", "fake:de")
            self._wait_chapter("owner", chapter_id, "ready")
        engine = self._engine()
        self.assertTrue(engine.calls)
        self.assertTrue(all(not call["has_generation"] for call in engine.calls))
        self.assertEqual(self.identity_calls[0][6], None)
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["filename"], f"{datetime.now().strftime('%Y_%m_%d')}_1234.wav")

    def test_prepared_file_survives_controller_shutdown_and_new_store_instance(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00E2)
        chapter_id = controller.prepare("owner", {}, "fake", "Bleibt erhalten.", "fake:de")
        self._wait_chapter("owner", chapter_id, "ready")
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        file_id = files[0]["id"]
        audio = controller.prepared_files.get_audio(file_id)
        self.assertIsNotNone(audio)
        controller.shutdown()
        self._controllers.remove(controller)
        reopened = playback.prepared_files.PreparedFileStore()
        self.assertEqual(reopened.list(), files)
        self.assertEqual(reopened.get_audio(file_id), audio)

    def test_prepare_cancel_delete_and_failure(self) -> None:
        controller = self._controller()
        cancel_waiting = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=2, base_fill=0x00AA,
            wait_for_cancel_after_chunks=1, cancel_waiting=cancel_waiting,
        )
        chapter_id = controller.prepare("owner", {}, "fake", "Eins. Zwei.", "fake:de")
        self.assertTrue(cancel_waiting.wait(4.0), "engine never reached cancel wait")
        controller.cancel_chapter("owner", chapter_id)
        chapter = self._wait_chapter("owner", chapter_id, "cancelled")
        self.assertEqual(chapter["state"], "cancelled")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(len(self._engine().calls), 1)
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(self.store.fail_calls, [])
        self.assertEqual(controller.prepared_files.list(), [])

        # Ready chapter can be deleted; a failed preparation reports sanitized failure text.
        self._engine().config = {"chunk_frames": 480, "chunks_per_call": 1, "base_fill": 0x00AB}
        ready_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
        self._wait_chapter("owner", ready_id, "ready")
        self.assertEqual(len(controller.prepared_files.list()), 1)
        controller.chapters.delete("owner", ready_id)
        self.assertNotIn(ready_id, self.store.chapters)
        remaining = controller.chapters.list("owner")
        self.assertEqual([entry["chapter_id"] for entry in remaining], [chapter_id])
        self.assertEqual(remaining[0]["state"], "cancelled")
        with self.assertRaises(ValueError):
            controller.chapters.delete("other", ready_id)

        self._engine().config = {"raise_stream": RuntimeError("kaputt\nmit text")}
        fail_id = controller.prepare("owner", {}, "fake", "Geheimer Buchtext.", "fake:de")
        failed = self._wait_chapter("owner", fail_id, "failed")
        self.assertEqual(failed["error"], "kaputt mit text")
        self.assertNotIn("Geheimer", failed["error"])
        self.assertEqual(self.store.finish_calls, [ready_id])
        self.assertEqual(len(controller.prepared_files.list()), 1)

    def test_prepare_real_chapter_store_roundtrip(self) -> None:
        real_store_holder: list[real_chapter_store.ChapterStore] = []

        def make_store():
            store = real_chapter_store.ChapterStore(root=Path(self._tmp.name) / "real-store")
            real_store_holder.append(store)
            return store

        real_module = SimpleNamespace(
            ChapterStore=make_store, take_identity=real_chapter_store.take_identity,
        )
        old_patch = self._chapter_patch
        old_patch.stop()
        patch = mock.patch.object(playback, "chapter_store", real_module)
        patch.start()
        self._chapter_patch = patch
        self._patches = [patch if item is old_patch else item for item in self._patches]
        try:
            controller = self._controller()
            self.factory.config.update(sample_rate=24000, chunk_frames=2400, chunks_per_call=1, base_fill=0x00AC)
            text = "Erster Satz.\n\nZweiter Satz."
            chapter_id = controller.prepare("owner-r", {"base": 0}, "fake", text, "fake:de")
            self._wait_for(
                lambda: any(c["chapter_id"] == chapter_id and c["state"] == "ready"
                            for c in real_store_holder[-1].list("owner-r")),
                5.0, "real chapter ready",
            )
            calls_before = len(self._engine().calls)
            uid = controller.replay("owner-r", chapter_id, 1, 1.0, {"sentence": 50}, "rr-1")
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
            self.assertEqual(len(self._engine().calls), calls_before)
            speech = self._speech_chunks(chunks)
            self.assertEqual(speech[0]["meta"]["index"], 1)
            self.assertEqual(speech[0]["meta"]["text"], "Zweiter Satz.")
            self.assertEqual(self._silence_lengths(chunks), [])
        finally:
            for controller in self._controllers:
                controller.shutdown()
            self._controllers.clear()

    # -- backend contract, chapter backend + parallel production measurement -------
    def test_prepare_tracks_confirmed_adapter_backend(self) -> None:
        controller = self._controller()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x00F1,
            chapter_backend="cuda", engine_id="omnivoice",
        )
        chapter_id = controller.prepare("owner", {}, "fake", "Eins. Zwei.", "fake:de")
        self._wait_chapter("owner", chapter_id, "ready")
        self.assertEqual(self.store.finish_backends[-1], (chapter_id, "cuda"))

    def test_prepare_mixed_or_unconfirmed_backends_finish_unknown(self) -> None:
        cases = (
            (["cuda", "vulkan"], "unknown"),
            (["unknown", "unknown"], "unknown"),
            (["cuda", "unknown"], "unknown"),
            (["cpu", "cpu"], "cpu"),
        )
        for values, expected in cases:
            with self.subTest(values=values):
                self.factory.config.update(
                    chunk_frames=480, chunks_per_call=1, base_fill=0x00F2,
                    chapter_backends=list(values),
                )
                controller = self._controller()
                chapter_id = controller.prepare("owner", {}, "fake", "Eins.\n\nZwei.", "fake:de")
                self._wait_chapter("owner", chapter_id, "ready")
                engine = self._engine()
                self.assertEqual([call["text"] for call in engine.calls], ["Eins.", "Zwei."])
                self.assertEqual(engine.chapter_backends, [], "both backend values must be consumed")
                self.assertEqual(self.store.finish_backends[-1], (chapter_id, expected))

    def test_prepare_without_backend_attribute_uses_legacy_finish(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00F3)
        chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
        self._wait_chapter("owner", chapter_id, "ready")
        self.assertFalse(hasattr(self._engine(), "chapter_backend"))
        self.assertEqual(self.store.finish_backends[-1], (chapter_id, _OMITTED))

    def test_chapters_view_compatible_forwards_backend_only_for_loaded_omnivoice(self) -> None:
        chapter_id = self._ready_chapter(owner="owner")
        self.store.chapters[chapter_id]["backend"] = "cuda"
        controller = self._controller()
        model = {"id": "fake", "name": "Fake", "engine": "omnivoice"}

        controller._adapter = SimpleNamespace(engine_id="omnivoice", chapter_backend="cuda")
        self.assertTrue(controller.chapters.compatible("owner", chapter_id, model, "fake:de"))
        self.assertEqual(self.store.compatible_backends[-1], ("owner", chapter_id, "cuda"))

        controller._adapter = SimpleNamespace(engine_id="omnivoice", chapter_backend="bogus")
        self.assertFalse(controller.chapters.compatible("owner", chapter_id, model, "fake:de"))
        self.assertEqual(self.store.compatible_backends[-1], ("owner", chapter_id, "unknown"))

        controller._adapter = SimpleNamespace(chapter_backend="vulkan")
        self.store.chapters[chapter_id]["backend"] = "vulkan"
        self.assertTrue(controller.chapters.compatible("owner", chapter_id, model, "fake:de"))
        self.assertEqual(self.store.compatible_backends[-1], ("owner", chapter_id, "vulkan"))

        # A loaded adapter of another engine keeps the legacy call without backend.
        controller._adapter = SimpleNamespace(engine_id="qwen", chapter_backend="cuda")
        self.assertTrue(controller.chapters.compatible("owner", chapter_id, model, "fake:de"))
        self.assertIs(self.store.compatible_backends[-1][2], _OMITTED)
        controller._adapter = None

    def test_parallel_production_during_blocked_feed_wait_is_counted_once(self) -> None:
        gate = threading.Event()
        self.factory.config.update(
            chunk_frames=2400, chunks_per_call=2, base_fill=0x00F4, native_gate=gate,
        )
        with mock.patch.object(
            playback, "create_engine",
            side_effect=lambda model: ParallelProducerEngine(self.factory, model),
        ):
            controller = self._controller()
            controller._models["fake"]["playback_buffer_seconds"] = 0.05
            uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0)
            self._wait_for(
                lambda: controller._feed is not None
                and controller._feed.buffered_seconds() >= 0.09,
                3.0, "first chunk buffered",
            )
            time.sleep(0.1)  # controller is now blocked pushing the second chunk
            gate.set()
            engine = self.factory.instances[-1]
            self._wait_for(lambda: engine.native_span is not None, 2.0, "native producer finished")
            time.sleep(0.05)  # producer finished while the feed is still full
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        self.assertGreaterEqual(len(self._speech_chunks(chunks)), 1)
        segments = [fields for name, fields in self.performance.events("playback.segment")]
        self.assertEqual(len(segments), 1)
        event = segments[0]
        self.assertGreater(event["native_seconds"], 0.05)
        self.assertGreater(event["feed_wait_seconds"], event["native_seconds"] * 0.5)
        self.assertGreaterEqual(event["active_seconds"], event["native_seconds"] - 0.02)
        self.assertGreater(event["active_seconds"], event["feed_wait_seconds"] * 0.5)
        self.assertGreater(self.events["metrics"][-1]["speech_seconds"], 0.0)

    # -- rapid restart / stale sessions ----------------------------------------------
    def test_rapid_restart_supersedes_previous_job(self) -> None:
        controller = self._controller()
        gate = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x00AD, load_gate=gate,
        )
        uid1 = controller.speak("fake", "Alter Text.", "fake:de", 1.0)
        self._wait_for(lambda: controller.state() == "loading", 3.0, "first load")
        uid2 = controller.speak("fake", "Neuer Text.", "fake:de", 1.0)
        gate.set()
        chunks = self._drain(controller, uid2)
        self._wait_done(controller)
        self.assertEqual([c["meta"]["text"] for c in self._speech_chunks(chunks)], ["Neuer Text."])
        stale = controller.audio_next(uid1, 0, 0.1)
        self.assertTrue(stale.get("stale") or stale.get("done"))
        self.assertEqual([call["text"] for call in self._engine().calls], ["Neuer Text."])


    # -- submission snapshots, worker context, queue wait and error recovery ---------
    def test_dictionary_snapshot_at_submission_survives_blocked_load(self) -> None:
        entries = [{"word": "Alpha", "replacement": "EINS", "case_sensitive": True}]
        count = {"n": 0}

        def list_entries():
            count["n"] += 1
            return [dict(item) for item in entries]

        with mock.patch.object(playback.pronunciation, "list_entries", side_effect=list_entries):
            gate = threading.Event()
            entered = threading.Event()
            self.factory.config.update(
                load_gate=gate, load_entered=entered,
                chunk_frames=480, chunks_per_call=1, base_fill=0x00B1,
            )
            controller = self._controller()
            uid = controller.speak("fake", "Alpha.", "fake:de", 1.0)
            self.assertEqual(count["n"], 1)
            self.assertTrue(entered.wait(3.0), "load gate was not reached")
            entries[:] = [{"word": "Alpha", "replacement": "ZWEI", "case_sensitive": True}]
            gate.set()
            self._drain(controller, uid)
            self._wait_done(controller)
            self.assertEqual(self._engine().calls[0]["text"], "EINS.")
            self.assertEqual(count["n"], 1)

            entries[:] = [{"word": "Alpha", "replacement": "EINS", "case_sensitive": True}]
            count["n"] = 0
            self.events.clear()
            gate2 = threading.Event()
            entered2 = threading.Event()
            self.factory.config.update(load_gate=gate2, load_entered=entered2, base_fill=0x00B2)
            controller2 = self._controller()
            chapter_id = controller2.prepare("owner", 0, "fake", "Alpha.", "fake:de")
            self.assertEqual(count["n"], 1)
            self.assertTrue(entered2.wait(3.0), "prepare load gate was not reached")
            entries[:] = [{"word": "Alpha", "replacement": "ZWEI", "case_sensitive": True}]
            gate2.set()
            self._wait_chapter("owner", chapter_id, "ready")
            self.assertEqual(count["n"], 1)
            engine2 = self._engine()
            self.assertEqual(engine2.calls[0]["text"], "EINS.")
            self.assertEqual(self.identity_calls[-1][5], ["EINS."])

    def test_direct_do_speak_with_manual_job_stays_compatible(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00B3)
        entries = [{"word": "Alpha", "replacement": "EINS", "case_sensitive": True}]
        outcome: dict = {}
        job = {
            "model_id": "fake", "text": "Alpha.", "voice_id": "fake:de",
            "speed": 1.0, "instruct": "", "utterance_id": "manual-job",
        }
        with mock.patch.object(playback.pronunciation, "list_entries",
                               side_effect=lambda: [dict(item) for item in entries]):
            def run() -> None:
                try:
                    controller._do_speak(job)
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = exc

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self._wait_for(lambda: controller._feed is not None, 3.0, "manual feed")
            chunks = self._drain(controller, "manual-job")
            thread.join(4.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)
        self.assertEqual(self._engine().calls[0]["text"], "EINS.")
        self.assertEqual(len(self._speech_chunks(chunks)), 1)
        self.assertEqual(self.events.get("errors", []), [])
        self.assertEqual(controller.state(), "idle")

    def test_performance_utterance_context_and_queue_wait(self) -> None:
        controller = self._controller()
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x00B4,
            load_gate=gate, load_entered=entered, emit_adapter_performance=True,
        )
        uid1 = controller.speak("fake", "Erster.", "fake:de", 1.0)
        self.assertTrue(entered.wait(3.0), "first load not reached")
        time.sleep(0.06)
        uid2 = controller.speak("fake", "Zweiter.", "fake:de", 1.0)
        time.sleep(0.06)
        gate.set()
        self._drain(controller, uid2)
        self._wait_done(controller)

        adapter_events = [fields for name, fields in self.performance.records if name == "adapter.fake"]
        self.assertTrue(any(fields["_context"] == uid2 for fields in adapter_events),
                        f"adapter event not correlated with utterance: {adapter_events}")
        queue_events = [
            fields for name, fields in self.performance.records
            if name == "playback.queue" and fields.get("utterance_id") == uid2
        ]
        self.assertTrue(queue_events)
        self.assertGreaterEqual(queue_events[-1]["seconds"], 0.04)
        self.assertGreaterEqual(self.events["metrics"][-1]["queue_wait_seconds"], 0.04)

        self.events.clear()
        self.performance.records.clear()
        chapter_id = controller.prepare("owner-ctx", 0, "fake", "Kapitel.", "fake:de")
        self._wait_chapter("owner-ctx", chapter_id, "ready")
        adapter_events = [fields for name, fields in self.performance.records if name == "adapter.fake"]
        self.assertTrue(any(fields["_context"] == chapter_id for fields in adapter_events),
                        f"prepare adapter event not correlated: {adapter_events}")
        context_ids = [uid for uid, _previous in self.performance.contexts]
        self.assertIn(uid2, context_ids)
        self.assertIn(chapter_id, context_ids)

    def test_worker_errors_do_not_leave_loading_state(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00B5)
        original_name = controller._models["fake"].pop("name")
        uid = controller.speak("fake", "Hallo.", "fake:de", 1.0)
        self._wait_for(
            lambda: controller.state() == "idle" and bool(self.events.get("errors")),
            4.0, "speak worker error recovery",
        )
        result = controller.audio_next(uid, 0, 0.1)
        self.assertTrue(result.get("done") or result.get("stale"))
        self.assertEqual(self.events.get("errors"), [self.events["errors"][0]])
        controller._models["fake"]["name"] = original_name
        self.events.clear()
        uid2 = controller.speak("fake", "Hallo.", "fake:de", 1.0)
        chunks2 = self._drain(controller, uid2)
        self._wait_done(controller)
        self.assertEqual(self.events.get("errors", []), [])
        self.assertGreaterEqual(len(self._speech_chunks(chunks2)), 1)

        failing = self._controller()
        failing._models["fake"].pop("name")
        chapter_id = failing.prepare("owner-fail", 0, "fake", "Hallo.", "fake:de")
        failed = self._wait_chapter("owner-fail", chapter_id, "failed")
        self.assertTrue(failed["error"])
        self._wait_for(lambda: failing.state() == "idle", 3.0, "prepare error idle")

    def test_live_and_replay_pcm_match_for_identical_deterministic_chunks(self) -> None:
        text = "Eins.\n\nZwei.\n\nDrei."
        pauses = {"sentence": 0, "line": 0, "paragraph": 100}
        self.factory.config.update(
            sample_rate=24000, chunk_frames=1200, chunks_per_call=2, base_fill=0x00C1,
        )
        live = self._controller()
        uid = live.speak("fake", text, "fake:de", 1.0, pauses_ms=pauses)
        live_chunks = self._drain(live, uid)
        self._wait_done(live)
        live_metrics = self.events["metrics"][-1]

        self.events.clear()
        prepare_controller = self._controller()
        chapter_id = prepare_controller.prepare("owner-pcm", 0, "fake", text, "fake:de")
        self._wait_chapter("owner-pcm", chapter_id, "ready")
        replay_uid = prepare_controller.replay("owner-pcm", chapter_id, 0, 1.0, pauses, "replay-pcm")
        replay_chunks = self._drain(prepare_controller, replay_uid)
        self._wait_done(prepare_controller)
        replay_metrics = self.events["metrics"][-1]

        def stream(chunks):
            return [(chunk["meta"], chunk["pcm"]) for chunk in chunks]

        self.assertEqual(stream(live_chunks), stream(replay_chunks))
        self.assertEqual(self._silence_lengths(live_chunks), [4800, 4800])
        self.assertAlmostEqual(live_metrics["speech_seconds"], replay_metrics["speech_seconds"], places=3)
        self.assertAlmostEqual(live_metrics["audio_seconds"], replay_metrics["audio_seconds"], places=3)


    def test_backend_exception_logs_redact_private_marker_but_ui_keeps_error(self) -> None:
        marker_speak = "PRIVATE_SPEAK_MARKER_4711"
        controller = self._controller()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x00D1,
            raise_stream=RuntimeError(marker_speak),
        )
        with self.assertLogs(level="DEBUG") as captured:
            uid = controller.speak("fake", "Hallo.", "fake:de", 1.0)
            self._drain(controller, uid)
            self._wait_done(controller)
        log_text = "\n".join(captured.output)
        self.assertNotIn(marker_speak, log_text)
        self.assertNotIn("Traceback (most recent call last)", log_text)
        self.assertIn("RuntimeError", log_text)
        self.assertIn("synthesize", log_text)
        self.assertTrue(any(marker_speak in message for message in self.events.get("errors", [])),
                        "UI error message must stay unchanged")

        marker_prepare = "PRIVATE_PREPARE_MARKER_9911"
        self.events.clear()
        self.factory.config.update(raise_stream=RuntimeError(marker_prepare))
        prepare_controller = self._controller()
        with self.assertLogs(level="DEBUG") as captured:
            chapter_id = prepare_controller.prepare("owner-log", 0, "fake", "Hallo.", "fake:de")
            failed = self._wait_chapter("owner-log", chapter_id, "failed")
        log_text = "\n".join(captured.output)
        self.assertNotIn(marker_prepare, log_text)
        self.assertNotIn("Traceback (most recent call last)", log_text)
        self.assertIn("RuntimeError", log_text)
        self.assertIn("prepare", log_text)
        self.assertIn(marker_prepare, failed["error"])

    # -- audit regressions: findings 4, 5, 6, 18 and integration points --------------
    def _ready_chapter(self, chapter_id: str = "ready-1", owner: str = "owner") -> str:
        pcm = pcm_bytes(0x0022, 2400)
        self.store.chapters[chapter_id] = {
            "chapter_id": chapter_id, "owner": owner, "origin": 0, "state": "ready",
            "identity": {"version": 1, "marker": "fake"},
            "spans": [("Hallo.", 0, 6)], "boundaries": [""],
            "segments": [[(pcm, 24000)]], "error": "", "deleted": False,
        }
        return chapter_id

    def test_paused_producer_with_abandoned_browser_ends_after_paused_grace(self):
        controller = self._controller()
        self.factory.config.update(
            chunk_frames=2400, chunks_per_call=2, chunk_delay=0.2, base_fill=0x21,
        )
        controller.PAUSED_GRACE_SECONDS = 0.25
        controller.CONSUMER_TIMEOUT_SECONDS = 0.2
        controller.CLIENT_FINISH_GRACE_SECONDS = 60.0
        controller.speak("fake", "Hallo Welt.", "fake:de", 1.0)
        self._wait_for(
            lambda: controller._feed is not None and controller._feed.buffered_seconds() > 0.05,
            3.0, "first chunk buffered",
        )
        controller.pause()
        self._wait_done(controller, timeout=2.5)
        self.assertEqual(controller.state(), "idle")
        self.assertTrue(self.events["metrics"][-1]["cancelled"])
        self.assertTrue(any("abgerufen" in message for message in self.events.get("errors", [])))

    def test_stop_then_restart_keeps_previous_model_load_cancelled(self):
        state: dict = {"outcome": None, "polls": 0}

        class PollingEngine(FakeEngine):
            def load(self, root, cancel=None):
                self.loads += 1
                if state["outcome"] is not None:
                    return
                deadline = time.monotonic() + 0.8
                while time.monotonic() < deadline:
                    state["polls"] += 1
                    if cancel is not None and cancel.is_set():
                        state["outcome"] = "cancelled"
                        raise RuntimeError("load cancelled")
                    time.sleep(0.01)
                state["outcome"] = "completed"

        with mock.patch.object(playback, "create_engine", side_effect=lambda model: PollingEngine(self.factory, model)):
            self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x41)
            controller = self._controller()
            controller.speak("fake", "Erster Text.", "fake:de", 1.0, utterance_id="first-text")
            self._wait_for(lambda: bool(self.factory.instances), 2.0, "first load start")
            time.sleep(0.05)
            controller.stop()
            self.assertTrue(controller._cancel.is_set())
            uid2 = controller.speak("fake", "Zweiter Text.", "fake:de", 1.0, utterance_id="second-text")
            self._wait_for(lambda: state["outcome"] is not None, 2.0, "first load outcome")
            self.assertEqual(state["outcome"], "cancelled")
            chunks = self._drain(controller, uid2)
            self._wait_done(controller)
            self.assertEqual([c["meta"]["text"] for c in self._speech_chunks(chunks)], ["Zweiter Text."])
            self.assertEqual([call["text"] for call in self._engine().calls], ["Zweiter Text."])
            self.assertEqual(self.events.get("errors", []), [])

    def test_speak_queue_bounded_and_superseded_pending_released(self):
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x61,
            load_gate=gate, load_entered=entered,
        )
        controller = self._controller()
        controller.speak("fake", "Start.", "fake:de", 1.0, utterance_id="q-start")
        self.assertTrue(entered.wait(3.0), "first load did not start")
        big = "Satz. " * 30000
        for i in range(60):
            text = big if i < 59 else "Letzter Text."
            controller.speak("fake", text, "fake:de", 1.0, utterance_id=f"q{i}")
        self.assertLessEqual(controller._commands.qsize(), 2)
        self.assertLessEqual(len(controller._live_cancels), 2)
        gate.set()
        chunks = self._drain(controller, "q59")
        self._wait_done(controller)
        self.assertEqual([c["meta"]["text"] for c in self._speech_chunks(chunks)], ["Letzter Text."])
        self.assertEqual([call["text"] for call in self._engine().calls], ["Letzter Text."])
        self.assertEqual(self.events.get("errors", []), [])

    def test_prepare_queue_bound_rejects_without_blocking(self):
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x62,
            load_gate=gate, load_entered=entered,
        )
        controller = self._controller()
        try:
            first = controller.prepare("owner", 0, "fake", "Erster.", "fake:de")
            self.assertTrue(entered.wait(3.0), "first prepare load did not start")
            accepted = [first]
            for index in range(controller.MAX_QUEUED_COMMANDS):
                accepted.append(controller.prepare("owner", 0, "fake", f"Text {index}.", "fake:de"))
            self.assertEqual(controller._commands.qsize(), controller.MAX_QUEUED_COMMANDS)
            created_before = len(self.store.chapters)
            with self.assertRaises(ValueError):
                controller.prepare("owner", 0, "fake", "Zu viel.", "fake:de")
            self.assertEqual(len(self.store.chapters), created_before)
            self.assertEqual(len(accepted), controller.MAX_QUEUED_COMMANDS + 1)
        finally:
            gate.set()

    def test_superseded_pending_replay_closes_handle_and_releases_pin(self):
        chapter_id = self._ready_chapter()
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x64,
            load_gate=gate, load_entered=entered,
        )
        controller = self._controller()
        controller.preload("fake")
        self.assertTrue(entered.wait(3.0), "preload did not start")
        controller.replay("owner", chapter_id, 0, 1.0, None, "rep-old")
        handle = self.store.handles[-1]
        self.assertEqual(self.store.pins.get(chapter_id), 1)
        uid = controller.speak("fake", "Neu.", "fake:de", 1.0, utterance_id="speak-new")
        self.assertTrue(handle.closed)
        self.assertEqual(self.store.pins.get(chapter_id, 0), 0)
        self.assertTrue(controller.audio_next("rep-old", 0, 0.05).get("stale"))
        gate.set()
        chunks = self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual([c["meta"]["text"] for c in self._speech_chunks(chunks)], ["Neu."])
        self.assertEqual([call["text"] for call in self._engine().calls], ["Neu."])

    def test_replay_cancel_during_and_after_verification(self):
        chapter_id = self._ready_chapter()
        controller = self._controller()
        cancel_event = threading.Event()
        self.store.on_open_replay = lambda passed: cancel_event.set()
        with self.assertRaises(ValueError):
            controller.replay("owner", chapter_id, 0, 1.0, None, "rep-cancel", cancel=cancel_event)
        self.assertIs(self.store.open_cancel_calls[-1], cancel_event)
        handle = self.store.handles[-1]
        self.assertTrue(handle.closed)
        self.assertEqual(self.store.pins.get(chapter_id, 0), 0)
        self.assertIsNone(controller._pending_utterance)
        self.assertEqual(controller._commands.qsize(), 0)
        self.assertEqual(self.factory.instances, [])

        opened = len(self.store.open_calls)
        preset = threading.Event()
        preset.set()
        with self.assertRaises(ValueError):
            controller.replay("owner", chapter_id, 0, 1.0, None, "rep-preset", cancel=preset)
        self.assertEqual(len(self.store.open_calls), opened)

        # Cancel racing in after verification but before the queued replay starts.
        self.store.on_open_replay = None
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x65,
            load_gate=gate, load_entered=entered,
        )
        controller2 = self._controller()
        controller2.preload("fake")
        self.assertTrue(entered.wait(3.0), "preload did not start")
        race_cancel = threading.Event()
        uid = controller2.replay("owner", chapter_id, 0, 1.0, None, "rep-race", cancel=race_cancel)
        race_handle = self.store.handles[-1]
        race_cancel.set()
        gate.set()
        self._wait_for(
            lambda: race_handle.closed and controller2._pending_utterance is None
            and controller2.state() == "idle",
            3.0, "cancelled replay cleanup",
        )
        self.assertNotIn("playing", self.events.get("states", []))
        self.assertEqual(self.store.pins.get(chapter_id, 0), 0)
        self.assertEqual(self._engine().calls, [])
        result = controller2.audio_next(uid, 0, 0.05)
        self.assertTrue(result.get("stale") or result.get("done"))

    def test_pause_inside_blocked_adapter_call_excluded_from_metrics(self):
        for gate_index in (0, 1):
            with self.subTest(gate_index=gate_index):
                self.events.clear()
                self.performance.records.clear()
                gate = threading.Event()
                entered = threading.Event()
                self.factory.config.update(
                    chunk_frames=2400, chunks_per_call=2, base_fill=0x71 + gate_index,
                    chunk_gates={gate_index: {"gate": gate, "entered": entered}},
                )
                controller = self._controller()
                uid = controller.speak("fake", "Hallo Welt.", "fake:de", 1.0)
                self.assertTrue(entered.wait(3.0), "adapter call did not block")
                controller.pause()
                time.sleep(0.5)
                controller.resume()
                gate.set()
                self._drain(controller, uid)
                self._wait_done(controller)
                segments = [
                    fields for name, fields in self.performance.events("playback.segment")
                    if fields.get("index") == 0
                ]
                self.assertEqual(len(segments), 1)
                event = segments[0]
                self.assertGreaterEqual(event["pause_wait_seconds"], 0.4)
                self.assertLess(event["active_seconds"], 0.35)
                self.assertLess(event["adapter_seconds"], 0.35)
                if gate_index == 0:
                    self.assertLess(event["first_output_seconds"], 0.35)
                else:
                    self.assertLess(event["stall_seconds"], 0.35)

    def test_live_pauses_use_boundary_after_per_segment_on_normalized_crlf(self):
        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=1, base_fill=0x44)
        calls: list = []

        def fake_boundary_after(value, spans, index):
            calls.append((value, list(spans), index))
            return ["sentence", "line", ""][index]

        text = "Erster Satz.\r\nZweiter Satz.\r\nDritter Satz."
        with mock.patch.object(segmentation, "boundary_after", side_effect=fake_boundary_after), \
                mock.patch.object(segmentation, "boundaries", side_effect=AssertionError("no precompute")):
            uid = controller.speak(
                "fake", text, "fake:de", 1.0, pauses_ms={"sentence": 100, "line": 200},
            )
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        self.assertEqual([c[2] for c in calls], [0, 1])
        self.assertEqual(calls[0][0], "Erster Satz.\nZweiter Satz.\nDritter Satz.")
        self.assertNotIn("\r", calls[0][0])
        self.assertEqual(len(calls[0][1]), 3)
        self.assertEqual(self._silence_lengths(chunks), [4800, 9600])

    def test_prepare_keeps_boundaries_scan_and_identity_call(self):
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x45)
        seen: list = []

        def fake_boundaries(text, spans):
            seen.append((text, list(spans)))
            return ["paragraph", ""]

        with mock.patch.object(segmentation, "boundaries", side_effect=fake_boundaries), \
                mock.patch.object(segmentation, "boundary_after", side_effect=AssertionError("prepare uses boundaries")):
            chapter_id = controller.prepare("owner", 0, "fake", "Eins.\r\n\r\nZwei.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "ready")
        self.assertTrue(seen)
        self.assertEqual(len(chapter["spans"]), 2)
        self.assertEqual(chapter["boundaries"], ["paragraph", ""])
        self.assertEqual(len(self.identity_calls), 1)

    def test_chapters_view_compatible_forwards_to_store(self):
        chapter_id = self._ready_chapter(owner="owner")
        controller = self._controller()
        model = {"id": "fake", "name": "Fake", "engine": "omnivoice"}
        self.assertTrue(controller.chapters.compatible("owner", chapter_id, model, "fake:de"))
        stored = self.store.compatible_calls[-1]
        self.assertEqual((stored[0], stored[1], stored[3]), ("owner", chapter_id, "fake:de"))
        self.assertEqual(stored[2], model)

    def test_prepare_emits_single_idle_after_cancel_cleanup(self):
        cancel_waiting = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=2, base_fill=0x63,
            wait_for_cancel_after_chunks=1, cancel_waiting=cancel_waiting,
        )
        controller = self._controller()
        holder: dict = {}
        idle_snapshots: list = []
        original = controller.callbacks.on_state

        def on_state(state):
            if state == "idle" and holder:
                chapter_id = holder["id"]
                entry = self.store.chapters.get(chapter_id)
                idle_snapshots.append((
                    chapter_id, entry["state"] if entry else None,
                    chapter_id in controller._prepare_jobs,
                ))
            original(state)

        controller.callbacks.on_state = on_state
        chapter_id = controller.prepare("owner", 0, "fake", "Eins. Zwei.", "fake:de")
        holder["id"] = chapter_id
        self.assertTrue(cancel_waiting.wait(3.0), "prepare did not reach cancel wait")
        controller.cancel_chapter("owner", chapter_id)
        self._wait_for(
            lambda: controller.state() == "idle" and chapter_id not in controller._prepare_jobs,
            3.0, "prepare cleanup",
        )
        self.assertEqual(len(idle_snapshots), 1)
        self.assertEqual(idle_snapshots[0][1], "cancelled")
        self.assertFalse(idle_snapshots[0][2])

    def test_preload_cancel_is_per_job(self):
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x46,
            load_gate=gate, load_entered=entered, raise_on_load_cancel=True,
        )
        controller = self._controller()
        controller.preload("fake")
        self.assertTrue(entered.wait(3.0), "preload did not start")
        first_event = controller._cancel
        controller.stop()
        self.assertTrue(first_event.is_set())
        gate.set()
        self._wait_for(lambda: controller.state() == "idle", 3.0, "cancelled preload idle")
        self.assertEqual(self.events.get("errors", []), [])
        # A fresh preload clears no active cancel event; it owns a new event.
        entered.clear()
        controller.preload("fake")
        self.assertFalse(controller._cancel.is_set())
        self._wait_for(lambda: controller.loaded_model_id() == "fake", 3.0, "fresh preload")

    def test_submit_transaction_survives_delayed_return_after_publish(self):
        self.factory.config.update(chunk_frames=480, chunks_per_call=2, base_fill=0x66)
        controller = self._controller()
        published = threading.Event()
        feed_created = threading.Event()
        release_put = threading.Event()
        result: dict = {}
        original_audio_feed = playback.AudioFeed

        def feed_factory(*args, **kwargs):
            feed = original_audio_feed(*args, **kwargs)
            feed_created.set()
            return feed

        original_put = controller._commands.put_replacing

        def delayed_put(item, replaced_kinds):
            ok, removed = original_put(item, replaced_kinds)
            published.set()
            # Hold the submit transaction after queue publish until the test asks it to return.
            release_put.wait(5.0)
            return ok, removed

        controller._commands.put_replacing = delayed_put

        def submit():
            result["uid"] = controller.speak(
                "fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="race-uid",
            )

        with mock.patch.object(playback, "AudioFeed", side_effect=feed_factory):
            thread = threading.Thread(target=submit, daemon=True)
            thread.start()
            published_ok = published.wait(2.0)
            # Old code let the worker create its feed here while the submitter still held
            # the transaction halfway through; the fixed worker waits at _submit_lock.
            feed_during_publish = feed_created.wait(0.15) if published_ok else False
            release_put.set()
            thread.join(timeout=2.0)
            self.assertTrue(published_ok, "queue publish not reached")
            self.assertFalse(feed_during_publish,
                             "worker created a feed before the submit transaction finished")
            self.assertFalse(thread.is_alive())
            self.assertEqual(result.get("uid"), "race-uid")
            chunks = self._drain(controller, "race-uid")
            self._wait_done(controller)
        self.assertEqual({c["meta"]["text"] for c in self._speech_chunks(chunks)}, {"Hallo Welt."})
        self.assertGreaterEqual(len(self._speech_chunks(chunks)), 2)
        self.assertEqual([call["text"] for call in self._engine().calls], ["Hallo Welt."])
        self.assertIsNone(controller._pending_utterance)
        self.assertIsNone(controller._feed)
        self.assertEqual(self.events.get("errors", []), [])

    def test_unload_overflow_returns_false_and_only_shutdown_is_forced(self):
        gate = threading.Event()
        entered = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x67,
            load_gate=gate, load_entered=entered,
        )
        controller = self._controller()
        try:
            controller.speak("fake", "Blockt.", "fake:de", 1.0, utterance_id="blocked")
            self.assertTrue(entered.wait(3.0), "blocking load did not start")
            for index in range(controller.MAX_QUEUED_COMMANDS):
                controller.prepare("owner", 0, "fake", f"Text {index}.", "fake:de")
            self.assertEqual(controller._commands.qsize(), controller.MAX_QUEUED_COMMANDS)
            self.assertFalse(controller.unload())
            self.assertFalse(controller.unload(wait=True))
            self.assertEqual(controller._commands.qsize(), controller.MAX_QUEUED_COMMANDS)
        finally:
            gate.set()
        started = time.monotonic()
        controller.shutdown()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(controller._thread.is_alive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
