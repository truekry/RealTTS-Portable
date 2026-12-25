"""Host-side store for published audiobook outputs (<title>.zip and <title>.m4b).

Kept separate from cache/prepared_files so Read-WAVs stay untouched and intermediate
or chapter WAVs never appear in the Files list.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from . import paths
from .util import is_link_path

INDEX_NAME = "index.json"
INDEX_VERSION = 1
ID_PREFIX = "book-"
_ID_RE = re.compile(r"^book-[0-9a-f]{16}$")
_SAFE_FILENAME_RE = re.compile(r'^[^<>:"/\\|?*\x00-\x1f\x7f]{1,120}\.(?:zip|m4b)$')
_TEMP_RE = re.compile(r"^\.(?:export-|[^/\\]+\.tmp$)")
_FORMAT_EXTENSIONS = {"wav_zip": ".zip", "m4b": ".m4b"}
_MIME_TYPES = {"wav_zip": "application/zip", "m4b": "audio/mp4"}
_FORMAT_ALIASES = {"zip": "wav_zip", "wav": "wav_zip", "wav-zip": "wav_zip",
                   "wav_zip": "wav_zip", "m4b": "m4b"}
PUBLIC_FIELDS = (
    "id", "filename", "title", "preview", "author", "created_at", "duration_seconds",
    "size_bytes", "sample_rate", "format", "mime_type", "playable",
)


class AudiobookFileIndexError(RuntimeError):
    """The audiobook file index is unreadable or corrupt."""


def output_dir() -> Path:
    """Directory the export pipeline must pass as output_dir to export_book()."""
    return Path(paths.CACHE_DIR) / "audiobook_files"


def _atomic_write(path: Path, data: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _entry_values(entry: dict) -> dict:
    fmt = entry.get("format") if entry.get("format") in _FORMAT_EXTENSIONS else "wav_zip"
    return {
        "id": entry["id"],
        "filename": entry["filename"],
        "title": entry.get("title", ""),
        "preview": entry.get("preview", ""),
        "author": entry.get("author", ""),
        "created_at": entry.get("created_at", ""),
        "duration_seconds": float(entry.get("duration_seconds", 0.0)),
        "size_bytes": int(entry.get("size_bytes", 0)),
        "sample_rate": int(entry.get("sample_rate", 0)),
        "format": fmt,
        "mime_type": _MIME_TYPES[fmt],
        "playable": fmt == "m4b",
    }


class AudiobookFileStore:
    """Index of finished audiobook outputs below cache/audiobook_files."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._root = Path(root) if root is not None else None
        self._lock = threading.RLock()
        with self._lock:
            self._remove_stale_temp_files()

    @property
    def base_dir(self) -> Path:
        return self._root if self._root is not None else output_dir()

    @property
    def _index_path(self) -> Path:
        return self.base_dir / INDEX_NAME

    def _remove_stale_temp_files(self) -> None:
        base = self.base_dir
        if is_link_path(base):
            return
        try:
            entries = list(base.iterdir())
        except OSError:
            return
        for entry in entries:
            if not _TEMP_RE.match(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                entry.unlink()
            except OSError:
                pass

    def _load_entries(self) -> list[dict]:
        base = self.base_dir
        index_path = self._index_path
        if is_link_path(base) or is_link_path(index_path):
            raise AudiobookFileIndexError("Der Index der Hörbuchdateien ist ungültig.")
        try:
            raw_text = index_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise AudiobookFileIndexError(
                "Der Index der Hörbuchdateien konnte nicht gelesen werden."
            ) from exc
        try:
            raw = json.loads(raw_text)
        except ValueError as exc:
            raise AudiobookFileIndexError("Der Index der Hörbuchdateien ist beschädigt.") from exc
        files = raw.get("files") if isinstance(raw, dict) else None
        if not isinstance(files, list):
            raise AudiobookFileIndexError("Der Index der Hörbuchdateien ist beschädigt.")
        entries: list[dict] = []
        seen: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                raise AudiobookFileIndexError("Der Index der Hörbuchdateien ist beschädigt.")
            file_id = item.get("id")
            filename = item.get("filename")
            fmt = item.get("format")
            if (
                not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id)
                or file_id in seen
                or not isinstance(filename, str) or not _SAFE_FILENAME_RE.fullmatch(filename)
                or filename.casefold() in seen
                or fmt not in _FORMAT_EXTENSIONS
                or not filename.lower().endswith(_FORMAT_EXTENSIONS[fmt])
            ):
                raise AudiobookFileIndexError("Der Index der Hörbuchdateien ist beschädigt.")
            seen.add(file_id)
            seen.add(filename.casefold())
            entries.append({
                "id": file_id,
                "filename": filename,
                "title": item.get("title") if isinstance(item.get("title"), str) else "",
                "preview": item.get("preview") if isinstance(item.get("preview"), str) else "",
                "author": item.get("author") if isinstance(item.get("author"), str) else "",
                "created_at": item.get("created_at") if isinstance(item.get("created_at"), str) else "",
                "duration_seconds": item.get("duration_seconds")
                if isinstance(item.get("duration_seconds"), (int, float))
                and not isinstance(item.get("duration_seconds"), bool) else 0.0,
                "size_bytes": item.get("size_bytes")
                if isinstance(item.get("size_bytes"), int)
                and not isinstance(item.get("size_bytes"), bool) else 0,
                "sample_rate": item.get("sample_rate")
                if isinstance(item.get("sample_rate"), int)
                and not isinstance(item.get("sample_rate"), bool) else 0,
                "format": fmt,
            })
        return entries

    def _write_index(self, entries: list[dict]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": INDEX_VERSION, "files": entries}, ensure_ascii=False, indent=2,
        )
        _atomic_write(self._index_path, payload.encode("utf-8"))

    def list(self) -> list[dict]:
        with self._lock:
            entries = self._load_entries()
        return [
            {key: _entry_values(entry)[key] for key in PUBLIC_FIELDS}
            for entry in reversed(entries)
        ]

    def _resolve_path(self, filename: str) -> Path | None:
        base = self.base_dir.resolve()
        candidate = self.base_dir / filename
        try:
            if is_link_path(self.base_dir) or is_link_path(candidate):
                return None
            if candidate.resolve().parent != base:
                return None
        except OSError:
            return None
        return candidate

    def resolve(self, file_id) -> dict | None:
        if not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id):
            raise ValueError("Ungültige Datei-ID.")
        with self._lock:
            entries = self._load_entries()
        entry = next((item for item in entries if item["id"] == file_id), None)
        if entry is None:
            return None
        path = self._resolve_path(entry["filename"])
        if path is None:
            return None
        try:
            if not path.is_file():
                return None
            size_bytes = path.stat().st_size
        except OSError:
            return None
        info = _entry_values(entry)
        info["path"] = path
        info["size_bytes"] = size_bytes
        return info

    def register(self, path, *, title, author="", format="wav_zip",
                 duration_seconds=0.0) -> dict:
        source = Path(path)
        canonical = _FORMAT_ALIASES.get(str(format).strip().lower())
        if canonical is None:
            raise ValueError("Unbekanntes Ausgabeformat.")
        if is_link_path(self.base_dir) or is_link_path(source):
            raise ValueError("Ungültiger Speicherort.")
        base = self.base_dir.resolve()
        try:
            if not source.is_file() or source.resolve().parent != base:
                raise ValueError("Die Datei muss im Hörbuch-Ausgabeverzeichnis liegen.")
        except OSError:
            raise ValueError("Die Datei muss im Hörbuch-Ausgabeverzeichnis liegen.") from None
        filename = source.name
        if (not _SAFE_FILENAME_RE.fullmatch(filename)
                or not filename.lower().endswith(_FORMAT_EXTENSIONS[canonical])):
            raise ValueError("Ungültiger Dateiname für die Dateiliste.")
        clean_title = " ".join(str(title).split()) if title is not None else ""
        if not clean_title:
            clean_title = Path(filename).stem
        clean_author = " ".join(str(author).split()) if author is not None else ""
        try:
            duration = float(duration_seconds)
        except (TypeError, ValueError):
            duration = 0.0
        if not math.isfinite(duration) or duration < 0:
            duration = 0.0
        with self._lock:
            entries = self._load_entries()
            if any(entry["filename"].casefold() == filename.casefold() for entry in entries):
                raise ValueError("Diese Datei ist bereits in der Dateiliste.")
            existing = {entry["id"] for entry in entries}
            while True:
                file_id = ID_PREFIX + secrets.token_hex(8)
                if file_id not in existing:
                    break
            entry = {
                "id": file_id,
                "filename": filename,
                "title": clean_title,
                "preview": f"Hörbuch · {clean_author}" if clean_author else "Hörbuch",
                "author": clean_author,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "duration_seconds": duration,
                "size_bytes": source.stat().st_size,
                "sample_rate": 0,
                "format": canonical,
            }
            self._write_index(entries + [entry])
            return {key: _entry_values(entry)[key] for key in PUBLIC_FIELDS}

    def delete(self, file_id) -> bool:
        if not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id):
            raise ValueError("Ungültige Datei-ID.")
        with self._lock:
            entries = self._load_entries()
            entry = next((item for item in entries if item["id"] == file_id), None)
            path = self._resolve_path(entry["filename"]) if entry is not None else None
            existed = path is not None and path.is_file()
            if entry is None and not existed:
                return False
            temp_path: Path | None = None
            if existed:
                temp_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
                try:
                    os.replace(path, temp_path)
                except FileNotFoundError:
                    temp_path = None
                except OSError:
                    raise
            remaining = [item for item in entries if entry is None or item["id"] != file_id]
            if entry is not None:
                try:
                    self._write_index(remaining)
                except BaseException:
                    if temp_path is not None:
                        try:
                            os.replace(temp_path, path)
                        except OSError:
                            pass
                    raise
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            return True
