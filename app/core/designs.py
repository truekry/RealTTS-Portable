"""Saved voice designs (Qwen3-TTS 1.7B VoiceDesign) stored in the portable folder.

Each entry is a named voice description (instruction). Applying it fills the voice description
field, which is persisted per model in settings and sent to QwenEngine as ``instruct``.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time

from .paths import VOICES_DIR

DESIGNS_FILE = VOICES_DIR / "qwen" / "designs.json"
MAX_NAME_CHARS = 40
MAX_INSTRUCTION_CHARS = 600

_LOCK = threading.RLock()


class DesignError(ValueError):
    """Validation or storage error with a user-facing German message."""


def _load_registry() -> list[dict]:
    try:
        raw = json.loads(DESIGNS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logging.warning("Gespeicherte Stimmen konnten nicht gelesen werden: %s", exc)
        return []
    entries = raw.get("designs") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("id") and e.get("instruction")]


def _save_registry(entries: list[dict]) -> None:
    DESIGNS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = DESIGNS_FILE.with_name(DESIGNS_FILE.name + ".tmp")
    temp.write_text(json.dumps({"designs": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, DESIGNS_FILE)


def list_designs() -> list[dict]:
    with _LOCK:
        return [dict(e) for e in _load_registry()]


def add_design(name: str, instruction: str, speed=1.0, engine: str = "qwen") -> dict:
    display_name = str(name or "").strip()
    text = str(instruction or "").strip()
    if not display_name:
        raise DesignError("Bitte einen Namen für die gespeicherte Stimme angeben.")
    if len(display_name) > MAX_NAME_CHARS:
        raise DesignError(f"Der Name darf höchstens {MAX_NAME_CHARS} Zeichen lang sein.")
    if not text:
        raise DesignError("Bitte zuerst eine Stimmbeschreibung eingeben, bevor du sie speicherst.")
    if len(text) > MAX_INSTRUCTION_CHARS:
        raise DesignError(f"Die Stimmbeschreibung darf höchstens {MAX_INSTRUCTION_CHARS} Zeichen lang sein.")
    with _LOCK:
        entries = _load_registry()
        engine_value = str(engine or "qwen")
        if any(str(e.get("name", "")).strip().lower() == display_name.lower()
               and str(e.get("engine") or "qwen") == engine_value for e in entries):
            raise DesignError("Eine gespeicherte Stimme mit diesem Namen existiert bereits.")
        used = {e["id"] for e in entries}
        design_id = "design-" + secrets.token_hex(4)
        while design_id in used:
            design_id = "design-" + secrets.token_hex(4)
        try:
            speed_value = round(max(0.5, min(2.0, float(speed))), 2)
        except (TypeError, ValueError):
            raise DesignError("Ungültiges Sprechtempo.") from None
        entry = {
            "id": design_id,
            "name": display_name,
            "instruction": text,
            "speed": speed_value,
            "engine": str(engine or "qwen"),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        entries.append(entry)
        _save_registry(entries)
        logging.info("Stimmdesign %s (%s) gespeichert", design_id, display_name)
        return dict(entry)


def update_design(design_id: str, speed=None, name=None, instruction=None) -> dict:
    with _LOCK:
        entries = _load_registry()
        target = next((e for e in entries if e.get("id") == design_id), None)
        if target is None:
            raise DesignError("Diese gespeicherte Stimme existiert nicht (mehr).")
        if name is not None:
            display_name = str(name).strip()
            if not display_name:
                raise DesignError("Bitte einen Namen für die gespeicherte Stimme angeben.")
            if len(display_name) > MAX_NAME_CHARS:
                raise DesignError(f"Der Name darf höchstens {MAX_NAME_CHARS} Zeichen lang sein.")
            engine_value = str(target.get("engine") or "qwen")
            if any(str(e.get("name", "")).strip().lower() == display_name.lower()
                   and str(e.get("engine") or "qwen") == engine_value
                   and e.get("id") != design_id for e in entries):
                raise DesignError("Eine gespeicherte Stimme mit diesem Namen existiert bereits.")
            target["name"] = display_name
        if instruction is not None:
            text = str(instruction).strip()
            if not text:
                raise DesignError("Bitte zuerst eine Stimmbeschreibung eingeben, bevor du sie speicherst.")
            if len(text) > MAX_INSTRUCTION_CHARS:
                raise DesignError(f"Die Stimmbeschreibung darf höchstens {MAX_INSTRUCTION_CHARS} Zeichen lang sein.")
            target["instruction"] = text
        if speed is not None:
            try:
                target["speed"] = round(max(0.5, min(2.0, float(speed))), 2)
            except (TypeError, ValueError):
                raise DesignError("Ungültiges Sprechtempo.") from None
        _save_registry(entries)
        return dict(target)


def delete_design(design_id: str) -> None:
    with _LOCK:
        entries = _load_registry()
        if not any(e.get("id") == design_id for e in entries):
            raise DesignError("Diese gespeicherte Stimme existiert nicht (mehr).")
        _save_registry([e for e in entries if e.get("id") != design_id])
        logging.info("Stimmdesign %s gelöscht", design_id)


def public_design(entry: dict) -> dict:
    return {
        "id": entry["id"],
        "name": entry.get("name", ""),
        "instruction": entry.get("instruction", ""),
        "speed": float(entry.get("speed", 1.0)),
        "engine": str(entry.get("engine") or "qwen"),
        "created": entry.get("created", ""),
    }
