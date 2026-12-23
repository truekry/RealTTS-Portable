"""Self-tests for the session chapter store (no network, no engines).

Run: python tests/test_chapter_store.py
"""

from __future__ import annotations

import builtins
import errno
import hashlib
import io
import json
import os
import struct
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


def _expected_wav(payload: bytes, sample_rate: int) -> bytes:
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(payload), b"WAVE", b"fmt ", 16, 1, 1, sample_rate,
        sample_rate * 2, 2, 16, b"data", len(payload),
    )
    return header + payload


def save_prepared(store: PreparedFileStore, text: str, chunks, filename: str | None = None) -> dict:
    writer = store.open_writer(text, filename=filename)
    try:
        for chunk_pcm, rate in chunks:
            writer.write_chunk(chunk_pcm, rate)
        return writer.save()
    except BaseException:
        writer.abort()
        raise


def read_audio(store: PreparedFileStore, file_id: str) -> bytes | None:
    info = store.resolve_audio(file_id)
    return None if info is None else info["path"].read_bytes()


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

    def _all_files(self, base=None) -> list[Path]:
        base = self.root if base is None else base
        return [
            path for path in base.rglob("*")
            if path.is_file() and path.name != "session.lock"
        ]

    def _assert_metadata_only(self, store=None) -> None:
        store = self.store if store is None else store
        self.assertEqual(self._all_files(store._base), [])
        self.assertEqual(list(store._base.rglob("*.pcm")), [])
        self.assertEqual(list(store._base.rglob("*.tmp")), [])
        self.assertEqual(list(store._base.rglob("manifest.json")), [])
        self.assertEqual(list(store._base.rglob("ch-*")), [])

    # -- create / list ---------------------------------------------------------------
    def test_default_constructor_creates_and_removes_session(self) -> None:
        with mock.patch.object(chapter_store, "CACHE_DIR", self.root / "cache"):
            default_store = ChapterStore()
            root = default_store._root
            try:
                self.assertEqual(root.parent, self.root / "cache" / "chapter_store")
                self.assertTrue(root.is_dir())
                chapter_id = default_store.create(self.owner, 0)
                self.assertEqual(default_store.list(self.owner)[0]["chapter_id"], chapter_id)
            finally:
                default_store.shutdown()
            self.assertFalse(root.exists())
        with self.assertRaises(ValueError):
            ChapterStore(root=self.root / "bad-clock", clock=123)
        with self.assertRaises(ValueError):
            ChapterStore(root=self.root / "bad-clock", clock=None)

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
        self._assert_metadata_only()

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
        self.store.append(chapter_id, 1, [(memoryview(pcm(30)), 24000)])
        item = self.store.list(self.owner)[0]
        self.assertEqual(item["segments"], 2)
        self.assertEqual(item["bytes"], 40 + 60)
        self._assert_metadata_only()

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
        self._assert_metadata_only()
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
        self.assertEqual(self.store.list(self.owner)[0]["state"], "cancelled")
        self._assert_metadata_only()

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
        self._assert_metadata_only()

    def test_append_and_finish_keep_only_segment_metadata_without_hashing(self) -> None:
        spans = [("Hallo", 0, 5)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence"],
        )
        with mock.patch.object(
            chapter_store.hashlib, "sha256", side_effect=AssertionError("no hashing in store"),
        ):
            self.store.append(chapter_id, 0, [(pcm(30), 24000), (pcm(10), 48000)])
            self.store.finish(chapter_id, backend="cuda")
        chapter = self.store._chapters[chapter_id]
        self.assertEqual(
            chapter.segments,
            [{"index": 0, "bytes": (30 + 10) * 2, "seconds": 30 / 24000 + 10 / 48000}],
        )
        self.assertEqual(chapter.backend, "cuda")
        self.assertIsNone(chapter.pending)
        self._assert_metadata_only()

    # -- fail / cancel / delete ------------------------------------------------------
    def test_fail_sanitizes_error_releases_segments(self) -> None:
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
        self._assert_metadata_only()

    def test_failed_take_error_not_persisted_on_disk(self) -> None:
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
        blob = b"".join(path.read_bytes() for path in self._all_files()).decode("utf-8", "replace")
        self.assertNotIn("BACKEND-SECRET-999", blob)
        self.assertNotIn("internal detail", blob)
        self.assertEqual((self.store._root / "session.lock").stat().st_size, 1)
        self._assert_metadata_only()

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
        with self.assertRaises(ValueError):
            self.store.append(chapter_id, 0, [(pcm(10), 24000)])
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        with self.assertRaises(ValueError):
            self.store.cancel(self.owner, chapter_id)

        queued = self.store.create(self.owner, 0)
        self.store.cancel(self.owner, queued)
        self.assertEqual(
            next(i for i in self.store.list(self.owner) if i["chapter_id"] == queued)["state"],
            "cancelled",
        )
        self._assert_metadata_only()

    def test_terminal_chapters_are_capped_and_removed_notified(self) -> None:
        removed: list[str] = []
        store = self._new_store(
            "terminal-cap", clock=_Clock(), on_remove=removed.append,
        )
        keep_ready = self._make_ready(store, self.owner, [(pcm(10), 24000)])
        created = []
        for index in range(chapter_store.MAX_TERMINAL_CHAPTERS + 3):
            chapter_id = store.create(self.owner, index)
            store.begin(chapter_id, {"v": 1}, [("x", 0, 1)], ["sentence"])
            if index % 2:
                store.cancel(self.owner, chapter_id)
            else:
                store.fail(chapter_id, "kaputt")
            created.append(chapter_id)
        listed = store.list(self.owner)
        by_id = {item["chapter_id"]: item for item in listed}
        self.assertIn(keep_ready, by_id)
        self.assertEqual(by_id[keep_ready]["state"], "ready")
        self.assertEqual(len(listed), chapter_store.MAX_TERMINAL_CHAPTERS + 1)
        expected_terminal = created[-chapter_store.MAX_TERMINAL_CHAPTERS:]
        self.assertEqual({item["chapter_id"] for item in listed}, set(expected_terminal) | {keep_ready})
        for chapter_id in created[:-chapter_store.MAX_TERMINAL_CHAPTERS]:
            self.assertNotIn(chapter_id, by_id)
        self.assertEqual(removed, created[:-chapter_store.MAX_TERMINAL_CHAPTERS])
        self.assertFalse(any((store._root / chapter_id).exists() for chapter_id in created))
        self._assert_metadata_only(store)

    def test_delete_owner_removes_chapter_and_rejects_other_owner(self) -> None:
        removed: list[str] = []
        store = self._new_store("delete-listener", on_remove=removed.append)
        chapter_id = self._make_ready(store, self.owner, [(pcm(50), 24000)])
        with self.assertRaises(ValueError):
            store.delete(self.other, chapter_id)
        self.assertEqual([item["chapter_id"] for item in store.list(self.owner)], [chapter_id])
        store.delete(self.owner, chapter_id)
        self.assertEqual(store.list(self.owner), [])
        self.assertEqual(removed, [chapter_id])
        self._assert_metadata_only(store)
        with self.assertRaises(ValueError):
            store.delete(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            store.delete(self.owner, "unbekannt")
        queued = store.create(self.owner, 0)
        store.delete(self.owner, queued)
        self.assertEqual(removed, [chapter_id, queued])
        self._assert_metadata_only(store)

    def test_ready_takes_are_not_evicted(self) -> None:
        store = self._new_store("ready-retained", clock=_Clock(), on_remove=lambda _id: None)
        ready = [self._make_ready(store, self.owner, [(pcm(50), 24000)]) for _ in range(20)]
        self.assertEqual(
            {item["chapter_id"] for item in store.list(self.owner)}, set(ready),
        )
        self._assert_metadata_only(store)

    # -- finish backend / concurrency -----------------------------------------------
    def test_finish_records_effective_backend(self) -> None:
        spans = [("Hallo", 0, 5)]
        chapter_id, _spans, _ = self._chapter(
            self.store, self.owner, spans=spans, boundaries=["sentence"],
        )
        self.store.append(chapter_id, 0, [(pcm(20), 24000)])
        self.store.finish(chapter_id, backend="cuda")
        self.assertEqual(self.store._chapters[chapter_id].backend, "cuda")
        self._assert_metadata_only()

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
        self.store.finish(chapter_id, backend="vulkan")
        self.assertEqual(self.store._chapters[chapter_id].backend, "vulkan")
        self.assertEqual(self.store.list(self.owner)[0]["state"], "ready")

    def _rendering_complete(self, store=None):
        store = self.store if store is None else store
        spans = [("Hallo", 0, 5), ("Welt", 6, 10)]
        chapter_id, _spans, _ = self._chapter(
            store, self.owner, spans=spans, boundaries=["sentence", "line"],
        )
        store.append(chapter_id, 0, [(pcm(100, 0x11), 24000)])
        store.append(chapter_id, 1, [(pcm(50, 0x22), 24000)])
        return chapter_id

    def test_cancel_or_fail_before_finish_rejects_stale_finish(self) -> None:
        chapter_id = self._rendering_complete()
        self.store.cancel(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner)[0]["state"], "cancelled")

        chapter_id = self._rendering_complete()
        self.store.fail(chapter_id, "kaputt")
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        item = next(i for i in self.store.list(self.owner) if i["chapter_id"] == chapter_id)
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["segments"], 0)

    def test_delete_rejects_later_finish(self) -> None:
        chapter_id = self._rendering_complete()
        self.store.delete(self.owner, chapter_id)
        with self.assertRaises(ValueError):
            self.store.finish(chapter_id)
        self.assertEqual(self.store.list(self.owner), [])
        self._assert_metadata_only()

    # -- shutdown / session cleanup --------------------------------------------------
    def test_two_active_stores_same_root_keep_each_other(self) -> None:
        fresh = self.root / "shared"
        fresh.mkdir()
        first = ChapterStore(root=fresh, clock=_Clock())
        second = ChapterStore(root=fresh, clock=_Clock())
        try:
            first_id = self._make_ready(first, self.owner, [(pcm(50), 24000)])
            first_root = first._root
            first_lock = first_root / "session.lock"
            second_id = self._make_ready(second, self.other, [(pcm(30), 24000)])
            second_root = second._root
            second_lock = second_root / "session.lock"
            self.assertTrue(first_root.is_dir())
            self.assertTrue(second_root.is_dir())
            self.assertTrue(first_lock.is_file())
            self.assertTrue(second_lock.is_file())
            self.assertEqual([i["chapter_id"] for i in first.list(self.owner)], [first_id])
            self.assertEqual([i["chapter_id"] for i in second.list(self.other)], [second_id])
            second.shutdown()
            self.assertTrue(first_root.is_dir())
            self.assertTrue(first_lock.is_file())
            self.assertFalse(second_root.exists())
            self.assertFalse(second_lock.exists())
            self.assertEqual([p for p in fresh.iterdir() if p.is_dir()], [first._root])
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

    def test_shutdown_removes_session_and_rejects_further_operations(self) -> None:
        chapter_id, _spans, _ = self._ready()
        self.assertTrue((self.store._root / "session.lock").is_file())
        self.assertEqual(self._all_files(), [])
        self.store.shutdown()
        self.store.shutdown()  # idempotent
        self.assertFalse(self.store._root.exists())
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

    def test_new_session_does_not_resume_and_cleans_stale_sessions(self) -> None:
        fresh = self.root / "persist"
        fresh.mkdir()
        first = ChapterStore(root=fresh)
        first.create(self.owner, 0)
        first.shutdown()
        self.assertEqual(list(fresh.iterdir()), [])
        second = ChapterStore(root=fresh)
        try:
            self.assertEqual(second.list(self.owner), [])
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

    def test_shutdown_during_blocked_append_cleans_session(self) -> None:
        fresh = self.root / "shutdown-blocked"
        fresh.mkdir()
        store = ChapterStore(root=fresh)
        self._extra_stores.append(store)
        chapter_id = store.create(self.owner, 0)
        store.begin(chapter_id, {"v": 1}, [("x", 0, 1)], ["sentence"])
        got = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def chunks():
            yield pcm(10), 24000
            got.set()
            release.wait(5.0)
            yield pcm(10), 24000

        def worker() -> None:
            try:
                store.append(chapter_id, 0, chunks())
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(got.wait(2.0))
            begin = time.monotonic()
            store.shutdown()
            self.assertLess(time.monotonic() - begin, 1.0)
            self.assertEqual(list(fresh.iterdir()), [])
            self.assertEqual(self._all_files(fresh), [])
        finally:
            release.set()
            thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(list(fresh.rglob("*")), [])

    # -- secret / identity handling --------------------------------------------------
    def test_identity_and_public_metadata_do_not_leak_secrets(self) -> None:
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
        listed = json.dumps(self.store.list(owner), ensure_ascii=False)
        stored_identity = json.dumps(self.store._chapters[chapter_id].identity, ensure_ascii=False)
        blob = b"".join(path.read_bytes() for path in self._all_files()).decode("utf-8", "replace")
        self.assertEqual(blob, "")
        for secret in (
            owner, secret_text, "GEHEI", secret_instruct, secret_voice, secret_spoken,
            "model-SECRET-77", "987654",
        ):
            self.assertNotIn(secret, listed)
            self.assertNotIn(secret, stored_identity)
            self.assertNotIn(secret, blob)
        self.assertEqual(self.store._chapters[chapter_id].identity, identity)
        self._assert_metadata_only()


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

    def _index_read_error(self, exc: BaseException):
        original = Path.read_text
        index_path = self.root / "index.json"

        def read_text(path, *args, **kwargs):
            if Path(path) == index_path:
                raise exc
            return original(path, *args, **kwargs)

        return mock.patch.object(Path, "read_text", read_text)

    def _corrupt_backups(self) -> list[Path]:
        return sorted(self.root.glob("index.json.corrupt-*"))

    def test_unreadable_index_blocks_list_save_delete_and_keeps_entries(self) -> None:
        saved = save_prepared(self.store,"Bleibt.", [(pcm(4, 0x41), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        index_path = self.root / "index.json"
        original_index = index_path.read_bytes()
        with self._index_read_error(PermissionError("locked")):
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                self.store.list()
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                save_prepared(self.store,"Neu.", [(pcm(4, 0x42), 24000)])
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                self.store.resolve_audio(saved["id"])
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                self.store.delete(saved["id"])
        self.assertEqual(index_path.read_bytes(), original_index)
        self.assertTrue(audio_path.is_file())
        self.assertEqual([p.name for p in self.root.glob("*.wav")], [audio_path.name])
        self.assertEqual(self._corrupt_backups(), [])
        entries = self.store.list()
        self.assertEqual([entry["id"] for entry in entries], [saved["id"]])

    def test_corrupt_index_is_backed_up_and_never_overwritten_by_save_or_delete(self) -> None:
        saved = save_prepared(self.store,"Vorhanden.", [(pcm(4, 0x43), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        index_path = self.root / "index.json"
        corrupt = b'{"version": 1, "files": ['
        index_path.write_bytes(corrupt)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        backups = self._corrupt_backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), corrupt)
        self.assertEqual(index_path.read_bytes(), corrupt)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            save_prepared(self.store,"Neu.", [(pcm(4, 0x44), 24000)])
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.delete(saved["id"])
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        self.assertEqual(index_path.read_bytes(), corrupt)
        self.assertTrue(audio_path.is_file())
        self.assertEqual([p.name for p in self.root.glob("*.wav")], [audio_path.name])
        self.assertEqual(len(self._corrupt_backups()), 1)
        self.assertEqual(self._corrupt_backups()[0].read_bytes(), corrupt)

    def test_repeated_reads_on_one_corrupt_index_create_one_backup_per_content(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        index_path = self.root / "index.json"
        first = b'{"version": 1, "files": ['
        index_path.write_bytes(first)
        for _ in range(3):
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                self.store.list()
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            save_prepared(self.store,"Neu.", [(pcm(4, 0x46), 24000)])
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.resolve_audio("file-" + "a" * 16)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.delete("file-" + "a" * 16)
        backups = self._corrupt_backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), first)
        self.assertEqual(index_path.read_bytes(), first)
        self.assertEqual([p.name for p in self.root.glob("*.wav")], [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        second = b'{"version": 1, "files": [{"id": "bad"}]}'
        index_path.write_bytes(second)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        self.assertEqual(len(self._corrupt_backups()), 2)
        self.assertIn(second, [path.read_bytes() for path in self._corrupt_backups()])
        index_path.write_bytes(first)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        self.assertEqual(len(self._corrupt_backups()), 2)

    def test_structurally_invalid_index_is_rejected_and_backed_up(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        index_path = self.root / "index.json"
        valid_id = "file-" + "a" * 16
        contents = (
            json.dumps([]),
            json.dumps({"version": 1}),
            json.dumps({"version": 1, "files": {"x": 1}}),
            json.dumps({"version": 1, "files": ["bad"]}),
            json.dumps({"version": 1, "files": [{"id": "bad"}]}),
            json.dumps({"version": 1, "files": [{"id": valid_id}, {"id": valid_id}]}),
        )
        for content in contents:
            with self.subTest(content=content[:80]):
                index_path.write_text(content, encoding="utf-8")
                with self.assertRaises(prepared_files.PreparedFileIndexError):
                    self.store.list()
                self.assertEqual(index_path.read_text(encoding="utf-8"), content)
        self.assertEqual(len(self._corrupt_backups()), len(contents))

    def test_delete_keeps_audio_when_index_update_fails(self) -> None:
        saved = save_prepared(self.store,"Bleibt bei Fehler.", [(pcm(4, 0x45), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        index_path = self.root / "index.json"
        index_before = index_path.read_bytes()
        with mock.patch.object(self.store, "_write_index", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                self.store.delete(saved["id"])
        self.assertTrue(audio_path.is_file())
        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual([entry["id"] for entry in self.store.list()], [saved["id"]])
        self.assertEqual(list(self.root.glob(".*")), [])
        self.assertTrue(self.store.delete(saved["id"]))
        self.assertFalse(audio_path.exists())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_delete_locked_wav_keeps_entry_file_and_index(self) -> None:
        saved = save_prepared(self.store,"Gesperrt.", [(pcm(4, 0x47), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        index_path = self.root / "index.json"
        index_before = index_path.read_bytes()
        real_replace = os.replace

        def locked_replace(src, dst):
            if Path(src) == audio_path:
                raise PermissionError("locked")
            return real_replace(src, dst)

        with mock.patch.object(prepared_files.os, "replace", side_effect=locked_replace):
            with self.assertRaises(PermissionError):
                self.store.delete(saved["id"])
        self.assertTrue(audio_path.is_file())
        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual([entry["id"] for entry in self.store.list()], [saved["id"]])
        self.assertEqual(list(self.root.glob(".*")), [])
        self.assertTrue(self.store.delete(saved["id"]))
        self.assertFalse(audio_path.exists())
        self.assertEqual(self.store.list(), [])

    def test_delete_handles_missing_entry_or_missing_file(self) -> None:
        saved = save_prepared(self.store,"Ohne Datei.", [(pcm(4, 0x48), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        audio_path.unlink()
        self.assertTrue(self.store.delete(saved["id"]))
        self.assertEqual(self.store.list(), [])
        orphan_id = "file-" + "b" * 16
        orphan_path = self.root / f"{orphan_id}.wav"
        orphan_path.write_bytes(_expected_wav(pcm(2, 0x49), 24000))
        self.assertTrue(self.store.delete(orphan_id))
        self.assertFalse(orphan_path.exists())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_save_list_newest_first_metadata_and_wav(self) -> None:
        first = save_prepared(
            self.store, "Erster Eintrag",
            [(pcm(10, 0xAA), 24000), (pcm(5, 0xBB), 24000)],
        )
        long_text = ("Wort " * 80) + "GEHEIM-MARKER " + ("y" * 120)
        normalized = " ".join(long_text.split())
        second = save_prepared(self.store,long_text, [(pcm(8, 0xCC), 16000)])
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
        wav = read_audio(self.store, entry["id"])
        self.assertIsNotNone(wav)
        self.assertEqual(entry["size_bytes"], len(wav))
        self.assertEqual((self.root / f"{entry['id']}.wav").stat().st_size, len(wav))
        with wave.open(io.BytesIO(wav), "rb") as reader:
            self.assertEqual((reader.getnchannels(), reader.getsampwidth()), (1, 2))
            self.assertEqual(reader.getframerate(), 16000)
            self.assertEqual(reader.getnframes(), 8)
            self.assertEqual(reader.readframes(8), pcm(8, 0xCC))
        first_wav = read_audio(self.store, first["id"])
        with wave.open(io.BytesIO(first_wav), "rb") as reader:
            self.assertEqual(reader.getframerate(), 24000)
            self.assertEqual(reader.getnframes(), 15)
            self.assertEqual(reader.readframes(15), pcm(10, 0xAA) + pcm(5, 0xBB))
        index_text = (self.root / "index.json").read_text(encoding="utf-8")
        self.assertNotIn("GEHEIM-MARKER", index_text)

    def test_resolve_delete_missing_and_invalid_ids(self) -> None:
        missing = "file-" + "0" * 16
        self.assertIsNone(self.store.resolve_audio(missing))
        self.assertFalse(self.store.delete(missing))
        for bad in ("", "../evil", "file-123", "file-" + "g" * 16, "file-" + "0" * 15, 123, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.store.resolve_audio(bad)
                with self.assertRaises(ValueError):
                    self.store.delete(bad)
        saved = save_prepared(self.store,"Wird gelöscht.", [(pcm(4, 0x12), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        self.assertTrue(audio_path.is_file())
        self.assertTrue(self.store.delete(saved["id"]))
        self.assertFalse(audio_path.exists())
        self.assertEqual(list(self.root.glob(".*")), [])
        self.assertFalse(self.store.delete(saved["id"]))
        self.assertIsNone(self.store.resolve_audio(saved["id"]))
        self.assertEqual(self.store.list(), [])

    def test_new_store_instance_reuses_index_and_audio_after_restart(self) -> None:
        saved = save_prepared(self.store,"Neustart.", [(pcm(12, 0x34), 24000)])
        audio = read_audio(self.store, saved["id"])
        reopened = PreparedFileStore(root=self.root)
        self.assertEqual(reopened.list(), self.store.list())
        self.assertEqual(read_audio(reopened, saved["id"]), audio)
        self.assertTrue(reopened.delete(saved["id"]))
        third = PreparedFileStore(root=self.root)
        self.assertEqual(third.list(), [])
        self.assertIsNone(third.resolve_audio(saved["id"]))

    def test_default_location_follows_paths_cache_dir(self) -> None:
        cache = Path(self._tmp.name) / "dynamic-cache"
        with mock.patch.object(paths, "CACHE_DIR", cache):
            store = PreparedFileStore()
            self.assertEqual(store.base_dir, cache / "prepared_files")
            saved = save_prepared(store, "Dynamisch.", [(pcm(6, 0x56), 24000)])
            self.assertTrue((cache / "prepared_files" / "index.json").is_file())
            self.assertTrue((cache / "prepared_files" / f"{saved['id']}.wav").is_file())
            reopened = prepared_files.PreparedFileStore()
            self.assertEqual([entry["id"] for entry in reopened.list()], [saved["id"]])
            self.assertEqual(read_audio(reopened, saved["id"]), read_audio(store, saved["id"]))

    def test_new_store_removes_crash_temp_files_and_keeps_real_data(self) -> None:
        saved = save_prepared(self.store,"Bleibt.", [(pcm(4, 0x51), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        audio_before = audio_path.read_bytes()
        index_path = self.root / "index.json"
        index_before = index_path.read_bytes()
        backup = self.root / "index.json.corrupt-0123456789abcdef"
        backup.write_bytes(b"kaputte Sicherung")
        foreign = self.root / "fremd.txt"
        foreign.write_bytes(b"fremd")
        hidden_foreign = self.root / ".fremd.tmp"
        hidden_foreign.write_bytes(b"fremd")
        directory = self.root / ".pending-kein.tmp"
        directory.mkdir()
        stale = [
            self.root / ".pending-1234abcd.tmp",
            self.root / ".index.json.ab12cd34.tmp",
            self.root / f".{saved['id']}.wav.0123abcd.tmp",
        ]
        for path in stale:
            path.write_bytes(b"crash leftover")
        reopened = PreparedFileStore(root=self.root)
        for path in stale:
            self.assertFalse(path.exists(), path.name)
        self.assertTrue(directory.is_dir())
        self.assertEqual(audio_path.read_bytes(), audio_before)
        self.assertEqual(index_path.read_bytes(), index_before)
        self.assertEqual(backup.read_bytes(), b"kaputte Sicherung")
        self.assertEqual(foreign.read_bytes(), b"fremd")
        self.assertEqual(hidden_foreign.read_bytes(), b"fremd")
        self.assertEqual([entry["id"] for entry in reopened.list()], [saved["id"]])

    def test_new_store_removes_unreferenced_final_wavs_and_keeps_referenced(self) -> None:
        saved = save_prepared(self.store,"Bleibt.", [(pcm(4, 0x52), 24000)])
        kept_path = self.root / f"{saved['id']}.wav"
        kept_bytes = kept_path.read_bytes()
        orphan_path = self.root / ("file-" + "c" * 16 + ".wav")
        orphan_path.write_bytes(_expected_wav(pcm(2, 0x53), 24000))
        backup = self.root / "index.json.corrupt-0123456789abcdef"
        backup.write_bytes(b"kaputte Sicherung")
        foreign_wav = self.root / "not-a-prepared-file.wav"
        foreign_wav.write_bytes(b"fremd")
        foreign_txt = self.root / "fremd.txt"
        foreign_txt.write_bytes(b"fremd")
        reopened = PreparedFileStore(root=self.root)
        self.assertFalse(orphan_path.exists())
        self.assertTrue(kept_path.is_file())
        self.assertEqual(kept_path.read_bytes(), kept_bytes)
        self.assertEqual(read_audio(reopened, saved["id"]), kept_bytes)
        self.assertEqual(backup.read_bytes(), b"kaputte Sicherung")
        self.assertEqual(foreign_wav.read_bytes(), b"fremd")
        self.assertEqual(foreign_txt.read_bytes(), b"fremd")
        self.assertEqual([entry["id"] for entry in reopened.list()], [saved["id"]])

    def test_missing_index_preserves_saved_wavs_until_restored(self) -> None:
        saved = save_prepared(self.store, "Bleibt.", [(pcm(2, 0x54), 24000)])
        audio = read_audio(self.store, saved["id"])
        index = self.root / "index.json"
        backup = index.rename(self.root / "index.backup")
        reopened = PreparedFileStore(root=self.root)
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            reopened.list()
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            save_prepared(reopened, "Neu.", [(pcm(2, 0x55), 24000)])
        self.assertFalse(index.exists())
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        backup.rename(index)
        self.assertEqual(read_audio(reopened, saved["id"]), audio)

    def test_missing_index_with_unreadable_directory_blocks_and_keeps_wavs(self) -> None:
        saved = save_prepared(self.store, "Bleibt.", [(pcm(4, 0x79), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        audio_bytes = audio_path.read_bytes()
        index_path = self.root / "index.json"
        index_bytes = index_path.read_bytes()
        index_path.unlink()
        original_iterdir = Path.iterdir

        def locked_iterdir(path):
            if Path(path) == self.root:
                raise PermissionError("gesperrt")
            return original_iterdir(path)

        with mock.patch.object(Path, "iterdir", locked_iterdir):
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                self.store.list()
            with self.assertRaises(prepared_files.PreparedFileIndexError):
                save_prepared(self.store, "Neu.", [(pcm(4, 0x7A), 24000)])
            PreparedFileStore(root=self.root)
            self.assertFalse(index_path.exists())
            self.assertEqual(list(self.root.glob(".pending-*")), [])
        self.assertTrue(audio_path.is_file())
        self.assertEqual(audio_path.read_bytes(), audio_bytes)
        self.assertFalse(index_path.exists())
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        index_path.write_bytes(index_bytes)
        self.assertEqual([entry["id"] for entry in self.store.list()], [saved["id"]])

    def test_startup_cleanup_never_deletes_wavs_without_index_even_on_late_readable_dir(
        self,
    ) -> None:
        saved = save_prepared(self.store, "Bleibt.", [(pcm(4, 0x7B), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        audio_bytes = audio_path.read_bytes()
        index_path = self.root / "index.json"
        index_path.unlink()
        original_iterdir = Path.iterdir
        base = self.root
        calls = 0

        def flaky_iterdir(path):
            nonlocal calls
            if Path(path) == base:
                calls += 1
                if calls == 1:
                    return iter(())
            return original_iterdir(path)

        with mock.patch.object(Path, "iterdir", flaky_iterdir):
            PreparedFileStore(root=self.root)
        PreparedFileStore(root=self.root)
        self.assertTrue(audio_path.is_file())
        self.assertEqual(audio_path.read_bytes(), audio_bytes)
        self.assertFalse(index_path.exists())
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            self.store.list()
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            save_prepared(self.store, "Neu.", [(pcm(4, 0x7C), 24000)])
        self.assertTrue(audio_path.is_file())
        self.assertFalse(index_path.exists())

    def test_first_save_writes_index_before_wav_and_empty_index_cleans_first_render_orphan(
        self,
    ) -> None:
        index_path = self.root / "index.json"
        index_seen_before_wav = []
        real_replace = os.replace

        def watch_replace(src, dst):
            if Path(dst).suffix == ".wav" and Path(src).name.startswith(".pending-"):
                index_seen_before_wav.append(index_path.is_file())
            return real_replace(src, dst)

        with mock.patch.object(prepared_files.os, "replace", side_effect=watch_replace):
            saved = save_prepared(self.store, "Erster.", [(pcm(2, 0x7D), 24000)])
        self.assertEqual(index_seen_before_wav, [True])
        self.assertEqual([entry["id"] for entry in self.store.list()], [saved["id"]])

        crash_root = self.root / "crash"
        crash_root.mkdir()
        (crash_root / "index.json").write_text(
            json.dumps({"version": 1, "files": []}), encoding="utf-8",
        )
        orphan = crash_root / ("file-" + "d" * 16 + ".wav")
        orphan.write_bytes(_expected_wav(pcm(2, 0x7E), 24000))
        reopened = PreparedFileStore(root=crash_root)
        self.assertFalse(orphan.exists())
        self.assertEqual(reopened.list(), [])

    def test_new_store_with_corrupt_or_unreadable_index_keeps_final_wavs(self) -> None:
        saved = save_prepared(self.store,"Bleibt.", [(pcm(4, 0x55), 24000)])
        audio_path = self.root / f"{saved['id']}.wav"
        orphan_path = self.root / ("file-" + "e" * 16 + ".wav")
        orphan_path.write_bytes(_expected_wav(pcm(2, 0x56), 24000))
        audio_bytes = audio_path.read_bytes()
        index_path = self.root / "index.json"
        corrupt = b'{"version": 1, "files": ['
        index_path.write_bytes(corrupt)
        PreparedFileStore(root=self.root)
        self.assertTrue(audio_path.is_file())
        self.assertTrue(orphan_path.is_file())
        self.assertEqual(audio_path.read_bytes(), audio_bytes)
        self.assertEqual(index_path.read_bytes(), corrupt)

        index_path.write_bytes(json.dumps({"version": 1, "files": []}).encode("utf-8"))
        with self._index_read_error(PermissionError("locked")):
            PreparedFileStore(root=self.root)
        self.assertTrue(audio_path.is_file())
        self.assertTrue(orphan_path.is_file())

    def test_store_init_survives_missing_base_and_cleanup_errors(self) -> None:
        missing = PreparedFileStore(root=Path(self._tmp.name) / "fehlt")
        self.assertFalse(missing.base_dir.exists())
        self.root.mkdir(parents=True, exist_ok=True)
        leftover = self.root / ".pending-bleibt.tmp"
        leftover.write_bytes(b"gesperrt")
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("gesperrt")):
            PreparedFileStore(root=self.root)
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("gesperrt")):
            PreparedFileStore(root=self.root)
        self.assertTrue(leftover.is_file())

    def test_writer_rejects_invalid_chunks_without_entry(self) -> None:
        bad_chunks = [
            (b"\x00", 24000),
            (b"\x00\x00", 0),
            (b"\x00\x00", True),
            (b"\x00\x00", "24000"),
            ("kein bytes", 24000),
        ]
        for bad_pcm, rate in bad_chunks:
            with self.subTest(chunk=(bad_pcm, rate)):
                writer = self.store.open_writer("Ungültig.")
                with self.assertRaises(ValueError):
                    writer.write_chunk(bad_pcm, rate)
                writer.abort()
        writer = self.store.open_writer("Leer.")
        with self.assertRaises(ValueError):
            writer.save()
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_writer_streams_chunks_to_temp_and_commits(self) -> None:
        writer = self.store.open_writer("Streaming.", filename="2026_12_22_1234.wav")
        writer.write_chunk(pcm(4, 0x51), 24000)
        temps = list(self.root.glob(".pending-*.tmp"))
        self.assertEqual(len(temps), 1)
        writer.write_chunk(pcm(2, 0x52), 24000)
        entry = writer.save()
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        self.assertEqual(entry["duration_seconds"], 6 / 24000)
        self.assertEqual(entry["size_bytes"], 44 + 12)
        saved = self.store.resolve_audio(entry["id"])
        self.assertIsNotNone(saved)
        self.assertEqual(saved["path"], self.root / f"{entry['id']}.wav")
        self.assertEqual(saved["filename"], "2026_12_22_1234.wav")
        self.assertEqual(saved["size_bytes"], 44 + 12)
        self.assertEqual(saved["path"].read_bytes(), _expected_wav(pcm(4, 0x51) + pcm(2, 0x52), 24000))

    def test_writer_resamples_later_chunks_to_first_rate(self) -> None:
        writer = self.store.open_writer("Resample.")
        writer.write_chunk(pcm(4, 0x61), 16000)
        later = prepared_files.resample_pcm16(pcm(6, 0x62), 24000, 16000)
        writer.write_chunk(pcm(6, 0x62), 24000)
        entry = writer.save()
        self.assertEqual(entry["sample_rate"], 16000)
        self.assertAlmostEqual(entry["duration_seconds"], 4 / 16000 + 6 / 24000, places=6)
        saved = read_audio(self.store, entry["id"])
        with wave.open(io.BytesIO(saved), "rb") as reader:
            self.assertEqual(reader.getframerate(), 16000)
            self.assertEqual(reader.readframes(reader.getnframes()), pcm(4, 0x61) + later)

    def test_save_iterates_generator_and_cleans_up_on_error(self) -> None:
        def chunks():
            yield (pcm(4, 0x63), 24000)
            yield (b"\x00", 24000)

        with self.assertRaises(ValueError):
            save_prepared(self.store,"Generator.", chunks())
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_save_index_failure_cleans_audio_and_temp(self) -> None:
        with mock.patch.object(self.store, "_write_index", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                save_prepared(self.store,"Fehler.", [(pcm(4, 0x64), 24000)])
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_save_against_corrupt_index_leaves_no_wav_or_temp(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        index_path = self.root / "index.json"
        index_path.write_bytes(b'{"version": 1, "files": [')
        with self.assertRaises(prepared_files.PreparedFileIndexError):
            save_prepared(self.store,"Kaputt.", [(pcm(4, 0x65), 24000)])
        self.assertEqual(index_path.read_bytes(), b'{"version": 1, "files": [')
        self.assertEqual(len(self._corrupt_backups()), 1)
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_prepared_text_length_is_capped(self) -> None:
        huge = "x" * (prepared_files.MAX_PREPARED_TEXT_CHARS + 1)
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            save_prepared(self.store,huge, [(pcm(4, 0x66), 24000)])
        self.assertEqual(str(ctx.exception), prepared_files.TEXT_TOO_LONG_MESSAGE)
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            self.store.open_writer(huge)
        self.assertEqual(str(ctx.exception), prepared_files.TEXT_TOO_LONG_MESSAGE)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_streaming_byte_and_duration_ceilings_clean_up_temp(self) -> None:
        with mock.patch.object(prepared_files, "MAX_PREPARED_AUDIO_BYTES", 16):
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                save_prepared(self.store,"Bytes.", [(pcm(16, 0x67), 24000)])
        self.assertEqual(str(ctx.exception), prepared_files.AUDIO_TOO_LONG_MESSAGE)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])
        with mock.patch.object(prepared_files, "MAX_PREPARED_DURATION_SECONDS", 0.001):
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                save_prepared(self.store,"Dauer.", [(pcm(100, 0x68), 24000)])
        self.assertEqual(str(ctx.exception), prepared_files.AUDIO_TOO_LONG_MESSAGE)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_symlink_audio_is_rejected(self) -> None:
        saved = save_prepared(self.store,"Link.", [(pcm(4, 0x78), 24000)])
        outside = Path(self._tmp.name) / "outside.wav"
        outside.write_bytes(b"outside")
        link = self.root / f"{saved['id']}.wav"
        with mock.patch.object(prepared_files, "_is_link", side_effect=lambda p: Path(p) == link):
            with self.assertRaises(ValueError):
                self.store.resolve_audio(saved["id"])
            with self.assertRaises(ValueError):
                self.store.delete(saved["id"])
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertIsNotNone(self.store.resolve_audio(saved["id"]))

    def test_prepared_filename_pattern_and_explicit_filename(self) -> None:
        fixed = datetime(2026, 12, 22, 10, 30, 0)
        self.assertEqual(prepared_files.prepared_filename(123456, fixed), "2026_12_22_123456.wav")
        self.assertEqual(prepared_files.prepared_filename(42, fixed), "2026_12_22_0042.wav")
        self.assertEqual(prepared_files.prepared_filename(0, fixed), "2026_12_22_0000.wav")
        self.assertEqual(
            prepared_files.prepared_filename(1234000000, fixed),
            "2026_12_22_1234000000.wav",
        )
        self.assertEqual(
            prepared_files.prepared_filename(1234999999, fixed),
            "2026_12_22_1234999999.wav",
        )
        saved = save_prepared(self.store,
            "Mit Dateinamen.", [(pcm(4, 0x21), 24000)], filename="2026_12_22_1234.wav",
        )
        self.assertEqual(saved["filename"], "2026_12_22_1234.wav")
        entry = self.store.list()[0]
        self.assertEqual(entry["filename"], "2026_12_22_1234.wav")
        self.assertEqual(self.store.resolve_audio(saved["id"])["filename"], "2026_12_22_1234.wav")
        self.assertRegex(entry["title"], r"Mit Dateinamen\.")
        with self.assertRaises(ValueError):
            self.store.resolve_audio("../evil")

    def test_seeds_sharing_first_four_digits_save_distinct_readable_files(self) -> None:
        fixed = datetime(2026, 12, 23, 10, 0, 0)
        name_a = prepared_files.prepared_filename(1234000000, fixed)
        name_b = prepared_files.prepared_filename(1234999999, fixed)
        self.assertEqual(name_a, "2026_12_23_1234000000.wav")
        self.assertEqual(name_b, "2026_12_23_1234999999.wav")
        self.assertNotEqual(name_a, name_b)
        first = save_prepared(self.store,"Eins.", [(pcm(2, 0x71), 24000)], filename=name_a)
        second = save_prepared(self.store,"Zwei.", [(pcm(2, 0x72), 24000)], filename=name_b)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["filename"], name_a)
        self.assertEqual(second["filename"], name_b)
        self.assertEqual(self.store.resolve_audio(first["id"])["filename"], name_a)
        self.assertEqual(self.store.resolve_audio(second["id"])["filename"], name_b)
        self.assertEqual(read_audio(self.store, first["id"]), _expected_wav(pcm(2, 0x71), 24000))
        self.assertEqual(read_audio(self.store, second["id"]), _expected_wav(pcm(2, 0x72), 24000))
        self.assertEqual([entry["filename"] for entry in self.store.list()], [name_b, name_a])

    def test_legacy_index_without_filename_falls_back_to_id(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        file_id = "file-" + "a" * 16
        wav = _expected_wav(pcm(3, 0x22), 24000)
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
        self.assertEqual(reopened.resolve_audio(file_id)["filename"], f"{file_id}.wav")
        self.assertEqual(read_audio(reopened, file_id), wav)

    def test_duplicate_filenames_keep_distinct_audio_and_unsafe_name_falls_back(self) -> None:
        first = save_prepared(self.store,"Eins.", [(pcm(2, 0x31), 24000)], filename="2026_12_22_1234.wav")
        second = save_prepared(self.store,"Zwei.", [(pcm(3, 0x32), 24000)], filename="2026_12_22_1234.wav")
        third = save_prepared(self.store,"Drei.", [(pcm(4, 0x35), 24000)], filename="2026_12_22_1234.wav")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["filename"], "2026_12_22_1234.wav")
        self.assertEqual(second["filename"], "2026_12_22_1234-2.wav")
        self.assertEqual(third["filename"], "2026_12_22_1234-3.wav")
        self.assertEqual(len({first["filename"], second["filename"], third["filename"]}), 3)
        for entry, payload in (
            (first, pcm(2, 0x31)),
            (second, pcm(3, 0x32)),
            (third, pcm(4, 0x35)),
        ):
            self.assertEqual(entry["filename"], self.store.resolve_audio(entry["id"])["filename"])
            self.assertEqual(read_audio(self.store, entry["id"]), _expected_wav(payload, 24000))
        for bad in ("../evil.wav", 'a"\r\nX-Test: 1.wav', "sub/dir.wav", "kein_wav.txt", ""):
            with self.subTest(bad=bad):
                saved = save_prepared(self.store,"Unsicher.", [(pcm(2, 0x33), 24000)], filename=bad)
                self.assertEqual(saved["filename"], f"{saved['id']}.wav")

    def test_deduplicated_filename_avoids_existing_suffix_and_stays_safe(self) -> None:
        long_name = "A" * 116 + ".wav"
        self.assertEqual(len(long_name), 120)
        first = save_prepared(self.store,"Lang.", [(pcm(2, 0x36), 24000)], filename=long_name)
        second = save_prepared(self.store,"Lang2.", [(pcm(2, 0x37), 24000)], filename=long_name)
        third = save_prepared(self.store,"Lang3.", [(pcm(2, 0x3B), 24000)], filename=long_name)
        self.assertEqual(first["filename"], long_name)
        self.assertNotEqual(first["filename"], second["filename"])
        self.assertNotEqual(second["filename"], third["filename"])
        for entry in (first, second, third):
            self.assertLessEqual(len(entry["filename"]), 120)
            self.assertRegex(entry["filename"], r"^[0-9A-Za-z_-]{1,120}\.wav$")
            self.assertEqual(prepared_files.safe_filename(entry["filename"], "fallback"), entry["filename"])
        base = save_prepared(self.store,"Basis.", [(pcm(2, 0x38), 24000)], filename="name.wav")
        taken = save_prepared(self.store,"Zwei.", [(pcm(2, 0x39), 24000)], filename="name-2.wav")
        duplicate = save_prepared(self.store,"Drei.", [(pcm(2, 0x3A), 24000)], filename="name.wav")
        self.assertEqual(base["filename"], "name.wav")
        self.assertEqual(taken["filename"], "name-2.wav")
        self.assertEqual(duplicate["filename"], "name-3.wav")
        self.assertEqual(
            len({base["filename"], taken["filename"], duplicate["filename"]}), 3,
        )
        for entry, fill in ((base, 0x38), (taken, 0x39), (duplicate, 0x3A)):
            self.assertEqual(read_audio(self.store, entry["id"]), _expected_wav(pcm(2, fill), 24000))
        overlong = save_prepared(self.store,"Zu lang.", [(pcm(2, 0x3C), 24000)], filename="A" * 120 + ".wav")
        self.assertEqual(overlong["filename"], f"{overlong['id']}.wav")

    # -- total quota / free-space reserve ---------------------------------------------
    def test_prepared_quota_defaults_and_validation(self) -> None:
        self.assertEqual(prepared_files.DEFAULT_MAX_TOTAL_BYTES, 4 * 1024 ** 3)
        self.assertEqual(prepared_files.DEFAULT_MIN_FREE_BYTES, 512 * 1024 ** 2)
        self.assertEqual(self.store.max_total_bytes, 4 * 1024 ** 3)
        self.assertEqual(self.store.min_free_bytes, 512 * 1024 ** 2)
        unlimited = PreparedFileStore(root=self.root, max_total_bytes=None, min_free_bytes=0)
        self.assertIsNone(unlimited.max_total_bytes)
        self.assertEqual(unlimited.min_free_bytes, 0)
        for bad in (-1, True, 1.5, "100"):
            with self.assertRaises(ValueError):
                PreparedFileStore(root=self.root, max_total_bytes=bad)
        for bad in (-1, True, 1.5, "100", None):
            with self.assertRaises(ValueError):
                PreparedFileStore(root=self.root, min_free_bytes=bad)

    def test_prepared_free_space_reserve_blocks_open_and_streaming_and_cleans_temp(self) -> None:
        limited = PreparedFileStore(root=self.root, min_free_bytes=100)

        def usage(free):
            return SimpleNamespace(total=1000, used=1000 - free, free=free)

        # Unknown free space is refused and leaves no temp file.
        with mock.patch.object(prepared_files.shutil, "disk_usage", side_effect=OSError("nope")):
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                save_prepared(limited, "Unbekannt.", [(pcm(10, 0x11), 24000)])
            self.assertEqual(str(ctx.exception), prepared_files.FREE_SPACE_UNKNOWN_MESSAGE)
            with self.assertRaises(prepared_files.PreparedFileLimitError):
                limited.open_writer("Unbekannt.")
        self.assertEqual(limited.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

        # Early check before any temp file exists (44-byte header counts against reserve).
        with mock.patch.object(prepared_files.shutil, "disk_usage", return_value=usage(120)):
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                limited.open_writer("Zu wenig.")
            self.assertEqual(str(ctx.exception), prepared_files.FREE_SPACE_LOW_MESSAGE)
        self.assertEqual(limited.list(), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

        # Open succeeds (150 - 44 >= 100), then the second chunk crosses the recheck window.
        free_values = [150, 150, 70]

        def fake_usage(_path):
            value = free_values.pop(0) if free_values else 1000
            return usage(value)

        with mock.patch.object(prepared_files, "FREE_SPACE_RECHECK_BYTES", 16), \
                mock.patch.object(prepared_files.shutil, "disk_usage", side_effect=fake_usage):
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                save_prepared(limited, "Chunks.", [(pcm(10, 0x12), 24000), (pcm(10, 0x13), 24000)])
            self.assertEqual(str(ctx.exception), prepared_files.FREE_SPACE_LOW_MESSAGE)
        self.assertEqual(limited.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

        # Sufficient free space still saves normally.
        with mock.patch.object(prepared_files.shutil, "disk_usage", return_value=usage(10000)):
            saved = save_prepared(limited, "Passt.", [(pcm(10, 0x14), 24000)])
        self.assertEqual([entry["id"] for entry in limited.list()], [saved["id"]])

    def test_prepared_free_space_check_is_cached_between_rechecks(self) -> None:
        limited = PreparedFileStore(root=self.root, min_free_bytes=100)

        def usage(free):
            return SimpleNamespace(total=1000, used=1000 - free, free=free)

        calls = 0
        free_value = [10000]

        def fake_usage(_path):
            nonlocal calls
            calls += 1
            return usage(free_value[0])

        clock = [0.0]
        with mock.patch.object(prepared_files.shutil, "disk_usage", side_effect=fake_usage), \
                mock.patch.object(prepared_files.time, "monotonic", new=lambda: clock[0]):
            writer = limited.open_writer("Viele Chunks.")
            self.assertEqual(calls, 1)
            for index in range(100):
                writer.write_chunk(pcm(4, 0x10 + index), 24000)
            self.assertEqual(calls, 2)
            clock[0] += prepared_files.FREE_SPACE_RECHECK_SECONDS + 0.1
            writer.write_chunk(pcm(4, 0x80), 24000)
            self.assertEqual(calls, 3)
            free_value[0] = 50
            clock[0] += prepared_files.FREE_SPACE_RECHECK_SECONDS + 0.1
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                writer.write_chunk(pcm(4, 0x81), 24000)
            self.assertEqual(str(ctx.exception), prepared_files.FREE_SPACE_LOW_MESSAGE)
            writer.abort()
        self.assertEqual(limited.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

        # The byte window triggers a recheck even within the time window.
        byte_store = PreparedFileStore(root=self.root / "bytes", min_free_bytes=100)
        calls = 0
        free_value[0] = 10000
        with mock.patch.object(prepared_files, "FREE_SPACE_RECHECK_BYTES", 16), \
                mock.patch.object(prepared_files.shutil, "disk_usage", side_effect=fake_usage):
            writer = byte_store.open_writer("Byte-Fenster.")
            self.assertEqual(calls, 1)
            writer.write_chunk(pcm(4, 0x90), 24000)  # first write always checks
            self.assertEqual(calls, 2)
            writer.write_chunk(pcm(4, 0x91), 24000)  # 8 unchecked bytes stay cached
            self.assertEqual(calls, 2)
            free_value[0] = 50
            with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
                writer.write_chunk(pcm(4, 0x92), 24000)  # 16 bytes >= window -> recheck
            self.assertEqual(str(ctx.exception), prepared_files.FREE_SPACE_LOW_MESSAGE)
            writer.abort()
        self.assertEqual(byte_store.list(), [])
        self.assertEqual(list((self.root / "bytes").glob("*.wav")), [])
        self.assertEqual(list((self.root / "bytes").glob(".pending-*")), [])

    def test_prepared_total_quota_rejects_new_and_keeps_existing(self) -> None:
        size = prepared_files._WAV_HEADER_BYTES + len(pcm(10, 0x11))  # 64 bytes
        store = PreparedFileStore(
            root=self.root, max_total_bytes=size * 2, min_free_bytes=0,
        )
        first = save_prepared(store, "Alt.", [(pcm(10, 0x11), 24000)], filename="alt.wav")
        second = save_prepared(store, "Mittel.", [(pcm(10, 0x12), 24000)], filename="mittel.wav")
        first_path = self.root / f"{first['id']}.wav"
        second_path = self.root / f"{second['id']}.wav"
        first_bytes = first_path.read_bytes()
        second_bytes = second_path.read_bytes()
        index_before = (self.root / "index.json").read_bytes()
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            save_prepared(store, "Neu.", [(pcm(10, 0x13), 24000)], filename="neu.wav")
        self.assertEqual(str(ctx.exception), prepared_files.TOTAL_QUOTA_EXCEEDED_MESSAGE)
        self.assertEqual([entry["id"] for entry in store.list()], [second["id"], first["id"]])
        self.assertEqual((self.root / "index.json").read_bytes(), index_before)
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(second_path.read_bytes(), second_bytes)
        self.assertEqual(
            {path.name for path in self.root.glob("*.wav")},
            {first_path.name, second_path.name},
        )
        self.assertEqual(list(self.root.glob(".*")), [])

        # Files are only removed by explicit deletion, after which a new save fits again.
        self.assertTrue(store.delete(first["id"]))
        third = save_prepared(store, "Neu.", [(pcm(10, 0x13), 24000)], filename="neu.wav")
        self.assertEqual([entry["id"] for entry in store.list()], [third["id"], second["id"]])
        self.assertFalse(first_path.exists())
        self.assertEqual(read_audio(store, third["id"]), _expected_wav(pcm(10, 0x13), 24000))
        self.assertEqual(list(self.root.glob(".*")), [])

    def test_prepared_total_quota_is_enforced_while_streaming_chunks(self) -> None:
        store = PreparedFileStore(root=self.root, max_total_bytes=64, min_free_bytes=0)
        writer = store.open_writer("Stream.")
        writer.write_chunk(pcm(10, 0x11), 24000)  # 44 + 20 = 64 bytes
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            writer.write_chunk(pcm(1, 0x12), 24000)
        self.assertEqual(str(ctx.exception), prepared_files.TOTAL_QUOTA_EXCEEDED_MESSAGE)
        writer.abort()
        self.assertEqual(store.list(), [])
        self.assertEqual(list(self.root.glob("*.wav")), [])
        self.assertEqual(list(self.root.glob(".pending-*")), [])

    def test_prepared_single_file_over_total_quota_fails_without_evicting(self) -> None:
        roomy = PreparedFileStore(root=self.root, max_total_bytes=1000, min_free_bytes=0)
        old = save_prepared(roomy, "Bleibt.", [(pcm(10, 0x21), 24000)])
        old_path = self.root / f"{old['id']}.wav"
        old_bytes = old_path.read_bytes()
        tiny = PreparedFileStore(root=self.root, max_total_bytes=50, min_free_bytes=0)
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            save_prepared(tiny, "Zu groß.", [(pcm(10, 0x22), 24000)])
        self.assertEqual(str(ctx.exception), prepared_files.TOTAL_QUOTA_EXCEEDED_MESSAGE)
        self.assertEqual([entry["id"] for entry in tiny.list()], [old["id"]])
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertEqual({path.name for path in self.root.glob("*.wav")}, {old_path.name})
        self.assertEqual(list(self.root.glob(".*")), [])

        empty_root = self.root / "leer"
        empty = PreparedFileStore(root=empty_root, max_total_bytes=50, min_free_bytes=0)
        with self.assertRaises(prepared_files.PreparedFileLimitError) as ctx:
            save_prepared(empty, "Auch zu groß.", [(pcm(10, 0x23), 24000)])
        self.assertEqual(str(ctx.exception), prepared_files.TOTAL_QUOTA_EXCEEDED_MESSAGE)
        self.assertEqual(empty.list(), [])
        self.assertEqual(list(empty_root.glob("*.wav")), [])
        self.assertEqual(list(empty_root.glob(".pending-*")), [])

    def test_prepared_commit_failure_keeps_existing_and_cleans_temp(self) -> None:
        size = prepared_files._WAV_HEADER_BYTES + len(pcm(10, 0x31))  # 64 bytes
        store = PreparedFileStore(
            root=self.root, max_total_bytes=size * 3, min_free_bytes=0,
        )
        first = save_prepared(store, "Eins.", [(pcm(10, 0x31), 24000)], filename="eins.wav")
        second = save_prepared(store, "Zwei.", [(pcm(10, 0x32), 24000)], filename="zwei.wav")
        first_path = self.root / f"{first['id']}.wav"
        second_path = self.root / f"{second['id']}.wav"
        first_bytes = first_path.read_bytes()
        second_bytes = second_path.read_bytes()

        real_replace = os.replace

        def locked_replace(src, dst):
            if Path(src).name.startswith(".pending-") and Path(dst).suffix == ".wav":
                raise PermissionError("gesperrt")
            return real_replace(src, dst)

        with mock.patch.object(prepared_files.os, "replace", side_effect=locked_replace):
            with self.assertRaises(PermissionError):
                save_prepared(store, "Drei.", [(pcm(10, 0x33), 24000)], filename="drei.wav")
        self.assertEqual([entry["id"] for entry in store.list()], [second["id"], first["id"]])
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(second_path.read_bytes(), second_bytes)
        self.assertEqual(
            {path.name for path in self.root.glob("*.wav")},
            {first_path.name, second_path.name},
        )
        self.assertEqual(list(self.root.glob(".*")), [])

        with mock.patch.object(store, "_write_index", side_effect=OSError("Index gesperrt")):
            with self.assertRaises(OSError):
                save_prepared(store, "Drei.", [(pcm(10, 0x33), 24000)], filename="drei.wav")
        self.assertEqual([entry["id"] for entry in store.list()], [second["id"], first["id"]])
        self.assertEqual(first_path.read_bytes(), first_bytes)
        self.assertEqual(second_path.read_bytes(), second_bytes)
        self.assertEqual(
            {path.name for path in self.root.glob("*.wav")},
            {first_path.name, second_path.name},
        )
        self.assertEqual(list(self.root.glob(".*")), [])

        third = save_prepared(store, "Drei.", [(pcm(10, 0x33), 24000)], filename="drei.wav")
        self.assertEqual(
            [entry["id"] for entry in store.list()],
            [third["id"], second["id"], first["id"]],
        )
        self.assertTrue(first_path.is_file())
        self.assertTrue(second_path.is_file())
        self.assertTrue((self.root / f"{third['id']}.wav").is_file())
        self.assertEqual(list(self.root.glob(".*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
