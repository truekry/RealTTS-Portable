"""Application service for the browser GUI: state snapshot + actions (thread-safe)."""

from __future__ import annotations

import base64
import binascii
import importlib
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path

from core import clones, designs, generation, paths, pronunciation, segmentation
from core.audiobook_files import (
    AudiobookFileIndexError, AudiobookFileStore, ID_PREFIX as AUDIOBOOK_FILE_ID_PREFIX,
)
from core.audiobook_jobs import AudiobookJobError, AudiobookJobManager
from core.clones import CloneError
from core.designs import DesignError
from core.pronunciation import PronunciationError
from core.hardware import NVIDIA_REQUIRED_MESSAGE, detect_gpu
from core.labels import LANGUAGE_LABELS, LANGUAGE_LABELS_EN, language_label, language_label_en
from core.paths import ensure_dirs
from core.playback import PlaybackCallbacks, PlaybackController, encode_chunk_response
from core.prepared_files import MAX_PREPARED_TEXT_CHARS, TEXT_TOO_LONG_MESSAGE, PreparedFileIndexError
from core.settings import Settings
from core.tasks import TaskCallbacks, TaskController
from core.thermal import INVALID_ENABLED_MESSAGE, ThermalMonitor, validate_temperature_limit
from core.util import clamp, exception_type as _exception_type, is_link_path
from engines.base import Voice
from engines.registry import create_engine
from model_manager.manager import ModelManager
from version import VERSION

# Per-interpreter-process id: lets an open browser tab detect a server restart.
BOOT_ID = uuid.uuid4().hex

_OWNER_SESSION_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_REQUEST_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_CHAPTER_PUBLIC_FIELDS = (
    "chapter_id", "state", "segments", "seconds", "bytes", "origin", "starts", "error",
)
_WINDOWS_ABS_PATH_RE = re.compile(r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\)[^\s\"'<>|?*\r\n]+")
_POSIX_ABS_PATH_RE = re.compile(r"(?<![\w:/])/[^\s\"'<>|?*\r\n]+")


def _replace_path_placeholder(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in ".,;:!?)]}":
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    return ("<Pfad>" if raw else raw) + trailing


def _sanitize_shared_error(text: str) -> str:
    """Strip the install root and absolute filesystem paths from shared status/error text."""
    value = str(text or "")
    try:
        root = str(paths.ROOT)
    except Exception:  # noqa: BLE001 - diagnostics must never break error reporting
        root = ""
    if root:
        flags = re.IGNORECASE if os.name == "nt" else 0
        root_pattern = re.compile(re.escape(root) + r"[^\s\"'<>|?*\r\n]*", flags)
        value = root_pattern.sub(_replace_path_placeholder, value)
    value = _WINDOWS_ABS_PATH_RE.sub(_replace_path_placeholder, value)
    value = _POSIX_ABS_PATH_RE.sub(_replace_path_placeholder, value)
    return value


def _voice_identity(voice_id: str) -> str:
    """Stable part of a voice id across languages: clone:<id>:<lang> / design:<id>:<lang> -> clone:<id>."""
    value = str(voice_id or "")
    if not value.startswith("clone:") and not value.startswith("design:"):
        return ""
    last = value.rfind(":")
    return value[:last] if last > value.find(":") else ""


def _require_owner(owner) -> str:
    """X-Chapter-Session must be exactly 32 hexadecimal characters (128 bit)."""
    if not isinstance(owner, str) or not _OWNER_SESSION_RE.fullmatch(owner):
        raise ApiError(
            "Ungültige Kapitel-Sitzung (X-Chapter-Session muss aus genau 32 Hexzeichen bestehen).", 400
        )
    return owner


def _require_request_id(request_id) -> str:
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise ApiError(
            "Ungültige Anfrage-ID (request_id muss aus genau 32 Hexzeichen bestehen).", 400
        )
    return request_id


def _optional_request_id(request_id) -> str | None:
    return None if request_id is None else _require_request_id(request_id)


def _chapter_api_error(exc: BaseException) -> ApiError:
    raw = str(exc).strip()
    message = _sanitize_shared_error(raw) or "Kapitelvorgang fehlgeschlagen."
    lower = raw.lower()
    if any(word in lower for word in ("unbekannt", "nicht gefunden", "gelöscht")):
        return ApiError(message, 404)
    if any(word in lower for word in (
        "nicht fertig", "noch nicht fertig", "unvollständig", "beschädigt", "läuft noch",
        "können abgebrochen werden", "bereits begonnen", "checksumme", "prüfsumme",
        "segmentdatei", "manifest",
    )):
        return ApiError(message, 409)
    return ApiError(message, 400)


class ApiError(Exception):
    """User-facing error returned to the browser as JSON."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = int(status)


def _as_float(value, name: str) -> float:
    if isinstance(value, bool):
        raise ApiError(f"Ungültiger Wert für {name}.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ApiError(f"Ungültiger Wert für {name}.") from None
    if not math.isfinite(number):
        raise ApiError(f"Ungültiger Wert für {name}.")
    return number


def _optional_speed(value) -> float | None:
    if not value:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _model_mode(model: dict) -> str:
    engine = model.get("engine")
    if engine == "qwen":
        return str(model.get("qwen", {}).get("mode", "custom_voice"))
    if engine == "omnivoice":
        return "omnivoice"
    return "piper"


def _is_cloning_model(model: dict) -> bool:
    if model.get("engine") == "qwen" and model.get("qwen", {}).get("mode") == "base":
        return True
    return bool(model.get("capabilities", {}).get("voice_cloning"))


def _is_other_model(model: dict) -> bool:
    return model.get("category") == "other"


class AppService:
    WARN_INTERVAL_SECONDS = 60.0
    PREPARE_ORPHAN_SECONDS = 300.0

    def __init__(self) -> None:
        ensure_dirs()
        self.manager = ModelManager()
        self.settings = Settings()
        self.gpu = detect_gpu()
        self.thermal = ThermalMonitor(
            limit=float(self.settings.get("temperature_limit")),
            enabled=bool(self.settings.get("thermal_monitoring")),
        )

        self._lock = threading.RLock()
        self.state = "idle"  # idle | loading | playing
        self.paused = False
        # Audio is rendered by the browser (Web Audio API) on the client PC; the server needs
        # no output device.
        self.status_message = "Bereit."
        self.error_message = ""
        self.last_metrics: dict | None = None
        self.verify_result: dict | None = None
        self.task: dict | None = None
        self._voices_cache: dict[str, list[Voice]] = {}
        self._voices_errors: dict[str, str] = {}
        # Verified per-model capability map is immutable for the service lifetime; snapshots
        # reuse it while submit-time overrides still validate against the current model dict.
        self._generation_capabilities: dict[str, dict] = {
            model["id"]: generation.capabilities(model) for model in self.manager.models()
        }
        self._clones_cache: list[dict] | None = None
        self._designs_cache: list[dict] | None = None
        self._clones_error: str | None = None
        self._designs_error: str | None = None
        self._pronunciation_cache: list[dict] | None = None
        self._pronunciation_error: str | None = None
        self._warn_times: dict[tuple, float] = {}
        self._status_cache: dict[str, dict] | None = None
        self._activation_previous: str | None = None
        self._loading_for_speak = False
        self._loading_for_prepare = False
        self._model_reservation: str | None = None
        self._engine_reservation: str | None = None
        self._active_job: dict | None = None
        self._job_serial = 0
        self._prepare_timer: threading.Timer | None = None
        self._prepare_lease_seq = 0
        self._shutting_down = False
        self._state_version = 0
        self.stop_event = threading.Event()

        self.active_model_id = self._initial_active_model()
        playback_callbacks = PlaybackCallbacks(
            on_state=self._on_playback_state,
            on_status=self._on_status,
            on_error=self._on_error,
            on_model_loaded=self._on_model_loaded,
            on_model_load_failed=self._on_model_load_failed,
            on_metrics=self._on_metrics,
        )
        task_callbacks = TaskCallbacks(
            on_progress=self._on_task_progress,
            on_download_finished=self._on_download_finished,
            on_download_failed=self._on_download_failed,
            on_download_cancelled=self._on_download_cancelled,
            on_verify_finished=self._on_verify_finished,
            on_state_changed=self._on_task_state_changed,
        )
        self.playback = PlaybackController(
            [m for m in self.manager.models() if not _is_other_model(m)],
            playback_callbacks, thermal=self.thermal,
        )
        self.audiobook_files = AudiobookFileStore()
        self.tasks = TaskController(self.manager, task_callbacks, thermal=self.thermal)
        self._audiobook_jobs = AudiobookJobManager(
            try_acquire_engine=self._try_acquire_audiobook_engine,
            release_engine=self._release_audiobook_engine,
            thermal_checkpoint=self._thermal_checkpoint,
            thermal_enabled=lambda: bool(getattr(self.thermal, "enabled", True)),
            output_dir=self._audiobook_output_dir,
            register_output=self._register_audiobook_output,
            discard_unregistered=self._discard_unregistered_audiobook_output,
        )

    # -- startup -----------------------------------------------------------------
    def _initial_active_model(self) -> str | None:
        active = self.settings.get("active_model")
        installed = {
            m["id"] for m in self.manager.models()
            if not _is_other_model(m) and self.manager.status(m["id"])["installed"]
        }
        if active not in installed:
            active = None
            if self.settings.get("active_model") is not None:
                self.settings.set("active_model", None)
        return active

    def shutdown(self) -> None:
        self.stop_event.set()
        with self._lock:
            self._shutting_down = True
            self._cancel_prepare_timer_locked()
        try:
            self.tasks.cancel_download()
        except Exception as exc:  # noqa: BLE001
            logging.debug("Download-Abbruch beim Beenden fehlgeschlagen (%s)", _exception_type(exc))
        try:
            self._audiobook_jobs.shutdown()
        except Exception as exc:  # noqa: BLE001
            logging.error("Hörbuchaufträge konnten beim Beenden nicht gestoppt werden (%s)", _exception_type(exc))
        try:
            self.playback.shutdown()
        finally:
            self.thermal.shutdown()

    # -- active job / prepare lease (lock held) ----------------------------------------
    def _begin_job_locked(self, kind: str, **fields) -> dict:
        self._job_serial += 1
        job = {"kind": kind, "token": self._job_serial, "stop_requested": False, **fields}
        self._active_job = job
        return job

    def _release_job_locked(self, job: dict | None = None) -> bool:
        if job is not None and self._active_job is not job:
            return False
        if job is None:
            job = self._active_job
        if job is not None and job.get("kind") == "prepare":
            self._cancel_prepare_timer_locked()
        self._active_job = None
        self.state = "idle"
        self.paused = False
        self._loading_for_speak = False
        self._loading_for_prepare = False
        self._kick_audiobooks()
        return True

    # -- audiobook job hooks -----------------------------------------------------------
    def _audiobook_output_dir(self) -> Path:
        try:
            module = importlib.import_module("core.audiobook_files")
            fn = getattr(module, "output_dir", None)
            if callable(fn):
                return Path(fn())
        except Exception as exc:  # noqa: BLE001 - output module may be absent before integration
            logging.debug("Hörbuch-Ausgabeverzeichnis nicht direkt ermittelbar (%s)", _exception_type(exc))
        return Path(paths.CACHE_DIR) / "audiobook_files"

    def _register_audiobook_output(self, path, *, title, author="", format="wav_zip",
                                   duration_seconds=0.0) -> dict:
        store = getattr(self, "audiobook_files", None)
        if store is None:
            try:
                module = importlib.import_module("core.audiobook_files")
                store_class = getattr(module, "AudiobookFileStore")
                store = store_class()
                self.audiobook_files = store
            except Exception as exc:  # noqa: BLE001
                logging.error("Hörbuch-Dateispeicher nicht verfügbar (%s)", _exception_type(exc))
                raise RuntimeError("Hörbuch-Dateispeicher ist nicht verfügbar.") from exc
        filename = Path(path).name
        try:
            entries = store.list()
        except Exception:  # noqa: BLE001 - let register() report index errors consistently
            entries = None
        if entries is not None:
            existing = next((entry for entry in entries if entry.get("filename") == filename), None)
            try:
                size_matches = existing is not None and int(existing.get("size_bytes", -1)) == Path(path).stat().st_size
            except (OSError, TypeError, ValueError):
                size_matches = False
            if existing is not None and size_matches:
                # Crash between successful registration and manifest update: idempotent.
                return dict(existing)
        return store.register(
            path, title=title, author=author, format=format, duration_seconds=duration_seconds,
        )

    def _discard_unregistered_audiobook_output(self, path, identity) -> None:
        try:
            candidate = Path(path)
            base = Path(self._audiobook_output_dir())
            if (
                candidate.parent != base
                or is_link_path(base)
                or is_link_path(candidate)
                or candidate.parent.resolve() != base.resolve()
                or not candidate.name.lower().endswith((".zip", ".m4b"))
                or not isinstance(identity, list)
                or len(identity) != 4
                or any(isinstance(value, bool) or not isinstance(value, int) for value in identity)
            ):
                return
            store = getattr(self, "audiobook_files", None)
            if store is None:
                return
            try:
                entries = store.list()
            except Exception as exc:  # noqa: BLE001 - index read failure must not delete
                logging.warning("Hörbuch-Dateiliste nicht lesbar (%s)", _exception_type(exc))
                return
            filename = candidate.name.casefold()
            if any(str(entry.get("filename") or "").casefold() == filename for entry in entries):
                return
            info = os.lstat(candidate)
        except (OSError, TypeError, ValueError):
            return
        if (
            not stat.S_ISREG(info.st_mode)
            or [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns] != identity
        ):
            return
        try:
            candidate.unlink()
        except OSError as exc:
            logging.warning("Unregistrierte Hörbuchausgabe nicht löschbar (%s)", _exception_type(exc))

    def _thermal_checkpoint(self, cancelled=None, gpu_ids=()) -> None:
        self.thermal.checkpoint(gpu_ids=gpu_ids, cancelled=cancelled)

    def _try_acquire_audiobook_engine(self, job_id: str) -> bool:
        with self._lock:
            if self._shutting_down or self._engine_reservation is not None:
                return False
            if self._model_reservation is not None or self.tasks.running_kind() is not None:
                return False
            if self.state != "idle" or self._active_job is not None:
                return False
            self._engine_reservation = job_id
            return True

    def _release_audiobook_engine(self, job_id: str) -> None:
        with self._lock:
            if self._engine_reservation == job_id:
                self._engine_reservation = None

    def _kick_audiobooks(self) -> None:
        manager = getattr(self, "_audiobook_jobs", None)
        if manager is None:
            return
        try:
            manager.kick()
        except Exception as exc:  # noqa: BLE001 - scheduler must never break playback/task paths
            logging.error("Hörbuch-Steuerung fehlgeschlagen (%s)", _exception_type(exc))

    def _audiobook_public(self, job: dict) -> dict:
        public = {
            "id": str(job.get("id", "")),
            "title": str(job.get("title", "")),
            "author": str(job.get("author", "")),
            "chapters": list(job.get("chapters") or []),
            "empty_chapters": list(job.get("empty_chapters") or []),
            "state": str(job.get("state", "error")),
            "chapter": int(job.get("chapter", -1)),
            "segment": int(job.get("segment", 0)),
            "segments": int(job.get("segments", 0)),
            "error": _sanitize_shared_error(str(job.get("error") or "")),
        }
        selected = job.get("selected_chapters")
        if isinstance(selected, list):
            public["selected_chapters"] = list(selected)
        fmt = job.get("format")
        if fmt in ("wav_zip", "m4b"):
            public["format"] = fmt
        return public

    def _cancel_prepare_timer_locked(self) -> None:
        timer = self._prepare_timer
        self._prepare_timer = None
        if timer is not None:
            timer.cancel()

    def _arm_prepare_lease_locked(self, job: dict) -> None:
        self._cancel_prepare_timer_locked()
        if (self._shutting_down or job.get("kind") != "prepare"
                or not job.get("request_id") or job.get("stop_requested")):
            return
        self._prepare_lease_seq += 1
        lease_seq = self._prepare_lease_seq
        job["lease_seq"] = lease_seq
        timer = threading.Timer(
            max(0.0, float(self.PREPARE_ORPHAN_SECONDS)),
            self._expire_orphaned_prepare,
            args=(job.get("token"), lease_seq),
        )
        timer.daemon = True
        self._prepare_timer = timer
        timer.start()

    def _refresh_prepare_lease_locked(self, owner: str) -> None:
        job = self._active_job
        if (job is not None and job.get("kind") == "prepare"
                and job.get("request_id") and job.get("owner") == owner
                and not job.get("stop_requested")):
            self._arm_prepare_lease_locked(job)

    def _cancel_prepare_job_locked(self, job: dict) -> bool:
        try:
            self.playback.cancel_chapter(job["owner"], job["chapter_id"])
        except Exception as exc:  # noqa: BLE001 - stale/unknown chapter or shutting down
            logging.debug("Prepare-Abbruch nicht möglich (%s)", _exception_type(exc))
            return False
        job["stop_requested"] = True
        self._cancel_prepare_timer_locked()
        return True

    def _expire_orphaned_prepare(self, token, lease_seq) -> None:
        with self._lock:
            job = self._active_job
            if (self._shutting_down or job is None or job.get("kind") != "prepare"
                    or job.get("token") != token or job.get("lease_seq") != lease_seq
                    or job.get("stop_requested") or not job.get("request_id")):
                return
            self._prepare_timer = None
            if not self._cancel_prepare_job_locked(job):
                return
            job["orphaned"] = True
            self.status_message = "Kapitelvorbereitung wird abgebrochen …"

    def _finalize_prepare_locked(self, job: dict) -> None:
        chapter_state = None
        try:
            entries = self.playback.chapters.list(job["owner"])
        except Exception:  # noqa: BLE001 - finalization must never break the worker
            entries = []
        item = next((c for c in entries if c.get("chapter_id") == job.get("chapter_id")), None)
        if item is not None:
            chapter_state = item.get("state")
        if chapter_state == "failed":
            self.status_message = "Kapitelvorbereitung fehlgeschlagen."
            self.error_message = "Kapitelvorbereitung fehlgeschlagen."
        elif chapter_state == "cancelled" or (chapter_state is None and job.get("stop_requested")):
            self.status_message = "Kapitelvorbereitung abgebrochen."
            self.error_message = ""
        else:
            self.status_message = "Kapitelvorbereitung beendet."
            self.error_message = ""

    # -- playback callbacks (worker threads) -----------------------------------------
    def _on_playback_state(self, state: str) -> None:
        with self._lock:
            self.state = state
            if state != "playing":
                self.paused = False
            if state in ("playing", "idle"):
                self._loading_for_speak = False
                self._loading_for_prepare = False
            if state == "idle" and self._active_job is not None:
                job = self._active_job
                if job.get("kind") == "prepare":
                    self._finalize_prepare_locked(job)
                self._release_job_locked(job)
            if state == "idle":
                self._kick_audiobooks()

    def _on_status(self, message: str) -> None:
        with self._lock:
            self.status_message = message

    def _on_error(self, message: str) -> None:
        with self._lock:
            if self._active_job is not None and self._active_job.get("kind") == "activate":
                text = message if message == NVIDIA_REQUIRED_MESSAGE else "Modell konnte nicht geladen werden."
            else:
                text = "Wiedergabe fehlgeschlagen."
            self.error_message = text
            self.status_message = text
        logging.error("Fehler im Wiedergabe-Worker (on_error)")

    def _on_model_loaded(self, model_id: str, seconds: float) -> None:
        with self._lock:
            if self.active_model_id == model_id:
                self._activation_previous = None
        logging.info("Modell bereit: %s (%.2f s)", model_id, seconds)

    def _on_model_load_failed(self, model_id: str, message: str) -> None:
        with self._lock:
            if self.active_model_id != model_id:
                return
            previous = self._activation_previous
            self._activation_previous = None
            if (previous and self.manager.has(previous)
                    and self.manager.status(previous)["installed"]):
                self.active_model_id = previous
            else:
                self.active_model_id = None
            self.settings.set("active_model", self.active_model_id)
        logging.warning("Modellaktivierung fehlgeschlagen (%s)", model_id)

    def _on_metrics(self, metrics: dict) -> None:
        with self._lock:
            self.last_metrics = dict(metrics)

    # -- task callbacks (worker threads) -----------------------------------------------
    def _on_task_state_changed(self, running: bool) -> None:
        # Called under TaskController's notification lock: keep this lock-free so a
        # worker callback cannot deadlock with start_download/snapshot holding _lock.
        if not running:
            self._invalidate_status()
            self._kick_audiobooks()

    def _invalidate_status(self) -> None:
        self._status_cache = None

    def _invalidate_clones(self) -> None:
        self._voices_cache.clear()
        self._clones_cache = None

    def _invalidate_designs(self) -> None:
        self._voices_cache.clear()
        self._designs_cache = None

    def _invalidate_pronunciation(self) -> None:
        self._pronunciation_cache = None

    def _remove_voice_selections(self, prefix: str) -> None:
        voices_map = dict(self.settings.get("voice_by_model"))
        changed = False
        for key in list(voices_map):
            if str(voices_map[key]).startswith(prefix):
                del voices_map[key]
                changed = True
        if changed:
            self.settings.set("voice_by_model", voices_map)

    def _warn_rate_limited_locked(self, key: tuple, message: str, *args) -> None:
        now = time.monotonic()
        last = self._warn_times.get(key)
        if last is None or now - last >= self.WARN_INTERVAL_SECONDS:
            self._warn_times[key] = now
            logging.warning(message, *args)

    def _clones_public_locked(self) -> list[dict]:
        if self._clones_cache is None:
            try:
                self._clones_cache = [clones.public_clone(c) for c in clones.list_clones()]
                self._clones_error = None
            except CloneError as exc:
                self._clones_error = str(exc)
                self._warn_rate_limited_locked(
                    ("clones", self._clones_error), "Stimmenklone konnten nicht gelesen werden: %s", exc,
                )
                return []
        return self._clones_cache

    def _designs_public_locked(self) -> list[dict]:
        if self._designs_cache is None:
            try:
                self._designs_cache = [designs.public_design(d) for d in designs.list_designs()]
                self._designs_error = None
            except DesignError as exc:
                self._designs_error = str(exc)
                self._warn_rate_limited_locked(
                    ("designs", self._designs_error), "Gespeicherte Stimmen konnten nicht gelesen werden: %s", exc,
                )
                return []
        return self._designs_cache

    def _pronunciation_public_locked(self) -> list[dict]:
        if self._pronunciation_cache is None:
            try:
                self._pronunciation_cache = pronunciation.list_entries()
                self._pronunciation_error = None
            except PronunciationError as exc:
                self._pronunciation_error = str(exc)
                self._warn_rate_limited_locked(
                    ("pronunciation", self._pronunciation_error),
                    "Aussprache-Wörterbuch konnte nicht gelesen werden: %s", exc,
                )
                return []
        return self._pronunciation_cache

    def _voice_library_error_locked(self) -> str | None:
        self._clones_public_locked()
        self._designs_public_locked()
        self._pronunciation_public_locked()
        if self._clones_error:
            return self._clones_error
        if self._designs_error:
            return self._designs_error
        if self._pronunciation_error:
            return self._pronunciation_error
        return next((msg for msg in self._voices_errors.values() if msg), None)

    def _on_task_progress(self, model_id: str, done: int, total: int, label: str) -> None:
        with self._lock:
            # Progress updates only move task bytes; installed/have/part stats change on finish/fail/cancel.
            if self.task is not None and self.task.get("model_id") == model_id:
                self.task.update({
                    "done": done, "total": total, "label": label,
                    "percent": round(done * 1000.0 / total, 1) / 10.0 if total > 0 else 0.0,
                })

    def _on_download_finished(self, model_id: str) -> None:
        with self._lock:
            self._invalidate_status()
            self.task = None
            model = self.manager.get(model_id)
            self.status_message = f"Modell „{model['name']}“ installiert und per SHA-256 geprüft."
            self.error_message = ""
            self.verify_result = None
        logging.info("Download abgeschlossen: %s", model_id)

    def _on_download_failed(self, model_id: str, message: str) -> None:
        with self._lock:
            self._invalidate_status()
            self.task = None
            text = "Download fehlgeschlagen: " + _sanitize_shared_error(message)
            self.error_message = text
            self.status_message = text
        logging.error("Download fehlgeschlagen (%s)", model_id)

    def _on_download_cancelled(self, model_id: str) -> None:
        with self._lock:
            self._invalidate_status()
            self.task = None
            self.error_message = ""
            self.status_message = (
                "Download abgebrochen. Bereits geladene Daten bleiben erhalten und werden beim "
                "nächsten Start fortgesetzt."
            )

    def _on_verify_finished(self, model_id: str, ok: bool, messages: list) -> None:
        name = self.manager.get(model_id)["name"]
        safe_messages = [_sanitize_shared_error(str(m)) for m in messages]
        with self._lock:
            self._invalidate_status()
            self.task = None
            self.verify_result = {"model_id": model_id, "ok": bool(ok), "messages": safe_messages}
            if ok:
                self.error_message = ""
                self.status_message = f"Integritätsprüfung „{name}“: alle Dateien in Ordnung (SHA-256 stimmt)."
            else:
                text = f"Integritätsprüfung „{name}“ fehlgeschlagen: " + "; ".join(safe_messages)
                self.error_message = text
                self.status_message = text

    def _generation_capabilities_locked(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for model in self.manager.models():
            model_id = model["id"]
            caps = self._generation_capabilities.get(model_id)
            if caps is None:
                caps = generation.capabilities(model)
                self._generation_capabilities[model_id] = caps
            result[model_id] = {key: dict(spec) for key, spec in caps.items()}
        return result

    # -- voices / selection (lock held) ---------------------------------------------
    def _voices_for(self, model_id: str) -> list[Voice]:
        model = self.manager.get(model_id)
        if model_id not in self._voices_cache:
            try:
                voices = create_engine(model).list_voices()
            except Exception as exc:  # noqa: BLE001
                self._voices_errors[model_id] = str(exc)
                self._warn_rate_limited_locked(
                    ("voices", model_id, str(exc)), "Stimmenliste für %s nicht lesbar: %s", model_id, exc,
                )
                return []
            self._voices_cache[model_id] = voices
            self._voices_errors.pop(model_id, None)
        return self._voices_cache[model_id]

    def _statuses_locked(self) -> dict[str, dict]:
        if self._status_cache is None:
            self._status_cache = {m["id"]: self.manager.status(m["id"]) for m in self.manager.models()}
        return self._status_cache

    def _selection_locked(self, model_id: str | None) -> dict:
        if not model_id or not self.manager.has(model_id):
            return {"language": "", "voice_id": "", "instruct": ""}
        model = self.manager.get(model_id)
        voices = self._voices_for(model_id)
        lang_codes = [str(code) for code in model.get("languages", [])]
        saved_lang = self.settings.get("language_by_model").get(model_id)
        saved_voice = self.settings.selected_voice(model_id)
        saved_instruct = str(self.settings.get("instruct_by_model").get(model_id, "") or "")
        chosen = next((v for v in voices if v.id == saved_voice), None)
        if chosen is None and voices:
            if saved_lang:
                chosen = next((v for v in voices if v.language == saved_lang), None)
            if chosen is None:
                chosen = voices[0]
        language = chosen.language if chosen is not None else (
            saved_lang if saved_lang in lang_codes else (lang_codes[0] if lang_codes else "")
        )
        return {
            "language": language,
            "voice_id": chosen.id if chosen is not None else "",
            "instruct": saved_instruct,
        }

    def _active_info_locked(self, selection: dict | None = None) -> dict | None:
        model_id = self.active_model_id
        if not model_id or not self.manager.has(model_id):
            return None
        model = self.manager.get(model_id)
        qwen = model.get("qwen", {}) if model.get("engine") == "qwen" else {}
        mode = _model_mode(model)
        voices = self._voices_for(model_id)
        if selection is None:
            selection = self._selection_locked(model_id)
        selected_language = str(selection.get("language") or "")
        visible_voices = [v for v in voices if str(v.language) == selected_language]
        instruction = qwen.get("instruction") if isinstance(qwen.get("instruction"), dict) else None
        if not instruction or not instruction.get("supported"):
            instruction = {"supported": False, "required": False}
        cloning = _is_cloning_model(model)
        saved_designs: list[dict] = []
        if model.get("engine") == "omnivoice":
            saved_designs = [dict(d) for d in self._designs_public_locked()
                             if str(d.get("engine") or "qwen") == "omnivoice"]
        elif mode == "voice_design":
            saved_designs = [dict(d) for d in self._designs_public_locked()
                             if str(d.get("engine") or "qwen") == "qwen"]
        return {
            "id": model_id,
            "name": model["name"],
            "name_en": model.get("name_en") or model["name"],
            "description": model.get("description", ""),
            "description_en": model.get("description_en") or model.get("description", ""),
            "engine": model["engine"],
            "mode": mode,
            "voices": [
                {"id": v.id, "label": v.label, "language": v.language, "speaker": v.speaker,
                 "speed": _optional_speed(getattr(v, "speed", 0))}
                for v in visible_voices
            ],
            "languages": [
                {"code": str(code), "label": language_label(str(code)), "label_en": language_label_en(str(code))}
                for code in model.get("languages", [])
            ],
            "instruction": instruction,
            "cloning": cloning,
            "clones": [dict(c) for c in self._clones_public_locked()] if cloning else [],
            "designs": saved_designs,
        }

    # -- snapshot --------------------------------------------------------------------
    def snapshot(self, *, advance_version: bool = True) -> dict:
        with self._lock:
            if advance_version:
                self._state_version += 1
            selection = self._selection_locked(self.active_model_id)
            active_info = self._active_info_locked(selection)
            models = []
            statuses = self._statuses_locked()
            active_setting = self.active_model_id
            for model in self.manager.models():
                status = statuses[model["id"]]
                requires = dict(model.get("requires", {}))
                requires.setdefault("notes_en", "")
                models.append({
                    "id": model["id"],
                    "name": model["name"],
                    "name_en": model.get("name_en") or model["name"],
                    "description": model.get("description", ""),
                    "description_en": model.get("description_en") or model.get("description", ""),
                    "engine": model["engine"],
                    "category": model.get("category", "tts"),
                    "mode": _model_mode(model),
                    "languages": list(model.get("languages", [])),
                    "language_labels": [language_label(str(c)) for c in model.get("languages", [])],
                    "language_labels_en": [language_label_en(str(c)) for c in model.get("languages", [])],
                    "license": model.get("license", ""),
                    "license_note": model.get("license_note", ""),
                    "license_note_en": model.get("license_note_en", ""),
                    "source": model.get("source", ""),
                    "revision": str(model.get("revision", "")),
                    "requires": requires,
                    "capabilities": model.get("capabilities", {}),
                    "size": self.manager.total_bytes(model),
                    "installed": bool(status["installed"]),
                    "have": int(status["have"]),
                    "part_files": int(status["part_files"]),
                    "active": model["id"] == active_setting,
                    "loaded": model["id"] == self.playback.loaded_model_id(),
                })
            task = dict(self.task) if self.task else None
            last_metrics = dict(self.last_metrics) if self.last_metrics else None
            if last_metrics is not None:
                # Utterance ids are per-session secrets; never expose them through the shared state snapshot.
                last_metrics.pop("utterance_id", None)
                last_metrics.pop("chapter_id", None)
            can_stop = self.state == "playing" or (self.state == "loading" and self._loading_for_speak)
            audiobooks = [
                self._audiobook_public(job) for job in self._audiobook_jobs.list_public()
            ]
            return {
                "version": VERSION,
                "boot_id": BOOT_ID,
                "state_version": self._state_version,
                "hardware": {
                    "gpu": {
                        "available": self.gpu.available,
                        "name": self.gpu.name,
                        "driver": self.gpu.driver,
                        "memory_mb": self.gpu.memory_mb,
                        "summary": self.gpu.summary(),
                        "error": self.gpu.error,
                    }
                },
                "state": self.state,
                "can_stop": can_stop,
                "paused": self.paused,
                "active_model": self.active_model_id,
                "loaded_model": self.playback.loaded_model_id(),
                "thermal": self.thermal.snapshot(),
                "settings": {
                    "volume": float(self.settings.get("volume")),
                    "speed": float(self.settings.get("speed")),
                    "temperature_limit": float(self.thermal.limit),
                    "thermal_monitoring": bool(self.settings.get("thermal_monitoring")),
                },
                "selection": selection,
                "active_model_info": active_info,
                "generation_capabilities": self._generation_capabilities_locked(),
                "status_message": self.status_message,
                "error": self.error_message,
                "last_metrics": last_metrics,
                "task": task,
                "task_active": self.tasks.running_kind() is not None,
                "verify_result": dict(self.verify_result) if self.verify_result else None,
                "models": models,
                "audiobooks": audiobooks,
                "voice_library_error": self._voice_library_error_locked(),
                "language_labels": LANGUAGE_LABELS,
                "language_labels_en": LANGUAGE_LABELS_EN,
            }

    # -- reading actions ---------------------------------------------------------------
    @staticmethod
    def _pauses_option(pauses_ms):
        try:
            return segmentation.validate_pauses({} if pauses_ms is None else pauses_ms)
        except ValueError as exc:
            raise ApiError(str(exc) or "Ungültige Pauseneinstellungen.") from exc

    @staticmethod
    def _generation_options(model: dict, value):
        try:
            return generation.validate_generation(model, value)
        except ValueError as exc:
            raise ApiError(str(exc) or "Ungültige Generierungseinstellungen.") from exc

    def _ensure_idle_locked(self, allow_audiobook: bool = False) -> None:
        if self._model_reservation is not None:
            raise ApiError("Ein Modell wird gerade entladen. Bitte warten, bis der Vorgang beendet ist.", 409)
        if not allow_audiobook and self._engine_reservation is not None:
            raise ApiError(
                "Ein Hörbuchauftrag nutzt gerade die Engine. Bitte warten, bis er beendet, "
                "pausiert oder abgebrochen ist.", 409,
            )
        if self.state != "idle":
            if self._loading_for_prepare:
                raise ApiError(
                    "Ein Kapitel wird gerade vorbereitet. Bitte warten, bis die Vorbereitung beendet ist.", 409,
                )
            raise ApiError("Es läuft bereits eine Wiedergabe oder ein Modell wird geladen.", 409)

    def _ensure_no_model_task_locked(self, own_reservation: str | None = None,
                                     allow_audiobook: bool = False) -> None:
        if not allow_audiobook and self._engine_reservation is not None:
            raise ApiError(
                "Ein Hörbuchauftrag nutzt gerade die Engine. Bitte warten, bis er beendet, "
                "pausiert oder abgebrochen ist.", 409,
            )
        if self._model_reservation is not None and self._model_reservation != own_reservation:
            raise ApiError(
                "Es läuft bereits ein Download oder eine Integritätsprüfung. Bitte abwarten oder abbrechen.", 409,
            )
        if self.tasks.running_kind() is not None:
            raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung. Bitte abwarten oder abbrechen.", 409)

    def _resolve_job_locked(self, voice_id, instruct, speed, volume, generation,
                            allow_audiobook: bool = False):
        """Shared speak/prepare checks, voice selection and settings persistence (lock held)."""
        self._ensure_idle_locked(allow_audiobook=allow_audiobook)
        model_id = self.active_model_id
        if (self.tasks.running_kind() == "download" and self.task
                and self.task.get("model_id") == model_id):
            raise ApiError(
                "Das aktive Modell wird gerade heruntergeladen oder repariert. "
                "Bitte warten, bis der Vorgang beendet ist.", 409,
            )
        if not model_id or not self.manager.has(model_id) or not self.manager.status(model_id)["installed"]:
            raise ApiError("Das aktive Modell ist nicht installiert. Bitte zuerst ein Modell herunterladen und aktivieren.")
        model = self.manager.get(model_id)
        voices = self._voices_for(model_id)
        if not voices:
            if _is_cloning_model(model):
                raise ApiError("Keine Referenzstimme vorhanden. Bitte zuerst im Bereich Stimmklonung eine Audiodatei hochladen.")
            raise ApiError("Für das aktive Modell sind keine Stimmen verfügbar.")
        selection = self._selection_locked(model_id)
        chosen_id = str(voice_id or selection["voice_id"] or voices[0].id)
        chosen = next((v for v in voices if v.id == chosen_id), None)
        if chosen is None:
            raise ApiError("Die gewählte Stimme ist für das aktive Modell nicht verfügbar. Bitte erneut auswählen.")
        effective_instruct = str(instruct if instruct is not None else selection["instruct"] or "").strip()
        if len(effective_instruct) > 600:
            raise ApiError("Die Stimm-Anweisung ist zu lang (höchstens 600 Zeichen).")
        caps = model.get("capabilities", {})
        if effective_instruct and not caps.get("instruction_control"):
            raise ApiError(
                "Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice. Bitte das Feld leeren."
            )
        if model.get("engine") == "qwen" and model.get("qwen", {}).get("mode") == "voice_design" and not effective_instruct:
            raise ApiError(
                "Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche weibliche Stimme, ruhig und klar.“"
            )
        resolved_generation = self._generation_options(model, generation)
        speed_value = None if speed is None else clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
        volume_value = None if volume is None else clamp(_as_float(volume, "Lautstärke"), 0.0, 1.0)
        changed = False
        if speed_value is not None:
            if float(self.settings.get("speed")) != speed_value:
                changed = True
            self.settings.set("speed", speed_value, save=False)
            self.playback.set_speed(speed_value)
        if volume_value is not None:
            if float(self.settings.get("volume")) != volume_value:
                changed = True
            self.settings.set("volume", volume_value, save=False)
        languages = dict(self.settings.get("language_by_model"))
        if languages.get(model_id) != chosen.language:
            changed = True
        languages[model_id] = chosen.language
        self.settings.set("language_by_model", languages, save=False)
        if self.settings.remember_selection(model_id, chosen.id, effective_instruct, save=False):
            changed = True
        if changed:
            self.settings.save()
        self.error_message = ""
        return model_id, chosen, effective_instruct, resolved_generation

    def speak(self, text, voice_id=None, instruct=None, speed=None, volume=None,
              pauses_ms=None, generation=None, request_id=None, owner=None) -> dict:
        text = str(text or "").strip()
        if not text:
            raise ApiError("Bitte zuerst einen Text zum Vorlesen eingeben.")
        if len(text) > MAX_PREPARED_TEXT_CHARS:
            raise ApiError(TEXT_TOO_LONG_MESSAGE, 400)
        pauses = self._pauses_option(pauses_ms)
        request_id = _optional_request_id(request_id)
        if request_id is not None:
            owner = _require_owner(owner)
        else:
            owner = None
        with self._lock:
            model_id, chosen, effective_instruct, resolved_generation = self._resolve_job_locked(
                voice_id, instruct, speed, volume, generation,
            )
            self.paused = False
            self.state = "loading"
            self._loading_for_speak = True
            self._loading_for_prepare = False
            self.status_message = "Synthese wird vorbereitet …"
            utterance_id = uuid.uuid4().hex[:12]
            job = self._begin_job_locked("speak", owner=owner, request_id=request_id, utterance_id=utterance_id)
            try:
                self.playback.speak(
                    model_id, text, chosen.id, float(self.settings.get("speed")),
                    effective_instruct, utterance_id,
                    pauses_ms=pauses, generation=resolved_generation, owner=owner,
                )
            except ValueError as exc:
                self._release_job_locked(job)
                raise ApiError(str(exc) or "Ungültige Wiedergabeoptionen.") from exc
            return {"ok": True, "utterance_id": utterance_id}

    # -- lossless chapters ----------------------------------------------------------------
    def prepare(self, owner, text, voice_id=None, instruct=None, speed=None, volume=None,
                origin=None, generation=None, pauses_ms=None, request_id=None) -> dict:
        owner = _require_owner(owner)
        request_id = _optional_request_id(request_id)
        text = str(text or "").strip()
        if not text:
            raise ApiError("Bitte zuerst einen Text zum Vorlesen eingeben.")
        origin_value = 0 if origin is None else origin
        if isinstance(origin_value, bool) or not isinstance(origin_value, int) or origin_value < 0:
            raise ApiError("Ungültiger Ursprung (origin muss eine nichtnegative ganze Zahl sein).")
        pauses = self._pauses_option(pauses_ms)
        with self._lock:
            model_id, chosen, effective_instruct, resolved_generation = self._resolve_job_locked(
                voice_id, instruct, speed, volume, generation,
            )
            effective_speed = clamp(float(self.settings.get("speed")), 0.5, 2.0)
            try:
                chapter_id = self.playback.prepare(
                    owner, origin_value, model_id, text, chosen.id, effective_instruct,
                    resolved_generation, speed=effective_speed, pauses_ms=pauses,
                )
            except ValueError as exc:
                raise _chapter_api_error(exc) from exc
            chapter_id = str(chapter_id)
            job = self._begin_job_locked(
                "prepare", owner=owner, chapter_id=chapter_id, request_id=request_id,
            )
            self.state = "loading"
            self._loading_for_prepare = True
            self._loading_for_speak = False
            self.status_message = "Kapitel wird vorbereitet …"
            if request_id is not None:
                self._arm_prepare_lease_locked(job)
            return {"ok": True, "chapter_id": chapter_id}

    def list_chapters(self, owner) -> dict:
        owner = _require_owner(owner)
        with self._lock:
            try:
                listed = self.playback.chapters.list(owner)
            except ValueError as exc:
                raise _chapter_api_error(exc) from exc
            self._refresh_prepare_lease_locked(owner)
        chapters = []
        for item in listed:
            entry = {key: item.get(key) for key in _CHAPTER_PUBLIC_FIELDS if key in item}
            if entry.get("error") is not None:
                entry["error"] = _sanitize_shared_error(str(entry["error"]))
            chapters.append(entry)
        return {"chapters": chapters}

    # -- persistent prepared files ------------------------------------------------------
    _FILE_PUBLIC_FIELDS = (
        "id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes",
    )

    @staticmethod
    def _prepared_file_error(exc: PreparedFileIndexError, fallback: str) -> ApiError:
        logging.error("Dateiindex nicht verfügbar (%s)", _exception_type(exc))
        return ApiError(str(exc).strip() or fallback, 500)

    @staticmethod
    def _audiobook_file_error(exc: AudiobookFileIndexError, fallback: str) -> ApiError:
        logging.error("Hörbuch-Dateiindex nicht verfügbar (%s)", _exception_type(exc))
        return ApiError(str(exc).strip() or fallback, 500)

    def list_files(self) -> dict:
        try:
            wav_entries = self.playback.prepared_files.list()
        except PreparedFileIndexError as exc:
            raise self._prepared_file_error(exc, "Die Dateiliste konnte nicht gelesen werden.") from exc
        try:
            book_entries = self.audiobook_files.list()
        except AudiobookFileIndexError as exc:
            raise self._audiobook_file_error(exc, "Die Dateiliste konnte nicht gelesen werden.") from exc
        files = [
            {key: entry.get(key) for key in self._FILE_PUBLIC_FIELDS}
            for entry in wav_entries
        ]
        files.extend(book_entries)
        return {"files": files}

    def get_file_info(self, file_id) -> dict:
        """Resolve id, filename, path and size with one index parse."""
        file_id = str(file_id or "").strip()
        if not file_id:
            raise ApiError("file_id fehlt.")
        if file_id.startswith(AUDIOBOOK_FILE_ID_PREFIX):
            try:
                info = self.audiobook_files.resolve(file_id)
            except ValueError:
                raise ApiError("Ungültige Datei-ID.") from None
            except AudiobookFileIndexError as exc:
                raise self._audiobook_file_error(exc, "Die Datei konnte nicht gelesen werden.") from exc
        else:
            try:
                info = self.playback.prepared_files.resolve_audio(file_id)
            except ValueError:
                raise ApiError("Ungültige Datei-ID.") from None
            except PreparedFileIndexError as exc:
                raise self._prepared_file_error(exc, "Die Datei konnte nicht gelesen werden.") from exc
        if info is None:
            raise ApiError("Datei nicht gefunden.", 404)
        return info

    def delete_file(self, file_id) -> dict:
        if not isinstance(file_id, str) or not file_id.strip():
            raise ApiError("file_id fehlt.")
        file_id = file_id.strip()
        try:
            if file_id.startswith(AUDIOBOOK_FILE_ID_PREFIX):
                deleted = self.audiobook_files.delete(file_id)
            else:
                deleted = self.playback.prepared_files.delete(file_id)
        except ValueError:
            raise ApiError("Ungültige Datei-ID.") from None
        except PreparedFileIndexError as exc:
            raise self._prepared_file_error(exc, "Die Datei konnte nicht gelöscht werden.") from exc
        except AudiobookFileIndexError as exc:
            raise self._audiobook_file_error(exc, "Die Datei konnte nicht gelöscht werden.") from exc
        except OSError as exc:
            logging.error("Datei löschen fehlgeschlagen (%s)", _exception_type(exc))
            raise ApiError("Die Datei konnte nicht gelöscht werden.", 500) from None
        if not deleted:
            raise ApiError("Datei nicht gefunden.", 404)
        return {"ok": True}

    # -- audiobook jobs ------------------------------------------------------------------
    def _validate_export_format(self, fmt) -> str:
        if not isinstance(fmt, str) or not fmt.strip():
            raise ApiError("Ausgabeformat fehlt (zip oder m4b).")
        raw = fmt.strip().lower()
        try:
            module = importlib.import_module("core.audiobook_export")
        except Exception as exc:  # noqa: BLE001
            logging.error("Exportmodul nicht verfügbar (%s)", _exception_type(exc))
            raise ApiError("Exportmodul ist nicht verfügbar.", 500) from None
        checker = getattr(module, "check_format", None)
        if not callable(checker):
            raise ApiError("Exportmodul ist nicht verfügbar.", 500)
        try:
            result = checker(raw)
        except Exception as exc:  # noqa: BLE001 - user-facing export validation
            message = _sanitize_shared_error(str(exc).strip()) or "Ungültiges Ausgabeformat (zip oder m4b)."
            raise ApiError(message, 400) from None
        if result is False:
            raise ApiError("Ungültiges Ausgabeformat (zip oder m4b).")
        canonical = result.strip().lower() if isinstance(result, str) and result.strip() else raw
        canonical = {"zip": "wav_zip", "wav": "wav_zip", "wav-zip": "wav_zip"}.get(canonical, canonical)
        if canonical not in ("wav_zip", "m4b"):
            raise ApiError("Ungültiges Ausgabeformat (zip oder m4b).")
        return canonical

    def audiobook_import(self, path, filename=None) -> dict:
        try:
            job = self._audiobook_jobs.import_job(path, filename)
        except AudiobookJobError as exc:
            message = _sanitize_shared_error(str(exc).strip()) or "EPUB konnte nicht importiert werden."
            raise ApiError(message, exc.status) from None
        return self._audiobook_public(job)

    def audiobook_start(self, data) -> dict:
        if not isinstance(data, dict):
            raise ApiError("Ungültige Auftragsdaten.")
        job_id = str(data.get("id") or "").strip()
        if not job_id:
            raise ApiError("Auftrags-ID fehlt.")
        try:
            current = self._audiobook_jobs.job_public(job_id)
        except AudiobookJobError as exc:
            raise ApiError(str(exc), exc.status) from None
        if current.get("state") != "imported":
            raise ApiError("Dieser Auftrag wurde bereits gestartet.", 409)
        chapter_titles = list(current.get("chapters") or [])
        total_chapters = len(chapter_titles)
        raw_chapters = data.get("chapters")
        if raw_chapters is None:
            selected_all = list(range(total_chapters))
        elif isinstance(raw_chapters, (list, tuple)):
            selected_all = []
            seen: set[int] = set()
            for item in raw_chapters:
                if isinstance(item, bool) or not isinstance(item, int):
                    raise ApiError("Ungültige Kapitelauswahl (0-basierte Indizes erwartet).")
                if item < 0 or item >= total_chapters:
                    raise ApiError("Kapitelindex liegt außerhalb des Buches.")
                if item not in seen:
                    seen.add(item)
                    selected_all.append(item)
            selected_all.sort()
        else:
            raise ApiError("Ungültige Kapitelauswahl (Liste 0-basierter Indizes erwartet).")
        if not selected_all:
            raise ApiError("Bitte mindestens ein Kapitel auswählen.")
        empty = {int(index) for index in (current.get("empty_chapters") or [])}
        for index in selected_all:
            if index in empty:
                raise ApiError(
                    f"Kapitel „{chapter_titles[index]}“ enthält keinen Text und kann nicht "
                    "synthetisiert werden."
                )
        fmt = self._validate_export_format(data.get("format"))
        try:
            pauses = dict(self._pauses_option(data.get("pauses_ms")))
        except ApiError:
            raise
        with self._lock:
            self._ensure_no_model_task_locked(allow_audiobook=True)
            model_id, chosen, effective_instruct, resolved_generation = self._resolve_job_locked(
                data.get("voice_id"), data.get("instruct"), data.get("speed"), data.get("volume"),
                data.get("generation"), allow_audiobook=True,
            )
            model = self.manager.get(model_id)
            settings = {
                "chapters": selected_all,
                "format": fmt,
                "model_id": model_id,
                "model": dict(model),
                "voice_id": chosen.id,
                "instruct": effective_instruct,
                "language": chosen.language,
                "speed": clamp(float(self.settings.get("speed")), 0.5, 2.0),
                "volume": clamp(float(self.settings.get("volume")), 0.0, 1.0),
                "pauses_ms": pauses,
                "generation": dict(resolved_generation) if resolved_generation else {},
            }
            try:
                public = self._audiobook_jobs.configure_start(job_id, settings, selected_all, fmt)
            except AudiobookJobError as exc:
                raise ApiError(str(exc), exc.status) from None
        self._kick_audiobooks()
        return self._audiobook_public(public)

    def audiobook_action(self, data) -> dict:
        if not isinstance(data, dict):
            raise ApiError("Ungültige Auftragsdaten.")
        job_id = str(data.get("id") or "").strip()
        if not job_id:
            raise ApiError("Auftrags-ID fehlt.")
        action = data.get("action")
        if not isinstance(action, str) or not action.strip():
            raise ApiError("Aktion fehlt.")
        action = action.strip().lower()
        if action not in ("pause", "resume", "stop", "cancel", "retry"):
            raise ApiError("Unbekannte Aktion.")
        if "keep" in data and not isinstance(data.get("keep"), bool):
            raise ApiError("Ungültiger keep-Wert (true oder false erwartet).")
        if action == "cancel" and data.get("keep") is True:
            raise ApiError(
                "Abbrechen löscht den Auftrag endgültig. Zum Anhalten mit späterem Fortsetzen "
                "bitte die Aktion 'stop' verwenden.",
                400,
            )
        try:
            public = self._audiobook_jobs.action(job_id, action)
        except AudiobookJobError as exc:
            raise ApiError(str(exc), exc.status) from None
        self._kick_audiobooks()
        return self._audiobook_public(public)

    def pause_playback(self) -> dict:
        with self._lock:
            if self.state != "playing":
                raise ApiError("Es läuft keine Wiedergabe, die pausiert werden kann.", 409)
            if not self.paused:
                self.paused = True
                self.playback.pause()
                self.status_message = "Wiedergabe pausiert."
            return {"ok": True, "paused": True}

    def resume_playback(self) -> dict:
        with self._lock:
            if self.state != "playing":
                raise ApiError("Es läuft keine pausierte Wiedergabe.", 409)
            if self.paused:
                self.paused = False
                self.playback.resume()
                self.status_message = "Wiedergabe fortgesetzt."
            return {"ok": True, "paused": False}

    def stop_playback(self, request_id=None, owner=None) -> dict:
        if request_id is not None:
            request_id = _require_request_id(request_id)
            owner = _require_owner(owner)
        with self._lock:
            job = self._active_job
            if request_id is not None:
                if job is None or job.get("request_id") != request_id or job.get("owner") != owner:
                    return {"ok": True, "accepted": False}
                kind = job.get("kind")
                if kind == "prepare":
                    if not self._cancel_prepare_job_locked(job):
                        return {"ok": True, "accepted": False}
                    self.status_message = "Kapitelvorbereitung wird abgebrochen …"
                    return {"ok": True, "accepted": True}
                if kind == "speak":
                    self.paused = False
                    job["stop_requested"] = True
                    cancel_event = job.get("cancel_event")
                    if cancel_event is not None:
                        cancel_event.set()
                    self.status_message = "Wiedergabe wird gestoppt …"
                    self.playback.stop()
                    return {"ok": True, "accepted": True}
                return {"ok": True, "accepted": False}
            if self.state != "playing" and not (self.state == "loading" and self._loading_for_speak):
                raise ApiError("Es läuft keine Wiedergabe, die gestoppt werden kann.", 409)
            self.paused = False
            self.status_message = "Wiedergabe wird gestoppt …"
            if job is not None:
                job["stop_requested"] = True
                cancel_event = job.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
            self.playback.stop()
            return {"ok": True, "accepted": True}

    def audio_next(self, utterance_id, after_seq=0, timeout=20.0, owner=None) -> dict:
        """Long-poll for the next PCM chunk of an utterance (played in the browser)."""
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance fehlt.")
        if owner is not None:
            _require_owner(owner)
        try:
            after = max(0, int(after_seq))
        except (TypeError, ValueError):
            raise ApiError("Ungültiger after-Wert.") from None
        try:
            wait_seconds = max(0.0, min(30.0, float(timeout)))
        except (TypeError, ValueError):
            wait_seconds = 20.0
        result = self.playback.audio_next(utterance_id, after, wait_seconds, owner=owner)
        if result.get("denied"):
            raise ApiError("Diese Wiedergabe gehört zu einer anderen Sitzung.", 403)
        return encode_chunk_response(result)

    def audio_finished(self, utterance_id, owner=None) -> dict:
        """Called by the browser when the last scheduled audio chunk has actually played."""
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance_id fehlt.")
        if owner is not None:
            _require_owner(owner)
        accepted = self.playback.audio_finished(utterance_id, owner=owner)
        return {"ok": True, "accepted": bool(accepted)}

    def set_settings(self, volume=None, speed=None, temperature_limit=None,
                     thermal_monitoring=None) -> dict:
        volume_value = None if volume is None else clamp(_as_float(volume, "Lautstärke"), 0.0, 1.0)
        speed_value = None if speed is None else clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
        limit_value = None
        if temperature_limit is not None:
            try:
                limit_value = validate_temperature_limit(temperature_limit)
            except ValueError as exc:
                raise ApiError(str(exc) or "Ungültige Temperaturgrenze.") from exc
        if thermal_monitoring is not None and not isinstance(thermal_monitoring, bool):
            raise ApiError(INVALID_ENABLED_MESSAGE)
        with self._lock:
            changed = False
            if volume_value is not None:
                if float(self.settings.get("volume")) != volume_value:
                    changed = True
                self.settings.set("volume", volume_value, save=False)
            if speed_value is not None:
                if float(self.settings.get("speed")) != speed_value:
                    changed = True
                self.settings.set("speed", speed_value, save=False)
                self.playback.set_speed(speed_value)
            if limit_value is not None:
                if abs(float(self.settings.get("temperature_limit")) - limit_value) > 1e-9:
                    changed = True
                self.settings.set("temperature_limit", limit_value, save=False)
                self.thermal.set_limit(limit_value)
            if thermal_monitoring is not None:
                if bool(self.settings.get("thermal_monitoring")) != thermal_monitoring:
                    changed = True
                self.settings.set("thermal_monitoring", thermal_monitoring, save=False)
                self.thermal.set_enabled(thermal_monitoring)
            if changed:
                self.settings.save()
            return {"settings": {
                "volume": float(self.settings.get("volume")),
                "speed": float(self.settings.get("speed")),
                "temperature_limit": float(self.thermal.limit),
                "thermal_monitoring": bool(self.settings.get("thermal_monitoring")),
            }}

    def set_selection(self, voice_id=None, language=None, instruct=None) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Stimme und Sprache können nicht während der Wiedergabe oder des Ladens gewechselt werden.", 409)
            model_id = self.active_model_id
            if not model_id:
                raise ApiError("Kein aktives Modell.")
            model = self.manager.get(model_id)
            voices = self._voices_for(model_id)
            lang_codes = [str(code) for code in model.get("languages", [])]
            current = self._selection_locked(model_id)
            language = str(language or current["language"] or (lang_codes[0] if lang_codes else ""))
            if language not in lang_codes and lang_codes:
                raise ApiError("Diese Sprache wird vom aktiven Modell nicht unterstützt.")
            new_instruct = current["instruct"] if instruct is None else str(instruct).strip()
            if len(new_instruct) > 600:
                raise ApiError("Die Stimm-Anweisung ist zu lang (höchstens 600 Zeichen).")
            caps = model.get("capabilities", {})
            if new_instruct and not caps.get("instruction_control"):
                raise ApiError("Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice.")
            if voice_id is None:
                if language != current["language"]:
                    in_lang = [v for v in voices if v.language == language]
                    current_voice = (
                        next((v for v in voices if v.id == current["voice_id"]), None)
                        if current["voice_id"] else None
                    )
                    current_id = current_voice.id if current_voice is not None else current["voice_id"]
                    identity = _voice_identity(current_id)
                    chosen = None
                    if identity:
                        chosen = next((v for v in in_lang if _voice_identity(v.id) == identity), None)
                    if chosen is None and current_voice is not None and current_voice.speaker:
                        chosen = next((v for v in in_lang if v.speaker == current_voice.speaker), None)
                    if chosen is None:
                        chosen = in_lang[0] if in_lang else None
                    if chosen is None:
                        raise ApiError("Für die gewählte Sprache ist keine Stimme verfügbar.")
                else:
                    chosen = next((v for v in voices if v.id == current["voice_id"]), None) if current["voice_id"] else None
            else:
                wanted_voice = str(voice_id or "")
                chosen = next((v for v in voices if v.id == wanted_voice), None) if wanted_voice else None
                if wanted_voice and chosen is None:
                    raise ApiError("Die gewählte Stimme ist für das aktive Modell nicht verfügbar.")
            if chosen is None:
                chosen = next((v for v in voices if v.language == language), None)
            if chosen is not None:
                language = chosen.language
            changed = False
            languages = dict(self.settings.get("language_by_model"))
            if languages.get(model_id) != language:
                changed = True
            languages[model_id] = language
            self.settings.set("language_by_model", languages, save=False)
            if self.settings.remember_selection(
                model_id, chosen.id if chosen is not None else None, new_instruct, save=False,
            ):
                changed = True
            if changed:
                self.settings.save()
            return {"selection": self._selection_locked(model_id)}

    # -- model management ---------------------------------------------------------------
    def start_download(self, model_id: str, repair: bool = False) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        model = self.manager.get(model_id)
        with self._lock:
            installed = self.manager.status(model_id)["installed"]
            if installed and not repair:
                raise ApiError("Dieses Modell ist bereits installiert.", 409)
            if repair and self.state != "idle":
                raise ApiError("Modellreparatur ist während Wiedergabe oder Laden nicht möglich.", 409)
            self._ensure_no_model_task_locked()
            needs_unload = bool(repair and installed and self.playback.loaded_model_id() == model_id)
            if needs_unload:
                # Reserve before releasing the lock so speak/prepare/activate/delete/verify and
                # other downloads cannot reload the model while the unload wait is in progress.
                self._model_reservation = model_id
        try:
            if needs_unload:
                for _attempt in range(2):
                    # Wait without holding the service lock: the worker's unload callback needs it.
                    try:
                        unloaded = self.playback.unload(wait=True)
                    except Exception as exc:  # noqa: BLE001 - never start repair while the engine may hold files
                        logging.error(
                            "Modell konnte vor der Reparatur nicht entladen werden (%s)", _exception_type(exc),
                        )
                        unloaded = False
                    if unloaded is False:
                        raise ApiError(
                            "Das geladene Modell konnte nicht vor der Reparatur entladen werden. "
                            "Bitte erneut versuchen.", 409,
                        )
                    with self._lock:
                        if repair and self.state != "idle":
                            raise ApiError("Modellreparatur ist während Wiedergabe oder Laden nicht möglich.", 409)
                        self._ensure_no_model_task_locked(model_id)
                        if self.playback.loaded_model_id() != model_id:
                            needs_unload = False
                            break
                if needs_unload:
                    raise ApiError(
                        "Das Modell wurde während der Reparaturvorbereitung erneut geladen. "
                        "Bitte erneut versuchen.", 409,
                    )
            with self._lock:
                if repair and self.state != "idle":
                    raise ApiError("Modellreparatur ist während Wiedergabe oder Laden nicht möglich.", 409)
                self._ensure_no_model_task_locked(model_id)
                if repair and self.playback.loaded_model_id() == model_id:
                    raise ApiError(
                        "Das Modell ist noch geladen und kann nicht repariert werden. Bitte erneut versuchen.", 409,
                    )
                self.error_message = ""
                self.verify_result = None
                self.task = {
                    "kind": "download", "model_id": model_id, "done": 0,
                    "total": self.manager.total_bytes(model), "label": "Download wird vorbereitet …", "percent": 0.0,
                }
                self.status_message = (
                    f"Reparatur gestartet: {model['name']}" if repair else f"Download gestartet: {model['name']}"
                )
                started = self.tasks.start_download(model_id)
                if not started:
                    self.task = None
                    raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung.", 409)
                return {"ok": True}
        finally:
            with self._lock:
                if self._model_reservation == model_id:
                    self._model_reservation = None

    def cancel_download(self) -> dict:
        if self.tasks.running_kind() != "download":
            raise ApiError("Es ist kein Download aktiv.", 409)
        with self._lock:
            if self.task is not None and self.task.get("kind") == "download":
                self.task["label"] = "Download wird abgebrochen …"
            self.tasks.cancel_download()
        return {"ok": True}

    def activate_model(self, model_id: str) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        if _is_other_model(self.manager.get(model_id)):
            raise ApiError(
                "Dieses Werkzeug kann nicht als aktives TTS-Modell geladen werden. "
                "Es wird nur für den M4B-Export benötigt.",
                409,
            )
        with self._lock:
            if self.state != "idle":
                raise ApiError("Modellwechsel ist während Wiedergabe oder Laden nicht möglich.", 409)
            self._ensure_no_model_task_locked()
            if not self.manager.status(model_id)["installed"]:
                raise ApiError("Das Modell ist noch nicht vollständig installiert. Bitte zuerst herunterladen.", 409)
            # Also (re)load when the model is already active but not loaded yet (e.g. after a restart).
            if model_id != self.active_model_id or self.playback.loaded_model_id() != model_id:
                self._activate_locked(model_id)
            return {"ok": True, "active_model": self.active_model_id}

    def _activate_locked(self, model_id: str) -> None:
        model = self.manager.get(model_id)
        previous = self.active_model_id
        previous_verify = self.verify_result
        self._activation_previous = previous
        self.active_model_id = model_id
        self.settings.set("active_model", model_id)
        self.error_message = ""
        self.verify_result = None
        self.paused = False
        self._loading_for_speak = False
        self._loading_for_prepare = False
        self.state = "loading"
        self.status_message = f"Lade Modell „{model['name']}“ … (einmalig, bitte warten)"
        job = self._begin_job_locked("activate", owner=None, request_id=None)
        try:
            self.playback.preload(model_id)
        except Exception as exc:  # noqa: BLE001 - restore state on any synchronous preload failure
            self._release_job_locked(job)
            self._activation_previous = None
            self.active_model_id = previous
            self.settings.set("active_model", previous)
            self.verify_result = previous_verify
            if isinstance(exc, ValueError):
                message = _sanitize_shared_error(str(exc).strip()) or "Modell konnte nicht geladen werden."
                status = 409
            else:
                logging.error("Modellaktivierung fehlgeschlagen (%s)", _exception_type(exc))
                message = "Modell konnte nicht geladen werden."
                status = 500
            self.error_message = message
            self.status_message = message
            raise ApiError(message, status) from None

    def verify_model(self, model_id: str) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        with self._lock:
            if not self.manager.status(model_id)["installed"]:
                raise ApiError("Das Modell ist nicht installiert und kann nicht geprüft werden.", 409)
            self._ensure_no_model_task_locked()
            self.task = {"kind": "verify", "model_id": model_id, "done": 0, "total": 0,
                         "label": "Integritätsprüfung läuft (SHA-256) …", "percent": None}
            self.verify_result = None
            self.error_message = ""
            self.status_message = "Integritätsprüfung läuft …"
            if not self.tasks.start_verify(model_id):
                self.task = None
                raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung.", 409)
            return {"ok": True}

    def _model_for_delete_locked(self, model_id: str) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        if self.state != "idle":
            raise ApiError("Löschen ist während Wiedergabe oder Laden nicht möglich.", 409)
        self._ensure_no_model_task_locked()
        if model_id == self.active_model_id:
            raise ApiError("Das aktive Modell kann nicht gelöscht werden. Bitte zuerst ein anderes Modell aktivieren.", 409)
        status = self.manager.status(model_id)
        if not status["installed"] and not (int(status.get("have", 0)) > 0 or int(status.get("part_files", 0)) > 0):
            raise ApiError("Das Modell ist nicht installiert.", 409)
        return self.manager.get(model_id)

    def _delete_model_locked(self, model_id: str, model: dict) -> dict:
        try:
            self.manager.delete(model_id)
        except OSError as exc:
            logging.error("Modell konnte nicht gelöscht werden (%s)", _exception_type(exc))
            raise ApiError(
                "Modell konnte nicht gelöscht werden. Möglicherweise wird eine Datei noch verwendet.", 500,
            ) from None
        finally:
            # A partial delete still changed files on disk; drop stale caches.
            self._voices_cache.pop(model_id, None)
            self._voices_errors.pop(model_id, None)
            self._invalidate_status()
            if self.verify_result and self.verify_result.get("model_id") == model_id:
                self.verify_result = None
        self.error_message = ""
        self.status_message = f"Modell „{model['name']}“ gelöscht."
        return {"ok": True}

    def delete_model(self, model_id: str) -> dict:
        unload_error = "Das geladene Modell konnte nicht vor dem Löschen entladen werden. Bitte erneut versuchen."
        with self._lock:
            model = self._model_for_delete_locked(model_id)
            needs_unload = self.playback.loaded_model_id() == model_id
            if not needs_unload:
                return self._delete_model_locked(model_id, model)
        # Wait without holding the service lock: the worker's unload callback needs it.
        try:
            unloaded = self.playback.unload(wait=True)
        except Exception as exc:  # noqa: BLE001 - never delete while the engine may still hold files
            logging.error("Modell konnte vor dem Löschen nicht entladen werden (%s)", _exception_type(exc))
            unloaded = False
        if not unloaded:
            raise ApiError(unload_error, 409)
        with self._lock:
            model = self._model_for_delete_locked(model_id)
            return self._delete_model_locked(model_id, model)

    # -- voice cloning reference voices --------------------------------------------------
    def upload_clone(self, name, transcript, filename, data_b64) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            model_id = self.active_model_id
            if not model_id or not _is_cloning_model(self.manager.get(model_id)):
                raise ApiError(
                    "Referenzstimmen können nur mit dem aktiven Voice-Cloning-Modell (Qwen3-TTS 1.7B Base "
                    "oder OmniVoice) hochgeladen werden. Bitte dieses Modell zuerst herunterladen und aktivieren.", 409,
                )
            if self.manager.get(model_id).get("engine") == "omnivoice" and not str(transcript or "").strip():
                raise ApiError(
                    "Für OmniVoice ist das Transkript der Referenzaufnahme erforderlich "
                    "(der genaue gesprochene Text der Audiodatei)."
                )
            try:
                data = base64.b64decode(str(data_b64 or ""), validate=True)
            except (binascii.Error, ValueError):
                raise ApiError("Die Audiodatei konnte nicht dekodiert werden.") from None
            try:
                entry = clones.add_clone(str(name or ""), str(transcript or ""), str(filename or ""), data)
            except CloneError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_clones()
            current = self._selection_locked(model_id)
            if not current["voice_id"]:
                language = current["language"] or self.manager.get(model_id)["languages"][0]
                self.settings.remember_selection(model_id, f"clone:{entry['id']}:{language}", current["instruct"])
            self.error_message = ""
            self.status_message = f"Referenzstimme „{entry['name']}“ gespeichert ({entry['duration_s']} s)."
            return {"ok": True, "clone": clones.public_clone(entry)}

    def delete_clone(self, clone_id: str) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            try:
                clones.delete_clone(str(clone_id or ""))
            except CloneError as exc:
                raise ApiError(str(exc), 404) from exc
            self._remove_voice_selections(f"clone:{clone_id}:")
            self._invalidate_clones()
            self.error_message = ""
            self.status_message = "Referenzstimme gelöscht."
            return {"ok": True, "clones": [clones.public_clone(c) for c in clones.list_clones()]}

    # -- saved voice designs (VoiceDesign / OmniVoice models) ----------------------------
    def save_design(self, name, instruction, speed=None) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            model_id = self.active_model_id
            model = self.manager.get(model_id) if model_id and self.manager.has(model_id) else None
            engine = ""
            if model is not None:
                if model.get("engine") == "omnivoice":
                    engine = "omnivoice"
                elif model.get("engine") == "qwen" and model.get("qwen", {}).get("mode") == "voice_design":
                    engine = "qwen"
            if not engine:
                raise ApiError(
                    "Stimmen können nur mit dem aktiven VoiceDesign-Modell (OmniVoice oder Qwen3-TTS 1.7B "
                    "VoiceDesign) gespeichert werden. Bitte dieses Modell zuerst herunterladen und aktivieren.", 409,
                )
            try:
                entry = designs.add_design(str(name or ""), str(instruction or ""),
                                           speed=1.0 if speed is None else speed, engine=engine)
            except DesignError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_designs()
            self.error_message = ""
            self.status_message = f"Stimme „{entry['name']}“ gespeichert."
            return {"ok": True, "design": designs.public_design(entry)}

    def update_design(self, design_id, speed=None, name=None) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            try:
                entry = designs.update_design(str(design_id or ""), speed=speed, name=name)
            except DesignError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_designs()
            self.error_message = ""
            self.status_message = f"Stimme „{entry['name']}“ aktualisiert."
            return {"ok": True, "design": designs.public_design(entry)}

    def export_clone(self, clone_id: str) -> dict:
        with self._lock:
            try:
                export = clones.export_clone(str(clone_id or ""))
            except CloneError as exc:
                raise ApiError(str(exc), 404) from exc
            return {"ok": True, "export": export}

    def import_clone(self, payload) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            model_id = self.active_model_id
            if not model_id or not self.manager.has(model_id) or not _is_cloning_model(self.manager.get(model_id)):
                raise ApiError(
                    "Referenzstimmen können nur mit dem aktiven Voice-Cloning-Modell (OmniVoice oder "
                    "Qwen3-TTS 1.7B Base) importiert werden. Bitte dieses Modell zuerst aktivieren.", 409,
                )
            if (self.manager.get(model_id).get("engine") == "omnivoice"
                    and isinstance(payload, dict)
                    and not str(payload.get("ref_text") or "").strip()):
                raise ApiError(
                    "Für OmniVoice ist das Transkript der Referenzaufnahme erforderlich "
                    "(der genaue gesprochene Text der Audiodatei)."
                )
            try:
                entry = clones.import_clone(payload)
            except CloneError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_clones()
            self.error_message = ""
            self.status_message = f"Referenzstimme „{entry['name']}“ importiert."
            return {"ok": True, "clone": clones.public_clone(entry)}

    def update_clone(self, clone_id, speed=None, name=None) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            try:
                entry = clones.update_clone(str(clone_id or ""), speed=speed, name=name)
            except CloneError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_clones()
            self.error_message = ""
            self.status_message = f"Referenzstimme „{entry['name']}“ aktualisiert."
            return {"ok": True, "clone": clones.public_clone(entry)}

    def delete_design(self, design_id: str) -> dict:
        with self._lock:
            if self.state != "idle":
                raise ApiError("Bitte warten, bis Wiedergabe oder Laden beendet sind.", 409)
            try:
                designs.delete_design(str(design_id or ""))
            except DesignError as exc:
                raise ApiError(str(exc), 404) from exc
            self._remove_voice_selections(f"design:{design_id}:")
            self._invalidate_designs()
            self.error_message = ""
            self.status_message = "Gespeicherte Stimme gelöscht."
            return {"ok": True, "designs": [designs.public_design(d) for d in designs.list_designs()]}

    # -- pronunciation dictionary ---------------------------------------------------------
    def list_pronunciation(self) -> dict:
        with self._lock:
            return {
                "ok": True,
                "pronunciation": [dict(e) for e in self._pronunciation_public_locked()],
            }

    def add_pronunciation(self, word, replacement, case_sensitive=False) -> dict:
        with self._lock:
            try:
                entry = pronunciation.add_entry(word, replacement, case_sensitive)
            except PronunciationError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_pronunciation()
            self.error_message = ""
            self.status_message = f"Aussprache-Eintrag „{entry['word']}“ gespeichert."
            return {
                "ok": True,
                "entry": entry,
                "pronunciation": [dict(e) for e in self._pronunciation_public_locked()],
            }

    def delete_pronunciation(self, entry_id: str) -> dict:
        with self._lock:
            try:
                pronunciation.delete_entry(str(entry_id or ""))
            except PronunciationError as exc:
                raise ApiError(str(exc), 404) from exc
            self._invalidate_pronunciation()
            self.error_message = ""
            self.status_message = "Aussprache-Eintrag gelöscht."
            return {
                "ok": True,
                "pronunciation": [dict(e) for e in self._pronunciation_public_locked()],
            }

    def export_pronunciation(self) -> dict:
        with self._lock:
            try:
                export = pronunciation.export_data()
            except PronunciationError as exc:
                raise ApiError(str(exc)) from exc
            return {"ok": True, "export": export}

    def import_pronunciation(self, payload) -> dict:
        with self._lock:
            try:
                entries = pronunciation.import_data(payload)
            except PronunciationError as exc:
                raise ApiError(str(exc)) from exc
            self._invalidate_pronunciation()
            self.error_message = ""
            self.status_message = f"{len(entries)} Aussprache-Einträge importiert."
            return {"ok": True, "pronunciation": [dict(e) for e in entries]}
