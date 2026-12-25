"""Model catalog loading and validation (config/models.json)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CATEGORIES = ("tts", "other")


def _validate_relative_path(value: object, where: str, label: str) -> None:
    if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError(f"{where}: ungültiger relativer {label}: {value!r}")


def _validate_hash_size(size: object, sha256: object, where: str) -> None:
    if isinstance(size, bool):
        raise ValueError(f"{where}: ungültige Dateigröße.")
    try:
        size_value = int(size)
    except (TypeError, ValueError):
        raise ValueError(f"{where}: ungültige Dateigröße.") from None
    if size_value <= 0:
        raise ValueError(f"{where}: ungültige Dateigröße.")
    if not _SHA256_RE.match(str(sha256).lower()):
        raise ValueError(f"{where}: ungültige SHA-256-Prüfsumme.")


def _validate_extract_entry(entry: object, where: str) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: ungültiger Archiv-Eintrag.")
    for key in ("member", "path", "size", "sha256"):
        if key not in entry:
            raise ValueError(f"{where}: Archiv-Eintrag ohne Feld '{key}'.")
    member = entry["member"]
    if (
        not isinstance(member, str) or not member or member.startswith("/")
        or "\\" in member or ":" in member
    ):
        raise ValueError(f"{where}: ungültiger Archiv-Member: {member!r}")
    if any(part in ("", ".", "..") for part in member.split("/")):
        raise ValueError(f"{where}: unsicherer Archiv-Member: {member!r}")
    _validate_relative_path(entry["path"], where, "Zielpfad")
    _validate_hash_size(entry["size"], entry["sha256"], where)


def _validate_file(entry: dict, where: str) -> None:
    for key in ("path", "url", "size", "sha256"):
        if key not in entry:
            raise ValueError(f"{where}: Dateieintrag ohne Feld '{key}'.")
    _validate_relative_path(entry["path"], where, "Dateipfad")
    parsed = urlparse(str(entry["url"]))
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"{where}: Download-URL muss https sein: {entry['url']!r}")
    _validate_hash_size(entry["size"], entry["sha256"], where)
    if "extract" in entry:
        extract = entry["extract"]
        if not isinstance(extract, list) or not extract:
            raise ValueError(f"{where}: 'extract' muss eine nicht leere Liste sein.")
        targets = set()
        for item in extract:
            _validate_extract_entry(item, where)
            if item["path"] == entry["path"] or item["path"] in targets:
                raise ValueError(f"{where}: doppelter Extraktionszielpfad: {item['path']!r}")
            targets.add(item["path"])


def load_catalog(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Modellkatalog fehlt: {path}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"Modellkatalog konnte nicht gelesen werden: {exc}") from exc
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list) or not models:
        raise ValueError("Modellkatalog enthält keine Modelle.")
    seen: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            raise ValueError("Modellkatalog enthält einen ungültigen Eintrag.")
        model_id = model.get("id")
        if not model_id or model_id in seen:
            raise ValueError(f"Modell-ID fehlt oder ist doppelt: {model_id!r}")
        seen.add(model_id)
        for key in ("engine", "name", "languages", "files"):
            if key not in model:
                raise ValueError(f"Modell {model_id}: Pflichtfeld '{key}' fehlt.")
        category = model.get("category", "tts")
        if category not in _CATEGORIES:
            raise ValueError(f"Modell {model_id}: ungültige Kategorie: {category!r}")
        model["category"] = category
        files = model["files"]
        if not isinstance(files, list) or not files:
            raise ValueError(f"Modell {model_id}: keine Dateien definiert.")
        for entry in files:
            if not isinstance(entry, dict):
                raise ValueError(f"Modell {model_id}: ungültiger Dateieintrag.")
            _validate_file(entry, f"Modell {model_id}")
    return models
