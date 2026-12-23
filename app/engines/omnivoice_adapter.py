"""OmniVoice adapter (k2-fsa/OmniVoice) via the native omnivoice.cpp GGUF runtime.

Uses the resident ``tts-server`` binary (model stays loaded, OpenAI-compatible loopback API)
so sentence segments synthesize without a model reload between them. Falls back across the
backend chain without retrying a backend that failed already in this session; the verified
server binary is required (fail closed when missing). Supports voice cloning from a
reference clip (transcript required) and voice-design presets (fixed taxonomy tags; random
seed per synthesis unless overridden). Output: 24 kHz mono s16le.

Backend selection (``REALTTS_OMNIVOICE_BACKEND``):
- ``auto`` (default): CUDA -> Vulkan; CUDA is selected only after the verified external plugin
  and an sm_75 device check. There is no automatic CPU fallback for GPU models.
- ``vulkan``: explicit Vulkan only; no CPU fallback.
- ``cpu``: CPU only (manual switch; the only way to run OmniVoice on CPU).
- ``cuda``: explicit CUDA -> Vulkan, same verified plugin/device checks; no CPU fallback.
  A failed backend is skipped for the rest of the session.
"""

from __future__ import annotations

import atexit
import base64
import hashlib
import io
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Iterator

from core import clones, designs, generation as generation_options, paths, performance
from core.util import is_link_path as _is_link_path
from .base import LOAD_CANCELLED_MESSAGE, AudioChunk, EngineError, LoadCancelled, TTSEngine, Voice

_SAMPLE_RATE = 24000
_REF_TEMP_PREFIX = ".omnivoice-ref-"
_REF_TEMP_LOCK = threading.Lock()
_ACTIVE_REF_TEMP_DIRS: set[str] = set()


def _reference_temp_dir(temp_dirs: list[Path]) -> Path:
    """Per-request reference files stay inside the portable cache folder."""
    if temp_dirs:
        return temp_dirs[0]
    cache = Path(paths.CACHE_DIR)
    with _REF_TEMP_LOCK:
        cache.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=_REF_TEMP_PREFIX, dir=str(cache)))
        _ACTIVE_REF_TEMP_DIRS.add(path.name)
    temp_dirs.append(path)
    return path


def _discard_reference_temp_dirs(temp_dirs: list[Path]) -> None:
    for path in temp_dirs:
        with _REF_TEMP_LOCK:
            _ACTIVE_REF_TEMP_DIRS.discard(path.name)
        shutil.rmtree(path, ignore_errors=True)
    temp_dirs.clear()


def _cleanup_stale_reference_dirs() -> None:
    """Remove reference temp dirs left in the portable cache by a killed process."""
    cache = Path(paths.CACHE_DIR)
    if _is_link_path(cache):
        return
    with _REF_TEMP_LOCK:
        try:
            entries = list(cache.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.name.startswith(_REF_TEMP_PREFIX) or entry.name in _ACTIVE_REF_TEMP_DIRS:
                continue
            try:
                if entry.is_dir() and not _is_link_path(entry):
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass


_CREATE_NO_WINDOW = 0x08000000
_GPU_CRASH_CODES = {0xC0000005, 0xC0000409, 0xC0000374}
_CANCEL_POLL = 0.05
_SERVER_READY_TIMEOUT = 30.0
_CHUNK_BYTES = 24000  # 0.5 s mono s16le at 24 kHz
_SERVER_LOG_LIMIT = 2 * 1024 * 1024
_RESTART_REASON_CODES = {
    "none": 0,
    "cancel": 1,
    "server_error": 2,
    "server_exit": 3,
    "gpu_crash": 4,
}
_BACKEND_ENV = "REALTTS_OMNIVOICE_BACKEND"
_BACKEND_MODES = frozenset({"auto", "vulkan", "cpu", "cuda"})
_KNOWN_BACKENDS = frozenset({"cuda", "vulkan", "cpu"})
_TARGET_CUDA_SM = "7.5"
_NVIDIA_REQUIRED = (
    ("cublas", ("cublas64_12.dll", "cublasLt64_12.dll")),
    ("cuda_runtime", ("cudart64_12.dll",)),
)
_NVIDIA_DLL_NAMES = frozenset(
    name for _, names in _NVIDIA_REQUIRED for name in names
)
_LM_BACKEND_RE = re.compile(rb"\[Load\]\s+LM backend:\s+([A-Za-z0-9_]+)")
_CODEC_BACKEND_RE = re.compile(rb"\[PipelineCodec\][^\r\n]*\bbackend=([A-Za-z0-9_]+)")


def _backend_from_device(device: str) -> str:
    lowered = device.strip().lower()
    if lowered.startswith("cuda"):
        return "cuda"
    if lowered.startswith("vulkan"):
        return "vulkan"
    if lowered == "cpu":
        return "cpu"
    return "unknown"


def _backend_from_log(data: bytes) -> str | None:
    """Return the last LM backend named in native log text, or None when absent."""
    matches = _LM_BACKEND_RE.findall(data)
    if not matches:
        return None
    return _backend_from_device(matches[-1].decode("ascii", "replace"))


def _codec_from_log(data: bytes) -> str | None:
    matches = _CODEC_BACKEND_RE.findall(data)
    if not matches:
        return None
    return _backend_from_device(matches[-1].decode("ascii", "replace"))


def _env_pop(env: dict[str, str], key: str) -> None:
    for name in [name for name in env if name.upper() == key.upper()]:
        env.pop(name, None)


def _env_set(env: dict[str, str], key: str, value: str) -> None:
    _env_pop(env, key)
    env[key] = value


def _env_get(env: dict[str, str], key: str) -> str | None:
    for name, value in env.items():
        if name.upper() == key.upper():
            return value
    return None


def _is_qwen_ggml_dir(entry: str) -> bool:
    """True for Qwen/RealtimeTTS native DLL directories that must stay out of child PATH."""
    normalized = entry.replace("/", "\\").lower()
    if "qwentts_cpp" in normalized or "realtimetts_qwen" in normalized:
        return True
    try:
        return (Path(entry) / "qwen.dll").is_file()
    except OSError:
        return False


def _is_plugin_path_entry(entry: str, plugin_dir: Path | None) -> bool:
    normalized = entry.replace("/", "\\").rstrip("\\").lower()
    if plugin_dir is not None:
        try:
            target = str(plugin_dir.resolve()).replace("/", "\\").rstrip("\\").lower()
            if normalized == target:
                return True
        except OSError:
            pass
    try:
        return (Path(entry) / "ggml-cuda.dll").is_file()
    except OSError:
        return False


def _is_toolkit_dir(entry: str, toolkit_bins: tuple[str, ...]) -> bool:
    normalized = entry.replace("/", "\\").rstrip("\\").lower()
    if any(normalized == value or normalized.startswith(value + "\\") for value in toolkit_bins):
        return True
    if "\\toolchain\\cuda" in normalized:
        return True
    return bool(re.search(r"\\cuda[-_]?v?\d+(?:\.\d+)?\\bin(?:\\|$)", normalized))


def _clean_child_path(value: str, toolkit_bins: tuple[str, ...] = ()) -> list[str]:
    entries = [entry for entry in value.split(os.pathsep) if entry.strip()]
    return [entry for entry in entries
            if not _is_qwen_ggml_dir(entry) and not _is_toolkit_dir(entry, toolkit_bins)]


def _relative_plugin_path(plugin: Path, exe_dir: Path) -> str:
    """Return an ANSI-safe plugin path; use an ASCII relative path when the full path is not ASCII."""
    plugin_resolved = plugin.resolve()
    absolute = str(plugin_resolved)
    if absolute.isascii():
        return absolute
    exe_resolved = exe_dir.resolve()
    try:
        relative = os.path.relpath(str(plugin_resolved), str(exe_resolved))
    except ValueError:
        relative = ""
    if relative and relative.isascii() and not os.path.isabs(relative):
        try:
            if (exe_resolved / relative).resolve() == plugin_resolved:
                return relative
        except OSError:
            pass
    raise _BackendUnavailable("plugin_path")


def _safe_directory(base: Path, parts: tuple[str, ...]) -> Path | None:
    current = base
    try:
        resolved_base = base.resolve()
    except OSError:
        return None
    for part in parts:
        current = current / part
        if _is_link_path(current) or not current.is_dir():
            return None
    try:
        resolved = current.resolve()
    except OSError:
        return None
    expected = resolved_base.joinpath(*parts)
    if os.path.normcase(str(resolved)) != os.path.normcase(str(expected)):
        return None
    return current


def _verified_nvidia_dirs(root: Path, exe_dir: Path | None,
                          extra_exe_dirs: tuple[Path, ...] = ()) -> list[Path] | None:
    """Require the three regular embedded NVIDIA DLLs; reject links, escapes and EXE-dir copies."""
    raw_root = Path(root)
    if _is_link_path(raw_root) or not raw_root.is_dir():
        return None
    try:
        root_path = raw_root.resolve()
    except OSError:
        return None
    checked_dirs: list[Path] = []
    if exe_dir is not None:
        checked_dirs.append(Path(exe_dir))
    checked_dirs.extend(Path(path) for path in extra_exe_dirs)
    for exe_path in checked_dirs:
        try:
            if _is_link_path(exe_path) or not exe_path.is_dir():
                return None
        except OSError:
            return None
        for name in _NVIDIA_DLL_NAMES:
            candidate = exe_path / name
            if candidate.exists() or _is_link_path(candidate):
                return None
    dirs: list[Path] = []
    base_parts = ("python_embeded", "Lib", "site-packages", "nvidia")
    for package, names in _NVIDIA_REQUIRED:
        directory = _safe_directory(root_path, base_parts + (package, "bin"))
        if directory is None:
            return None
        for name in names:
            candidate = directory / name
            if _is_link_path(candidate) or not candidate.is_file():
                return None
            try:
                resolved_file = candidate.resolve()
            except OSError:
                return None
            expected = directory.resolve() / name
            if os.path.normcase(str(resolved_file)) != os.path.normcase(str(expected)):
                return None
        dirs.append(directory.resolve())
    return dirs


def _cuda_device_supported() -> bool:
    """Probe CUDA eligibility; require one unredirected GPU with compute capability 7.5."""
    if "CUDA_VISIBLE_DEVICES" in os.environ:
        return False
    try:
        completed = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=8,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception:  # noqa: BLE001 - no usable device probe means CUDA is not eligible
        return False
    if completed.returncode != 0:
        return False
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    return lines[0] == _TARGET_CUDA_SM


def _is_text_model_error(message: str) -> bool:
    """Classify errors caused by text/voice/model input; these must not trigger a retry."""
    lowered = message.lower()
    if lowered.startswith("http "):
        code = lowered[5:8]
        if code.isdigit():
            return 400 <= int(code) < 500 and int(code) not in (408, 429)
    if "stimmvorgabe ungültig" in lowered or "referenzstimme" in lowered:
        return True
    if "instruct" in lowered and ("vocabulary" in lowered or "unsupported" in lowered):
        return True
    if "ref" in lowered and ("text" in lowered or "wav" in lowered or "referenz" in lowered):
        return True
    if "ungültige generierungseinstellungen" in lowered:
        return True
    if any(key in lowered for key in (
        "modell", "model", "gguf", "tokenizer", "bpe", "vocab", "sprache", "seed",
    )):
        return not any(gpu in lowered for gpu in ("cuda", "cublas", "cudnn", "gpu", "vulkan"))
    return False


def _backend_flags(prefix: str, backend: str) -> dict[str, int]:
    name = backend if backend in _KNOWN_BACKENDS else "unknown"
    return {
        f"{prefix}_cuda": 1 if name == "cuda" else 0,
        f"{prefix}_vulkan": 1 if name == "vulkan" else 0,
        f"{prefix}_cpu": 1 if name == "cpu" else 0,
        f"{prefix}_unknown": 1 if name == "unknown" else 0,
    }


class _UntrustedRuntimeError(EngineError):
    pass


class _BackendUnavailable(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _TextModelError(RuntimeError):
    pass


def _is_native_crash(returncode: int | None) -> bool:
    return returncode is not None and (int(returncode) & 0xFFFFFFFF) in _GPU_CRASH_CODES


# Native children (resident tts-server) tracked process-wide so they are killed on
# interpreter exit even if a daemon worker is still blocked in load/synthesis.
_CHILDREN_LOCK = threading.Lock()
_CHILDREN: set[subprocess.Popen] = set()


def _track_child(proc: subprocess.Popen) -> None:
    with _CHILDREN_LOCK:
        _CHILDREN.add(proc)


def _untrack_child(proc: subprocess.Popen) -> None:
    with _CHILDREN_LOCK:
        _CHILDREN.discard(proc)


def _terminate(proc: subprocess.Popen, grace: float = 1.5) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass


def _cleanup_children() -> None:
    with _CHILDREN_LOCK:
        procs = list(_CHILDREN)
        _CHILDREN.clear()
    for proc in procs:
        _terminate(proc, grace=0.5)


atexit.register(_cleanup_children)


class _ServerLogSink:
    """Bounded append-only log with one rotated backup (``.1``); size <= 2 MB per file."""

    def __init__(self, path: Path, limit: int = _SERVER_LOG_LIMIT) -> None:
        self.path = path
        self.limit = limit
        self.lock = threading.Lock()
        self.generation = 0
        self._size = 0
        self._handle: io.FileIO | None = path.open("ab", buffering=0)
        try:
            self._size = path.stat().st_size
        except OSError:
            self._size = 0

    @property
    def closed(self) -> bool:
        return self._handle is None

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self.lock:
            if self._handle is None:
                return
            if len(data) > self.limit:
                data = data[-self.limit:]
            if self._size > 0 and self._size + len(data) > self.limit:
                self._rotate_locked()
            if self._handle is None:
                return
            try:
                written = self._handle.write(data)
                self._size += written if written else 0
            except OSError:
                pass

    def _rotate_locked(self) -> None:
        old_size = self._size
        try:
            self._handle.close()
        except OSError:
            pass
        rotated = False
        try:
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            rotated = True
        except OSError:
            pass
        try:
            self._handle = self.path.open("ab", buffering=0)
            self._size = 0 if rotated else old_size
            if rotated:
                self.generation += 1
        except OSError:
            self._handle = None

    def close(self) -> None:
        with self.lock:
            if self._handle is not None:
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None


class _ServerLogHandle:
    """Child stdout handle for the resident server; parent keeps the pipe write end until stop."""

    def __init__(self, fd: int, sink: _ServerLogSink) -> None:
        self._fd = fd
        self._sink = sink
        self.closed = False

    def fileno(self) -> int:
        return self._fd

    def write(self, data: bytes) -> int:
        # In-process callers (test fakes) bypass the pipe and write straight to the sink.
        self._sink.write(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self._fd)
        except OSError:
            pass


def _pump_server_log(stream, sink: _ServerLogSink) -> None:
    try:
        fd = stream.fileno()
        while True:
            data = os.read(fd, 16384)
            if not data:
                break
            sink.write(data)
    except Exception:  # noqa: BLE001 - closing pipes during stop is expected
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _read_log_window(path: Path, offset: int, limit: int) -> tuple[bytes, int]:
    """Read new bytes from ``path`` starting at ``offset`` (clamped after truncation)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if offset > size:
                offset = 0
            if offset >= size:
                return b"", offset
            handle.seek(offset)
            data = handle.read(limit)
    except OSError:
        return b"", offset
    return data, offset + len(data)


class _ServerUnavailable(RuntimeError):
    pass


class _StartCancelled(Exception):
    pass


def _safe_error_label(exc: BaseException) -> str:
    """Return a log-safe error label without native/HTTP response details."""
    text = str(exc).strip()
    if text.startswith("HTTP "):
        return text.split(":", 1)[0].strip()
    if isinstance(exc, _ServerUnavailable):
        return "Server nicht verfügbar"
    if text.startswith("nicht bereit nach"):
        return text[:80]
    if text.startswith("tts-server beendete sich beim Start"):
        return text[:80]
    if text == "Port wird nicht von diesem Modell bedient":
        return text
    if text.startswith("OmniVoice-Warm-up"):
        return text
    return type(exc).__name__


class OmniVoiceAdapter(TTSEngine):
    engine_id = "omnivoice"

    def __init__(self, model: dict) -> None:
        super().__init__(model)
        self._omni = model.get("omnivoice", {})
        self._languages = list(self._omni.get("languages", []))
        self._lang_names = {str(l["code"]): str(l.get("name") or l["code"]) for l in self._languages}
        self._presets = list(self._omni.get("voices", []))
        self._binary: Path | None = None
        self._server_binary: Path | None = None
        self._base: Path | None = None
        self._tokenizer: Path | None = None
        self._loaded = False
        self._force_cpu = False
        self._server_proc: subprocess.Popen | None = None
        self._server_port: int | None = None
        self._server_log = None
        self._server_log_sink: _ServerLogSink | None = None
        self._server_log_thread: threading.Thread | None = None
        self._server_voices: dict[str, str] = {}
        self._server_voice_cache: dict[tuple, str] = {}
        self._root: Path | None = None
        self._server_active = False
        self._server_dirty = False
        self._server_generation = 0
        self._restart_reason = "none"
        self._failed_backends: set[str] = set()
        self.chapter_backend = "unknown"
        self.codec_backend = "unknown"
        self.last_fallback_reason = "none"
        self.fallback_reason = "none"
        self._server_backend: str | None = None
        self._server_log_path: Path | None = None
        self._server_log_offset = 0
        self._server_log_generation = 0
        self._server_log_identity: tuple[int, int] | None = None
        self._server_confirmed_backend = "unknown"
        self._server_codec_backend = "unknown"
        self._attempt_backend: str | None = None
        self._attempt_env: dict[str, str] | None = None
        self._runtime_cwd: Path | None = None
        self._last_backend_log: str | None = None
        self._selected_backend: str | None = None
        _cleanup_stale_reference_dirs()

    # -- backend selection -------------------------------------------------------
    @staticmethod
    def _requested_mode() -> str:
        raw = str(os.environ.get(_BACKEND_ENV, "")).strip().lower()
        return raw if raw in _BACKEND_MODES else "auto"

    def _unfiltered_plan(self) -> list[str]:
        mode = self._requested_mode()
        if self._force_cpu or mode == "cpu":
            return ["cpu"]
        if mode == "vulkan":
            return ["vulkan"]
        # auto and cuda: CUDA preferred, Vulkan fallback; GPU models never fall back to CPU
        # (CPU requires REALTTS_OMNIVOICE_BACKEND=cpu).
        return ["cuda", "vulkan"]

    def _backend_plan(self) -> list[str]:
        return [backend for backend in self._unfiltered_plan() if backend not in self._failed_backends]

    def _next_backend(self) -> str | None:
        plan = self._backend_plan()
        return plan[0] if plan else None

    def _default_backend(self) -> str:
        mode = self._requested_mode()
        if self._force_cpu or mode == "cpu":
            return "cpu"
        return "vulkan" if mode == "vulkan" else "cuda"

    def _mark_backend_failed(self, backend: str | None, reason: str) -> None:
        if backend not in _KNOWN_BACKENDS:
            return
        self._selected_backend = backend
        self._failed_backends.add(backend)
        self.last_fallback_reason = f"{backend}:{reason}"
        self.fallback_reason = self.last_fallback_reason

    def _log_backend_once(self, message: str) -> None:
        if message != self._last_backend_log:
            logging.info("%s", message)
            self._last_backend_log = message

    def _record_backend_result(self, stage: str, requested: str, confirmed: str,
                               *, previous_was_cuda: bool | None = None) -> None:
        fields = {"known": 1 if confirmed in _KNOWN_BACKENDS else 0}
        fields.update(_backend_flags("requested", requested))
        fields.update(_backend_flags("confirmed", confirmed))
        codec = self.codec_backend
        fields["codec_known"] = 1 if codec in _KNOWN_BACKENDS else 0
        fields.update(_backend_flags("codec", codec))
        if previous_was_cuda is not None:
            fields["changed"] = 1 if previous_was_cuda else 0
        performance.record(f"omnivoice_backend_{stage}", **fields)
        if requested in _KNOWN_BACKENDS:
            self._selected_backend = requested
        confirmed_label = confirmed if confirmed in _KNOWN_BACKENDS else "unbestätigt"
        self._log_backend_once(
            f"OmniVoice-Backend {stage}: modus={self._requested_mode()} "
            f"ausgewählt={requested} bestätigt={confirmed_label}"
        )

    def _confirmation_matches(self, backend: str, confirmed: str) -> bool:
        """Refuse a wrong or unconfirmed LM backend attribution."""
        if backend == "cuda":
            return confirmed == "cuda"
        if backend == "vulkan":
            return confirmed in {"vulkan", "unknown"}
        if backend == "cpu":
            return confirmed in {"cpu", "unknown"}
        return False

    def _runtime_exe_dir(self) -> Path | None:
        target = self._server_binary or self._binary
        return target.resolve().parent if target is not None else None

    def _check_runtime_directory(self, directory: Path) -> None:
        try:
            generation_options.check_omnivoice_directory(directory)
        except (ValueError, OSError) as exc:
            raise _UntrustedRuntimeError(
                f"OmniVoice-Laufzeitordner enthält nicht vertrauenswürdige Plugins: {exc}"
            ) from exc

    def _fast_layout(self, root: Path | None) -> dict:
        """Return the freshly verified Fast runtime layout (standard for OmniVoice)."""
        base = Path(root) if root is not None else self._root
        try:
            layout = generation_options.omnivoice_runtime_layout(self.model, root=base)
            identity = generation_options.verify_omnivoice_runtime(self.model, root=base, fresh=True)
        except (OSError, ValueError) as exc:
            raise _UntrustedRuntimeError(f"OmniVoice-Fast-Laufzeit ungültig: {exc}") from exc
        if not identity.get("verified"):
            details = "; ".join(str(error) for error in identity.get("errors") or [])
            raise _UntrustedRuntimeError(
                "OmniVoice-Fast ist nicht vertrauenswürdig und wird nicht gestartet"
                + (f": {details}" if details else ".")
            )
        return layout

    def _child_runtime_cwd(self, fallback: Path) -> Path:
        return self._runtime_cwd if self._runtime_cwd is not None else fallback

    def _verify_runtime_before_start(self, root: Path | None, exe_dir: Path) -> None:
        """Check runtime trust before every child start; no silent fallback."""
        if self._runtime_cwd is None:
            self._check_runtime_directory(exe_dir)
            return
        layout = self._fast_layout(root)
        try:
            expected_dir = Path(layout["runtime_dir"]).resolve()
            actual_dir = Path(exe_dir).resolve()
        except OSError as exc:
            raise _UntrustedRuntimeError("OmniVoice-Fast: Laufzeitordner nicht prüfbar") from exc
        if os.path.normcase(str(actual_dir)) != os.path.normcase(str(expected_dir)):
            raise _UntrustedRuntimeError("OmniVoice-Fast: abweichender Laufzeitordner")
        self._runtime_cwd = Path(layout["cwd"])
        self._check_runtime_directory(Path(layout["runtime_dir"]))
        self._check_runtime_directory(Path(layout["support_dir"]))

    def _build_child_env(self, backend: str, root: Path | None,
                         exe_dir: Path | None = None) -> dict[str, str]:
        """Build a fresh child environment; never inherit GGML_BACKEND_PATH or Qwen paths."""
        env = os.environ.copy()
        _env_pop(env, "GGML_BACKEND_PATH")
        _env_pop(env, "GGML_BACKEND")
        toolkit_values = []
        for name in ("CUDA_PATH", "CUDA_HOME"):
            value = _env_get(env, name)
            if value:
                toolkit_values.append(str((Path(value) / "bin")).replace("/", "\\").rstrip("\\").lower())
        path_value = _env_get(env, "PATH") or ""
        entries = [entry for entry in _clean_child_path(path_value, tuple(toolkit_values)) if entry]
        plugin_dir = (
            Path(root) / "bin" / generation_options.OMNIVOICE_DIR_NAME
            / generation_options.OMNIVOICE_CUDA_DIR_NAME
        ) if root is not None else None
        entries = [entry for entry in entries if not _is_plugin_path_entry(entry, plugin_dir)]
        fast_original = None
        if self._runtime_cwd is not None:
            try:
                fast_original = str(Path(self._runtime_cwd).resolve())
            except OSError:
                fast_original = str(self._runtime_cwd)
            normalized = fast_original.replace("/", "\\").rstrip("\\").lower()
            entries = [entry for entry in entries
                       if entry.replace("/", "\\").rstrip("\\").lower() != normalized]
        if backend == "cuda":
            if root is None:
                raise _BackendUnavailable("plugin")
            if exe_dir is None:
                candidate = self._server_binary or self._binary
                exe_dir = candidate.resolve().parent if candidate is not None else (
                    Path(root) / "bin" / generation_options.OMNIVOICE_DIR_NAME
                    / generation_options.OMNIVOICE_RUNTIME_DIR_NAME
                )
            try:
                plugin = generation_options.verified_omnivoice_cuda(Path(root))
            except (OSError, ValueError):
                plugin = None
            if plugin is None:
                raise _BackendUnavailable("plugin")
            plugin_raw = Path(plugin)
            plugin_path = (plugin_raw if plugin_raw.is_absolute()
                           else Path(root) / plugin_raw).resolve()
            plugin_base = Path(exe_dir) if fast_original is None else Path(fast_original)
            env_plugin_path = _relative_plugin_path(plugin_path, plugin_base)
            extra_dirs: tuple[Path, ...] = ()
            if fast_original is not None:
                try:
                    exe_resolved = Path(exe_dir).resolve()
                    original_resolved = Path(fast_original).resolve()
                except OSError:
                    raise _BackendUnavailable("nvidia") from None
                if os.path.normcase(str(exe_resolved)) != os.path.normcase(str(original_resolved)):
                    extra_dirs = (original_resolved,)
            nvidia_dirs = _verified_nvidia_dirs(Path(root), Path(exe_dir), extra_dirs)
            if nvidia_dirs is None:
                raise _BackendUnavailable("nvidia")
            if not _cuda_device_supported():
                raise _BackendUnavailable("gpu")
            additions = [plugin_path.parent, *nvidia_dirs]
            if fast_original is not None:
                additions = [Path(fast_original), *additions]
            # Runtime and plugin folders belong at the front; never duplicate an existing entry.
            additions_lower = {str(path).replace("/", "\\").lower() for path in additions}
            entries = [entry for entry in entries
                       if entry.replace("/", "\\").lower() not in additions_lower]
            entries = [str(path) for path in additions] + entries
            _env_set(env, "PATH", os.pathsep.join(entries))
            _env_set(env, "GGML_BACKEND", "CUDA0")
            _env_set(env, "GGML_BACKEND_PATH", env_plugin_path)
        else:
            if fast_original is not None:
                entries = [fast_original] + entries
            _env_set(env, "PATH", os.pathsep.join(entries))
            if backend == "cpu":
                _env_set(env, "GGML_BACKEND", "CPU")
            elif backend == "vulkan":
                _env_set(env, "GGML_BACKEND", "Vulkan0")
        if backend != "cuda":
            _env_pop(env, "GGML_BACKEND_PATH")
        return env

    # -- voices ----------------------------------------------------------------
    def list_voices(self) -> list[Voice]:
        voices: list[Voice] = []
        for preset in self._presets:
            for language in self._languages:
                voices.append(Voice(
                    id=f"preset:{preset['id']}:{language['code']}",
                    label=str(preset.get("label", preset["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    speaker=str(preset.get("instruct", "")),
                ))
        for clone in clones.list_clones():
            if not str(clone.get("ref_text", "")).strip():
                continue
            for language in self._languages:
                voices.append(Voice(
                    id=f"clone:{clone['id']}:{language['code']}",
                    label=str(clone.get("name", clone["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    ref_audio=str(clone.get("abs_path", "")),
                    ref_text=str(clone.get("ref_text", "")),
                    speed=float(clone.get("speed", 1.0)),
                ))
        for design in designs.list_designs():
            if str(design.get("engine") or "qwen") != "omnivoice":
                continue
            for language in self._languages:
                voices.append(Voice(
                    id=f"design:{design['id']}:{language['code']}",
                    label=str(design.get("name", design["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    speaker=str(design.get("instruction", "")),
                    speed=float(design.get("speed", 1.0)),
                ))
        return voices

    # -- loading -----------------------------------------------------------------
    def load(self, root: Path, cancel: threading.Event | None = None) -> None:
        if self._loaded:
            return
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        load_started = time.perf_counter()
        for key in ("binary", "base", "tokenizer"):
            if not self._omni.get(key):
                raise EngineError(f"OmniVoice-Konfiguration unvollständig: '{key}' fehlt.")
        fast_layout = self._fast_layout(root)
        binary = Path(fast_layout["binary"])
        base = (root / self._omni["base"]).resolve()
        tokenizer = (root / self._omni["tokenizer"]).resolve()
        if not binary.is_file():
            raise EngineError(f"OmniVoice-Laufzeit fehlt: {binary}. Bitte die Portable-Dateien prüfen.")
        if not base.is_file() or not tokenizer.is_file():
            raise EngineError("OmniVoice-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.")
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        self._binary, self._base, self._tokenizer = binary, base, tokenizer
        server = Path(fast_layout["server_binary"])
        if not server.is_file():
            raise _UntrustedRuntimeError("OmniVoice-Fast: tts-server-EXE fehlt")
        self._server_binary = server
        self._runtime_cwd = Path(fast_layout["cwd"])
        self._root = root
        self._loaded = True
        started = False
        attempted: list[str] = []
        while True:
            if cancel is not None and cancel.is_set():
                self.unload()
                raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
            backend = self._next_backend()
            if backend is None or backend in attempted:
                break
            attempted.append(backend)
            try:
                env = self._build_child_env(backend, root, self._runtime_exe_dir())
            except _BackendUnavailable as exc:
                self._mark_backend_failed(backend, exc.reason)
                logging.warning("OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.", backend, exc.reason)
                continue
            self._attempt_backend, self._attempt_env = backend, env
            try:
                started = self._start_server(root, cancel=cancel)
            except _UntrustedRuntimeError:
                self.unload()
                raise
            finally:
                self._attempt_backend = self._attempt_env = None
            if cancel is not None and cancel.is_set():
                self.unload()
                raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
            if started:
                break
            self._mark_backend_failed(backend, "start")
        if cancel is not None and cancel.is_set():
            self.unload()
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        if not started and not self._backend_plan():
            self._stop_server()
            self._loaded = False
            self._binary = self._server_binary = self._base = self._tokenizer = None
            self._root = None
            self._server_active = False
            self._server_dirty = False
            self._attempt_backend = self._attempt_env = None
            self.chapter_backend = "unknown"
            self.codec_backend = "unknown"
            raise EngineError(
                "OmniVoice konnte mit keinem Backend gestartet werden "
                f"(angefordert: {self._requested_mode()}, letzter Grund: {self.last_fallback_reason}). "
                "CPU nur manuell über REALTTS_OMNIVOICE_BACKEND=cpu."
            )
        self._server_active = started
        self._server_dirty = False
        performance.record(
            "omnivoice_load",
            duration_ms=(time.perf_counter() - load_started) * 1000.0,
            resident=1 if started else 0,
            force_cpu=1 if self._force_cpu else 0,
            backend_known=1 if self._server_confirmed_backend in _KNOWN_BACKENDS else 0,
        )
        logging.info("OmniVoice geladen (GGUF, %s, Resident-Server)", base.name)

    def _refresh_server_backend(self) -> str:
        """Read only new server log bytes for the LM/codec backend lines and advance the offset."""
        path = self._server_log_path
        if path is None:
            return self._server_confirmed_backend
        sink = self._server_log_sink
        try:
            if sink is not None:
                with sink.lock:
                    data = self._collect_server_log(path, sink)
            else:
                data = self._collect_server_log(path, None)
        except OSError:
            return self._server_confirmed_backend
        parsed = _backend_from_log(data)
        if parsed is not None:
            self._server_confirmed_backend = parsed
        parsed_codec = _codec_from_log(data)
        if parsed_codec is not None:
            self._server_codec_backend = parsed_codec
        return self._server_confirmed_backend

    def _collect_server_log(self, path: Path, sink: "_ServerLogSink | None") -> bytes:
        offset = self._server_log_offset
        generation = sink.generation if sink is not None else None
        try:
            stat = path.stat()
            identity: tuple[int, int] | None = (stat.st_dev, stat.st_ino)
        except OSError:
            identity = None
        chunks: list[bytes] = []
        rotated = False
        if generation is not None and generation != self._server_log_generation:
            rotated = True
            if generation == self._server_log_generation + 1:
                data, _ = _read_log_window(
                    path.with_name(path.name + ".1"), offset, _SERVER_LOG_LIMIT,
                )
                if data:
                    chunks.append(data)
            self._server_log_generation = generation
        elif (
            generation is None
            and self._server_log_identity is not None
            and identity is not None
            and identity != self._server_log_identity
        ):
            rotated = True
        if rotated:
            offset = 0
        data, offset = _read_log_window(path, offset, _SERVER_LOG_LIMIT)
        if data:
            chunks.append(data)
        self._server_log_offset = offset
        if identity is not None:
            self._server_log_identity = identity
        return b"".join(chunks)

    def _start_server(self, root: Path, cancel: threading.Event | None = None,
                      warmup: bool = True) -> bool:
        self._stop_server()
        if self._server_binary is None or self._base is None or self._tokenizer is None:
            return False
        if cancel is not None and cancel.is_set():
            return False
        backend = self._attempt_backend or self._default_backend()
        self._selected_backend = backend
        self._verify_runtime_before_start(root, self._server_binary.parent)
        env = self._attempt_env
        if env is None:
            try:
                env = self._build_child_env(backend, root, self._runtime_exe_dir())
            except _BackendUnavailable as exc:
                logging.warning("OmniVoice-Backend %s nicht verfügbar (%s).", backend, exc.reason)
                return False
        started_at = time.perf_counter()
        self._server_generation += 1
        generation = self._server_generation
        log_handle = None
        log_sink = None
        log_reader = None
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            logs_dir = root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / "omnivoice-server.log"
            try:
                if log_path.is_file() and log_path.stat().st_size >= _SERVER_LOG_LIMIT:
                    os.replace(log_path, log_path.with_name(log_path.name + ".1"))
            except OSError:
                pass
            try:
                log_offset = log_path.stat().st_size if log_path.is_file() else 0
            except OSError:
                log_offset = 0
            log_sink = _ServerLogSink(log_path)
            read_fd, write_fd = os.pipe()
            try:
                log_reader = os.fdopen(read_fd, "rb", buffering=0)
            except OSError:
                os.close(read_fd)
                os.close(write_fd)
                raise
            log_handle = _ServerLogHandle(write_fd, log_sink)
            argv = [
                str(self._server_binary), "--model", str(self._base), "--codec", str(self._tokenizer),
                "--host", "127.0.0.1", "--port", str(port),
            ]
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
                cwd=str(self._child_runtime_cwd(self._server_binary.resolve().parent)),
                env=env,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            _track_child(proc)
            self._server_proc = proc
            self._server_port = port
            self._server_log = log_handle
            self._server_log_sink = log_sink
            self._server_backend = backend
            self._server_log_path = log_path
            self._server_log_offset = log_offset
            self._server_log_generation = 0
            self._server_log_identity = None
            self._server_confirmed_backend = "unknown"
            self._server_codec_backend = "unknown"
            self.chapter_backend = "unknown"
            self.codec_backend = "unknown"
            pump_thread = threading.Thread(
                target=_pump_server_log, args=(log_reader, log_sink),
                name="omnivoice-log", daemon=True,
            )
            self._server_log_thread = pump_thread
            pump_thread.start()
            log_handle = None  # now owned by self._server_log
            log_sink = None
            log_reader = None
            self._server_voices = {}
            self._server_voice_cache = {}
            start_fields = {
                "generation": generation,
                "warmup": 1 if warmup else 0,
                "requested_cpu": 1 if backend == "cpu" else 0,
                "confirmed_cpu": -1,
                "backend_known": 0,
                "force_cpu": 1 if self._force_cpu else 0,
                "pid": int(getattr(proc, "pid", 0) or 0),
            }
            start_fields.update(_backend_flags("requested", backend))
            performance.record("omnivoice_server_start", **start_fields)
            deadline = time.monotonic() + _SERVER_READY_TIMEOUT
            expected_id = self._base.name
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    raise _StartCancelled()
                if proc.poll() is not None:
                    raise RuntimeError(f"tts-server beendete sich beim Start (Exit-Code {proc.returncode})")
                try:
                    body = self._http("GET", "/v1/models", None, 2.0)
                    ids = [str(row.get("id")) for row in json.loads(body.decode("utf-8")).get("data", [])
                           if isinstance(row, dict)]
                    if expected_id not in ids:
                        raise RuntimeError("Port wird nicht von diesem Modell bedient")
                    self._http("GET", "/v1/audio/voices", None, 2.0)
                    break
                except _ServerUnavailable:
                    time.sleep(0.2)
            else:
                raise TimeoutError(f"nicht bereit nach {_SERVER_READY_TIMEOUT:.0f} s")
            # Warm-up: compiles GPU kernels once so the first user sentence is not delayed.
            # A failed or cancelled warm-up is never treated as readiness.
            if warmup:
                if cancel is not None and cancel.is_set():
                    raise _StartCancelled()
                default_lang = self._lang_names.get(str(self._languages[0]["code"]), "English") if self._languages else "English"
                warm = self._server_request(
                    "/v1/audio/speech",
                    {"input": "Hallo.", "response_format": "wav", "language": default_lang},
                    120.0, cancel,
                )
                if cancel is not None and cancel.is_set():
                    raise _StartCancelled()
                if warm is None or not warm.startswith(b"RIFF"):
                    raise RuntimeError("OmniVoice-Warm-up fehlgeschlagen")
            if cancel is not None and cancel.is_set():
                raise _StartCancelled()
            confirmed = self._refresh_server_backend()
            if not self._confirmation_matches(backend, confirmed):
                logging.warning(
                    "OmniVoice-Backend %s nicht bestätigt (Log meldet %s); Backend-Fallback.",
                    backend, confirmed,
                )
                performance.record(
                    "omnivoice_server_start_failed",
                    generation=generation,
                    reason_code=_RESTART_REASON_CODES["server_error"],
                    duration_ms=(time.perf_counter() - started_at) * 1000.0,
                )
                self._stop_server()
                return False
            ready_fields = {
                "generation": generation,
                "duration_ms": (time.perf_counter() - started_at) * 1000.0,
                "warmup": 1 if warmup else 0,
                "requested_cpu": 1 if backend == "cpu" else 0,
                "confirmed_cpu": 1 if confirmed == "cpu" else 0,
                "backend_known": 1 if confirmed in _KNOWN_BACKENDS else 0,
            }
            ready_fields.update(_backend_flags("requested", backend))
            ready_fields.update(_backend_flags("confirmed", confirmed))
            performance.record("omnivoice_server_ready", **ready_fields)
            self._record_backend_result("server_ready", backend, confirmed)
            confirmed_label = confirmed if confirmed in _KNOWN_BACKENDS else "unbestätigt"
            self._log_backend_once(
                f"OmniVoice-Resident-Server bereit auf 127.0.0.1:{port} "
                f"(modus={self._requested_mode()} ausgewählt={backend} bestätigt={confirmed_label})"
            )
            return True
        except _StartCancelled:
            performance.record(
                "omnivoice_server_start_failed",
                generation=generation,
                reason_code=_RESTART_REASON_CODES["cancel"],
                duration_ms=(time.perf_counter() - started_at) * 1000.0,
            )
            logging.info("OmniVoice-Resident-Server-Start abgebrochen; Server wird beendet.")
            self._stop_server()
            return False
        except _UntrustedRuntimeError:
            self._stop_server()
            raise
        except Exception as exc:  # noqa: BLE001 - caller falls back to the next backend
            performance.record(
                "omnivoice_server_start_failed",
                generation=generation,
                reason_code=_RESTART_REASON_CODES["server_error"],
                duration_ms=(time.perf_counter() - started_at) * 1000.0,
            )
            logging.warning(
                "OmniVoice-Resident-Server nicht verfügbar (%s); Backend-Fallback.",
                _safe_error_label(exc),
            )
            self._stop_server()
            return False
        finally:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass
            if log_reader is not None:
                try:
                    log_reader.close()
                except OSError:
                    pass
            if log_sink is not None:
                try:
                    log_sink.close()
                except OSError:
                    pass

    def _stop_server(self) -> None:
        proc, log_handle = self._server_proc, self._server_log
        sink, pump = self._server_log_sink, self._server_log_thread
        self._server_proc = None
        self._server_port = None
        self._server_log = None
        self._server_log_sink = None
        self._server_log_thread = None
        self._server_backend = None
        self._server_log_path = None
        self._server_log_offset = 0
        self._server_log_generation = 0
        self._server_log_identity = None
        self._server_confirmed_backend = "unknown"
        self._server_codec_backend = "unknown"
        self._server_voices = {}
        self._server_voice_cache = {}
        if proc is not None:
            _terminate(proc, grace=5.0)
            _untrack_child(proc)
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
        if pump is not None and pump is not threading.current_thread():
            try:
                pump.join(timeout=2.0)
            except RuntimeError:
                pass
        if sink is not None:
            try:
                sink.close()
            except OSError:
                pass

    def _ensure_server(self, cancel: threading.Event | None = None) -> None:
        """Restart a resident server that was terminated to abort a request or crashed."""
        if not self._server_dirty:
            return
        if cancel is not None and cancel.is_set():
            return
        self._server_dirty = False
        if not self._server_active or self._root is None:
            return
        reason_code = _RESTART_REASON_CODES.get(self._restart_reason, 0)
        performance.record(
            "omnivoice_server_restart",
            reason_code=reason_code,
            next_generation=self._server_generation + 1,
            force_cpu=1 if self._force_cpu else 0,
        )
        self._restart_reason = "none"
        logging.info("OmniVoice-Resident-Server wird neu gestartet")
        started = False
        attempted: list[str] = []
        while True:
            if cancel is not None and cancel.is_set():
                self._server_dirty = True
                self._restart_reason = "cancel"
                return
            backend = self._next_backend()
            if backend is None or backend in attempted:
                break
            attempted.append(backend)
            try:
                env = self._build_child_env(backend, self._root, self._runtime_exe_dir())
            except _BackendUnavailable as exc:
                self._mark_backend_failed(backend, exc.reason)
                logging.warning("OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.", backend, exc.reason)
                continue
            self._attempt_backend, self._attempt_env = backend, env
            try:
                # A restart after a cancelled request or crash skips the expensive GPU warm-up.
                started = self._start_server(self._root, cancel=cancel, warmup=False)
            finally:
                self._attempt_backend = self._attempt_env = None
            if cancel is not None and cancel.is_set() and not started:
                # Keep the restart pending so the next utterance can try again.
                self._server_dirty = True
                self._restart_reason = "cancel"
                return
            if started:
                break
            self._mark_backend_failed(backend, "start")
        self._server_active = started

    def _abort_server(self) -> None:
        """Terminate the resident server to abort in-flight inference (no native cancel)."""
        if self._server_proc is None and self._server_port is None:
            return
        logging.info("OmniVoice-Anfrage abgebrochen; Resident-Server wird beendet.")
        self._restart_reason = "cancel"
        self._server_dirty = True
        self._stop_server()

    def _fail_server(self) -> None:
        """Drop the resident server, mark its backend failed and schedule a fallback."""
        proc = self._server_proc
        backend = self._server_backend or self._next_backend() or self._default_backend()
        rc = proc.poll() if proc is not None else None
        if proc is not None:
            if rc is not None:
                logging.warning(
                    "OmniVoice-Resident-Server wurde beendet (Exit-Code %s); Backend-Fallback vorgemerkt.", rc,
                )
                if _is_native_crash(rc):
                    self._restart_reason = "gpu_crash"
                    self._mark_backend_failed(backend, "gpu_crash")
                else:
                    self._restart_reason = "server_exit"
                    self._mark_backend_failed(backend, "server_exit")
            else:
                self._restart_reason = "server_error"
                self._mark_backend_failed(backend, "server_error")
        else:
            self._restart_reason = "server_error"
            self._mark_backend_failed(backend, "server_error")
        self._server_dirty = True
        self._stop_server()

    def _check_dead_server(self) -> None:
        proc = self._server_proc
        if proc is None or proc.poll() is None:
            return
        self._fail_server()

    def _http(self, method: str, path: str, payload: dict | None, timeout: float) -> bytes:
        port = self._server_port
        if port is None or self._server_proc is None or self._server_proc.poll() is not None:
            raise _ServerUnavailable("Resident-Server läuft nicht")
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
            request.data = json.dumps(payload).encode("utf-8")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:  # noqa: S310 - loopback only
                return response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            raise _ServerUnavailable(f"HTTP {exc.code}: {detail}".strip()) from exc
        except Exception as exc:  # noqa: BLE001 - URLError, timeout, connection reset
            raise _ServerUnavailable(str(exc)) from exc

    def _server_request(self, path: str, payload: dict, timeout: float,
                        cancel: threading.Event | None) -> bytes | None:
        """POST to the resident server; returns None if cancelled while waiting."""
        result_q: "queue.Queue[tuple[bool, object]]" = queue.Queue()

        def call() -> None:
            try:
                result_q.put((True, self._http("POST", path, payload, timeout)))
            except BaseException as exc:  # noqa: BLE001 - forwarded to the caller
                result_q.put((False, exc))

        threading.Thread(target=call, name="omnivoice-http", daemon=True).start()
        while True:
            try:
                ok, value = result_q.get(timeout=_CANCEL_POLL)
                break
            except queue.Empty:
                if cancel is not None and cancel.is_set():
                    self._abort_server()
                    return None
                if cancel is None:
                    continue
        if ok:
            return value  # type: ignore[return-value]
        raise _ServerUnavailable(str(value))

    # -- synthesis ------------------------------------------------------------------
    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
        generation: Mapping | None = None,
    ) -> Iterator[AudioChunk]:
        seed_override: int | None = None
        if generation:
            try:
                validated = generation_options.validate_generation(self.model, generation)
            except ValueError as exc:
                raise EngineError(f"Ungültige Generierungseinstellungen: {exc}") from exc
            seed_override = validated.get("seed")
        if not self._loaded or self._binary is None or self._base is None or self._tokenizer is None:
            raise EngineError("OmniVoice-Modell ist nicht geladen.")
        language = voice.language_name or self._lang_names.get(voice.language, voice.language)
        if not language:
            raise EngineError(f"Keine OmniVoice-Sprache für Stimme {voice.id!r} hinterlegt.")
        if voice.ref_audio and not voice.ref_text.strip():
            raise EngineError(
                "OmniVoice benötigt ein Transkript der Referenzaufnahme. Bitte die "
                "Referenzstimme mit dem gesprochenen Text neu hochladen."
            )
        if voice.ref_audio and not Path(voice.ref_audio).is_file():
            raise EngineError("Die Referenz-Audiodatei der gewählten Stimme fehlt.")
        seed = (seed_override if seed_override is not None
                else secrets.randbelow(generation_options.SEED_MAX + 1))
        self._check_dead_server()
        self._ensure_server(cancel)
        if cancel.is_set():
            return

        errors: list[str] = []
        attempted: list[str] = []
        while True:
            if cancel.is_set():
                return
            backend = self._next_backend()
            if backend is None or backend in attempted:
                if errors:
                    raise EngineError(errors[-1])
                raise EngineError(
                    "OmniVoice: kein nutzbares Synthese-Backend verfügbar "
                    "(CPU nur manuell über REALTTS_OMNIVOICE_BACKEND=cpu)."
                )
            attempted.append(backend)
            server_live = (
                self._server_proc is not None and self._server_port is not None
                and self._server_proc.poll() is None
            )
            can_reuse = (
                server_live and self._server_dirty is False
                and self._server_backend in (None, backend)
            )
            if server_live and self._server_backend not in (None, backend):
                self._stop_server()
                server_live = False
            if (
                not can_reuse and self._server_active
                and self._server_binary is not None and self._server_binary.is_file()
            ):
                try:
                    env = self._build_child_env(backend, self._root, self._runtime_exe_dir())
                except _BackendUnavailable as exc:
                    self._mark_backend_failed(backend, exc.reason)
                    self._record_backend_result("unavailable", backend, "unknown")
                    logging.warning(
                        "OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.",
                        backend, exc.reason,
                    )
                    errors.append(f"OmniVoice-Backend {backend} nicht verfügbar ({exc.reason}).")
                    continue
                self._attempt_backend, self._attempt_env = backend, env
                try:
                    warmup = not self._server_dirty
                    self.chapter_backend = "unknown"
                    started = self._start_server(self._root, cancel=cancel, warmup=warmup)
                finally:
                    self._attempt_backend = self._attempt_env = None
                if cancel.is_set():
                    if not started and self._server_active:
                        self._server_dirty = True
                        self._restart_reason = "cancel"
                    return
                if not started:
                    self._server_active = False
                    self._mark_backend_failed(backend, "start")
                    self._record_backend_result("failed", backend, "unknown")
                    errors.append(f"OmniVoice-Backend {backend} konnte nicht gestartet werden.")
                    continue
                self._server_active = True
                self._server_dirty = False
            if not (
                self._server_proc is not None and self._server_port is not None
                and self._server_proc.poll() is None
                and self._server_backend in (None, backend)
            ):
                self._mark_backend_failed(backend, "server")
                errors.append(f"OmniVoice-Backend {backend} nicht verfügbar (Resident-Server fehlt).")
                continue
            pre_confirmed = self._refresh_server_backend()
            if not self._confirmation_matches(backend, pre_confirmed):
                self._fail_server()
                self._record_backend_result("failed", backend, pre_confirmed)
                logging.warning(
                    "OmniVoice-Backend %s nicht bestätigt (Log meldet %s); Backend-Fallback.",
                    backend, pre_confirmed,
                )
                errors.append(
                    f"OmniVoice-Backend {backend} nicht bestätigt ({pre_confirmed})."
                )
                continue
            yielded = False
            try:
                # Synthesize whole sentences only: tts-server answers after synthesizing the
                # complete request, and splitting inside a sentence causes audible stops.
                for chunk in self._synthesize_via_server(text, voice, language, seed, cancel):
                    if cancel.is_set():
                        if yielded:
                            self.chapter_backend = self._refresh_server_backend()
                        return
                    yielded = True
                    yield chunk
                if cancel.is_set():
                    if yielded:
                        self.chapter_backend = self._refresh_server_backend()
                        self.codec_backend = self._server_codec_backend
                    return
                confirmed = self._refresh_server_backend()
                self.chapter_backend = confirmed
                self.codec_backend = self._server_codec_backend
                self._record_backend_result("confirmed", backend, confirmed)
                return
            except _TextModelError as exc:
                raise EngineError(str(exc)) from exc
            except _ServerUnavailable as exc:
                if yielded:
                    confirmed_after = self._refresh_server_backend()
                    self._fail_server()
                    self.chapter_backend = confirmed_after
                    raise EngineError(
                        f"OmniVoice-Serverfehler während der Ausgabe: {exc}"
                    ) from exc
                self._fail_server()
                logging.warning(
                    "OmniVoice-Server nicht verfügbar (%s); Backend-Fallback.",
                    _safe_error_label(exc),
                )
                self._record_backend_result("failed", backend, "unknown")
                errors.append(str(exc))
                continue

    def _synthesize_via_server(self, text: str, voice: Voice, language: str, seed: int,
                               cancel: threading.Event) -> Iterator[AudioChunk]:
        temp_dirs: list[Path] = []
        try:
            payload: dict = {
                "input": text.rstrip("\r\n"), "response_format": "wav",
                "language": language, "seed": int(seed),
            }
            if voice.ref_audio:
                name = self._server_voice(voice, temp_dirs, cancel)
                if name is None:
                    return
                payload["voice"] = name
            elif voice.speaker:
                payload["instructions"] = voice.speaker
            request_started = time.perf_counter()
            performance.record(
                "omnivoice_request_start",
                seed=int(seed),
                chars=len(text),
                timeout_s=300.0,
                server_generation=self._server_generation,
                has_reference=1 if voice.ref_audio else 0,
                force_cpu=1 if self._force_cpu else 0,
            )
            try:
                body = self._server_request("/v1/audio/speech", payload, 300.0, cancel)
            except _ServerUnavailable as exc:
                if _is_text_model_error(str(exc)):
                    raise _TextModelError(str(exc)) from exc
                raise
            request_ms = (time.perf_counter() - request_started) * 1000.0
            if body is None or cancel.is_set():
                performance.record(
                    "omnivoice_request_cancelled",
                    duration_ms=request_ms,
                    seed=int(seed),
                    server_generation=self._server_generation,
                )
                return
            if not body.startswith(b"RIFF"):
                performance.record(
                    "omnivoice_request_error",
                    duration_ms=request_ms,
                    seed=int(seed),
                    server_generation=self._server_generation,
                )
                raise _ServerUnavailable("Antwort war kein WAV")
            try:
                with wave.open(io.BytesIO(body), "rb") as wav:
                    frames = wav.getnframes()
                    frame_rate = wav.getframerate()
                    frame_bytes = wav.getnchannels() * wav.getsampwidth()
                    if frame_bytes <= 0 or frame_rate <= 0:
                        raise ValueError("ungültiges WAV-Format")
                    if frames <= 0:
                        raise _TextModelError(
                            "OmniVoice-Server lieferte keine Audiodaten (0 Frames)."
                        )
                    frames_per_chunk = max(1, _CHUNK_BYTES // frame_bytes)
                    pcm_bytes = frames * frame_bytes
                    audio_seconds = frames / float(frame_rate)
                    performance.record(
                        "omnivoice_wav_arrival",
                        duration_ms=request_ms,
                        wav_bytes=len(body),
                        pcm_bytes=pcm_bytes,
                        audio_seconds=audio_seconds,
                        chunks=(pcm_bytes + _CHUNK_BYTES - 1) // _CHUNK_BYTES,
                        seed=int(seed),
                        server_generation=self._server_generation,
                        force_cpu=1 if self._force_cpu else 0,
                    )
                    while True:
                        if cancel.is_set():
                            return
                        pcm = wav.readframes(frames_per_chunk)
                        if not pcm:
                            break
                        yield AudioChunk(pcm=pcm, sample_rate=_SAMPLE_RATE)
            except _TextModelError:
                performance.record(
                    "omnivoice_request_error",
                    duration_ms=request_ms,
                    seed=int(seed),
                    server_generation=self._server_generation,
                )
                raise
            except Exception as exc:  # noqa: BLE001
                performance.record(
                    "omnivoice_request_error",
                    duration_ms=request_ms,
                    seed=int(seed),
                    server_generation=self._server_generation,
                )
                raise _ServerUnavailable(f"WAV nicht lesbar: {exc}") from exc
        finally:
            _discard_reference_temp_dirs(temp_dirs)

    def _server_voice(self, voice: Voice, temp_dirs: list[Path],
                      cancel: threading.Event) -> str | None:
        source = Path(voice.ref_audio)
        try:
            stat = source.stat()
            stamp = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stamp = (0, 0)
        cache_key = (str(source), stamp, voice.ref_text)
        cached = self._server_voice_cache.get(cache_key)
        if cached:
            performance.record("omnivoice_reference_cache", hit=1)
            return cached
        prepare_started = time.perf_counter()
        ref_wav = self._prepare_wav(source, temp_dirs)
        prepare_ms = (time.perf_counter() - prepare_started) * 1000.0
        data = ref_wav.read_bytes()
        digest = hashlib.sha256(data + b"\0" + voice.ref_text.encode("utf-8")).hexdigest()
        name = "rt-" + digest[:32]
        if name not in self._server_voices:
            register_started = time.perf_counter()
            body = self._server_request("/v1/audio/voices", {
                "name": name, "ref_text": voice.ref_text,
                "wav_b64": base64.b64encode(data).decode("ascii"),
            }, 120.0, cancel)
            register_ms = (time.perf_counter() - register_started) * 1000.0
            performance.record(
                "omnivoice_reference_register",
                registered=1 if body is not None else 0,
                duration_ms=register_ms,
                prepare_ms=prepare_ms,
                ref_bytes=len(data),
            )
            if body is None:
                return None
            self._server_voices[name] = name
        self._server_voice_cache[cache_key] = name
        return name

    def _prepare_wav(self, source: Path, temp_dirs: list[Path]) -> Path:
        """Convert WAV/FLAC/OGG reference audio to a plain PCM16 mono WAV (runtime needs WAV)."""
        import soundfile as sf

        dest = _reference_temp_dir(temp_dirs) / "ref.wav"
        try:
            data, rate = sf.read(str(source), dtype="float32", always_2d=True)
            if data.shape[1] > 1:
                data = data.mean(axis=1)
            else:
                data = data[:, 0]
            sf.write(str(dest), data, int(rate), subtype="PCM_16", format="WAV")
        except Exception as exc:  # noqa: BLE001 - soundfile raises various types
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise EngineError(f"Referenz-Audiodatei konnte nicht gelesen werden: {exc}") from exc
        return dest

    def backend_status(self) -> dict:
        """Report requested mode, selected and confirmed LM/codec backend and fallback reason."""
        mode = self._requested_mode()
        selected = self._selected_backend if self._selected_backend in _KNOWN_BACKENDS else "unknown"
        confirmed = self.chapter_backend if self.chapter_backend in _KNOWN_BACKENDS else "unknown"
        codec = self.codec_backend if self.codec_backend in _KNOWN_BACKENDS else "unknown"
        return {
            "requested": mode,
            "selected": selected,
            "confirmed": confirmed,
            "codec": codec,
            "fallback_reason": self.last_fallback_reason,
        }

    def unload(self) -> None:
        self._stop_server()
        self._loaded = False
        self._binary = self._base = self._tokenizer = None
        self._root = None
        self._server_active = False
        self._server_dirty = False
        self._attempt_backend = self._attempt_env = None
        self._runtime_cwd = None
        self._last_backend_log = None
        self._selected_backend = None
        self._server_backend = None
        self._server_log_path = None
        self._server_log_offset = 0
        self._server_log_generation = 0
        self._server_log_identity = None
        self._server_log_sink = None
        self._server_log_thread = None
        self._server_confirmed_backend = "unknown"
        self._server_codec_backend = "unknown"
        self.chapter_backend = "unknown"
        self.codec_backend = "unknown"
