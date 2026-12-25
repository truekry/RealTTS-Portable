"""Persistent audiobook job manifests (atomic JSON writes, one directory per job)."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from . import paths
from .util import is_link_path

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
RUNNING_STATES = frozenset({"queued", "generating", "exporting"})
_JOB_ID_RE = re.compile(r"^ab-[0-9a-f]{16}$")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_write_json(path: Path, payload) -> None:
    """Write JSON next to *path* and replace it atomically; never leaves partial content."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def valid_job_id(job_id) -> bool:
    return isinstance(job_id, str) and _JOB_ID_RE.fullmatch(job_id) is not None


class JobStore:
    """Stores one manifest.json (and source/intermediate files) per job under cache/audiobooks."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._root = Path(root) if root is not None else (Path(paths.CACHE_DIR) / "audiobooks")
        self._lock = threading.RLock()

    @property
    def root(self) -> Path:
        return self._root

    def job_dir(self, job_id: str) -> Path:
        if not valid_job_id(job_id):
            raise ValueError("Ungültige Auftrags-ID.")
        return self._root / job_id

    def create_job_dir(self, job_id: str) -> Path:
        directory = self.job_dir(job_id)
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            directory.mkdir(parents=False, exist_ok=False)
        return directory

    def manifest_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / MANIFEST_NAME

    def save(self, record: dict) -> None:
        job_id = record.get("id") if isinstance(record, dict) else None
        if not valid_job_id(job_id):
            raise ValueError("Ungültige Auftrags-ID.")
        with self._lock:
            directory = self.job_dir(job_id)
            if is_link_path(directory):
                raise OSError("Auftragsordner ist ungültig.")
            directory.mkdir(parents=True, exist_ok=True)
            atomic_write_json(directory / MANIFEST_NAME, record)

    def load_all(self) -> list[dict]:
        root = self._root
        if not root.is_dir() or is_link_path(root):
            return []
        records: list[dict] = []
        try:
            entries = list(root.iterdir())
        except OSError:
            return []
        for entry in entries:
            name = entry.name
            if not valid_job_id(name):
                continue
            try:
                if is_link_path(entry) or not entry.is_dir():
                    continue
                manifest = entry / MANIFEST_NAME
                if is_link_path(manifest) or not manifest.is_file():
                    continue
                raw = json.loads(manifest.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("id") != name:
                    logging.warning("Ungültiges Hörbuch-Manifest übersprungen: %s", name)
                    continue
                raw["id"] = name
                records.append(raw)
            except (OSError, ValueError) as exc:
                logging.warning("Hörbuch-Manifest nicht lesbar (%s: %s)", name, type(exc).__name__)
                continue
        records.sort(key=lambda item: (str(item.get("created_at", "")), str(item.get("id", ""))))
        return records
