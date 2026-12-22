"""Session-scoped lossless chapter store (disk-backed, no persistence, no accounts).

Chapters live in a per-instance directory below cache and are removed on shutdown or
when a new session starts. Access is isolated by an opaque owner token supplied by the
service; the token is never written to disk. Raw pre-WSOLA PCM chunks are stored with
sample rate, chunk order/size and SHA-256 checksums so replay can use the exact same
processing path without loading an engine.

Boundaries (documented, not changed silently):
- ``max_total_bytes`` is one store-wide quota across all owner tabs; eviction of old,
  unpinned, inactive ready takes may therefore remove another tab's take. Per-tab quota
  policy is a product decision and intentionally not changed here.
- ``compatible`` compares model, model/codec files, runtime build, voice id and resolved
  reference only (the fields derivable from model/voice without the job text). Text,
  language, instructions, generation and resolved seeds remain part of the stored take
  identity and are checked by the caller's request snapshot. Explicit replay deliberately
  skips ``compatible`` so older prepared takes stay playable.
- ``shutdown`` cannot interrupt an append iterator owned by another thread. It scrubs
  leftover payloads, keeps the session lock marker until all other entries are gone, and
  removes lock and directory as soon as the writer unwinds. The controller must cancel
  and join its writer before shutdown for immediate removal.
"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import secrets
import shutil
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from . import generation as generation_options
from .paths import CACHE_DIR, CATALOG_FILE, ROOT, VOICES_DIR

MANIFEST_VERSION = 1
MAX_ERROR_CHARS = 400
DEFAULT_MAX_TOTAL_BYTES = 4 * 1024 ** 3
DEFAULT_MIN_FREE_BYTES = 512 * 1024 ** 2
_SESSION_PREFIX = "session-"
_LOCK_FILE = "session.lock"
_ORPHAN_GRACE_SECONDS = 60.0
_FULL_HASH_LIMIT = 8 * 1024 * 1024
_MAX_LOCK_ATTEMPTS = 8
_VERIFY_BLOCK_BYTES = 1024 * 1024
_COMPATIBLE_IDENTITY_KEYS = (
    "model", "model_files", "codec_files", "runtime", "voice_id", "reference",
)
_KNOWN_BACKENDS = frozenset({"cuda", "vulkan", "cpu"})
_VALID_BACKENDS = _KNOWN_BACKENDS | {"unknown"}
_ACTIVE_DIRS: set[Path] = set()
_ACTIVE_LOCK = threading.Lock()
_FILE_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_FILE_HASH_LOCK = threading.Lock()

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


def _digest(value) -> str:
    raw = _json_encode(value)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _json_encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_normalize(value):
    """Convert arbitrary JSON-compatible values (incl. immutable mappings) to plain JSON types."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Schlüssel müssen Zeichenketten sein.")
            result[key] = _json_normalize(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_normalize(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise ValueError("Wert ist nicht JSON-serialisierbar.")


def _resolve_root_path(path_value) -> Path | None:
    try:
        relative = Path(str(path_value))
    except (TypeError, ValueError):
        return None
    if not relative.parts or relative.is_absolute():
        return None
    try:
        root = Path(ROOT).resolve()
        candidate = (root / relative).resolve()
    except (OSError, ValueError):
        return None
    if candidate != root and root not in candidate.parents:
        return None
    return candidate


def _file_sha256(path: Path, stat_result: os.stat_result) -> str:
    key = (str(path), int(stat_result.st_size), int(stat_result.st_mtime_ns))
    with _FILE_HASH_LOCK:
        cached = _FILE_HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    value = digest.hexdigest()
    with _FILE_HASH_LOCK:
        if len(_FILE_HASH_CACHE) > 512:
            _FILE_HASH_CACHE.clear()
        _FILE_HASH_CACHE[key] = value
    return value


def _file_identity(path_value, *, role: str, declared_sha=None, declared_size=None) -> dict:
    path_text = str(path_value)
    record: dict = {"path": path_text, "role": role}
    if isinstance(declared_sha, str) and declared_sha.strip():
        record["sha256"] = declared_sha.strip().lower()
    if isinstance(declared_size, int) and not isinstance(declared_size, bool):
        record["listed_size"] = declared_size
    actual = _resolve_root_path(path_text)
    if actual is not None and actual.is_file():
        try:
            stat_result = actual.stat()
        except OSError:
            stat_result = None
        if stat_result is not None:
            record["present"] = True
            record["actual_size"] = int(stat_result.st_size)
            if stat_result.st_size <= _FULL_HASH_LIMIT:
                try:
                    record["content_sha256"] = _file_sha256(actual, stat_result)
                except OSError:
                    record["mtime_ns"] = int(stat_result.st_mtime_ns)
            elif "sha256" not in record:
                record["mtime_ns"] = int(stat_result.st_mtime_ns)
        else:
            record["present"] = False
    else:
        record["present"] = False
    return record


def _classify_file(path_value, role_hint=None) -> str:
    role = str(role_hint or "").strip().lower()
    if role in ("codec", "runtime"):
        return role
    lowered = str(path_value).replace("\\", "/").lower()
    name = lowered.rsplit("/", 1)[-1]
    if any(token in name for token in ("tokenizer", "codec", "vocab", "speaker")):
        return "codec"
    return "model"


def _load_catalog_entry(model_id: str):
    try:
        raw = json.loads(Path(CATALOG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list):
        return None
    for model in models:
        if isinstance(model, Mapping) and str(model.get("id")) == model_id:
            return dict(model)
    return None


def _load_registry_entries(path: Path, key: str) -> list[dict]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = raw.get(key) if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    return [dict(entry) for entry in entries if isinstance(entry, Mapping)]


def _model_bundle(model):
    catalog = None
    if isinstance(model, Mapping):
        catalog = model
        model_meta = _json_normalize(model)
    elif isinstance(model, str):
        entry = _load_catalog_entry(model)
        if entry is not None:
            catalog = entry
            model_meta = {"id": model, "catalog": _json_normalize(entry)}
        else:
            model_meta = model
    else:
        model_meta = _json_normalize(model)

    model_files: dict[str, dict] = {}
    codec_files: dict[str, dict] = {}
    runtime_files: dict[str, dict] = {}

    def add_file(path_value, role_hint=None, declared_sha=None, declared_size=None, target=None) -> None:
        if path_value in (None, ""):
            return
        path_text = str(path_value)
        classification = _classify_file(path_text, role_hint)
        record = _file_identity(
            path_text, role=classification, declared_sha=declared_sha, declared_size=declared_size,
        )
        bucket = target if target is not None else (codec_files if classification == "codec" else model_files)
        bucket.setdefault(path_text, record)

    if isinstance(catalog, Mapping):
        files = catalog.get("files")
        if isinstance(files, (list, tuple)):
            for item in files:
                if not isinstance(item, Mapping):
                    continue
                add_file(
                    item.get("path"), item.get("role"), item.get("sha256"), item.get("size"),
                )
        omni = catalog.get("omnivoice")
        if isinstance(omni, Mapping):
            add_file(omni.get("base"), "model")
            add_file(omni.get("tokenizer"), "codec")
            add_file(omni.get("binary"), "runtime", target=runtime_files)
            add_file(omni.get("server_binary"), "runtime", target=runtime_files)

    runtime_source = catalog if isinstance(catalog, Mapping) else model
    try:
        resolved_runtime = _json_normalize(generation_options.runtime_identity(runtime_source))
    except Exception as exc:  # noqa: BLE001 - runtime lookup failure must stay a comparable identity value
        resolved_runtime = {
            "engine": str(catalog.get("engine", "")) if isinstance(catalog, Mapping) else "",
            "verified": False,
            "error": type(exc).__name__,
        }
    runtime_meta = {
        "engine": str(catalog.get("engine", "")) if isinstance(catalog, Mapping) else "",
        "declared": _json_normalize(catalog["runtime"]) if isinstance(catalog, Mapping) and "runtime" in catalog else None,
        "binaries": [runtime_files[key] for key in sorted(runtime_files)],
        "resolved": resolved_runtime,
    }
    return (
        model_meta,
        runtime_meta,
        [model_files[key] for key in sorted(model_files)],
        [codec_files[key] for key in sorted(codec_files)],
    )


def _voice_lookup_ids(voice_id: str) -> list[str]:
    """Map real adapter voice IDs (clone:<id>:<lang>, design:<id>:<lang>, preset:<id>:<lang>, speaker:<lang>) to registry IDs."""
    identifiers = [voice_id]
    parts = voice_id.split(":")
    if len(parts) >= 3 and parts[0] in ("clone", "design", "preset"):
        if parts[1] and parts[1] not in identifiers:
            identifiers.append(parts[1])
    elif len(parts) == 2 and parts[0] not in ("design", "clone", "preset"):
        if parts[0] and parts[0] not in identifiers:
            identifiers.append(parts[0])
    return identifiers


def _reference_identity(voice_id: str, catalog) -> dict:
    identifiers = _voice_lookup_ids(voice_id)
    clone_path = Path(VOICES_DIR) / "qwen" / "clones.json"
    for entry in _load_registry_entries(clone_path, "clones"):
        entry_id = str(entry.get("id"))
        if entry_id not in identifiers:
            continue
        audio_sha = None
        audio_file = entry.get("file")
        if audio_file:
            actual = _resolve_root_path(audio_file)
            if actual is not None and actual.is_file():
                try:
                    stat_result = actual.stat()
                    audio_sha = _file_sha256(actual, stat_result)
                except OSError:
                    audio_sha = None
        return {
            "kind": "clone",
            "id": entry_id,
            "audio_sha256": audio_sha,
            "ref_text": str(entry.get("ref_text", "")),
            "speed": entry.get("speed", 1.0),
        }
    design_path = Path(VOICES_DIR) / "qwen" / "designs.json"
    for entry in _load_registry_entries(design_path, "designs"):
        entry_id = str(entry.get("id"))
        if entry_id not in identifiers:
            continue
        return {
            "kind": "design",
            "id": entry_id,
            "instruction": str(entry.get("instruction", "")),
            "speed": entry.get("speed", 1.0),
        }
    if isinstance(catalog, Mapping):
        for key in ("omnivoice", "qwen", "piper"):
            section = catalog.get(key)
            if not isinstance(section, Mapping):
                continue
            if key == "piper" and str(section.get("voice", "")) in identifiers:
                return {"kind": "piper", "definition": _json_normalize(section)}
            for list_key in ("voices", "speakers"):
                items = section.get(list_key)
                if not isinstance(items, (list, tuple)):
                    continue
                for item in items:
                    if isinstance(item, Mapping) and str(item.get("id")) in identifiers:
                        item_id = str(item.get("id"))
                        return {"kind": f"{key}_{list_key}", "id": item_id, "definition": _json_normalize(item)}
        voices = catalog.get("voices")
        if isinstance(voices, (list, tuple)):
            for item in voices:
                if isinstance(item, Mapping) and str(item.get("id")) in identifiers:
                    item_id = str(item.get("id"))
                    return {"kind": "catalog_voice", "id": item_id, "definition": _json_normalize(item)}
    return {"kind": "none"}


def take_identity(model, voice_id, instruct, lang, text, spoken_texts, generation) -> dict:
    """Build the complete, non-plaintext cache identity for a take.

    Accepts immutable mappings. Includes model/codec/runtime file identities from the
    real catalog paths when available and voice reference content from the local
    registries. Every value is hashed before it appears in the returned identity.
    """
    if spoken_texts is None:
        spoken: list[str] = []
    elif isinstance(spoken_texts, str):
        raise ValueError("spoken_texts muss eine Liste von Zeichenketten sein.")
    else:
        try:
            spoken = list(spoken_texts)
        except TypeError as exc:
            raise ValueError("spoken_texts muss eine Liste von Zeichenketten sein.") from exc
        if any(not isinstance(item, str) for item in spoken):
            raise ValueError("spoken_texts darf nur Zeichenketten enthalten.")
    if generation is None:
        generation_value = {}
    elif isinstance(generation, Mapping):
        generation_value = generation
    else:
        raise ValueError("generation muss ein Objekt (Mapping/dict) sein.")
    for name, value in (("instruct", instruct), ("lang", lang), ("text", text)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} muss eine Zeichenkette sein.")
    if voice_id is not None and not isinstance(voice_id, str):
        raise ValueError("voice_id muss eine Zeichenkette sein.")
    voice = "" if voice_id is None else voice_id
    try:
        generation_norm = _json_normalize(generation_value)
        model_meta, runtime_meta, model_files, codec_files = _model_bundle(model)
        catalog = model if isinstance(model, Mapping) else (
            _load_catalog_entry(model) if isinstance(model, str) else None
        )
        reference = _reference_identity(voice, catalog)
        fields = {
            "model": model_meta,
            "model_files": model_files,
            "codec_files": codec_files,
            "runtime": runtime_meta,
            "voice_id": voice,
            "reference": reference,
            "instruct": "" if instruct is None else instruct,
            "language": "" if lang is None else lang,
            "text": "" if text is None else text,
            "spoken_texts": spoken,
            "generation": generation_norm,
        }
        for value in fields.values():
            _json_encode(value)
    except ValueError:
        raise
    except (TypeError, OverflowError) as exc:
        raise ValueError("Identität ist nicht JSON-serialisierbar.") from exc
    return {
        "version": 1,
        "model": _digest(fields["model"]),
        "model_files": _digest(fields["model_files"]),
        "codec_files": _digest(fields["codec_files"]),
        "runtime": _digest(fields["runtime"]),
        "voice_id": _digest(fields["voice_id"]),
        "reference": _digest(fields["reference"]),
        "instruct": _digest(fields["instruct"]),
        "language": _digest(fields["language"]),
        "text": _digest(fields["text"]),
        "spoken_texts": _digest(fields["spoken_texts"]),
        "generation": _digest(fields["generation"]),
    }


def _json_clone(value, label: str):
    try:
        normalized = _json_normalize(value)
        json.dumps(normalized, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} ist nicht JSON-serialisierbar.") from exc
    return copy.deepcopy(normalized)


def _require_owner(owner) -> str:
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("owner muss ein nicht leeres Token sein.")
    return owner


def _require_chapter_id(chapter_id) -> str:
    if not isinstance(chapter_id, str) or not chapter_id.strip():
        raise ValueError("chapter_id muss eine Zeichenkette sein.")
    return chapter_id


def _validate_backend(backend) -> str | None:
    if backend is None:
        return None
    if not isinstance(backend, str) or backend not in _VALID_BACKENDS:
        raise ValueError("backend muss None, 'cuda', 'vulkan', 'cpu' oder 'unknown' sein.")
    return backend


def _check_cancel_event(cancel) -> None:
    if cancel is None:
        return
    if not callable(getattr(cancel, "is_set", None)):
        raise ValueError("cancel muss ein Event mit is_set() sein.")


def _raise_if_cancelled(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise ValueError("Integritätsprüfung wurde abgebrochen.")


def _sanitize_error(error) -> str:
    if error is None:
        return ""
    raw = error if isinstance(error, str) else str(error)
    chars = []
    for ch in raw:
        code = ord(ch)
        chars.append(" " if (code < 32 or code == 127) else ch)
    cleaned = " ".join("".join(chars).split())
    if len(cleaned) > MAX_ERROR_CHARS:
        cleaned = cleaned[: MAX_ERROR_CHARS - 1] + "…"
    return cleaned


def _span_start(span) -> int:
    if isinstance(span, Mapping):
        if "start" not in span:
            raise ValueError("Span enthält keinen start-Offset.")
        value = span["start"]
    elif isinstance(span, (tuple, list)):
        if len(span) == 3:
            value = span[1]
        elif len(span) == 2:
            value = span[0]
        else:
            raise ValueError("Span muss (Text, Start, Ende), (Start, Ende) oder ein Objekt mit start sein.")
    else:
        raise ValueError("Ungültiger Span.")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Span-Start muss ein nicht negativer Ganzzahlwert sein.")
    return value


def _parse_chunk(item) -> tuple[bytes, int]:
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
    return pcm, rate


def _rmtree(path: Path) -> None:
    try:
        shutil.rmtree(path, ignore_errors=False)
    except OSError:
        shutil.rmtree(path, ignore_errors=True)


def _remove_session_dir(session_dir: Path, lock_path: Path) -> bool:
    """Remove a session directory without deleting its lock marker before other contents are gone."""
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry == lock_path:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                _rmtree(entry)
            else:
                entry.unlink()
        except OSError:
            pass
    try:
        remaining = [entry for entry in session_dir.iterdir() if entry != lock_path]
    except OSError:
        return False
    if remaining:
        # Keep the (unlocked) marker so the next startup retries without the orphan grace delay.
        return False
    try:
        lock_path.unlink()
    except OSError:
        pass
    try:
        session_dir.rmdir()
    except OSError:
        pass
    return not session_dir.exists()


def _is_lock_conflict(exc: OSError) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if getattr(exc, "winerror", None) in (32, 33):
        return True
    return exc.errno in {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}


def _try_lock_file(path: Path):
    handle = open(path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        try:
            handle.close()
        except OSError:
            pass
        if _is_lock_conflict(exc):
            return None
        raise


def _unlock_file(handle) -> None:
    if handle is None:
        return
    try:
        if msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


class _Chapter:
    __slots__ = (
        "chapter_id", "owner", "origin", "state", "identity", "spans", "boundaries",
        "starts", "segments", "error", "deleted", "dir", "last_access", "pending", "backend",
    )

    def __init__(self, chapter_id: str, owner: str, origin, directory: Path, last_access: float) -> None:
        self.chapter_id = chapter_id
        self.owner = owner
        self.origin = origin
        self.state = "queued"
        self.identity: dict = {}
        self.spans: list = []
        self.boundaries: list[str] = []
        self.starts: list[int] = []
        self.segments: list[dict] = []
        self.error = ""
        self.deleted = False
        self.dir = directory
        self.last_access = last_access
        self.pending: int | None = None
        self.backend: str | None = None

    @property
    def byte_count(self) -> int:
        return int(sum(seg["bytes"] for seg in self.segments))


class _ChapterReplay:
    """Pinned replay view. Spans are the original subset, never rebased."""

    def __init__(self, store: "ChapterStore", chapter: _Chapter, segment_index: int) -> None:
        self._store = store
        self._chapter = chapter
        self._segment_index = segment_index
        self._closed = False
        self.spans = [
            copy.deepcopy(span) if isinstance(span, (dict, list)) else span
            for span in chapter.spans[segment_index:]
        ]
        self.boundaries = chapter.boundaries[segment_index:]

    def chunks(self, i: int):
        with self._store._lock:
            if self._closed:
                raise ValueError("Replay ist bereits geschlossen.")
            if self._store._closed:
                raise ValueError("ChapterStore wurde beendet.")
            if isinstance(i, bool) or not isinstance(i, int) or i < 0:
                raise ValueError("Segmentindex muss eine nicht negative Ganzzahl sein.")
            if self._segment_index + i >= len(self._chapter.segments):
                raise ValueError("Segmentindex liegt außerhalb des Kapitels.")
            segment = self._chapter.segments[self._segment_index + i]
            return self._store._iter_segment_chunks(self._chapter, segment)

    def close(self) -> None:
        with self._store._lock:
            if self._closed:
                return
            self._closed = True
            self._store._release_pin(self._chapter)


class ChapterStore:
    """Disk-backed chapter store for one session/controller."""

    def __init__(self, root: str | Path | None = None, *,
                 max_total_bytes: int | None = DEFAULT_MAX_TOTAL_BYTES,
                 min_free_bytes: int = DEFAULT_MIN_FREE_BYTES, clock=time.monotonic) -> None:
        if max_total_bytes is not None:
            if isinstance(max_total_bytes, bool) or not isinstance(max_total_bytes, int) or max_total_bytes < 0:
                raise ValueError("max_total_bytes muss eine nicht negative Ganzzahl sein.")
        if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            raise ValueError("min_free_bytes muss eine nicht negative Ganzzahl sein.")
        if not callable(clock):
            raise ValueError("clock muss aufrufbar sein.")
        self.max_total_bytes = max_total_bytes
        self.min_free_bytes = min_free_bytes
        self._clock = clock
        base = Path(root) if root is not None else (CACHE_DIR / "chapter_store")
        base.mkdir(parents=True, exist_ok=True)
        self._base = base
        self._remove_base = root is None
        self._lock = threading.RLock()
        self._chapters: dict[str, _Chapter] = {}
        self._pins: dict[str, int] = {}
        self._temp_bytes = 0
        self._temp_by_chapter: dict[str, int] = {}
        self._unwritten_temp = 0
        self._temp_handles: dict[str, object] = {}
        self._closed = False
        self._lock_handle = None
        session_dir = None
        lock_handle = None
        with _ACTIVE_LOCK:
            for _attempt in range(_MAX_LOCK_ATTEMPTS):
                candidate = base / f"{_SESSION_PREFIX}{secrets.token_hex(8)}"
                if candidate.exists():
                    continue
                candidate.mkdir(parents=True, exist_ok=False)
                try:
                    candidate_handle = _try_lock_file(candidate / _LOCK_FILE)
                except BaseException:
                    _rmtree(candidate)
                    raise
                if candidate_handle is not None:
                    session_dir, lock_handle = candidate, candidate_handle
                    break
                _rmtree(candidate)
            if session_dir is None or lock_handle is None:
                raise OSError(errno.EAGAIN, "Sitzungssperre konnte nicht erworben werden.")
            self._root = session_dir
            self._lock_handle = lock_handle
            _ACTIVE_DIRS.add(session_dir.resolve())
            self._cleanup_stale_sessions(base)

    # -- lifecycle -----------------------------------------------------------------
    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("ChapterStore wurde beendet.")

    def _cleanup_stale_sessions(self, base: Path) -> None:
        own = self._root.resolve()
        now = time.time()
        try:
            entries = list(base.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir() or entry.is_symlink() or not entry.name.startswith(_SESSION_PREFIX):
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved == own or resolved in _ACTIVE_DIRS:
                continue
            lock_path = entry / _LOCK_FILE
            if not lock_path.exists():
                try:
                    age = now - entry.stat().st_mtime
                except OSError:
                    continue
                if age < _ORPHAN_GRACE_SECONDS:
                    continue
                _remove_session_dir(entry, lock_path)
                continue
            try:
                handle = _try_lock_file(lock_path)
            except OSError:
                continue
            if handle is None:
                continue
            _unlock_file(handle)
            _remove_session_dir(entry, lock_path)

    def _purge_session_root_locked(self, *, remove_lock: bool = True) -> bool:
        lock_path = self._root / _LOCK_FILE
        try:
            entries = list(self._root.iterdir())
        except OSError:
            return False
        for entry in entries:
            if entry == lock_path:
                continue
            try:
                if entry.is_dir() and not entry.is_symlink():
                    _rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                pass
        try:
            remaining = [entry for entry in self._root.iterdir() if entry != lock_path]
        except OSError:
            return False
        if remaining:
            # A blocked writer may still hold one of our registered temp write handles open.
            # Scrub only those handles; never reopen arbitrary leftover paths. The lock marker
            # stays so the next startup retries without the 60 s grace.
            self._scrub_active_temp_handles_locked()
        if remaining or (not remove_lock and lock_path.exists()):
            return False
        try:
            lock_path.unlink()
        except OSError:
            pass
        try:
            self._root.rmdir()
        except OSError:
            pass
        return not self._root.exists()

    def _scrub_active_temp_handles_locked(self) -> None:
        """Flush then truncate only store-owned temp write handles that are still open (lock held)."""
        for handle in list(self._temp_handles.values()):
            try:
                handle.flush()
                handle.truncate(0)
                handle.flush()
            except (OSError, ValueError):
                pass

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for chapter in list(self._chapters.values()):
                chapter.deleted = True
            self._chapters.clear()
            self._pins.clear()
            # Keep the session lock marker until all other data is gone.
            self._purge_session_root_locked(remove_lock=False)
            handle = self._lock_handle
            self._lock_handle = None
            if handle is not None:
                _unlock_file(handle)
            self._purge_session_root_locked(remove_lock=True)
        with _ACTIVE_LOCK:
            _ACTIVE_DIRS.discard(self._root.resolve())
        if self._remove_base:
            try:
                self._base.rmdir()
            except OSError:
                pass

    # -- quota / eviction helpers (lock held) ---------------------------------------
    def _next_access(self) -> float:
        try:
            return float(self._clock())
        except (TypeError, ValueError):
            return time.monotonic()

    def _touch_locked(self, chapter: _Chapter) -> None:
        chapter.last_access = self._next_access()

    def _total_bytes_locked(self) -> int:
        return sum(chapter.byte_count for chapter in self._chapters.values()) + self._temp_bytes

    def _total_ready_bytes_locked(self) -> int:
        return sum(
            chapter.byte_count for chapter in self._chapters.values()
            if chapter.state == "ready"
        )

    def _free_bytes(self) -> int | None:
        try:
            usage = shutil.disk_usage(self._root)
        except OSError:
            return None
        try:
            return int(usage.free)
        except (AttributeError, TypeError, ValueError):
            return None

    def _evictable_locked(self, exclude_id: str) -> list[_Chapter]:
        """Only old unused finished takes may be freed, and only after a commit."""
        candidates = []
        for chapter_id, chapter in self._chapters.items():
            if chapter_id == exclude_id or chapter.deleted:
                continue
            if self._pins.get(chapter_id, 0) > 0:
                continue
            if chapter.state != "ready":
                continue
            if chapter.pending is not None:
                continue
            candidates.append(chapter)
        candidates.sort(key=lambda item: (item.last_access, item.chapter_id))
        return candidates

    def _check_chunk_capacity_locked(self, chapter: _Chapter, extra_bytes: int) -> None:
        """Hard limits before each incoming chunk; never evicts on abort."""
        extra = max(0, int(extra_bytes))
        if self.max_total_bytes is not None:
            running = (
                chapter.byte_count
                + self._temp_by_chapter.get(chapter.chapter_id, 0)
                + extra
            )
            if running > self.max_total_bytes:
                raise ValueError("Speicherkontingent für die laufende Vorbereitung ist erschöpft.")
        if self.min_free_bytes > 0:
            free_now = self._free_bytes()
            if free_now is None:
                raise ValueError("Freier Speicherplatz konnte nicht ermittelt werden.")
            if free_now - self._unwritten_temp - extra < self.min_free_bytes:
                raise ValueError("Nicht genügend freier Speicherplatz für Kapitel.")

    def _evict_locked(self, victims: list[_Chapter]) -> None:
        for victim in victims:
            chapter_id = victim.chapter_id
            if self._pins.get(chapter_id, 0) > 0:
                continue
            victim.deleted = True
            self._chapters.pop(chapter_id, None)
            _rmtree(victim.dir)

    # -- public API ------------------------------------------------------------------
    def create(self, owner, origin) -> str:
        self._check_open()
        owner = _require_owner(owner)
        origin_value = _json_clone(origin, "origin")
        with self._lock:
            self._check_open()
            chapter_id = "ch-" + secrets.token_hex(8)
            while chapter_id in self._chapters:
                chapter_id = "ch-" + secrets.token_hex(8)
            directory = self._root / chapter_id
            directory.mkdir(parents=True, exist_ok=False)
            chapter = _Chapter(chapter_id, owner, origin_value, directory, self._next_access())
            self._chapters[chapter_id] = chapter
            try:
                self._write_manifest(chapter)
            except Exception:
                self._chapters.pop(chapter_id, None)
                _rmtree(directory)
                raise
            return chapter_id

    def list(self, owner) -> list[dict]:
        self._check_open()
        owner = _require_owner(owner)
        with self._lock:
            self._check_open()
            result = []
            for chapter in self._chapters.values():
                if chapter.owner != owner or chapter.deleted:
                    continue
                self._touch_locked(chapter)
                result.append({
                    "chapter_id": chapter.chapter_id,
                    "state": chapter.state,
                    "segments": len(chapter.segments),
                    "seconds": float(sum(seg["seconds"] for seg in chapter.segments)),
                    "bytes": chapter.byte_count,
                    "origin": copy.deepcopy(chapter.origin),
                    "starts": list(chapter.starts),
                    "error": chapter.error,
                })
            return result

    def begin(self, chapter_id, identity: Mapping, spans: list, boundaries: list[str]) -> None:
        self._check_open()
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get(chapter_id)
            if chapter.state != "queued":
                raise ValueError("Kapitel wurde bereits begonnen oder ist beendet.")
            if not isinstance(identity, Mapping):
                raise ValueError("identity muss ein Objekt (Mapping/dict) sein.")
            identity_value = _json_clone(identity, "identity")
            if not isinstance(spans, list) or not spans:
                raise ValueError("spans muss eine nicht leere Liste sein.")
            starts = [_span_start(span) for span in spans]
            if not isinstance(boundaries, list) or len(boundaries) != len(spans):
                raise ValueError("boundaries muss zur Anzahl der spans passen.")
            if any(not isinstance(item, str) for item in boundaries):
                raise ValueError("boundaries darf nur Zeichenketten enthalten.")
            try:
                spans_copy = copy.deepcopy(spans)
            except Exception as exc:  # noqa: BLE001 - invalid caller input
                raise ValueError("spans konnten nicht kopiert werden.") from exc
            old_state = chapter.state
            chapter.identity = identity_value
            chapter.spans = spans_copy
            chapter.boundaries = list(boundaries)
            chapter.starts = starts
            chapter.state = "rendering"
            self._touch_locked(chapter)
            try:
                self._write_manifest(chapter)
            except Exception:
                chapter.state = old_state
                chapter.identity = {}
                chapter.spans = []
                chapter.boundaries = []
                chapter.starts = []
                raise

    def append(self, chapter_id, index, chunks) -> None:
        self._check_open()
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get(chapter_id)
            if chapter.state != "rendering":
                raise ValueError("Kapitel ist nicht im Rendering-Zustand.")
            if chapter.pending is not None:
                raise ValueError("Ein Segment dieses Kapitels wird bereits geschrieben.")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise ValueError("Segmentindex muss eine nicht negative Ganzzahl sein.")
            if index != len(chapter.segments):
                raise ValueError("Segmente müssen lückenlos und in Reihenfolge geschrieben werden.")
            if index >= len(chapter.spans):
                raise ValueError("Segmentindex liegt außerhalb der geplanten spans.")
            if not chapter.dir.is_dir():
                raise ValueError("Kapitelverzeichnis fehlt.")
            directory = chapter.dir
            chapter.pending = index
            self._touch_locked(chapter)
        file_name = f"seg-{index:06d}.pcm"
        final_path = directory / file_name
        tmp_path = directory / f".{file_name}.{secrets.token_hex(4)}.tmp"
        reserved = 0
        handle = None
        registered = False
        try:
            try:
                iterator = iter(chunks)
            except TypeError as exc:
                raise ValueError("chunks muss ein Iterable von (bytes, rate) sein.") from exc
            chunk_meta: list[dict] = []
            whole = hashlib.sha256()
            total_bytes = 0
            seconds = 0.0
            handle = open(tmp_path, "wb")
            try:
                with self._lock:
                    self._check_open()
                    self._temp_handles[str(tmp_path)] = handle
                    registered = True
                for item in iterator:
                    pcm, rate = _parse_chunk(item)
                    with self._lock:
                        self._check_open()
                        current = self._chapters.get(chapter_id)
                        if (current is not chapter or chapter.deleted
                                or chapter.state != "rendering" or chapter.pending != index):
                            raise ValueError("Kapitel wurde abgebrochen oder gelöscht.")
                        self._check_chunk_capacity_locked(chapter, len(pcm))
                        self._temp_bytes += len(pcm)
                        self._temp_by_chapter[chapter_id] = (
                            self._temp_by_chapter.get(chapter_id, 0) + len(pcm)
                        )
                        self._unwritten_temp += len(pcm)
                        reserved += len(pcm)
                        try:
                            handle.write(pcm)
                        finally:
                            self._unwritten_temp = max(0, self._unwritten_temp - len(pcm))
                    whole.update(pcm)
                    total_bytes += len(pcm)
                    seconds += len(pcm) / 2.0 / float(rate)
                    chunk_meta.append({
                        "bytes": len(pcm),
                        "rate": rate,
                        "sha256": hashlib.sha256(pcm).hexdigest(),
                    })
                if not chunk_meta or total_bytes == 0:
                    raise ValueError("Segment enthält keine Audiodaten.")
                with self._lock:
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                with self._lock:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    self._temp_handles.pop(str(tmp_path), None)
                    registered = False
            with self._lock:
                self._check_open()
                current = self._chapters.get(chapter_id)
                if (current is not chapter or chapter.deleted or chapter.state != "rendering"
                        or chapter.pending != index):
                    raise ValueError("Kapitel wurde abgebrochen oder gelöscht.")
                os.replace(tmp_path, final_path)
                self._release_temp_locked(chapter_id, reserved)
                reserved = 0
                segment = {
                    "index": index,
                    "file": file_name,
                    "bytes": total_bytes,
                    "seconds": seconds,
                    "sha256": whole.hexdigest(),
                    "chunks": chunk_meta,
                }
                chapter.segments.append(segment)
                chapter.pending = None
                self._touch_locked(chapter)
        except BaseException:
            with self._lock:
                if registered and handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    self._temp_handles.pop(str(tmp_path), None)
                    registered = False
                if reserved:
                    self._release_temp_locked(chapter_id, reserved)
                if chapter.pending == index:
                    chapter.pending = None
                remove_dir = chapter.deleted and self._pins.get(chapter_id, 0) <= 0
                closed = self._closed
            try:
                tmp_path.unlink()
            except OSError:
                pass
            if remove_dir:
                _rmtree(directory)
            if closed:
                with self._lock:
                    self._purge_session_root_locked()
            raise

    def _release_temp_locked(self, chapter_id: str, amount: int) -> None:
        if amount <= 0:
            return
        self._temp_bytes = max(0, self._temp_bytes - amount)
        remaining = self._temp_by_chapter.get(chapter_id, 0) - amount
        if remaining > 0:
            self._temp_by_chapter[chapter_id] = remaining
        else:
            self._temp_by_chapter.pop(chapter_id, None)

    def finish(self, chapter_id, *, backend=None) -> None:
        self._check_open()
        chapter_id = _require_chapter_id(chapter_id)
        backend_value = _validate_backend(backend)
        with self._lock:
            chapter = self._get(chapter_id)
            if chapter.state != "rendering":
                raise ValueError("Kapitel ist nicht im Rendering-Zustand.")
            if chapter.pending is not None:
                raise ValueError("Ein Segment dieses Kapitels wird noch geschrieben.")
            if not chapter.segments:
                raise ValueError("Kapitel enthält keine fertigen Segmente.")
            if len(chapter.segments) != len(chapter.spans):
                raise ValueError("Kapitel ist unvollständig: Anzahl Segmente passt nicht zu spans.")
            if [seg["index"] for seg in chapter.segments] != list(range(len(chapter.segments))):
                raise ValueError("Segmentindizes sind nicht lückenlos.")
            self._verify_chapter(chapter)
            if self.min_free_bytes > 0:
                free_now = self._free_bytes()
                if free_now is None:
                    raise ValueError("Freier Speicherplatz konnte nicht ermittelt werden.")
                if free_now < self.min_free_bytes:
                    raise ValueError("Nicht genügend freier Speicherplatz für Kapitel.")
            ready_total = self._total_ready_bytes_locked() + chapter.byte_count
            need = 0
            if self.max_total_bytes is not None and ready_total > self.max_total_bytes:
                need = ready_total - self.max_total_bytes
            victims: list[_Chapter] = []
            if need > 0:
                freed = 0
                for candidate in self._evictable_locked(chapter.chapter_id):
                    victims.append(candidate)
                    freed += candidate.byte_count
                    if freed >= need:
                        break
                if freed < need:
                    raise ValueError("Speicherkontingent für fertige Kapitel ist erschöpft.")
            old_backend = chapter.backend
            chapter.state = "ready"
            chapter.error = ""
            chapter.backend = backend_value
            self._touch_locked(chapter)
            try:
                self._write_manifest(chapter)
            except Exception:
                chapter.state = "rendering"
                chapter.backend = old_backend
                raise
            # Free old unused takes only after the new take is atomically complete.
            self._evict_locked(victims)

    def fail(self, chapter_id, error) -> None:
        self._check_open()
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get(chapter_id)
            if chapter.state not in ("queued", "rendering"):
                raise ValueError("Nur laufende Kapitel können fehlschlagen.")
            chapter.error = _sanitize_error(error)
            chapter.state = "failed"
            chapter.pending = None
            chapter.segments = []
            # A failed take must not keep raw PCM on disk; keep only metadata/error in RAM.
            _rmtree(chapter.dir)
            chapter.dir.mkdir(parents=True, exist_ok=True)
            self._write_manifest(chapter)

    def cancel(self, owner, chapter_id) -> None:
        self._check_open()
        owner = _require_owner(owner)
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get_owned(owner, chapter_id)
            if chapter.state not in ("queued", "rendering"):
                raise ValueError("Nur wartende oder laufende Kapitel können abgebrochen werden.")
            chapter.state = "cancelled"
            chapter.error = ""
            chapter.pending = None
            chapter.segments = []
            _rmtree(chapter.dir)
            chapter.dir.mkdir(parents=True, exist_ok=True)
            self._write_manifest(chapter)

    def delete(self, owner, chapter_id) -> None:
        self._check_open()
        owner = _require_owner(owner)
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get_owned(owner, chapter_id)
            chapter.deleted = True
            chapter.pending = None
            del self._chapters[chapter_id]
            if self._pins.get(chapter_id, 0) <= 0:
                _rmtree(chapter.dir)

    def compatible(self, owner, chapter_id, model, voice_id, *, backend=None) -> bool:
        """Compare current model/reference/runtime with the finished take's identity (no model load)."""
        self._check_open()
        owner = _require_owner(owner)
        chapter_id = _require_chapter_id(chapter_id)
        if not isinstance(model, (str, Mapping)):
            raise ValueError("model muss ein Modellobjekt oder eine Modell-ID sein.")
        if voice_id is not None and not isinstance(voice_id, str):
            raise ValueError("voice_id muss eine Zeichenkette sein.")
        backend_value = _validate_backend(backend)
        with self._lock:
            self._check_open()
            chapter = self._get_owned(owner, chapter_id)
            if chapter.state != "ready":
                raise ValueError("Kapitel ist nicht fertig und kann nicht wiedergegeben werden.")
            stored = {key: chapter.identity.get(key) for key in _COMPATIBLE_IDENTITY_KEYS}
            stored_backend = chapter.backend
        if stored_backend != backend_value or stored_backend == "unknown":
            return False
        if isinstance(model, str):
            candidates = [model]
            resolved = _load_catalog_entry(model)
            if resolved is not None:
                candidates.append(resolved)
        else:
            candidates = [model]
        for candidate in candidates:
            current = take_identity(candidate, voice_id, "", None, None, None, None)
            if all(stored[key] is not None and stored[key] == current[key]
                   for key in _COMPATIBLE_IDENTITY_KEYS):
                return True
        return False

    def open_replay(self, owner, chapter_id, segment_index, *, cancel=None) -> _ChapterReplay:
        self._check_open()
        owner = _require_owner(owner)
        chapter_id = _require_chapter_id(chapter_id)
        _check_cancel_event(cancel)
        with self._lock:
            self._check_open()
            chapter = self._get_owned(owner, chapter_id)
            if chapter.state != "ready":
                raise ValueError("Kapitel ist nicht fertig und kann nicht wiedergegeben werden.")
            if isinstance(segment_index, bool) or not isinstance(segment_index, int):
                raise ValueError("Segmentindex muss eine Ganzzahl sein.")
            if segment_index < 0 or segment_index >= len(chapter.segments):
                raise ValueError("Segmentindex liegt außerhalb des Kapitels.")
            _raise_if_cancelled(cancel)
            # Pin before verification so concurrent delete/eviction cannot remove the files.
            self._pins[chapter_id] = self._pins.get(chapter_id, 0) + 1
            self._touch_locked(chapter)
        try:
            # Full verification runs without the global store lock, against pinned files only.
            self._verify_manifest_locked(chapter, cancel=cancel)
            self._verify_chapter(chapter, cancel=cancel)
            _raise_if_cancelled(cancel)
            with self._lock:
                self._check_open()
                return _ChapterReplay(self, chapter, segment_index)
        except BaseException:
            with self._lock:
                self._release_pin(chapter)
            raise

    # -- internals -------------------------------------------------------------------
    def _get(self, chapter_id: str) -> _Chapter:
        chapter = self._chapters.get(chapter_id)
        if chapter is None or chapter.deleted:
            raise ValueError("Kapitel nicht gefunden.")
        return chapter

    def _get_owned(self, owner: str, chapter_id: str) -> _Chapter:
        chapter = self._chapters.get(chapter_id)
        if chapter is None or chapter.deleted or chapter.owner != owner:
            raise ValueError("Kapitel nicht gefunden.")
        return chapter

    def _release_pin(self, chapter: _Chapter) -> None:
        chapter_id = chapter.chapter_id
        count = self._pins.get(chapter_id, 0)
        if count <= 0:
            return
        count -= 1
        if count > 0:
            self._pins[chapter_id] = count
            return
        self._pins.pop(chapter_id, None)
        if chapter.deleted and not self._closed:
            _rmtree(chapter.dir)

    def _manifest_data(self, chapter: _Chapter) -> dict:
        return {
            "version": MANIFEST_VERSION,
            "chapter_id": chapter.chapter_id,
            "owner_hash": hashlib.sha256(chapter.owner.encode("utf-8")).hexdigest(),
            "state": chapter.state,
            "identity": copy.deepcopy(chapter.identity),
            "origin": copy.deepcopy(chapter.origin),
            "boundaries": list(chapter.boundaries),
            "starts": list(chapter.starts),
            "segments": copy.deepcopy(chapter.segments),
            "backend": chapter.backend,
        }

    def _write_manifest(self, chapter: _Chapter) -> None:
        chapter.dir.mkdir(parents=True, exist_ok=True)
        manifest = chapter.dir / "manifest.json"
        tmp = chapter.dir / f".manifest.{secrets.token_hex(4)}.tmp"
        payload = json.dumps(self._manifest_data(chapter), ensure_ascii=False, allow_nan=False)
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, manifest)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _manifest_expected(self, chapter: _Chapter) -> dict:
        """Plain comparable manifest view without deep copies (chapter data is immutable once ready)."""
        return {
            "version": MANIFEST_VERSION,
            "chapter_id": chapter.chapter_id,
            "owner_hash": hashlib.sha256(chapter.owner.encode("utf-8")).hexdigest(),
            "state": chapter.state,
            "identity": chapter.identity,
            "origin": chapter.origin,
            "boundaries": chapter.boundaries,
            "starts": chapter.starts,
            "segments": chapter.segments,
            "backend": chapter.backend,
        }

    def _verify_manifest_locked(self, chapter: _Chapter, cancel=None) -> None:
        _raise_if_cancelled(cancel)
        if len(chapter.spans) != len(chapter.segments):
            raise ValueError("Kapitel ist unvollständig: Anzahl spans und Segmente unterscheidet sich.")
        manifest_path = chapter.dir / "manifest.json"
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Kapitelmanifest fehlt oder ist beschädigt.") from exc
        _raise_if_cancelled(cancel)
        expected = self._manifest_expected(chapter)
        if len(expected.get("segments", [])) != len(chapter.spans):
            raise ValueError("Kapitelmanifest ist unvollständig.")
        if not isinstance(raw, dict) or raw != expected:
            raise ValueError("Kapitelmanifest stimmt nicht mit dem Kapitel überein.")

    def _verify_chapter(self, chapter: _Chapter, cancel=None) -> None:
        _raise_if_cancelled(cancel)
        if len(chapter.spans) != len(chapter.segments):
            raise ValueError("Kapitel ist unvollständig: Anzahl spans und Segmente unterscheidet sich.")
        for expected_index, segment in enumerate(chapter.segments):
            if segment.get("index") != expected_index:
                raise ValueError("Segmentindizes im Manifest sind nicht lückenlos.")
            _raise_if_cancelled(cancel)
            self._verify_segment(chapter, segment, cancel=cancel)

    def _verify_segment(self, chapter: _Chapter, segment: dict, cancel=None) -> None:
        path = chapter.dir / segment["file"]
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ValueError("Segmentdatei fehlt oder ist nicht lesbar.") from exc
        if size != int(segment["bytes"]):
            raise ValueError("Segmentdatei hat eine unerwartete Größe.")
        whole = hashlib.sha256()
        offset = 0
        try:
            with open(path, "rb") as handle:
                for meta in segment["chunks"]:
                    _raise_if_cancelled(cancel)
                    chunk_bytes = int(meta["bytes"])
                    chunk_hash = hashlib.sha256()
                    remaining = chunk_bytes
                    while remaining > 0:
                        _raise_if_cancelled(cancel)
                        block = handle.read(min(_VERIFY_BLOCK_BYTES, remaining))
                        if not block:
                            raise ValueError("Segmentdatei ist unvollständig.")
                        chunk_hash.update(block)
                        whole.update(block)
                        remaining -= len(block)
                    if chunk_hash.hexdigest() != meta["sha256"]:
                        raise ValueError("Chunk-Checksumme stimmt nicht.")
                    offset += chunk_bytes
        except OSError as exc:
            raise ValueError("Segmentdatei ist nicht lesbar.") from exc
        if offset != size:
            raise ValueError("Segmentdatei hat eine unerwartete Größe.")
        if whole.hexdigest() != segment["sha256"]:
            raise ValueError("Segment-Checksumme stimmt nicht.")

    @staticmethod
    def _read_file_slice(path: Path, offset: int, size: int) -> bytes:
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                data = handle.read(size)
        except OSError as exc:
            raise ValueError("Segmentdatei ist nicht lesbar.") from exc
        if len(data) != size:
            raise ValueError("Segmentdatei ist unvollständig.")
        return data

    def _iter_segment_chunks(self, chapter: _Chapter, segment: dict):
        path = chapter.dir / segment["file"]
        try:
            handle = open(path, "rb")
        except OSError as exc:
            raise ValueError("Segmentdatei fehlt oder ist nicht lesbar.") from exc
        try:
            for meta in segment["chunks"]:
                with self._lock:
                    if self._closed:
                        raise ValueError("ChapterStore wurde beendet.")
                size = int(meta["bytes"])
                parts: list[bytes] = []
                remaining = size
                while remaining > 0:
                    block = handle.read(remaining)
                    if not block:
                        break
                    parts.append(block)
                    remaining -= len(block)
                if remaining:
                    raise ValueError("Segmentdatei ist unvollständig.")
                data = parts[0] if len(parts) == 1 else b"".join(parts)
                if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                    raise ValueError("Chunk-Checksumme stimmt nicht.")
                yield data, int(meta["rate"])
        finally:
            try:
                handle.close()
            except OSError:
                pass
