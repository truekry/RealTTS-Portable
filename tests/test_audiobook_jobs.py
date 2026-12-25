"""Self-tests for the audiobook background pipeline (no real EPUB/engine/export)."""

from __future__ import annotations

import importlib
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import core  # noqa: E402
from core import clones, designs, pronunciation, segmentation  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from engines.base import AudioChunk, LoadCancelled, Voice  # noqa: E402
from web.service import ApiError, AppService  # noqa: E402


def _isolated_patches(root: Path) -> list:
    clone_dir = root / "voices" / "qwen" / "clones"

    def rel_tmp(path) -> str:
        return Path(os.path.relpath(Path(path).resolve(), root.resolve())).as_posix()

    def resolve_tmp(relative: str) -> Path:
        candidate = (root / relative).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Pfad verlässt Testordner: {relative}")
        return candidate

    return [
        mock.patch.object(clones, "CLONES_DIR", clone_dir),
        mock.patch.object(clones, "CLONES_FILE", root / "voices" / "qwen" / "clones.json"),
        mock.patch.object(clones, "rel", rel_tmp),
        mock.patch.object(clones, "resolve_relative", resolve_tmp),
        mock.patch.object(designs, "DESIGNS_FILE", root / "voices" / "qwen" / "designs.json"),
        mock.patch.object(pronunciation, "PRONUNCIATION_FILE", root / "voices" / "pronunciation.json"),
        mock.patch.object(settings_mod, "SETTINGS_FILE", root / "config" / "settings.json"),
        mock.patch.object(playback_mod, "LOGS_DIR", root / "logs"),
        mock.patch.object(playback_mod, "METRICS_FILE", root / "logs" / "metrics.jsonl"),
        mock.patch("core.paths.CACHE_DIR", root / "cache"),
    ]


def _make_fake_epub() -> types.ModuleType:
    module = types.ModuleType("core.epub")
    module.EpubError = ValueError

    def safe_name(value, fallback="Unbenannt"):
        import re
        text = "" if value is None else str(value)
        text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", text)
        text = " ".join(text.split()).strip(" .")
        return text or fallback

    def parse_epub(path, filename=None):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("fail"):
            raise ValueError(str(data["fail"]))
        return {
            "title": data.get("title", ""),
            "author": data.get("author", ""),
            "chapters": data.get("chapters", []),
        }

    module.safe_name = safe_name
    module.parse_epub = parse_epub
    return module


def _make_fake_export() -> types.ModuleType:
    module = types.ModuleType("core.audiobook_export")
    module.state = {"calls": [], "fail_remaining": 0, "fail_message": "Test-Exportfehler"}

    class ExportError(RuntimeError):
        pass

    def check_format(fmt):
        canonical = {
            "zip": "wav_zip", "wav": "wav_zip", "wav-zip": "wav_zip",
            "wav_zip": "wav_zip", "m4b": "m4b",
        }.get(str(fmt).strip().lower())
        if canonical is None:
            raise ExportError("Ungültiges Ausgabeformat.")
        return canonical

    def export_book(title, author, chapters, format, output_dir, checkpoint):
        state = module.state
        pairs = [(str(chapter_title), str(path)) for chapter_title, path in chapters]
        call = {
            "title": title, "author": author, "chapters": pairs,
            "format": format, "output_dir": str(output_dir),
        }
        state["calls"].append(call)
        if callable(checkpoint):
            checkpoint()
        if state["fail_remaining"] > 0:
            state["fail_remaining"] -= 1
            raise ExportError(state["fail_message"])
        chapter_wavs = []
        for chapter_title, raw_path in pairs:
            path = Path(raw_path)
            if not path.is_file() or path.stat().st_size <= 44:
                raise ExportError(f"Kapitel {chapter_title!r} fehlt oder ist leer.")
            with wave.open(str(path), "rb") as reader:
                chapter_wavs.append({
                    "channels": reader.getnchannels(),
                    "sampwidth": reader.getsampwidth(),
                    "framerate": reader.getframerate(),
                    "frames": reader.getnframes(),
                })
        call["chapter_wavs"] = chapter_wavs
        epub_module = importlib.import_module("core.epub")
        safe = epub_module.safe_name(title or "Ohne_Titel", "Ohne_Titel")
        extension = ".zip" if format == "wav_zip" else ".m4b"
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        final_path = Path(output_dir) / f"{safe}{extension}"
        if final_path.exists():
            raise ExportError(f"Die Datei {final_path.name} existiert bereits.")
        final_path.write_bytes(b"PK-test-archive" if extension == ".zip" else b"m4b-test")
        return final_path

    module.ExportError = ExportError
    module.check_format = check_format
    module.export_book = export_book
    return module


def _make_fake_files() -> types.ModuleType:
    module = types.ModuleType("core.audiobook_files")
    module.state = {
        "register_calls": [], "fail_register": False,
        "raise_after_register": False, "fail_message": "Index nicht schreibbar.",
    }

    class AudiobookFileIndexError(RuntimeError):
        pass

    class AudiobookFileStore:
        @property
        def base_dir(self) -> Path:
            return Path(module.output_dir())

        @property
        def _index_path(self) -> Path:
            return self.base_dir / "index.json"

        def _load(self) -> list[dict]:
            path = self._index_path
            if not path.exists():
                return []
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AudiobookFileIndexError("Index beschädigt.") from exc
            files = raw.get("files") if isinstance(raw, dict) else None
            if not isinstance(files, list):
                raise AudiobookFileIndexError("Index beschädigt.")
            return list(files)

        def list(self) -> list[dict]:
            return list(reversed(self._load()))

        def register(self, path, *, title, author="", format="wav_zip", duration_seconds=0.0):
            if module.state["fail_register"]:
                raise ValueError(module.state["fail_message"])
            source = Path(path)
            if not source.is_file():
                raise ValueError("Datei fehlt.")
            try:
                if source.resolve().parent != self.base_dir.resolve():
                    raise ValueError("Datei liegt außerhalb des Ausgabeverzeichnisses.")
            except OSError:
                raise ValueError("Datei liegt außerhalb des Ausgabeverzeichnisses.") from None
            entries = self._load()
            if any(str(entry.get("filename", "")).casefold() == source.name.casefold()
                   for entry in entries):
                raise ValueError("Diese Datei ist bereits in der Dateiliste.")
            entry = {
                "id": "book-" + secrets.token_hex(8),
                "filename": source.name,
                "title": str(title),
                "author": str(author),
                "format": "wav_zip" if format in ("wav_zip", "zip") else "m4b",
                "duration_seconds": float(duration_seconds),
                "size_bytes": source.stat().st_size,
                "sample_rate": 0,
                "playable": format == "m4b",
            }
            self.base_dir.mkdir(parents=True, exist_ok=True)
            self._index_path.write_text(
                json.dumps({"version": 1, "files": entries + [entry]}, ensure_ascii=False),
                encoding="utf-8",
            )
            module.state["register_calls"].append(dict(entry))
            if module.state["raise_after_register"]:
                raise RuntimeError("Abbruch nach Index-Schreiben.")
            return dict(entry)

        def resolve(self, file_id):
            entry = next((item for item in self._load() if item.get("id") == file_id), None)
            if entry is None:
                return None
            path = self.base_dir / entry["filename"]
            if not path.is_file():
                return None
            info = dict(entry)
            info["path"] = path
            info["size_bytes"] = path.stat().st_size
            return info

        def delete(self, file_id):
            entries = self._load()
            remaining = [item for item in entries if item.get("id") != file_id]
            if len(remaining) == len(entries):
                return False
            self._index_path.write_text(
                json.dumps({"version": 1, "files": remaining}, ensure_ascii=False),
                encoding="utf-8",
            )
            return True

    def output_dir() -> Path:
        from core import paths
        return Path(paths.CACHE_DIR) / "audiobook_files"

    module.AudiobookFileIndexError = AudiobookFileIndexError
    module.AudiobookFileStore = AudiobookFileStore
    module.output_dir = output_dir
    return module


class FakeEngine:
    lock = threading.Lock()
    load_count = 0
    unload_count = 0
    synth_calls: list[dict] = []
    active_synth = 0
    max_active_synth = 0
    hook = None
    fail_counts: dict[str, int] = {}
    load_gate: threading.Event | None = None
    chunk_bytes = 2400 * 2

    @classmethod
    def reset(cls) -> None:
        with cls.lock:
            cls.load_count = 0
            cls.unload_count = 0
            cls.synth_calls = []
            cls.active_synth = 0
            cls.max_active_synth = 0
            cls.hook = None
            cls.fail_counts = {}
            cls.load_gate = None

    def __init__(self, model: dict) -> None:
        self.model = model

    def list_voices(self) -> list[Voice]:
        return [Voice(id="fake:de", label="Fake", language="de", language_name="german")]

    def load(self, root, cancel=None) -> None:
        cls = type(self)
        with cls.lock:
            cls.load_count += 1
        gate = cls.load_gate
        if gate is not None:
            gate.wait(5.0)
        if cancel is not None and cancel.is_set():
            raise LoadCancelled("abgebrochen")

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event,
                          instruct: str = "", generation=None):
        cls = type(self)
        with cls.lock:
            cls.synth_calls.append({
                "text": text, "instruct": instruct, "generation": generation,
                "job_model": self.model.get("id"),
            })
            call_index = len(cls.synth_calls)
            cls.active_synth += 1
            cls.max_active_synth = max(cls.max_active_synth, cls.active_synth)
        try:
            hook = cls.hook
            if callable(hook):
                hook(self, text, call_index, cancel)
            with cls.lock:
                remaining = cls.fail_counts.get(text, 0)
                if remaining > 0:
                    cls.fail_counts[text] = remaining - 1
                    raise RuntimeError("Engine-Fehler Test")
            if cancel.is_set():
                return
            yield AudioChunk(pcm=b"\x10\x00" * (cls.chunk_bytes // 2), sample_rate=24000)
        finally:
            with cls.lock:
                cls.active_synth -= 1

    def unload(self) -> None:
        with type(self).lock:
            type(self).unload_count += 1


class FakeThermal:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        self.error: BaseException | None = None
        self.limit = 87.0

    def snapshot(self) -> dict:
        return {
            "cpu": None, "gpus": {}, "state": "ok", "reason": "", "limit": float(self.limit),
        }

    def shutdown(self) -> None:
        pass

    def checkpoint(self, gpu_ids=(), cancelled=None) -> None:
        self.calls.append({"gpu_ids": gpu_ids, "cancelled": cancelled})
        self.entered.set()
        gate = self.gate
        if gate is not None:
            while not gate.is_set():
                if callable(cancelled) and cancelled():
                    return False
                time.sleep(0.005)
        if self.error is not None:
            raise self.error
        return None


class AudiobookJobsTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeEngine.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fake_epub = _make_fake_epub()
        self.fake_export = _make_fake_export()
        self.fake_files = _make_fake_files()
        self.module_patches = [
            mock.patch.dict(sys.modules, {
                "core.epub": self.fake_epub,
                "core.audiobook_export": self.fake_export,
                "core.audiobook_files": self.fake_files,
            }),
            mock.patch.object(core, "epub", self.fake_epub, create=True),
            mock.patch.object(core, "audiobook_export", self.fake_export, create=True),
            mock.patch.object(core, "audiobook_files", self.fake_files, create=True),
        ]
        self.data_patches = _isolated_patches(self.root)
        self.engine_patches = [
            mock.patch("web.service.create_engine", side_effect=lambda model: FakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: FakeEngine(model)),
            mock.patch("core.audiobook_jobs.create_engine", side_effect=lambda model: FakeEngine(model)),
        ]
        for patch in self.module_patches + self.data_patches + self.engine_patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.thermal = FakeThermal()
        self.services: list[AppService] = []
        self.service = self._new_service()

    def _new_service(self) -> AppService:
        service = AppService()
        self.services.append(service)
        self.addCleanup(lambda s=service: self._safe_shutdown(s))
        service.thermal.shutdown()
        service.thermal = self.thermal
        service.audiobook_files = self.fake_files.AudiobookFileStore()
        model = next(m for m in service.manager.models() if "de" in m.get("languages", []))
        self.model_id = model["id"]
        original_status = service.manager.status

        def fake_status(model_id: str) -> dict:
            result = dict(original_status(model_id))
            if model_id == self.model_id:
                result["installed"] = True
            return result

        service.manager.status = fake_status
        service.active_model_id = self.model_id
        service.settings.set("active_model", self.model_id, save=False)
        return service

    @staticmethod
    def _safe_shutdown(service: AppService) -> None:
        try:
            service.shutdown()
        except Exception:
            pass

    def _source(self, chapters: list[dict], title: str = "Testbuch", author: str = "Testautor",
                fail: str | None = None) -> Path:
        path = self.root / f"source-{secrets.token_hex(4)}.epub"
        payload = {"title": title, "author": author, "chapters": chapters}
        if fail:
            payload["fail"] = fail
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _wait(self, predicate, timeout: float = 6.0, message: str = "Bedingung nicht erfüllt"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.01)
        self.fail(message)

    def _snapshot_job(self, service: AppService, job_id: str) -> dict:
        for job in service.snapshot()["audiobooks"]:
            if job["id"] == job_id:
                return job
        self.fail(f"Auftrag {job_id} fehlt im Snapshot.")

    def _wait_state(self, service: AppService, job_id: str, states, timeout: float = 6.0) -> dict:
        if isinstance(states, str):
            states = {states}
        return self._wait(
            lambda: (job := self._snapshot_job(service, job_id)) if self._snapshot_job(service, job_id)["state"] in states else None,
            timeout=timeout, message=f"Zustand {states} nicht erreicht",
        )

    def _wait_runtime_free(self, service: AppService, job_id: str, timeout: float = 5.0) -> None:
        self._wait(
            lambda: job_id not in service._audiobook_jobs._runtimes,
            timeout=timeout, message="Worker wurde nicht beendet",
        )

    # -- import / validation ---------------------------------------------------------
    def test_import_metadata_empty_chapters_and_start_validation(self) -> None:
        source = self._source([
            {"title": "Eins", "text": "Erster Text."},
            {"title": "", "text": "   "},
            {"title": "Drei", "text": "Dritter Text."},
        ], title="Mein Buch", author="Eine Autorin")
        job = self.service.audiobook_import(source, "mein-buch.epub")
        self.assertEqual(job["title"], "Mein Buch")
        self.assertEqual(job["author"], "Eine Autorin")
        self.assertEqual(job["chapters"], ["Eins", "Kapitel_002", "Drei"])
        self.assertEqual(job["empty_chapters"], [1])
        self.assertEqual(job["state"], "imported")
        self.assertEqual(job["chapter"], -1)
        self.assertEqual(job["error"], "")
        snap_job = self._snapshot_job(self.service, job["id"])
        self.assertEqual(snap_job, job)

        # Empty chapters are rejected instead of silently synthesizing silence.
        with self.assertRaises(ApiError) as ctx:
            self.service.audiobook_start({
                "id": job["id"], "chapters": [0, 1], "format": "zip",
            })
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("keinen Text", ctx.exception.message)
        # Invalid selections/formats do not start the job.
        for data in (
            {"id": job["id"], "chapters": [], "format": "zip"},
            {"id": job["id"], "chapters": [-1], "format": "zip"},
            {"id": job["id"], "chapters": [3], "format": "zip"},
            {"id": job["id"], "chapters": [True], "format": "zip"},
            {"id": job["id"], "chapters": [0], "format": "pdf"},
        ):
            with self.assertRaises(ApiError):
                self.service.audiobook_start(data)
        self.assertEqual(self._snapshot_job(self.service, job["id"])["state"], "imported")
        self.assertEqual(FakeEngine.load_count, 0)

        with self.assertRaises(ApiError) as ctx:
            self.service.audiobook_import(self._source([], fail="Kaputtes EPUB"), "kaputt.epub")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(ApiError):
            self.service.audiobook_import(self.root / "fehlt.epub", "fehlt.epub")

    # -- full pipeline ---------------------------------------------------------------
    def test_pipeline_orders_chapters_applies_pauses_and_registers_output(self) -> None:
        source = self._source([
            {"title": "Kapitel A", "text": "Erster Satz.\n\nZweiter Satz."},
            {"title": "Kapitel B", "text": "Dritter Satz."},
        ], title="Testbuch", author="Testautor")
        job = self.service.audiobook_import(source, "testbuch.epub")
        started = self.service.audiobook_start({
            "id": job["id"], "chapters": [1, 0], "format": "zip",
            "pauses_ms": {"paragraph": 500}, "speed": "1.0",
        })
        self.assertIn(started["state"], ("queued", "generating"))
        done = self._wait_state(self.service, job["id"], "done", timeout=8.0)
        self.assertEqual(done["error"], "")
        self.assertEqual(done["chapter"], 1)
        self.assertEqual(done["segment"], 1)
        self.assertEqual(done["segments"], 1)
        self.assertEqual(FakeEngine.load_count, 1)
        self.assertEqual(FakeEngine.unload_count, 1)
        self.assertEqual(FakeEngine.max_active_synth, 1)
        # Selected chapters are synthesized in reading order (0 then 1).
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls],
            ["Erster Satz.", "Zweiter Satz.", "Dritter Satz."],
        )
        self.assertEqual(len(self.fake_export.state["calls"]), 1)
        export_call = self.fake_export.state["calls"][0]
        self.assertEqual([title for title, _path in export_call["chapters"]],
                         ["Kapitel A", "Kapitel B"])
        self.assertEqual(export_call["format"], "wav_zip")
        output_dir = self.fake_files.output_dir()
        final_path = output_dir / "Testbuch.zip"
        self.assertTrue(final_path.is_file())
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertFalse(job_dir.exists(), "Auftragsordner muss nach done entfernt sein")
        entries = self.service.audiobook_files.list()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["filename"], "Testbuch.zip")
        self.assertEqual(entry["title"], "Testbuch")
        self.assertEqual(entry["author"], "Testautor")
        self.assertEqual(entry["format"], "wav_zip")
        # Three 0.1 s segments plus one 0.5 s paragraph pause.
        self.assertAlmostEqual(entry["duration_seconds"], 0.8, places=2)
        info = self.service.get_file_info(entry["id"])
        self.assertEqual(Path(info["path"]), final_path)
        self.assertEqual(info["size_bytes"], final_path.stat().st_size)
        # Assembled chapter WAVs had consistent audio properties and the inserted pause.
        chapter_wavs = export_call["chapter_wavs"]
        self.assertEqual(len(chapter_wavs), 2)
        self.assertEqual(chapter_wavs[0]["channels"], 1)
        self.assertEqual(chapter_wavs[0]["sampwidth"], 2)
        self.assertEqual(chapter_wavs[0]["framerate"], 24000)
        self.assertEqual(chapter_wavs[0]["frames"], 2400 + 2400 + 12000)
        # Thermal guard was consulted with the documented signature.
        self.assertTrue(self.thermal.calls)
        for call in self.thermal.calls:
            self.assertEqual(call["gpu_ids"], ())
            self.assertTrue(callable(call["cancelled"]))

    def test_audiobook_uses_paragraph_wav_segmentation_for_zip_and_m4b(self) -> None:
        medium = " ".join(
            f"Satz {i} mit ausreichend Text für mehrere Live-Segmente." for i in range(1, 9)
        )
        long_para = " ".join(
            f"Das ist Satz Nummer {i} und er enthält genügend Wörter für eine längere Passage."
            for i in range(1, 18)
        )
        text = f"Kurzer Absatz.\n\n{medium}\n\n{long_para}"
        expected = [
            span for span, _start, _end in segmentation.split_paragraph_spans(
                text, max_chars=segmentation.MAX_PARAGRAPH_CHARS
            )
        ]
        live_segments = segmentation.split_text_spans(medium, max_chars=220, first_max_chars=140)
        self.assertGreater(len(live_segments), 1)
        self.assertGreater(len(expected), 2)
        self.assertTrue(all(len(span) <= segmentation.MAX_PARAGRAPH_CHARS for span in expected))
        for fmt in ("zip", "m4b"):
            with self.subTest(format=fmt):
                source = self._source(
                    [{"title": "Lang", "text": text}], title=f"Segmentbuch {fmt}",
                )
                job = self.service.audiobook_import(source, f"{fmt}.epub")
                before = len(FakeEngine.synth_calls)
                self.service.audiobook_start({
                    "id": job["id"], "chapters": [0], "format": fmt,
                })
                done = self._wait_state(self.service, job["id"], "done", timeout=8.0)
                self.assertEqual(done["error"], "")
                self.assertEqual(done["segments"], len(expected))
                self.assertEqual(
                    [call["text"] for call in FakeEngine.synth_calls[before:]], expected,
                )
                extension = ".zip" if fmt == "zip" else ".m4b"
                final_path = self.fake_files.output_dir() / f"Segmentbuch {fmt}{extension}"
                self.assertTrue(final_path.is_file())
                job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
                self.assertFalse(job_dir.exists())
                self.assertFalse((job_dir / "source.epub").exists())
                entries = [entry for entry in self.service.audiobook_files.list()
                           if entry["filename"] == final_path.name]
                self.assertEqual(len(entries), 1)

    def test_engine_reservation_blocks_read_and_queues_second_job(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = threading.Event()

        def hook(engine, text, call_index, cancel):
            entered.set()
            while not gate.is_set():
                if cancel.is_set():
                    return
                time.sleep(0.005)

        FakeEngine.hook = hook
        first = self.service.audiobook_import(
            self._source([{"title": "Eins", "text": "Erster Text."}], title="Buch Eins"), "a.epub")
        second = self.service.audiobook_import(
            self._source([{"title": "Zwei", "text": "Zweiter Text."}], title="Buch Zwei"), "b.epub")
        self.service.audiobook_start({"id": first["id"], "chapters": [0], "format": "zip"})
        self._wait(entered.is_set, message="Synthese nicht gestartet")
        self.assertEqual(self._snapshot_job(self.service, first["id"])["state"], "generating")
        with self.assertRaises(ApiError) as ctx:
            self.service.speak("Hallo Welt.")
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(ApiError) as ctx:
            self.service.activate_model(self.model_id)
        self.assertEqual(ctx.exception.status, 409)
        # A second book is accepted into the queue while the first holds the engine.
        queued = self.service.audiobook_start({"id": second["id"], "chapters": [0], "format": "zip"})
        self.assertEqual(queued["state"], "queued")
        time.sleep(0.1)
        self.assertEqual(self._snapshot_job(self.service, second["id"])["state"], "queued")
        self.assertEqual(FakeEngine.load_count, 1)
        gate.set()
        self._wait_state(self.service, first["id"], "done")
        self._wait_state(self.service, second["id"], "done")
        self.assertEqual(FakeEngine.load_count, 2)
        self.assertEqual(FakeEngine.max_active_synth, 1)
        self.assertEqual(len(self.fake_export.state["calls"]), 2)

    # -- bounded failure and retry ---------------------------------------------------
    def test_segment_failure_is_bounded_and_retry_reuses_valid_segments(self) -> None:
        FakeEngine.fail_counts = {"Zweiter Satz.": 999}
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz."},
        ], title="Fehlerbuch")
        job = self.service.audiobook_import(source, "fehler.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error", timeout=6.0)
        self.assertNotEqual(failed["error"], "")
        self.assertLessEqual(len(failed["error"]), 400)
        # First segment once; failing segment is attempted exactly MAX_SEGMENT_ATTEMPTS times.
        texts = [call["text"] for call in FakeEngine.synth_calls]
        self.assertEqual(texts.count("Erster Satz."), 1)
        self.assertEqual(texts.count("Zweiter Satz."), 2)
        self.assertEqual(self.fake_export.state["calls"], [])
        self._wait_runtime_free(self.service, job["id"])
        # Retry: the validated first segment is reused, only the missing one is synthesized.
        FakeEngine.fail_counts = {}
        retried = self.service.audiobook_action({"id": job["id"], "action": "retry"})
        self.assertEqual(retried["state"], "queued")
        self._wait_state(self.service, job["id"], "done")
        texts = [call["text"] for call in FakeEngine.synth_calls]
        self.assertEqual(texts.count("Erster Satz."), 1)
        self.assertEqual(texts.count("Zweiter Satz."), 3)
        self.assertEqual(FakeEngine.load_count, 2)

    # -- pause / resume / cancel -----------------------------------------------------
    def test_pause_resume_boundary_and_cancel_keep_retry(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                while not gate.is_set():
                    if cancel.is_set():
                        return
                    time.sleep(0.005)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Pausenbuch")
        job = self.service.audiobook_import(source, "pause.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Segment nicht erreicht")
        paused = self.service.audiobook_action({"id": job["id"], "action": "pause"})
        self.assertEqual(paused["state"], "paused")
        gate.set()
        # Worker finishes the current segment and stops at the next safe boundary.
        self._wait(lambda: self._snapshot_job(self.service, job["id"])["segment"] >= 1)
        time.sleep(0.1)
        job_paused = self._snapshot_job(self.service, job["id"])
        self.assertEqual(job_paused["state"], "paused")
        calls_before = len(FakeEngine.synth_calls)
        self.assertEqual(calls_before, 2)
        self.assertEqual(FakeEngine.load_count, 1)
        resumed = self.service.audiobook_action({"id": job["id"], "action": "resume"})
        self.assertIn(resumed["state"], ("generating", "exporting"))
        self._wait_state(self.service, job["id"], "done")
        self.assertEqual(len(FakeEngine.synth_calls), 3)

        # Cancel with keep=True retains ready segments; retry reuses them.
        FakeEngine.reset()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        entered2 = threading.Event()

        def hook2(engine, text, call_index, cancel):
            if call_index == 2:
                entered2.set()
                while not gate2.is_set():
                    if cancel.is_set():
                        return
                    time.sleep(0.005)

        FakeEngine.hook = hook2
        source2 = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Pausenbuch Zwei")
        job2 = self.service.audiobook_import(source2, "pause2.epub")
        # Fresh title avoids final-file collision with the finished first job.
        self.service.audiobook_start({"id": job2["id"], "chapters": [0], "format": "zip"})
        self._wait(entered2.is_set, message="Zweites Segment nicht erreicht (Cancel)")
        cancelled = self.service.audiobook_action({"id": job2["id"], "action": "cancel", "keep": True})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_runtime_free(self.service, job2["id"])
        job2_dir = self.service._audiobook_jobs._store.job_dir(job2["id"])
        self.assertTrue((job2_dir / "segments").is_dir())
        self.assertTrue(list((job2_dir / "segments").rglob("*.wav")))
        gate2.set()
        calls_after_cancel = len(FakeEngine.synth_calls)
        self.assertEqual(calls_after_cancel, 2)
        self.service.audiobook_action({"id": job2["id"], "action": "retry"})
        self._wait_state(self.service, job2["id"], "done")
        # Only the missing segments were synthesized after retry; the ready first one was reused.
        texts_after = [call["text"] for call in FakeEngine.synth_calls]
        self.assertEqual(texts_after.count("Erster Satz."), 1)
        self.assertEqual(len(FakeEngine.synth_calls), 4)

    def test_cancel_without_keep_deletes_intermediates_and_retry_regenerates(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                while not gate.is_set():
                    if cancel.is_set():
                        return
                    time.sleep(0.005)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Abbruchbuch")
        job = self.service.audiobook_import(source, "abbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Segment nicht erreicht")
        self.service.audiobook_action({"id": job["id"], "action": "cancel", "keep": False})
        self._wait_runtime_free(self.service, job["id"])
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertFalse((job_dir / "segments").exists())
        self.assertFalse((job_dir / "chapters").exists())
        gate.set()
        calls_before = len(FakeEngine.synth_calls)
        self.service.audiobook_action({"id": job["id"], "action": "retry"})
        self._wait_state(self.service, job["id"], "done")
        self.assertEqual(len(FakeEngine.synth_calls) - calls_before, 3)

    # -- export / registration retries (no resume across restart) ---------------------
    def test_export_failure_retry_finalizes_without_new_synthesis(self) -> None:
        self.fake_export.state["fail_remaining"] = 1
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz."},
        ], title="Finalisierbuch")
        job = self.service.audiobook_import(source, "final.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Export", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        calls_after_failure = len(FakeEngine.synth_calls)
        self.assertEqual(calls_after_failure, 2)
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue((job_dir / "source.epub").is_file())

        FakeEngine.reset()
        retried = self.service.audiobook_action({"id": job["id"], "action": "retry"})
        self.assertEqual(retried["state"], "queued")
        done = self._wait_state(self.service, job["id"], "done")
        self.assertEqual(done["state"], "done")
        self.assertEqual(FakeEngine.load_count, 0)
        self.assertEqual(FakeEngine.synth_calls, [])
        self.assertEqual(len(self.fake_export.state["calls"]), 2)  # failed + retried export
        self.assertEqual(len(self.service.audiobook_files.list()), 1)
        self.assertFalse(job_dir.exists())

    def test_registration_failure_retry_skips_second_export(self) -> None:
        self.fake_files.state["fail_register"] = True
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Registrierbuch")
        job = self.service.audiobook_import(source, "reg.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Dateiliste", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        output_path = self.fake_files.output_dir() / "Registrierbuch.zip"
        self.assertTrue(output_path.is_file())
        self.assertEqual(self.service.audiobook_files.list(), [])
        self.assertEqual(len(self.fake_export.state["calls"]), 1)

        self.fake_files.state["fail_register"] = False
        FakeEngine.reset()
        self.service.audiobook_action({"id": job["id"], "action": "retry"})
        done = self._wait_state(self.service, job["id"], "done")
        self.assertEqual(done["state"], "done")
        # Export is not repeated because the published file already exists.
        self.assertEqual(len(self.fake_export.state["calls"]), 1)
        entries = self.service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], ["Registrierbuch.zip"])
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertFalse(job_dir.exists())

    def test_register_after_index_write_retry_is_idempotent(self) -> None:
        self.fake_files.state["raise_after_register"] = True
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Idempotentbuch")
        job = self.service.audiobook_import(source, "idem.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Dateiliste", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        self.assertEqual(len(self.service.audiobook_files.list()), 1)
        self.assertEqual(len(self.fake_files.state["register_calls"]), 1)

        self.fake_files.state["raise_after_register"] = False
        self.service.audiobook_action({"id": job["id"], "action": "retry"})
        self._wait_state(self.service, job["id"], "done")
        self.assertEqual(len(self.fake_export.state["calls"]), 1)
        self.assertEqual(len(self.fake_files.state["register_calls"]), 1)
        self.assertEqual(len(self.service.audiobook_files.list()), 1)
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertFalse(job_dir.exists())

    # -- scratch cleanup / startup discard --------------------------------------------
    def test_shutdown_during_generation_discards_scratch_on_next_start(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                while not gate.is_set():
                    if cancel.is_set():
                        return
                    time.sleep(0.005)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Neustartbuch")
        job = self.service.audiobook_import(source, "neustart.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Segment nicht erreicht")
        self._safe_shutdown(self.service)
        gate.set()
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue((job_dir / "source.epub").is_file())
        manifest = job_dir / "manifest.json"
        if manifest.is_file():
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertNotEqual(payload.get("state"), "paused")
            self.assertFalse(payload.get("resume_state"))

        FakeEngine.reset()
        new_service = self._new_service()
        self.assertFalse(job_dir.exists())
        self.assertEqual(new_service.snapshot()["audiobooks"], [])
        self.assertEqual(new_service.audiobook_files.list(), [])

    def test_startup_discards_old_job_folders_and_keeps_finished_files(self) -> None:
        finished_dir = self.fake_files.output_dir()
        finished_dir.mkdir(parents=True, exist_ok=True)
        finished = finished_dir / "Fertig.zip"
        finished.write_bytes(b"PK-fertig")
        finished_entry = {
            "id": "book-" + secrets.token_hex(8),
            "filename": "Fertig.zip",
            "title": "Fertig",
            "author": "",
            "format": "wav_zip",
            "duration_seconds": 1.0,
            "size_bytes": finished.stat().st_size,
            "sample_rate": 0,
            "playable": False,
        }
        index_path = finished_dir / "index.json"
        index_path.write_text(
            json.dumps({"version": 1, "files": [finished_entry]}, ensure_ascii=False),
            encoding="utf-8",
        )
        file_bytes = finished.read_bytes()
        index_bytes = index_path.read_bytes()

        root = self.service._audiobook_jobs._store.root
        root.mkdir(parents=True, exist_ok=True)
        states = ["imported", "queued", "generating", "paused", "exporting", "error", "cancelled", "done"]
        job_ids = []
        for number, state in enumerate(states):
            job_id = "ab-" + f"{number:016x}"
            job_ids.append(job_id)
            job_dir = root / job_id
            (job_dir / "segments" / "000").mkdir(parents=True)
            (job_dir / "chapters").mkdir()
            (job_dir / "source.epub").write_bytes(b"epub-alt")
            (job_dir / "segments" / "000" / "00000.wav").write_bytes(b"RIFFalt")
            (job_dir / "chapters" / "000.wav").write_bytes(b"RIFFalt")
            manifest = {
                "version": 1,
                "id": job_id,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "title": f"Alt {state}",
                "author": "",
                "chapter_titles": ["Eins"],
                "chapter_chars": [4],
                "empty_chapters": [],
                "state": state,
                "pause_reason": "restart" if state == "paused" else "",
                "resume_state": "generating" if state in ("generating", "paused") else "",
                "settings": None,
                "segments": {},
                "chapter_files": {},
                "output": None,
                "progress": {"chapter": 0, "segment": 0, "segments": 1},
            }
            (job_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8",
            )
        unrelated = root / "keep-me.txt"
        unrelated.write_text("bleibt", encoding="utf-8")

        new_service = self._new_service()
        for job_id in job_ids:
            self.assertFalse((root / job_id).exists(), f"Alter Auftrag {job_id} nicht gelöscht")
        self.assertTrue(unrelated.is_file())
        self.assertEqual(new_service.snapshot()["audiobooks"], [])
        entries = new_service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], ["Fertig.zip"])
        self.assertTrue(finished.is_file())
        self.assertEqual(finished.read_bytes(), file_bytes)
        self.assertEqual(index_path.read_bytes(), index_bytes)

    def test_done_cleanup_failure_keeps_done_and_retries_on_restart(self) -> None:
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Gesperrtbuch")
        job = self.service.audiobook_import(source, "gesperrt.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        with mock.patch("core.audiobook_manifest.shutil.rmtree", side_effect=PermissionError("Datei gesperrt")):
            done = self._wait_state(self.service, job["id"], "done")
            self._wait_runtime_free(self.service, job["id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["error"], "")
        output_path = self.fake_files.output_dir() / "Gesperrtbuch.zip"
        self.assertTrue(output_path.is_file())
        entries = self.service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], ["Gesperrtbuch.zip"])
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue(job_dir.exists())

        new_service = self._new_service()
        self.assertFalse(job_dir.exists())
        self.assertEqual(new_service.snapshot()["audiobooks"], [])
        entries = new_service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], ["Gesperrtbuch.zip"])
        self.assertTrue(output_path.is_file())

    # -- thermal guard ---------------------------------------------------------------
    def test_thermal_checkpoint_pauses_job_and_cancel_is_respected(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.thermal.gate = gate
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Thermalbuch")
        job = self.service.audiobook_import(source, "thermal.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(self.thermal.entered.is_set, message="Temperatur-Checkpoint nicht erreicht")
        self._wait(lambda: self._snapshot_job(self.service, job["id"])["state"] == "paused",
                   message="Thermische Pause nicht sichtbar")
        with self.assertRaises(ApiError) as ctx:
            self.service.speak("Hallo.")
        self.assertEqual(ctx.exception.status, 409)
        self.service.audiobook_action({"id": job["id"], "action": "cancel", "keep": True})
        cancelled = self._wait_state(self.service, job["id"], "cancelled")
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_runtime_free(self.service, job["id"])
        first_call = self.thermal.calls[0]
        self.assertEqual(first_call["gpu_ids"], ())
        self.assertTrue(callable(first_call["cancelled"]))
        self.assertTrue(first_call["cancelled"]())
        self.assertEqual(FakeEngine.load_count, 0)

    def test_involved_gpu_ids_only_apply_during_generation(self) -> None:
        with mock.patch("core.audiobook_jobs.model_gpu_ids", return_value=("0",)):
            source = self._source([
                {"title": "Eins", "text": "Erster Satz."},
            ], title="GPU-Buch")
            job = self.service.audiobook_import(source, "gpu.epub")
            self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
            self._wait_state(self.service, job["id"], "done")
            self._wait_runtime_free(self.service, job["id"])
        calls = self.thermal.calls
        self.assertIn(("0",), [call["gpu_ids"] for call in calls])
        self.assertEqual(calls[-1]["gpu_ids"], (),
                         "Hostseitiger Export darf keinen GPU-Sensor voraussetzen")

    def test_disabled_thermal_monitoring_skips_checkpoint_and_pause_state(self) -> None:
        self.thermal.enabled = False
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Ohne Wächter")
        job = self.service.audiobook_import(source, "disabled.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        done = self._wait_state(self.service, job["id"], "done")
        self.assertEqual(done["error"], "")
        self.assertEqual(self.thermal.calls, [])
        self.assertEqual(self._snapshot_job(self.service, job["id"])["state"], "done")
        self._wait_runtime_free(self.service, job["id"])

    def test_thermal_sensor_error_sets_error_state(self) -> None:
        self.thermal.error = RuntimeError("Sensor fehlt")
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Sensorfehlerbuch")
        job = self.service.audiobook_import(source, "sensor.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Temperaturwächter", failed["error"])
        self.assertEqual(FakeEngine.load_count, 0)


    def test_m4b_start_missing_ffmpeg_hint_is_reported_and_zip_still_starts(self) -> None:
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="M4B ohne FFmpeg")
        job = self.service.audiobook_import(source, "m4b.epub")
        original = self.fake_export.check_format

        def missing_ffmpeg(fmt):
            if str(fmt).strip().lower() == "m4b":
                raise self.fake_export.ExportError(
                    "FFmpeg ist nicht installiert. Bitte zuerst in der Modellbibliothek unter "
                    "„Andere/Others“ FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg."
                )
            return original(fmt)

        with mock.patch.object(self.fake_export, "check_format", side_effect=missing_ffmpeg):
            with self.assertRaises(ApiError) as ctx:
                self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "m4b"})
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("Andere/Others", ctx.exception.message)
            self.assertIn("WAV als ZIP-Archiv", ctx.exception.message)
            self.assertEqual(self.fake_export.state["calls"], [])
            started = self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
            self.assertEqual(started["id"], job["id"])
            self._wait_state(self.service, job["id"], "done")
            self._wait_runtime_free(self.service, job["id"])
            calls = self.fake_export.state["calls"]
            self.assertEqual([call["format"] for call in calls], ["wav_zip"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
