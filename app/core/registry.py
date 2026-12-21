"""Shared JSON registry load/save helper for saved clones and voice designs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable


def load_entries(path: Path, key: str, *, error_cls: type[Exception], accept: Callable[[dict], bool],
                 label: str) -> list[dict]:
    """Load entries; return [] only when the file does not exist yet."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise error_cls(f"{label} konnte nicht gelesen werden: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise error_cls(f"{label} ist beschädigt (ungültiges JSON): {exc}") from exc
    entries = raw.get(key) if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise error_cls(f"{label} hat ein ungültiges Format.")
    return [entry for entry in entries if isinstance(entry, dict) and accept(entry)]


def save_entries(path: Path, key: str, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({key: entries}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
