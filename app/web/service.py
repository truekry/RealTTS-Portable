"""Application service for the browser GUI: state snapshot + actions (thread-safe)."""

from __future__ import annotations

import base64
import binascii
import inspect
import logging
import math
import re
import secrets
import threading
import time
import uuid

from core import clones, designs, generation, pronunciation, segmentation
from core.clones import CloneError
from core.designs import DesignError
from core.pronunciation import PronunciationError
from core.hardware import detect_gpu
from core.labels import LANGUAGE_LABELS, LANGUAGE_LABELS_EN, language_label, language_label_en
from core.paths import ensure_dirs
from core.playback import PlaybackCallbacks, PlaybackController, encode_chunk_response
from core.settings import Settings
from core.tasks import TaskCallbacks, TaskController
from core.util import clamp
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


def _exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name.isascii() and name.isidentifier() else "Exception"


def _chapter_api_error(exc: BaseException) -> ApiError:
    message = str(exc).strip() or "Kapitelvorgang fehlgeschlagen."
    lower = message.lower()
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


class AppService:
    WARN_INTERVAL_SECONDS = 60.0
    PREPARE_ORPHAN_SECONDS = 300.0

    def __init__(self) -> None:
        ensure_dirs()
        self.manager = ModelManager()
        self.settings = Settings()
        self.gpu = detect_gpu()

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
        self._task_active = False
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
        self._active_job: dict | None = None
        self._job_serial = 0
        self._prepare_timer: threading.Timer | None = None
        self._prepare_lease_seq = 0
        self._shutting_down = False
        self._state_version = 0
        self._replay_utterances: dict[str, str] = {}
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
        self.playback = PlaybackController(self.manager.models(), playback_callbacks)
        self.tasks = TaskController(self.manager, task_callbacks)

    # -- startup -----------------------------------------------------------------
    def _initial_active_model(self) -> str | None:
        active = self.settings.get("active_model")
        installed = {m["id"] for m in self.manager.models() if self.manager.status(m["id"])["installed"]}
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
        self.playback.shutdown()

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
        return True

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

    def _on_status(self, message: str) -> None:
        with self._lock:
            self.status_message = message

    def _on_error(self, message: str) -> None:
        with self._lock:
            if self._active_job is not None and self._active_job.get("kind") == "activate":
                text = "Modell konnte nicht geladen werden."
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
        with self._lock:
            self._task_active = bool(running)
            if not running:
                self._invalidate_status()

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
            self._invalidate_status()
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
            text = "Download fehlgeschlagen: " + message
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
        with self._lock:
            self._invalidate_status()
            self.task = None
            self.verify_result = {"model_id": model_id, "ok": bool(ok), "messages": [str(m) for m in messages]}
            if ok:
                self.error_message = ""
                self.status_message = f"Integritätsprüfung „{name}“: alle Dateien in Ordnung (SHA-256 stimmt)."
            else:
                text = f"Integritätsprüfung „{name}“ fehlgeschlagen: " + "; ".join(str(m) for m in messages)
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

    def _active_info_locked(self) -> dict | None:
        model_id = self.active_model_id
        if not model_id or not self.manager.has(model_id):
            return None
        model = self.manager.get(model_id)
        qwen = model.get("qwen", {}) if model.get("engine") == "qwen" else {}
        mode = _model_mode(model)
        voices = self._voices_for(model_id)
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
                 "speed": float(v.speed) if getattr(v, "speed", 0) else None}
                for v in voices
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
            active_info = self._active_info_locked()
            selection = self._selection_locked(self.active_model_id)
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
                # Utterance ids are per-session secrets (especially replay); never expose them
                # through the shared state snapshot.
                last_metrics.pop("utterance_id", None)
                last_metrics.pop("chapter_id", None)
            can_stop = self.state == "playing" or (self.state == "loading" and self._loading_for_speak)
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
                "settings": {
                    "volume": float(self.settings.get("volume")),
                    "speed": float(self.settings.get("speed")),
                },
                "selection": selection,
                "active_model_info": active_info,
                "generation_capabilities": self._generation_capabilities_locked(),
                "status_message": self.status_message,
                "error": self.error_message,
                "last_metrics": last_metrics,
                "task": task,
                "task_active": self._task_active or self.tasks.running_kind() is not None,
                "verify_result": dict(self.verify_result) if self.verify_result else None,
                "models": models,
                "pronunciation": [dict(e) for e in self._pronunciation_public_locked()],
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

    @classmethod
    def _speak_options(cls, mode, pauses_ms) -> tuple[str, object]:
        mode_value = "live" if mode is None else mode
        if not isinstance(mode_value, str) or mode_value not in ("live", "balanced"):
            raise ApiError("Ungültiger Wiedergabemodus (live oder balanced erwartet).")
        return mode_value, cls._pauses_option(pauses_ms)

    @staticmethod
    def _generation_options(model: dict, value):
        try:
            return generation.validate_generation(model, value)
        except ValueError as exc:
            raise ApiError(str(exc) or "Ungültige Generierungseinstellungen.") from exc

    def _ensure_idle_locked(self) -> None:
        if self.state != "idle":
            if self._loading_for_prepare:
                raise ApiError(
                    "Ein Kapitel wird gerade vorbereitet. Bitte warten, bis die Vorbereitung beendet ist.", 409,
                )
            raise ApiError("Es läuft bereits eine Wiedergabe oder ein Modell wird geladen.", 409)

    def _resolve_job_locked(self, voice_id, instruct, speed, volume, generation):
        """Shared speak/prepare checks, voice selection and settings persistence (lock held)."""
        self._ensure_idle_locked()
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
        if speed_value is not None:
            self.settings.set("speed", speed_value, save=False)
            self.playback.set_speed(speed_value)
        if volume_value is not None:
            self.settings.set("volume", volume_value, save=False)
        self.settings.set(
            "language_by_model",
            {**self.settings.get("language_by_model"), model_id: chosen.language},
            save=False,
        )
        self.settings.remember_selection(model_id, chosen.id, effective_instruct)
        self.settings.save()
        self.error_message = ""
        return model_id, chosen, effective_instruct, resolved_generation

    def speak(self, text, voice_id=None, instruct=None, speed=None, volume=None, mode=None,
              pauses_ms=None, generation=None, request_id=None, owner=None) -> dict:
        text = str(text or "").strip()
        if not text:
            raise ApiError("Bitte zuerst einen Text zum Vorlesen eingeben.")
        mode_value, pauses = self._speak_options(mode, pauses_ms)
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
                    mode=mode_value, pauses_ms=pauses, generation=resolved_generation,
                )
            except ValueError as exc:
                self._release_job_locked(job)
                raise ApiError(str(exc) or "Ungültige Wiedergabeoptionen.") from exc
            self._replay_utterances.clear()
            return {"ok": True, "utterance_id": utterance_id}

    # -- lossless chapters + replay --------------------------------------------------------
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

    def _owned_chapter_locked(self, owner: str, chapter_id: str) -> dict:
        chapter_id = str(chapter_id or "").strip()
        if not chapter_id:
            raise ApiError("chapter_id fehlt.")
        try:
            listed = self.playback.chapters.list(owner)
        except ValueError as exc:
            raise _chapter_api_error(exc) from exc
        for item in listed:
            if item.get("chapter_id") == chapter_id:
                return item
        # Foreign chapters look exactly like missing ones; never touch them.
        raise ApiError("Unbekanntes Kapitel.", 404)

    def list_chapters(self, owner) -> dict:
        owner = _require_owner(owner)
        with self._lock:
            try:
                listed = self.playback.chapters.list(owner)
            except ValueError as exc:
                raise _chapter_api_error(exc) from exc
            self._refresh_prepare_lease_locked(owner)
        chapters = [
            {key: item.get(key) for key in _CHAPTER_PUBLIC_FIELDS if key in item}
            for item in listed
        ]
        return {"chapters": chapters}

    def chapter_compatible(self, owner, chapter_id, voice_id=None) -> dict:
        owner = _require_owner(owner)
        chapter_id = str(chapter_id or "").strip()
        if not chapter_id:
            raise ApiError("chapter_id fehlt.")
        with self._lock:
            model_id = self.active_model_id
            if not model_id or not self.manager.has(model_id) or not self.manager.status(model_id)["installed"]:
                return {"compatible": False}
            model = self.manager.get(model_id)
            voices = self._voices_for(model_id)
            if not voices:
                return {"compatible": False}
            if voice_id is None or str(voice_id).strip() == "":
                wanted = self._selection_locked(model_id)["voice_id"] or voices[0].id
            else:
                wanted = str(voice_id).strip()
            chosen = next((v for v in voices if v.id == wanted), None)
            if chosen is None:
                return {"compatible": False}
            try:
                compatible = self.playback.chapters.compatible(owner, chapter_id, model, chosen.id)
            except ValueError:
                return {"compatible": False}
        return {"compatible": bool(compatible)}

    def cancel_chapter(self, owner, chapter_id) -> dict:
        owner = _require_owner(owner)
        chapter_id = str(chapter_id or "").strip()
        with self._lock:
            self._owned_chapter_locked(owner, chapter_id)
            try:
                self.playback.cancel_chapter(owner, chapter_id)
            except ValueError as exc:
                raise _chapter_api_error(exc) from exc
            job = self._active_job
            if (job is not None and job.get("kind") == "prepare"
                    and job.get("chapter_id") == chapter_id and job.get("owner") == owner):
                job["stop_requested"] = True
                self._cancel_prepare_timer_locked()
        return {"ok": True}

    def delete_chapter(self, owner, chapter_id) -> dict:
        owner = _require_owner(owner)
        chapter_id = str(chapter_id or "").strip()
        with self._lock:
            self._owned_chapter_locked(owner, chapter_id)
            try:
                self.playback.chapters.delete(owner, chapter_id)
            except ValueError as exc:
                raise _chapter_api_error(exc) from exc
            job = self._active_job
            if (job is not None and job.get("kind") == "prepare"
                    and job.get("chapter_id") == chapter_id and job.get("owner") == owner):
                job["stop_requested"] = True
                self._cancel_prepare_timer_locked()
        return {"ok": True}

    # -- persistent prepared files ------------------------------------------------------
    _FILE_PUBLIC_FIELDS = (
        "id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes",
    )

    def list_files(self) -> dict:
        files = [
            {key: entry.get(key) for key in self._FILE_PUBLIC_FIELDS}
            for entry in self.playback.prepared_files.list()
        ]
        return {"files": files}

    def get_file_audio(self, file_id) -> bytes:
        file_id = str(file_id or "").strip()
        if not file_id:
            raise ApiError("file_id fehlt.")
        try:
            audio_bytes = self.playback.prepared_files.get_audio(file_id)
        except ValueError:
            raise ApiError("Ungültige Datei-ID.") from None
        if audio_bytes is None:
            raise ApiError("Datei nicht gefunden.", 404)
        return audio_bytes

    def get_file_filename(self, file_id) -> str:
        file_id = str(file_id or "").strip()
        if not file_id:
            raise ApiError("file_id fehlt.")
        try:
            filename = self.playback.prepared_files.filename_for(file_id)
        except ValueError:
            raise ApiError("Ungültige Datei-ID.") from None
        if filename is None:
            raise ApiError("Datei nicht gefunden.", 404)
        return filename

    def delete_file(self, file_id) -> dict:
        if not isinstance(file_id, str) or not file_id.strip():
            raise ApiError("file_id fehlt.")
        try:
            deleted = self.playback.prepared_files.delete(file_id.strip())
        except ValueError:
            raise ApiError("Ungültige Datei-ID.") from None
        if not deleted:
            raise ApiError("Datei nicht gefunden.", 404)
        return {"ok": True}

    def _remember_replay_utterance(self, utterance_id: str, owner: str) -> None:
        with self._lock:
            # Keep the map small: only the most recent replay utterances matter.
            while len(self._replay_utterances) >= 8:
                self._replay_utterances.pop(next(iter(self._replay_utterances)))
            self._replay_utterances[utterance_id] = owner

    def _check_replay_access(self, utterance_id: str, owner) -> None:
        if owner is not None:
            _require_owner(owner)
        with self._lock:
            bound = self._replay_utterances.get(utterance_id)
        if bound is None:
            return
        if owner is None or owner != bound:
            raise ApiError("Kein Zugriff auf die Wiedergabe dieses Kapitels.", 403)

    def _playback_replay(self, owner, chapter_id, segment_index, speed_value, pauses, utterance_id, cancel):
        try:
            parameters = list(inspect.signature(self.playback.replay).parameters.values())
        except (TypeError, ValueError):
            parameters = []
        if any(p.name == "cancel" or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters):
            return self.playback.replay(
                owner, chapter_id, segment_index, speed_value, pauses, utterance_id, cancel=cancel,
            )
        return self.playback.replay(owner, chapter_id, segment_index, speed_value, pauses, utterance_id)

    def _fail_reserved_replay_locked(self, job: dict, cancelled: bool, message: str) -> None:
        if self._active_job is not job:
            return
        self._release_job_locked(job)
        if cancelled:
            self.error_message = ""
            self.status_message = "Wiedergabe gestoppt."
        else:
            self.error_message = message
            self.status_message = message

    def replay(self, owner, chapter_id, segment_index, speed=None, pauses_ms=None, request_id=None) -> dict:
        owner = _require_owner(owner)
        request_id = _optional_request_id(request_id)
        chapter_id = str(chapter_id or "").strip()
        if not chapter_id:
            raise ApiError("chapter_id fehlt.")
        if isinstance(segment_index, bool) or not isinstance(segment_index, int) or segment_index < 0:
            raise ApiError("Ungültiger Segmentindex.")
        pauses = self._pauses_option(pauses_ms)
        if speed is None:
            speed_value = float(self.settings.get("speed"))
        else:
            speed_value = clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
        with self._lock:
            self._ensure_idle_locked()
            entry = self._owned_chapter_locked(owner, chapter_id)
            starts = entry.get("starts")
            if isinstance(starts, list) and segment_index >= len(starts):
                raise ApiError("Ungültiger Segmentindex.")
            if entry.get("state") != "ready":
                raise ApiError("Kapitel ist noch nicht fertig vorbereitet.", 409)
            self.error_message = ""
            self.paused = False
            self.state = "loading"
            self._loading_for_speak = True
            self._loading_for_prepare = False
            self.status_message = "Kapitel wird abgespielt …"
            utterance_id = secrets.token_hex(16)  # 128-bit secret for replay audio/next + finished
            cancel_event = threading.Event()
            job = self._begin_job_locked(
                "replay", owner=owner, request_id=request_id, chapter_id=chapter_id,
                utterance_id=utterance_id, cancel_event=cancel_event,
            )
        failure_message = "Kapitel konnte nicht abgespielt werden."
        try:
            effective = self._playback_replay(
                owner, chapter_id, segment_index, speed_value, pauses, utterance_id, cancel_event,
            )
        except ValueError as exc:
            cancelled = cancel_event.is_set() or bool(job.get("stop_requested"))
            with self._lock:
                self._fail_reserved_replay_locked(job, cancelled, failure_message)
            if cancelled:
                raise ApiError("Wiedergabe wurde abgebrochen.", 409) from None
            raise _chapter_api_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 - always release the reservation
            cancelled = cancel_event.is_set() or bool(job.get("stop_requested"))
            if not cancelled:
                logging.error("Fehler bei der Replay-Vorbereitung (%s)", _exception_type(exc))
            with self._lock:
                self._fail_reserved_replay_locked(job, cancelled, failure_message)
            if cancelled:
                raise ApiError("Wiedergabe wurde abgebrochen.", 409) from None
            raise ApiError(failure_message, 500) from None
        with self._lock:
            if cancel_event.is_set() or job.get("stop_requested"):
                # The controller queued anyway (stop raced in); let the worker's idle end the job.
                self.playback.stop()
                raise ApiError("Wiedergabe wurde abgebrochen.", 409)
            if self._active_job is not job:
                raise ApiError("Wiedergabe wurde abgebrochen.", 409)
            effective = str(effective or utterance_id)
            self._remember_replay_utterance(effective, owner)
            return {"ok": True, "utterance_id": effective}

    def feedback(self, utterance_id, report_seq, lead, pending, last_seq, suspended, gaps,
                 owner=None) -> dict:
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance_id fehlt.")
        self._check_replay_access(utterance_id, owner)
        if isinstance(report_seq, bool) or not isinstance(report_seq, int) or report_seq < 0:
            raise ApiError("Ungültiger report_seq.")
        if isinstance(last_seq, bool) or not isinstance(last_seq, int) or last_seq < 0:
            raise ApiError("Ungültiger last_seq.")
        if isinstance(gaps, bool) or not isinstance(gaps, int) or gaps < 0:
            raise ApiError("Ungültiger gaps-Wert.")
        for name, value in (("lead", lead), ("pending", pending)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ApiError(f"Ungültiger {name}-Wert.")
            if not math.isfinite(float(value)) or float(value) < 0:
                raise ApiError(f"Ungültiger {name}-Wert.")
        if not isinstance(suspended, bool):
            raise ApiError("Ungültiger suspended-Wert.")
        try:
            accepted = self.playback.feedback(
                utterance_id, report_seq, float(lead), float(pending), last_seq, suspended, gaps,
            )
        except ValueError as exc:
            raise ApiError(str(exc) or "Ungültiger Feedback-Bericht.") from exc
        return {"accepted": bool(accepted)}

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
                if kind in ("speak", "replay"):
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
        self._check_replay_access(utterance_id, owner)
        try:
            after = max(0, int(after_seq))
        except (TypeError, ValueError):
            raise ApiError("Ungültiger after-Wert.") from None
        try:
            wait_seconds = max(0.0, min(30.0, float(timeout)))
        except (TypeError, ValueError):
            wait_seconds = 20.0
        result = self.playback.audio_next(utterance_id, after, wait_seconds)
        return encode_chunk_response(result)

    def audio_finished(self, utterance_id, owner=None) -> dict:
        """Called by the browser when the last scheduled audio chunk has actually played."""
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance_id fehlt.")
        self._check_replay_access(utterance_id, owner)
        accepted = self.playback.audio_finished(utterance_id)
        return {"ok": True, "accepted": bool(accepted)}

    def set_settings(self, volume=None, speed=None) -> dict:
        volume_value = None if volume is None else clamp(_as_float(volume, "Lautstärke"), 0.0, 1.0)
        speed_value = None if speed is None else clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
        with self._lock:
            if volume_value is not None:
                self.settings.set("volume", volume_value, save=False)
            if speed_value is not None:
                self.settings.set("speed", speed_value, save=False)
                self.playback.set_speed(speed_value)
            self.settings.save()
            return {"settings": {"volume": float(self.settings.get("volume")), "speed": float(self.settings.get("speed"))}}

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
                    chosen = next((v for v in voices if v.language == language), None)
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
            self.settings.set("language_by_model", {**self.settings.get("language_by_model"), model_id: language}, save=False)
            self.settings.remember_selection(model_id, chosen.id if chosen is not None else None, new_instruct)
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
            if self.tasks.running_kind() is not None:
                raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung. Bitte abwarten oder abbrechen.", 409)
            needs_unload = bool(repair and installed and self.playback.loaded_model_id() == model_id)
        if needs_unload:
            # Wait without holding the service lock: the worker's unload callback needs it.
            if self.playback.unload(wait=True) is False:
                raise ApiError("Das geladene Modell konnte nicht vor der Reparatur entladen werden. Bitte erneut versuchen.", 409)
        with self._lock:
            if repair and self.state != "idle":
                raise ApiError("Modellreparatur ist während Wiedergabe oder Laden nicht möglich.", 409)
            if self.tasks.running_kind() is not None:
                raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung. Bitte abwarten oder abbrechen.", 409)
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
        with self._lock:
            if self.state != "idle":
                raise ApiError("Modellwechsel ist während Wiedergabe oder Laden nicht möglich.", 409)
            if self.tasks.running_kind() is not None:
                raise ApiError("Bitte warten, bis Download oder Integritätsprüfung beendet sind.", 409)
            if not self.manager.status(model_id)["installed"]:
                raise ApiError("Das Modell ist noch nicht vollständig installiert. Bitte zuerst herunterladen.", 409)
            # Also (re)load when the model is already active but not loaded yet (e.g. after a restart).
            if model_id != self.active_model_id or self.playback.loaded_model_id() != model_id:
                self._activate_locked(model_id)
            return {"ok": True, "active_model": self.active_model_id}

    def _activate_locked(self, model_id: str) -> None:
        model = self.manager.get(model_id)
        self._activation_previous = self.active_model_id
        self.active_model_id = model_id
        self.settings.set("active_model", model_id)
        self.error_message = ""
        self.verify_result = None
        self.paused = False
        self._loading_for_speak = False
        self._loading_for_prepare = False
        self.state = "loading"
        self.status_message = f"Lade Modell „{model['name']}“ … (einmalig, bitte warten)"
        self._begin_job_locked("activate", owner=None, request_id=None)
        self.playback.preload(model_id)

    def verify_model(self, model_id: str) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        with self._lock:
            if not self.manager.status(model_id)["installed"]:
                raise ApiError("Das Modell ist nicht installiert und kann nicht geprüft werden.", 409)
            if self.tasks.running_kind() is not None:
                raise ApiError("Es läuft bereits ein Download oder eine Integritätsprüfung.", 409)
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
        if self.tasks.running_kind() is not None:
            raise ApiError("Bitte warten, bis Download oder Integritätsprüfung beendet sind.", 409)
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
    def add_pronunciation(self, word, replacement, case_sensitive=False) -> dict:
        with self._lock:
            try:
                entry = pronunciation.add_entry(word, replacement, bool(case_sensitive))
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
