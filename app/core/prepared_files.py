"""Persistent prepared WAV files (one complete mono s16le file per prepared chapter)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from . import paths
from .audio import resample_pcm16
from .util import is_link_path as _is_link, safe_wav_filename as safe_filename

_INDEX_NAME = "index.json"
_INDEX_VERSION = 1
_ID_RE = re.compile(r"^file-[0-9a-f]{16}$")
# Crash leftovers: streaming WAVs (.pending-*.tmp), index atomic writes
# (.index.json.*.tmp) and staged WAV deletes (.<file-id>.wav.<hex>.tmp).
_TEMP_FILE_PATTERNS = (
    re.compile(r"^\.pending-.*\.tmp$"),
    re.compile(r"^\.index\.json\..*\.tmp$"),
    re.compile(r"^\.file-[0-9a-f]{16}\.wav\.[0-9a-f]{8}\.tmp$"),
)
_TITLE_CHARS = 80
_PREVIEW_CHARS = 200
_PUBLIC_FIELDS = (
    "id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes",
    "sample_rate",
)
_WAV_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")
_WAV_HEADER_BYTES = _WAV_HEADER.size  # 44

# Prepared WAVs are mono s16le at the playback output rate (24 kHz), so two hours are
# about 345 MB of PCM. Longer text/audio is rejected early and again while streaming.
MAX_PREPARED_TEXT_CHARS = 200_000
MAX_PREPARED_DURATION_SECONDS = 2 * 60 * 60
MAX_PREPARED_AUDIO_BYTES = 360 * 1024 * 1024
# Total quota for stored prepared WAVs and disk reserve kept free, mirroring ChapterStore.
DEFAULT_MAX_TOTAL_BYTES = 4 * 1024 ** 3
DEFAULT_MIN_FREE_BYTES = 512 * 1024 ** 2
# Free-space probes are expensive in the render hot path; recheck only after this window.
FREE_SPACE_RECHECK_BYTES = 16 * 1024 * 1024
FREE_SPACE_RECHECK_SECONDS = 1.0
TEXT_TOO_LONG_MESSAGE = "Der Text ist zu lang (höchstens 200.000 Zeichen)."
AUDIO_TOO_LONG_MESSAGE = "Die Audiodatei ist zu lang (höchstens 2 Stunden)."
FREE_SPACE_LOW_MESSAGE = "Nicht genügend freier Speicherplatz für vorbereitete Audiodateien."
FREE_SPACE_UNKNOWN_MESSAGE = (
    "Freier Speicherplatz für vorbereitete Audiodateien konnte nicht ermittelt werden."
)
TOTAL_QUOTA_EXCEEDED_MESSAGE = "Speicherkontingent für vorbereitete Audiodateien ist erschöpft."


class PreparedFileIndexError(RuntimeError):
    """The prepared-file index is unreadable or corrupt; never overwrite it silently."""


class PreparedFileLimitError(ValueError):
    """The prepared text or resulting audio exceeds the documented preparation limits."""


def prepared_filename(seed: int, now: datetime | None = None) -> str:
    """Return the user-facing name YYYY_MM_DD_<full seed>.wav (local date)."""
    stamp = (now if now is not None else datetime.now()).strftime("%Y_%m_%d")
    digits = f"{int(seed):04d}"
    return f"{stamp}_{digits}.wav"


def _unique_filename(base: str, existing) -> str:
    """Return base, or base-2.wav/base-3.wav... not used by the existing index."""
    used = {name.casefold() for name in existing}
    if base.casefold() not in used:
        return base
    stem = base[:-4] if base.lower().endswith(".wav") else base
    counter = 2
    while True:
        suffix = f"-{counter}.wav"
        # Keep the full user-facing name within 120 characters including extension.
        candidate = f"{stem[:120 - len(suffix)]}{suffix}"
        if candidate.casefold() not in used:
            return candidate
        counter += 1


def validate_prepared_text(text) -> str:
    if not isinstance(text, str):
        raise ValueError("text muss eine Zeichenkette sein.")
    if len(text) > MAX_PREPARED_TEXT_CHARS:
        raise PreparedFileLimitError(TEXT_TOO_LONG_MESSAGE)
    return text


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


def _wav_header(sample_rate: int, data_bytes: int) -> bytes:
    rate = int(sample_rate)
    length = int(data_bytes)
    return _WAV_HEADER.pack(
        b"RIFF", 36 + length, b"WAVE", b"fmt ", 16, 1, 1, rate,
        rate * 2, 2, 16, b"data", length,
    )


def _validated_chunk_pcm(pcm, rate) -> bytes:
    if isinstance(pcm, (bytearray, memoryview)):
        pcm = bytes(pcm)
    if not isinstance(pcm, bytes):
        raise ValueError("Audiochunk-Daten müssen bytes sein.")
    if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
        raise ValueError("Audiochunk-Samplerate muss eine positive Ganzzahl sein.")
    if len(pcm) % 2:
        raise ValueError("Audiochunk ist nicht an s16le-Rahmen ausgerichtet (ungerade Bytezahl).")
    return pcm


class PreparedAudioWriter:
    """Streams mono s16le PCM chunks into a temporary WAV, then commits it atomically."""

    def __init__(self, store: "PreparedFileStore", path: Path, handle, text: str,
                 filename: str | None) -> None:
        self._store = store
        self._path = path
        self._handle = handle
        self._text = text
        self._filename = filename
        self._sample_rate: int | None = None
        self._data_bytes = 0
        self._duration = 0.0
        self._closed = False
        self._saved = False
        self._max_bytes = MAX_PREPARED_AUDIO_BYTES
        self._max_duration = MAX_PREPARED_DURATION_SECONDS
        self._free_checked_at: float | None = None
        self._free_unchecked_bytes = 0
        self._handle.write(b"\x00" * _WAV_HEADER_BYTES)

    def write_chunk(self, pcm, rate) -> None:
        if self._closed:
            raise ValueError("Audiodatei ist bereits abgeschlossen.")
        pcm = _validated_chunk_pcm(pcm, rate)
        if not pcm:
            return
        duration = self._duration + len(pcm) / 2.0 / float(rate)
        if duration > self._max_duration:
            raise PreparedFileLimitError(AUDIO_TOO_LONG_MESSAGE)
        if self._sample_rate is None:
            self._sample_rate = int(rate)
        data = pcm if rate == self._sample_rate else resample_pcm16(pcm, rate, self._sample_rate)
        if self._data_bytes + len(data) > self._max_bytes:
            raise PreparedFileLimitError(AUDIO_TOO_LONG_MESSAGE)
        if self._store.max_total_bytes is not None and (
            _WAV_HEADER_BYTES + self._data_bytes + len(data) > self._store.max_total_bytes
        ):
            raise PreparedFileLimitError(TOTAL_QUOTA_EXCEEDED_MESSAGE)
        now = time.monotonic()
        unchecked = self._free_unchecked_bytes + len(data)
        if (
            self._free_checked_at is None
            or unchecked >= FREE_SPACE_RECHECK_BYTES
            or now - self._free_checked_at >= FREE_SPACE_RECHECK_SECONDS
        ):
            self._store._check_free_space(unchecked)
            self._free_unchecked_bytes = 0
            self._free_checked_at = now
        else:
            self._free_unchecked_bytes = unchecked
        self._handle.write(data)
        self._data_bytes += len(data)
        self._duration = duration

    def flush(self) -> None:
        if self._closed:
            raise ValueError("Audiodatei ist bereits abgeschlossen.")
        self._handle.flush()

    def save(self) -> dict:
        if self._closed:
            raise ValueError("Audiodatei ist bereits abgeschlossen.")
        try:
            if self._sample_rate is None or self._data_bytes == 0:
                raise ValueError("Audiodatei enthält keine Audiodaten.")
            handle = self._handle
            self._handle = None
            try:
                handle.seek(0)
                handle.write(_wav_header(self._sample_rate, self._data_bytes))
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                try:
                    handle.close()
                except OSError:
                    pass
            entry = self._store._commit_wav(
                self._path,
                text=self._text,
                filename=self._filename,
                sample_rate=int(self._sample_rate),
                duration=self._duration,
                size_bytes=_WAV_HEADER_BYTES + self._data_bytes,
            )
            self._closed = True
            self._saved = True
            return entry
        except BaseException:
            self.abort()
            raise

    def abort(self) -> None:
        if self._saved:
            return
        self._closed = True
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        try:
            self._path.unlink()
        except OSError:
            pass


class PreparedFileStore:
    """Stores complete prepared WAV audio with a small JSON index below cache/prepared_files."""

    def __init__(self, root: str | Path | None = None, *,
                 max_total_bytes: int | None = DEFAULT_MAX_TOTAL_BYTES,
                 min_free_bytes: int = DEFAULT_MIN_FREE_BYTES) -> None:
        if max_total_bytes is not None:
            if isinstance(max_total_bytes, bool) or not isinstance(max_total_bytes, int) or max_total_bytes < 0:
                raise ValueError("max_total_bytes muss eine nicht negative Ganzzahl sein.")
        if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            raise ValueError("min_free_bytes muss eine nicht negative Ganzzahl sein.")
        self.max_total_bytes = max_total_bytes
        self.min_free_bytes = min_free_bytes
        self._root = Path(root) if root is not None else None
        self._lock = threading.RLock()
        with self._lock:
            self._remove_stale_temp_files()
            self._remove_orphan_wavs()

    def _free_bytes(self) -> int | None:
        try:
            usage = shutil.disk_usage(self.base_dir)
        except OSError:
            return None
        try:
            return int(usage.free)
        except (AttributeError, TypeError, ValueError):
            return None

    def _check_free_space(self, extra_bytes: int = 0) -> None:
        if self.min_free_bytes <= 0:
            return
        free_now = self._free_bytes()
        if free_now is None:
            raise PreparedFileLimitError(FREE_SPACE_UNKNOWN_MESSAGE)
        if free_now - max(0, int(extra_bytes)) < self.min_free_bytes:
            raise PreparedFileLimitError(FREE_SPACE_LOW_MESSAGE)

    def _remove_stale_temp_files(self) -> None:
        """Delete only our own temp files left by a killed process; never touch data."""
        base = self.base_dir
        if _is_link(base):
            return
        try:
            entries = list(base.iterdir())
        except OSError:
            return
        for entry in entries:
            if not any(pattern.fullmatch(entry.name) for pattern in _TEMP_FILE_PATTERNS):
                continue
            try:
                if not (entry.is_symlink() or entry.is_file()):
                    continue
                entry.unlink()
            except OSError:
                pass

    def _remove_orphan_wavs(self) -> None:
        """Delete final WAVs not referenced by a readable index (crash leftovers)."""
        base = self.base_dir
        if _is_link(base):
            return
        # Without an index file, never delete anything: WAVs may be the only copy.
        try:
            self._index_path.stat()
        except OSError:
            return
        try:
            entries = self._load_entries()
        except PreparedFileIndexError:
            return
        referenced = {f"{entry['id']}.wav" for entry in entries}
        try:
            candidates = list(base.iterdir())
        except OSError:
            return
        for entry in candidates:
            name = entry.name
            if not name.endswith(".wav") or name in referenced:
                continue
            if not _ID_RE.fullmatch(name[:-4]):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                entry.unlink()
            except OSError:
                pass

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

    def _backup_corrupt_index(self, data: bytes) -> Path | None:
        digest = hashlib.sha256(data).hexdigest()[:16]
        backup = self.base_dir / f"{_INDEX_NAME}.corrupt-{digest}"
        if backup.exists():
            return backup
        try:
            backup.write_bytes(data)
        except OSError:
            return None
        return backup

    def _corrupt_index_error(self, raw: bytes | None) -> PreparedFileIndexError:
        if raw is None:
            try:
                raw = self._index_path.read_bytes()
            except OSError:
                raw = None
        backup = self._backup_corrupt_index(raw) if raw is not None else None
        message = "Der Index der gespeicherten Dateien ist beschädigt."
        if backup is not None:
            message += f" Eine Sicherung wurde als {backup.name} abgelegt."
        return PreparedFileIndexError(message)

    def _load_entries(self) -> list[dict]:
        if _is_link(self.base_dir) or _is_link(self._index_path):
            raise PreparedFileIndexError(
                "Der Index der gespeicherten Dateien ist ungültig (Verknüpfung nicht erlaubt)."
            )
        try:
            raw_text = self._index_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # A missing index cannot distinguish crash leftovers from saved recordings.
            # Do not use Path.glob here: it suppresses directory read errors.
            try:
                present = [entry.name for entry in self.base_dir.iterdir()]
            except FileNotFoundError:
                return []
            except OSError as exc:
                raise PreparedFileIndexError(
                    "Der Index der gespeicherten Dateien fehlt und das Verzeichnis "
                    "konnte nicht gelesen werden."
                ) from exc
            if any(
                name.endswith(".wav") and _ID_RE.fullmatch(name[:-4]) for name in present
            ):
                raise PreparedFileIndexError(
                    "Index der gespeicherten Dateien fehlt. Bitte index.json wiederherstellen "
                    "oder die WAV-Dateien aus cache/prepared_files sichern und verschieben."
                ) from None
            return []
        except OSError as exc:
            raise PreparedFileIndexError(
                "Der Index der gespeicherten Dateien konnte nicht gelesen werden."
            ) from exc
        except ValueError as exc:
            raise self._corrupt_index_error(None) from exc
        try:
            raw = json.loads(raw_text)
        except ValueError as exc:
            raise self._corrupt_index_error(raw_text.encode("utf-8")) from exc
        raw_bytes = raw_text.encode("utf-8")
        files = raw.get("files") if isinstance(raw, dict) else None
        if not isinstance(files, list):
            raise self._corrupt_index_error(raw_bytes)
        entries: list[dict] = []
        seen: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                raise self._corrupt_index_error(raw_bytes)
            file_id = item.get("id")
            if not isinstance(file_id, str) or not _ID_RE.fullmatch(file_id) or file_id in seen:
                raise self._corrupt_index_error(raw_bytes)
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

    def open_writer(self, text: str, filename: str | None = None) -> PreparedAudioWriter:
        validate_prepared_text(text)
        base = self.base_dir
        if _is_link(base):
            raise ValueError("Ungültiger Speicherort.")
        base.mkdir(parents=True, exist_ok=True)
        self._check_free_space(_WAV_HEADER_BYTES)
        fd, temp_name = tempfile.mkstemp(prefix=".pending-", suffix=".tmp", dir=str(base))
        temp_path = Path(temp_name)
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise
        try:
            return PreparedAudioWriter(self, temp_path, handle, text, filename)
        except BaseException:
            try:
                handle.close()
            except OSError:
                pass
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise

    def _commit_wav(self, temp_path: Path, *, text: str, filename: str | None,
                    sample_rate: int, duration: float, size_bytes: int) -> dict:
        normalized = " ".join(text.split())
        with self._lock:
            base = self.base_dir
            if _is_link(base):
                raise ValueError("Ungültiger Speicherort.")
            base.mkdir(parents=True, exist_ok=True)
            entries = self._load_entries()
            if self.max_total_bytes is not None:
                total = sum(entry["size_bytes"] for entry in entries)
                if size_bytes > self.max_total_bytes or total + size_bytes > self.max_total_bytes:
                    raise PreparedFileLimitError(TOTAL_QUOTA_EXCEEDED_MESSAGE)
            existing = {entry["id"] for entry in entries}
            while True:
                file_id = "file-" + secrets.token_hex(8)
                audio_path = base / f"{file_id}.wav"
                if file_id not in existing and not audio_path.exists() and not _is_link(audio_path):
                    break
            base_filename = safe_filename(filename, f"{file_id}.wav")
            entry = {
                "id": file_id,
                "filename": _unique_filename(
                    base_filename, (item["filename"] for item in entries),
                ),
                "title": normalized[:_TITLE_CHARS],
                "preview": normalized[:_PREVIEW_CHARS],
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "duration_seconds": duration,
                "size_bytes": size_bytes,
                "sample_rate": sample_rate,
            }
            # Make even a crash during the first save recoverable by orphan cleanup.
            if not entries and not self._index_path.exists():
                self._write_index([])
            os.replace(temp_path, audio_path)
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

    def resolve_audio(self, file_id) -> dict | None:
        """Resolve an audio file with one index parse: metadata, path and actual size."""
        path = self._audio_path(file_id)
        with self._lock:
            entries = self._load_entries()
        entry = next((item for item in entries if item["id"] == file_id), None)
        if entry is None:
            return None
        try:
            if _is_link(path) or not path.is_file():
                return None
            size_bytes = path.stat().st_size
        except OSError:
            return None
        info = dict(entry)
        info["path"] = path
        info["size_bytes"] = size_bytes
        return info

    def delete(self, file_id) -> bool:
        path = self._audio_path(file_id)
        with self._lock:
            entries = self._load_entries()
            remaining = [entry for entry in entries if entry["id"] != file_id]
            found = len(remaining) != len(entries)
            existed = path.is_file()
            if not found and not existed:
                return False
            temp_path: Path | None = None
            if existed:
                # Stage the WAV first: a locked file fails here before the index changes.
                temp_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
                try:
                    os.replace(path, temp_path)
                except FileNotFoundError:
                    temp_path = None
                except OSError:
                    raise
            if found:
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
                except FileNotFoundError:
                    pass
                except BaseException:
                    try:
                        os.replace(temp_path, path)
                    except OSError:
                        pass
                    if found:
                        try:
                            self._write_index(entries)
                        except OSError:
                            pass
                    raise
            return True

    def shutdown(self) -> None:
        """Persistent files intentionally survive shutdown; nothing to clean up."""
