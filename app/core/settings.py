"""User settings stored in config/settings.json inside the portable folder."""

from __future__ import annotations

import json
import logging
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

from .paths import SETTINGS_FILE
from .util import clamp

DEFAULTS: dict[str, Any] = {
    "active_model": None,
    "volume": 0.8,
    "speed": 1.0,
    "voice_by_model": {},
    "language_by_model": {},
    "instruct_by_model": {},
}


class Settings:
    def __init__(self, path=None) -> None:
        self._path = Path(path) if path is not None else SETTINGS_FILE
        self._data: dict[str, Any] = deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logging.warning("Einstellungen konnten nicht gelesen werden (%s); Standardwerte werden benutzt.", exc)
            return
        if not isinstance(raw, dict):
            return
        for key, default in DEFAULTS.items():
            value = raw.get(key, deepcopy(default))
            if isinstance(default, dict):
                self._data[key] = value if isinstance(value, dict) else deepcopy(default)
            elif key in ("volume", "speed"):
                low, high = (0.0, 1.0) if key == "volume" else (0.5, 2.0)
                try:
                    self._data[key] = clamp(value, low, high)
                except (TypeError, ValueError):
                    self._data[key] = deepcopy(default)
            else:
                self._data[key] = value

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def get(self, key: str) -> Any:
        return self._data.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any, *, save: bool = True) -> None:
        if key == "volume":
            value = clamp(value, 0.0, 1.0)
        elif key == "speed":
            value = clamp(value, 0.5, 2.0)
        self._data[key] = value
        if save:
            self.save()

    def selected_voice(self, model_id: str) -> str | None:
        return self.get("voice_by_model").get(model_id)

    def remember_selection(self, model_id: str, voice_id: str | None, instruct: str | None = None) -> None:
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
            return
        self._data["voice_by_model"] = voices
        self._data["instruct_by_model"] = instructs
        self.save()
