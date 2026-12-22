"""Process-wide, opt-in performance diagnostics for adapters and playback.

Recording is a no-op unless ``REALTTS_PERFORMANCE_LOG`` is set.  Set it to
``1``/``true`` for ``logs/performance.jsonl`` or to a file/directory path.
GPU sampling starts lazily only when diagnostics are enabled and can be
disabled with ``REALTTS_PERFORMANCE_GPU=0``.  No external process is started
while diagnostics are off.
"""

from __future__ import annotations

import atexit
import json
import math
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .paths import LOGS_DIR

ENV_VAR = "REALTTS_PERFORMANCE_LOG"
GPU_ENV_VAR = "REALTTS_PERFORMANCE_GPU"
MAX_EVENTS = 2000
MAX_LOG_BYTES = 2 * 1024 * 1024

_EVENT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SAFE_UUID_RE = re.compile(r"^(GPU|MIG)-[A-Za-z0-9_.:-]{1,80}$")

_lock = threading.RLock()
_ring: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
_path: Path | None = None
_handle = None
_gpu_monitor = None
_gpu_started = False
_context = threading.local()


def _configured_path() -> Path | None:
    raw = os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    if lowered in {"0", "false", "no", "off"}:
        return None
    if lowered in {"1", "true", "yes", "on"}:
        return LOGS_DIR / "performance.jsonl"
    candidate = Path(raw).expanduser()
    if candidate.is_dir() or raw.endswith(("/", "\\")):
        return candidate / "performance.jsonl"
    return candidate


def enabled() -> bool:
    return _configured_path() is not None


def current_utterance_id() -> str | None:
    value = getattr(_context, "utterance_id", None)
    return value if isinstance(value, str) and _SAFE_ID_RE.fullmatch(value) else None


def set_utterance_id(utterance_id: str | None) -> None:
    """Bind subsequent records on this thread to a safe utterance id."""
    if isinstance(utterance_id, str) and _SAFE_ID_RE.fullmatch(utterance_id):
        _context.utterance_id = utterance_id
    else:
        _context.utterance_id = None


def clear_utterance_id() -> None:
    _context.utterance_id = None


@contextmanager
def utterance(utterance_id: str | None) -> Iterator[None]:
    previous = current_utterance_id()
    set_utterance_id(utterance_id)
    try:
        yield
    finally:
        set_utterance_id(previous)


def _close_handle_locked() -> None:
    global _handle, _path
    handle, _handle = _handle, None
    _path = None
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass


def _rotate_locked(path: Path) -> None:
    global _handle
    if _handle is not None:
        try:
            _handle.close()
        except OSError:
            pass
        _handle = None
    backup = path.with_name(path.name + ".1")
    try:
        os.replace(path, backup)
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    _handle = path.open("a", encoding="utf-8")


def _write(path: Path, entry: dict[str, Any]) -> None:
    global _handle, _path
    with _lock:
        if _path != path:
            _close_handle_locked()
            _ring.clear()
            _path = path
        _ring.append(entry)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if _handle is None:
                _handle = path.open("a", encoding="utf-8")
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            if _handle.tell() + len(line.encode("utf-8")) > MAX_LOG_BYTES:
                _rotate_locked(path)
            _handle.write(line)
            _handle.flush()
        except OSError:
            pass


def _ensure_gpu() -> None:
    global _gpu_started, _gpu_monitor
    raw = os.environ.get(GPU_ENV_VAR, "1").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return
    with _lock:
        if _gpu_started:
            return
        _gpu_started = True
    try:
        from .hardware import GpuMonitor

        monitor = GpuMonitor(
            on_sample=lambda sample: record("gpu_sample", **sample),
            interval=1.0,
        )
        with _lock:
            _gpu_monitor = monitor
        monitor.start()
    except Exception:  # noqa: BLE001 - diagnostics must never break synthesis
        with _lock:
            _gpu_started = False
            _gpu_monitor = None


def record(event: str, **numeric_fields: Any) -> None:
    """Append one diagnostic event. Disabled by default; never raises."""
    try:
        _record(event, **numeric_fields)
    except Exception:  # noqa: BLE001 - diagnostics must never break synthesis or playback
        pass


def _record(event: str, **numeric_fields: Any) -> None:
    path = _configured_path()
    if path is None:
        return
    if not isinstance(event, str) or not _EVENT_RE.fullmatch(event.strip()):
        return
    event = event.strip()

    fields: dict[str, Any] = {}
    for key, value in numeric_fields.items():
        if key == "utterance_id":
            continue
        if key == "gpu_uuid":
            if isinstance(value, str) and _SAFE_UUID_RE.fullmatch(value):
                fields[key] = value
            continue
        if isinstance(value, bool):
            fields[key] = 1 if value else 0
        elif isinstance(value, int):
            fields[key] = value
        elif isinstance(value, float):
            if math.isfinite(value):
                fields[key] = value
        # Other field types (text, paths, objects) are deliberately ignored.

    uid = numeric_fields.get("utterance_id")
    if uid is None:
        uid = current_utterance_id()
    if isinstance(uid, str) and _SAFE_ID_RE.fullmatch(uid):
        fields["utterance_id"] = uid

    entry: dict[str, Any] = {"event": event, "t": time.monotonic()}
    entry.update(fields)
    _write(path, entry)
    _ensure_gpu()


def events() -> list[dict[str, Any]]:
    with _lock:
        return [dict(item) for item in _ring]


def shutdown() -> None:
    """Stop the GPU sampler and close the log handle."""
    global _gpu_monitor, _gpu_started
    with _lock:
        monitor, _gpu_monitor = _gpu_monitor, None
        _gpu_started = True  # keep a concurrent record() from restarting while stopping
        _close_handle_locked()
    if monitor is not None:
        try:
            monitor.stop()
        except Exception:  # noqa: BLE001 - shutdown must be best effort
            pass
    with _lock:
        _gpu_started = False


def reset() -> None:
    """Shutdown and clear in-memory state (useful for tests)."""
    shutdown()
    with _lock:
        _ring.clear()
    clear_utterance_id()


atexit.register(shutdown)
