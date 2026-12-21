"""Uploaded reference voices (voice cloning) stored inside the portable folder."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

from .paths import ROOT, VOICES_DIR, rel, resolve_relative

CLONES_DIR = VOICES_DIR / "qwen" / "clones"
CLONES_FILE = VOICES_DIR / "qwen" / "clones.json"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MIN_DURATION_SECONDS = 1.0
MAX_DURATION_SECONDS = 60.0
ALLOWED_EXTENSIONS = {".wav", ".flac", ".ogg"}

_LOCK = threading.RLock()


class CloneError(ValueError):
    """Validation or storage error with a user-facing German message."""


def _load_registry() -> list[dict]:
    try:
        raw = json.loads(CLONES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logging.warning("Stimmen-Registry konnte nicht gelesen werden: %s", exc)
        return []
    entries = raw.get("clones") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("id") and e.get("file")]


def _save_registry(entries: list[dict]) -> None:
    CLONES_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = CLONES_FILE.with_name(CLONES_FILE.name + ".tmp")
    temp.write_text(json.dumps({"clones": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, CLONES_FILE)


def list_clones() -> list[dict]:
    """Return clones whose audio file still exists (newest last)."""
    with _LOCK:
        result = []
        for entry in _load_registry():
            try:
                path = resolve_relative(str(entry["file"]))
            except ValueError:
                continue
            if path.is_file():
                item = dict(entry)
                item["abs_path"] = str(path)
                result.append(item)
        return result


def add_clone(name: str, transcript: str, filename: str, data: bytes) -> dict:
    import soundfile as sf  # bundled via realtimetts[qwen]; imported lazily

    display_name = str(name or "").strip()
    if not display_name:
        raise CloneError("Bitte einen Namen für die Referenzstimme angeben.")
    if len(display_name) > 40:
        raise CloneError("Der Name der Referenzstimme darf höchstens 40 Zeichen lang sein.")
    ref_text = str(transcript or "").strip()
    if len(ref_text) > 2000:
        raise CloneError("Das Transkript darf höchstens 2000 Zeichen lang sein.")
    if not data:
        raise CloneError("Die hochgeladene Audiodatei ist leer.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise CloneError("Die Audiodatei ist zu groß (erlaubt sind höchstens 25 MB).")
    ext = Path(str(filename or "")).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise CloneError("Nur WAV-, FLAC- und OGG-Audiodateien werden unterstützt (kein MP3).")

    with _LOCK:
        CLONES_DIR.mkdir(parents=True, exist_ok=True)
        entries = _load_registry()
        used = {e["id"] for e in entries}
        clone_id = "clone-" + secrets.token_hex(4)
        while clone_id in used:
            clone_id = "clone-" + secrets.token_hex(4)
        final_path = CLONES_DIR / f"{clone_id}{ext}"
        temp_path = CLONES_DIR / f".{clone_id}.upload"
        temp_path.write_bytes(data)
        try:
            info = sf.info(str(temp_path))
            if info.frames <= 0 or info.samplerate <= 0:
                raise CloneError("Die Audiodatei enthält keine gültigen Audiodaten.")
            if info.channels < 1 or info.channels > 2:
                raise CloneError("Bitte eine Mono- oder Stereo-Aufnahme verwenden.")
            duration = info.frames / float(info.samplerate)
            if duration < MIN_DURATION_SECONDS:
                raise CloneError("Die Referenzaufnahme ist zu kurz (mindestens 1 Sekunde nötig).")
            if duration > MAX_DURATION_SECONDS:
                raise CloneError("Die Referenzaufnahme ist zu lang (höchstens 60 Sekunden).")
            os.replace(temp_path, final_path)
        except CloneError:
            temp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001 - soundfile raises various types for bad audio
            temp_path.unlink(missing_ok=True)
            raise CloneError(f"Die Audiodatei konnte nicht gelesen werden: {exc}") from exc

        entry = {
            "id": clone_id,
            "name": display_name,
            "ref_text": ref_text,
            "file": rel(final_path),
            "original_name": Path(str(filename or "")).name[:120],
            "duration_s": round(duration, 2),
            "sample_rate": int(info.samplerate),
            "channels": int(info.channels),
            "speed": 1.0,
            "added": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        entries.append(entry)
        _save_registry(entries)
        logging.info("Referenzstimme %s (%s, %.1f s) gespeichert", clone_id, display_name, duration)
        item = dict(entry)
        item["abs_path"] = str(final_path)
        return item


def update_clone(clone_id: str, speed=None, name=None) -> dict:
    """Update the default speaking speed and/or display name of a reference voice."""
    with _LOCK:
        entries = _load_registry()
        target = next((e for e in entries if e.get("id") == clone_id), None)
        if target is None:
            raise CloneError("Diese Referenzstimme existiert nicht (mehr).")
        if name is not None:
            display_name = str(name).strip()
            if not display_name:
                raise CloneError("Bitte einen Namen für die Referenzstimme angeben.")
            if len(display_name) > 40:
                raise CloneError("Der Name der Referenzstimme darf höchstens 40 Zeichen lang sein.")
            target["name"] = display_name
        if speed is not None:
            try:
                value = float(speed)
            except (TypeError, ValueError):
                raise CloneError("Ungültiges Sprechtempo.") from None
            target["speed"] = round(max(0.5, min(2.0, value)), 2)
        _save_registry(entries)
        item = dict(target)
        try:
            item["abs_path"] = str(resolve_relative(str(target["file"])))
        except ValueError:
            item["abs_path"] = ""
        return item


def export_clone(clone_id: str) -> dict:
    """Portable JSON export of one cloned voice (metadata + base64 audio)."""
    with _LOCK:
        entries = _load_registry()
        target = next((e for e in entries if e.get("id") == clone_id), None)
        if target is None:
            raise CloneError("Diese Referenzstimme existiert nicht (mehr).")
        try:
            path = resolve_relative(str(target["file"]))
        except ValueError:
            raise CloneError("Die Audiodatei der Referenzstimme ist ungültig.") from None
        if not path.is_file():
            raise CloneError("Die Audiodatei der Referenzstimme fehlt.")
        data = path.read_bytes()
        if len(data) > MAX_UPLOAD_BYTES:
            raise CloneError("Die Audiodatei der Referenzstimme ist zu groß für den Export.")
        original = str(target.get("original_name") or path.name)
        if Path(original).suffix.lower() not in ALLOWED_EXTENSIONS:
            original = path.name
        return {
            "format": "realtts-clone",
            "version": 1,
            "name": str(target.get("name", "")),
            "ref_text": str(target.get("ref_text", "")),
            "speed": float(target.get("speed", 1.0)),
            "original_name": original,
            "duration_s": target.get("duration_s"),
            "sample_rate": target.get("sample_rate"),
            "channels": target.get("channels"),
            "sha256": hashlib.sha256(data).hexdigest(),
            "audio_base64": base64.b64encode(data).decode("ascii"),
        }


def import_clone(payload: dict) -> dict:
    """Import a previously exported cloned voice; creates a new clone entry."""
    if not isinstance(payload, dict):
        raise CloneError("Ungültige Stimmendatei (JSON-Objekt erwartet).")
    if str(payload.get("format", "")) != "realtts-clone":
        raise CloneError("Ungültige Stimmendatei (Format „realtts-clone“ erwartet).")
    try:
        version = int(payload.get("version", 1))
    except (TypeError, ValueError):
        version = 0
    if version != 1:
        raise CloneError("Nicht unterstützte Version der Stimmendatei.")
    audio_b64 = payload.get("audio_base64")
    if not isinstance(audio_b64, str) or not audio_b64.strip():
        raise CloneError("Die Stimmendatei enthält keine Audiodaten.")
    if len(audio_b64) > (MAX_UPLOAD_BYTES * 4 // 3) + 16:
        raise CloneError("Die Audiodatei ist zu groß (erlaubt sind höchstens 25 MB).")
    try:
        data = base64.b64decode(audio_b64, validate=True)
    except (binascii.Error, ValueError):
        raise CloneError("Die Audiodaten in der Stimmendatei konnten nicht dekodiert werden.") from None
    expected = str(payload.get("sha256") or "").strip().lower()
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise CloneError("Die Stimmendatei ist beschädigt (Prüfsumme stimmt nicht).")
    name = str(payload.get("name", ""))
    transcript = str(payload.get("ref_text", ""))
    filename = str(payload.get("original_name") or payload.get("filename") or "").strip()
    if not filename:
        filename = "reference.wav"
    if Path(filename).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise CloneError("Nur WAV-, FLAC- und OGG-Audiodateien werden unterstützt (kein MP3).")
    try:
        speed_value = round(max(0.5, min(2.0, float(payload.get("speed", 1.0)))), 2)
    except (TypeError, ValueError):
        raise CloneError("Ungültiges Sprechtempo in der Stimmendatei.") from None
    entry = add_clone(name, transcript, filename, data)
    try:
        updated = update_clone(entry["id"], speed=speed_value)
    except CloneError:
        try:
            delete_clone(entry["id"])
        except CloneError:
            pass
        raise
    logging.info("Referenzstimme %s aus Export importiert (%s)", updated["id"], updated.get("name", ""))
    return updated


def delete_clone(clone_id: str) -> None:
    with _LOCK:
        entries = _load_registry()
        target = next((e for e in entries if e.get("id") == clone_id), None)
        if target is None:
            raise CloneError("Diese Referenzstimme existiert nicht (mehr).")
        _save_registry([e for e in entries if e.get("id") != clone_id])
        try:
            resolve_relative(str(target["file"])).unlink(missing_ok=True)
        except (ValueError, OSError) as exc:
            logging.warning("Referenzdatei von %s konnte nicht gelöscht werden: %s", clone_id, exc)
        logging.info("Referenzstimme %s gelöscht", clone_id)


def public_clone(entry: dict) -> dict:
    """UI-friendly representation (no absolute host paths)."""
    return {
        "id": entry["id"],
        "name": entry["name"],
        "ref_text": entry.get("ref_text", ""),
        "duration_s": entry.get("duration_s"),
        "sample_rate": entry.get("sample_rate"),
        "channels": entry.get("channels"),
        "speed": float(entry.get("speed", 1.0)),
        "added": entry.get("added", ""),
    }
