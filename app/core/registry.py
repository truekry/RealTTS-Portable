"""Shared JSON registry load/save helper for saved clones and voice designs."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Callable

MAX_NAME_CHARS = 40
MIN_SPEED = 0.5
MAX_SPEED = 2.0


def validate_name(name: str, *, error_cls: type[Exception], empty_message: str,
                  too_long_message: str, max_chars: int = MAX_NAME_CHARS) -> str:
    display_name = str(name or "").strip()
    if not display_name:
        raise error_cls(empty_message)
    if len(display_name) > max_chars:
        raise error_cls(too_long_message)
    return display_name


def validate_speed(speed, *, error_cls: type[Exception],
                   error_message: str = "Ungültiges Sprechtempo.") -> float:
    try:
        value = float(speed)
    except (TypeError, ValueError):
        raise error_cls(error_message) from None
    return round(max(MIN_SPEED, min(MAX_SPEED, value)), 2)


def safe_speed(speed, *, default: float = 1.0) -> float:
    """Clamp a stored speed; non-numeric/boolean/non-finite values use the default."""
    if isinstance(speed, bool):
        return default
    try:
        value = float(speed)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return round(max(MIN_SPEED, min(MAX_SPEED, value)), 2)


def load_entries(path: Path, key: str, *, error_cls: type[Exception], accept: Callable[[dict], bool],
                 label: str) -> list[dict]:
    """Load entries; return [] only when the file does not exist yet."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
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
