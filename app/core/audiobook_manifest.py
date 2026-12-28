"""Persistent audiobook job manifests (atomic JSON writes, one directory per job)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import paths
from .util import exception_type, is_link_path

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
RUNNING_STATES = frozenset({"queued", "generating", "exporting"})
_STATES = frozenset({
    "imported", "queued", "generating", "exporting", "stopping",
    "paused", "stopped", "error", "done", "cancelled",
})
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


def _is_int(value) -> bool:
    return type(value) is int


def _is_number(value) -> bool:
    return type(value) in (int, float)


def _safe_name(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 200 and value not in (".", "..")
            and not any(ch in value for ch in "/\\:\x00"))


def _reject_constant(_value):
    raise ValueError("Ungültiger JSON-Wert.")


def _valid_settings(settings, state, titles: list) -> bool:
    if settings is None:
        return state in ("imported", "cancelled")
    if state == "imported" or not isinstance(settings, dict):
        return False
    chapters = settings.get("chapters")
    return (
        isinstance(chapters, list) and bool(chapters)
        and all(_is_int(index) and 0 <= index < len(titles) for index in chapters)
        and settings.get("format") in ("wav_zip", "m4b")
    )


def _valid_manifest(raw, job_id: str) -> bool:
    """Check the concrete manifest v1 schema; damaged/incomplete data is ignored, never deleted."""
    if not isinstance(raw, dict):
        return False
    state, source = raw.get("state"), raw.get("source")
    settings, output = raw.get("settings"), raw.get("output")
    titles, chars = raw.get("chapter_titles"), raw.get("chapter_chars")
    empty, progress = raw.get("empty_chapters"), raw.get("progress")
    delete_requested = raw.get("delete_requested", False)
    return (
        _is_int(raw.get("version")) and raw["version"] == MANIFEST_VERSION
        and raw.get("id") == job_id and isinstance(raw.get("updated_at"), str)
        and state in _STATES
        and all(isinstance(raw.get(k), str)
                for k in ("title", "author", "error", "pause_reason", "resume_state"))
        and isinstance(titles, list) and bool(titles) and all(type(t) is str for t in titles)
        and isinstance(chars, list) and len(chars) == len(titles)
        and all(_is_int(c) and c >= 0 for c in chars)
        and isinstance(empty, list) and all(_is_int(i) and 0 <= i < len(titles) for i in empty)
        and isinstance(progress, dict)
        and all(_is_int(progress.get(k)) for k in ("chapter", "segment", "segments"))
        and progress["chapter"] >= -1 and progress["segment"] >= 0 and progress["segments"] >= 0
        and isinstance(source, dict) and source.get("file") == "source.epub"
        and isinstance(source.get("filename"), str) and isinstance(source.get("sha256"), str)
        and _is_int(source.get("size")) and source["size"] >= 0
        and _valid_settings(settings, state, titles)
        and isinstance(raw.get("segments"), dict) and isinstance(raw.get("chapter_files"), dict)
        and (output is None or (isinstance(output, dict)
             and ("filename" not in output or _safe_name(output["filename"]))))
        and _is_number(raw.get("duration_seconds")) and raw["duration_seconds"] >= 0
        and _is_int(raw.get("retry_count")) and raw["retry_count"] >= 0
        and isinstance(delete_requested, bool)
        and (not delete_requested or state == "cancelled")
    )


def _created_timestamp(value) -> float | None:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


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
            if is_link_path(self._root):
                raise OSError("Auftragsordner ist ungültig.")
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
            if is_link_path(self._root) or is_link_path(directory):
                raise OSError("Auftragsordner ist ungültig.")
            directory.mkdir(parents=True, exist_ok=True)
            atomic_write_json(directory / MANIFEST_NAME, record)

    def discard(self, job_id: str) -> bool:
        """Best-effort removal of one job folder; True when nothing remains."""
        job_id = str(job_id)
        if not valid_job_id(job_id):
            return False
        directory = self._root / job_id
        try:
            if is_link_path(self._root) or is_link_path(directory):
                return False
            if not directory.exists():
                return True
            if not directory.is_dir():
                return False
            shutil.rmtree(directory, ignore_errors=True)
            if directory.exists():
                logging.warning("Hörbuch-Auftragsordner bleibt gesperrt: %s", job_id)
                return False
        except OSError as exc:
            logging.warning(
                "Hörbuch-Auftragsordner nicht entfernbar (%s, %s)",
                job_id, exception_type(exc),
            )
            return False
        return True

    def load_all(self) -> list[dict]:
        """Load valid stored manifests in created_at order; never starts jobs.

        Interrupted jobs become stopped, old cancelled jobs with retained audio become
        stopped when configured, done/deleted leftovers are removed; invalid, foreign or
        unclear folders are left untouched.
        """
        with self._lock:
            root = self._root
            if is_link_path(root) or not root.is_dir():
                return []
            try:
                entries = list(root.iterdir())
            except OSError as exc:
                logging.warning("Hörbuch-Auftragsordner nicht lesbar (%s)", exception_type(exc))
                return []
            loaded: list[tuple[float, str, dict]] = []
            for entry in entries:
                if not valid_job_id(entry.name):
                    continue
                try:
                    result = self._load_job(entry)
                except Exception as exc:  # noqa: BLE001 - one broken job must not break startup
                    logging.warning(
                        "Hörbuch-Auftrag %s übersprungen (%s)", entry.name, exception_type(exc)
                    )
                    continue
                if result is not None:
                    loaded.append(result)
            loaded.sort(key=lambda item: (item[0], item[1]))
            return [record for _created, _job_id, record in loaded]

    def _load_job(self, directory: Path) -> tuple[float, str, dict] | None:
        job_id = directory.name
        manifest = directory / MANIFEST_NAME
        if (is_link_path(directory) or not directory.is_dir()
                or is_link_path(manifest) or not manifest.is_file()):
            return None
        try:
            if manifest.resolve().parent != directory.resolve():
                return None
            raw = json.loads(
                manifest.read_text(encoding="utf-8"), parse_constant=_reject_constant
            )
        except (OSError, UnicodeError, RuntimeError, ValueError, RecursionError):
            return None
        if not _valid_manifest(raw, job_id):
            return None
        created = _created_timestamp(raw.get("created_at"))
        if created is None:
            return None
        raw["delete_requested"] = raw.get("delete_requested", False)
        state = raw["state"]
        if state == "done" or raw["delete_requested"]:
            self.discard_terminal(raw)
            return None
        if state == "cancelled":
            retained = self._retained_data(directory, raw)
            if retained is None:
                return None
            if retained:
                if not isinstance(raw.get("settings"), dict):
                    return None
                raw["state"] = "stopped"
            else:
                self.discard_terminal(raw)
                return None
        if raw["state"] in RUNNING_STATES or raw["state"] == "stopping":
            raw["state"] = "stopped"
        if raw["state"] == "stopped":
            raw["pause_reason"] = ""
            raw["resume_state"] = ""
        return (created, job_id, raw)

    def discard_terminal(self, record: dict) -> None:
        """Remove a finished/deleted job folder; restore its delete marker if rmtree was partial."""
        job_id = record.get("id") if isinstance(record, dict) else None
        if not valid_job_id(job_id):
            return
        try:
            if self.discard(job_id):
                return
            directory = self._root / job_id
            if (directory.is_dir() and not is_link_path(directory)
                    and not (directory / MANIFEST_NAME).exists()):
                # Keep the delete marker for the next start when rmtree left locked files.
                self.save(record)
        except Exception as exc:  # noqa: BLE001 - cleanup failures must never block the caller
            logging.warning("Hörbuch-Löschmarkierung nicht wiederherstellbar (%s, %s)",
                            job_id, exception_type(exc))

    @staticmethod
    def _retained_data(directory: Path, record: dict) -> bool | None:
        """True/False for retained chunks; None when the folder content is unclear."""
        if record.get("segments") or record.get("chapter_files"):
            return True
        for name in ("segments", "chapters"):
            base = directory / name
            try:
                info = os.lstat(base)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            if not stat.S_ISDIR(info.st_mode) or is_link_path(base):
                return None
            failed = found = False

            def on_error(_exc) -> None:
                nonlocal failed
                failed = True

            for current, dirs, files in os.walk(base, onerror=on_error, followlinks=False):
                if any(is_link_path(Path(current) / item) for item in (*dirs, *files)):
                    return None
                found = found or any(item.lower().endswith(".wav") for item in files)
            if failed:
                return None
            if found:
                return True
        return False
