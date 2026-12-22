"""Per-model generation override capabilities and validation.

Only controls verified against a concrete installed runtime build are exposed.
OmniVoice seed is pinned to the shipped ``omnivoice.cpp`` build (manifest and
executable hashes); Qwen seed is pinned to the installed RealtimeTTS /
qwentts_cpp binding and ``qwen.dll``.  Piper exposes none.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from .paths import ROOT

SEED_MIN = 0
SEED_MAX = 0x7FFFFFFF

_SEED_ENGINES = frozenset({"omnivoice", "qwen"})

# Verified shipped OmniVoice runtime: omnivoice.cpp 040c8b3 (2026-09-05).
OMNIVOICE_BUILD = "omnivoice.cpp 040c8b3 (2026-09-05)"
OMNIVOICE_MANIFEST_SHA256 = "9b4dfa1a21e4c8d91f6562758f3cc0a4623c91f90a4387c8927daf2f60efc748"
OMNIVOICE_BINARY_SHA256 = {
    "omnivoice-tts-windows-x86_64.exe": "905271da142eeab98249a254d8ef5aec7c33f1632ccfcbc4dde47307c4a95b0b",
    "tts-server-windows-x86_64.exe": "f08af8f1f7becfdb8e49bef70c038f5996701903fe8d8141cdeb5ed4247128ab",
}

# Verified installed Qwen runtime: RealtimeTTS 0.8.10 / realtimetts-qwen-native 0.2.0 (ABI 5).
QWEN_BUILD = "realtimetts 0.8.10 / qwentts_cpp 0.2.0 (ABI 5)"
QWEN_REALTIMETTS_VERSION = "0.8.10"
QWEN_NATIVE_VERSION = "0.2.0"
QWEN_ABI = 5
QWEN_DLL_SHA256 = "f062b2c84623ad5629b4d52c2bb1602c34388dd26f84cc0e959430430324ef0e"
QWEN_GGML_CUDA_SHA256 = "f44a66cfed86edafc809c0da3d5e27b030758390cb3813c4c2a196d851532d02"

_hash_lock = threading.Lock()
_hash_cache: dict[tuple[str, int, int], str] = {}
_omnivoice_cache: dict[tuple, dict] = {}
_qwen_verified: tuple[tuple, dict] | None = None


def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns
    except OSError:
        return None


def _dir_stat_key(directory: Path) -> tuple:
    """Cheap cache key covering every file checked against a manifest."""
    items: list[tuple] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_file():
                        stat = entry.stat()
                        items.append((entry.name, stat.st_size, stat.st_mtime_ns))
                except OSError:
                    items.append((entry.name, None, None))
    except OSError:
        return ()
    return tuple(sorted(items))


def _sha256_file(path: Path) -> str:
    try:
        resolved = path.resolve()
        stat = resolved.stat()
    except OSError as exc:
        raise ValueError(f"Datei nicht lesbar: {path.name}") from exc
    key = (str(resolved), stat.st_size, stat.st_mtime_ns)
    with _hash_lock:
        cached = _hash_cache.get(key)
    if cached is not None:
        return cached
    try:
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise ValueError(f"Datei nicht lesbar: {resolved.name}") from exc
    value = digest.hexdigest()
    with _hash_lock:
        _hash_cache[key] = value
    return value


def _resolve_path(value) -> Path:
    path = Path(str(value)).expanduser()
    if path.is_absolute():
        return path.resolve()
    candidate = (ROOT / path).resolve()
    root = ROOT.resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"Pfad verlässt den Portable-Ordner: {value}")
    return candidate


def _failed(engine: str, build: str, errors: list[str]) -> dict:
    return {"engine": engine, "verified": False, "build": build, "errors": errors}


def _omnivoice_identity(model: dict) -> dict:
    omni = (model or {}).get("omnivoice") or {}
    binary_value = omni.get("binary") or "bin/omnivoice/omnivoice-tts-windows-x86_64.exe"
    server_value = omni.get("server_binary") or "bin/omnivoice/tts-server-windows-x86_64.exe"
    errors: list[str] = []
    try:
        binary = _resolve_path(binary_value)
        server = _resolve_path(server_value)
    except (OSError, ValueError) as exc:
        return _failed("omnivoice", OMNIVOICE_BUILD, [str(exc)])
    manifest = binary.parent / "checksums.sha256"
    cache_key = (
        str(binary), _stat_key(binary),
        str(server), _stat_key(server),
        str(manifest), _stat_key(manifest),
        _dir_stat_key(binary.parent),
    )
    with _hash_lock:
        cached = _omnivoice_cache.get(cache_key)
    if cached is not None:
        return dict(cached)
    try:
        for name, path in (
            ("omnivoice-tts-windows-x86_64.exe", binary),
            ("tts-server-windows-x86_64.exe", server),
        ):
            expected = OMNIVOICE_BINARY_SHA256[name]
            if not path.is_file():
                errors.append(f"{name}: Datei fehlt")
                continue
            try:
                if _sha256_file(path) != expected:
                    errors.append(f"{name}: Build-Hash weicht ab")
            except (OSError, ValueError) as exc:
                errors.append(f"{name}: {exc}")

        try:
            manifest_present = manifest.is_file()
        except OSError:
            manifest_present = False
        if not manifest_present:
            errors.append("checksums.sha256: Datei fehlt")
        else:
            try:
                if _sha256_file(manifest) != OMNIVOICE_MANIFEST_SHA256:
                    errors.append("checksums.sha256: Manifest-Hash weicht ab")
                else:
                    lines = manifest.read_text(encoding="utf-8").splitlines()
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        parts = line.split(None, 1)
                        if len(parts) != 2:
                            errors.append("checksums.sha256: ungültige Zeile")
                            break
                        expected, name = parts[0].lower(), parts[1].strip()
                        target = (binary.parent / name).resolve()
                        if target.parent != binary.parent.resolve():
                            errors.append(f"checksums.sha256: ungültiger Pfad {name!r}")
                            break
                        if not target.is_file():
                            errors.append(f"{name}: Datei fehlt")
                            continue
                        if _sha256_file(target) != expected:
                            errors.append(f"{name}: Hash weicht ab")
            except (OSError, ValueError) as exc:
                errors.append(f"checksums.sha256: {exc}")
    except OSError as exc:
        errors.append(f"Build-Prüfung nicht lesbar: {exc}")

    if errors:
        return _failed("omnivoice", OMNIVOICE_BUILD, errors)
    identity = {
        "engine": "omnivoice",
        "verified": True,
        "build": OMNIVOICE_BUILD,
        "binary_sha256": OMNIVOICE_BINARY_SHA256["omnivoice-tts-windows-x86_64.exe"],
        "server_sha256": OMNIVOICE_BINARY_SHA256["tts-server-windows-x86_64.exe"],
        "errors": [],
    }
    with _hash_lock:
        _omnivoice_cache[cache_key] = identity
    return dict(identity)


def _qwen_identity(model: dict) -> dict:
    global _qwen_verified
    del model
    errors: list[str] = []
    module_version = ""
    abi = 0
    dll_hash = ""
    cuda_hash = ""
    lib_dir: Path | None = None
    import_error: Exception | None = None
    try:
        import qwentts_cpp
    except Exception as exc:  # noqa: BLE001 - missing/broken native binding means unverified
        qwentts_cpp = None
        import_error = exc
    cache_key: tuple | None = None
    if qwentts_cpp is not None:
        try:
            lib_dir = Path(qwentts_cpp.__file__).resolve().parent / "lib"
            lib_key = (
                _stat_key(lib_dir / "qwen.dll"),
                _stat_key(lib_dir / "ggml-cuda.dll"),
            )
            if None not in lib_key:
                cache_key = lib_key
        except Exception:  # noqa: BLE001 - broken module metadata means unverified
            lib_dir = None
    if cache_key is not None:
        with _hash_lock:
            cached = _qwen_verified
        if cached is not None and cached[0] == cache_key:
            return dict(cached[1])
    try:
        realtime_version = importlib.metadata.version("realtimetts")
    except importlib.metadata.PackageNotFoundError:
        realtime_version = ""
        errors.append("realtimetts nicht installiert")
    try:
        native_version = importlib.metadata.version("realtimetts-qwen-native")
    except importlib.metadata.PackageNotFoundError:
        native_version = ""
        errors.append("realtimetts-qwen-native nicht installiert")
    if qwentts_cpp is None:
        errors.append(f"qwentts_cpp: {import_error}")
    else:
        try:
            module_version = str(getattr(qwentts_cpp, "__version__", ""))
            abi = int(getattr(qwentts_cpp, "QT_ABI_VERSION", 0))
            if lib_dir is None:
                lib_dir = Path(qwentts_cpp.__file__).resolve().parent / "lib"
            dll_hash = _sha256_file(lib_dir / "qwen.dll")
            cuda_hash = _sha256_file(lib_dir / "ggml-cuda.dll")
        except Exception as exc:  # noqa: BLE001 - missing/broken native binding means unverified
            errors.append(f"qwentts_cpp: {exc}")

    if realtime_version and realtime_version != QWEN_REALTIMETTS_VERSION:
        errors.append(f"realtimetts {realtime_version} != {QWEN_REALTIMETTS_VERSION}")
    if native_version and native_version != QWEN_NATIVE_VERSION:
        errors.append(f"realtimetts-qwen-native {native_version} != {QWEN_NATIVE_VERSION}")
    if module_version and module_version != QWEN_NATIVE_VERSION:
        errors.append(f"qwentts_cpp {module_version} != {QWEN_NATIVE_VERSION}")
    if abi and abi != QWEN_ABI:
        errors.append(f"qwentts_cpp ABI {abi} != {QWEN_ABI}")
    if dll_hash and dll_hash != QWEN_DLL_SHA256:
        errors.append("qwen.dll: Build-Hash weicht ab")
    if cuda_hash and cuda_hash != QWEN_GGML_CUDA_SHA256:
        errors.append("ggml-cuda.dll: Build-Hash weicht ab")
    if not errors and (not realtime_version or not native_version or not module_version or not abi or not dll_hash or not cuda_hash):
        errors.append("Qwen-Laufzeit unvollständig")

    if errors:
        return _failed("qwen", QWEN_BUILD, errors)
    identity = {
        "engine": "qwen",
        "verified": True,
        "build": QWEN_BUILD,
        "realtimetts": realtime_version,
        "qwentts_cpp": module_version,
        "abi": abi,
        "qwen_dll_sha256": dll_hash,
        "ggml_cuda_sha256": cuda_hash,
        "errors": [],
    }
    if cache_key is not None:
        with _hash_lock:
            _qwen_verified = (cache_key, identity)
    return dict(identity)


def _piper_identity() -> dict:
    try:
        version = importlib.metadata.version("piper_tts")
    except importlib.metadata.PackageNotFoundError:
        return _failed("piper", "", ["piper_tts nicht installiert"])
    return {"engine": "piper", "verified": True, "build": f"piper_tts {version}", "errors": []}


def runtime_identity(model: dict) -> dict:
    """Return the concrete installed runtime build and whether it is verified."""
    engine = str((model or {}).get("engine", ""))
    if engine == "omnivoice":
        return _omnivoice_identity(model)
    if engine == "qwen":
        return _qwen_identity(model)
    if engine == "piper":
        return _piper_identity()
    return _failed(engine, "", [f"unbekannte Engine: {engine!r}"])


def capabilities(model: dict) -> dict:
    engine = str((model or {}).get("engine", ""))
    if engine not in _SEED_ENGINES:
        return {}
    if not runtime_identity(model).get("verified"):
        return {}
    return {"seed": {"min": SEED_MIN, "max": SEED_MAX}}


def validate_generation(model: dict, value) -> Mapping:
    """Validate overrides and return an immutable mapping.

    Missing overrides are represented by ``{}`` (or ``None``); unsupported
    keys and invalid values raise ``ValueError``.  Defaults never trigger the
    runtime build check.
    """
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ValueError("generation muss ein Objekt sein")
    if not value:
        return MappingProxyType({})
    caps = capabilities(model)
    validated: dict[str, int] = {}
    for key, raw in value.items():
        if key not in caps:
            raise ValueError(f"Unbekannte Generierungseinstellung: {key!r}")
        spec = caps[key]
        if key == "seed":
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError("seed muss eine ganze Zahl sein")
            if raw < spec["min"] or raw > spec["max"]:
                raise ValueError(
                    f"seed muss zwischen {spec['min']} und {spec['max']} liegen"
                )
            validated[key] = int(raw)
        else:
            raise ValueError(f"Unbekannte Generierungseinstellung: {key!r}")
    return MappingProxyType(validated)
