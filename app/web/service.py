"""Application service for the browser GUI: state snapshot + actions (thread-safe)."""

from __future__ import annotations

import base64
import binascii
import logging
import threading
import time
import uuid

from core import clones, designs, pronunciation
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


class ApiError(Exception):
    """User-facing error returned to the browser as JSON."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = int(status)


def _as_float(value, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ApiError(f"Ungültiger Wert für {name}.") from None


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
        self.playback = PlaybackController(self.manager.models(), playback_callbacks)
        self.tasks = TaskController(self.manager, task_callbacks)

    # -- startup -----------------------------------------------------------------
    def _initial_active_model(self) -> str | None:
        active = self.settings.get("active_model")
        installed = [m["id"] for m in self.manager.models() if self.manager.status(m["id"])["installed"]]
        if active not in installed:
            active = installed[0] if installed else None
            if active != self.settings.get("active_model"):
                self.settings.set("active_model", active)
        return active

    def shutdown(self) -> None:
        self.stop_event.set()
        try:
            self.tasks.cancel_download()
        except Exception:  # noqa: BLE001
            logging.debug("Download-Abbruch beim Beenden fehlgeschlagen", exc_info=True)
        self.playback.shutdown()

    # -- playback callbacks (worker threads) -----------------------------------------
    def _on_playback_state(self, state: str) -> None:
        with self._lock:
            self.state = state
            if state != "playing":
                self.paused = False
            if state in ("playing", "idle"):
                self._loading_for_speak = False

    def _on_status(self, message: str) -> None:
        with self._lock:
            self.status_message = message

    def _on_error(self, message: str) -> None:
        with self._lock:
            self.error_message = message
            self.status_message = message
        logging.error("Fehler: %s", message)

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
            if (previous and previous != model_id and self.manager.has(previous)
                    and self.manager.status(previous)["installed"]):
                self.active_model_id = previous
            else:
                self.active_model_id = None
            self.settings.set("active_model", self.active_model_id)
        logging.warning("Modellaktivierung fehlgeschlagen (%s): %s", model_id, message)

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
            if self.active_model_id is None and self.state == "idle":
                self._activate_locked(model_id)
        logging.info("Download abgeschlossen: %s", model_id)

    def _on_download_failed(self, model_id: str, message: str) -> None:
        with self._lock:
            self._invalidate_status()
            self.task = None
            text = "Download fehlgeschlagen: " + message
            self.error_message = text
            self.status_message = text
        logging.error("Download fehlgeschlagen (%s): %s", model_id, message)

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
                "status_message": self.status_message,
                "error": self.error_message,
                "last_metrics": dict(self.last_metrics) if self.last_metrics else None,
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
    def speak(self, text, voice_id=None, instruct=None, speed=None, volume=None) -> dict:
        text = str(text or "").strip()
        if not text:
            raise ApiError("Bitte zuerst einen Text zum Vorlesen eingeben.")
        with self._lock:
            if self.state != "idle":
                raise ApiError("Es läuft bereits eine Wiedergabe oder ein Modell wird geladen.", 409)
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
            if speed is not None:
                value = clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
                self.settings.set("speed", value, save=False)
                self.playback.set_speed(value)
            if volume is not None:
                value = clamp(_as_float(volume, "Lautstärke"), 0.0, 1.0)
                self.settings.set("volume", value, save=False)
            self.settings.set(
                "language_by_model",
                {**self.settings.get("language_by_model"), model_id: chosen.language},
                save=False,
            )
            self.settings.remember_selection(model_id, chosen.id, effective_instruct)
            self.settings.save()
            self.error_message = ""
            self.paused = False
            self.state = "loading"
            self._loading_for_speak = True
            self.status_message = "Synthese wird vorbereitet …"
            utterance_id = uuid.uuid4().hex[:12]
            self.playback.speak(
                model_id, text, chosen.id, float(self.settings.get("speed")),
                effective_instruct, utterance_id,
            )
            return {"ok": True, "utterance_id": utterance_id}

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

    def stop_playback(self) -> dict:
        with self._lock:
            if self.state != "playing" and not (self.state == "loading" and self._loading_for_speak):
                raise ApiError("Es läuft keine Wiedergabe, die gestoppt werden kann.", 409)
            self.paused = False
            self.status_message = "Wiedergabe wird gestoppt …"
            self.playback.stop()
            return {"ok": True}

    def audio_next(self, utterance_id, after_seq=0, timeout=20.0) -> dict:
        """Long-poll for the next PCM chunk of an utterance (played in the browser)."""
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance fehlt.")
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

    def audio_finished(self, utterance_id) -> dict:
        """Called by the browser when the last scheduled audio chunk has actually played."""
        utterance_id = str(utterance_id or "").strip()
        if not utterance_id:
            raise ApiError("utterance_id fehlt.")
        accepted = self.playback.audio_finished(utterance_id)
        return {"ok": True, "accepted": bool(accepted)}

    def set_settings(self, volume=None, speed=None) -> dict:
        with self._lock:
            if volume is not None:
                value = clamp(_as_float(volume, "Lautstärke"), 0.0, 1.0)
                self.settings.set("volume", value, save=False)
            if speed is not None:
                value = clamp(_as_float(speed, "Sprechtempo"), 0.5, 2.0)
                self.settings.set("speed", value, save=False)
                self.playback.set_speed(value)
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
        self._activation_previous = self.active_model_id if self.active_model_id != model_id else None
        self.active_model_id = model_id
        self.settings.set("active_model", model_id)
        self.error_message = ""
        self.verify_result = None
        self.paused = False
        self._loading_for_speak = False
        self.state = "loading"
        self.status_message = f"Lade Modell „{model['name']}“ … (einmalig, bitte warten)"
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

    def delete_model(self, model_id: str) -> dict:
        if not self.manager.has(model_id):
            raise ApiError("Unbekanntes Modell.", 404)
        with self._lock:
            if self.state != "idle":
                raise ApiError("Löschen ist während Wiedergabe oder Laden nicht möglich.", 409)
            if self.tasks.running_kind() is not None:
                raise ApiError("Bitte warten, bis Download oder Integritätsprüfung beendet sind.", 409)
            if not self.manager.status(model_id)["installed"]:
                raise ApiError("Das Modell ist nicht installiert.", 409)
            if model_id == self.active_model_id:
                raise ApiError("Das aktive Modell kann nicht gelöscht werden. Bitte zuerst ein anderes Modell aktivieren.", 409)
            model = self.manager.get(model_id)
            if self.playback.loaded_model_id() == model_id:
                self.playback.unload()
            try:
                self.manager.delete(model_id)
            except OSError as exc:
                raise ApiError(f"Modell konnte nicht gelöscht werden: {exc}", 500) from exc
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
