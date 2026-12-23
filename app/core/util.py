"""Small shared helpers for the UI and backend modules."""

from __future__ import annotations

import os
import re

_WAV_FILENAME_RE = re.compile(r"^[0-9A-Za-z_-]{1,120}\.wav$")


def exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name.isascii() and name.isidentifier() else "Exception"


def is_safe_wav_filename(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 120
        and _WAV_FILENAME_RE.fullmatch(value) is not None
    )


def safe_wav_filename(value: object, fallback: str) -> str:
    return value if is_safe_wav_filename(value) else fallback


def is_link_path(path) -> bool:
    """Return True for symlinks and junctions; unreadable paths fail closed."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if is_junction is not None:
            return bool(is_junction(path))
        method = getattr(path, "is_junction", None)
        return bool(method()) if callable(method) else False
    except OSError:
        return True


def format_bytes(count: float) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f}".replace(".", ",") + f" {unit}"
        value /= 1024.0
    return f"{value:.2f} TB"


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def format_seconds(seconds: float) -> str:
    value = float(seconds)
    if value < 1.0:
        return f"{int(round(value * 1000))} ms"
    return f"{value:.2f}".replace(".", ",") + " s"
