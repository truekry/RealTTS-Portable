"""Self-tests for the session chapter store (no network, no engines).

Run: python tests/test_chapter_store.py
"""

from __future__ import annotations

import builtins
import contextlib
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from datetime import datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import chapter_store, paths, prepared_files  # noqa: E402
from core.chapter_store import ChapterStore, take_identity  # noqa: E402
from core.prepared_files import PreparedFileStore  # noqa: E402


def pcm(frames: int, fill: int = 0x11) -> bytes:
    return bytes([fill & 0xFF]) * (frames * 2)


def sample_spans() -> tuple[list[tuple[str, int, int]], list[str]]:
    text = "😀 Erster Satz. Zweiter Satz!\nDritter Absatz."
    first = "😀 Erster Satz."
    second = "Zweiter Satz!"
    third = "Dritter Absatz."
    second_start = text.index(second)
    third_start = text.index(third)
    spans = [
        (first, 0, len(first)),
        (second, second_start, second_start + len(second)),
        (third, third_start, len(text)),
    ]
    boundaries = ["sentence", "line", "paragraph"]
    return spans, boundaries


class _Clock:
    def __init__(self) -> None:
        self.value = 0

    def __call__(self) -> float:
        self.value += 1
        return float(self.value)


class ChapterStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = ChapterStore(root=self.root)
        self.owner = "owner-a-token"
        self.other = "owner-b-token"
        self._extra_stores: list[ChapterStore] = []

    def tearDown(self) -> None:
        for store in self._extra_stores:
            store.shutdown()
        self.store.shutdown()
        self._tmp.cleanup()

    def _new_store(self, name: str, **kwargs) -> ChapterStore:
        store = ChapterStore(root=self.root / name, **kwargs)
        self._extra_stores.append(store)
        return store

    @staticmethod
    def _chapter(store: ChapterStore, owner: str, origin=None, spans=None, boundaries=None):
        origin = {"document": "doc-1", "base": 0} if origin is None else origin
        default_spans, default_boundaries = sample_spans()
        spans = default_spans if spans is None else spans
        boundaries = default_boundaries if boundaries is None else boundaries
        chapter_id = store.create(owner, origin)
        store.begin(chapter_id, {"version": 1, "text": "sha256:abc"}, spans, boundaries)
        return chapter_id, spans, boundaries

    def _ready(self, owner=None, origin=None, spans=None, boundaries=None):
        owner = self.owner if owner is None else owner
        chapter_id, spans, boundaries = self._chapter(self.store, owner, origin, spans, boundaries)
        self.store.append(chapter_id, 0, [(pcm(100, 0x11), 24000), (pcm(50, 0x22), 24000)])
        self.store.append(chapter_id, 1, [(pcm(75, 0x33), 16000)])
        self.store.append(chapter_id, 2, [(pcm(40, 0x44), 24000), (pcm(60, 0x55), 48000)])
        self.store.finish(chapter_id)
        return chapter_id, spans, boundaries

    @staticmethod
    def _make_ready(store: ChapterStore, owner: str, payload: list[tuple[bytes, int]],
                    origin=0) -> str:
        spans = [("x", 0, 1)]
        chapter_id = store.create(owner, origin)
        store.begin(chapter_id, {"v": 1}, spans, ["sentence"])
        store.append(chapter_id, 0, payload)
        store.finish(chapter_id)
        return chapter_id

    @staticmethod
    def _chapter_dir(store: ChapterStore, chapter_id: str) -> Path:
        return store._chapters[chapter_id].dir

    def _all_files(self, base=None) -> list[Path]:
        base = self.root if base is None else base
        return [
            path for path in base.rglob("*")
            if path.is_file() and path.name != "session.lock"
        ]

    # -- create / list ---------------------------------------------------------------
    def test_default_constructor_creates_and_removes_session(self) -> None:
        default_store = ChapterStore()
        root = default_store._root
        try:
            self.assertEqual(default_store.max_total_bytes, 4 * 1024 ** 3)
            self.assertEqual(default_store.min_free_bytes, 512 * 1024 ** 2)
            self.assertEqual(chapter_store.DEFAULT_MAX_TOTAL_BYTES, 4 * 1024 ** 3)
            self.assertEqual(chapter_store.DEFAULT_MIN_FREE_BYTES, 512 * 1024 ** 2)
            chapter_id = default_store.create(self.owner, 0)
            self.assertEqual(default_store.list(self.owner)[0]["chapter_id"], chapter_id)
        finally:
            default_store.shutdown()
        self.assertFalse(root.exists())
        disabled = ChapterStore(
            root=self.root / "no-limits", max_total_bytes=None, min_free_bytes=0,
        )
        try:
            self.assertIsNone(disabled.max_total_bytes)
            self.assertEqual(disabled.min_free_bytes, 0)
        finally:
            disabled.shutdown()

    def test_create_list_fields_and_owner_isolation(self) -> None:
        chapter_id = self.store.create(self.owner, {"document": "doc-7", "base": 12})
        self.assertIsInstance(chapter_id, str)
        listing = self.store.list(self.owner)
        self.assertEqual(len(listing), 1)
        item = listing[0]
        self.assertEqual(
            set(item),
            {"chapter_id", "state", "segments", "seconds", "bytes", "origin", "starts", "error"},
        )
        self.assertEqual(item["chapter_id"], chapter_id)
        self.assertEqual(item["state"], "queued")
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["seconds"], 0.0)
        self.assertEqual(item["bytes"], 0)
        self.assertEqual(item["origin"], {"document": "doc-7", "base": 12})
        self.assertEqual(item["starts"], [])
        self.assertEqual(item["error"], "")
        self.assertEqual(self.store.list(self.other), [])

    def test_create_and_list_validate_inputs(self) -> None:
        for bad_owner in ("", "   ", None, 123, ["a"]):
            with self.assertRaises(ValueError):
                self.store.create(bad_owner, 0)
            with self.assertRaises(ValueError):
                self.store.list(bad_owner)
        with self.assertRaises(ValueError):
            self.store.create(self.owner, {"bad": object()})
        with self.assertRaises(ValueError):
            self.store.create(self.owner, float("nan"))

    # -- begin -----------------------------------------------------------------------
    def test_begin_sets_rendering_and_python_codepoint_starts(self) -> None:
        chapter_id, spans, _boundaries = self._chapter(self.store, self.owner)
        # Emoji is one Python code point; offsets are not UTF-16 or UTF-8 byte offsets.
        self.assertEqual(spans[1][1], 15)
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["starts"], [span[1] for span in spans])
        self.assertEqual(item["segments"], 0)

    def test_begin_accepts_span_shapes_and_immutable_identity(self) -> None:
        for spans in (
            [("Hallo", 0, 5), ("Welt", 6, 10)],
            [(0, 5), (6, 10)],
            [{"start": 2, "end": 5, "text": "Hallo"}, {"start": 8, "end": 9, "text": "x"}],
        ):
            chapter_id = self.store.create(self.owner, 0)
            identity = MappingProxyType({"version": 1})
            self.store.begin(chapter_id, identity, spans, ["sentence", "line"])
            starts = next(i for i in self.store.list(self.owner) if i["chapter_id"] == chapter_id)["starts"]
            self.assertEqual(
                starts,
                [span["start"] if isinstance(span, dict) else (span[1] if len(span) == 3 else span[0]) for span in spans],
            )

    def test_begin_validation_and_rollback(self) -> None:
        chapter_id = self.store.create(self.owner, 0)
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        bad_calls = [
            ([("x", 0, 1)], spans, ["a", "b"]),
            ({"x": object()}, spans, ["a", "b"]),
            ({}, [], ["a", "b"]),
            ({}, "nicht liste", ["a", "b"]),
            ({}, spans, ["a"]),
            ({}, spans, ["a", 2]),
        ]
        for identity, spans_arg, boundaries_arg in bad_calls:
            with self.assertRaises(ValueError, msg=repr((identity, spans_arg, boundaries_arg))):
                self.store.begin(chapter_id, identity, spans_arg, boundaries_arg)
            self.assertEqual(self.store.list(self.owner)[0]["state"], "queued")
        for spans_arg in (
            [("text",)], [("text", -1, 3)], [("text", True, 3)],
            [("text", 0, 3, 4)], [{"end": 3}], ["bad"],
        ):
            with self.assertRaises(ValueError, msg=repr(spans_arg)):
                self.store.begin(chapter_id, {}, spans_arg, ["a"])
            self.assertEqual(self.store.list(self.owner)[0]["state"], "queued")
        with self.assertRaises(ValueError):
            self.store.begin("unbekannt", {}, spans, ["a", "b"])
        with self.assertRaises(ValueError):
            self.store.begin(123, {}, spans, ["a", "b"])
        with self.assertRaises(ValueError):
            self.store.begin("", {}, spans, ["a", "b"])
        self.store.begin(chapter_id, {"k": "v"}, spans, ["sentence", "line"])
        with self.assertRaises(ValueError):
            self.store.begin(chapter_id, {}, spans, ["sentence", "line"])
        self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")

    # -- append / finish -------------------------------------------------------------
    def test_append_records_chunks_seconds_bytes_and_finish_ready(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")
        self.store.append(chapter_id, 0, [(pcm(100, 0x11), 24000), (pcm(50, 0x22), 24000)])
        self.store.append(chapter_id, 1, [(pcm(75, 0x33), 16000)])
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 2)
        expected_seconds = (100 + 50) / 24000 + 75 / 16000
        self.assertAlmostEqual(item["seconds"], expected_seconds, places=9)
        self.assertEqual(item["bytes"], (150 + 75) * 2)
        self.store.finish(chapter_id)
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "ready")
        self.assertEqual(item["error"], "")
        self.assertEqual(item["starts"], [span[1] for span in spans])
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 2, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)

    def test_finish_requires_all_spans_as_segments(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 2, [(pcm(10), 24000)])
        self.store.append(chapter_id, 1, [(pcm(30), 24000)])
        self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "ready")

    def test_append_requires_rendering_and_contiguous_index(self) -> None:
        queued = self.store.create(self.owner, 0)
        with self.assertRaises(ValueError):
            self.store.append(queued, 0, [(pcm(10), 24000)])
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        for bad_index in (1, -1, True, "0", 0.0, None):
            with self.assertRaises(ValueError):
                self.store.append(chapter_id, bad_index, [(pcm(10), 24000)])
        self.store.append(chapter_id, 0, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 0, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 2, [(pcm(10), 24000)])

    def test_append_rejects_invalid_chunks_without_publishing(self) -> None:
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        bad_chunk_lists = [
            [(b"\x01", 24000)],
            [(pcm(10), 0)],
            [(pcm(10), -24000)],
            [(pcm(10), True)],
            [(pcm(10), "24000")],
            [("kein bytes", 24000)],
            [(memoryview(pcm(10)), 24000), (b"\x00", 24000)],
            [(pcm(10), 24000, "extra")],
            [("only-one",)],
            [None],
            [(b"", 24000)],
            [],
            iter(()),
        ]
        for chunks in bad_chunk_lists:
            with self.assertRaises(ValueError, msg=repr(chunks)):
                self.store.append(chapter_id, 1, chunks)
            item = self.store.list(self.owner)[0]
            self.assertEqual(item["segments"], 1)
            self.assertEqual(item["bytes"], 40)
        for chunks in (None, 123, pcm(10)):
            with self.assertRaises(ValueError):
                self.store.append(chapter_id, 1, chunks)
        self.assertEqual(self.store.list(self.owner)[0]["segments"], 1)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.store.append(chapter_id, 1, [(memoryview(pcm(30)), 24000)])
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["segments"], 2)
        self.assertEqual(item["bytes"], 40 + 60)

    def test_append_is_atomic_when_iterable_fails(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        self.store.append(chapter_id, 0, [(pcm(40), 24000)])

        def broken():
            yield pcm(20), 24000
            raise RuntimeError("Generator kaputt")

        with self.assertRaises(RuntimeError):
            self.store.append(chapter_id, 1, broken())
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 1)
        self.assertEqual(item["bytes"], 80)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual([p.name for p in self.root.rglob("seg-*.pcm")], ["seg-000000.pcm"])
        self.store.append(chapter_id, 1, [(pcm(20), 24000)])
        self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "ready")

    def test_append_does_not_hold_lock_while_iterator_blocks(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def chunks():
            yield pcm(10), 24000
            started.set()
            release.wait(5.0)
            yield pcm(10), 24000

        def worker() -> None:
            try:
                self.store.append(chapter_id, 0, chunks())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(started.wait(2.0))
            begin = time.monotonic()
            listing = self.store.list(self.owner)
            self.assertLess(time.monotonic() - begin, 1.0)
            self.assertEqual(listing[0]["state"], "rendering")
            self.assertEqual(listing[0]["segments"], 0)
            begin = time.monotonic()
            with self.assertRaises(ValueError):
                self.store.append(chapter_id, 0, [(pcm(10), 24000)])
            with self.assertRaises(ValueError):
                self.store.finish(chapter_id)
            self.store.cancel(self.owner, chapter_id)
            self.assertLess(time.monotonic() - begin, 1.0)
            cancelled = self.store.list(self.owner)[0]
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertEqual(cancelled["segments"], 0)
        finally:
            release.set()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual(self.store.list(self.owner)[0]["state"], "cancelled")

    def test_delete_during_blocked_append_cleans_up(self) -> None:
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def chunks():
            yield pcm(10), 24000
            started.set()
            release.wait(5.0)
            yield pcm(10), 24000

        def worker() -> None:
            try:
                self.store.append(chapter_id, 0, chunks())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(started.wait(2.0))
            begin = time.monotonic()
            self.store.delete(self.owner, chapter_id)
            self.assertLess(time.monotonic() - begin, 1.0)
            self.assertEqual(self.store.list(self.owner), [])
        finally:
            release.set()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    # -- manifest --------------------------------------------------------------------
    def test_manifest_written_at_finish_and_no_rewrite_on_append(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        manifest_path = self._chapter_dir(self.store, chapter_id) / "manifest.json"
        after_begin = manifest_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(after_begin)["segments"], [])
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), after_begin)
        self.store.append(chapter_id, 1, [(pcm(30), 24000)])
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), after_begin)
        with mock.patch.object(self.store, "_write_manifest", wraps=self.store._write_manifest) as spy:
            self.store.finish(chapter_id)
            self.assertEqual(spy.call_count, 1)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "ready")
        self.assertEqual(len(manifest["segments"]), len(spans))
        self.assertEqual(len(manifest["starts"]), len(spans))
        self.assertEqual(manifest["starts"], [0, 6])

    def test_manifest_corruption_detected_before_replay(self) -> None:
        chapter_id, _spans, _ = self._ready()
        manifest_path = self._chapter_dir(self.store, chapter_id) / "manifest.json"
        original = manifest_path.read_text(encoding="utf-8")
        cases = []

        data = json.loads(original)
        data["segments"][0]["sha256"] = "0" * 64
        cases.append(json.dumps(data))
        data = json.loads(original)
        data["segments"][0]["bytes"] += 2
        cases.append(json.dumps(data))
        data = json.loads(original)
        data["starts"] = [1, 2, 3]
        cases.append(json.dumps(data))
        data = json.loads(original)
        data["segments"] = data["segments"][:2]
        cases.append(json.dumps(data))
        data = json.loads(original)
        data["state"] = "rendering"
        cases.append(json.dumps(data))
        cases.append("{kaputt")
        for content in cases:
            manifest_path.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.store.open_replay(self.owner, chapter_id, 0)
        manifest_path.unlink()
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)
        manifest_path.write_text(original, encoding="utf-8")
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        replay.close()

    def test_manifest_must_match_ram_spans(self) -> None:
        chapter_id, _spans, _ = self._ready()
        self.store._chapters[chapter_id].spans.pop()
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)

    # -- fail / cancel / delete ------------------------------------------------------
    def test_fail_sanitizes_error_releases_raw_data_and_blocks_replay(self) -> None:
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        raw = "Fehler\tim\nSchritt\r" + "x" * 800 + "\x00\x7f"
        self.store.fail(chapter_id, raw)
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["bytes"], 0)
        self.assertEqual(item["seconds"], 0.0)
        self.assertLessEqual(len(item["error"]), 400)
        self.assertTrue(item["error"].startswith("Fehler im Schritt"))
        for ch in ("\n", "\r", "\t", "\x00", "\x7f"):
            self.assertNotIn(ch, item["error"])
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 1, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        with self.assertRaises(ValueError):
            self.store.fail(chapter_id, "nochmal")

        queued = self.store.create(self.owner, 0)
        self.store.fail(queued, ValueError("kaputt"))
        self.assertEqual(
            next(i for i in self.store.list(self.owner) if i["chapter_id"] == queued)["error"],
            "kaputt",
        )
        with self.assertRaises(ValueError):
            self.store.fail("unbekannt", "x")

    def test_failed_take_backend_error_not_persisted_on_disk(self) -> None:
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        secret = "BACKEND-SECRET-999\ninternal detail"
        self.store.fail(chapter_id, secret)
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "failed")
        self.assertIn("BACKEND-SECRET-999", item["error"])
        self.assertNotIn("\n", item["error"])
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["bytes"], 0)
        manifest = json.loads(
            (self._chapter_dir(self.store, chapter_id) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("error", manifest)
        self.assertEqual(manifest["segments"], [])
        blob = b"".join(path.read_bytes() for path in self._all_files()).decode("utf-8", "replace")
        self.assertNotIn("BACKEND-SECRET-999", blob)
        self.assertNotIn("internal detail", blob)
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

    def test_cancel_owner_partial_cleanup_and_state(self) -> None:
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        self.store.append(chapter_id, 0, [(pcm(50), 24000)])
        with self.assertRaises(ValueError):
            self.store.cancel(self.other, chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")
        self.store.cancel(self.owner, chapter_id)
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["state"], "cancelled")
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["bytes"], 0)
        self.assertEqual(item["seconds"], 0.0)
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 0, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        with self.assertRaises(ValueError):
            self.store.cancel(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)

        queued = self.store.create(self.owner, 0)
        self.store.cancel(self.owner, queued)
        self.assertEqual(
            next(i for i in self.store.list(self.owner) if i["chapter_id"] == queued)["state"],
            "cancelled",
        )

    def test_delete_owner_removes_files_and_rejects_other_owner(self) -> None:
        chapter_id, _spans, _ = self._ready()
        with self.assertRaises(ValueError):
            self.store.delete(self.other, chapter_id)
        self.assertTrue(self.store.list(self.owner))
        self.store.delete(self.owner, chapter_id)
        self.assertEqual(self.store.list(self.owner), [])
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        with self.assertRaises(ValueError):
            self.store.delete(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.delete(self.owner, "unbekannt")
        queued = self.store.create(self.owner, 0)
        self.store.delete(self.owner, queued)

    def test_open_replay_pins_files_against_delete(self) -> None:
        chapter_id, _spans, _ = self._ready()
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        self.store.delete(self.owner, chapter_id)
        self.assertEqual(self.store.list(self.owner), [])
        self.assertTrue(list(self.root.rglob("seg-*.pcm")))
        self.assertEqual(list(replay.chunks(0)), [(pcm(100, 0x11), 24000), (pcm(50, 0x22), 24000)])
        replay.close()
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])
        replay.close()  # idempotent
        with self.assertRaises(ValueError):
            replay.chunks(0)

        chapter_id, _spans, _ = self._ready()
        first = self.store.open_replay(self.owner, chapter_id, 0)
        second = self.store.open_replay(self.owner, chapter_id, 1)
        self.store.delete(self.owner, chapter_id)
        first.close()
        self.assertTrue(list(self.root.rglob("seg-*.pcm")))
        self.assertEqual(list(second.chunks(0)), [(pcm(75, 0x33), 16000)])
        second.close()
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])

    # -- replay ----------------------------------------------------------------------
    def test_replay_spans_boundaries_relative_chunks_and_close(self) -> None:
        chapter_id, spans, boundaries = self._ready()
        replay = self.store.open_replay(self.owner, chapter_id, 1)
        # Original spans subset, not rebased to zero.
        self.assertEqual(replay.spans, spans[1:])
        self.assertEqual(replay.spans[0], spans[1])
        self.assertEqual(replay.spans[0][1], 15)
        self.assertEqual(replay.boundaries, boundaries[1:])
        self.assertEqual(
            list(replay.chunks(0)),
            [(pcm(75, 0x33), 16000)],
        )
        self.assertEqual(
            list(replay.chunks(1)),
            [(pcm(40, 0x44), 24000), (pcm(60, 0x55), 48000)],
        )
        for bad_i in (2, 3, -1, True, "0", 0.0, None):
            with self.assertRaises(ValueError):
                replay.chunks(bad_i)
        replay.close()
        with self.assertRaises(ValueError):
            replay.chunks(0)

        full = self.store.open_replay(self.owner, chapter_id, 0)
        self.assertEqual(full.spans, spans)
        self.assertEqual(full.boundaries, boundaries)
        self.assertEqual(
            [(data, rate) for i in range(3) for data, rate in full.chunks(i)],
            [
                (pcm(100, 0x11), 24000),
                (pcm(50, 0x22), 24000),
                (pcm(75, 0x33), 16000),
                (pcm(40, 0x44), 24000),
                (pcm(60, 0x55), 48000),
            ],
        )
        full.close()

    def test_replay_preserves_span_shapes_and_validates_access(self) -> None:
        spans = [("Hallo", 3, 8), ("Welt", 10, 14)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        self.store.append(chapter_id, 1, [(pcm(30), 22050)])
        self.store.finish(chapter_id)
        replay = self.store.open_replay(self.owner, chapter_id, 1)
        self.assertEqual(replay.spans, [("Welt", 10, 14)])
        self.assertEqual(replay.boundaries, ["line"])
        replay.close()

        with self.assertRaises(ValueError):
            self.store.open_replay(self.other, chapter_id, 0)
        for bad_index in (-1, 2, True, "0", None, 0.0):
            with self.assertRaises(ValueError):
                self.store.open_replay(self.owner, chapter_id, bad_index)
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, "ch-unbekannt", 0)

    def test_replay_verifies_checksums_and_reports_corruption(self) -> None:
        chapter_id, _spans, _ = self._ready()
        segment_file = self._chapter_dir(self.store, chapter_id) / "seg-000000.pcm"
        data = bytearray(segment_file.read_bytes())
        data[5] ^= 0xFF
        segment_file.write_bytes(bytes(data))
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 1)  # full manifest is checked

        chapter_id, _spans, _ = self._ready(origin={"document": "doc-2", "base": 0})
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        segment_two = self._chapter_dir(self.store, chapter_id) / "seg-000002.pcm"
        blob = bytearray(segment_two.read_bytes())
        blob[0] ^= 0xFF
        segment_two.write_bytes(bytes(blob))
        with self.assertRaises(ValueError):
            list(replay.chunks(2))
        replay.close()

        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, origin={"document": "doc-3", "base": 0},
            spans=[("x", 0, 1)], boundaries=["sentence"],
        )
        self.store.append(chapter_id, 0, [(pcm(30), 24000)])
        segment_file = self._chapter_dir(self.store, chapter_id) / "seg-000000.pcm"
        blob = bytearray(segment_file.read_bytes())
        blob[1] ^= 0xFF
        segment_file.write_bytes(bytes(blob))
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        self.assertEqual(
            next(i for i in self.store.list(self.owner) if i["chapter_id"] == chapter_id)["state"],
            "rendering",
        )

    def test_missing_segment_file_fails_replay_and_finish(self) -> None:
        chapter_id, _spans, _ = self._ready()
        (self._chapter_dir(self.store, chapter_id) / "seg-000001.pcm").unlink()
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)

        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, origin={"document": "doc-4", "base": 0},
            spans=[("x", 0, 1)], boundaries=["sentence"],
        )
        self.store.append(chapter_id, 0, [(pcm(30), 24000)])
        (self._chapter_dir(self.store, chapter_id) / "seg-000000.pcm").unlink()
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)

    def test_concurrent_delete_while_replay_is_reading(self) -> None:
        chunks_a = [(pcm(20, 0x11), 24000) for _ in range(12)]
        chunks_b = [(pcm(20, 0x22), 24000) for _ in range(12)]
        chapter_id, _spans, _ = self._chapter(self.store, self.owner)
        self.store.append(chapter_id, 0, chunks_a)
        self.store.append(chapter_id, 1, chunks_b)
        self.store.append(chapter_id, 2, [(pcm(10), 24000)])
        self.store.finish(chapter_id)
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        seen: list[tuple[bytes, int]] = []
        started = threading.Event()
        errors: list[BaseException] = []

        def consume() -> None:
            try:
                for i in range(2):
                    for item in replay.chunks(i):
                        seen.append(item)
                        started.set()
                        time.sleep(0.01)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=consume)
        worker.start()
        self.assertTrue(started.wait(2.0))
        self.store.delete(self.owner, chapter_id)
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(seen, chunks_a + chunks_b)
        self.assertTrue(list(self.root.rglob("seg-*.pcm")))
        replay.close()
        self.assertEqual(list(self.root.rglob("seg-*.pcm")), [])

    # -- quota / eviction / free space -----------------------------------------------
    def test_quota_evicts_oldest_inactive_unpinned_take_after_finish(self) -> None:
        clock = _Clock()
        store = self._new_store("quota", max_total_bytes=200, clock=clock)
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])   # 100 bytes
        middle = self._make_ready(store, self.owner, [(pcm(50), 24000)])  # 100 bytes
        old_dir = self._chapter_dir(store, old)
        new = store.create(self.owner, 0)
        store.begin(new, {"v": 1}, [("x", 0, 1)], ["sentence"])
        store.append(new, 0, [(pcm(50), 24000)])
        # Preparation runs under its own 4 GiB-style budget; old takes stay until commit.
        self.assertTrue(old_dir.exists())
        self.assertEqual(store._temp_bytes, 0)
        store.finish(new)
        remaining = store.list(self.owner)
        self.assertEqual({item["chapter_id"] for item in remaining}, {middle, new})
        self.assertFalse(old_dir.exists())
        self.assertLessEqual(sum(item["bytes"] for item in remaining), 200)
        with self.assertRaises(ValueError):
            store.open_replay(self.owner, old, 0)
        replay = store.open_replay(self.owner, new, 0)
        self.assertEqual(list(replay.chunks(0)), [(pcm(50), 24000)])
        replay.close()

    def test_pinned_or_active_takes_are_not_evicted(self) -> None:
        clock = _Clock()
        store = self._new_store("quota-pin", max_total_bytes=200, clock=clock)
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        pin = store.open_replay(self.owner, old, 0)
        evictable = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        evictable_dir = self._chapter_dir(store, evictable)
        new = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        remaining = {item["chapter_id"] for item in store.list(self.owner)}
        self.assertEqual(remaining, {old, new})
        self.assertFalse(evictable_dir.exists())
        self.assertEqual(list(pin.chunks(0)), [(pcm(50), 24000)])
        pin.close()

        limited = self._new_store("quota-pin-fail", max_total_bytes=150, clock=_Clock())
        kept = self._make_ready(limited, self.owner, [(pcm(50), 24000)])
        kept_dir = self._chapter_dir(limited, kept)
        pin = limited.open_replay(self.owner, kept, 0)
        candidate = limited.create(self.owner, 0)
        limited.begin(candidate, {"v": 1}, [("x", 0, 1)], ["sentence"])
        limited.append(candidate, 0, [(pcm(50), 24000)])  # own preparation budget allows 100 <= 150
        with self.assertRaises(ValueError):
            limited.finish(candidate)  # ready total 200 > 150, but pinned old cannot be evicted
        self.assertTrue(kept_dir.exists())
        item = next(i for i in limited.list(self.owner) if i["chapter_id"] == candidate)
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 1)
        pin.close()
        limited.finish(candidate)
        self.assertFalse(kept_dir.exists())
        self.assertEqual({i["chapter_id"] for i in limited.list(self.owner)}, {candidate})

    def test_old_takes_freed_only_after_successful_finish(self) -> None:
        store = self._new_store("quota-commit", max_total_bytes=150, clock=_Clock())
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        old_dir = self._chapter_dir(store, old)
        new = store.create(self.owner, 0)
        store.begin(new, {"v": 1}, [("x", 0, 1)], ["sentence"])
        store.append(new, 0, [(pcm(50), 24000)])
        with mock.patch.object(store, "_write_manifest", side_effect=OSError("Manifest kaputt")):
            with self.assertRaises(OSError):
                store.finish(new)
        self.assertTrue(old_dir.exists())
        item = next(i for i in store.list(self.owner) if i["chapter_id"] == new)
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 1)
        store.finish(new)
        self.assertFalse(old_dir.exists())
        self.assertEqual({i["chapter_id"] for i in store.list(self.owner)}, {new})

    def test_failed_render_after_quota_exceed_keeps_previous_ready_take(self) -> None:
        store = self._new_store("quota-regression", max_total_bytes=200, clock=_Clock())
        previous = self._make_ready(store, self.owner, [(pcm(50), 24000)])  # 100 bytes
        previous_dir = self._chapter_dir(store, previous)
        spans = [("eins", 0, 4), ("zwei", 5, 9)]
        broken = store.create(self.owner, 0)
        store.begin(broken, {"v": 1}, spans, ["sentence", "line"])
        store.append(broken, 0, [(pcm(75), 24000)])  # 150 bytes, own budget 150 <= 200
        self.assertTrue(previous_dir.exists())
        with self.assertRaises(ValueError):
            store.append(broken, 1, [(pcm(50), 24000)])  # own budget 150 + 100 > 200
        self.assertTrue(previous_dir.exists())
        item = next(i for i in store.list(self.owner) if i["chapter_id"] == broken)
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 1)
        self.assertEqual(item["bytes"], 150)
        self.assertEqual(store._temp_bytes, 0)
        store.fail(broken, "Quota überschritten\nStacktrace: intern")
        self.assertTrue(previous_dir.exists())
        item = next(i for i in store.list(self.owner) if i["chapter_id"] == broken)
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["bytes"], 0)
        self.assertEqual(list(self._chapter_dir(store, broken).rglob("seg-*.pcm")), [])
        previous_item = next(i for i in store.list(self.owner) if i["chapter_id"] == previous)
        self.assertEqual(previous_item["state"], "ready")
        self.assertEqual(previous_item["bytes"], 100)
        replay = store.open_replay(self.owner, previous, 0)
        self.assertEqual(list(replay.chunks(0)), [(pcm(50), 24000)])
        replay.close()

    def test_abort_does_not_displace_other_active_preparation(self) -> None:
        store = self._new_store("quota-active", max_total_bytes=150, clock=_Clock())
        active = store.create(self.owner, 0)
        store.begin(active, {"v": 1}, [("x", 0, 1)], ["sentence"])
        store.append(active, 0, [(pcm(50), 24000)])  # 100 bytes, still rendering
        other = store.create(self.owner, 0)
        store.begin(other, {"v": 1}, [("a", 0, 1), ("b", 2, 3)], ["sentence", "line"])
        store.append(other, 0, [(pcm(50), 24000)])
        with self.assertRaises(ValueError):
            store.append(other, 1, [(pcm(50), 24000)])  # own budget 200 > 150
        store.fail(other, "Quota")
        active_item = next(i for i in store.list(self.owner) if i["chapter_id"] == active)
        self.assertEqual(active_item["state"], "rendering")
        self.assertEqual(active_item["segments"], 1)
        self.assertEqual(active_item["bytes"], 100)
        other_item = next(i for i in store.list(self.owner) if i["chapter_id"] == other)
        self.assertEqual(other_item["state"], "failed")
        self.assertEqual(other_item["bytes"], 0)
        store.finish(active)
        replay = store.open_replay(self.owner, active, 0)
        self.assertEqual(list(replay.chunks(0)), [(pcm(50), 24000)])
        replay.close()

    def test_failed_rendering_preserves_previous_ready_take_under_quota(self) -> None:
        store = self._new_store("quota-fail", max_total_bytes=150, clock=_Clock())
        ready = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        ready_dir = self._chapter_dir(store, ready)

        broken = store.create(self.owner, 0)
        store.begin(broken, {"v": 1}, [("x", 0, 1)], ["sentence"])

        def failing():
            yield pcm(5), 24000  # 10 bytes: fits without eviction
            raise RuntimeError("Synthese kaputt")

        with self.assertRaises(RuntimeError):
            store.append(broken, 0, failing())
        store.fail(broken, "kaputt")
        self.assertTrue(ready_dir.exists())
        self.assertEqual(store._temp_bytes, 0)
        self.assertEqual(
            next(i for i in store.list(self.owner) if i["chapter_id"] == ready)["state"], "ready",
        )

        # A small segment that fits within the quota and a later failure keep the old take.
        later = store.create(self.owner, 0)
        store.begin(later, {"v": 1}, [("x", 0, 1)], ["sentence"])
        store.append(later, 0, [(pcm(5), 24000)])
        store.fail(later, "Abbruch vor finish")
        self.assertTrue(ready_dir.exists())
        self.assertFalse((self._chapter_dir(store, later) / "seg-000000.pcm").exists())
        item = next(i for i in store.list(self.owner) if i["chapter_id"] == ready)
        self.assertEqual(item["state"], "ready")
        replay = store.open_replay(self.owner, ready, 0)
        self.assertEqual(list(replay.chunks(0)), [(pcm(50), 24000)])
        replay.close()
        self.assertTrue(ready_dir.exists())

    def test_finish_free_space_failure_does_not_evict_previous_take(self) -> None:
        store = self._new_store("finish-free-fail", min_free_bytes=150, clock=_Clock())
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        old_dir = self._chapter_dir(store, old)
        candidate = store.create(self.owner, 0)
        store.begin(candidate, {"v": 1}, [("x", 0, 1)], ["sentence"])
        store.append(candidate, 0, [(pcm(10), 24000)])
        free_value = [0]

        def fake_usage(_path):
            return SimpleNamespace(total=1000, used=1000 - free_value[0], free=free_value[0])

        with mock.patch.object(chapter_store.shutil, "disk_usage", side_effect=fake_usage):
            with self.assertRaises(ValueError):
                store.finish(candidate)  # old 100 bytes cannot cover required 150 reserve
            self.assertTrue(old_dir.exists())
            item = next(i for i in store.list(self.owner) if i["chapter_id"] == candidate)
            self.assertEqual(item["state"], "rendering")
            self.assertEqual(item["segments"], 1)
            free_value[0] = 150
            store.finish(candidate)
        self.assertTrue(old_dir.exists())
        self.assertEqual({i["chapter_id"] for i in store.list(self.owner)}, {old, candidate})

    def test_free_space_reserve_aborts_without_eviction(self) -> None:
        store = self._new_store("free", min_free_bytes=100, clock=_Clock())
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        old_dir = self._chapter_dir(store, old)
        free_value = [100]

        def fake_usage(_path):
            return SimpleNamespace(total=1000, used=1000 - free_value[0], free=free_value[0])

        with mock.patch.object(chapter_store.shutil, "disk_usage", side_effect=fake_usage):
            candidate = store.create(self.owner, 0)
            store.begin(candidate, {"v": 1}, [("x", 0, 1)], ["sentence"])
            with self.assertRaises(ValueError):
                store.append(candidate, 0, [(pcm(50), 24000)])
            self.assertTrue(old_dir.exists())
            item = next(i for i in store.list(self.owner) if i["chapter_id"] == candidate)
            self.assertEqual(item["state"], "rendering")
            self.assertEqual(item["segments"], 0)
            self.assertEqual(store._temp_bytes, 0)
            self.assertEqual(list(self.root.rglob("*.tmp")), [])
            free_value[0] = 200
            store.append(candidate, 0, [(pcm(50), 24000)])
        self.assertTrue(old_dir.exists())
        self.assertEqual(
            {i["chapter_id"] for i in store.list(self.owner)}, {old, candidate},
        )

    def test_free_space_check_failure_preserves_takes(self) -> None:
        store = self._new_store("free-fail", min_free_bytes=300, clock=_Clock())
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        old_dir = self._chapter_dir(store, old)
        free_value = [150]

        def fake_usage(_path):
            return SimpleNamespace(total=1000, used=1000 - free_value[0], free=free_value[0])

        with mock.patch.object(chapter_store.shutil, "disk_usage", side_effect=fake_usage):
            candidate = store.create(self.owner, 0)
            store.begin(candidate, {"v": 1}, [("x", 0, 1)], ["sentence"])
            with self.assertRaises(ValueError):
                store.append(candidate, 0, [(pcm(25), 24000)])  # needs 200 freed, old has 100
            self.assertTrue(old_dir.exists())
            item = next(i for i in store.list(self.owner) if i["chapter_id"] == candidate)
            self.assertEqual(item["state"], "rendering")
            self.assertEqual(item["segments"], 0)
            self.assertEqual(item["bytes"], 0)
            self.assertEqual(store._temp_bytes, 0)
            self.assertEqual(list(self.root.rglob("*.tmp")), [])

            free_value[0] = 400
            store.append(candidate, 0, [(pcm(25), 24000)])
            store.finish(candidate)
            self.assertTrue(old_dir.exists())
            self.assertEqual(
                {i["chapter_id"] for i in store.list(self.owner)}, {old, candidate},
            )

        # Unknown free space is an error rather than unsafe publishing.
        free_store = self._new_store("free-unknown", min_free_bytes=10, clock=_Clock())
        with mock.patch.object(chapter_store.shutil, "disk_usage", side_effect=OSError("nope")):
            unknown = free_store.create(self.owner, 0)
            free_store.begin(unknown, {"v": 1}, [("x", 0, 1)], ["sentence"])
            with self.assertRaises(ValueError):
                free_store.append(unknown, 0, [(pcm(10), 24000)])
            self.assertEqual(free_store.list(self.owner)[0]["segments"], 0)
            self.assertEqual(free_store._temp_bytes, 0)

    def test_multi_chunk_append_checks_capacity_before_each_chunk(self) -> None:
        store = self._new_store("free-chunks", min_free_bytes=100, clock=_Clock())
        old = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        old_dir = self._chapter_dir(store, old)
        candidate = store.create(self.owner, 0)
        store.begin(candidate, {"v": 1}, [("x", 0, 1)], ["sentence"])
        free_values = [200, 150]

        def fake_usage(_path):
            value = free_values.pop(0) if free_values else 1000
            return SimpleNamespace(total=1000, used=1000 - value, free=value)

        with mock.patch.object(chapter_store.shutil, "disk_usage", side_effect=fake_usage):
            with self.assertRaises(ValueError):
                store.append(candidate, 0, [(pcm(25), 24000), (pcm(100), 24000)])
        self.assertTrue(old_dir.exists())
        item = next(i for i in store.list(self.owner) if i["chapter_id"] == candidate)
        self.assertEqual(item["state"], "rendering")
        self.assertEqual(item["segments"], 0)
        self.assertEqual(item["bytes"], 0)
        self.assertEqual(store._temp_bytes, 0)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual(list(self._chapter_dir(store, candidate).rglob("seg-*.pcm")), [])

    # -- shutdown / session cleanup --------------------------------------------------
    def test_two_active_stores_same_root_keep_each_other(self) -> None:
        fresh = self.root / "shared"
        fresh.mkdir()
        first = ChapterStore(root=fresh, clock=_Clock())
        second = ChapterStore(root=fresh, clock=_Clock())
        try:
            first_id = self._make_ready(first, self.owner, [(pcm(50), 24000)])
            first_dir = self._chapter_dir(first, first_id)
            first_lock = first._root / "session.lock"
            second_id = self._make_ready(second, self.other, [(pcm(30), 24000)])
            second_dir = self._chapter_dir(second, second_id)
            second_lock = second._root / "session.lock"
            self.assertTrue(first_dir.is_dir())
            self.assertTrue(second_dir.is_dir())
            self.assertTrue(first_lock.is_file())
            self.assertTrue(second_lock.is_file())
            self.assertEqual([i["chapter_id"] for i in first.list(self.owner)], [first_id])
            second.shutdown()
            self.assertTrue(first_dir.is_dir())
            self.assertTrue(first_lock.is_file())
            self.assertFalse(second_dir.exists())
            self.assertFalse(second_lock.exists())
            self.assertEqual([p for p in fresh.iterdir() if p.is_dir()], [first._root])
            replay = first.open_replay(self.owner, first_id, 0)
            self.assertEqual(list(replay.chunks(0)), [(pcm(50), 24000)])
            replay.close()
        finally:
            first.shutdown()
            second.shutdown()
        self.assertEqual(list(fresh.iterdir()), [])

    def test_other_process_session_lock_is_respected(self) -> None:
        fresh = self.root / "cross-process"
        fresh.mkdir()
        child_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "from core.chapter_store import ChapterStore\n"
            f"store = ChapterStore(root={str(fresh)!r})\n"
            "print(store._root.name, flush=True)\n"
            "time.sleep(15)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", child_code],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        )
        try:
            name = child.stdout.readline().strip()
            self.assertTrue(name.startswith("session-"))
            child_dir = fresh / name
            self.assertTrue(child_dir.is_dir())
            other = ChapterStore(root=fresh)
            try:
                self.assertTrue(child_dir.is_dir())
                self.assertTrue((child_dir / "session.lock").is_file())
            finally:
                other.shutdown()
        finally:
            try:
                if child.stdout is not None:
                    child.stdout.close()
            except OSError:
                pass
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                child.kill()
                child.wait(timeout=5)
        recovered = ChapterStore(root=fresh)
        try:
            self.assertFalse(child_dir.exists())
        finally:
            recovered.shutdown()

    def test_shutdown_removes_data_and_rejects_further_operations(self) -> None:
        chapter_id, _spans, _ = self._ready()
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        self.assertTrue(self._all_files())
        self.store.shutdown()
        self.store.shutdown()  # idempotent
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(ValueError):
            self.store.create(self.owner, 0)
        with self.assertRaises(ValueError):
            self.store.list(self.owner)
        with self.assertRaises(ValueError):
            self.store.begin(chapter_id, {}, [("a", 0, 1)], ["sentence"])
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 0, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        with self.assertRaises(ValueError):
            self.store.fail(chapter_id, "x")
        with self.assertRaises(ValueError):
            self.store.cancel(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.delete(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)
        with self.assertRaises(ValueError):
            replay.chunks(0)
        replay.close()

    def test_new_session_does_not_resume_and_cleans_stale_sessions(self) -> None:
        fresh = self.root / "persist"
        fresh.mkdir()
        first = ChapterStore(root=fresh)
        chapter_id = first.create(self.owner, 0)
        first.shutdown()
        self.assertEqual(list(fresh.iterdir()), [])
        second = ChapterStore(root=fresh)
        try:
            self.assertEqual(second.list(self.owner), [])
            with self.assertRaises(ValueError):
                second.open_replay(self.owner, chapter_id, 0)
        finally:
            second.shutdown()

        stale = fresh / "session-deadbeefdeadbeef"
        stale.mkdir(parents=True)
        (stale / "session.lock").write_bytes(b"\0")
        (stale / "junk.txt").write_text("alt", encoding="utf-8")
        third = ChapterStore(root=fresh)
        fourth = ChapterStore(root=fresh)
        try:
            self.assertFalse(stale.exists())
            third_id = third.create(self.owner, 0)
            self.assertEqual(len(third.list(self.owner)), 1)
            self.assertEqual(fourth.list(self.owner), [])
            self.assertEqual(third.list(self.owner)[0]["chapter_id"], third_id)
        finally:
            third.shutdown()
            fourth.shutdown()

        orphan = fresh / "session-orphanorphanor"
        orphan.mkdir(parents=True)
        old = time.time() - 120
        os.utime(orphan, (old, old))
        fifth = ChapterStore(root=fresh)
        try:
            self.assertFalse(orphan.exists())
        finally:
            fifth.shutdown()

        recent = fresh / "session-recentrecentre"
        recent.mkdir(parents=True)
        sixth = ChapterStore(root=fresh)
        try:
            self.assertTrue(recent.exists())
        finally:
            sixth.shutdown()

    def test_lock_write_error_raises_once_and_leaves_no_session_dir(self) -> None:
        fresh = self.root / "lock-full"
        fresh.mkdir()
        real_open = builtins.open

        class _FullLockHandle:
            def __init__(self, handle):
                self._handle = handle

            def seek(self, *args, **kwargs):
                return self._handle.seek(*args, **kwargs)

            def tell(self):
                return self._handle.tell()

            def write(self, _data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def flush(self):
                raise OSError(errno.ENOSPC, "No space left on device")

            def close(self):
                return self._handle.close()

            def __getattr__(self, name):
                return getattr(self._handle, name)

        def fake_open(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if "a+b" in mode and str(path).endswith("session.lock"):
                return _FullLockHandle(handle)
            return handle

        with mock.patch.object(builtins, "open", side_effect=fake_open):
            with self.assertRaises(OSError) as ctx:
                ChapterStore(root=fresh)
        self.assertEqual(ctx.exception.errno, errno.ENOSPC)
        self.assertEqual(list(fresh.iterdir()), [])

    def test_lock_contention_is_retried_only_bounded(self) -> None:
        fresh = self.root / "lock-bounded"
        fresh.mkdir()
        attempts: list[str] = []

        def always_locked(path):
            attempts.append(str(path))
            return None

        with mock.patch.object(chapter_store, "_try_lock_file", side_effect=always_locked):
            with self.assertRaises(OSError) as ctx:
                ChapterStore(root=fresh)
        self.assertEqual(ctx.exception.errno, errno.EAGAIN)
        self.assertEqual(len(attempts), chapter_store._MAX_LOCK_ATTEMPTS)
        self.assertEqual(list(fresh.iterdir()), [])

    def test_shutdown_during_blocked_append_cleans_temp_and_keeps_lock_marker(self) -> None:
        fresh = self.root / "shutdown-blocked"
        fresh.mkdir()
        store = ChapterStore(root=fresh, min_free_bytes=0)
        self._extra_stores.append(store)
        chapter_id = store.create(self.owner, 0)
        store.begin(chapter_id, {"v": 1}, [("x", 0, 1)], ["sentence"])
        got = threading.Event()
        release = threading.Event()

        def chunks():
            yield bytes([0x7F, 0x01]) * 6000, 24000  # 12,000 bytes, unbuffered temp content
            got.set()
            release.wait(5.0)
            yield pcm(10), 24000

        errors: list[BaseException] = []

        def worker() -> None:
            try:
                store.append(chapter_id, 0, chunks())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(got.wait(2.0))
            store.shutdown()
            session_dirs = [entry for entry in fresh.iterdir() if entry.is_dir()]
            self.assertEqual(len(session_dirs), 1)
            # The unrestricted temp file may still be held open by the blocked writer,
            # but the session lock marker must remain so the next startup never skips it for 60 s.
            self.assertTrue((session_dirs[0] / "session.lock").is_file())
            leftover_payload = sum(
                path.stat().st_size for path in fresh.rglob("*.tmp") if path.is_file()
            )
            self.assertEqual(leftover_payload, 0)
            second = ChapterStore(root=fresh, min_free_bytes=0)
            try:
                self.assertEqual(
                    {entry for entry in fresh.iterdir() if entry.is_dir()},
                    {session_dirs[0], second._root},
                )
                self.assertTrue((session_dirs[0] / "session.lock").is_file())
            finally:
                release.set()
                thread.join(5.0)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self.assertFalse(session_dirs[0].exists())
                self.assertEqual(list(fresh.rglob("*.tmp")), [])
                second.shutdown()
            self.assertEqual(list(fresh.iterdir()), [])
        finally:
            release.set()
            thread.join(5.0)

    def test_shutdown_scrubs_only_registered_temp_handles_not_foreign_files(self) -> None:
        fresh = self.root / "shutdown-foreign"
        fresh.mkdir()
        store = ChapterStore(root=fresh, min_free_bytes=0)
        self._extra_stores.append(store)
        chapter_id = store.create(self.owner, 0)
        store.begin(chapter_id, {"v": 1}, [("x", 0, 1)], ["sentence"])
        chapter_dir = self._chapter_dir(store, chapter_id)
        foreign_payload = b"FREMD-DATEI-NICHT-KUERZEN" * 80
        foreign = chapter_dir / "foreign.bin"
        foreign.write_bytes(foreign_payload)
        foreign_handle = open(foreign, "r+b")
        got = threading.Event()
        release = threading.Event()

        def chunks():
            # 20 bytes: stays in the BufferedWriter's user-space buffer until flushed.
            yield bytes([0x55, 0x01]) * 10, 24000
            got.set()
            release.wait(5.0)
            yield pcm(10), 24000

        errors: list[BaseException] = []

        def worker() -> None:
            try:
                store.append(chapter_id, 0, chunks())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(got.wait(2.0))
            self.assertEqual(len(store._temp_handles), 1)
            store.shutdown()
            self.assertEqual(foreign.read_bytes(), foreign_payload)
            # Scrubbing flushed the buffered payload before truncating; a late flush writes nothing back.
            for handle in list(store._temp_handles.values()):
                handle.flush()
            temp_files = [path for path in fresh.rglob("*.tmp") if path.is_file()]
            self.assertTrue(temp_files)
            self.assertEqual(sum(path.stat().st_size for path in temp_files), 0)
        finally:
            foreign_handle.close()
            release.set()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(store._temp_handles, {})
        store.shutdown()
        self.assertEqual(list(fresh.iterdir()), [])

    def test_open_replay_cancel_and_error_release_pin(self) -> None:
        chapter_id, _spans, _ = self._ready()
        already = threading.Event()
        already.set()
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0, cancel=already)
        self.assertEqual(self.store._pins, {})
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0, cancel=object())
        self.assertEqual(self.store._pins, {})

        cancel = threading.Event()
        original = self.store._verify_segment
        verified: list[int] = []

        def cancel_after_first(chapter, segment, cancel=None):
            result = original(chapter, segment, cancel=cancel)
            verified.append(int(segment["index"]))
            cancel.set()
            return result

        with mock.patch.object(self.store, "_verify_segment", side_effect=cancel_after_first):
            with self.assertRaises(ValueError):
                self.store.open_replay(self.owner, chapter_id, 0, cancel=cancel)
        self.assertEqual(verified, [0])
        self.assertEqual(self.store._pins, {})

        corrupt_id, _spans, _ = self._ready()
        segment = self._chapter_dir(self.store, corrupt_id) / "seg-000001.pcm"
        data = bytearray(segment.read_bytes())
        data[0] ^= 0xFF
        segment.write_bytes(bytes(data))
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, corrupt_id, 0)
        self.assertEqual(self.store._pins, {})

    def test_open_replay_verification_is_outside_store_lock_and_cancelable(self) -> None:
        chapter_id, _spans, _ = self._ready()
        started = threading.Event()
        release = threading.Event()
        original = self.store._verify_segment
        cancel = threading.Event()

        def blocked(chapter, segment, cancel=None):
            started.set()
            release.wait(5.0)
            if cancel is not None and cancel.is_set():
                raise ValueError("Integritätsprüfung wurde abgebrochen.")
            return original(chapter, segment, cancel=cancel)

        errors: list[BaseException] = []
        handles: list[object] = []

        def worker() -> None:
            try:
                handles.append(self.store.open_replay(self.owner, chapter_id, 0, cancel=cancel))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(self.store, "_verify_segment", side_effect=blocked):
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(started.wait(2.0))
                self.assertEqual(self.store._pins.get(chapter_id), 1)
                begin = time.monotonic()
                listing = self.store.list(self.owner)
                self.assertLess(time.monotonic() - begin, 1.0)
                self.assertEqual(listing[0]["state"], "ready")
                cancel.set()
            finally:
                release.set()
                thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(handles, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(self.store._pins, {})

        # Normal verification succeeds, pins persist until close, and no store lock is held during it.
        errors.clear()
        started.clear()
        release.clear()
        cancel = threading.Event()
        with mock.patch.object(self.store, "_verify_segment", side_effect=blocked):
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(started.wait(2.0))
                self.assertEqual(self.store._pins.get(chapter_id), 1)
                begin = time.monotonic()
                listing = self.store.list(self.owner)
                self.assertLess(time.monotonic() - begin, 1.0)
                self.assertEqual(len(listing), 1)
            finally:
                release.set()
                thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(handles), 1)
        self.assertEqual(self.store._pins.get(chapter_id), 1)
        handles[0].close()
        self.assertEqual(self.store._pins, {})

    def test_delete_during_open_replay_verification_is_blocked_by_early_pin(self) -> None:
        chapter_id, _spans, _ = self._ready()
        started = threading.Event()
        release = threading.Event()
        original = self.store._verify_segment

        def blocked(chapter, segment, cancel=None):
            started.set()
            release.wait(5.0)
            return original(chapter, segment, cancel=cancel)

        handles: list[object] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                handles.append(self.store.open_replay(self.owner, chapter_id, 0))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(self.store, "_verify_segment", side_effect=blocked):
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(started.wait(2.0))
                chapter_dir = self._chapter_dir(self.store, chapter_id)
                self.store.delete(self.owner, chapter_id)
                self.assertEqual(self.store.list(self.owner), [])
                self.assertTrue(chapter_dir.is_dir())
            finally:
                release.set()
                thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(handles), 1)
        self.assertTrue(chapter_dir.is_dir())
        self.assertEqual(list(handles[0].chunks(0))[0], (pcm(100, 0x11), 24000))
        handles[0].close()
        self.assertFalse(chapter_dir.exists())
        self.assertEqual(self.store._pins, {})

    def test_replay_chunks_open_segment_file_once(self) -> None:
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        payload = [(pcm(10, 0x11), 24000), (pcm(20, 0x22), 16000), (pcm(30, 0x33), 24000)]
        self.store.append(chapter_id, 0, payload)
        self.store.append(chapter_id, 1, [(pcm(10, 0x44), 24000)])
        self.store.finish(chapter_id)
        replay = self.store.open_replay(self.owner, chapter_id, 0)
        real_open = builtins.open
        opened: list[str] = []

        def counting_open(path, *args, **kwargs):
            if Path(path).name.startswith("seg-"):
                opened.append(Path(path).name)
            return real_open(path, *args, **kwargs)

        try:
            with mock.patch.object(builtins, "open", side_effect=counting_open):
                items = list(replay.chunks(0))
        finally:
            replay.close()
        self.assertEqual(opened, ["seg-000000.pcm"])
        self.assertEqual(items, payload)

    def test_finish_records_effective_backend_and_manifest_verifies_it(self) -> None:
        spans = [("Hallo", 0, 5)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence"],
        )
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        self.store.finish(chapter_id, backend="cuda")
        self.assertEqual(self.store._chapters[chapter_id].backend, "cuda")
        manifest_path = self._chapter_dir(self.store, chapter_id) / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["backend"], "cuda")
        manifest["backend"] = "vulkan"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.open_replay(self.owner, chapter_id, 0)

    def test_finish_backend_validation_and_rollback(self) -> None:
        spans = [("Hallo", 0, 5)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence"],
        )
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        for bad in ("CUDA", "metal", "auto", 1, True, ["cuda"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.store.finish(chapter_id, backend=bad)
                self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")
                self.assertIsNone(self.store._chapters[chapter_id].backend)
        with mock.patch.object(self.store, "_write_manifest", side_effect=OSError("Manifest kaputt")):
            with self.assertRaises(OSError):
                self.store.finish(chapter_id, backend="cuda")
        self.assertEqual(self.store.list(self.owner)[0]["state"], "rendering")
        self.assertIsNone(self.store._chapters[chapter_id].backend)
        self.store.finish(chapter_id, backend="vulkan")
        manifest = json.loads(
            (self._chapter_dir(self.store, chapter_id) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["backend"], "vulkan")
        self.assertEqual(self.store._chapters[chapter_id].backend, "vulkan")

    def test_compatible_requires_matching_known_backend_and_keeps_explicit_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "voices").mkdir()
            (root / "config").mkdir()
            model = {
                "id": "omni-test", "engine": "omnivoice", "files": [],
                "omnivoice": {"voices": [{"id": "narrator_female", "instruct": "female", "seed": 1101}]},
            }
            catalog = root / "config" / "models.json"
            catalog.write_text(json.dumps({"schema": 1, "models": [model]}), encoding="utf-8")
            runtime = {"engine": "omnivoice", "verified": True, "build": "build-one"}
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(chapter_store, "ROOT", root))
                stack.enter_context(mock.patch.object(chapter_store, "VOICES_DIR", root / "voices"))
                stack.enter_context(mock.patch.object(chapter_store, "CATALOG_FILE", catalog))
                stack.enter_context(mock.patch.object(
                    chapter_store.generation_options, "runtime_identity", return_value=runtime,
                ))
                voice = "preset:narrator_female:de"
                identity = take_identity(model, voice, "", "de", "Text", ["Text"], {})

                def ready(backend=None):
                    cid = self.store.create(self.owner, 0)
                    self.store.begin(cid, identity, [("Text", 0, 4)], ["sentence"])
                    self.store.append(cid, 0, [(pcm(20), 24000)])
                    self.store.finish(cid, backend=backend)
                    return cid

                cuda = ready("cuda")
                vulkan = ready("vulkan")
                cpu = ready("cpu")
                unknown = ready("unknown")
                legacy = ready(None)
                self.assertTrue(self.store.compatible(self.owner, cuda, model, voice, backend="cuda"))
                self.assertTrue(self.store.compatible(self.owner, vulkan, model, voice, backend="vulkan"))
                self.assertTrue(self.store.compatible(self.owner, cpu, model, voice, backend="cpu"))
                self.assertTrue(self.store.compatible(self.owner, legacy, model, voice, backend=None))
                for stored_id, stored_backend in ((cuda, "cuda"), (vulkan, "vulkan"), (cpu, "cpu")):
                    for other in ("cuda", "vulkan", "cpu", "unknown", None):
                        if other == stored_backend:
                            continue
                        with self.subTest(stored=stored_backend, current=other):
                            self.assertFalse(self.store.compatible(
                                self.owner, stored_id, model, voice, backend=other,
                            ))
                for other in ("cuda", "vulkan", "cpu", "unknown", None):
                    with self.subTest(stored="unknown", current=other):
                        self.assertFalse(self.store.compatible(
                            self.owner, unknown, model, voice, backend=other,
                        ))
                self.assertFalse(self.store.compatible(self.owner, legacy, model, voice, backend="cuda"))
                for bad in ("CUDA", "metal", "auto", 1, True):
                    with self.assertRaises(ValueError):
                        self.store.compatible(self.owner, cuda, model, voice, backend=bad)
                for cid in (cuda, unknown, legacy):
                    replay = self.store.open_replay(self.owner, cid, 0)
                    self.assertEqual(list(replay.chunks(0)), [(pcm(20), 24000)])
                    replay.close()

    def test_compatible_tracks_plugin_and_runtime_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            support_dir = root / "bin" / "omnivoice" / "shared"
            fast_dir = root / "bin" / "omnivoice" / "runtime"
            support_dir.mkdir(parents=True)
            fast_dir.mkdir(parents=True)
            (support_dir / "ggml-base.dll").write_bytes(b"shared-ggml")
            file_data = {
                "omnivoice-tts-windows-x86_64.exe": b"fast-exe-one",
                "tts-server-windows-x86_64.exe": b"fast-server-one",
                "msvcp140.dll": b"vc-msvcp140",
                "vcruntime140.dll": b"vc-vcruntime140",
                "vcruntime140_1.dll": b"vc-vcruntime140-1",
                "vcomp140.dll": b"vc-vcomp140",
            }
            for name, data in file_data.items():
                (fast_dir / name).write_bytes(data)
            binary = fast_dir / "omnivoice-tts-windows-x86_64.exe"
            server = fast_dir / "tts-server-windows-x86_64.exe"
            fast_hashes = {
                name: hashlib.sha256(data).hexdigest() for name, data in file_data.items()
            }
            manifest = fast_dir / "checksums.sha256"
            manifest_bytes = "".join(
                f"{fast_hashes[name]}  {name}\n" for name in sorted(fast_hashes)
            ).encode("utf-8")
            manifest.write_bytes(manifest_bytes)
            manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
            plugin_dir = root / "bin" / "omnivoice" / "cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            plugin_hash = hashlib.sha256(plugin.read_bytes()).hexdigest()
            model = {
                "id": "omni-test", "engine": "omnivoice", "files": [],
                "omnivoice": {
                    "binary": str(fast_dir / "omnivoice-tts-windows-x86_64.exe"),
                    "server_binary": str(fast_dir / "tts-server-windows-x86_64.exe"),
                    "voices": [{"id": "narrator_female", "instruct": "female", "seed": 1101}],
                },
            }
            (root / "voices").mkdir()
            (root / "config").mkdir()
            catalog = root / "config" / "models.json"
            catalog.write_text(json.dumps({"schema": 1, "models": [model]}), encoding="utf-8")
            gen = chapter_store.generation_options
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(chapter_store, "ROOT", root))
                stack.enter_context(mock.patch.object(chapter_store, "VOICES_DIR", root / "voices"))
                stack.enter_context(mock.patch.object(chapter_store, "CATALOG_FILE", catalog))
                stack.enter_context(mock.patch.object(gen, "OMNIVOICE_FAST_BINARY_SHA256", fast_hashes))
                stack.enter_context(mock.patch.object(gen, "OMNIVOICE_FAST_MANIFEST_SHA256", manifest_hash))
                stack.enter_context(mock.patch.object(gen, "OMNIVOICE_FAST_BUILD", "fixture fast build"))
                stack.enter_context(mock.patch.object(gen, "OMNIVOICE_CUDA_PLUGIN_SHA256", plugin_hash))
                stack.enter_context(mock.patch.dict(gen._omnivoice_cache, {}, clear=True))
                stack.enter_context(mock.patch.dict(gen._hash_cache, {}, clear=True))
                voice = "preset:narrator_female:de"
                before = take_identity(model, voice, "", "de", "Text", ["Text"], {})
                chapter_id = self.store.create(self.owner, 0)
                self.store.begin(chapter_id, before, [("Text", 0, 4)], ["sentence"])
                self.store.append(chapter_id, 0, [(pcm(20), 24000)])
                self.store.finish(chapter_id, backend="cuda")
                self.assertTrue(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))
                plugin.write_bytes(b"plugin-two-longer")
                after_plugin = take_identity(model, voice, "", "de", "Text", ["Text"], {})
                self.assertNotEqual(before["runtime"], after_plugin["runtime"])
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))
                new_plugin_hash = hashlib.sha256(plugin.read_bytes()).hexdigest()
                with mock.patch.object(gen, "OMNIVOICE_CUDA_PLUGIN_SHA256", new_plugin_hash):
                    self.assertFalse(self.store.compatible(
                        self.owner, chapter_id, model, voice, backend="cuda",
                    ))
                plugin.write_bytes(b"plugin-one")
                self.assertTrue(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))
                (plugin_dir / "ggml-extra.dll").write_bytes(b"foreign")
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))
                (plugin_dir / "ggml-extra.dll").unlink()
                self.assertTrue(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))
                binary.write_bytes(b"omni-exe-two-longer")
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, voice, backend="cuda"))

    def test_compatible_checks_model_reference_runtime_and_keeps_explicit_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "voices" / "qwen" / "clones").mkdir(parents=True)
            (root / "config").mkdir()
            wav = root / "voices" / "qwen" / "clones" / "clone-abc.wav"
            wav.write_bytes(b"audio-one")
            clones_json = root / "voices" / "qwen" / "clones.json"
            clones_json.write_text(json.dumps({"clones": [{
                "id": "clone-abc", "file": "voices/qwen/clones/clone-abc.wav",
                "ref_text": "Referenztext eins", "speed": 1.0,
            }]}), encoding="utf-8")
            model = {
                "id": "omni-test", "engine": "omnivoice", "files": [],
                "omnivoice": {"voices": [{"id": "narrator_female", "instruct": "female", "seed": 1101}]},
            }
            catalog = root / "config" / "models.json"
            catalog.write_text(json.dumps({"schema": 1, "models": [model]}), encoding="utf-8")
            runtime = {"engine": "omnivoice", "verified": True, "build": "build-one"}
            patches = [
                mock.patch.object(chapter_store, "ROOT", root),
                mock.patch.object(chapter_store, "VOICES_DIR", root / "voices"),
                mock.patch.object(chapter_store, "CATALOG_FILE", catalog),
                mock.patch.object(chapter_store.generation_options, "runtime_identity", return_value=runtime),
            ]
            for patch in patches:
                patch.start()
            try:
                voice = "clone:clone-abc:de"
                identity = take_identity(
                    model, voice, "ruhig", "de", "Hallo Welt.", ["Hallo Welt."], {"seed": 3},
                )
                chapter_id = self.store.create(self.owner, 0)
                self.store.begin(chapter_id, identity, [("Hallo Welt.", 0, 11)], ["sentence"])
                self.store.append(chapter_id, 0, [(pcm(20), 24000)])
                self.store.finish(chapter_id)
                self.assertTrue(self.store.compatible(self.owner, chapter_id, model, voice))
                self.assertTrue(self.store.compatible(self.owner, chapter_id, "omni-test", voice))
                self.assertFalse(self.store.compatible(self.owner, chapter_id, {**model, "id": "other"}, voice))
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, "clone:other:de"))
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, "preset:narrator_female:de"))

                wav.write_bytes(b"audio-two-different")
                clones_json.write_text(json.dumps({"clones": [{
                    "id": "clone-abc", "file": "voices/qwen/clones/clone-abc.wav",
                    "ref_text": "Voellig anderer Referenztext", "speed": 1.3,
                }]}), encoding="utf-8")
                self.assertFalse(self.store.compatible(self.owner, chapter_id, model, voice))

                with mock.patch.object(
                    chapter_store.generation_options, "runtime_identity",
                    return_value={"engine": "omnivoice", "verified": True, "build": "build-two"},
                ):
                    self.assertFalse(self.store.compatible(self.owner, chapter_id, model, voice))

                # Explicit replay keeps working even though compatibility is false.
                replay = self.store.open_replay(self.owner, chapter_id, 0)
                try:
                    self.assertEqual(list(replay.chunks(0)), [(pcm(20), 24000)])
                finally:
                    replay.close()

                with self.assertRaises(ValueError):
                    self.store.compatible(self.other, chapter_id, model, voice)
                with self.assertRaises(ValueError):
                    self.store.compatible(self.owner, "ch-unbekannt", model, voice)
                with self.assertRaises(ValueError):
                    self.store.compatible(self.owner, "", model, voice)
                with self.assertRaises(ValueError):
                    self.store.compatible(self.owner, chapter_id, 123, voice)
                queued = self.store.create(self.owner, 0)
                with self.assertRaises(ValueError):
                    self.store.compatible(self.owner, queued, model, voice)
            finally:
                for patch in reversed(patches):
                    patch.stop()

    def test_manifest_contains_no_plaintext_and_owner_token_not_persisted(self) -> None:
        secret_text = "GEHEIMER-QUELLTEXT-4242"
        secret_instruct = "fluestere GEHEIM-999"
        secret_voice = "voice-SECRET-88"
        secret_spoken = "GESPROCHEN-555"
        owner = "owner-SECRET-321"
        model = {"id": "model-SECRET-77", "engine": "qwen"}
        identity = take_identity(
            model, secret_voice, secret_instruct, "de-DE", secret_text, [secret_spoken], {"seed": 987654},
        )
        chapter_id = self.store.create(owner, {"fingerprint": "fp-abc", "base": 4})
        spans = [("GEHEI", 0, 5), ("GER-QUELLTEXT-4242", 5, len(secret_text))]
        self.store.begin(chapter_id, identity, spans, ["sentence", "line"])
        self.store.append(chapter_id, 0, [(pcm(20, 0x11), 24000)])
        self.store.append(chapter_id, 1, [(pcm(30, 0x22), 24000)])
        self.store.finish(chapter_id)
        manifest = next(self.root.rglob("manifest.json")).read_text(encoding="utf-8")
        json.loads(manifest)
        blob = b"".join(path.read_bytes() for path in self._all_files()).decode("utf-8", "replace")
        for secret in (
            owner, secret_text, "GEHEI", secret_instruct, secret_voice, secret_spoken,
            "model-SECRET-77", "987654",
        ):
            self.assertNotIn(secret, blob)
        replay = self.store.open_replay(owner, chapter_id, 0)
        self.assertEqual(replay.spans, spans)
        replay.close()


class TakeIdentityTests(unittest.TestCase):
    def _args(self):
        return (
            {"id": "qwen-0.6b", "engine": "qwen", "files": [{"path": "m.gguf", "sha256": "abc"}]},
            "de-voice",
            "ruhig und klar",
            "de",
            "Hallo Welt. Zweiter Satz.",
            ["Hallo Welt.", "Zweiter Satz."],
            {"seed": 0, "steps": 32, "nested": {"a": 1, "b": 2}},
        )

    def test_deterministic_and_canonical_order(self) -> None:
        args = self._args()
        identity = take_identity(*args)
        self.assertEqual(identity, take_identity(*args))
        self.assertEqual(identity["version"], 1)
        expected_keys = {
            "version", "model", "model_files", "codec_files", "runtime", "voice_id",
            "reference", "instruct", "language", "text", "spoken_texts", "generation",
        }
        self.assertEqual(set(identity), expected_keys)
        reordered = (
            {"files": [{"sha256": "abc", "path": "m.gguf"}], "engine": "qwen", "id": "qwen-0.6b"},
            args[1], args[2], args[3], args[4], tuple(args[5]),
            {"nested": {"b": 2, "a": 1}, "steps": 32, "seed": 0},
        )
        self.assertEqual(identity, take_identity(*reordered))

    def test_every_input_changes_identity(self) -> None:
        base = take_identity(*self._args())
        changes = [
            (0, {"id": "qwen-other", "engine": "qwen"}),
            (0, {"id": "qwen-0.6b", "engine": "qwen", "files": [{"path": "m.gguf", "sha256": "def"}]}),
            (1, "other-voice"),
            (2, "laut"),
            (3, "en"),
            (4, "Hallo Welt. Dritter Satz."),
            (5, ["Hallo Welt.", "Zweiter Satz!"]),
            (5, ["Zweiter Satz.", "Hallo Welt."]),
            (6, {"seed": 1, "steps": 32, "nested": {"a": 1, "b": 2}}),
            (6, {"seed": 0, "steps": 31, "nested": {"a": 1, "b": 2}}),
            (6, {"seed": 0, "steps": 32, "nested": {"a": 2, "b": 2}}),
            (6, {"seed": 0, "steps": 32}),
        ]
        for target, value in changes:
            args = list(self._args())
            args[target] = value
            self.assertNotEqual(base, take_identity(*args), msg=f"Index {target}: {value!r}")

    def test_no_plaintext_values_in_identity(self) -> None:
        identity = take_identity(
            {"id": "MODEL-SECRET-777", "engine": "qwen", "files": [{"path": "models/SECRET-FILE-1.gguf"}]},
            "voice-SECRET-88",
            "fluestere GEHEIM-999",
            "de-DE-SECRET",
            "GEHEIMER-QUELLTEXT-4242",
            ["GESPROCHEN-555"],
            {"seed": 987654, "tag": "GEN-SECRET"},
        )
        serialized = json.dumps(identity, ensure_ascii=False)
        for secret in (
            "MODEL-SECRET-777", "SECRET-FILE-1", "voice-SECRET-88", "GEHEIM-999",
            "de-DE-SECRET", "GEHEIMER-QUELLTEXT-4242", "GESPROCHEN-555", "987654", "GEN-SECRET",
        ):
            self.assertNotIn(secret, serialized)
        self.assertNotIn('"de"', serialized)
        for key, value in identity.items():
            if key != "version":
                self.assertTrue(value.startswith("sha256:"))
                self.assertEqual(len(value), len("sha256:") + 64)

    def test_immutable_mapping_generation_and_model(self) -> None:
        generation = MappingProxyType({
            "seed": 7,
            "nested": MappingProxyType({"b": 2, "a": 1}),
        })
        model = MappingProxyType({"id": "m", "engine": "qwen", "files": ()})
        immutable = take_identity(model, "v", "i", "de", "text", ("a", "b"), generation)
        mutable = take_identity(
            {"id": "m", "engine": "qwen", "files": []},
            "v", "i", "de", "text", ["a", "b"],
            {"seed": 7, "nested": {"a": 1, "b": 2}},
        )
        self.assertEqual(immutable, mutable)

    def test_model_codec_runtime_and_reference_file_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "models").mkdir()
            (root / "bin").mkdir()
            (root / "models" / "base.gguf").write_bytes(b"base-one")
            (root / "models" / "tokenizer.gguf").write_bytes(b"codec-one")
            (root / "bin" / "omni.exe").write_bytes(b"runtime-one")
            (root / "bin" / "server.exe").write_bytes(b"server-one")
            model = {
                "id": "omni",
                "engine": "omnivoice",
                "files": [
                    {"path": "models/base.gguf", "role": "base"},
                    {"path": "models/tokenizer.gguf", "role": "codec"},
                ],
                "omnivoice": {
                    "base": "models/base.gguf",
                    "tokenizer": "models/tokenizer.gguf",
                    "binary": "bin/omni.exe",
                    "server_binary": "bin/server.exe",
                },
            }
            with mock.patch.object(chapter_store, "ROOT", root):
                first = take_identity(model, "v", "", "de", "Text", ["Text"], {})
                (root / "models" / "base.gguf").write_bytes(b"base-two-longer")
                second = take_identity(model, "v", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(first["model_files"], second["model_files"])
                self.assertEqual(first["codec_files"], second["codec_files"])
                self.assertEqual(first["runtime"], second["runtime"])
                (root / "models" / "tokenizer.gguf").write_bytes(b"codec-two-longer")
                third = take_identity(model, "v", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(second["codec_files"], third["codec_files"])
                self.assertEqual(second["model_files"], third["model_files"])
                (root / "bin" / "omni.exe").write_bytes(b"runtime-two-longer")
                fourth = take_identity(model, "v", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(third["runtime"], fourth["runtime"])

    def test_catalog_lookup_and_clone_reference_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "models").mkdir()
            (root / "models" / "talker.gguf").write_bytes(b"talker-one")
            (root / "models" / "codec.gguf").write_bytes(b"codec-one")
            (root / "voices" / "qwen" / "clones").mkdir(parents=True)
            (root / "voices" / "qwen" / "clones" / "clone-abc.wav").write_bytes(b"audio-one")
            (root / "voices" / "qwen" / "clones.json").write_text(json.dumps({
                "clones": [{
                    "id": "clone-abc", "file": "voices/qwen/clones/clone-abc.wav",
                    "ref_text": "Referenztext", "speed": 1.0,
                }],
            }), encoding="utf-8")
            (root / "models.json").write_text(json.dumps({
                "schema": 1,
                "models": [{
                    "id": "catalog-model", "engine": "qwen",
                    "files": [
                        {"path": "models/talker.gguf", "role": "talker", "sha256": "aaa"},
                        {"path": "models/codec.gguf", "role": "codec", "sha256": "bbb"},
                    ],
                    "qwen": {"speakers": [{"id": "spk", "label": "Sprecher"}]},
                }],
            }), encoding="utf-8")
            with mock.patch.object(chapter_store, "ROOT", root), \
                    mock.patch.object(chapter_store, "VOICES_DIR", root / "voices"), \
                    mock.patch.object(chapter_store, "CATALOG_FILE", root / "models.json"):
                catalog_a = take_identity("catalog-model", "clone-abc", "", "de", "Text", ["Text"], {})
                (root / "models" / "talker.gguf").write_bytes(b"talker-two-longer")
                catalog_b = take_identity("catalog-model", "clone-abc", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(catalog_a["model_files"], catalog_b["model_files"])
                (root / "voices" / "qwen" / "clones" / "clone-abc.wav").write_bytes(b"audio-two-longer")
                catalog_c = take_identity("catalog-model", "clone-abc", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(catalog_b["reference"], catalog_c["reference"])
                speaker_a = take_identity("catalog-model", "spk", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(speaker_a["reference"], catalog_c["reference"])
                missing = take_identity("does-not-exist", "v", "", "de", "Text", ["Text"], {})
                self.assertEqual(set(missing), set(catalog_a))

    def test_adapter_voice_ids_resolve_clone_design_and_preset_references(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "voices" / "qwen" / "clones").mkdir(parents=True)
            wav = root / "voices" / "qwen" / "clones" / "clone-abc.wav"
            wav.write_bytes(b"audio-one")
            clones_json = root / "voices" / "qwen" / "clones.json"
            clones_json.write_text(json.dumps({"clones": [{
                "id": "clone-abc", "file": "voices/qwen/clones/clone-abc.wav",
                "ref_text": "Referenztext eins", "speed": 1.0,
            }]}), encoding="utf-8")
            designs_json = root / "voices" / "qwen" / "designs.json"
            designs_json.write_text(json.dumps({"designs": [{
                "id": "design-xyz", "instruction": "warm und ruhig", "speed": 1.0,
                "engine": "omnivoice",
            }]}), encoding="utf-8")
            model = {
                "id": "omni", "engine": "omnivoice", "files": [],
                "omnivoice": {"voices": [{"id": "narrator_female", "instruct": "female", "seed": 1101}]},
            }
            runtime = {"engine": "omnivoice", "verified": True, "build": "build-one"}
            with mock.patch.object(chapter_store, "ROOT", root), \
                    mock.patch.object(chapter_store, "VOICES_DIR", root / "voices"), \
                    mock.patch.object(chapter_store.generation_options, "runtime_identity", return_value=runtime):
                clone_full = take_identity(model, "clone:clone-abc:de", "", "de", "Text", ["Text"], {})
                clone_bare = take_identity(model, "clone-abc", "", "de", "Text", ["Text"], {})
                self.assertEqual(clone_full["reference"], clone_bare["reference"])
                self.assertEqual(chapter_store._reference_identity("clone:clone-abc:de", model)["kind"], "clone")
                self.assertEqual(chapter_store._reference_identity("design:design-xyz:de", model)["kind"], "design")
                self.assertEqual(
                    chapter_store._reference_identity("preset:narrator_female:de", model)["id"],
                    "narrator_female",
                )
                wav.write_bytes(b"audio-two-different")
                clones_json.write_text(json.dumps({"clones": [{
                    "id": "clone-abc", "file": "voices/qwen/clones/clone-abc.wav",
                    "ref_text": "Voellig anderer Referenztext", "speed": 1.3,
                }]}), encoding="utf-8")
                clone_changed = take_identity(model, "clone:clone-abc:de", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(clone_full["reference"], clone_changed["reference"])
                self.assertNotEqual(clone_full, clone_changed)
                designs_json.write_text(json.dumps({"designs": [{
                    "id": "design-xyz", "instruction": "kalt und langsam", "speed": 1.0,
                    "engine": "omnivoice",
                }]}), encoding="utf-8")
                design_before = take_identity(model, "design:design-xyz:de", "", "de", "Text", ["Text"], {})
                designs_json.write_text(json.dumps({"designs": [{
                    "id": "design-xyz", "instruction": "kalt und langsam", "speed": 1.4,
                    "engine": "omnivoice",
                }]}), encoding="utf-8")
                design_after = take_identity(model, "design:design-xyz:de", "", "de", "Text", ["Text"], {})
                self.assertNotEqual(design_before["reference"], design_after["reference"])

    def test_runtime_build_changes_identity_for_qwen_and_piper(self) -> None:
        model_qwen = {"id": "qwen", "engine": "qwen", "files": [{"path": "models/t.gguf", "role": "talker"}]}
        model_piper = {"id": "piper", "engine": "piper", "files": [{"path": "models/p.onnx"}]}
        with mock.patch.object(
            chapter_store.generation_options, "runtime_identity",
            return_value={"engine": "qwen", "verified": True, "build": "build-one", "dll": "a" * 64},
        ) as first:
            qwen_one = take_identity(model_qwen, "vivian:de", "", "de", "Text", ["Text"], {})
            self.assertTrue(first.called)
        with mock.patch.object(
            chapter_store.generation_options, "runtime_identity",
            return_value={"engine": "qwen", "verified": True, "build": "build-two", "dll": "b" * 64},
        ):
            qwen_two = take_identity(model_qwen, "vivian:de", "", "de", "Text", ["Text"], {})
        self.assertNotEqual(qwen_one["runtime"], qwen_two["runtime"])
        self.assertNotEqual(qwen_one, qwen_two)
        with mock.patch.object(
            chapter_store.generation_options, "runtime_identity",
            return_value={"engine": "piper", "verified": True, "build": "piper 1"},
        ):
            piper_one = take_identity(model_piper, "kerstin", "", "de", "Text", ["Text"], {})
        with mock.patch.object(
            chapter_store.generation_options, "runtime_identity",
            return_value={"engine": "piper", "verified": True, "build": "piper 2"},
        ):
            piper_two = take_identity(model_piper, "kerstin", "", "de", "Text", ["Text"], {})
        self.assertNotEqual(piper_one["runtime"], piper_two["runtime"])

    def test_none_defaults_and_validation(self) -> None:
        a = take_identity("model", None, None, None, None, None, None)
        b = take_identity("model", "", "", "", "", [], {})
        self.assertEqual(a, b)
        with self.assertRaises(ValueError):
            take_identity("m", "v", "i", "de", "t", "kein liste", {})
        with self.assertRaises(ValueError):
            take_identity("m", "v", "i", "de", "t", [1], {})
        with self.assertRaises(ValueError):
            take_identity("m", "v", "i", "de", "t", [], [])
        with self.assertRaises(ValueError):
            take_identity("m", "v", "i", "de", "t", [], {"bad": object()})
        with self.assertRaises(ValueError):
            take_identity("m", "v", "i", "de", 123, [], {})
        with self.assertRaises(ValueError):
            take_identity("m", 5, "i", "de", "t", [], {})
        with self.assertRaises(ValueError):
            take_identity(object(), "v", "i", "de", "t", [], {})


class PreparedFileStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "prepared"
        self.store = PreparedFileStore(root=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_save_list_newest_first_metadata_and_wav(self) -> None:
        first = self.store.save(
            "Erster Eintrag",
            [(pcm(10, 0xAA), 24000), (pcm(5, 0xBB), 24000)],
        )
        long_text = ("Wort " * 80) + "GEHEIM-MARKER " + ("y" * 120)
        normalized = " ".join(long_text.split())
        second = self.store.save(long_text, [(pcm(8, 0xCC), 16000)])
        entries = self.store.list()
        self.assertEqual([entry["id"] for entry in entries], [second["id"], first["id"]])
        entry = entries[0]
        self.assertEqual(
            set(entry),
            {"id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes", "sample_rate"},
        )
        self.assertRegex(entry["id"], r"^file-[0-9a-f]{16}$")
        self.assertEqual(entry["filename"], f"{entry['id']}.wav")
        self.assertEqual(entry["title"], normalized[:80])
        self.assertEqual(entry["preview"], normalized[:200])
        self.assertNotIn("GEHEIM-MARKER", entry["title"])
        self.assertNotIn("GEHEIM-MARKER", entry["preview"])
        datetime.fromisoformat(entry["created_at"])
        self.assertAlmostEqual(entry["duration_seconds"], 8 / 16000, places=6)
        self.assertEqual(entry["sample_rate"], 16000)
        wav = self.store.get_audio(entry["id"])
        self.assertIsNotNone(wav)
        self.assertEqual(entry["size_bytes"], len(wav))
        self.assertEqual((self.root / f"{entry['id']}.wav").stat().st_size, len(wav))
        with wave.open(io.BytesIO(wav), "rb") as reader:
            self.assertEqual((reader.getnchannels(), reader.getsampwidth()), (1, 2))
            self.assertEqual(reader.getframerate(), 16000)
            self.assertEqual(reader.getnframes(), 8)
            self.assertEqual(reader.readframes(8), pcm(8, 0xCC))
        first_wav = self.store.get_audio(first["id"])
        with wave.open(io.BytesIO(first_wav), "rb") as reader:
            self.assertEqual(reader.getframerate(), 24000)
            self.assertEqual(reader.getnframes(), 15)
            self.assertEqual(reader.readframes(15), pcm(10, 0xAA) + pcm(5, 0xBB))
        index_text = (self.root / "index.json").read_text(encoding="utf-8")
        self.assertNotIn("GEHEIM-MARKER", index_text)

    def test_get_audio_delete_missing_and_invalid_ids(self) -> None:
        missing = "file-" + "0" * 16
        self.assertIsNone(self.store.get_audio(missing))
        self.assertFalse(self.store.delete(missing))
        for bad in ("", "../evil", "file-123", "file-" + "g" * 16, "file-" + "0" * 15, 123, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.store.get_audio(bad)
                with self.assertRaises(ValueError):
                    self.store.delete(bad)
        saved = self.store.save("Wird gelöscht.", [(pcm(4, 0x12), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        self.assertTrue(audio_path.is_file())
        self.assertTrue(self.store.delete(saved["id"]))
        self.assertFalse(audio_path.exists())
        self.assertFalse(self.store.delete(saved["id"]))
        self.assertIsNone(self.store.get_audio(saved["id"]))
        self.assertEqual(self.store.list(), [])

    def test_new_store_instance_reuses_index_and_audio_after_restart(self) -> None:
        saved = self.store.save("Neustart.", [(pcm(12, 0x34), 24000)])
        audio = self.store.get_audio(saved["id"])
        reopened = PreparedFileStore(root=self.root)
        self.assertEqual(reopened.list(), self.store.list())
        self.assertEqual(reopened.get_audio(saved["id"]), audio)
        self.assertTrue(reopened.delete(saved["id"]))
        third = PreparedFileStore(root=self.root)
        self.assertEqual(third.list(), [])
        self.assertIsNone(third.get_audio(saved["id"]))

    def test_default_location_follows_paths_cache_dir(self) -> None:
        cache = Path(self._tmp.name) / "dynamic-cache"
        with mock.patch.object(paths, "CACHE_DIR", cache):
            store = PreparedFileStore()
            self.assertEqual(store.base_dir, cache / "prepared_files")
            saved = store.save("Dynamisch.", [(pcm(6, 0x56), 24000)])
            self.assertTrue((cache / "prepared_files" / "index.json").is_file())
            self.assertTrue((cache / "prepared_files" / f"{saved['id']}.wav").is_file())
            reopened = prepared_files.PreparedFileStore()
            self.assertEqual([entry["id"] for entry in reopened.list()], [saved["id"]])
            self.assertEqual(reopened.get_audio(saved["id"]), store.get_audio(saved["id"]))

    def test_save_rejects_invalid_chunks_without_entry(self) -> None:
        bad_inputs = [
            [],
            [(b"\x00", 24000)],
            [(b"\x00\x00", 0)],
            [(b"\x00\x00", True)],
            [(b"\x00\x00", "24000")],
            [("kein bytes", 24000)],
            [("kein Paar",)],
        ]
        for chunks in bad_inputs:
            with self.subTest(chunks=chunks):
                with self.assertRaises(ValueError):
                    self.store.save("Ungültig.", chunks)
        self.assertEqual(self.store.list(), [])

    def test_symlink_audio_is_rejected(self) -> None:
        saved = self.store.save("Link.", [(pcm(4, 0x78), 24000)])
        outside = Path(self._tmp.name) / "outside.wav"
        outside.write_bytes(b"outside")
        link = self.root / f"{saved['id']}.wav"
        with mock.patch.object(prepared_files, "_is_link", side_effect=lambda p: Path(p) == link):
            with self.assertRaises(ValueError):
                self.store.get_audio(saved["id"])
            with self.assertRaises(ValueError):
                self.store.delete(saved["id"])
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertIsNotNone(self.store.get_audio(saved["id"]))

    def test_prepared_filename_pattern_and_explicit_filename(self) -> None:
        fixed = datetime(2026, 12, 22, 10, 30, 0)
        self.assertEqual(prepared_files.prepared_filename(123456, fixed), "2026_12_22_1234.wav")
        self.assertEqual(prepared_files.prepared_filename(42, fixed), "2026_12_22_0042.wav")
        self.assertEqual(prepared_files.prepared_filename(0, fixed), "2026_12_22_0000.wav")
        saved = self.store.save(
            "Mit Dateinamen.", [(pcm(4, 0x21), 24000)], filename="2026_12_22_1234.wav",
        )
        self.assertEqual(saved["filename"], "2026_12_22_1234.wav")
        entry = self.store.list()[0]
        self.assertEqual(entry["filename"], "2026_12_22_1234.wav")
        self.assertEqual(self.store.filename_for(saved["id"]), "2026_12_22_1234.wav")
        self.assertRegex(entry["title"], r"Mit Dateinamen\.")
        with self.assertRaises(ValueError):
            self.store.filename_for("../evil")

    def test_legacy_index_without_filename_falls_back_to_id(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        file_id = "file-" + "a" * 16
        wav = prepared_files._wav_bytes(pcm(3, 0x22), 24000)
        (self.root / f"{file_id}.wav").write_bytes(wav)
        (self.root / "index.json").write_text(json.dumps({
            "version": 1,
            "files": [{
                "id": file_id, "title": "Alt", "preview": "Alt", "created_at": "2026-01-01T00:00:00+00:00",
                "duration_seconds": 3 / 24000, "size_bytes": len(wav), "sample_rate": 24000,
            }],
        }), encoding="utf-8")
        reopened = PreparedFileStore(root=self.root)
        entries = reopened.list()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["filename"], f"{file_id}.wav")
        self.assertEqual(reopened.filename_for(file_id), f"{file_id}.wav")
        self.assertEqual(reopened.get_audio(file_id), wav)

    def test_duplicate_filenames_keep_distinct_audio_and_unsafe_name_falls_back(self) -> None:
        first = self.store.save("Eins.", [(pcm(2, 0x31), 24000)], filename="2026_12_22_1234.wav")
        second = self.store.save("Zwei.", [(pcm(3, 0x32), 24000)], filename="2026_12_22_1234.wav")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["filename"], second["filename"])
        self.assertEqual(self.store.get_audio(first["id"]), prepared_files._wav_bytes(pcm(2, 0x31), 24000))
        self.assertEqual(self.store.get_audio(second["id"]), prepared_files._wav_bytes(pcm(3, 0x32), 24000))
        for bad in ("../evil.wav", 'a"\r\nX-Test: 1.wav', "sub/dir.wav", "kein_wav.txt", ""):
            with self.subTest(bad=bad):
                saved = self.store.save("Unsicher.", [(pcm(2, 0x33), 24000)], filename=bad)
                self.assertEqual(saved["filename"], f"{saved['id']}.wav")


if __name__ == "__main__":
    unittest.main(verbosity=2)
