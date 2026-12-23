"""Session-scoped lossless chapter store (in-memory metadata, session lock only).

Chapters live in memory with no raw PCM payloads, manifests or segment files; the
only filesystem artifact is a per-instance session directory holding ``session.lock``
for cross-process cleanup. Access is isolated by an opaque owner token supplied by the
service; the token is never written to disk. The controller streams rendered audio
directly into the persistent prepared WAV writer.

``shutdown`` scrubs leftover contents and removes the session directory and lock as
soon as nothing else holds them.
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

MAX_ERROR_CHARS = 400
MAX_TERMINAL_CHAPTERS = 16
_TERMINAL_STATES = frozenset({"failed", "cancelled"})
_SESSION_PREFIX = "session-"
_LOCK_FILE = "session.lock"
_ORPHAN_GRACE_SECONDS = 60.0
_FULL_HASH_LIMIT = 8 * 1024 * 1024
_MAX_LOCK_ATTEMPTS = 8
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
        "starts", "segments", "error", "deleted", "last_access", "pending", "backend",
    )

    def __init__(self, chapter_id: str, owner: str, origin, last_access: float) -> None:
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
        self.last_access = last_access
        self.pending: int | None = None
        self.backend: str | None = None

    @property
    def byte_count(self) -> int:
        return int(sum(seg["bytes"] for seg in self.segments))


class ChapterStore:
    """Session-scoped in-memory chapter metadata store with a lock directory."""

    def __init__(self, root: str | Path | None = None, *,
                 clock=time.monotonic, on_remove=None) -> None:
        if not callable(clock):
            raise ValueError("clock muss aufrufbar sein.")
        self._clock = clock
        self._on_remove = on_remove if callable(on_remove) else None
        base = Path(root) if root is not None else (CACHE_DIR / "chapter_store")
        base.mkdir(parents=True, exist_ok=True)
        self._base = base
        self._remove_base = root is None
        self._lock = threading.RLock()
        self._chapters: dict[str, _Chapter] = {}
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

    def shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for chapter in list(self._chapters.values()):
                chapter.deleted = True
            self._chapters.clear()
            handle = self._lock_handle
            self._lock_handle = None
            if handle is not None:
                _unlock_file(handle)
            _remove_session_dir(self._root, self._root / _LOCK_FILE)
        with _ACTIVE_LOCK:
            _ACTIVE_DIRS.discard(self._root.resolve())
        if self._remove_base:
            try:
                self._base.rmdir()
            except OSError:
                pass

    # -- access clock and terminal pruning (lock held) ------------------------------
    def _next_access(self) -> float:
        try:
            return float(self._clock())
        except (TypeError, ValueError):
            return time.monotonic()

    def _touch_locked(self, chapter: _Chapter) -> None:
        chapter.last_access = self._next_access()

    def _prune_terminal_locked(self, keep_id: str) -> None:
        terminal = [
            chapter for chapter in self._chapters.values()
            if chapter.state in _TERMINAL_STATES and not chapter.deleted
        ]
        overflow = len(terminal) - MAX_TERMINAL_CHAPTERS
        if overflow <= 0:
            return
        terminal.sort(key=lambda item: (item.last_access, item.chapter_id))
        victims = [item for item in terminal if item.chapter_id != keep_id][:overflow]
        removed = []
        for victim in victims:
            victim.deleted = True
            self._chapters.pop(victim.chapter_id, None)
            removed.append(victim.chapter_id)
        if removed:
            self._notify_removed_locked(removed)

    def _notify_removed_locked(self, chapter_ids: list[str]) -> None:
        callback = self._on_remove
        if callback is None:
            return
        for chapter_id in chapter_ids:
            try:
                callback(chapter_id)
            except Exception:  # noqa: BLE001 - listener must never break store operations
                pass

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
            chapter = _Chapter(chapter_id, owner, origin_value, self._next_access())
            self._chapters[chapter_id] = chapter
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
            chapter.identity = identity_value
            chapter.spans = spans_copy
            chapter.boundaries = list(boundaries)
            chapter.starts = starts
            chapter.state = "rendering"
            self._touch_locked(chapter)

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
            chapter.pending = index
            self._touch_locked(chapter)
        total_bytes = 0
        seconds = 0.0
        try:
            try:
                iterator = iter(chunks)
            except TypeError as exc:
                raise ValueError("chunks muss ein Iterable von (bytes, rate) sein.") from exc
            for item in iterator:
                pcm, rate = _parse_chunk(item)
                with self._lock:
                    self._check_open()
                    current = self._chapters.get(chapter_id)
                    if (current is not chapter or chapter.deleted
                            or chapter.state != "rendering" or chapter.pending != index):
                        raise ValueError("Kapitel wurde abgebrochen oder gelöscht.")
                    total_bytes += len(pcm)
                    seconds += len(pcm) / 2.0 / float(rate)
            if total_bytes == 0:
                raise ValueError("Segment enthält keine Audiodaten.")
            with self._lock:
                self._check_open()
                current = self._chapters.get(chapter_id)
                if (current is not chapter or chapter.deleted or chapter.state != "rendering"
                        or chapter.pending != index):
                    raise ValueError("Kapitel wurde abgebrochen oder gelöscht.")
                chapter.segments.append({
                    "index": index,
                    "bytes": total_bytes,
                    "seconds": seconds,
                })
                chapter.pending = None
                self._touch_locked(chapter)
        except BaseException:
            with self._lock:
                if chapter.pending == index:
                    chapter.pending = None
            raise

    def _check_finish_preconditions_locked(self, chapter: _Chapter) -> None:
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

    def finish(self, chapter_id, *, backend=None) -> None:
        self._check_open()
        chapter_id = _require_chapter_id(chapter_id)
        backend_value = _validate_backend(backend)
        with self._lock:
            self._check_open()
            chapter = self._get(chapter_id)
            self._check_finish_preconditions_locked(chapter)
            chapter.state = "ready"
            chapter.error = ""
            chapter.backend = backend_value
            self._touch_locked(chapter)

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
            self._prune_terminal_locked(chapter_id)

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
            self._prune_terminal_locked(chapter_id)

    def delete(self, owner, chapter_id) -> None:
        self._check_open()
        owner = _require_owner(owner)
        chapter_id = _require_chapter_id(chapter_id)
        with self._lock:
            chapter = self._get_owned(owner, chapter_id)
            chapter.deleted = True
            chapter.pending = None
            del self._chapters[chapter_id]
            self._notify_removed_locked([chapter_id])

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
