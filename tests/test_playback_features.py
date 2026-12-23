"""Controller integration tests for playback features (steps 3-8) with deterministic fakes.

Run: python tests/test_playback_features.py
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import datetime
import io
import json
import math
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
import numpy as np
from types import SimpleNamespace
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import audio, chapter_store as real_chapter_store, playback, prepared_files, segmentation  # noqa: E402
from core.playback import PlaybackCallbacks, PlaybackController  # noqa: E402
from engines.base import AudioChunk, Voice  # noqa: E402


def pcm_bytes(value: int, frames: int) -> bytes:
    return value.to_bytes(2, "little", signed=True) * frames


def prepared_audio(store, file_id: str) -> bytes | None:
    info = store.resolve_audio(file_id)
    return None if info is None else info["path"].read_bytes()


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


_OMITTED = object()


class FakeChapterStore:
    def __init__(self) -> None:
        self.chapters: dict[str, dict] = {}
        self.created: list[tuple] = []
        self.begin_calls: list[tuple] = []
        self.finish_calls: list[str] = []
        self.finish_backends: list[tuple] = []
        self.fail_calls: list[tuple[str, str]] = []
        self.cancel_calls: list[tuple] = []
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
        self.pronunciation_file = root / "pronunciation.json"
        self.events: dict = {}
        self.performance = FakePerformance()
        self.store = FakeChapterStore()
        self.identity_calls: list[tuple] = []
        fake_store_module = SimpleNamespace(
            ChapterStore=lambda **kwargs: self.store,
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
            self._chapter_patch,
            mock.patch.object(playback.pronunciation, "PRONUNCIATION_FILE", self.pronunciation_file),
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

    def _use_real_chapter_store(self, root_name: str, **store_kwargs):
        holder: list[real_chapter_store.ChapterStore] = []

        def make_store(**kwargs):
            store = real_chapter_store.ChapterStore(
                root=Path(self._tmp.name) / root_name, **store_kwargs, **kwargs,
            )
            holder.append(store)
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
        return holder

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

    # -- validation ------------------------------------------------------------------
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
        self.assertEqual(metrics["silence_seconds"], 0.0)
        self.assertAlmostEqual(metrics["speech_seconds"], metrics["audio_seconds"], places=3)
        segment_events = self.performance.events("playback.segment")
        self.assertEqual(len(segment_events), 2)
        self.assertTrue(all("active_seconds" in fields for _n, fields in segment_events))
        self.assertTrue(any(name == "playback.utterance" for name, _ in self.performance.records))

    def test_live_speech_without_engine_audio_reports_error(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=0, base_fill=0x0081)
        uid = controller.speak(
            "fake", "Hallo. Welt.", "fake:de", 1.0, pauses_ms={"sentence": 100},
        )
        self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual(controller.state(), "idle")
        self.assertIn("Synthese lieferte keine Audiodaten.", self.events.get("errors", []))
        self.assertNotIn("Fertig vorgelesen.", self.events.get("status", []))
        result = controller.audio_next(uid, 0, 0.05)
        self.assertTrue(result.get("done") or result.get("stale"))

    def test_live_empty_audio_chunks_report_missing_audio_error(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=0, chunks_per_call=2, base_fill=0x0082)
        uid = controller.speak(
            "fake", "Hallo. Welt.", "fake:de", 1.0, pauses_ms={"sentence": 100},
        )
        self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual(controller.state(), "idle")
        self.assertIn("Synthese lieferte keine Audiodaten.", self.events.get("errors", []))
        self.assertNotIn("Fertig vorgelesen.", self.events.get("status", []))
        metrics = self.events["metrics"][-1]
        self.assertEqual(metrics["speech_seconds"], 0.0)
        self.assertGreater(metrics["silence_seconds"], 0.0)

    def test_live_cancel_before_audio_does_not_report_missing_audio_error(self) -> None:
        controller = self._controller()
        entered = threading.Event()
        gate = threading.Event()
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x0083,
            chunk_gates={0: {"entered": entered, "gate": gate}},
        )
        uid = controller.speak("fake", "Hallo.", "fake:de", 1.0)
        self.assertTrue(entered.wait(3.0), "engine never reached chunk gate")
        controller.stop()
        self._wait_done(controller)
        self.assertEqual(controller.state(), "idle")
        self.assertEqual(self.events.get("errors", []), [])
        self.assertIn("Wiedergabe gestoppt.", self.events.get("status", []))
        self.assertNotIn("Fertig vorgelesen.", self.events.get("status", []))
        self.assertTrue(self.events["metrics"][-1]["cancelled"])
        result = controller.audio_next(uid, 0, 0.05)
        self.assertTrue(result.get("done") or result.get("stale"))

    def test_live_audio_with_pauses_still_reports_success(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=1, base_fill=0x0084)
        uid = controller.speak(
            "fake", "Hallo. Welt.", "fake:de", 1.0, pauses_ms={"sentence": 100},
        )
        chunks = self._drain(controller, uid)
        self._wait_done(controller)
        self.assertEqual(controller.state(), "idle")
        self.assertEqual(self.events.get("errors", []), [])
        self.assertIn("Fertig vorgelesen.", self.events.get("status", []))
        self.assertEqual(self._silence_lengths(chunks), [4800])
        self.assertGreater(self.events["metrics"][-1]["speech_seconds"], 0.0)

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

    # -- chapter preparation ---------------------------------------------------------
    def test_prepare_stores_raw_chunks_and_writes_stored_wav(self) -> None:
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
        wav = prepared_audio(controller.prepared_files, entry["id"])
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
            with wave.open(io.BytesIO(prepared_audio(controller.prepared_files, entry["id"])), "rb") as reader:
                pcm = reader.readframes(reader.getnframes())
            results[speed] = (chapter, pcm, entry, self._engine())
        chapter1, pcm1, entry1, engine1 = results[1.0]
        chapter2, pcm2, entry2, engine2 = results[2.0]
        self.assertEqual(len(pcm1), 2 * 2 * 2400 * 2)
        self.assertLess(len(pcm2), len(pcm1))
        self.assertNotEqual(pcm2, pcm1)
        self.assertLess(entry2["duration_seconds"], entry1["duration_seconds"])
        # Raw chapter audio stays identical for any speed (speed is only in the stored WAV).
        self.assertEqual(chapter1["segments"], chapter2["segments"])
        self.assertEqual(
            chapter1["segments"][0], engine1.calls[0]["yielded"],
        )
        self.assertEqual(
            chapter2["segments"][0], engine2.calls[0]["yielded"],
        )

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
        with wave.open(io.BytesIO(prepared_audio(controller.prepared_files, entry["id"])), "rb") as reader:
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

    def test_prepare_splits_long_paragraph_before_synthesis(self) -> None:
        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=480, chunks_per_call=2, base_fill=0x00E6,
        )
        sentence = "Dies ist ein einzelner Satz mit mehreren Wörtern. "
        text = (sentence * 60).strip()
        self.assertGreater(len(text), segmentation.MAX_PARAGRAPH_CHARS * 2)
        self.assertEqual(len(segmentation.split_paragraph_spans(text)), 1)
        split_spans = segmentation.split_paragraph_spans(
            text, max_chars=segmentation.MAX_PARAGRAPH_CHARS,
        )
        self.assertGreater(len(split_spans), 1)
        self.assertTrue(all(len(span[0]) <= segmentation.MAX_PARAGRAPH_CHARS for span in split_spans))
        self.assertEqual(" ".join(span[0] for span in split_spans), " ".join(text.split()))
        self.assertEqual(split_spans[0][1], 0)
        self.assertEqual(split_spans[-1][2], len(text))

        chapter_id = controller.prepare("owner-long", {}, "fake", text, "fake:de")
        chapter = self._wait_chapter("owner-long", chapter_id, "ready")
        engine = self._engine()
        self.assertGreater(len(engine.calls), 1)
        self.assertEqual(len(engine.calls), len(chapter["spans"]))
        self.assertEqual([call["text"] for call in engine.calls],
                         [span[0] for span in chapter["spans"]])
        self.assertEqual(chapter["spans"], split_spans)
        self.assertEqual(chapter["boundaries"], segmentation.boundaries(text, split_spans))
        self.assertEqual(chapter["boundaries"][-1], "")
        for index, call in enumerate(engine.calls):
            self.assertEqual(chapter["segments"][index], call["yielded"])
        entry = controller.prepared_files.list()[0]
        wav = prepared_audio(controller.prepared_files, entry["id"])
        self.assertIsNotNone(wav)
        self.assertEqual(entry["size_bytes"], len(wav))
        expected = b"".join(
            audio.resample_pcm16(pcm, rate, audio.OUTPUT_RATE)
            for call in engine.calls for pcm, rate in call["yielded"]
        )
        with wave.open(io.BytesIO(wav), "rb") as reader:
            self.assertEqual(reader.getframerate(), audio.OUTPUT_RATE)
            self.assertEqual(reader.readframes(reader.getnframes()), expected)

    def test_prepare_streams_chunks_before_synthesis_finishes(self) -> None:
        holder = self._use_real_chapter_store("real-stream-incremental")
        gate = threading.Event()
        entered = threading.Event()
        self.addCleanup(gate.set)

        class GatedSecondParagraphEngine(FakeEngine):
            def synthesize_stream(self, text, voice, cancel, instruct="", **kwargs):
                if text == "Zwei.":
                    entered.set()
                    while not gate.is_set():
                        if cancel.is_set():
                            return
                        gate.wait(0.01)
                yield from super().synthesize_stream(text, voice, cancel, instruct, **kwargs)

        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=2400, chunks_per_call=1, base_fill=0x00E7,
        )
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        with mock.patch.object(
            playback, "create_engine",
            side_effect=lambda model: GatedSecondParagraphEngine(self.factory, model),
        ):
            chapter_id = controller.prepare(
                "owner-stream", {}, "fake", "Eins.\n\nZwei.", "fake:de",
            )
            try:
                self.assertTrue(entered.wait(4.0), "engine never reached second paragraph")
                store = holder[-1]
                listed = store.list("owner-stream")
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["state"], "rendering")
                self.assertEqual(listed[0]["segments"], 1)
                self.assertEqual(listed[0]["bytes"], 2400 * 2)
                self.assertEqual(store._chapters[chapter_id].pending, 1)
                self.assertEqual(list(store._root.rglob("*.pcm")), [])
                self.assertEqual(list(store._root.rglob("*.tmp")), [])
                self.assertEqual(list(store._root.rglob("manifest.json")), [])
                prepared_tmp = list(cache_dir.glob(".pending-*.tmp"))
                self.assertEqual(len(prepared_tmp), 1)
                # Segment-boundary flush makes the first paragraph visible mid-render.
                self.assertEqual(prepared_tmp[0].stat().st_size, 44 + 2400 * 2)
            finally:
                gate.set()
        self._wait_for(
            lambda: any(c["chapter_id"] == chapter_id and c["state"] == "ready"
                        for c in holder[-1].list("owner-stream")),
            5.0, "chapter ready",
        )
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(list(holder[-1]._root.rglob("*.pcm")), [])
        self.assertEqual(list(holder[-1]._root.rglob("*.tmp")), [])
        self.assertEqual(list(holder[-1]._root.rglob("manifest.json")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        wav = prepared_audio(controller.prepared_files, files[0]["id"])
        self.assertIsNotNone(wav)
        self.assertEqual(len(wav), 44 + 2 * 2400 * 2)

    def test_prepare_streaming_limit_mid_paragraph_cleans_up_and_closes_adapter(self) -> None:
        holder = self._use_real_chapter_store("real-stream-limit")
        closed = threading.Event()

        class TrackingEngine(FakeEngine):
            def synthesize_stream(self, text, voice, cancel, instruct="", **kwargs):
                try:
                    yield from super().synthesize_stream(text, voice, cancel, instruct, **kwargs)
                finally:
                    closed.set()

        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=2400, chunks_per_call=3, base_fill=0x00E8,
        )
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        with mock.patch.object(
            playback, "create_engine",
            side_effect=lambda model: TrackingEngine(self.factory, model),
        ), mock.patch.object(prepared_files, "MAX_PREPARED_AUDIO_BYTES", 6000):
            chapter_id = controller.prepare("owner-limit", {}, "fake", "Eins. Zwei.", "fake:de")
            self._wait_for(
                lambda: any(c["chapter_id"] == chapter_id and c["state"] == "failed"
                            for c in holder[-1].list("owner-limit")),
                5.0, "chapter failed",
            )
            self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
            failed = next(c for c in holder[-1].list("owner-limit")
                          if c["chapter_id"] == chapter_id)
            self.assertEqual(failed["error"], prepared_files.AUDIO_TOO_LONG_MESSAGE)
        self.assertTrue(closed.wait(3.0), "adapter iterator was not closed")
        self.assertEqual(list(holder[-1]._root.rglob("*.tmp")), [])
        self.assertEqual(list(holder[-1]._root.rglob("seg-*.pcm")), [])
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])
        self.assertEqual(controller.prepared_files.list(), [])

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
        self.assertEqual(files[0]["filename"], f"{datetime.now().strftime('%Y_%m_%d')}_123456.wav")

    def test_prepare_same_seed_prefix_and_repeated_seed_get_distinct_filenames(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00E5)
        first = controller.prepare(
            "owner-n", {}, "fake", "Erster.", "fake:de", generation={"seed": 1234000000},
        )
        self._wait_chapter("owner-n", first, "ready")
        second = controller.prepare(
            "owner-n", {}, "fake", "Zweiter.", "fake:de", generation={"seed": 1234999999},
        )
        self._wait_chapter("owner-n", second, "ready")
        third = controller.prepare(
            "owner-n", {}, "fake", "Dritter.", "fake:de", generation={"seed": 1234000000},
        )
        self._wait_chapter("owner-n", third, "ready")
        today = datetime.now().strftime("%Y_%m_%d")
        files = controller.prepared_files.list()
        self.assertEqual(
            [entry["filename"] for entry in files],
            [
                f"{today}_1234000000-2.wav",
                f"{today}_1234999999.wav",
                f"{today}_1234000000.wav",
            ],
        )
        self.assertEqual(len({entry["filename"] for entry in files}), 3)
        for entry in files:
            audio = prepared_audio(controller.prepared_files, entry["id"])
            self.assertIsNotNone(audio)
            self.assertEqual(len(audio), entry["size_bytes"])

    def test_prepared_file_survives_controller_shutdown_and_new_store_instance(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00E2)
        chapter_id = controller.prepare("owner", {}, "fake", "Bleibt erhalten.", "fake:de")
        self._wait_chapter("owner", chapter_id, "ready")
        files = controller.prepared_files.list()
        self.assertEqual(len(files), 1)
        file_id = files[0]["id"]
        audio = prepared_audio(controller.prepared_files, file_id)
        self.assertIsNotNone(audio)
        controller.shutdown()
        self._controllers.remove(controller)
        reopened = playback.prepared_files.PreparedFileStore()
        self.assertEqual(reopened.list(), files)
        self.assertEqual(prepared_audio(reopened, file_id), audio)

    def test_prepare_cancel_and_failure(self) -> None:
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

        # A ready preparation keeps its chapter and prepared file.
        self._engine().config = {"chunk_frames": 480, "chunks_per_call": 1, "base_fill": 0x00AB}
        ready_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
        self._wait_chapter("owner", ready_id, "ready")
        self._wait_for(lambda: ready_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(len(controller.prepared_files.list()), 1)
        remaining = controller.chapters.list("owner")
        self.assertEqual({entry["chapter_id"] for entry in remaining}, {chapter_id, ready_id})

        self._engine().config = {"raise_stream": RuntimeError("kaputt\nmit text")}
        fail_id = controller.prepare("owner", {}, "fake", "Geheimer Buchtext.", "fake:de")
        failed = self._wait_chapter("owner", fail_id, "failed")
        self._wait_for(lambda: fail_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(failed["error"], "kaputt mit text")
        self.assertNotIn("Geheimer", failed["error"])
        self.assertEqual(self.store.finish_calls, [ready_id])
        self.assertEqual(len(controller.prepared_files.list()), 1)

    def test_prepare_prepared_file_save_failure_marks_chapter_failed(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00AD)
        with mock.patch.object(
            controller.prepared_files, "open_writer", side_effect=OSError("disk full"),
        ):
            chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "failed")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "failed")
        self.assertTrue(chapter["error"])
        self.assertIn("gespeichert", chapter["error"])
        self.assertNotIn("disk full", chapter["error"])
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(self.store.fail_calls, [(chapter_id, chapter["error"])])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])

    def test_prepare_prepared_file_write_failure_removes_temp_and_fails(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00B2)
        with mock.patch.object(
            prepared_files.PreparedAudioWriter, "write_chunk", side_effect=OSError("disk full"),
        ):
            chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "failed")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "failed")
        self.assertIn("gespeichert", chapter["error"])
        self.assertNotIn("disk full", chapter["error"])
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])

    def test_prepare_rejects_oversized_text_before_queueing(self) -> None:
        controller = self._controller()
        huge = "A" * (prepared_files.MAX_PREPARED_TEXT_CHARS + 1)
        with self.assertRaises(ValueError) as ctx:
            controller.prepare("owner", {}, "fake", huge, "fake:de")
        self.assertEqual(str(ctx.exception), prepared_files.TEXT_TOO_LONG_MESSAGE)
        self.assertEqual(controller.prepared_files.list(), [])
        self.assertEqual(self.store.created, [])
        self.assertEqual(self.factory.instances, [])

    def test_prepare_streaming_writer_enforces_audio_ceiling_and_cleans_temp(self) -> None:
        controller = self._controller()
        self.factory.config.update(
            sample_rate=24000, chunk_frames=2400, chunks_per_call=1, base_fill=0x00B3,
        )
        with mock.patch.object(prepared_files, "MAX_PREPARED_AUDIO_BYTES", 1000):
            chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "failed")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "failed")
        self.assertEqual(chapter["error"], prepared_files.AUDIO_TOO_LONG_MESSAGE)
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])

    def test_prepare_corrupt_file_index_fails_chapter_and_preserves_index(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00AF)
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        cache_dir.mkdir(parents=True, exist_ok=True)
        index_path = cache_dir / "index.json"
        index_path.write_text("{kaputt", encoding="utf-8")
        chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
        chapter = self._wait_chapter("owner", chapter_id, "failed")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "failed")
        self.assertIn("beschädigt", chapter["error"])
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(index_path.read_text(encoding="utf-8"), "{kaputt")
        self.assertTrue(list(cache_dir.glob("index.json.corrupt-*")))
        self.assertEqual(list(cache_dir.glob("*.wav")), [])

    def test_prepare_finish_failure_removes_saved_prepared_file(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00B0)
        with mock.patch.object(self.store, "finish", side_effect=RuntimeError("finish kaputt")):
            chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "failed")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "failed")
        self.assertIn("finish kaputt", chapter["error"])
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(json.loads((cache_dir / "index.json").read_text(encoding="utf-8"))["files"], [])

    def test_prepare_cancel_during_save_removes_saved_prepared_file(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00B1)
        original_save = prepared_files.PreparedAudioWriter.save

        def save_then_cancel(writer):
            entry = original_save(writer)
            controller.cancel_chapter("owner", next(iter(self.store.chapters)))
            return entry

        with mock.patch.object(prepared_files.PreparedAudioWriter, "save", save_then_cancel):
            chapter_id = controller.prepare("owner", {}, "fake", "Eins.", "fake:de")
            chapter = self._wait_chapter("owner", chapter_id, "cancelled")
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        self.assertEqual(chapter["state"], "cancelled")
        self.assertEqual(self.store.finish_calls, [])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])

    def test_prepare_real_chapter_store_roundtrip(self) -> None:
        real_store_holder = self._use_real_chapter_store("real-store")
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
            chapter = next(
                c for c in real_store_holder[-1].list("owner-r") if c["chapter_id"] == chapter_id
            )
            self.assertEqual(chapter["state"], "ready")
            self.assertEqual(chapter["segments"], 2)
            self.assertEqual(len(controller.prepared_files.list()), 1)
        finally:
            for controller in self._controllers:
                controller.shutdown()
            self._controllers.clear()

    def test_prepare_zero_audio_fails_chapter_without_raw_files(self) -> None:
        holder = self._use_real_chapter_store("real-zero-audio")
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=0, base_fill=0x00A1)
        chapter_id = controller.prepare("owner-zero", {}, "fake", "Eins.", "fake:de")
        self._wait_for(
            lambda: any(c["chapter_id"] == chapter_id and c["state"] == "failed"
                        for c in holder[-1].list("owner-zero")),
            5.0, "chapter failed",
        )
        self._wait_for(lambda: chapter_id not in controller._prepare_jobs, 3.0, "prepare cleanup")
        failed = next(c for c in holder[-1].list("owner-zero") if c["chapter_id"] == chapter_id)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("keine Audiodaten", failed["error"])
        self.assertEqual(failed["segments"], 0)
        self.assertEqual(failed["bytes"], 0)
        self.assertEqual(list(holder[-1]._root.rglob("*.pcm")), [])
        self.assertEqual(list(holder[-1]._root.rglob("*.tmp")), [])
        self.assertEqual(controller.prepared_files.list(), [])
        cache_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertEqual(list(cache_dir.glob("*.wav")), [])
        self.assertEqual(list(cache_dir.glob(".pending-*")), [])

    def test_speak_owner_binding_enforced_for_next_and_finished(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00C1)
        owner, other = "a" * 32, "b" * 32
        uid = controller.speak(
            "fake", "Hallo.", "fake:de", 1.0, utterance_id="u-owned", owner=owner,
        )
        self.assertEqual(uid, "u-owned")
        self._wait_for(
            lambda: controller._feed is not None and controller._feed.buffered_seconds() > 0,
            3.0, "feed buffered",
        )
        denied = controller.audio_next("u-owned", 0, 0.05, owner=other)
        self.assertTrue(denied.get("denied"))
        self.assertNotIn("pcm", denied)
        self.assertFalse(controller.audio_finished("u-owned", owner=other))
        self.assertFalse(controller._feed.finished_event.is_set())
        self.assertTrue(controller.audio_next("u-owned", 0, 0.05, owner=None).get("denied"))
        self.assertFalse(controller.audio_finished("u-owned", owner=None))
        chunk = controller.audio_next("u-owned", 0, 1.0, owner=owner)
        self.assertNotIn("denied", chunk)
        self.assertEqual(chunk.get("seq"), 1)
        self.assertIn("pcm", chunk)
        self.assertTrue(controller.audio_finished("u-owned", owner=owner))
        self._wait_for(
            lambda: controller.state() == "idle" and controller._feed is None,
            4.0, "owned playback done",
        )

    def test_speak_owner_binding_applies_to_pending_utterance(self) -> None:
        controller = self._controller()
        gate = threading.Event()
        entered = threading.Event()
        self.addCleanup(gate.set)
        self.factory.config.update(
            chunk_frames=480, chunks_per_call=1, base_fill=0x00C2,
            load_gate=gate, load_entered=entered,
        )
        controller.preload("fake")
        self.assertTrue(entered.wait(3.0), "preload did not start")
        owner, other = "a" * 32, "b" * 32
        uid = controller.speak(
            "fake", "Hallo.", "fake:de", 1.0, utterance_id="u-pending", owner=owner,
        )
        self.assertTrue(controller.audio_next(uid, 0, 0.05, owner=other).get("denied"))
        self.assertTrue(controller.audio_next(uid, 0, 0.05, owner=None).get("denied"))
        pending = controller.audio_next(uid, 0, 0.05, owner=owner)
        self.assertTrue(pending.get("pending"))
        self.assertFalse(pending.get("denied"))
        gate.set()
        self._wait_for(lambda: controller._feed is not None, 4.0, "feed created")
        self.assertTrue(controller.audio_finished(uid, owner=owner))
        self._wait_for(
            lambda: controller.state() == "idle" and controller._feed is None,
            4.0, "pending playback done",
        )

    def test_audio_owner_check_allows_legacy_unowned_speak(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00C3)
        uid = controller.speak("fake", "Hallo.", "fake:de", 1.0, utterance_id="u-legacy")
        self._wait_for(
            lambda: controller._feed is not None and controller._feed.buffered_seconds() > 0,
            3.0, "legacy feed buffered",
        )
        self.assertEqual(controller._feed.owner, None)
        chunk = controller.audio_next(uid, 0, 1.0, owner="a" * 32)
        self.assertNotIn("denied", chunk)
        self.assertEqual(chunk.get("seq"), 1)
        self.assertTrue(controller.audio_finished(uid, owner="a" * 32))
        self._wait_for(
            lambda: controller.state() == "idle" and controller._feed is None,
            4.0, "legacy playback done",
        )

    def test_prepare_real_chapter_store_keeps_ready_and_prunes_terminal(self) -> None:
        holder = self._use_real_chapter_store("real-store-prune")
        try:
            controller = self._controller()
            self.factory.config.update(sample_rate=24000, chunk_frames=2400, chunks_per_call=1, base_fill=0x00AE)

            def wait_state(owner: str, chapter_id: str, state: str, message: str) -> None:
                self._wait_for(
                    lambda: any(c["chapter_id"] == chapter_id and c["state"] == state
                                for c in holder[-1].list(owner)),
                    5.0, message,
                )

            first = controller.prepare("owner-e", 0, "fake", "Eins.", "fake:de")
            wait_state("owner-e", first, "ready", "first ready")
            second = controller.prepare("owner-e", 0, "fake", "Zwei.", "fake:de")
            wait_state("owner-e", second, "ready", "second ready")
            self.assertEqual({c["chapter_id"] for c in holder[-1].list("owner-e")}, {first, second})

            self._engine().config.update(raise_stream=RuntimeError("kaputt"))
            failed_ids: list[str] = []
            for index in range(real_chapter_store.MAX_TERMINAL_CHAPTERS + 2):
                failing = controller.prepare("owner-e", 0, "fake", f"Fehler {index}.", "fake:de")
                wait_state("owner-e", failing, "failed", f"failed {index}")
                self._wait_for(lambda cid=failing: cid not in controller._prepare_jobs, 3.0, "prepare cleanup")
                failed_ids.append(failing)
            listed = holder[-1].list("owner-e")
            by_id = {c["chapter_id"]: c for c in listed}
            self.assertIn(first, by_id)
            self.assertIn(second, by_id)
            self.assertEqual(by_id[first]["state"], "ready")
            self.assertEqual(by_id[second]["state"], "ready")
            remaining_failed = [cid for cid in failed_ids if cid in by_id]
            self.assertEqual(len(remaining_failed), real_chapter_store.MAX_TERMINAL_CHAPTERS)
            self.assertTrue(set(remaining_failed).issubset(set(failed_ids)))
            self.assertEqual(list(holder[-1]._root.rglob("*.pcm")), [])
            self.assertEqual(list(holder[-1]._root.rglob("manifest.json")), [])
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
            self.pronunciation_file.write_text('{"entries": []}', encoding="utf-8")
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

    def test_dictionary_cache_reused_until_file_stamp_changes(self) -> None:
        path = self.pronunciation_file
        path.write_text(json.dumps({"entries": [
            {"id": "pron-1", "word": "Alpha", "replacement": "EINS", "case_sensitive": True},
        ]}), encoding="utf-8")
        original_compile = playback.pronunciation.compile_dictionary
        with mock.patch.object(playback.pronunciation, "list_entries",
                               wraps=playback.pronunciation.list_entries) as list_mock, \
                mock.patch.object(playback.pronunciation, "compile_dictionary",
                                  wraps=original_compile) as compile_mock:
            first, _seconds = playback._snapshot_dictionary()
            second, _seconds = playback._snapshot_dictionary()
            self.assertIs(first, second)
            self.assertEqual(first.apply("Alpha."), "EINS.")
            self.assertEqual(compile_mock.call_count, 1)
            self.assertEqual(list_mock.call_count, 1)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"entries": [
                {"id": "pron-2", "word": "Alpha", "replacement": "ZWEI", "case_sensitive": True},
                {"id": "pron-3", "word": "Beta", "replacement": "DREI", "case_sensitive": True},
            ]}), encoding="utf-8")
            os.replace(tmp, path)
            third, _seconds = playback._snapshot_dictionary()
            self.assertEqual(third.apply("Alpha. Beta."), "ZWEI. DREI.")
            self.assertEqual(compile_mock.call_count, 2)
            self.assertEqual(list_mock.call_count, 2)
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            fourth, _seconds = playback._snapshot_dictionary()
            self.assertIsNot(third, fourth)
            self.assertEqual(fourth.apply("Alpha."), "ZWEI.")
            self.assertEqual(compile_mock.call_count, 3)
            self.assertEqual(list_mock.call_count, 3)

    def test_dictionary_cache_handles_corrupt_and_missing_registry(self) -> None:
        path = self.pronunciation_file
        empty_a, _seconds = playback._snapshot_dictionary()
        self.assertEqual(empty_a.apply("Alpha."), "Alpha.")
        path.write_text("{ kaputt", encoding="utf-8")
        with self.assertLogs(level="WARNING") as logs:
            empty_b, _seconds = playback._snapshot_dictionary()
        self.assertEqual(empty_b.apply("Alpha."), "Alpha.")
        self.assertIn("Aussprache-Wörterbuch nicht lesbar", "\n".join(logs.output))
        with mock.patch.object(playback.pronunciation, "compile_dictionary",
                               wraps=playback.pronunciation.compile_dictionary) as compile_mock:
            empty_c, _seconds = playback._snapshot_dictionary()
            self.assertIs(empty_b, empty_c)
            self.assertEqual(compile_mock.call_count, 0)
        path.write_text(json.dumps({"entries": [
            {"id": "pron-fix", "word": "Alpha", "replacement": "EINS", "case_sensitive": True},
        ]}), encoding="utf-8")
        fixed, _seconds = playback._snapshot_dictionary()
        self.assertEqual(fixed.apply("Alpha."), "EINS.")
        path.unlink()
        gone, _seconds = playback._snapshot_dictionary()
        self.assertEqual(gone.apply("Alpha."), "Alpha.")

    def test_dictionary_compile_not_respent_per_speak_and_prepare(self) -> None:
        self.pronunciation_file.write_text(json.dumps({"entries": [
            {"id": "pron-speak", "word": "Alpha", "replacement": "EINS", "case_sensitive": True},
        ]}), encoding="utf-8")
        original_compile = playback.pronunciation.compile_dictionary
        controller = self._controller()
        self.factory.config.update(chunk_frames=480, chunks_per_call=1, base_fill=0x00C7)
        with mock.patch.object(playback.pronunciation, "compile_dictionary",
                               wraps=original_compile) as compile_mock:
            for _ in range(2):
                self.events.clear()
                uid = controller.speak("fake", "Alpha.", "fake:de", 1.0)
                self._drain(controller, uid)
                self._wait_done(controller)
            chapter_id = controller.prepare("owner-cache", 0, "fake", "Alpha.", "fake:de")
            self._wait_chapter("owner-cache", chapter_id, "ready")
            self.assertEqual(compile_mock.call_count, 1)
        calls = [call["text"] for call in self._engine().calls]
        self.assertEqual(calls, ["EINS.", "EINS.", "EINS."])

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

    def test_live_sentence_pauses_after_exclamation_and_question(self) -> None:
        controller = self._controller()
        self.factory.config.update(chunk_frames=1200, chunks_per_call=1, base_fill=0x0046)
        text = "Hallo! Wie geht es? Gut."
        with mock.patch.object(segmentation, "boundaries", side_effect=AssertionError("no precompute")):
            uid = controller.speak(
                "fake", text, "fake:de", 1.0, pauses_ms={"sentence": 100},
            )
            chunks = self._drain(controller, uid)
            self._wait_done(controller)
        self.assertEqual(len(self._engine().calls), 3)
        self.assertEqual(self._silence_lengths(chunks), [4800, 4800])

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


class WsolaVectorizationTests(unittest.TestCase):
    @staticmethod
    def _reference_best_candidate(stretcher, lo: int, hi: int, nominal: int) -> int:
        """The original per-candidate Python loop, kept as the semantic reference."""
        if stretcher._tail is None or hi <= lo:
            return min(max(nominal, lo), hi)
        target = stretcher._tail
        hop = stretcher.hop
        target_norm = float(np.sqrt(np.dot(target, target))) + 1e-9
        search = float(max(1, stretcher.search))
        best_candidate = min(max(nominal, lo), hi)
        best_score = -np.inf
        for candidate in range(lo, hi + 1):
            segment = stretcher._buf[candidate: candidate + hop]
            denom = float(np.sqrt(np.dot(segment, segment))) * target_norm + 1e-9
            correlation = float(np.dot(segment, target)) / denom
            distance = (candidate - nominal) / search
            score = correlation - 0.15 * distance * distance
            if score > best_score:
                best_score = score
                best_candidate = candidate
        return best_candidate

    @staticmethod
    def _run(pcm: bytes, speed: float, step: int = 9600) -> bytes:
        stretcher = audio.StreamingTimeStretcher(24000, speed)
        pieces = [stretcher.feed(pcm[pos: pos + step]) for pos in range(0, len(pcm), step)]
        pieces.append(stretcher.flush())
        return b"".join(pieces)

    @staticmethod
    def _pcm(seconds: float, freq: float = 330.0, noise: float = 0.1, seed: int = 7) -> bytes:
        t = np.arange(int(round(seconds * 24000))) / 24000.0
        samples = 0.3 * np.sin(2 * np.pi * freq * t)
        if noise:
            samples = samples + noise * np.random.default_rng(seed).standard_normal(t.size)
        return np.clip(np.rint(samples * 32768), -32768, 32767).astype("<i2").tobytes()

    def test_best_candidate_matches_reference_loop(self) -> None:
        rng = np.random.default_rng(1234)
        buffers = [
            rng.standard_normal(4000).astype(np.float32),
            (0.4 * np.sin(2 * np.pi * 330 * np.arange(4000) / 24000.0)).astype(np.float32),
            np.zeros(4000, dtype=np.float32),
            np.ones(4000, dtype=np.float32),
        ]
        for search in (192, 32, 0):
            for buffer in buffers:
                stretcher = audio.StreamingTimeStretcher(24000, 1.1)
                stretcher._buf = buffer.copy()
                stretcher.search = search
                stretcher._tail = buffer[300:300 + stretcher.hop].copy()
                for nominal in (500, 777, 1500, 2000):
                    lo = max(0, nominal - 192)
                    hi = min(len(buffer) - stretcher.frame, nominal + 192)
                    expected = self._reference_best_candidate(stretcher, lo, hi, nominal)
                    actual = stretcher._best_candidate(lo, hi, nominal)
                    self.assertEqual(
                        actual, expected,
                        msg=f"search={search} nominal={nominal} buffer={buffer[:4].tolist()}",
                    )

    def test_best_candidate_edge_cases_and_nominal_preference(self) -> None:
        stretcher = audio.StreamingTimeStretcher(24000, 1.1)
        stretcher._buf = np.ones(4000, dtype=np.float32)
        stretcher._tail = None
        self.assertEqual(stretcher._best_candidate(100, 500, 999), 500)
        self.assertEqual(stretcher._best_candidate(100, 500, 10), 100)
        stretcher._tail = np.ones(stretcher.hop, dtype=np.float32)
        self.assertEqual(stretcher._best_candidate(100, 100, 10), 100)
        self.assertEqual(stretcher._best_candidate(500, 100, 300), 100)
        # Equal matches everywhere: the candidate nearest the nominal position must win.
        self.assertEqual(stretcher._best_candidate(100, 500, 300), 300)
        self.assertEqual(stretcher._best_candidate(100, 500, 900), 500)

    def test_streaming_chunk_boundaries_and_quality(self) -> None:
        pcm = self._pcm(1.5, noise=0.0, seed=7)
        outputs = [self._run(pcm, 1.5, step) for step in (200, 4096, 48000)]
        self.assertTrue(all(out == outputs[0] for out in outputs))
        samples = np.frombuffer(outputs[0], dtype="<i2").astype(np.float32)
        self.assertAlmostEqual(len(samples) / 24000.0, 1.5 / 1.5, delta=0.06)
        crossings = np.sum((samples[:-1] <= 0) & (samples[1:] > 0))
        self.assertAlmostEqual(crossings / (len(samples) / 24000.0), 330.0, delta=12.0)

        empty = audio.StreamingTimeStretcher(24000, 1.5)
        self.assertEqual(empty.feed(b""), b"")
        self.assertIsInstance(empty.flush(), bytes)
        self.assertEqual(empty.flush(), b"")
        tiny = audio.StreamingTimeStretcher(24000, 1.5)
        self.assertIsInstance(tiny.feed(pcm[:200]), bytes)
        self.assertIsInstance(tiny.flush(), bytes)

    def test_vectorized_wsola_is_much_faster_than_legacy_loop(self) -> None:
        pcm = self._pcm(10.0, freq=330.0, noise=0.0, seed=11)
        original = audio.StreamingTimeStretcher._best_candidate
        audio.StreamingTimeStretcher._best_candidate = self._reference_best_candidate
        try:
            started = time.perf_counter()
            legacy_out = self._run(pcm, 1.1)
            legacy_seconds = time.perf_counter() - started
        finally:
            audio.StreamingTimeStretcher._best_candidate = original
        started = time.perf_counter()
        new_out = self._run(pcm, 1.1)
        new_seconds = time.perf_counter() - started

        self.assertEqual(len(new_out), len(legacy_out))
        # Generous margin: the loop takes ~20x longer on the reference machine.
        self.assertLess(new_seconds, legacy_seconds * 0.6,
                        f"new={new_seconds:.4f}s legacy={legacy_seconds:.4f}s")
        new_samples = np.frombuffer(new_out, dtype="<i2").astype(np.float32)
        legacy_samples = np.frombuffer(legacy_out, dtype="<i2").astype(np.float32)
        self.assertLess(float(np.mean(np.abs(new_samples - legacy_samples))) / 32768.0, 0.01)
        self.assertAlmostEqual(len(new_out) / 2 / 24000.0, 10.0 / 1.1, delta=0.06)
        crossings = np.sum((new_samples[:-1] <= 0) & (new_samples[1:] > 0))
        self.assertAlmostEqual(crossings / (len(new_samples) / 24000.0), 330.0, delta=12.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
