"""Small formatting helpers for the UI."""

from __future__ import annotations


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
