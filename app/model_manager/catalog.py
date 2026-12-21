"""Model catalog loading and validation (config/models.json)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _validate_file(entry: dict, where: str) -> None:
    for key in ("path", "url", "size", "sha256"):
        if key not in entry:
            raise ValueError(f"{where}: Dateieintrag ohne Feld '{key}'.")
    if not isinstance(entry["path"], str) or not entry["path"] or Path(entry["path"]).is_absolute() or ".." in Path(entry["path"]).parts:
        raise ValueError(f"{where}: ungültiger relativer Dateipfad: {entry['path']!r}")
    parsed = urlparse(str(entry["url"]))
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"{where}: Download-URL muss https sein: {entry['url']!r}")
    if int(entry["size"]) <= 0:
        raise ValueError(f"{where}: ungültige Dateigröße.")
    if not _SHA256_RE.match(str(entry["sha256"]).lower()):
        raise ValueError(f"{where}: ungültige SHA-256-Prüfsumme.")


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
        files = model["files"]
        if not isinstance(files, list) or not files:
            raise ValueError(f"Modell {model_id}: keine Dateien definiert.")
        for entry in files:
            _validate_file(entry, f"Modell {model_id}")
    return models
