"""User settings stored in config/settings.json inside the portable folder."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from .paths import SETTINGS_FILE
from .thermal import DEFAULT_TEMPERATURE_LIMIT, INVALID_ENABLED_MESSAGE, validate_temperature_limit
from .util import clamp

DEFAULTS: dict[str, Any] = {
    "active_model": None,
    "volume": 0.8,
    "speed": 1.0,
    "temperature_limit": DEFAULT_TEMPERATURE_LIMIT,
    "thermal_monitoring": True,
    "voice_by_model": {},
    "language_by_model": {},
    "instruct_by_model": {},
}


class Settings:
    def __init__(self, path=None) -> None:
        self._path = Path(path) if path is not None else SETTINGS_FILE
        self._data: dict[str, Any] = deepcopy(DEFAULTS)
        self._needs_recovery = False
        self.load()

    def load(self) -> None:
        self._needs_recovery = False
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self._needs_recovery = True
            logging.warning(
                "Einstellungen konnten nicht gelesen werden (%s); Standardwerte werden benutzt. "
                "Die vorhandene Datei wird vor dem ersten Schreiben gesichert.", exc,
            )
            return
        if not isinstance(raw, dict):
            self._needs_recovery = True
            logging.warning(
                "Einstellungen enthalten kein JSON-Objekt; Standardwerte werden benutzt. "
                "Die vorhandene Datei wird vor dem ersten Schreiben gesichert."
            )
            return
        for key, default in DEFAULTS.items():
            value = raw.get(key, deepcopy(default))
            if isinstance(default, dict):
                self._data[key] = value if isinstance(value, dict) else deepcopy(default)
            elif key == "active_model":
                self._data[key] = value if isinstance(value, str) or value is None else None
            elif key in ("volume", "speed"):
                low, high = (0.0, 1.0) if key == "volume" else (0.5, 2.0)
                try:
                    self._data[key] = clamp(value, low, high)
                except (TypeError, ValueError):
                    self._data[key] = deepcopy(default)
            elif key == "temperature_limit":
                try:
                    self._data[key] = validate_temperature_limit(value)
                except ValueError:
                    self._data[key] = deepcopy(default)
            elif key == "thermal_monitoring":
                self._data[key] = value if isinstance(value, bool) else deepcopy(default)
            else:
                self._data[key] = value

    def _backup_unreadable(self) -> Path | None:
        """Copy the unreadable existing file aside before it can be replaced."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = self._path.with_name(f"{self._path.name}.corrupt-{stamp}")
        counter = 1
        while backup.exists():
            backup = self._path.with_name(f"{self._path.name}.corrupt-{stamp}-{counter}")
            counter += 1
        try:
            shutil.copy2(self._path, backup)
        except FileNotFoundError:
            if not os.path.lexists(self._path):
                return None
            raise
        except OSError:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return backup

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._needs_recovery:
            try:
                backup = self._backup_unreadable()
            except OSError as exc:
                logging.error(
                    "Unlesbare Einstellungen konnten nicht gesichert werden (%s); "
                    "die vorhandene Datei wird nicht überschrieben.", exc,
                )
                raise
            if backup is not None:
                logging.warning("Unlesbare Einstellungen wurden vor dem Überschreiben nach %s gesichert.", backup)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)
        self._needs_recovery = False

    def get(self, key: str) -> Any:
        return self._data.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any, *, save: bool = True) -> None:
        if key == "volume":
            value = clamp(value, 0.0, 1.0)
        elif key == "speed":
            value = clamp(value, 0.5, 2.0)
        elif key == "temperature_limit":
            value = validate_temperature_limit(value)
        elif key == "thermal_monitoring":
            if not isinstance(value, bool):
                raise ValueError(INVALID_ENABLED_MESSAGE)
        self._data[key] = value
        if save:
            self.save()

    def selected_voice(self, model_id: str) -> str | None:
        return self.get("voice_by_model").get(model_id)

    def remember_selection(self, model_id: str, voice_id: str | None, instruct: str | None = None,
                           *, save: bool = True) -> bool:
        voices = dict(self.get("voice_by_model"))
        changed = False
        if voice_id and voices.get(model_id) != voice_id:
            voices[model_id] = voice_id
            changed = True
        instructs = dict(self.get("instruct_by_model"))
        if instruct is not None and instructs.get(model_id, "") != instruct:
            instructs[model_id] = instruct
            changed = True
        if not changed:
            return False
        self._data["voice_by_model"] = voices
        self._data["instruct_by_model"] = instructs
        if save:
            self.save()
        return True
