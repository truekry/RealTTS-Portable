"""Per-model generation override capabilities and validation.

Only controls verified against a concrete installed runtime build are exposed.
OmniVoice seed is pinned to the shipped ``omnivoice.cpp`` build (manifest and
executable hashes); Qwen seed is pinned to the installed RealtimeTTS /
qwentts_cpp binding and ``qwen.dll``.  Piper exposes none.

The optional OmniVoice CUDA plugin and Qwen candidate DLL set are verified
against hashes stored separately from the shipped runtime; both stay inactive
until those hashes are confirmed.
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
# Statisch geprüft: OmniVoice-CUDA-Plugin, GGML d5152bf4, sm_75, ABI 2, Hash freigegeben.
OMNIVOICE_CUDA_PLUGIN_SHA256 = "d18085a8eac2e3c0e56b77fce534c8810060d81c08ab9fced7b8f6bc0fd63b26"

# Opt-in-Variante B: getrennte EXEs unter bin/omnivoice-fast, nur mit
# REALTTS_OMNIVOICE_FAST=1 beim Prozessstart. Die Originale unter bin/omnivoice
# bleiben bytegleich und sind Voraussetzung (gemeinsame GGML-Module).
OMNIVOICE_FAST_ENV = "REALTTS_OMNIVOICE_FAST"
OMNIVOICE_FAST_DIR_NAME = "omnivoice-fast"
OMNIVOICE_ORIGINAL_DIR_NAME = "omnivoice"
OMNIVOICE_FAST_EXE_NAMES = (
    "omnivoice-tts-windows-x86_64.exe",
    "tts-server-windows-x86_64.exe",
)
OMNIVOICE_FAST_RUNTIME_DLL_NAMES = (
    "msvcp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "vcomp140.dll",
)
OMNIVOICE_FAST_RUNTIME_FILES = OMNIVOICE_FAST_EXE_NAMES + OMNIVOICE_FAST_RUNTIME_DLL_NAMES
# Geprüfte Fast-Werte (22.12.2026): Build-Kennung, sechs Datei-Hashes und
# Manifest-Hash des Fast-Ordners; gegen das geprüfte Fast-Manifest bestätigt.
# Der Fast-Ordner enthält diese sechs Dateien plus checksums.sha256.
OMNIVOICE_FAST_BUILD = "omnivoice.cpp df5059a (2026-12-22)"
OMNIVOICE_FAST_BINARY_SHA256: dict[str, str] = {
    "msvcp140.dll": "59d325227321d52b9a523ea401ce6787a5d59f78229a0ff3a6f124e5d3445685",
    "omnivoice-tts-windows-x86_64.exe": "3bfebc30474b0832b034322c85c55e8de7276b845530c9d452cca550c15753e3",
    "tts-server-windows-x86_64.exe": "178cf5a6a6f93b163f776c9ae2893285a79f29788e23bfa8f05c5c8b607f0921",
    "vcomp140.dll": "294397f642d824a97de354aa625f993a97f34d729eca1bde56d5a897ae574888",
    "vcruntime140.dll": "eb1ee979bf02324712346e5bdbfc59c785388bc50d18cc2688aae4b0734915a0",
    "vcruntime140_1.dll": "a14b4a42a2c6df04d6d53a8340816023d953406f7f3d94996c7cab30c414ff63",
}
OMNIVOICE_FAST_MANIFEST_SHA256 = "06dc77a9438a606f88c4270d02936ed10925f1122125b32519b0004137aae85b"
_OMNIVOICE_SHIPPED_GGML_PLUGINS = frozenset({
    "ggml-base.dll",
    "ggml.dll",
    "ggml-vulkan.dll",
    "ggml-cpu-alderlake.dll",
    "ggml-cpu-cannonlake.dll",
    "ggml-cpu-cascadelake.dll",
    "ggml-cpu-haswell.dll",
    "ggml-cpu-icelake.dll",
    "ggml-cpu-sandybridge.dll",
    "ggml-cpu-skylakex.dll",
    "ggml-cpu-sse42.dll",
    "ggml-cpu-x64.dll",
})

# Verified installed Qwen runtime: RealtimeTTS 0.8.10 / realtimetts-qwen-native 0.2.0 (ABI 5).
QWEN_BUILD = "realtimetts 0.8.10 / qwentts_cpp 0.2.0 (ABI 5)"
QWEN_REALTIMETTS_VERSION = "0.8.10"
QWEN_NATIVE_VERSION = "0.2.0"
QWEN_ABI = 5
QWEN_DLL_SHA256 = "f062b2c84623ad5629b4d52c2bb1602c34388dd26f84cc0e959430430324ef0e"
QWEN_GGML_CUDA_SHA256 = "f44a66cfed86edafc809c0da3d5e27b030758390cb3813c4c2a196d851532d02"

# Isolated A/B candidate under ROOT/bin/qwen-cuda; hashes confirmed against native/qwen/MANIFEST.md (GGML c044c6f + Patch 353a246e, sm_75, ABI 5).
QWEN_CANDIDATE_ENV = "REALTTS_QWEN_CANDIDATE"
QWEN_CANDIDATE_BUILD = "qwentts.cpp b91bca4 / GGML c044c6f + Patch 353a246e / sm_75 ABI 5"
QWEN_CANDIDATE_LIBRARY_NAME = "qwen.dll"
QWEN_CANDIDATE_DLLS = (
    "qwen.dll",
    "ggml.dll",
    "ggml-base.dll",
    "ggml-cpu.dll",
    "ggml-cuda.dll",
)
QWEN_CANDIDATE_SHA256: dict[str, str] = {
    "qwen.dll": "3b1f32e32e9c8c95caa0f46c407d3c3c88d9c8d2eacb61426318d13f95677faa",
    "ggml.dll": "116c2ad85da50ac81f9eaf3ecd24a2a736d194feba9dbcf96971b4db3da6f716",
    "ggml-base.dll": "58a81bb85a4064ea1c9df2c3d04881370de9812aa55899937a622757e291b255",
    "ggml-cpu.dll": "2b8fb35b9af0a9f47604ee5d2816cf81ecb653ab12619347582b770780eb64ad",
    "ggml-cuda.dll": "aaded5179f3feb41990cbcc8e8b6298c475d91968849b5967b458540c29625d0",
}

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


def _sha256_file(path: Path, *, fresh: bool = False) -> str:
    try:
        resolved = path.resolve()
        stat = resolved.stat()
    except OSError as exc:
        raise ValueError(f"Datei nicht lesbar: {path.name}") from exc
    key = (str(resolved), stat.st_size, stat.st_mtime_ns)
    if not fresh:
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
    if not fresh:
        with _hash_lock:
            _hash_cache[key] = value
    return value


def _resolve_path(value, root: Path | None = None) -> Path:
    base = Path(root) if root is not None else ROOT
    path = Path(str(value)).expanduser()
    if path.is_absolute():
        return path.resolve()
    candidate = (base / path).resolve()
    resolved_root = base.resolve()
    if candidate != resolved_root and resolved_root not in candidate.parents:
        raise ValueError(f"Pfad verlässt den Portable-Ordner: {value}")
    return candidate


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdefABCDEF" for char in value)
    )


def _is_link_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(os.path, "isjunction", None)
        return bool(is_junction(path)) if is_junction is not None else False
    except OSError:
        return True


def _failed(engine: str, build: str, errors: list[str]) -> dict:
    return {"engine": engine, "verified": False, "build": build, "errors": errors}


def _omnivoice_fast_enabled() -> bool:
    return os.environ.get(OMNIVOICE_FAST_ENV, "").strip() == "1"


def omnivoice_fast_enabled() -> bool:
    """True only when the process was started with REALTTS_OMNIVOICE_FAST=1."""
    return _omnivoice_fast_enabled()


def _omnivoice_plugin_root(binary: Path) -> Path | None:
    try:
        if (binary.parent.name.lower() not in ("omnivoice", OMNIVOICE_FAST_DIR_NAME)
                or binary.parent.parent.name.lower() != "bin"):
            return None
        return binary.parents[2]
    except IndexError:
        return None


def _isolated_dll_directory_error(directory: Path, allowed: frozenset[str]) -> str | None:
    """Return an error label when an isolated DLL folder contains foreign or unreadable DLLs."""
    try:
        entries = list(os.scandir(Path(directory)))
    except (OSError, TypeError, ValueError):
        return "Ordner nicht lesbar"
    for entry in entries:
        name = entry.name.lower()
        if not name.endswith(".dll"):
            continue
        if name not in allowed:
            return f"Fremde DLL im isolierten Ordner: {entry.name}"
        try:
            is_link = entry.is_symlink()
            is_file = entry.is_file()
        except OSError:
            return f"DLL nicht prüfbar: {entry.name}"
        if is_link:
            return f"Link im isolierten Ordner nicht erlaubt: {entry.name}"
        if not is_file:
            return f"DLL ist keine Datei: {entry.name}"
    return None


def _omnivoice_cuda_plugin_path(root: Path) -> Path | None:
    """Cheap structural check of the isolated OmniVoice CUDA folder without hashing."""
    try:
        root_path = Path(root).resolve()
        expected = root_path / "bin" / "omnivoice-cuda" / "ggml-cuda.dll"
        if _isolated_dll_directory_error(expected.parent, frozenset({"ggml-cuda.dll"})) is not None:
            return None
        if expected.is_symlink():
            return None
        resolved = expected.resolve()
        is_file = resolved.is_file()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if resolved != expected or not is_file:
        return None
    return resolved


def _verify_omnivoice_cuda_plugin(root: Path) -> tuple[Path, str] | None:
    """Return (path, sha256) for a freshly verified OmniVoice CUDA plugin, else None."""
    trusted = str(OMNIVOICE_CUDA_PLUGIN_SHA256 or "").strip().lower()
    if not trusted:
        return None
    resolved = _omnivoice_cuda_plugin_path(root)
    if resolved is None:
        return None
    try:
        digest = _sha256_file(resolved, fresh=True)
    except (OSError, ValueError):
        return None
    if digest != trusted:
        return None
    return resolved, digest


def verified_omnivoice_cuda(root: Path) -> Path | None:
    """Return the verified bin/omnivoice-cuda/ggml-cuda.dll path or None.

    Requires a verified original OmniVoice build under ``root`` and a fresh
    match against the separately pinned plugin hash. No environment path is used.
    """
    trusted = str(OMNIVOICE_CUDA_PLUGIN_SHA256 or "").strip().lower()
    if not trusted:
        return None
    try:
        root_path = Path(root).resolve()
        is_dir = root_path.is_dir()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if not is_dir:
        return None
    plugin_path = _omnivoice_cuda_plugin_path(root_path)
    if plugin_path is None:
        return None
    model = {
        "engine": "omnivoice",
        "omnivoice": {
            "binary": str(root_path / "bin" / "omnivoice" / "omnivoice-tts-windows-x86_64.exe"),
            "server_binary": str(root_path / "bin" / "omnivoice" / "tts-server-windows-x86_64.exe"),
        },
    }
    identity = _omnivoice_identity(model, fresh=True)
    if not identity.get("verified"):
        return None
    confirmed = identity.get("cuda_plugin")
    if not isinstance(confirmed, Mapping) or not confirmed.get("verified"):
        return None
    if str(confirmed.get("sha256", "")).lower() != trusted:
        return None
    return plugin_path


def check_omnivoice_directory(directory: Path) -> None:
    """Reject foreign GGML plugins next to the OmniVoice executables.

    The original Vulkan/CPU path stays usable when checksums.sha256 is absent;
    only GGML plugin files present in the EXE folder are inspected.
    """
    try:
        entries = list(os.scandir(Path(directory)))
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError("OmniVoice-Verzeichnis nicht lesbar") from exc
    for entry in entries:
        name = entry.name.lower()
        if not (name.startswith("ggml") and name.endswith(".dll")):
            continue
        try:
            is_link = entry.is_symlink()
            is_file = entry.is_file()
        except OSError as exc:
            raise ValueError(f"GGML-Plugin nicht prüfbar: {entry.name}") from exc
        if is_link:
            raise ValueError(f"GGML-Plugin ist ein Link: {entry.name}")
        if not is_file:
            continue
        if name not in _OMNIVOICE_SHIPPED_GGML_PLUGINS:
            raise ValueError(f"Fremdes GGML-Plugin im OmniVoice-Ordner: {entry.name}")


def _verify_exact_entries(directory: Path, allowed_names: frozenset[str], label: str) -> list[str]:
    """Reject links, subdirectories and every entry outside the allowed file names."""
    if _is_link_path(directory) or not directory.is_dir():
        return [f"{label}: Ordner fehlt oder ist ein Link"]
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return [f"{label}: Ordner nicht lesbar"]
    errors: list[str] = []
    allowed_lower = {name.lower() for name in allowed_names}
    for entry in entries:
        name = entry.name
        path = Path(entry.path)
        if _is_link_path(path):
            errors.append(f"{label}: Link nicht erlaubt: {name}")
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
        except OSError:
            errors.append(f"{label}: Eintrag nicht prüfbar: {name}")
            continue
        if is_dir:
            errors.append(f"{label}: Unterordner nicht erlaubt: {name}")
        elif not is_file:
            errors.append(f"{label}: kein regulärer Eintrag: {name}")
        elif name.lower() not in allowed_lower:
            errors.append(f"{label}: unerwartete Datei: {name}")
    return errors


def _verify_pinned_manifest_tree(
    directory: Path,
    *,
    pinned_names: tuple[str, ...],
    exe_hashes: Mapping[str, str],
    manifest_sha: str,
    label: str,
    hash_file,
    allow_extra_files: bool,
) -> tuple[list[str], dict[str, str]]:
    """Verify pinned files, pinned manifest, every manifest entry and the exact directory contents."""
    errors: list[str] = []
    verified: dict[str, str] = {}
    if _is_link_path(directory) or not directory.is_dir():
        return [f"{label}: Ordner fehlt oder ist ein Link"], verified
    normalized_pins = {
        str(name).strip().lower(): str(value).strip().lower()
        for name, value in (exe_hashes or {}).items()
        if isinstance(value, str)
    }
    expected_pinned_lower = {name.lower(): name for name in pinned_names}
    for name in pinned_names:
        path = directory / name
        if _is_link_path(path) or not path.is_file():
            errors.append(f"{label}: {name}: Datei fehlt oder ist ein Link")
            continue
        expected = normalized_pins.get(name.lower(), "")
        if not _is_sha256(expected):
            errors.append(f"{label}: {name}: kein gültiger SHA-256-Pin")
            continue
        try:
            digest = hash_file(path).lower()
        except (OSError, ValueError):
            errors.append(f"{label}: {name}: Datei nicht lesbar")
            continue
        if digest != expected:
            errors.append(f"{label}: {name}: Build-Hash weicht ab")
        else:
            verified[name] = digest

    manifest = directory / "checksums.sha256"
    entries: dict[str, str] = {}
    seen: set[str] = set()
    if _is_link_path(manifest) or not manifest.is_file():
        errors.append(f"{label}: checksums.sha256: Datei fehlt oder ist ein Link")
        lines: list[str] = []
    else:
        try:
            manifest_digest = hash_file(manifest).lower()
        except (OSError, ValueError):
            manifest_digest = ""
            errors.append(f"{label}: checksums.sha256: Datei nicht lesbar")
        if manifest_digest and manifest_digest != str(manifest_sha or "").strip().lower():
            errors.append(f"{label}: checksums.sha256: Manifest-Hash weicht ab")
        try:
            lines = manifest.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            errors.append(f"{label}: checksums.sha256: nicht lesbar")
            lines = []
    try:
        resolved_dir = directory.resolve()
    except (OSError, ValueError):
        resolved_dir = directory
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"{label}: checksums.sha256: ungültige Zeile")
            break
        expected_hash, name = parts[0].strip().lower(), parts[1].strip()
        key = name.lower()
        if key in seen:
            errors.append(f"{label}: checksums.sha256: doppelter Eintrag {name!r}")
            continue
        seen.add(key)
        canonical = expected_pinned_lower.get(key)
        if canonical is not None:
            target_name = canonical
            allowed_key = canonical
        elif (allow_extra_files and name and ":" not in name
              and not any(sep in name for sep in ("/", "\\"))):
            target_name = name
            allowed_key = name
        else:
            errors.append(f"{label}: checksums.sha256: unerwarteter Eintrag {name!r}")
            continue
        target = directory / target_name
        try:
            resolved_target = target.resolve()
        except (OSError, ValueError):
            resolved_target = target
        if (os.path.normcase(str(resolved_target.parent)) != os.path.normcase(str(resolved_dir))
                or _is_link_path(target)):
            errors.append(f"{label}: checksums.sha256: ungültiger Pfad {name!r}")
            continue
        if not resolved_target.is_file():
            errors.append(f"{label}: {name}: Datei fehlt")
            continue
        try:
            actual = hash_file(resolved_target).lower()
        except (OSError, ValueError):
            errors.append(f"{label}: {name}: Datei nicht lesbar")
            continue
        if actual != expected_hash:
            errors.append(f"{label}: {name}: Hash weicht ab")
        else:
            entries[allowed_key] = expected_hash
    seen_lower = {name.lower() for name in seen}
    for name in pinned_names:
        if name.lower() not in seen_lower:
            errors.append(f"{label}: checksums.sha256: Eintrag fehlt für {name}")
    allowed = set(pinned_names) | set(entries) | {"checksums.sha256"}
    errors.extend(_verify_exact_entries(directory, frozenset(allowed), label))
    return errors, verified


def _omnivoice_fast_layout(original_binary: Path, original_server: Path) -> dict:
    original_dir = original_binary.parent
    if (original_binary.name.lower() != OMNIVOICE_FAST_EXE_NAMES[0].lower()
            or original_server.name.lower() != OMNIVOICE_FAST_EXE_NAMES[1].lower()):
        raise ValueError("OmniVoice-Fast: Modellpfade müssen auf die beiden Standard-EXE-Dateien zeigen")
    if (original_dir.name.lower() != OMNIVOICE_ORIGINAL_DIR_NAME
            or original_dir.parent.name.lower() != "bin"
            or os.path.normcase(str(original_server.parent)) != os.path.normcase(str(original_dir))):
        raise ValueError("OmniVoice-Fast: Pfadpaar muss gemeinsam unter bin/omnivoice liegen")
    fast_dir = original_dir.with_name(OMNIVOICE_FAST_DIR_NAME)
    return {
        "fast": True,
        "binary": fast_dir / original_binary.name,
        "server_binary": fast_dir / original_server.name,
        "runtime_dir": fast_dir,
        "original_dir": original_dir,
        "original_binary": original_binary,
        "original_server": original_server,
        "cwd": original_dir,
    }


def omnivoice_runtime_layout(model: dict, *, root: Path | None = None) -> dict:
    """Return the active executable pair and directories (original by default, opt-in fast otherwise)."""
    omni = (model or {}).get("omnivoice") or {}
    binary_value = omni.get("binary") or "bin/omnivoice/omnivoice-tts-windows-x86_64.exe"
    server_value = omni.get("server_binary") or "bin/omnivoice/tts-server-windows-x86_64.exe"
    original_binary = _resolve_path(binary_value, root=root)
    original_server = _resolve_path(server_value, root=root)
    if not _omnivoice_fast_enabled():
        return {
            "fast": False,
            "binary": original_binary,
            "server_binary": original_server,
            "runtime_dir": original_binary.parent,
            "original_dir": original_binary.parent,
            "original_binary": original_binary,
            "original_server": original_server,
            "cwd": original_binary.parent,
            "manifest": original_binary.parent / "checksums.sha256",
        }
    layout = _omnivoice_fast_layout(original_binary, original_server)
    layout["manifest"] = layout["runtime_dir"] / "checksums.sha256"
    return layout


def _omnivoice_fast_identity(model: dict, *, fresh: bool = False) -> dict:
    build = str(OMNIVOICE_FAST_BUILD or "").strip()
    build_label = build or "omnivoice.cpp 040c8b3 + fast (Build-Kennung ausstehend)"
    omni = (model or {}).get("omnivoice") or {}
    binary_value = omni.get("binary") or "bin/omnivoice/omnivoice-tts-windows-x86_64.exe"
    server_value = omni.get("server_binary") or "bin/omnivoice/tts-server-windows-x86_64.exe"
    try:
        original_binary = _resolve_path(binary_value)
        original_server = _resolve_path(server_value)
    except (OSError, ValueError) as exc:
        return _failed("omnivoice", build_label, [str(exc)])
    try:
        layout = _omnivoice_fast_layout(original_binary, original_server)
    except ValueError as exc:
        return _failed("omnivoice", build_label, [str(exc)])
    binary, server = layout["binary"], layout["server_binary"]
    original_dir = original_binary.parent
    errors: list[str] = []
    raw_pins = OMNIVOICE_FAST_BINARY_SHA256
    pins: dict[str, str] = {}
    if not isinstance(raw_pins, Mapping):
        errors.append("OmniVoice-Fast: OMNIVOICE_FAST_BINARY_SHA256 ist kein Objekt")
    else:
        for key, value in raw_pins.items():
            if isinstance(value, str):
                pins[str(key).strip().lower()] = value.strip().lower()
        expected_keys = {name.lower() for name in OMNIVOICE_FAST_RUNTIME_FILES}
        if set(pins) != expected_keys:
            errors.append(
                "OmniVoice-Fast: OMNIVOICE_FAST_BINARY_SHA256 muss genau die sechs "
                "Fast-Dateien (zwei EXEs und vier VC-Runtime-DLLs) abbilden"
            )
        for name in OMNIVOICE_FAST_RUNTIME_FILES:
            if not _is_sha256(pins.get(name.lower(), "")):
                errors.append(f"OmniVoice-Fast: kein geprüfter SHA-256-Pin für {name}")
    manifest_pin = str(OMNIVOICE_FAST_MANIFEST_SHA256 or "").strip().lower()
    if not _is_sha256(manifest_pin):
        errors.append("OmniVoice-Fast: kein geprüfter SHA-256-Pin für checksums.sha256")
    if not build:
        errors.append("OmniVoice-Fast: Build-Kennung fehlt (Build-Drone)")
    if errors:
        return _failed("omnivoice", build_label, errors)

    manifest = binary.parent / "checksums.sha256"
    original_manifest = original_dir / "checksums.sha256"
    plugin_root = _omnivoice_plugin_root(binary)
    plugin_dir = plugin_root / "bin" / "omnivoice-cuda" if plugin_root is not None else None
    plugin_path = plugin_dir / "ggml-cuda.dll" if plugin_dir is not None else None
    cache_key = (
        "fast",
        str(original_binary), _stat_key(original_binary),
        str(original_server), _stat_key(original_server),
        str(original_dir), _dir_stat_key(original_dir),
        str(original_manifest), _stat_key(original_manifest),
        str(binary), _stat_key(binary),
        str(server), _stat_key(server),
        str(binary.parent), _dir_stat_key(binary.parent),
        str(manifest), _stat_key(manifest),
        str(plugin_root) if plugin_root is not None else "",
        _stat_key(plugin_path) if plugin_path is not None else None,
        _dir_stat_key(plugin_dir) if plugin_dir is not None else (),
        str(OMNIVOICE_CUDA_PLUGIN_SHA256 or "").strip().lower(),
        build_label, manifest_pin,
        tuple(sorted(pins.items())),
        str(OMNIVOICE_MANIFEST_SHA256 or "").strip().lower(),
        tuple(sorted(
            (str(key).strip().lower(), str(value).strip().lower())
            for key, value in (OMNIVOICE_BINARY_SHA256 or {}).items()
        )),
    )
    if not fresh:
        with _hash_lock:
            cached = _omnivoice_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
    memo: dict[Path, str] = {}

    def hash_file(path: Path) -> str:
        try:
            key = path.resolve()
        except (OSError, ValueError):
            key = path
        if key not in memo:
            memo[key] = _sha256_file(path, fresh=True) if fresh else _sha256_file(path)
        return memo[key]

    original_errors, original_hashes = _verify_pinned_manifest_tree(
        original_dir,
        pinned_names=OMNIVOICE_FAST_EXE_NAMES,
        exe_hashes=OMNIVOICE_BINARY_SHA256,
        manifest_sha=OMNIVOICE_MANIFEST_SHA256,
        label="OmniVoice-Original",
        hash_file=hash_file,
        allow_extra_files=True,
    )
    fast_errors, fast_hashes = _verify_pinned_manifest_tree(
        binary.parent,
        pinned_names=OMNIVOICE_FAST_RUNTIME_FILES,
        exe_hashes=pins,
        manifest_sha=manifest_pin,
        label="OmniVoice-Fast",
        hash_file=hash_file,
        allow_extra_files=False,
    )
    errors.extend(original_errors)
    errors.extend(fast_errors)
    if errors:
        return _failed("omnivoice", build_label, errors)
    cuda_plugin = None
    if plugin_root is not None:
        verified_plugin = _verify_omnivoice_cuda_plugin(plugin_root)
        if verified_plugin is not None:
            cuda_plugin = {"verified": True, "sha256": verified_plugin[1]}
    identity = {
        "engine": "omnivoice",
        "verified": True,
        "fast": True,
        "build": build_label,
        "binary": str(binary),
        "server_binary": str(server),
        "binary_sha256": fast_hashes.get(OMNIVOICE_FAST_EXE_NAMES[0], ""),
        "server_sha256": fast_hashes.get(OMNIVOICE_FAST_EXE_NAMES[1], ""),
        "runtime_sha256": dict(sorted(fast_hashes.items())),
        "manifest_sha256": manifest_pin,
        "original_binary": str(original_binary),
        "original_server_binary": str(original_server),
        "original_binary_sha256": original_hashes.get(OMNIVOICE_FAST_EXE_NAMES[0], ""),
        "original_server_sha256": original_hashes.get(OMNIVOICE_FAST_EXE_NAMES[1], ""),
        "cuda_plugin": cuda_plugin,
        "errors": [],
    }
    if not fresh:
        with _hash_lock:
            _omnivoice_cache[cache_key] = identity
    return dict(identity)


def verify_omnivoice_runtime(model: dict, *, root: Path | None = None, fresh: bool = False) -> dict:
    """Verify the active runtime pair; with opt-in fast, model paths resolve under root."""
    if not _omnivoice_fast_enabled():
        return _omnivoice_identity(model, fresh=fresh)
    layout = omnivoice_runtime_layout(model, root=root)
    identity_model = dict(model or {})
    omni = dict((model or {}).get("omnivoice") or {})
    omni["binary"] = str(layout["original_binary"])
    omni["server_binary"] = str(layout["original_server"])
    identity_model["omnivoice"] = omni
    return _omnivoice_fast_identity(identity_model, fresh=fresh)


def _omnivoice_identity(model: dict, *, fresh: bool = False) -> dict:
    if _omnivoice_fast_enabled():
        return _omnivoice_fast_identity(model, fresh=fresh)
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
    plugin_root = _omnivoice_plugin_root(binary)
    plugin_dir = plugin_root / "bin" / "omnivoice-cuda" if plugin_root is not None else None
    plugin_path = plugin_dir / "ggml-cuda.dll" if plugin_dir is not None else None
    cache_key = (
        str(binary), _stat_key(binary),
        str(server), _stat_key(server),
        str(manifest), _stat_key(manifest),
        _dir_stat_key(binary.parent),
        str(plugin_root) if plugin_root is not None else "",
        _stat_key(plugin_path) if plugin_path is not None else None,
        _dir_stat_key(plugin_dir) if plugin_dir is not None else (),
        str(OMNIVOICE_CUDA_PLUGIN_SHA256 or "").strip().lower(),
    )
    if not fresh:
        with _hash_lock:
            cached = _omnivoice_cache.get(cache_key)
        if cached is not None:
            return dict(cached)
    memo: dict[Path, str] = {}

    def hash_once(path: Path) -> str:
        key = path
        try:
            key = path.resolve()
        except (OSError, ValueError):
            pass
        if key not in memo:
            memo[key] = _sha256_file(path, fresh=True) if fresh else _sha256_file(path)
        return memo[key]

    try:
        for name, path in (
            ("omnivoice-tts-windows-x86_64.exe", binary),
            ("tts-server-windows-x86_64.exe", server),
        ):
            expected = OMNIVOICE_BINARY_SHA256[name]
            try:
                is_file = path.is_file()
            except OSError as exc:
                errors.append(f"{name}: {exc}")
                continue
            if not is_file:
                errors.append(f"{name}: Datei fehlt")
                continue
            try:
                if hash_once(path) != expected:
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
                if hash_once(manifest) != OMNIVOICE_MANIFEST_SHA256:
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
                        try:
                            target_is_file = target.is_file()
                        except OSError as exc:
                            errors.append(f"{name}: {exc}")
                            continue
                        if not target_is_file:
                            errors.append(f"{name}: Datei fehlt")
                            continue
                        if hash_once(target) != expected:
                            errors.append(f"{name}: Hash weicht ab")
            except (OSError, ValueError) as exc:
                errors.append(f"checksums.sha256: {exc}")
    except OSError as exc:
        errors.append(f"Build-Prüfung nicht lesbar: {exc}")

    if errors:
        return _failed("omnivoice", OMNIVOICE_BUILD, errors)
    cuda_plugin = None
    if plugin_root is not None:
        verified_plugin = _verify_omnivoice_cuda_plugin(plugin_root)
        if verified_plugin is not None:
            cuda_plugin = {"verified": True, "sha256": verified_plugin[1]}
    identity = {
        "engine": "omnivoice",
        "verified": True,
        "build": OMNIVOICE_BUILD,
        "binary_sha256": OMNIVOICE_BINARY_SHA256["omnivoice-tts-windows-x86_64.exe"],
        "server_sha256": OMNIVOICE_BINARY_SHA256["tts-server-windows-x86_64.exe"],
        "cuda_plugin": cuda_plugin,
        "errors": [],
    }
    if not fresh:
        with _hash_lock:
            _omnivoice_cache[cache_key] = identity
    return dict(identity)


def _qwen_candidate_enabled() -> bool:
    return os.environ.get(QWEN_CANDIDATE_ENV, "").strip() == "1"


_QWEN_CUDA_OVERRIDE_ENV = "QWENTTS_CPP_CUDA_LIBRARY_PATH"
_QWEN_LIBRARY_OVERRIDE_ENVS = ("QWENTTS_CPP_LIBRARY", "QWEN_LIBRARY_PATH")
_QWEN_OVERRIDE_MESSAGE = "Qwen: Umgebungsüberschreibung für die native Bibliothek ist gesetzt."


def _qwen_env_override_error(candidate_mode: bool) -> str | None:
    """Detect binding environment overrides; the explicit candidate ignores library overrides."""
    if os.environ.get(_QWEN_CUDA_OVERRIDE_ENV):
        return _QWEN_OVERRIDE_MESSAGE
    if not candidate_mode and any(os.environ.get(name) for name in _QWEN_LIBRARY_OVERRIDE_ENVS):
        return _QWEN_OVERRIDE_MESSAGE
    return None


def _qwen_candidate_directory() -> Path:
    try:
        root = Path(ROOT).resolve()
        expected = root / "bin" / "qwen-cuda"
        resolved = expected.resolve()
        is_dir = resolved.is_dir()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("Qwen-Kandidat: Pfad nicht lesbar") from exc
    if resolved != expected or not is_dir:
        raise ValueError("Qwen-Kandidat fehlt oder ist kein lokaler Ordner")
    return resolved


def _qwen_candidate_dll_names() -> frozenset[str]:
    return frozenset(name.lower() for name in QWEN_CANDIDATE_DLLS)


def _verify_qwen_candidate() -> tuple[Path, dict[str, str]]:
    """Freshly verify all candidate DLLs against the separately pinned hash list."""
    directory = _qwen_candidate_directory()
    status_error = _isolated_dll_directory_error(directory, _qwen_candidate_dll_names())
    if status_error is not None:
        raise ValueError(f"Qwen-Kandidat: {status_error}")
    hashes: dict[str, str] = {}
    for name in QWEN_CANDIDATE_DLLS:
        expected_hash = QWEN_CANDIDATE_SHA256.get(name)
        if not isinstance(expected_hash, str) or len(expected_hash.strip()) != 64:
            raise ValueError(f"Qwen-Kandidat: Hashliste unvollständig ({name})")
        expected_hash = expected_hash.strip().lower()
        path = directory / name
        try:
            if path.is_symlink():
                raise ValueError(f"Qwen-Kandidat: Link nicht erlaubt ({name})")
            resolved = path.resolve()
            is_file = resolved.is_file()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Qwen-Kandidat: Datei nicht lesbar ({name})") from exc
        if resolved.parent != directory or not is_file:
            raise ValueError(f"Qwen-Kandidat: Datei fehlt oder liegt außerhalb ({name})")
        try:
            digest = _sha256_file(resolved, fresh=True)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Qwen-Kandidat: Datei nicht lesbar ({name})") from exc
        if digest != expected_hash:
            raise ValueError(f"Qwen-Kandidat: Hash weicht ab ({name})")
        hashes[name] = digest
    return directory / QWEN_CANDIDATE_LIBRARY_NAME, hashes


def qwen_candidate_library() -> Path | None:
    """Return the verified bin/qwen-cuda/qwen.dll for isolated A/B tests, else None."""
    candidate_mode = _qwen_candidate_enabled()
    override_error = _qwen_env_override_error(candidate_mode)
    if override_error is not None:
        raise ValueError(override_error)
    if not candidate_mode:
        return None
    library, _hashes = _verify_qwen_candidate()
    return library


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
    candidate_mode = _qwen_candidate_enabled()
    candidate_hashes: dict[str, str] = {}
    build = QWEN_CANDIDATE_BUILD if candidate_mode else QWEN_BUILD
    override_error = _qwen_env_override_error(candidate_mode)
    if override_error is not None:
        return _failed("qwen", build, [override_error])
    if candidate_mode:
        try:
            lib_dir = _qwen_candidate_directory()
        except ValueError as exc:
            return _failed("qwen", build, [str(exc)])
        status_error = _isolated_dll_directory_error(lib_dir, _qwen_candidate_dll_names())
        if status_error is not None:
            return _failed("qwen", build, [f"Qwen-Kandidat: {status_error}"])
    try:
        import qwentts_cpp
    except Exception as exc:  # noqa: BLE001 - missing/broken native binding means unverified
        qwentts_cpp = None
        import_error = exc
    cache_key: tuple | None = None
    if qwentts_cpp is not None:
        try:
            if not candidate_mode:
                lib_dir = Path(qwentts_cpp.__file__).resolve().parent / "lib"
            if lib_dir is not None:
                if candidate_mode:
                    stats = tuple((name, _stat_key(lib_dir / name)) for name in QWEN_CANDIDATE_DLLS)
                    if all(stat is not None for _name, stat in stats):
                        trusted = tuple(sorted(
                            (str(key), str(value)) for key, value in QWEN_CANDIDATE_SHA256.items()
                        ))
                        cache_key = (
                            True,
                            str(lib_dir),
                            trusted,
                            stats,
                            _dir_stat_key(lib_dir),
                        )
                else:
                    lib_key = (
                        _stat_key(lib_dir / "qwen.dll"),
                        _stat_key(lib_dir / "ggml-cuda.dll"),
                    )
                    if None not in lib_key:
                        cache_key = (False, str(lib_dir), lib_key)
        except Exception:  # noqa: BLE001 - broken module metadata means unverified
            lib_dir = None
    if cache_key is not None:
        with _hash_lock:
            cached = _qwen_verified
        if cached is not None and cached[0] == cache_key:
            return dict(cached[1])
    if candidate_mode:
        try:
            candidate_library, candidate_hashes = _verify_qwen_candidate()
        except ValueError as exc:
            return _failed("qwen", build, [str(exc)])
        lib_dir = candidate_library.parent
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
            if candidate_mode:
                dll_hash = candidate_hashes.get("qwen.dll", "")
                cuda_hash = candidate_hashes.get("ggml-cuda.dll", "")
            else:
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
    if not candidate_mode:
        if dll_hash and dll_hash != QWEN_DLL_SHA256:
            errors.append("qwen.dll: Build-Hash weicht ab")
        if cuda_hash and cuda_hash != QWEN_GGML_CUDA_SHA256:
            errors.append("ggml-cuda.dll: Build-Hash weicht ab")
    if not errors and (not realtime_version or not native_version or not module_version or not abi or not dll_hash or not cuda_hash):
        errors.append("Qwen-Laufzeit unvollständig")

    if errors:
        return _failed("qwen", build, errors)
    identity = {
        "engine": "qwen",
        "verified": True,
        "build": build,
        "realtimetts": realtime_version,
        "qwentts_cpp": module_version,
        "abi": abi,
        "qwen_dll_sha256": dll_hash,
        "ggml_cuda_sha256": cuda_hash,
        "errors": [],
    }
    if candidate_mode:
        identity["candidate"] = True
        identity["library_path"] = "bin/qwen-cuda/qwen.dll"
        identity["candidate_dll_sha256"] = dict(candidate_hashes)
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


def runtime_identity(model: dict, *, fresh: bool = False) -> dict:
    """Return the concrete installed runtime build and whether it is verified."""
    engine = str((model or {}).get("engine", ""))
    if engine == "omnivoice":
        return _omnivoice_identity(model, fresh=fresh)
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
