"""Portable paths. Every read and write of user data stays inside the portable folder."""

from __future__ import annotations

import os
from pathlib import Path

# app/core/paths.py -> parents[2] == RealTTS-Portable/
ROOT = Path(__file__).resolve().parents[2]

APP_DIR = ROOT / "app"
MODELS_DIR = ROOT / "models"
VOICES_DIR = ROOT / "voices"
CONFIG_DIR = ROOT / "config"
CACHE_DIR = ROOT / "cache"
LOGS_DIR = ROOT / "logs"

CATALOG_FILE = CONFIG_DIR / "models.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
CONFIG_YAML_FILE = CONFIG_DIR / "config.yaml"
ACCESS_TOKEN_FILE = CONFIG_DIR / "access_token.txt"
LOG_FILE = LOGS_DIR / "app.log"
METRICS_FILE = LOGS_DIR / "metrics.jsonl"

RUNTIME_DIRS = (MODELS_DIR, VOICES_DIR, CONFIG_DIR, CACHE_DIR, LOGS_DIR)


def ensure_dirs() -> None:
    for directory in RUNTIME_DIRS:
        directory.mkdir(parents=True, exist_ok=True)


def resolve_relative(relative: str) -> Path:
    """Resolve a catalog path and refuse anything that would leave the portable folder."""
    candidate = (ROOT / relative).resolve()
    root = ROOT.resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"Pfad verlässt den Portable-Ordner: {relative}")
    return candidate


def rel(path: Path) -> str:
    return Path(os.path.relpath(path.resolve(), ROOT.resolve())).as_posix()
