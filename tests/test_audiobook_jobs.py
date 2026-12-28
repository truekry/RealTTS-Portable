"""Self-tests for the audiobook background pipeline (no real EPUB/engine/export)."""

from __future__ import annotations

import hashlib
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
    module.state = {
        "calls": [], "fail_remaining": 0, "fail_message": "Test-Exportfehler",
        "hold_before_checkpoint": None,
    }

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
        hold = state.get("hold_before_checkpoint")
        if hold is not None:
            gate, entered = hold
            entered.set()
            gate.wait(10.0)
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


def _write_test_wav(path: Path, frames: int = 2400) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(24000)
        writer.writeframes(b"\x10\x00" * frames)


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

    def _find_job(self, service: AppService, job_id: str) -> dict | None:
        return next(
            (job for job in service.snapshot()["audiobooks"] if job["id"] == job_id), None,
        )

    def _wait_job_gone(self, service: AppService, job_id: str, timeout: float = 6.0) -> None:
        self._wait(
            lambda: self._find_job(service, job_id) is None,
            timeout=timeout, message="Auftrag wurde nicht entfernt",
        )

    def _fixture_settings(self) -> dict:
        model = self.service.manager.get(self.model_id)
        return {
            "chapters": [0],
            "format": "wav_zip",
            "model_id": self.model_id,
            "model": dict(model),
            "voice_id": "fake:de",
            "instruct": "",
            "language": "de",
            "speed": 1.0,
            "volume": 0.8,
            "pauses_ms": {},
            "generation": {},
        }

    def _write_manifest_job(self, job_id: str, state: str, *, title: str | None = None,
                            version: int = 1, with_intermediates: bool = False,
                            delete_requested: bool | None = None,
                            settings: dict | None = None) -> Path:
        root = self.service._audiobook_jobs._store.root
        job_dir = root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        title = title or f"Altbestand {state}"
        source_payload = {
            "title": title,
            "author": "Testautor",
            "chapters": [{"title": "Kapitel 1", "text": "Erster Satz."}],
        }
        source_bytes = json.dumps(source_payload, ensure_ascii=False).encode("utf-8")
        (job_dir / "source.epub").write_bytes(source_bytes)
        segments: dict = {}
        chapter_files: dict = {}
        if with_intermediates:
            segment_path = job_dir / "segments" / "000" / "00000.wav"
            chapter_path = job_dir / "chapters" / "000.wav"
            _write_test_wav(segment_path)
            _write_test_wav(chapter_path)
            segments = {"0": [{
                "index": 0, "key": "legacy-segment-key", "status": "ready",
                "file": "segments/000/00000.wav",
                "bytes": segment_path.stat().st_size, "seconds": 0.1, "sample_rate": 24000,
            }]}
            chapter_files = {"0": {
                "file": "chapters/000.wav", "seconds": 0.1,
            }}
        if settings is None and state != "imported":
            settings = self._fixture_settings()
        record = {
            "version": version,
            "id": job_id,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "source": {
                "filename": "alt.epub",
                "sha256": hashlib.sha256(source_bytes).hexdigest(),
                "size": len(source_bytes),
                "file": "source.epub",
            },
            "title": title,
            "author": "Testautor",
            "chapter_titles": ["Kapitel 1"],
            "chapter_chars": [len("Erster Satz.")],
            "empty_chapters": [],
            "state": state,
            "settings": settings if state != "imported" else None,
            "segments": segments,
            "chapter_files": chapter_files,
            "output": None,
            "duration_seconds": 0.0,
            "error": "",
            "pause_reason": "restart" if state == "paused" else "",
            "resume_state": "",
            "progress": {
                "chapter": -1 if state == "imported" else 0,
                "segment": 1 if with_intermediates else 0,
                "segments": 1,
            },
            "retry_count": 0,
        }
        if delete_requested is not None:
            record["delete_requested"] = bool(delete_requested)
        (job_dir / "manifest.json").write_text(
            json.dumps(record, ensure_ascii=False), encoding="utf-8",
        )
        return job_dir

    def _seed_foreign_exports(self) -> tuple[Path, Path, bytes, bytes, Path]:
        output_dir = self.fake_files.output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        finished = output_dir / "Fremdfertig.zip"
        finished.write_bytes(b"PK-fremd")
        foreign = output_dir / "Nicht_indexiert.zip"
        foreign.write_bytes(b"PK-unberuehrt")
        entry = {
            "id": "book-" + secrets.token_hex(8),
            "filename": finished.name,
            "title": "Fremdfertig",
            "author": "",
            "format": "wav_zip",
            "duration_seconds": 1.0,
            "size_bytes": finished.stat().st_size,
            "sample_rate": 0,
            "playable": False,
        }
        index_path = output_dir / "index.json"
        index_path.write_text(
            json.dumps({"version": 1, "files": [entry]}, ensure_ascii=False),
            encoding="utf-8",
        )
        return (
            finished, index_path, finished.read_bytes(), index_path.read_bytes(), foreign,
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
        # An inactive queued job is stopped immediately and only runs again after resume.
        stopped = self.service.audiobook_action({"id": second["id"], "action": "stop"})
        self.assertEqual(stopped["state"], "stopped")
        time.sleep(0.1)
        self.assertEqual(self._snapshot_job(self.service, second["id"])["state"], "stopped")
        self.assertEqual(FakeEngine.load_count, 1)
        resumed = self.service.audiobook_action({"id": second["id"], "action": "resume"})
        self.assertEqual(resumed["state"], "queued")
        self.assertEqual(self._snapshot_job(self.service, second["id"])["state"], "queued")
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

    # -- pause / stop / resume / cancel ----------------------------------------------
    def test_pause_resume_boundary_and_stop_paused_job(self) -> None:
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
        self._wait(lambda: self._snapshot_job(self.service, job["id"])["segment"] >= 2)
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

        # A paused job can be stopped and resumed without repeating ready segments.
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
        self.service.audiobook_start({"id": job2["id"], "chapters": [0], "format": "zip"})
        self._wait(entered2.is_set, message="Zweites Segment nicht erreicht (Stop)")
        self.service.audiobook_action({"id": job2["id"], "action": "pause"})
        gate2.set()
        self._wait(lambda: self._snapshot_job(self.service, job2["id"])["segment"] >= 2)
        time.sleep(0.1)
        self.assertEqual(self._snapshot_job(self.service, job2["id"])["state"], "paused")
        stopped = self.service.audiobook_action({"id": job2["id"], "action": "stop"})
        self.assertIn(stopped["state"], ("stopping", "stopped"))
        self._wait_state(self.service, job2["id"], "stopped")
        self._wait_runtime_free(self.service, job2["id"])
        time.sleep(0.1)
        self.assertEqual(len(FakeEngine.synth_calls), 2)
        self.service.audiobook_action({"id": job2["id"], "action": "resume"})
        self._wait_state(self.service, job2["id"], "done")
        texts = [call["text"] for call in FakeEngine.synth_calls]
        self.assertEqual(texts.count("Erster Satz."), 1)
        self.assertEqual(len(FakeEngine.synth_calls), 3)

    def test_stop_finishes_current_segment_and_prevents_next(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                gate.wait(5.0)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Stoppbuch")
        job = self.service.audiobook_import(source, "stopp.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Segment nicht erreicht")
        stopping = self.service.audiobook_action({"id": job["id"], "action": "stop"})
        self.assertEqual(stopping["state"], "stopping")
        time.sleep(0.05)
        self.assertEqual(self._snapshot_job(self.service, job["id"])["state"], "stopping")
        gate.set()
        stopped = self._wait_state(self.service, job["id"], "stopped")
        self._wait_runtime_free(self.service, job["id"])
        self.assertEqual(stopped["error"], "")
        self.assertEqual(stopped["segment"], 2)
        self.assertEqual(len(FakeEngine.synth_calls), 2)
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls][-1], "Zweiter Satz.",
        )
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "stopped")
        self.assertTrue((job_dir / "source.epub").is_file())
        self.assertTrue((job_dir / "segments" / "000" / "00001.wav").is_file())
        with wave.open(str(job_dir / "segments" / "000" / "00001.wav"), "rb") as reader:
            self.assertGreater(reader.getnframes(), 0)
        time.sleep(0.1)
        self.assertEqual(len(FakeEngine.synth_calls), 2)
        self.assertIsNone(self.service._engine_reservation)
        self.service.audiobook_action({"id": job["id"], "action": "resume"})
        self._wait_state(self.service, job["id"], "done")
        texts = [call["text"] for call in FakeEngine.synth_calls]
        self.assertEqual(texts.count("Erster Satz."), 1)
        self.assertEqual(texts.count("Zweiter Satz."), 1)
        self.assertEqual(texts.count("Dritter Satz."), 1)
        self.assertTrue((self.fake_files.output_dir() / "Stoppbuch.zip").is_file())

    def test_stop_at_chapter_boundary_keeps_completed_chapter_progress(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                gate.wait(5.0)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
            {"title": "Zwei", "text": "Zweiter Satz."},
            {"title": "Drei", "text": "Dritter Satz."},
        ], title="Kapitelstopp")
        job = self.service.audiobook_import(source, "kapitelstopp.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0, 1, 2], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Kapitel nicht erreicht")
        self.assertEqual(self.service.audiobook_action(
            {"id": job["id"], "action": "stop"})["state"], "stopping")
        gate.set()
        stopped = self._wait_state(self.service, job["id"], "stopped")
        self._wait_runtime_free(self.service, job["id"])
        self.assertEqual(stopped["chapter"], 1)
        self.assertEqual(stopped["segment"], 1)
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls],
            ["Erster Satz.", "Zweiter Satz."],
        )
        self.service.audiobook_action({"id": job["id"], "action": "resume"})
        done = self._wait_state(self.service, job["id"], "done")
        self.assertEqual(done["chapter"], 2)
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls],
            ["Erster Satz.", "Zweiter Satz.", "Dritter Satz."],
        )
        self.assertTrue((self.fake_files.output_dir() / "Kapitelstopp.zip").is_file())

    def test_stop_while_exporting_does_not_duplicate_synthesis(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = threading.Event()
        self.fake_export.state["hold_before_checkpoint"] = (gate, entered)
        self.addCleanup(
            lambda: self.fake_export.state.update(hold_before_checkpoint=None),
        )
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz."},
        ], title="Exportstoppbuch")
        job = self.service.audiobook_import(source, "exportstopp.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered.is_set, message="Export nicht erreicht")
        self.assertEqual(self._snapshot_job(self.service, job["id"])["state"], "exporting")
        stopping = self.service.audiobook_action({"id": job["id"], "action": "stop"})
        self.assertIn(stopping["state"], ("stopping", "stopped"))
        self.fake_export.state["hold_before_checkpoint"] = None
        gate.set()
        final = self._wait_state(self.service, job["id"], {"stopped", "done"})
        self._wait_runtime_free(self.service, job["id"])
        self.assertEqual(final["error"], "")
        if final["state"] == "stopped":
            resumed = self.service.audiobook_action({"id": job["id"], "action": "resume"})
            self.assertIn(resumed["state"], ("queued", "generating", "exporting"))
            self._wait_state(self.service, job["id"], "done")
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls],
            ["Erster Satz.", "Zweiter Satz."],
        )
        output_dir = self.fake_files.output_dir()
        self.assertTrue((output_dir / "Exportstoppbuch.zip").is_file())
        entries = self.service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], ["Exportstoppbuch.zip"])

    def test_resume_stopped_with_new_service_reuses_segments_and_reports_selection(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered_second = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 2:
                entered_second.set()
                gate.wait(5.0)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Null", "text": "Nulltext."},
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz.\n\nDritter Satz."},
        ], title="Wiederaufnahmebuch")
        job = self.service.audiobook_import(source, "wieder.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [1], "format": "zip"})
        self._wait(entered_second.is_set, message="Zweites Segment nicht erreicht")
        self.assertEqual(self.service.audiobook_action(
            {"id": job["id"], "action": "stop"})["state"], "stopping")
        gate.set()
        stopped = self._wait_state(self.service, job["id"], "stopped")
        self.assertEqual(stopped["selected_chapters"], [1])
        self.assertEqual(stopped["format"], "wav_zip")
        self._wait_runtime_free(self.service, job["id"])
        self.assertEqual([call["text"] for call in FakeEngine.synth_calls],
                         ["Erster Satz.", "Zweiter Satz."])

        self._safe_shutdown(self.service)
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue((job_dir / "source.epub").is_file())
        FakeEngine.reset()
        new_service = self._new_service()
        restored = self._snapshot_job(new_service, job["id"])
        self.assertEqual(restored["state"], "stopped")
        self.assertEqual(restored["selected_chapters"], [1])
        self.assertEqual(restored["format"], "wav_zip")
        time.sleep(0.15)
        self.assertEqual(FakeEngine.load_count, 0)
        self.assertEqual(FakeEngine.synth_calls, [])
        resumed = new_service.audiobook_action({"id": job["id"], "action": "resume"})
        self.assertIn(resumed["state"], ("queued", "generating", "exporting"))
        self._wait_state(new_service, job["id"], "done")
        self.assertEqual([call["text"] for call in FakeEngine.synth_calls], ["Dritter Satz."])
        self.assertTrue((self.fake_files.output_dir() / "Wiederaufnahmebuch.zip").is_file())

    def test_shutdown_during_generation_restarts_stopped_and_resumes_without_repeats(self) -> None:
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
        self.assertTrue(job_dir.is_dir())
        self.assertTrue((job_dir / "source.epub").is_file())
        self.assertTrue((job_dir / "manifest.json").is_file())

        FakeEngine.reset()
        new_service = self._new_service()
        restored = self._snapshot_job(new_service, job["id"])
        self.assertEqual(restored["state"], "stopped")
        time.sleep(0.15)
        self.assertEqual(FakeEngine.load_count, 0)
        self.assertEqual(FakeEngine.synth_calls, [])
        resumed = new_service.audiobook_action({"id": job["id"], "action": "resume"})
        self.assertIn(resumed["state"], ("queued", "generating", "exporting"))
        self._wait_state(new_service, job["id"], "done")
        self.assertEqual(
            [call["text"] for call in FakeEngine.synth_calls],
            ["Zweiter Satz.", "Dritter Satz."],
        )
        self.assertTrue((self.fake_files.output_dir() / "Neustartbuch.zip").is_file())
        self.assertFalse(job_dir.exists())

    def test_cancel_rejects_keep_true_and_keep_false_removes_imported_job(self) -> None:
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Importabbruch")
        job = self.service.audiobook_import(source, "importabbruch.epub")
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        with self.assertRaises(ApiError) as ctx:
            self.service.audiobook_action({"id": job["id"], "action": "cancel", "keep": True})
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self._snapshot_job(self.service, job["id"])["state"], "imported")
        self.assertTrue(job_dir.is_dir())
        cancelled = self.service.audiobook_action(
            {"id": job["id"], "action": "cancel", "keep": False},
        )
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self.assertFalse(job_dir.exists())
        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job["id"]))
        self.assertFalse(job_dir.exists())

    def test_cancel_during_generation_removes_job_and_data(self) -> None:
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
        source = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz."},
        ], title="Laufabbruch")
        job = self.service.audiobook_import(source, "laufabbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered.is_set, message="Synthese nicht erreicht")
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self._wait_runtime_free(self.service, job["id"])
        self.assertFalse(job_dir.exists())
        self.assertIsNone(self.service._engine_reservation)
        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job["id"]))
        self.assertFalse(job_dir.exists())

    def test_cancel_while_stopping_and_of_stopped_job_removes_everything(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = threading.Event()

        def hook(engine, text, call_index, cancel):
            entered.set()
            gate.wait(5.0)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Stoppabbruch")
        job = self.service.audiobook_import(source, "stoppabbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered.is_set, message="Synthese nicht erreicht")
        self.assertEqual(self.service.audiobook_action(
            {"id": job["id"], "action": "stop"})["state"], "stopping")
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        gate.set()
        self._wait_job_gone(self.service, job["id"])
        self._wait_runtime_free(self.service, job["id"])
        self.assertFalse(job_dir.exists())

        FakeEngine.reset()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        entered2 = threading.Event()

        def hook2(engine, text, call_index, cancel):
            entered2.set()
            gate2.wait(5.0)

        FakeEngine.hook = hook2
        source2 = self._source([
            {"title": "Eins", "text": "Erster Satz.\n\nZweiter Satz."},
        ], title="Gestopptbuch")
        job2 = self.service.audiobook_import(source2, "gestoppt.epub")
        self.service.audiobook_start({"id": job2["id"], "chapters": [0], "format": "zip"})
        self._wait(entered2.is_set, message="Synthese nicht erreicht (Stopped)")
        self.assertEqual(self.service.audiobook_action(
            {"id": job2["id"], "action": "stop"})["state"], "stopping")
        gate2.set()
        self._wait_state(self.service, job2["id"], "stopped")
        self._wait_runtime_free(self.service, job2["id"])
        job2_dir = self.service._audiobook_jobs._store.job_dir(job2["id"])
        self.assertTrue((job2_dir / "source.epub").is_file())
        self.assertTrue((job2_dir / "manifest.json").is_file())
        self.assertTrue(list(job2_dir.rglob("*.wav")))
        cancelled2 = self.service.audiobook_action({"id": job2["id"], "action": "cancel"})
        self.assertEqual(cancelled2["state"], "cancelled")
        self._wait_job_gone(self.service, job2["id"])
        self.assertFalse(job2_dir.exists())
        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job2["id"]))
        self.assertFalse(job2_dir.exists())

    def test_cancel_error_job_removes_job_and_data(self) -> None:
        FakeEngine.fail_counts = {"Erster Satz.": 999}
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Fehlerabbruch")
        job = self.service.audiobook_import(source, "fehlerabbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait_state(self.service, job["id"], "error")
        self._wait_runtime_free(self.service, job["id"])
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue(job_dir.is_dir())
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self.assertFalse(job_dir.exists())
        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job["id"]))
        self.assertFalse(job_dir.exists())

    def test_cancel_partial_delete_leftovers_are_cleaned_on_restart(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = threading.Event()

        def hook(engine, text, call_index, cancel):
            entered.set()
            gate.wait(5.0)

        FakeEngine.hook = hook
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Teilabbruch")
        job = self.service.audiobook_import(source, "teilabbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(entered.is_set, message="Synthese nicht erreicht")
        self.service.audiobook_action({"id": job["id"], "action": "stop"})
        gate.set()
        self._wait_state(self.service, job["id"], "stopped")
        self._wait_runtime_free(self.service, job["id"])
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        self.assertTrue(list(job_dir.rglob("*.wav")))

        def partial_rmtree(path, *args, **kwargs):
            manifest = Path(path) / "manifest.json"
            if manifest.is_file():
                manifest.unlink()
            raise PermissionError("WAV gesperrt")

        with mock.patch("core.audiobook_manifest.shutil.rmtree", side_effect=partial_rmtree):
            cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
            self.assertEqual(cancelled["state"], "cancelled")
            self._wait_job_gone(self.service, job["id"])
        self.assertTrue(job_dir.is_dir())
        restored_manifest = job_dir / "manifest.json"
        self.assertTrue(restored_manifest.is_file())
        restored = json.loads(restored_manifest.read_text(encoding="utf-8"))
        self.assertEqual(restored["state"], "cancelled")
        self.assertTrue(restored["delete_requested"])
        self.assertTrue(list(job_dir.rglob("*.wav")))

        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job["id"]))
        self.assertFalse(job_dir.exists())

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

    # -- cancel after registration failures ------------------------------------------
    def test_cancel_after_failed_registration_removes_own_unregistered_file(self) -> None:
        for restart in (False, True):
            with self.subTest(new_service_between=restart):
                self.fake_files.state["fail_register"] = True
                title = "Abbruchbuch" if not restart else "Neustartabbruch"
                source = self._source([
                    {"title": "Eins", "text": "Erster Satz."},
                ], title=title)
                service = self.service
                job = service.audiobook_import(source, "abbruchregistrierung.epub")
                service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
                failed = self._wait_state(service, job["id"], "error")
                self.assertIn("Dateiliste", failed["error"])
                self._wait_runtime_free(service, job["id"])
                output_path = self.fake_files.output_dir() / f"{title}.zip"
                self.assertTrue(output_path.is_file())
                self.assertEqual(service.audiobook_files.list(), [])
                if restart:
                    self._safe_shutdown(service)
                    FakeEngine.reset()
                    service = self._new_service()
                    self.assertEqual(
                        self._snapshot_job(service, job["id"])["state"], "error",
                    )
                cancelled = service.audiobook_action({"id": job["id"], "action": "cancel"})
                self.assertEqual(cancelled["state"], "cancelled")
                self._wait_job_gone(service, job["id"])
                self.assertFalse(output_path.exists())
                self.assertEqual(service.audiobook_files.list(), [])

    def test_cancel_after_index_write_keeps_registered_file(self) -> None:
        self.fake_files.state["raise_after_register"] = True
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Registriertbuch")
        job = self.service.audiobook_import(source, "registriert.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Dateiliste", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        output_path = self.fake_files.output_dir() / "Registriertbuch.zip"
        self.assertTrue(output_path.is_file())
        self.assertEqual(
            [entry["filename"] for entry in self.service.audiobook_files.list()],
            ["Registriertbuch.zip"],
        )
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self.assertTrue(output_path.is_file())
        self.assertEqual(
            [entry["filename"] for entry in self.service.audiobook_files.list()],
            ["Registriertbuch.zip"],
        )

    def test_cancel_keeps_foreign_preexisting_file(self) -> None:
        output_dir = self.fake_files.output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        foreign = output_dir / "Fremdschutz.zip"
        foreign.write_bytes(b"PK-fremd")
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Fremdschutz")
        job = self.service.audiobook_import(source, "fremdschutz.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("existiert bereits", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self.assertTrue(foreign.is_file())
        self.assertEqual(foreign.read_bytes(), b"PK-fremd")

    def test_cancel_keeps_replaced_unregistered_output_file(self) -> None:
        self.fake_files.state["fail_register"] = True
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Tauschbuch")
        job = self.service.audiobook_import(source, "tauschbuch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        failed = self._wait_state(self.service, job["id"], "error")
        self.assertIn("Dateiliste", failed["error"])
        self._wait_runtime_free(self.service, job["id"])
        output_path = self.fake_files.output_dir() / "Tauschbuch.zip"
        self.assertTrue(output_path.is_file())
        output_path.write_bytes(b"PK-ausgetauscht")
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self.assertTrue(output_path.is_file())
        self.assertEqual(output_path.read_bytes(), b"PK-ausgetauscht")

    # -- startup recovery -------------------------------------------------------------
    def test_startup_restores_version1_states_without_autostart(self) -> None:
        states = [
            ("queued", "stopped"),
            ("generating", "stopped"),
            ("exporting", "stopped"),
            ("stopping", "stopped"),
            ("paused", "paused"),
            ("stopped", "stopped"),
            ("imported", "imported"),
            ("error", "error"),
        ]
        job_ids: dict[str, str] = {}
        for index, (source_state, _expected) in enumerate(states, start=1):
            job_id = f"ab-{index:016x}"
            job_ids[source_state] = job_id
            self._write_manifest_job(
                job_id, source_state, title=f"Rest {source_state}",
                settings=None if source_state == "imported" else self._fixture_settings(),
            )
        FakeEngine.reset()
        new_service = self._new_service()
        snapshot = {job["id"]: job for job in new_service.snapshot()["audiobooks"]}
        for source_state, expected in states:
            self.assertIn(job_ids[source_state], snapshot)
            self.assertEqual(snapshot[job_ids[source_state]]["state"], expected)
        time.sleep(0.15)
        self.assertEqual(FakeEngine.load_count, 0)
        self.assertEqual(FakeEngine.synth_calls, [])

        new_service.audiobook_start({
            "id": job_ids["imported"], "chapters": [0], "format": "zip",
        })
        self._wait_state(new_service, job_ids["imported"], "done")
        retried = new_service.audiobook_action({"id": job_ids["error"], "action": "retry"})
        self.assertIn(retried["state"], ("queued", "generating"))
        self._wait_state(new_service, job_ids["error"], "done")
        resumed = new_service.audiobook_action({"id": job_ids["stopped"], "action": "resume"})
        self.assertIn(resumed["state"], ("queued", "generating", "exporting"))
        self._wait_state(new_service, job_ids["stopped"], "done")
        resumed_paused = new_service.audiobook_action({"id": job_ids["paused"], "action": "resume"})
        self.assertIn(resumed_paused["state"], ("queued", "generating", "exporting"))
        self._wait_state(new_service, job_ids["paused"], "done")
        output_dir = self.fake_files.output_dir()
        for source_state in ("imported", "error", "stopped", "paused"):
            self.assertTrue(
                (output_dir / f"Rest {source_state}.zip").is_file(),
                f"Auftrag {source_state} wurde nicht abgeschlossen",
            )

    def test_startup_cleans_cancelled_and_done_leftovers_and_keeps_foreign_exports(self) -> None:
        finished, index_path, file_bytes, index_bytes, foreign = self._seed_foreign_exports()
        root = self.service._audiobook_jobs._store.root
        cleanup_ids = [
            "ab-1000000000000001",  # cancelled without intermediates
            "ab-1000000000000002",  # cancelled with delete_requested=True
            "ab-1000000000000003",  # done leftovers
        ]
        self._write_manifest_job(cleanup_ids[0], "cancelled", title="Leer gelöscht")
        self._write_manifest_job(
            cleanup_ids[1], "cancelled", title="Markiert gelöscht",
            with_intermediates=True, delete_requested=True,
        )
        self._write_manifest_job(
            cleanup_ids[2], "done", title="Fertig übrig", with_intermediates=True,
        )
        new_service = self._new_service()
        for job_id in cleanup_ids:
            self.assertFalse((root / job_id).exists(), f"Auftrag {job_id} nicht aufgeräumt")
        self.assertEqual(new_service.snapshot()["audiobooks"], [])
        entries = new_service.audiobook_files.list()
        self.assertEqual([entry["filename"] for entry in entries], [finished.name])
        self.assertEqual(finished.read_bytes(), file_bytes)
        self.assertEqual(index_path.read_bytes(), index_bytes)
        self.assertEqual(foreign.read_bytes(), b"PK-unberuehrt")

    def test_startup_recovers_legacy_cancelled_with_retained_data_as_stopped(self) -> None:
        job_id = "ab-2000000000000001"
        job_dir = self._write_manifest_job(
            job_id, "cancelled", title="Altbestand", with_intermediates=True,
        )
        new_service = self._new_service()
        restored = self._snapshot_job(new_service, job_id)
        self.assertEqual(restored["state"], "stopped")
        self.assertTrue((job_dir / "source.epub").is_file())
        self.assertTrue((job_dir / "segments" / "000" / "00000.wav").is_file())
        self.assertTrue((job_dir / "chapters" / "000.wav").is_file())
        self.assertTrue((job_dir / "manifest.json").is_file())
        resumed = new_service.audiobook_action({"id": job_id, "action": "resume"})
        self.assertIn(resumed["state"], ("queued", "generating", "exporting"))
        self._wait_state(new_service, job_id, "done")
        self.assertTrue((self.fake_files.output_dir() / "Altbestand.zip").is_file())
        self.assertFalse(job_dir.exists())

    def test_startup_leaves_corrupt_and_foreign_data_untouched(self) -> None:
        root = self.service._audiobook_jobs._store.root
        root.mkdir(parents=True, exist_ok=True)
        preserved: list[Path] = []
        unrelated = root / "keep-me.txt"
        unrelated.write_text("bleibt", encoding="utf-8")
        preserved.append(unrelated)
        foreign_dir = root / "fremder-Ordner"
        (foreign_dir / "inhalt.bin").parent.mkdir(parents=True, exist_ok=True)
        (foreign_dir / "inhalt.bin").write_bytes(b"fremd")
        preserved.append(foreign_dir / "inhalt.bin")

        corrupt_id = "ab-3000000000000001"
        corrupt_dir = root / corrupt_id
        (corrupt_dir / "segments" / "000").mkdir(parents=True)
        (corrupt_dir / "manifest.json").write_text("{kaputt", encoding="utf-8")
        (corrupt_dir / "segments" / "000" / "00000.wav").write_bytes(b"RIFFalt")
        preserved.extend([
            corrupt_dir / "manifest.json", corrupt_dir / "segments" / "000" / "00000.wav",
        ])

        unknown_version_id = "ab-3000000000000002"
        unknown_dir = self._write_manifest_job(
            unknown_version_id, "done", title="Fremde Version",
            version=2, with_intermediates=True,
        )
        preserved.extend([
            unknown_dir / "manifest.json",
            unknown_dir / "segments" / "000" / "00000.wav",
            unknown_dir / "chapters" / "000.wav",
            unknown_dir / "source.epub",
        ])

        broken_struct_id = "ab-3000000000000003"
        broken_struct_dir = root / broken_struct_id
        (broken_struct_dir / "segments").mkdir(parents=True)
        (broken_struct_dir / "manifest.json").write_text(
            json.dumps({"version": 1, "id": broken_struct_id, "state": "stopping"}),
            encoding="utf-8",
        )
        (broken_struct_dir / "segments" / "00000.wav").write_bytes(b"RIFFkaputt")
        preserved.extend([
            broken_struct_dir / "manifest.json", broken_struct_dir / "segments" / "00000.wav",
        ])

        flat_file = root / "ab-3000000000000004"
        flat_file.write_bytes(b"kein Ordner")
        preserved.append(flat_file)

        orphan_id = "ab-3000000000000005"
        orphan_dir = root / orphan_id
        (orphan_dir / "segments" / "000").mkdir(parents=True)
        orphan_wav = orphan_dir / "segments" / "000" / "00000.wav"
        orphan_wav.write_bytes(b"RIFFohne-manifest")
        preserved.append(orphan_wav)
        before = {path: path.read_bytes() for path in preserved}

        new_service = self._new_service()
        for path, content in before.items():
            self.assertTrue(path.is_file(), f"Fremde Datei entfernt: {path}")
            self.assertEqual(path.read_bytes(), content, f"Fremde Datei verändert: {path}")
        self.assertEqual(new_service.snapshot()["audiobooks"], [])
        self.assertTrue(unknown_dir.is_dir())
        self.assertTrue(orphan_dir.is_dir())
        self.assertTrue(orphan_wav.is_file())
        self.assertEqual(new_service.audiobook_files.list(), [])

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
    def test_thermal_pause_can_be_stopped(self) -> None:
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
        stopped_action = self.service.audiobook_action({"id": job["id"], "action": "stop"})
        self.assertIn(stopped_action["state"], ("stopping", "stopped"))
        gate.set()
        stopped = self._wait_state(self.service, job["id"], "stopped")
        self.assertEqual(stopped["error"], "")
        self._wait_runtime_free(self.service, job["id"])
        first_call = self.thermal.calls[0]
        self.assertEqual(first_call["gpu_ids"], ())
        self.assertTrue(callable(first_call["cancelled"]))
        self.assertTrue(first_call["cancelled"]())
        self.assertEqual(FakeEngine.load_count, 0)

    def test_thermal_pause_cancel_removes_job_and_is_respected(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.thermal.gate = gate
        source = self._source([
            {"title": "Eins", "text": "Erster Satz."},
        ], title="Thermalabbruch")
        job = self.service.audiobook_import(source, "thermalabbruch.epub")
        self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "zip"})
        self._wait(self.thermal.entered.is_set, message="Temperatur-Checkpoint nicht erreicht")
        self._wait(lambda: self._snapshot_job(self.service, job["id"])["state"] == "paused",
                   message="Thermische Pause nicht sichtbar")
        job_dir = self.service._audiobook_jobs._store.job_dir(job["id"])
        cancelled = self.service.audiobook_action({"id": job["id"], "action": "cancel"})
        self.assertEqual(cancelled["state"], "cancelled")
        self._wait_job_gone(self.service, job["id"])
        self._wait_runtime_free(self.service, job["id"])
        self.assertFalse(job_dir.exists())
        first_call = self.thermal.calls[0]
        self.assertEqual(first_call["gpu_ids"], ())
        self.assertTrue(callable(first_call["cancelled"]))
        self.assertTrue(first_call["cancelled"]())
        self.assertEqual(FakeEngine.load_count, 0)
        new_service = self._new_service()
        self.assertIsNone(self._find_job(new_service, job["id"]))
        self.assertFalse(job_dir.exists())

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
                    "„Andere“ FFmpeg herunterladen. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg."
                )
            return original(fmt)

        with mock.patch.object(self.fake_export, "check_format", side_effect=missing_ffmpeg):
            with self.assertRaises(ApiError) as ctx:
                self.service.audiobook_start({"id": job["id"], "chapters": [0], "format": "m4b"})
            self.assertEqual(ctx.exception.status, 400)
            self.assertIn("„Andere“", ctx.exception.message)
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
