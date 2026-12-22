"""Persistent prepared WAV files (one complete mono s16le file per prepared chapter)."""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import tempfile
import threading
import wave
from datetime import datetime
from pathlib import Path

from . import paths
from .audio import resample_pcm16

_INDEX_NAME = "index.json"
_INDEX_VERSION = 1
_ID_RE = re.compile(r"^file-[0-9a-f]{16}$")
_FILENAME_RE = re.compile(r"^[0-9A-Za-z_-]{1,120}\.wav$")
_TITLE_CHARS = 80
_PREVIEW_CHARS = 200
_PUBLIC_FIELDS = (
    "id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes",
    "sample_rate",
)


def prepared_filename(seed: int, now: datetime | None = None) -> str:
    """Return the user-facing name YYYY_MM_DD_<first 4 seed digits>.wav (local date)."""
    stamp = (now if now is not None else datetime.now()).strftime("%Y_%m_%d")
    digits = f"{int(seed):04d}"[:4]
    return f"{stamp}_{digits}.wav"


def safe_filename(value, fallback: str) -> str:
    if isinstance(value, str) and _FILENAME_RE.fullmatch(value):
        return value
    return fallback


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


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return bool(path.is_symlink() or (callable(is_junction) and is_junction()))


def _wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(int(sample_rate))
        writer.writeframes(pcm)
    return buffer.getvalue()


def _collect_audio(chunks) -> tuple[bytes, int, float]:
    parts: list[bytes] = []
    sample_rate: int | None = None
    duration = 0.0
    for item in chunks:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("Audiochunk muss ein Paar (bytes, rate) sein.")
        pcm, rate = item
        if isinstance(pcm, (bytearray, memoryview)):
            pcm = bytes(pcm)
        if not isinstance(pcm, bytes):
            raise ValueError("Audiochunk-Daten müssen bytes sein.")
        if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
            raise ValueError("Audiochunk-Samplerate muss eine positive Ganzzahl sein.")
        if len(pcm) % 2:
            raise ValueError("Audiochunk ist nicht an s16le-Rahmen ausgerichtet (ungerade Bytezahl).")
        if not pcm:
            continue
        if sample_rate is None:
            sample_rate = rate
        duration += len(pcm) / 2.0 / float(rate)
        parts.append(pcm if rate == sample_rate else resample_pcm16(pcm, rate, sample_rate))
    if sample_rate is None or not any(parts):
        raise ValueError("Audiodatei enthält keine Audiodaten.")
    return b"".join(parts), int(sample_rate), duration


class PreparedFileStore:
    """Stores complete prepared WAV audio with a small JSON index below cache/prepared_files."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._root = Path(root) if root is not None else None
        self._lock = threading.RLock()

    @property
    def base_dir(self) -> Path:
        if self._root is not None:
            return self._root
        return Path(paths.CACHE_DIR) / "prepared_files"

    @property
    def _index_path(self) -> Path:
        return self.base_dir / _INDEX_NAME

    def _audio_path(self, file_id) -> Path:
        if not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id):
            raise ValueError("Ungültige Datei-ID.")
        base = self.base_dir
        path = base / f"{file_id}.wav"
        try:
            if _is_link(base) or _is_link(path):
                raise ValueError("Ungültige Datei-ID.")
            if path.resolve().parent != base.resolve():
                raise ValueError("Ungültige Datei-ID.")
        except OSError:
            raise ValueError("Ungültige Datei-ID.") from None
        return path

    def _load_entries(self) -> list[dict]:
        if _is_link(self.base_dir) or _is_link(self._index_path):
            return []
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        files = raw.get("files") if isinstance(raw, dict) else None
        if not isinstance(files, list):
            return []
        entries: list[dict] = []
        seen: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                continue
            file_id = item.get("id")
            if not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id) or file_id in seen:
                continue
            seen.add(file_id)
            duration = item.get("duration_seconds")
            size = item.get("size_bytes")
            rate = item.get("sample_rate")
            entries.append({
                "id": file_id,
                "filename": safe_filename(item.get("filename"), f"{file_id}.wav"),
                "title": item.get("title") if isinstance(item.get("title"), str) else "",
                "preview": item.get("preview") if isinstance(item.get("preview"), str) else "",
                "created_at": item.get("created_at") if isinstance(item.get("created_at"), str) else "",
                "duration_seconds": float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else 0.0,
                "size_bytes": int(size) if isinstance(size, int) and not isinstance(size, bool) else 0,
                "sample_rate": int(rate) if isinstance(rate, int) and not isinstance(rate, bool) else 0,
            })
        return entries

    def _write_index(self, entries: list[dict]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": _INDEX_VERSION, "files": entries},
            ensure_ascii=False,
            indent=2,
        )
        _atomic_write(self._index_path, payload.encode("utf-8"))

    def save(self, text: str, chunks, filename: str | None = None) -> dict:
        if not isinstance(text, str):
            raise ValueError("text muss eine Zeichenkette sein.")
        normalized = " ".join(text.split())
        pcm, sample_rate, duration = _collect_audio(chunks)
        wav_data = _wav_bytes(pcm, sample_rate)
        with self._lock:
            base = self.base_dir
            if _is_link(base):
                raise ValueError("Ungültiger Speicherort.")
            base.mkdir(parents=True, exist_ok=True)
            entries = self._load_entries()
            existing = {entry["id"] for entry in entries}
            while True:
                file_id = "file-" + secrets.token_hex(8)
                audio_path = base / f"{file_id}.wav"
                if file_id not in existing and not audio_path.exists() and not _is_link(audio_path):
                    break
            _atomic_write(audio_path, wav_data)
            entry = {
                "id": file_id,
                "filename": safe_filename(filename, f"{file_id}.wav"),
                "title": normalized[:_TITLE_CHARS],
                "preview": normalized[:_PREVIEW_CHARS],
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "duration_seconds": duration,
                "size_bytes": len(wav_data),
                "sample_rate": sample_rate,
            }
            try:
                self._write_index(entries + [entry])
            except BaseException:
                try:
                    audio_path.unlink()
                except OSError:
                    pass
                raise
            return dict(entry)

    def list(self) -> list[dict]:
        with self._lock:
            entries = self._load_entries()
        return [{key: entry[key] for key in _PUBLIC_FIELDS} for entry in reversed(entries)]

    def get_audio(self, file_id) -> bytes | None:
        path = self._audio_path(file_id)
        with self._lock:
            entries = self._load_entries()
            if not any(entry["id"] == file_id for entry in entries):
                return None
            try:
                if _is_link(path) or not path.is_file():
                    return None
                return path.read_bytes()
            except OSError:
                return None

    def filename_for(self, file_id) -> str | None:
        self._audio_path(file_id)
        with self._lock:
            entries = self._load_entries()
        for entry in entries:
            if entry["id"] == file_id:
                return entry["filename"]
        return None

    def delete(self, file_id) -> bool:
        path = self._audio_path(file_id)
        with self._lock:
            entries = self._load_entries()
            remaining = [entry for entry in entries if entry["id"] != file_id]
            found = len(remaining) != len(entries)
            existed = path.is_file()
            if not found and not existed:
                return False
            if existed:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            if found:
                self._write_index(remaining)
            return True

    def shutdown(self) -> None:
        """Persistent files intentionally survive shutdown; nothing to clean up."""
