"""OmniVoice adapter (k2-fsa/OmniVoice) via the native omnivoice.cpp GGUF runtime.

Uses the resident ``tts-server`` binary (model stays loaded, OpenAI-compatible loopback API)
so sentence segments synthesize without a model reload between them. Falls back across the
backend chain (and to the per-segment ``omnivoice-tts`` CLI when the server binary is
missing) without retrying a backend that failed already in this session. Supports voice
cloning from a reference clip (transcript required) and voice-design presets (fixed taxonomy
tags + deterministic seed). Output: 24 kHz mono s16le.

Backend selection (``REALTTS_OMNIVOICE_BACKEND``):
- ``auto`` (default): original Vulkan -> CPU order; CUDA is never selected implicitly.
- ``vulkan``: explicit Vulkan -> CPU.
- ``cpu``: CPU only.
- ``cuda``: explicit CUDA -> Vulkan -> CPU, only after the verified external plugin and an
  sm_75 device check. A failed backend is skipped for the rest of the session.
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

from core import clones, designs, generation as generation_options, performance
from .base import LOAD_CANCELLED_MESSAGE, AudioChunk, EngineError, LoadCancelled, TTSEngine, Voice

_SAMPLE_RATE = 24000
_CREATE_NO_WINDOW = 0x08000000
_GPU_CRASH_CODES = {0xC0000005, 0xC0000409, 0xC0000374}
_CANCEL_POLL = 0.05
_SERVER_READY_TIMEOUT = 30.0
_RUN_TIMEOUT = 120.0
_CHUNK_BYTES = 24000  # 0.5 s mono s16le at 24 kHz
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
_GPU_BACKENDS = frozenset({"cuda", "vulkan"})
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


def _is_link_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        return bool(is_junction(path)) if is_junction is not None else False
    except OSError:
        return True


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


# Native children (resident tts-server and per-segment CLI processes) tracked process-wide so
# they are killed on interpreter exit even if a daemon worker is still blocked in load/synthesis.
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


def _pump(stream, sink: "queue.Queue[bytes | None]") -> None:
    """Read a pipe as soon as bytes arrive (read1/os.read, not buffered read)."""
    try:
        fd = stream.fileno()
        while True:
            data = os.read(fd, 16384)
            if not data:
                break
            sink.put(data)
    except Exception:  # noqa: BLE001 - closing pipes during stop is expected
        pass
    finally:
        sink.put(None)


class _RunError(RuntimeError):
    pass


class _GpuCrash(_RunError):
    pass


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
        self._procs_lock = threading.Lock()
        self._procs: list[subprocess.Popen] = []
        self._server_proc: subprocess.Popen | None = None
        self._server_port: int | None = None
        self._server_log = None
        self._server_voices: dict[str, str] = {}
        self._server_voice_cache: dict[tuple, str] = {}
        self._root: Path | None = None
        self._server_active = False
        self._server_dirty = False
        self._server_generation = 0
        self._cli_generation = 0
        self._restart_reason = "none"
        self._failed_backends: set[str] = set()
        self.chapter_backend = "unknown"
        self.codec_backend = "unknown"
        self.last_fallback_reason = "none"
        self.fallback_reason = "none"
        self._server_backend: str | None = None
        self._server_log_path: Path | None = None
        self._server_log_offset = 0
        self._server_confirmed_backend = "unknown"
        self._server_codec_backend = "unknown"
        self._attempt_backend: str | None = None
        self._attempt_env: dict[str, str] | None = None
        self._attempt_root: Path | None = None
        self._attempt_backend_info: dict[str, str] | None = None
        self._runtime_cwd: Path | None = None

    # -- backend selection -------------------------------------------------------
    @staticmethod
    def _requested_mode() -> str:
        raw = str(os.environ.get(_BACKEND_ENV, "")).strip().lower()
        return raw if raw in _BACKEND_MODES else "auto"

    def _unfiltered_plan(self) -> list[str]:
        mode = self._requested_mode()
        if self._force_cpu or mode == "cpu":
            return ["cpu"]
        if mode == "cuda":
            return ["cuda", "vulkan", "cpu"]
        # auto and explicit vulkan stay on the original Vulkan -> CPU path
        return ["vulkan", "cpu"]

    def _backend_plan(self) -> list[str]:
        return [backend for backend in self._unfiltered_plan() if backend not in self._failed_backends]

    def _next_backend(self) -> str | None:
        plan = self._backend_plan()
        return plan[0] if plan else None

    def _default_backend(self) -> str:
        mode = self._requested_mode()
        if self._force_cpu or mode == "cpu":
            return "cpu"
        return mode if mode in {"cuda", "vulkan"} else "vulkan"

    def _mark_backend_failed(self, backend: str | None, reason: str) -> None:
        if backend not in _KNOWN_BACKENDS:
            return
        self._failed_backends.add(backend)
        self.last_fallback_reason = f"{backend}:{reason}"
        self.fallback_reason = self.last_fallback_reason
        remaining = [b for b in self._unfiltered_plan() if b not in self._failed_backends]
        was_forced = self._force_cpu
        if "cpu" not in self._failed_backends and not any(b in _GPU_BACKENDS for b in remaining):
            self._force_cpu = True
        if self._force_cpu and not was_forced and backend in _GPU_BACKENDS:
            code = (_RESTART_REASON_CODES["gpu_crash"] if reason == "gpu_crash"
                    else _RESTART_REASON_CODES["server_error"])
            performance.record(
                "omnivoice_force_cpu",
                reason_code=code,
                generation=self._server_generation,
                backend_cuda=1 if backend == "cuda" else 0,
                backend_vulkan=1 if backend == "vulkan" else 0,
            )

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
        logging.info(
            "OmniVoice-Backend %s: angefordert=%s bestätigt=%s",
            stage, requested, confirmed if confirmed in _KNOWN_BACKENDS else "unbestätigt",
        )

    def _confirmation_matches(self, backend: str, confirmed: str) -> bool:
        """Refuse a wrong or (for CUDA) unconfirmed LM backend attribution."""
        mode = self._requested_mode()
        if backend == "cuda":
            return confirmed == "cuda"
        if backend == "vulkan":
            if confirmed == "cuda":
                return False
            return mode != "vulkan" or confirmed in {"vulkan", "unknown"}
        if backend == "cpu":
            return confirmed in {"cpu", "unknown"}
        return False

    def _runtime_exe_dir(self, server: bool = False) -> Path | None:
        target = (self._server_binary or self._binary) if server else (self._binary or self._server_binary)
        return target.resolve().parent if target is not None else None

    def _check_runtime_directory(self, directory: Path) -> None:
        try:
            generation_options.check_omnivoice_directory(directory)
        except (ValueError, OSError) as exc:
            raise _UntrustedRuntimeError(
                f"OmniVoice-Laufzeitordner enthält nicht vertrauenswürdige Plugins: {exc}"
            ) from exc

    def _fast_layout(self, root: Path | None) -> dict | None:
        """Return the freshly verified opt-in fast layout or None without opt-in."""
        if not generation_options.omnivoice_fast_enabled():
            return None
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
        """Check runtime trust before every child start; fast never falls back silently."""
        layout = self._fast_layout(root)
        if layout is None:
            self._check_runtime_directory(exe_dir)
            return
        try:
            expected_dir = Path(layout["runtime_dir"]).resolve()
            actual_dir = Path(exe_dir).resolve()
        except OSError as exc:
            raise _UntrustedRuntimeError("OmniVoice-Fast: Laufzeitordner nicht prüfbar") from exc
        if os.path.normcase(str(actual_dir)) != os.path.normcase(str(expected_dir)):
            raise _UntrustedRuntimeError("OmniVoice-Fast: abweichender Laufzeitordner")
        self._runtime_cwd = Path(layout["cwd"])
        self._check_runtime_directory(Path(layout["runtime_dir"]))
        self._check_runtime_directory(Path(layout["original_dir"]))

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
        plugin_dir = (Path(root) / "bin" / "omnivoice-cuda") if root is not None else None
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
                exe_dir = candidate.resolve().parent if candidate is not None else (Path(root) / "bin" / "omnivoice")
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
            elif backend == "vulkan" and self._requested_mode() != "auto":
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
        fast_layout = self._fast_layout(root) if generation_options.omnivoice_fast_enabled() else None
        if fast_layout is not None:
            binary = Path(fast_layout["binary"])
        else:
            binary = (root / self._omni["binary"]).resolve()
        base = (root / self._omni["base"]).resolve()
        tokenizer = (root / self._omni["tokenizer"]).resolve()
        if not binary.is_file():
            raise EngineError(f"OmniVoice-Laufzeit fehlt: {binary}. Bitte die Portable-Dateien prüfen.")
        if not base.is_file() or not tokenizer.is_file():
            raise EngineError("OmniVoice-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.")
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        self._binary, self._base, self._tokenizer = binary, base, tokenizer
        if fast_layout is not None:
            server = Path(fast_layout["server_binary"])
            if not server.is_file():
                raise _UntrustedRuntimeError("OmniVoice-Fast: tts-server-EXE fehlt")
            self._server_binary = server
            self._runtime_cwd = Path(fast_layout["cwd"])
        else:
            server_rel = self._omni.get("server_binary")
            server = (root / server_rel).resolve() if server_rel else binary.with_name("tts-server-windows-x86_64.exe")
            self._server_binary = server if server.is_file() else None
            self._runtime_cwd = None
        self._root = root
        self._loaded = True
        started = False
        if self._server_binary is not None:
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
                    env = self._build_child_env(backend, root, self._runtime_exe_dir(True))
                except _BackendUnavailable as exc:
                    self._mark_backend_failed(backend, exc.reason)
                    logging.warning("OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.", backend, exc.reason)
                    continue
                self._attempt_backend, self._attempt_env, self._attempt_root = backend, env, root
                try:
                    started = self._start_server(root, cancel=cancel)
                except _UntrustedRuntimeError:
                    self.unload()
                    raise
                finally:
                    self._attempt_backend = self._attempt_env = self._attempt_root = None
                if cancel is not None and cancel.is_set():
                    self.unload()
                    raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
                if started:
                    break
                self._mark_backend_failed(backend, "start")
        if cancel is not None and cancel.is_set():
            self.unload()
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        if self._server_binary is not None and not started and not self._backend_plan():
            self.stop()
            self._stop_server()
            self._loaded = False
            self._binary = self._server_binary = self._base = self._tokenizer = None
            self._root = None
            self._server_active = False
            self._server_dirty = False
            self._attempt_backend = self._attempt_env = self._attempt_root = None
            self._attempt_backend_info = None
            self.chapter_backend = "unknown"
            self.codec_backend = "unknown"
            raise EngineError(
                "OmniVoice konnte mit keinem Backend gestartet werden "
                f"(angefordert: {self._requested_mode()}, letzter Grund: {self.last_fallback_reason})."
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
        logging.info(
            "OmniVoice geladen (GGUF, %s, %s)", base.name,
            "Resident-Server" if started else "CLI-Pfad",
        )

    def _refresh_server_backend(self) -> str:
        """Read only the current server process' appended log bytes for the LM backend line."""
        path, offset = self._server_log_path, self._server_log_offset
        if path is None:
            return self._server_confirmed_backend
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read(2 * 1024 * 1024)
        except OSError:
            return self._server_confirmed_backend
        parsed = _backend_from_log(data)
        if parsed is not None:
            self._server_confirmed_backend = parsed
        parsed_codec = _codec_from_log(data)
        if parsed_codec is not None:
            self._server_codec_backend = parsed_codec
        return self._server_confirmed_backend

    def _start_server(self, root: Path, cancel: threading.Event | None = None,
                      warmup: bool = True) -> bool:
        self._stop_server()
        if self._server_binary is None or self._base is None or self._tokenizer is None:
            return False
        if cancel is not None and cancel.is_set():
            return False
        backend = self._attempt_backend or self._default_backend()
        self._verify_runtime_before_start(root, self._server_binary.parent)
        env = self._attempt_env
        if env is None:
            try:
                env = self._build_child_env(backend, root, self._runtime_exe_dir(True))
            except _BackendUnavailable as exc:
                logging.warning("OmniVoice-Backend %s nicht verfügbar (%s).", backend, exc.reason)
                return False
        started_at = time.perf_counter()
        self._server_generation += 1
        generation = self._server_generation
        log_handle = None
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            logs_dir = root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / "omnivoice-server.log"
            try:
                if log_path.is_file() and log_path.stat().st_size >= 2 * 1024 * 1024:
                    os.replace(log_path, log_path.with_name(log_path.name + ".1"))
            except OSError:
                pass
            try:
                log_offset = log_path.stat().st_size if log_path.is_file() else 0
            except OSError:
                log_offset = 0
            log_handle = log_path.open("ab")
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
            self._server_backend = backend
            self._server_log_path = log_path
            self._server_log_offset = log_offset
            self._server_confirmed_backend = "unknown"
            self._server_codec_backend = "unknown"
            self.chapter_backend = "unknown"
            self.codec_backend = "unknown"
            log_handle = None  # now owned by self._server_log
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
            logging.info(
                "OmniVoice-Resident-Server bereit auf 127.0.0.1:%d (angefordert %s, bestätigt %s)",
                port, backend, confirmed if confirmed in _KNOWN_BACKENDS else "unbestätigt",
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

    def _stop_server(self) -> None:
        proc, log_handle = self._server_proc, self._server_log
        self._server_proc = None
        self._server_port = None
        self._server_log = None
        self._server_backend = None
        self._server_log_path = None
        self._server_log_offset = 0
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
                env = self._build_child_env(backend, self._root, self._runtime_exe_dir(True))
            except _BackendUnavailable as exc:
                self._mark_backend_failed(backend, exc.reason)
                logging.warning("OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.", backend, exc.reason)
                continue
            self._attempt_backend, self._attempt_env, self._attempt_root = backend, env, self._root
            try:
                # A restart after a cancelled request or crash skips the expensive GPU warm-up.
                started = self._start_server(self._root, cancel=cancel, warmup=False)
            finally:
                self._attempt_backend = self._attempt_env = self._attempt_root = None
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
        seed = seed_override if seed_override is not None else self._seed_for(voice)
        self._check_dead_server()
        self._ensure_server(cancel)
        if cancel.is_set():
            return

        errors: list[str] = []
        attempted: list[str] = []
        temp_paths: list[Path] = []
        cli_base_argv: list[str] | None = None

        def cli_argv() -> list[str]:
            nonlocal cli_base_argv
            if cli_base_argv is None:
                argv = [
                    str(self._binary), "--model", str(self._base), "--codec", str(self._tokenizer),
                    "-o", "-", "--lang", language,
                ]
                if voice.ref_audio:
                    ref_wav = self._prepare_wav(Path(voice.ref_audio), temp_paths)
                    fd, name = tempfile.mkstemp(suffix=".ref.txt")
                    os.close(fd)
                    ref_txt = Path(name)
                    temp_paths.append(ref_txt)
                    ref_txt.write_text(voice.ref_text, encoding="utf-8")
                    argv += ["--ref-wav", str(ref_wav), "--ref-text", str(ref_txt)]
                elif voice.speaker:
                    argv += ["--instruct", voice.speaker]
                argv += ["--seed", str(seed)]
                cli_base_argv = argv
            return cli_base_argv

        try:
            while True:
                if cancel.is_set():
                    return
                backend = self._next_backend()
                if backend is None or backend in attempted:
                    if errors:
                        raise EngineError(errors[-1])
                    raise EngineError("OmniVoice: kein nutzbares Synthese-Backend verfügbar.")
                attempted.append(backend)
                use_server = self._server_binary is not None and self._root is not None

                if use_server:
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
                    if not can_reuse and self._server_active and self._server_binary.is_file():
                        try:
                            env = self._build_child_env(backend, self._root, self._runtime_exe_dir(True))
                        except _BackendUnavailable as exc:
                            self._mark_backend_failed(backend, exc.reason)
                            self._record_backend_result("unavailable", backend, "unknown")
                            logging.warning(
                                "OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.",
                                backend, exc.reason,
                            )
                            errors.append(f"OmniVoice-Backend {backend} nicht verfügbar ({exc.reason}).")
                            continue
                        self._attempt_backend, self._attempt_env, self._attempt_root = backend, env, self._root
                        try:
                            warmup = not self._server_dirty
                            self.chapter_backend = "unknown"
                            started = self._start_server(self._root, cancel=cancel, warmup=warmup)
                        finally:
                            self._attempt_backend = self._attempt_env = self._attempt_root = None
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
                    if (
                        self._server_proc is not None and self._server_port is not None
                        and self._server_proc.poll() is None
                        and self._server_backend in (None, backend)
                    ):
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

                # CLI path: same selected backend, fresh child environment.
                try:
                    env = self._build_child_env(backend, self._root, self._runtime_exe_dir(False))
                except _BackendUnavailable as exc:
                    self._mark_backend_failed(backend, exc.reason)
                    self._record_backend_result("unavailable", backend, "unknown")
                    logging.warning(
                        "OmniVoice-Backend %s nicht verfügbar (%s); übersprungen.",
                        backend, exc.reason,
                    )
                    errors.append(f"OmniVoice-Backend {backend} nicht verfügbar ({exc.reason}).")
                    continue
                argv = cli_argv()
                backend_info: dict[str, str] = {"backend": "unknown", "codec": "unknown"}
                self._attempt_backend, self._attempt_env, self._attempt_root = backend, env, self._root
                self._attempt_backend_info = backend_info
                self.chapter_backend = "unknown"
                yielded = False
                try:
                    for chunk in self._run_once(argv, text, cancel, backend == "cpu"):
                        if cancel.is_set():
                            if yielded:
                                self.chapter_backend = backend_info.get("backend", "unknown")
                            return
                        yielded = True
                        yield chunk
                    if cancel.is_set():
                        if yielded:
                            self.chapter_backend = backend_info.get("backend", "unknown")
                        return
                    confirmed = backend_info.get("backend", "unknown")
                    if not self._confirmation_matches(backend, confirmed):
                        self._mark_backend_failed(backend, "unconfirmed")
                        self.chapter_backend = confirmed
                        self._record_backend_result("failed", backend, confirmed)
                        if yielded:
                            logging.warning(
                                "OmniVoice-Backend %s nicht bestätigt (Log meldet %s); "
                                "keine Wiederholung nach bereits ausgegebener Audiospur.",
                                backend, confirmed,
                            )
                            return
                        logging.warning(
                            "OmniVoice-Backend %s nicht bestätigt (Log meldet %s); Backend-Fallback.",
                            backend, confirmed,
                        )
                        errors.append(f"OmniVoice-Backend {backend} nicht bestätigt ({confirmed}).")
                        continue
                    self.chapter_backend = confirmed
                    self.codec_backend = backend_info.get("codec", "unknown")
                    self._record_backend_result("confirmed", backend, confirmed)
                    return
                except _TextModelError as exc:
                    raise EngineError(str(exc)) from exc
                except _GpuCrash as exc:
                    if cancel.is_set():
                        return
                    self._mark_backend_failed(backend, "gpu_crash")
                    if yielded:
                        self.chapter_backend = backend_info.get("backend", "unknown")
                        raise EngineError(self._gpu_error(str(exc), backend, exhausted=False)) from exc
                    logging.warning("OmniVoice-GPU-Laufzeit abgestürzt (%s); Backend-Fallback.", backend)
                    errors.append(self._gpu_error(str(exc), backend))
                    continue
                except _RunError as exc:
                    if cancel.is_set():
                        return
                    message = str(exc)
                    if yielded:
                        self.chapter_backend = backend_info.get("backend", "unknown")
                        raise EngineError(message) from exc
                    if _is_text_model_error(message):
                        raise EngineError(message) from exc
                    self._mark_backend_failed(backend, "run")
                    logging.warning("OmniVoice-CLI-Laufzeit fehlgeschlagen; Backend-Fallback.")
                    errors.append(message)
                    continue
                finally:
                    self._attempt_backend = self._attempt_env = self._attempt_root = None
                    self._attempt_backend_info = None
        finally:
            for path in temp_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _seed_for(self, voice: Voice) -> int:
        if voice.ref_audio or not voice.id.startswith("preset:"):
            return max(1, int.from_bytes(hashlib.sha256(voice.id.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF)
        preset_id = voice.id.split(":")[1] if voice.id.startswith("preset:") else ""
        preset = next((p for p in self._presets if str(p.get("id")) == preset_id), None)
        return max(1, int(preset.get("seed", 4242)) if preset else 4242)

    def _synthesize_via_server(self, text: str, voice: Voice, language: str, seed: int,
                               cancel: threading.Event) -> Iterator[AudioChunk]:
        temp_paths: list[Path] = []
        try:
            payload: dict = {
                "input": text.rstrip("\r\n"), "response_format": "wav",
                "language": language, "seed": int(seed),
            }
            if voice.ref_audio:
                name = self._server_voice(voice, temp_paths, cancel)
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
                    pcm = wav.readframes(frames)
            except Exception as exc:  # noqa: BLE001
                performance.record(
                    "omnivoice_request_error",
                    duration_ms=request_ms,
                    seed=int(seed),
                    server_generation=self._server_generation,
                )
                raise _ServerUnavailable(f"WAV nicht lesbar: {exc}") from exc
            audio_seconds = frames / float(frame_rate) if frame_rate else 0.0
            performance.record(
                "omnivoice_wav_arrival",
                duration_ms=request_ms,
                wav_bytes=len(body),
                pcm_bytes=len(pcm),
                audio_seconds=audio_seconds,
                chunks=(len(pcm) + _CHUNK_BYTES - 1) // _CHUNK_BYTES,
                seed=int(seed),
                server_generation=self._server_generation,
                force_cpu=1 if self._force_cpu else 0,
            )
            for offset in range(0, len(pcm), _CHUNK_BYTES):
                if cancel.is_set():
                    return
                yield AudioChunk(pcm=pcm[offset:offset + _CHUNK_BYTES], sample_rate=_SAMPLE_RATE)
        finally:
            for path in temp_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _server_voice(self, voice: Voice, temp_paths: list[Path], cancel: threading.Event) -> str | None:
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
        ref_wav = self._prepare_wav(source, temp_paths)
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

    def _prepare_wav(self, source: Path, temp_paths: list[Path]) -> Path:
        """Convert WAV/FLAC/OGG reference audio to a plain PCM16 mono WAV (runtime needs WAV)."""
        import soundfile as sf

        fd, name = tempfile.mkstemp(suffix=".ref.wav")
        os.close(fd)
        dest = Path(name)
        temp_paths.append(dest)
        try:
            data, rate = sf.read(str(source), dtype="float32", always_2d=True)
            if data.shape[1] > 1:
                data = data.mean(axis=1)
            else:
                data = data[:, 0]
            sf.write(str(dest), data, int(rate), subtype="PCM_16", format="WAV")
        except Exception as exc:  # noqa: BLE001 - soundfile raises various types
            raise EngineError(f"Referenz-Audiodatei konnte nicht gelesen werden: {exc}") from exc
        return dest

    def _run_once(self, argv: list[str], text: str, cancel: threading.Event, cpu: bool) -> Iterator[AudioChunk]:
        backend = self._attempt_backend or ("cpu" if cpu else self._default_backend())
        root = self._attempt_root if self._attempt_root is not None else self._root
        binary = Path(self._binary).resolve() if self._binary is not None else Path(argv[0]).resolve()
        self._verify_runtime_before_start(root, binary.parent)
        env = self._attempt_env
        if env is None:
            try:
                env = self._build_child_env(backend, root, binary.parent)
            except _BackendUnavailable as exc:
                raise EngineError(f"OmniVoice-Backend {backend} nicht verfügbar ({exc.reason}).") from exc
        else:
            env = dict(env)
        backend_info = self._attempt_backend_info
        if backend_info is None:
            backend_info = {}
        backend_info.setdefault("backend", "unknown")
        launch_started = time.perf_counter()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self._child_runtime_cwd(binary.parent)),
                env=env,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as exc:
            raise _RunError(f"OmniVoice-Synthese konnte nicht gestartet werden: {exc}") from exc
        _track_child(proc)
        self._cli_generation += 1
        generation = self._cli_generation
        launch_fields = {
            "generation": generation,
            "cpu": 1 if backend == "cpu" else 0,
            "requested_cpu": 1 if backend == "cpu" else 0,
            "confirmed_cpu": -1,
            "backend_known": 0,
            "forced_cpu": 1 if self._force_cpu else 0,
            "chars": len(text),
            "pid": int(getattr(proc, "pid", 0) or 0),
        }
        launch_fields.update(_backend_flags("requested", backend))
        performance.record("omnivoice_cli_launch", **launch_fields)
        with self._procs_lock:
            self._procs.append(proc)
        out_q: "queue.Queue[bytes | None]" = queue.Queue()
        deadline = time.monotonic() + _RUN_TIMEOUT
        err_buf = bytearray()
        err_lock = threading.Lock()
        line_tail = bytearray()

        def parse_line(raw: bytes) -> None:
            match = _LM_BACKEND_RE.search(raw)
            if match:
                backend_info["backend"] = _backend_from_device(
                    match.group(1).decode("ascii", "replace")
                )
            codec_match = _CODEC_BACKEND_RE.search(raw)
            if codec_match:
                backend_info["codec"] = _backend_from_device(
                    codec_match.group(1).decode("ascii", "replace")
                )

        chunk_count = 0
        pcm_bytes = 0
        first_chunk_at: float | None = None

        def pump_err() -> None:
            try:
                fd = proc.stderr.fileno()
                while True:
                    data = os.read(fd, 8192)
                    if not data:
                        break
                    with err_lock:
                        err_buf.extend(data)
                        if len(err_buf) > 65536:
                            del err_buf[:-65536]
                        line_tail.extend(data)
                        while True:
                            newline = line_tail.find(b"\n")
                            if newline < 0:
                                break
                            raw_line = bytes(line_tail[:newline])
                            del line_tail[:newline + 1]
                            parse_line(raw_line)
            except Exception:  # noqa: BLE001
                pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_q), name="omnivoice-out", daemon=True)
        t_err = threading.Thread(target=pump_err, name="omnivoice-err", daemon=True)
        t_out.start()
        t_err.start()
        try:
            try:
                proc.stdin.write(text.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

            buffer = bytearray()
            header_done = False
            audio_yielded = False
            while True:
                if cancel.is_set():
                    _terminate(proc)
                    return
                if time.monotonic() >= deadline:
                    _terminate(proc)
                    raise _RunError(self._timeout_error())
                try:
                    item = out_q.get(timeout=_CANCEL_POLL)
                except queue.Empty:
                    if proc.poll() is not None and not t_out.is_alive():
                        break
                    continue
                if item is None:
                    break
                buffer.extend(item)
                if not header_done:
                    consumed = self._parse_wav_header(buffer)
                    if consumed is None:
                        continue
                    del buffer[:consumed]
                    header_done = True
                while len(buffer) >= _CHUNK_BYTES:
                    chunk = bytes(buffer[:_CHUNK_BYTES])
                    del buffer[:_CHUNK_BYTES]
                    paused = time.monotonic()
                    audio_yielded = True
                    if first_chunk_at is None:
                        first_chunk_at = time.perf_counter()
                    chunk_count += 1
                    pcm_bytes += len(chunk)
                    yield AudioChunk(pcm=chunk, sample_rate=_SAMPLE_RATE)
                    # Playback backpressure is not synthesis time.
                    deadline += time.monotonic() - paused
            if header_done and len(buffer) >= 2:
                usable = len(buffer) - (len(buffer) % 2)
                if usable:
                    paused = time.monotonic()
                    audio_yielded = True
                    if first_chunk_at is None:
                        first_chunk_at = time.perf_counter()
                    chunk_count += 1
                    pcm_bytes += usable
                    yield AudioChunk(pcm=bytes(buffer[:usable]), sample_rate=_SAMPLE_RATE)
                    deadline += time.monotonic() - paused
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate(proc)
                raise _RunError(self._timeout_error())
            try:
                proc.wait(timeout=min(15.0, remaining))
            except subprocess.TimeoutExpired:
                _terminate(proc)
                if time.monotonic() >= deadline:
                    raise _RunError(self._timeout_error()) from None
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            t_err.join(timeout=2)
            with err_lock:
                if line_tail:
                    parse_line(bytes(line_tail))
                    line_tail.clear()
            rc = proc.returncode
            if cancel.is_set():
                return
            if rc is None:
                raise _RunError(
                    "OmniVoice-Syntheseprozess wurde nicht beendet (kein Exit-Code verfügbar)."
                )
            if rc != 0:
                message = self._clean_error(err_buf.decode("utf-8", "replace"))
                if _is_native_crash(rc):
                    raise _GpuCrash(message or f"Exit-Code {rc}")
                raise _RunError(self._friendly_error(message, rc))
            if not header_done:
                raise _RunError("OmniVoice-Synthese wurde ohne gültige WAV-Ausgabe beendet (Exit-Code 0).")
            if not audio_yielded:
                raise _RunError("OmniVoice-Synthese wurde ohne Audiodaten beendet (Exit-Code 0).")
        finally:
            with err_lock:
                if line_tail:
                    parse_line(bytes(line_tail))
                    line_tail.clear()
            confirmed = backend_info.get("backend", "unknown")
            done_fields = {
                "generation": generation,
                "duration_ms": (time.perf_counter() - launch_started) * 1000.0,
                "first_chunk_ms": ((first_chunk_at - launch_started) * 1000.0) if first_chunk_at is not None else -1,
                "chunks": chunk_count,
                "pcm_bytes": pcm_bytes,
                "returncode": int(proc.poll()) if proc.poll() is not None else -1,
                "cpu": 1 if backend == "cpu" else 0,
                "cancelled": 1 if cancel.is_set() else 0,
                "confirmed_cpu": 1 if confirmed == "cpu" else 0,
                "backend_known": 1 if confirmed in _KNOWN_BACKENDS else 0,
            }
            done_fields.update(_backend_flags("requested", backend))
            done_fields.update(_backend_flags("confirmed", confirmed))
            performance.record("omnivoice_cli_done", **done_fields)
            if proc.poll() is None:
                _terminate(proc)
            _untrack_child(proc)
            with self._procs_lock:
                if proc in self._procs:
                    self._procs.remove(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

    @staticmethod
    def _parse_wav_header(buffer: bytearray) -> int | None:
        """Return header length once the 'data' chunk starts, else None (wait for more bytes)."""
        if len(buffer) < 12:
            return None
        if buffer[:4] != b"RIFF" or buffer[8:12] != b"WAVE":
            raise _RunError("OmniVoice lieferte keine gültige WAV-Ausgabe.")
        pos = 12
        while True:
            if len(buffer) < pos + 8:
                return None
            chunk_id = bytes(buffer[pos:pos + 4])
            size = int.from_bytes(buffer[pos + 4:pos + 8], "little")
            if chunk_id == b"data":
                return pos + 8
            pos += 8 + size + (size & 1)
            if pos > 1024 * 1024:
                raise _RunError("OmniVoice-WAV-Kopf ist unerwartet groß.")

    @staticmethod
    def _timeout_error() -> str:
        return f"OmniVoice-Synthese hat das Zeitlimit von {_RUN_TIMEOUT:g} Sekunden überschritten."

    @staticmethod
    def _clean_error(text: str) -> str:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        interesting = [l for l in lines if "error" in l.lower() or "fatal" in l.lower()
                       or "unsupported" in l.lower() or "failed" in l.lower()]
        return "\n".join(interesting[-4:] or lines[-4:])

    @staticmethod
    def _friendly_error(message: str, returncode: int) -> str:
        lowered = message.lower()
        if "instruct" in lowered and ("vocabulary" in lowered or "unsupported" in lowered):
            return "OmniVoice-Stimmvorgabe ungültig. Bitte eine der vorgefertigten Stimmen wählen."
        if "ref" in lowered and ("text" in lowered or "wav" in lowered):
            return f"OmniVoice-Referenzstimme konnte nicht verwendet werden: {message}"
        return f"OmniVoice-Synthese fehlgeschlagen (Exit-Code {returncode}): {message or 'keine Details'}"

    @staticmethod
    def _gpu_error(details: str, backend: str | None = None, exhausted: bool = True) -> str:
        label = {"cuda": "CUDA", "vulkan": "Vulkan"}.get(backend or "", "GPU")
        if exhausted:
            return (
                f"OmniVoice ist auf der {label}-Laufzeit abgestürzt und auch der Ausweichweg "
                f"schlug fehl. Details: {details}"
            )
        return (
            f"OmniVoice ist auf der {label}-Laufzeit nach bereits ausgegebener Audiospur "
            f"abgestürzt; keine doppelte Ausgabe. Details: {details}"
        )

    def backend_status(self) -> dict:
        """Report original mode, confirmed LM/codec backend and last anonymous fallback reason."""
        mode = self._requested_mode()
        confirmed = self.chapter_backend if self.chapter_backend in _KNOWN_BACKENDS else "unknown"
        codec = self.codec_backend if self.codec_backend in _KNOWN_BACKENDS else "unknown"
        return {
            "requested": mode,
            "confirmed": confirmed,
            "codec": codec,
            "fallback_reason": self.last_fallback_reason,
        }

    def stop(self) -> None:
        with self._procs_lock:
            procs = list(self._procs)
        for proc in procs:
            _terminate(proc)

    def unload(self) -> None:
        self.stop()
        self._stop_server()
        self._loaded = False
        self._binary = self._base = self._tokenizer = None
        self._root = None
        self._server_active = False
        self._server_dirty = False
        self._attempt_backend = self._attempt_env = self._attempt_root = None
        self._attempt_backend_info = None
        self._runtime_cwd = None
        self._server_backend = None
        self._server_log_path = None
        self._server_log_offset = 0
        self._server_confirmed_backend = "unknown"
        self._server_codec_backend = "unknown"
        self.chapter_backend = "unknown"
        self.codec_backend = "unknown"
