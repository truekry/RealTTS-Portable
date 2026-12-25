"""Background audiobook pipeline: persistent job queue, segment synthesis and export hooks.

The manager owns one worker at a time (default: no parallel GPU synthesis), reserves the
engine through callbacks before a worker starts and persists progress atomically after each
validated segment.  Validated segments are reused after pause, errors or an app restart as
long as the complete identity (source EPUB, model/voice/parameters, text) is unchanged.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import logging
import os
import re
import secrets
import shutil
import struct
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from engines.registry import create_engine

from . import chapter_store, paths, pronunciation, segmentation
from .audio import OUTPUT_RATE, ChunkProcessor
from .audiobook_manifest import (
    MANIFEST_VERSION,
    RUNNING_STATES,
    JobStore,
    now_iso,
)
from .thermal import model_gpu_ids
from .util import exception_type, is_link_path

MAX_SEGMENT_ATTEMPTS = 2
MAX_ERROR_CHARS = 400
_WAV_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")
_COPY_BLOCK = 1024 * 1024
_IO_BLOCK = 64 * 1024
_OUTPUT_FORMATS = {"zip": "wav_zip", "wav": "wav_zip", "wav-zip": "wav_zip",
                   "wav_zip": "wav_zip", "m4b": "m4b"}


class AudiobookJobError(RuntimeError):
    """User-facing job error with an HTTP status hint."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status = int(status)


class _JobCancelled(Exception):
    pass


class _JobFailed(RuntimeError):
    pass


def _safe_error(exc: BaseException, fallback: str = "Unbekannter Fehler.") -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        text = fallback
    if len(text) > MAX_ERROR_CHARS:
        text = text[: MAX_ERROR_CHARS - 1] + "…"
    return text


def _plain(value):
    """Convert mapping / tuple values into plain JSON-compatible containers."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _module(name: str):
    try:
        return importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - missing/incompatible optional module
        raise RuntimeError(f"Modul {name} ist nicht verfügbar.") from exc


def _parse_book(path: Path, filename: str | None = None) -> dict:
    try:
        module = _module("core.epub")
        parser = getattr(module, "parse_epub", None)
        if not callable(parser):
            raise RuntimeError("EPUB-Parser fehlt.")
        raw = parser(Path(path), filename) if filename else parser(Path(path))
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 - parser errors are user-facing validation
        raise ValueError(_safe_error(exc, "EPUB konnte nicht gelesen werden.")) from exc
    if not isinstance(raw, Mapping):
        raise ValueError("EPUB-Parser lieferte kein gültiges Ergebnis.")
    raw_chapters = raw.get("chapters")
    if not isinstance(raw_chapters, (list, tuple)) or not raw_chapters:
        raise ValueError("EPUB enthält keine Kapitel.")
    chapters: list[dict] = []
    for index, item in enumerate(raw_chapters):
        if not isinstance(item, Mapping):
            raise ValueError("EPUB-Parser lieferte ein ungültiges Kapitel.")
        title_raw = item.get("title", "")
        title = str(title_raw).strip() if isinstance(title_raw, str) else ""
        if not title:
            title = f"Kapitel_{index + 1:03d}"
        text_raw = item.get("text", "")
        text = text_raw if isinstance(text_raw, str) else str(text_raw or "")
        chapters.append({"title": title, "text": text})
    title_raw = raw.get("title", "")
    author_raw = raw.get("author", "")
    return {
        "title": str(title_raw).strip() if isinstance(title_raw, str) else "",
        "author": str(author_raw).strip() if isinstance(author_raw, str) else "",
        "chapters": chapters,
    }


def _wav_header(sample_rate: int, data_bytes: int) -> bytes:
    rate = int(sample_rate)
    length = int(data_bytes)
    return _WAV_HEADER.pack(
        b"RIFF", 36 + length, b"WAVE", b"fmt ", 16, 1, 1, rate,
        rate * 2, 2, 16, b"data", length,
    )


def _wav_info(path: Path) -> tuple[int, int] | None:
    """Validate a 24 kHz mono s16le PCM WAV and return (rate, data_bytes), else None."""
    try:
        if is_link_path(path) or not path.is_file():
            return None
        size = path.stat().st_size
        if size <= _WAV_HEADER.size:
            return None
        with path.open("rb") as handle:
            raw = handle.read(_WAV_HEADER.size)
            if len(raw) != _WAV_HEADER.size:
                return None
            (riff, chunk_size, wave, fmt_tag, fmt_size, audio_fmt, channels,
             rate, byte_rate, block_align, bits, data_tag, data_size) = _WAV_HEADER.unpack(raw)
        if (riff != b"RIFF" or wave != b"WAVE" or fmt_tag != b"fmt " or data_tag != b"data"
                or fmt_size != 16 or audio_fmt != 1 or channels != 1 or bits != 16
                or rate != OUTPUT_RATE or byte_rate != OUTPUT_RATE * 2 or block_align != 2):
            return None
        if data_size <= 0 or data_size % 2 or chunk_size != 36 + data_size:
            return None
        if size != _WAV_HEADER.size + data_size:
            return None
        return int(rate), int(data_size)
    except OSError:
        return None


class _WavTempWriter:
    """Stream PCM into a temporary WAV next to the target and publish atomically."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".wav-", suffix=".tmp", dir=str(self.path.parent))
        self.temp_path = Path(temp_name)
        self.handle = os.fdopen(fd, "wb")
        self.handle.write(b"\x00" * _WAV_HEADER.size)
        self.data_bytes = 0
        self.saved = False

    def write_pcm(self, data: bytes) -> None:
        if not data:
            return
        if len(data) % 2:
            raise ValueError("Audiodaten sind nicht an s16le-Rahmen ausgerichtet.")
        self.handle.write(data)
        self.data_bytes += len(data)

    def write_silence(self, milliseconds: int) -> None:
        ms = int(milliseconds)
        if ms <= 0:
            return
        remaining = OUTPUT_RATE * 2 * ms // 1000
        while remaining > 0:
            chunk = min(_IO_BLOCK, remaining)
            self.handle.write(b"\x00" * chunk)
            self.data_bytes += chunk
            remaining -= chunk

    def commit(self) -> dict:
        if self.data_bytes <= 0:
            raise ValueError("Synthese lieferte keine Audiodaten.")
        handle = self.handle
        self.handle = None
        try:
            handle.seek(0)
            handle.write(_wav_header(OUTPUT_RATE, self.data_bytes))
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            try:
                handle.close()
            except OSError:
                pass
        os.replace(self.temp_path, self.path)
        self.saved = True
        return {
            "bytes": _WAV_HEADER.size + self.data_bytes,
            "seconds": self.data_bytes / 2.0 / float(OUTPUT_RATE),
            "sample_rate": OUTPUT_RATE,
        }

    def abort(self) -> None:
        if self.saved:
            return
        handle = getattr(self, "handle", None)
        self.handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        try:
            self.temp_path.unlink()
        except OSError:
            pass


def _copy_with_sha256(source: Path, target: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as reader, target.open("wb") as writer:
        while True:
            block = reader.read(_COPY_BLOCK)
            if not block:
                break
            digest.update(block)
            writer.write(block)
            size += len(block)
        writer.flush()
        os.fsync(writer.fileno())
    if size <= 0:
        raise ValueError("Die EPUB-Datei ist leer.")
    return digest.hexdigest(), size


def _pause_ms(boundary: str, pauses: Mapping) -> int:
    if boundary == "paragraph":
        key = "paragraph"
    elif boundary == "line":
        key = "line"
    elif boundary == "sentence":
        key = "sentence"
    else:
        return 0
    try:
        return max(0, int(pauses.get(key, 0)))
    except (TypeError, ValueError):
        return 0


def _expected_output_filename(title: str, fmt: str) -> str:
    book_title = " ".join(str(title).split()) if title is not None else ""
    book_title = book_title or "Ohne_Titel"
    safe = ""
    try:
        epub_module = importlib.import_module("core.epub")
        safe_name = getattr(epub_module, "safe_name", None)
        if callable(safe_name):
            try:
                safe = safe_name(book_title, "Ohne_Titel")
            except TypeError:
                safe = safe_name(book_title)
    except Exception:  # noqa: BLE001 - optional helper
        safe = ""
    if not isinstance(safe, str) or not safe:
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", book_title).strip(" .") or "Ohne_Titel"
    extension = ".zip" if fmt == "wav_zip" else ".m4b"
    return f"{safe}{extension}"


class _Runtime:
    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()
        self.wake = threading.Event()
        self.thread: threading.Thread | None = None
        self.keep_intermediates = True
        self.shutdown_requested = False
        self.phase = "generating"
        self.gpu_ids: tuple[str, ...] = ()


class AudiobookJobManager:
    """Persistent queue and worker for audiobook jobs (one active worker at a time)."""

    def __init__(self, *, try_acquire_engine, release_engine, thermal_checkpoint=None,
                 thermal_enabled=None, output_dir=None, register_output=None, root=None) -> None:
        self._store = JobStore(root)
        self._try_acquire = try_acquire_engine
        self._release_engine = release_engine
        self._thermal_checkpoint = thermal_checkpoint
        self._thermal_enabled = thermal_enabled
        self._output_dir = output_dir
        self._register_output = register_output
        self._lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._order: list[str] = []
        self._queue: list[str] = []
        self._runtimes: dict[str, _Runtime] = {}
        self._shutting_down = False
        self._load_existing()

    # -- loading / persistence -------------------------------------------------------
    def _load_existing(self) -> None:
        for loaded in self._store.load_all():
            job_id = loaded.get("id")
            if not isinstance(job_id, str):
                continue
            record = self._normalize_record(loaded)
            self._jobs[job_id] = record
            self._order.append(job_id)
            if record.get("state") == "paused" and record.get("pause_reason") == "restart":
                # Persist normalized visibility, ready segments stay untouched.
                try:
                    self._save_locked(record)
                except Exception as exc:  # noqa: BLE001
                    logging.warning("Hörbuch-Manifest konnte nicht aktualisiert werden (%s)", exception_type(exc))

    def _normalize_record(self, raw: dict) -> dict:
        record = copy.deepcopy(raw)
        record["version"] = MANIFEST_VERSION
        record["id"] = str(record["id"])
        record.setdefault("created_at", now_iso())
        record.setdefault("updated_at", record["created_at"])
        source = record.get("source") if isinstance(record.get("source"), Mapping) else {}
        record["source"] = {
            "filename": str(source.get("filename", "")),
            "sha256": str(source.get("sha256", "")),
            "size": int(source.get("size", 0)) if isinstance(source.get("size", 0), int) else 0,
            "file": str(source.get("file", "source.epub")),
        }
        record["title"] = str(record.get("title", "") or "")
        record["author"] = str(record.get("author", "") or "")
        titles = record.get("chapter_titles")
        if not isinstance(titles, list):
            titles = []
        record["chapter_titles"] = [str(title) for title in titles]
        chars = record.get("chapter_chars")
        if not isinstance(chars, list) or len(chars) != len(titles):
            chars = [0 for _ in titles]
        record["chapter_chars"] = [int(value) if isinstance(value, int) else 0 for value in chars]
        empty = record.get("empty_chapters")
        if not isinstance(empty, list):
            empty = [index for index, count in enumerate(record["chapter_chars"]) if count <= 0]
        record["empty_chapters"] = sorted({int(i) for i in empty if isinstance(i, int) and 0 <= i < len(titles)})
        state = str(record.get("state") or "imported")
        if state in RUNNING_STATES:
            record["resume_state"] = state if state in ("generating", "exporting") else "generating"
            record["state"] = "paused"
            record["pause_reason"] = "restart"
        elif state not in ("imported", "queued", "generating", "paused", "exporting", "error", "cancelled", "done"):
            state = "error"
            record["state"] = state
        record.setdefault("settings", None)
        if not isinstance(record.get("segments"), dict):
            record["segments"] = {}
        if not isinstance(record.get("chapter_files"), dict):
            record["chapter_files"] = {}
        record.setdefault("output", None)
        record["error"] = str(record.get("error", "") or "")
        record["pause_reason"] = str(record.get("pause_reason", "") or "")
        record["resume_state"] = str(record.get("resume_state", "") or "")
        progress = record.get("progress") if isinstance(record.get("progress"), Mapping) else {}
        record["progress"] = {
            "chapter": int(progress.get("chapter", -1)) if isinstance(progress.get("chapter", -1), int) else -1,
            "segment": int(progress.get("segment", 0)) if isinstance(progress.get("segment", 0), int) else 0,
            "segments": int(progress.get("segments", 0)) if isinstance(progress.get("segments", 0), int) else 0,
        }
        duration = record.get("duration_seconds", 0.0)
        record["duration_seconds"] = float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0 else 0.0
        record["retry_count"] = int(record.get("retry_count", 0)) if isinstance(record.get("retry_count", 0), int) else 0
        return record

    def _save_locked(self, record: dict) -> None:
        record["updated_at"] = now_iso()
        self._store.save(record)

    # -- public view -----------------------------------------------------------------
    def _public_record(self, record: dict) -> dict:
        progress = record.get("progress") if isinstance(record.get("progress"), Mapping) else {}
        return {
            "id": record["id"],
            "title": record.get("title", ""),
            "author": record.get("author", ""),
            "chapters": list(record.get("chapter_titles") or []),
            "empty_chapters": list(record.get("empty_chapters") or []),
            "state": record.get("state", "error"),
            "chapter": int(progress.get("chapter", -1)),
            "segment": int(progress.get("segment", 0)),
            "segments": int(progress.get("segments", 0)),
            "error": str(record.get("error") or ""),
        }

    def list_public(self) -> list[dict]:
        with self._lock:
            return [self._public_record(self._jobs[job_id]) for job_id in self._order if job_id in self._jobs]

    def job_public(self, job_id: str) -> dict:
        with self._lock:
            record = self._jobs.get(str(job_id))
            if record is None:
                raise AudiobookJobError("Auftrag nicht gefunden.", 404)
            return self._public_record(record)

    # -- import ----------------------------------------------------------------------
    def import_job(self, source_path, filename=None) -> dict:
        try:
            source = Path(str(source_path))
        except (TypeError, ValueError):
            raise AudiobookJobError("Ungültiger EPUB-Pfad.", 400) from None
        if not source.is_file():
            raise AudiobookJobError("Die EPUB-Datei wurde nicht gefunden.", 400)
        raw_name = str(filename) if filename is not None else source.name
        filename_clean = Path(raw_name.replace("\\", "/")).name or source.name or "Buch.epub"
        with self._lock:
            if self._shutting_down:
                raise AudiobookJobError("Die Anwendung wird beendet.", 503)
            while True:
                job_id = "ab-" + secrets.token_hex(8)
                if job_id in self._jobs:
                    continue
                try:
                    if self._store.job_dir(job_id).exists():
                        continue
                    job_dir = self._store.create_job_dir(job_id)
                    break
                except FileExistsError:
                    continue
                except OSError as exc:
                    logging.error("Hörbuch-Auftragsordner nicht anlegbar (%s)", exception_type(exc))
                    raise AudiobookJobError("Hörbuchauftrag konnte nicht angelegt werden.", 500) from None
        try:
            temp_source = job_dir / ".source.tmp"
            sha256, size = _copy_with_sha256(source, temp_source)
            final_source = job_dir / "source.epub"
            os.replace(temp_source, final_source)
            book = _parse_book(final_source, filename_clean)
            title = book["title"] or (Path(filename_clean).stem.strip() or "Buch")
            author = book["author"]
            chapters = book["chapters"]
            chapter_titles = [chapter["title"] for chapter in chapters]
            chapter_chars = [len(chapter["text"]) for chapter in chapters]
            empty_chapters = [index for index, chapter in enumerate(chapters)
                              if not str(chapter.get("text") or "").strip()]
            record = {
                "version": MANIFEST_VERSION,
                "id": job_id,
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "source": {
                    "filename": filename_clean,
                    "sha256": sha256,
                    "size": size,
                    "file": "source.epub",
                },
                "title": title,
                "author": author,
                "chapter_titles": chapter_titles,
                "chapter_chars": chapter_chars,
                "empty_chapters": empty_chapters,
                "state": "imported",
                "settings": None,
                "segments": {},
                "chapter_files": {},
                "output": None,
                "duration_seconds": 0.0,
                "error": "",
                "pause_reason": "",
                "resume_state": "",
                "progress": {"chapter": -1, "segment": 0, "segments": 0},
                "retry_count": 0,
            }
            self._store.save(record)
        except AudiobookJobError:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        except ValueError as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise AudiobookJobError(_safe_error(exc, "EPUB konnte nicht gelesen werden."), 400) from None
        except OSError as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            logging.error("EPUB-Import fehlgeschlagen (%s)", exception_type(exc))
            raise AudiobookJobError("EPUB konnte nicht importiert werden.", 500) from None
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(job_dir, ignore_errors=True)
            logging.error("EPUB-Import fehlgeschlagen (%s)", exception_type(exc))
            raise AudiobookJobError(_safe_error(exc, "EPUB konnte nicht importiert werden."), 400) from None
        with self._lock:
            self._jobs[job_id] = record
            self._order.append(job_id)
            return self._public_record(record)

    # -- start / actions -------------------------------------------------------------
    def configure_start(self, job_id: str, settings: dict, chapters: list[int], fmt: str) -> dict:
        with self._lock:
            record = self._jobs.get(str(job_id))
            if record is None:
                raise AudiobookJobError("Auftrag nicht gefunden.", 404)
            if record.get("state") != "imported":
                raise AudiobookJobError("Dieser Auftrag wurde bereits gestartet.", 409)
            try:
                clean_settings = _plain(settings)
                # Round-trip check: manifest must always be JSON-serialisable.
                json.dumps(clean_settings, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise AudiobookJobError("Ungültige Auftragseinstellungen.", 400) from exc
            clean_settings["chapters"] = list(chapters)
            clean_settings["format"] = str(fmt)
            record["settings"] = clean_settings
            record["state"] = "queued"
            record["error"] = ""
            record["pause_reason"] = ""
            record["resume_state"] = ""
            record["progress"] = {"chapter": -1, "segment": 0, "segments": 0}
            record["segments"] = {}
            record["chapter_files"] = {}
            record["output"] = None
            record["duration_seconds"] = 0.0
            record["retry_count"] = 0
            try:
                self._save_locked(record)
            except OSError as exc:
                raise AudiobookJobError("Auftrag konnte nicht gespeichert werden.", 500) from None
            if job_id not in self._queue:
                self._queue.append(job_id)
            return self._public_record(record)

    def action(self, job_id: str, action: str, keep: bool = False) -> dict:
        job_id = str(job_id)
        cleanup_now = False
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                raise AudiobookJobError("Auftrag nicht gefunden.", 404)
            state = record.get("state")
            runtime = self._runtimes.get(job_id)
            if action == "pause":
                if state == "paused":
                    return self._public_record(record)
                if state not in ("queued", "generating", "exporting"):
                    raise AudiobookJobError("Auftrag kann nicht pausiert werden.", 409)
                record["resume_state"] = state
                record["state"] = "paused"
                record["pause_reason"] = "manual"
                record["error"] = ""
                if runtime is not None:
                    runtime.pause_event.set()
                else:
                    if job_id in self._queue:
                        self._queue.remove(job_id)
                self._save_locked(record)
                return self._public_record(record)
            if action == "resume":
                if state != "paused":
                    raise AudiobookJobError("Auftrag ist nicht pausiert.", 409)
                if runtime is not None:
                    runtime.pause_event.clear()
                    runtime.wake.set()
                    resume_state = record.get("resume_state") or "generating"
                    if resume_state not in ("generating", "exporting"):
                        resume_state = "generating"
                    record["state"] = resume_state
                    record["pause_reason"] = ""
                    record["resume_state"] = ""
                    self._save_locked(record)
                    return self._public_record(record)
                record["state"] = "queued"
                record["pause_reason"] = ""
                record["resume_state"] = ""
                record["error"] = ""
                if job_id not in self._queue:
                    self._queue.append(job_id)
                self._save_locked(record)
                return self._public_record(record)
            if action == "cancel":
                if state == "done":
                    raise AudiobookJobError("Auftrag ist bereits abgeschlossen.", 409)
                if state == "imported":
                    record["state"] = "cancelled"
                    record["pause_reason"] = ""
                    record["resume_state"] = ""
                    self._save_locked(record)
                    return self._public_record(record)
                if state == "cancelled" and runtime is None:
                    if not keep:
                        cleanup_now = self._has_intermediates(record)
                    if cleanup_now:
                        self._cleanup_intermediates_locked(record)
                        self._save_locked(record)
                    return self._public_record(record)
                record["state"] = "cancelled"
                record["pause_reason"] = ""
                record["resume_state"] = ""
                record["error"] = ""
                if runtime is not None:
                    runtime.keep_intermediates = bool(keep)
                    runtime.cancel_event.set()
                    runtime.pause_event.clear()
                    runtime.wake.set()
                    self._save_locked(record)
                    return self._public_record(record)
                if job_id in self._queue:
                    self._queue.remove(job_id)
                if not keep and self._has_intermediates(record):
                    self._cleanup_intermediates_locked(record)
                self._save_locked(record)
                return self._public_record(record)
            if action == "retry":
                if runtime is not None:
                    raise AudiobookJobError("Auftrag wird noch beendet.", 409)
                if state not in ("error", "cancelled"):
                    raise AudiobookJobError("Auftrag kann nicht wiederholt werden.", 409)
                if not isinstance(record.get("settings"), Mapping):
                    raise AudiobookJobError("Auftrag wurde nicht gestartet.", 409)
                record["state"] = "queued"
                record["error"] = ""
                record["pause_reason"] = ""
                record["resume_state"] = ""
                record["retry_count"] = int(record.get("retry_count", 0)) + 1
                if job_id not in self._queue:
                    self._queue.append(job_id)
                self._save_locked(record)
                return self._public_record(record)
            raise AudiobookJobError("Unbekannte Aktion.", 400)

    def _has_intermediates(self, record: dict) -> bool:
        return bool(record.get("segments") or record.get("chapter_files"))

    def _cleanup_intermediates_locked(self, record: dict) -> None:
        job_dir = self._store.job_dir(record["id"])
        for name in ("segments", "chapters"):
            target = job_dir / name
            if target.exists() or is_link_path(target):
                try:
                    if target.is_dir() and not is_link_path(target):
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                except OSError as exc:
                    logging.warning("Zwischendateien nicht entfernbar (%s)", exception_type(exc))
        record["segments"] = {}
        record["chapter_files"] = {}

    def _remove_intermediates(self, job_id: str) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is not None and self._has_intermediates(record):
                self._cleanup_intermediates_locked(record)
                try:
                    self._save_locked(record)
                except OSError as exc:
                    logging.warning("Manifest nach Bereinigung nicht speicherbar (%s)", exception_type(exc))

    # -- scheduling ------------------------------------------------------------------
    def kick(self) -> None:
        """Start the next queued job if the engine is free (never called under manager lock)."""
        while True:
            with self._lock:
                if self._shutting_down or self._runtimes:
                    return
                candidate = next((jid for jid in self._queue if jid in self._jobs), None)
                if candidate is None:
                    self._queue.clear()
                    return
                record = self._jobs.get(candidate)
                if record is None or record.get("state") != "queued":
                    self._queue.remove(candidate)
                    continue
            try:
                acquired = bool(self._try_acquire(candidate))
            except Exception as exc:  # noqa: BLE001
                logging.error("Engine-Reservierung fehlgeschlagen (%s)", exception_type(exc))
                acquired = False
            if not acquired:
                return
            with self._lock:
                record = self._jobs.get(candidate)
                if (self._shutting_down or record is None or record.get("state") != "queued"
                        or candidate in self._runtimes or self._runtimes):
                    start = False
                else:
                    if candidate in self._queue:
                        self._queue.remove(candidate)
                    runtime = _Runtime(candidate)
                    self._runtimes[candidate] = runtime
                    record["state"] = "generating"
                    record["error"] = ""
                    record["pause_reason"] = ""
                    record["resume_state"] = ""
                    try:
                        self._save_locked(record)
                    except OSError as exc:
                        logging.error("Hörbuch-Manifest nicht speicherbar (%s)", exception_type(exc))
                    thread = threading.Thread(
                        target=self._run_runtime, args=(runtime,),
                        name=f"audiobook-{candidate}", daemon=True,
                    )
                    runtime.thread = thread
                    start = True
            if start:
                try:
                    thread.start()
                except Exception as exc:  # noqa: BLE001
                    logging.error("Hörbuch-Worker konnte nicht starten (%s)", exception_type(exc))
                    with self._lock:
                        self._runtimes.pop(candidate, None)
                        rec = self._jobs.get(candidate)
                        if rec is not None:
                            rec["state"] = "error"
                            rec["error"] = "Hintergrundauftrag konnte nicht gestartet werden."
                            try:
                                self._save_locked(rec)
                            except OSError:
                                pass
                    try:
                        self._release_engine(candidate)
                    except Exception:  # noqa: BLE001
                        pass
                    return
                return
            try:
                self._release_engine(candidate)
            except Exception:  # noqa: BLE001
                pass
            return

    # -- worker ----------------------------------------------------------------------
    def _run_runtime(self, runtime: _Runtime) -> None:
        job_id = runtime.job_id
        outcome = "error"
        try:
            self._worker_body(runtime)
            outcome = "done"
        except _JobCancelled:
            outcome = "cancelled"
        except _JobFailed as exc:
            if runtime.cancel_event.is_set():
                outcome = "cancelled"
            else:
                logging.error("Hörbuchauftrag fehlgeschlagen (%s)", job_id)
                self._fail_job(job_id, _safe_error(exc))
        except Exception as exc:  # noqa: BLE001
            if runtime.cancel_event.is_set():
                outcome = "cancelled"
            else:
                logging.error("Hörbuchauftrag fehlgeschlagen (%s, %s)", job_id, exception_type(exc))
                self._fail_job(job_id, _safe_error(exc))
        finally:
            cleanup = False
            with self._lock:
                record = self._jobs.get(job_id)
                shutdown = runtime.shutdown_requested or self._shutting_down
                if outcome == "cancelled":
                    if shutdown:
                        if record is not None and record.get("state") not in (
                                "done", "error", "cancelled", "imported"):
                            resume_state = "generating"
                            try:
                                settings = record.get("settings")
                                segment_map = record.get("segments")
                                # A fully segmented job that was interrupted during export resumes export.
                                chapter_count = len(record.get("chapter_titles") or [])
                                selected = (settings or {}).get("chapters") if isinstance(settings, Mapping) else []
                                all_ready = bool(selected) and isinstance(segment_map, Mapping)
                                if all_ready:
                                    for chapter_index in selected:
                                        if not isinstance(segment_map.get(str(chapter_index)), list):
                                            all_ready = False
                                            break
                                if all_ready and record.get("chapter_files"):
                                    resume_state = "exporting"
                            except Exception:  # noqa: BLE001
                                resume_state = "generating"
                            record["state"] = "paused"
                            record["pause_reason"] = "shutdown"
                            record["resume_state"] = resume_state
                            try:
                                self._save_locked(record)
                            except OSError:
                                pass
                    else:
                        if record is not None:
                            record["state"] = "cancelled"
                            record["pause_reason"] = ""
                            record["resume_state"] = ""
                            try:
                                self._save_locked(record)
                            except OSError:
                                pass
                        cleanup = not runtime.keep_intermediates
                elif outcome == "done":
                    if record is not None and record.get("state") != "done":
                        # Safety net; normal path stores done after registration.
                        pass
            if cleanup:
                self._remove_intermediates(job_id)
            with self._lock:
                self._runtimes.pop(job_id, None)
            try:
                self._release_engine(job_id)
            except Exception as exc:  # noqa: BLE001
                logging.warning("Engine-Reservierung nicht freigegeben (%s)", exception_type(exc))
            self.kick()

    def _fail_job(self, job_id: str, message: str) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            if record.get("state") in ("cancelled", "done"):
                return
            record["state"] = "error"
            record["error"] = message[:MAX_ERROR_CHARS]
            record["pause_reason"] = ""
            record["resume_state"] = ""
            try:
                self._save_locked(record)
            except OSError as exc:
                logging.error("Fehlerzustand nicht speicherbar (%s)", exception_type(exc))

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._shutting_down = True
            runtimes = list(self._runtimes.values())
            for runtime in runtimes:
                runtime.shutdown_requested = True
                runtime.cancel_event.set()
                runtime.pause_event.clear()
                runtime.wake.set()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for runtime in runtimes:
            thread = runtime.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    # -- checkpoint ------------------------------------------------------------------
    def _checkpoint(self, runtime: _Runtime, phase: str, external_cancel=None) -> None:
        job_id = runtime.job_id

        def is_cancelled() -> bool:
            if runtime.cancel_event.is_set():
                return True
            if callable(external_cancel):
                try:
                    return bool(external_cancel())
                except Exception:  # noqa: BLE001 - external cancellation probe failure cancels safely
                    return True
            return False

        while True:
            if is_cancelled():
                raise _JobCancelled()
            while runtime.pause_event.is_set():
                if is_cancelled():
                    raise _JobCancelled()
                runtime.wake.wait(0.1)
                runtime.wake.clear()
            if is_cancelled():
                raise _JobCancelled()
            if runtime.pause_event.is_set():
                continue
            use_thermal = self._thermal_checkpoint is not None and (
                self._thermal_enabled is None or bool(self._thermal_enabled())
            )
            if use_thermal:
                with self._lock:
                    record = self._jobs.get(job_id)
                    if record is not None and record.get("state") not in ("cancelled", "error", "done"):
                        record["state"] = "paused"
                        record["pause_reason"] = "thermal"
            thermal_error: BaseException | None = None
            try:
                if use_thermal:
                    self._thermal_checkpoint(is_cancelled, runtime.gpu_ids)
            except Exception as exc:  # noqa: BLE001
                if is_cancelled():
                    raise _JobCancelled() from exc
                thermal_error = exc
            finally:
                if use_thermal:
                    with self._lock:
                        record = self._jobs.get(job_id)
                        if (thermal_error is None and record is not None
                                and record.get("state") == "paused"
                                and record.get("pause_reason") == "thermal"
                                and not runtime.pause_event.is_set()
                                and not runtime.cancel_event.is_set()):
                            record["state"] = phase
                            record["pause_reason"] = ""
            if thermal_error is not None:
                raise _JobFailed(
                    "Temperaturwächter nicht verfügbar: " + _safe_error(thermal_error)
                ) from thermal_error
            if is_cancelled():
                raise _JobCancelled()
            if runtime.pause_event.is_set():
                continue
            return

    # -- worker body -----------------------------------------------------------------
    def _job_file(self, job_dir: Path, relative: str) -> Path:
        raw = str(relative or "")
        if not raw or Path(raw).is_absolute():
            raise _JobFailed("Ungültiger Zwischendateipfad.")
        candidate = job_dir / raw
        try:
            resolved_dir = job_dir.resolve()
            resolved = candidate.resolve()
        except OSError as exc:
            raise _JobFailed("Zwischendatei nicht lesbar.") from exc
        if resolved_dir not in resolved.parents:
            raise _JobFailed("Ungültiger Zwischendateipfad.")
        if is_link_path(candidate) or is_link_path(candidate.parent):
            raise _JobFailed("Zwischendatei ist ungültig (Verknüpfung).")
        return resolved

    def _update_progress(self, job_id: str, progress: dict, *, persist: bool = False) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            record["progress"] = {
                "chapter": int(progress.get("chapter", -1)),
                "segment": int(progress.get("segment", 0)),
                "segments": int(progress.get("segments", 0)),
            }
            if persist:
                try:
                    self._save_locked(record)
                except OSError as exc:
                    logging.warning("Fortschritt nicht speicherbar (%s)", exception_type(exc))

    def _set_state(self, job_id: str, state: str, *, error: str | None = None,
                   persist: bool = True) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            record["state"] = state
            if error is not None:
                record["error"] = error
            if state in ("generating", "exporting"):
                record["pause_reason"] = ""
            if persist:
                self._save_locked(record)

    def _existing_segments(self, record: dict, chapter_index: int) -> dict[int, dict]:
        raw = record.get("segments")
        if not isinstance(raw, Mapping):
            return {}
        entries = raw.get(str(chapter_index))
        if not isinstance(entries, list):
            return {}
        result: dict[int, dict] = {}
        for item in entries:
            if isinstance(item, Mapping) and isinstance(item.get("index"), int):
                result[int(item["index"])] = dict(item)
        return result

    def _segment_key(self, base_identity, source_sha: str, chapter_index: int,
                     segment_index: int, text: str, spoken: str, settings: Mapping) -> str:
        payload = {
            "base": base_identity,
            "source_sha256": source_sha,
            "chapter": chapter_index,
            "segment": segment_index,
            "text": text,
            "spoken": spoken,
            "speed": settings.get("speed"),
            "volume": settings.get("volume"),
            "pauses_ms": settings.get("pauses_ms"),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _synthesize_segment(self, runtime: _Runtime, adapter, voice, spoken: str,
                            instruct: str, generation, speed: float, path: Path) -> dict:
        if runtime.cancel_event.is_set():
            raise _JobCancelled()
        writer = _WavTempWriter(path)
        try:
            processor = ChunkProcessor(speed)
            kwargs = {"generation": generation} if generation else {}
            iterator = adapter.synthesize_stream(
                spoken, voice, runtime.cancel_event, instruct, **kwargs
            )
            try:
                for chunk in iterator:
                    if runtime.cancel_event.is_set():
                        raise _JobCancelled()
                    pcm = getattr(chunk, "pcm", None)
                    rate = getattr(chunk, "sample_rate", None)
                    if not isinstance(pcm, (bytes, bytearray, memoryview)):
                        raise ValueError("Ungültige Audiodaten der Engine.")
                    pcm = bytes(pcm)
                    if not pcm:
                        continue
                    out = processor.process(pcm, rate)
                    if out:
                        if runtime.cancel_event.is_set():
                            raise _JobCancelled()
                        writer.write_pcm(out)
                tail = processor.flush()
                if tail:
                    if runtime.cancel_event.is_set():
                        raise _JobCancelled()
                    writer.write_pcm(tail)
            finally:
                close = getattr(iterator, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
            if runtime.cancel_event.is_set():
                raise _JobCancelled()
            return writer.commit()
        except BaseException:
            writer.abort()
            raise

    def _record_segment(self, job_id: str, chapter_index: int, segment_index: int,
                        key: str, relative: str, stats: dict, total_segments: int,
                        completed_segments: int) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            segments = record.setdefault("segments", {})
            entries = segments.setdefault(str(chapter_index), [])
            entry = {
                "index": segment_index,
                "key": key,
                "status": "ready",
                "file": relative,
                "bytes": int(stats.get("bytes", 0)),
                "seconds": float(stats.get("seconds", 0.0)),
                "sample_rate": int(stats.get("sample_rate", OUTPUT_RATE)),
            }
            while len(entries) <= segment_index:
                entries.append(None)
            entries[segment_index] = entry
            record["progress"] = {
                "chapter": int(chapter_index),
                "segment": int(completed_segments),
                "segments": int(total_segments),
            }
            if record.get("state") not in ("paused", "cancelled", "error"):
                record["state"] = "generating"
            record["error"] = ""
            try:
                self._save_locked(record)
            except OSError as exc:
                raise _JobFailed("Auftragsfortschritt konnte nicht gespeichert werden.") from exc

    def _record_chapter_file(self, job_id: str, chapter_index: int, relative: str,
                             seconds: float) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return
            files = record.setdefault("chapter_files", {})
            files[str(chapter_index)] = {"file": relative, "seconds": float(seconds)}
            try:
                self._save_locked(record)
            except OSError as exc:
                raise _JobFailed("Kapiteldatei konnte nicht im Manifest gespeichert werden.") from exc

    def _assemble_chapter(self, job_dir: Path, plan: dict, pauses: Mapping, out_path: Path) -> dict:
        writer = _WavTempWriter(out_path)
        try:
            segments = plan["segments"]
            boundaries = plan.get("boundaries") or []
            for index, segment in enumerate(segments):
                seg_path = self._job_file(job_dir, segment["file"])
                info = _wav_info(seg_path)
                if info is None:
                    raise _JobFailed("Zwischensegment fehlt oder ist beschädigt.")
                _rate, data_size = info
                with seg_path.open("rb") as handle:
                    handle.seek(_WAV_HEADER.size)
                    remaining = data_size
                    while remaining > 0:
                        block = handle.read(min(_IO_BLOCK, remaining))
                        if not block:
                            raise _JobFailed("Zwischensegment ist unvollständig.")
                        writer.write_pcm(block)
                        remaining -= len(block)
                if index < len(segments) - 1:
                    boundary = boundaries[index] if index < len(boundaries) else ""
                    pause = _pause_ms(boundary, pauses)
                    if pause > 0:
                        writer.write_silence(pause)
            return writer.commit()
        except BaseException:
            writer.abort()
            raise

    def _register_published(self, path: Path, record: dict, fmt: str,
                            duration_seconds: float) -> None:
        if self._register_output is None:
            raise _JobFailed("Dateispeicher für Hörbücher ist nicht verfügbar.")
        try:
            self._register_output(
                path,
                title=record.get("title", ""),
                author=record.get("author", ""),
                format=fmt,
                duration_seconds=duration_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _JobCancelled):
                raise
            raise _JobFailed(
                "Veröffentlichung in der Dateiliste fehlgeschlagen: " + _safe_error(exc)
            ) from exc

    def _worker_body(self, runtime: _Runtime) -> None:
        job_id = runtime.job_id
        with self._lock:
            record_snapshot = copy.deepcopy(self._jobs.get(job_id) or {})
            record_snapshot["empty_chapters"] = list(
                (self._jobs.get(job_id) or {}).get("empty_chapters") or []
            )
        if not record_snapshot:
            raise _JobFailed("Auftrag nicht gefunden.")
        settings = record_snapshot.get("settings")
        if not isinstance(settings, Mapping):
            raise _JobFailed("Auftrag wurde nicht gestartet.")
        job_dir = self._store.job_dir(job_id)
        source_info = record_snapshot.get("source") or {}
        source_path = self._job_file(job_dir, source_info.get("file", "source.epub"))
        try:
            actual_sha = _sha256_file(source_path)
        except OSError as exc:
            raise _JobFailed("Gespeicherte EPUB-Quelle ist nicht lesbar.") from exc
        if actual_sha != source_info.get("sha256"):
            raise _JobFailed("Die gespeicherte EPUB-Quelle wurde verändert. Bitte neu importieren.")
        filename = str(source_info.get("filename") or "")
        try:
            parsed = _parse_book(source_path, filename)
        except Exception as exc:  # noqa: BLE001
            if runtime.cancel_event.is_set():
                raise _JobCancelled() from exc
            raise _JobFailed(_safe_error(exc, "EPUB konnte nicht gelesen werden.")) from exc
        chapters = parsed["chapters"]
        chapter_titles = list(record_snapshot.get("chapter_titles") or [])
        if len(chapter_titles) != len(chapters):
            chapter_titles = [chapter["title"] for chapter in chapters]
        selected_raw = settings.get("chapters")
        if not isinstance(selected_raw, (list, tuple)) or not selected_raw:
            raise _JobFailed("Ungültige Kapitelauswahl.")
        try:
            selected = [int(index) for index in selected_raw]
        except (TypeError, ValueError):
            raise _JobFailed("Ungültige Kapitelauswahl.") from None
        for chapter_index in selected:
            if chapter_index < 0 or chapter_index >= len(chapters):
                raise _JobFailed("Ungültige Kapitelauswahl.")
            if not str(chapters[chapter_index].get("text") or "").strip():
                raise _JobFailed(
                    f"Kapitel „{chapter_titles[chapter_index]}“ enthält keinen Text."
                )
        fmt = str(settings.get("format") or "")
        if fmt not in ("wav_zip", "m4b"):
            raise _JobFailed("Ungültiges Ausgabeformat.")
        model = settings.get("model")
        if not isinstance(model, Mapping):
            raise _JobFailed("Modelldaten fehlen für diesen Auftrag.")
        model = dict(model)
        runtime.gpu_ids = model_gpu_ids(model)
        voice_id = str(settings.get("voice_id") or "")
        instruct = str(settings.get("instruct") or "")
        language = str(settings.get("language") or "")
        speed = float(settings.get("speed", 1.0))
        volume = float(settings.get("volume", 0.8))
        pauses = settings.get("pauses_ms") if isinstance(settings.get("pauses_ms"), Mapping) else {}
        generation = settings.get("generation") if isinstance(settings.get("generation"), Mapping) else {}
        try:
            dictionary = pronunciation.compile_dictionary(pronunciation.list_entries())
        except Exception as exc:  # noqa: BLE001 - unreadable dictionary means no overrides
            logging.warning("Aussprache-Wörterbuch nicht lesbar (%s)", exception_type(exc))
            dictionary = pronunciation.compile_dictionary([])
        try:
            base_identity = chapter_store.take_identity(
                model, voice_id, instruct, language, "", [], generation
            )
        except Exception as exc:  # noqa: BLE001
            logging.warning("Segmentidentität unvollständig (%s)", exception_type(exc))
            base_identity = {"fallback": {
                "model_id": settings.get("model_id"), "voice_id": voice_id,
                "instruct": instruct, "language": language,
                "generation": _plain(generation),
            }}
        seg_cfg = model.get("segmentation") if isinstance(model.get("segmentation"), Mapping) else {}
        max_chars = int(seg_cfg.get("max_chars", 220))
        first_max_chars = int(seg_cfg.get("first_max_chars", 140))
        plans: list[dict] = []
        for chapter_index in selected:
            text = str(chapters[chapter_index].get("text") or "")
            live_text = text.replace("\r\n", "\n").replace("\r", "\n")
            spans = segmentation.split_text_spans(
                live_text, max_chars=max_chars, first_max_chars=first_max_chars
            )
            if not spans:
                raise _JobFailed(f"Kapitel „{chapter_titles[chapter_index]}“ enthält keinen Text.")
            boundaries = segmentation.boundaries(live_text, spans)
            existing = self._existing_segments(record_snapshot, chapter_index)
            segment_entries: list[dict] = []
            for seg_index, (seg_text, _start, _end) in enumerate(spans):
                spoken = dictionary.apply(seg_text)
                key = self._segment_key(
                    base_identity, str(source_info.get("sha256") or ""), chapter_index,
                    seg_index, seg_text, spoken, settings,
                )
                relative = f"segments/{chapter_index:03d}/{seg_index:05d}.wav"
                ready = False
                entry = existing.get(seg_index)
                if (isinstance(entry, Mapping) and entry.get("status") == "ready"
                        and entry.get("key") == key and entry.get("file") == relative):
                    try:
                        seg_path = self._job_file(job_dir, relative)
                    except _JobFailed:
                        seg_path = None
                    if seg_path is not None and _wav_info(seg_path) is not None:
                        ready = True
                segment_entries.append({
                    "index": seg_index, "text": seg_text, "spoken": spoken,
                    "key": key, "file": relative, "ready": ready,
                })
            plans.append({
                "chapter": chapter_index,
                "title": chapter_titles[chapter_index],
                "boundaries": boundaries,
                "segments": segment_entries,
            })
        if not plans:
            raise _JobFailed("Keine Kapitel ausgewählt.")
        first_plan = plans[0]
        self._update_progress(job_id, {
            "chapter": first_plan["chapter"],
            "segment": sum(1 for item in first_plan["segments"] if item["ready"]),
            "segments": len(first_plan["segments"]),
        })
        missing = [(plan, segment) for plan in plans for segment in plan["segments"] if not segment["ready"]]
        if missing:
            self._set_state(job_id, "generating")
            self._checkpoint(runtime, "generating")
            adapter = None
            try:
                try:
                    adapter = create_engine(model)
                    adapter.load(paths.ROOT, cancel=runtime.cancel_event)
                except Exception as exc:  # noqa: BLE001
                    if runtime.cancel_event.is_set():
                        raise _JobCancelled() from exc
                    raise _JobFailed("Engine konnte nicht geladen werden: " + _safe_error(exc)) from exc
                if runtime.cancel_event.is_set():
                    raise _JobCancelled()
                try:
                    voices = {voice.id: voice for voice in adapter.list_voices()}
                except Exception as exc:  # noqa: BLE001
                    if runtime.cancel_event.is_set():
                        raise _JobCancelled() from exc
                    raise _JobFailed("Stimmenliste konnte nicht gelesen werden: " + _safe_error(exc)) from exc
                voice = voices.get(voice_id)
                if voice is None:
                    raise _JobFailed("Die gewählte Stimme ist für das aktive Modell nicht verfügbar.")
                for plan in plans:
                    if runtime.cancel_event.is_set():
                        raise _JobCancelled()
                    ready_count = sum(1 for item in plan["segments"] if item["ready"])
                    self._update_progress(job_id, {
                        "chapter": plan["chapter"], "segment": ready_count,
                        "segments": len(plan["segments"]),
                    }, persist=True)
                    for segment in plan["segments"]:
                        if segment["ready"]:
                            continue
                        if runtime.cancel_event.is_set():
                            raise _JobCancelled()
                        self._checkpoint(runtime, "generating")
                        seg_path = self._job_file(job_dir, segment["file"])
                        last_error: BaseException | None = None
                        for attempt in range(MAX_SEGMENT_ATTEMPTS):
                            if runtime.cancel_event.is_set():
                                raise _JobCancelled()
                            try:
                                stats = self._synthesize_segment(
                                    runtime, adapter, voice, segment["spoken"], instruct,
                                    generation, speed, seg_path,
                                )
                                last_error = None
                                break
                            except _JobCancelled:
                                raise
                            except Exception as exc:  # noqa: BLE001
                                if runtime.cancel_event.is_set():
                                    raise _JobCancelled() from exc
                                last_error = exc
                                logging.warning(
                                    "Hörbuchsegment fehlgeschlagen (%s, Versuch %d/%d)",
                                    exception_type(exc), attempt + 1, MAX_SEGMENT_ATTEMPTS,
                                )
                                if attempt + 1 < MAX_SEGMENT_ATTEMPTS:
                                    self._checkpoint(runtime, "generating")
                        if last_error is not None:
                            raise _JobFailed("Synthese fehlgeschlagen: " + _safe_error(last_error)) from last_error
                        segment["ready"] = True
                        completed = sum(1 for item in plan["segments"] if item["ready"])
                        self._record_segment(
                            job_id, plan["chapter"], segment["index"], segment["key"],
                            segment["file"], stats, len(plan["segments"]), completed,
                        )
            finally:
                if adapter is not None:
                    try:
                        adapter.unload()
                    except Exception as exc:  # noqa: BLE001
                        logging.warning("Engine konnte nicht entladen werden (%s)", exception_type(exc))
        # Assemble chapters and export (host-side work, no GPU sensor required)
        runtime.gpu_ids = ()
        self._checkpoint(runtime, "exporting")
        if runtime.cancel_event.is_set():
            raise _JobCancelled()
        self._set_state(job_id, "exporting")
        runtime.phase = "exporting"
        chapters_dir = job_dir / "chapters"
        try:
            chapters_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _JobFailed("Kapitelordner konnte nicht angelegt werden.") from exc
        pairs: list[tuple[str, Path]] = []
        total_duration = 0.0
        for plan in plans:
            if runtime.cancel_event.is_set():
                raise _JobCancelled()
            self._checkpoint(runtime, "exporting")
            if runtime.cancel_event.is_set():
                raise _JobCancelled()
            relative = f"chapters/{plan['chapter']:03d}.wav"
            out_path = self._job_file(job_dir, relative)
            stats = self._assemble_chapter(job_dir, plan, pauses, out_path)
            total_duration += float(stats.get("seconds", 0.0))
            self._record_chapter_file(job_id, plan["chapter"], relative, float(stats.get("seconds", 0.0)))
            pairs.append((plan["title"], out_path))
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                raise _JobFailed("Auftrag nicht gefunden.")
            record["duration_seconds"] = round(total_duration, 3)
            try:
                self._save_locked(record)
            except OSError as exc:
                raise _JobFailed("Auftragsdauer konnte nicht gespeichert werden.") from exc
        output_dir_cb = self._output_dir
        try:
            output_dir = Path(output_dir_cb() if callable(output_dir_cb) else output_dir_cb)
        except Exception as exc:  # noqa: BLE001
            raise _JobFailed("Ausgabeverzeichnis konnte nicht ermittelt werden.") from exc
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                raise _JobFailed("Auftrag nicht gefunden.")
            output_info = record.get("output") if isinstance(record.get("output"), Mapping) else None
            duration_seconds = float(record.get("duration_seconds", total_duration) or total_duration)
        published: Path | None = None
        if isinstance(output_info, Mapping):
            stored_name = str(output_info.get("filename") or "")
            candidate = (output_dir / stored_name) if stored_name else None
            if (candidate is not None and output_info.get("format") == fmt
                    and candidate.is_file() and not is_link_path(candidate)):
                if output_info.get("exported"):
                    published = candidate
                elif (not output_info.get("preexisting")
                      and stored_name == _expected_output_filename(record_snapshot.get("title", ""), fmt)):
                    # App stopped between atomic publication and manifest update; adopt our file.
                    published = candidate
                    with self._lock:
                        rec = self._jobs.get(job_id)
                        if rec is not None and isinstance(rec.get("output"), dict):
                            rec["output"]["exported"] = True
                            rec["output"]["registered"] = False
                            try:
                                self._save_locked(rec)
                            except OSError:
                                pass
        if published is None:
            self._checkpoint(runtime, "exporting")
            if runtime.cancel_event.is_set():
                raise _JobCancelled()
            title = str(record_snapshot.get("title") or "")
            author = str(record_snapshot.get("author") or "")
            expected_name = _expected_output_filename(title, fmt)
            expected_path = output_dir / expected_name
            preexisting = expected_path.exists() or is_link_path(expected_path)
            intent = {
                "format": fmt,
                "filename": expected_name,
                "duration_seconds": duration_seconds,
                "preexisting": bool(preexisting),
                "exported": False,
                "registered": False,
            }
            with self._lock:
                rec = self._jobs.get(job_id)
                if rec is None:
                    raise _JobFailed("Auftrag nicht gefunden.")
                rec["output"] = intent
                try:
                    self._save_locked(rec)
                except OSError as exc:
                    raise _JobFailed("Exportstatus konnte nicht gespeichert werden.") from exc

            def export_checkpoint(cancelled=None):
                self._checkpoint(runtime, "exporting", cancelled)
                if runtime.cancel_event.is_set():
                    raise _JobCancelled()

            try:
                export_module = _module("core.audiobook_export")
                export_book = getattr(export_module, "export_book", None)
                if not callable(export_book):
                    raise RuntimeError("Exportfunktion fehlt.")
                result = export_book(
                    title, author, pairs, fmt, output_dir, export_checkpoint,
                )
            except _JobCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                if runtime.cancel_event.is_set():
                    raise _JobCancelled() from exc
                raise _JobFailed("Export fehlgeschlagen: " + _safe_error(exc)) from exc
            if result is None:
                raise _JobFailed("Export lieferte keine Datei.")
            try:
                published = Path(result)
            except TypeError as exc:
                raise _JobFailed("Export lieferte einen ungültigen Dateipfad.") from exc
            try:
                if is_link_path(published) or not published.is_file():
                    raise _JobFailed("Exportdatei wurde nicht gefunden.")
                if published.resolve().parent != output_dir.resolve():
                    raise _JobFailed("Exportdatei liegt außerhalb des Ausgabeverzeichnisses.")
            except OSError as exc:
                raise _JobFailed("Exportdatei konnte nicht geprüft werden.") from exc
            with self._lock:
                rec = self._jobs.get(job_id)
                if rec is None:
                    raise _JobFailed("Auftrag nicht gefunden.")
                info = rec.get("output") if isinstance(rec.get("output"), dict) else dict(intent)
                info.update({
                    "filename": published.name,
                    "format": fmt,
                    "duration_seconds": duration_seconds,
                    "exported": True,
                    "registered": False,
                })
                rec["output"] = info
                try:
                    self._save_locked(rec)
                except OSError as exc:
                    raise _JobFailed("Exportstatus konnte nicht gespeichert werden.") from exc
        with self._lock:
            rec = self._jobs.get(job_id)
            output_info = rec.get("output") if rec is not None and isinstance(rec.get("output"), Mapping) else {}
            already_registered = bool(output_info.get("registered"))
            duration_seconds = float(rec.get("duration_seconds", 0.0) or 0.0) if rec is not None else 0.0
        if not already_registered:
            self._checkpoint(runtime, "exporting")
            if runtime.cancel_event.is_set():
                raise _JobCancelled()
            self._register_published(published, record_snapshot, fmt, duration_seconds)
            with self._lock:
                rec = self._jobs.get(job_id)
                if rec is not None and isinstance(rec.get("output"), dict):
                    rec["output"]["registered"] = True
                if rec is not None:
                    rec["state"] = "done"
                    rec["error"] = ""
                    rec["pause_reason"] = ""
                    rec["resume_state"] = ""
                    last = plans[-1]
                    rec["progress"] = {
                        "chapter": int(last["chapter"]),
                        "segment": len(last["segments"]),
                        "segments": len(last["segments"]),
                    }
                    try:
                        self._save_locked(rec)
                    except OSError as exc:
                        raise _JobFailed("Abschlussstatus konnte nicht gespeichert werden.") from exc
        else:
            with self._lock:
                rec = self._jobs.get(job_id)
                if rec is not None:
                    rec["state"] = "done"
                    rec["error"] = ""
                    rec["pause_reason"] = ""
                    rec["resume_state"] = ""
                    last = plans[-1]
                    rec["progress"] = {
                        "chapter": int(last["chapter"]),
                        "segment": len(last["segments"]),
                        "segments": len(last["segments"]),
                    }
                    try:
                        self._save_locked(rec)
                    except OSError as exc:
                        raise _JobFailed("Abschlussstatus konnte nicht gespeichert werden.") from exc


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(_COPY_BLOCK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()
