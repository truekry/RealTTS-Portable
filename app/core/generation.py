"""Per-model generation override capabilities and validation.

Only controls verified against a concrete installed runtime build are exposed.
OmniVoice seed is pinned to the shipped OmniVoice Fast build (Fast EXE pair and
runtime DLLs under ``bin/omnivoice/runtime`` with the shared support DLLs under
``bin/omnivoice/shared`` and the optional CUDA plugin under ``bin/omnivoice/cuda``);
Qwen seed is pinned to the installed RealtimeTTS / qwentts_cpp binding plus the
verified ``bin/qwen/runtime`` runtime DLLs.  Piper exposes none.

The optional OmniVoice CUDA plugin is verified against a separately pinned
hash; OmniVoice Fast and the Qwen runtime are the fixed defaults.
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
from .util import is_link_path as _is_link_path

SEED_MIN = 0
SEED_MAX = 0x7FFFFFFF

_SEED_ENGINES = frozenset({"omnivoice", "qwen"})

# Statisch geprüft: OmniVoice-CUDA-Plugin, GGML d5152bf4, sm_75, ABI 2, Hash freigegeben.
OMNIVOICE_CUDA_PLUGIN_SHA256 = "c6f9e1febaf570c3e7d73da59e294ba639a8a2432566000ee32efd9a955e14b3"

# Standard-Laufzeit: getrennte Fast-EXEs unter bin/omnivoice/runtime, gemeinsame
# GGML-/VC-Laufzeitbasis unter bin/omnivoice/shared und das optionale CUDA-Plugin
# unter bin/omnivoice/cuda. Der Runtime-Ordner enthält genau diese sechs Dateien
# plus checksums.sha256.
OMNIVOICE_DIR_NAME = "omnivoice"
OMNIVOICE_RUNTIME_DIR_NAME = "runtime"
OMNIVOICE_SUPPORT_DIR_NAME = "shared"
OMNIVOICE_CUDA_DIR_NAME = "cuda"
QWEN_DIR_NAME = "qwen"
QWEN_RUNTIME_DIR_NAME = "runtime"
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
OMNIVOICE_FAST_BUILD = "omnivoice.cpp df5059a (2026-12-22)"
OMNIVOICE_FAST_BINARY_SHA256: dict[str, str] = {
    "msvcp140.dll": "59d325227321d52b9a523ea401ce6787a5d59f78229a0ff3a6f124e5d3445685",
    "omnivoice-tts-windows-x86_64.exe": "b4698f98dc85cbec66c5d205205ce187f868829647bf43c2855083a2b37029e9",
    "tts-server-windows-x86_64.exe": "554ba1014ece1bbb4882884974546493d73ae6c12c01a7dc9ea8e0eb9636b359",
    "vcomp140.dll": "294397f642d824a97de354aa625f993a97f34d729eca1bde56d5a897ae574888",
    "vcruntime140.dll": "eb1ee979bf02324712346e5bdbfc59c785388bc50d18cc2688aae4b0734915a0",
    "vcruntime140_1.dll": "a14b4a42a2c6df04d6d53a8340816023d953406f7f3d94996c7cab30c414ff63",
}
OMNIVOICE_FAST_MANIFEST_SHA256 = "05e53f9d82c9e6bc1690d53f1f634dbc910fcc0f40a9d4e1744dec3fbeee4a4f"
# Geprüfte Shared-Laufzeit unter bin/omnivoice/shared (22.12.2026): exakt 18
# Dateien, gegen die echten Dateien gepinnt. Jede Abweichung, fehlende oder
# zusätzliche Datei blockiert den Fast-Start.
OMNIVOICE_FAST_SHARED_FILES = (
    "ggml-base.dll",
    "ggml-cpu-alderlake.dll",
    "ggml-cpu-cannonlake.dll",
    "ggml-cpu-cascadelake.dll",
    "ggml-cpu-haswell.dll",
    "ggml-cpu-icelake.dll",
    "ggml-cpu-sandybridge.dll",
    "ggml-cpu-skylakex.dll",
    "ggml-cpu-sse42.dll",
    "ggml-cpu-x64.dll",
    "ggml-vulkan.dll",
    "ggml.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcomp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
)
OMNIVOICE_FAST_SHARED_SHA256: dict[str, str] = {
    "ggml-base.dll": "7c7035089bfb01dc7b5482d331990d721f752fe683dfb428b0e14f7a18f1ae91",
    "ggml-cpu-alderlake.dll": "2166a5ccbec66b6b4bab52edb363f050120caaad8972463703cd8a88be58f2b3",
    "ggml-cpu-cannonlake.dll": "cbf58c86170c34690e44b7681a5ebb5590172b621580823683903ef7c51dc3ce",
    "ggml-cpu-cascadelake.dll": "4bad28866afec7d6eba6a6d844bfe44b60578ebb55218ae5fa94e53a30477676",
    "ggml-cpu-haswell.dll": "8d2cc6ada2711529d99c409aae9aa2604408c95c868ad144fbadc3e4b42d5bef",
    "ggml-cpu-icelake.dll": "0fab1991d55e31e35dc8a20c015ae17d5b58ddf8094db97717b0e1c331a3b4dc",
    "ggml-cpu-sandybridge.dll": "8a2a9ce783d9cfbd3e7f0125c736903f3936906e1ee139e814723f08fb2cd481",
    "ggml-cpu-skylakex.dll": "ab8ede6756a3ef707278d3d5c38b0a8cf26e0a5ad6775b2e71f3add7dbdfa150",
    "ggml-cpu-sse42.dll": "2442c79977c2e3a7e260dead3fa7d323212ed0012adfd9cb92897e6a2a2e5165",
    "ggml-cpu-x64.dll": "f91838bb809e6c7ecc3a739b17ff0f8c5ea98e30a6a3ba73674a888c8b0e8d42",
    "ggml-vulkan.dll": "9e7f0431d38cb7093458dd61b17e69044d1e88d76ef4e5d5f4ad26dc787b6075",
    "ggml.dll": "a0baa94ce4e15b5d8f002b3ba71f99514af433ac48f479fe9103cc6ea799f902",
    "msvcp140.dll": "59d325227321d52b9a523ea401ce6787a5d59f78229a0ff3a6f124e5d3445685",
    "msvcp140_1.dll": "1c6522f4d005539109aa040f063659704bfda94a224142f50942573cfbcf7ec9",
    "msvcp140_2.dll": "56318c983acc3914f8523be61f6b1f1c91e6c1ae4b6c531169882aa59baaec6b",
    "vcomp140.dll": "294397f642d824a97de354aa625f993a97f34d729eca1bde56d5a897ae574888",
    "vcruntime140.dll": "eb1ee979bf02324712346e5bdbfc59c785388bc50d18cc2688aae4b0734915a0",
    "vcruntime140_1.dll": "a14b4a42a2c6df04d6d53a8340816023d953406f7f3d94996c7cab30c414ff63",
}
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

# Standard-Qwen-Laufzeit: verifizierte DLLs unter ROOT/bin/qwen/runtime; Hashes
# gegen native/qwen/MANIFEST.md bestätigt (GGML c044c6f + Patch 353a246e, sm_75, ABI 5).
QWEN_REALTIMETTS_VERSION = "0.8.10"
QWEN_NATIVE_VERSION = "0.2.0"
QWEN_ABI = 5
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
    "ggml.dll": "a8480217f21c28a895a3baf2b42b5ccd8c829cff3347ef5db65e8defd2c70782",
    "ggml-base.dll": "cfad59a48379df6d57bb02c9ef2d33e732d30a852a391d3aa78cf3010bc85fa8",
    "ggml-cpu.dll": "1229059dca01df7e6c4bba05e7ee5d71216816413daf7fc751d78d22de083bb0",
    "ggml-cuda.dll": "bf841b26805c1120fb8964d093df4aaff25677c8b0653f83c454842443393cc3",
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
                    else:
                        items.append((entry.name, None, None))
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


def _failed(engine: str, build: str, errors: list[str]) -> dict:
    return {"engine": engine, "verified": False, "build": build, "errors": errors}


def _omnivoice_plugin_root(binary: Path) -> Path | None:
    try:
        if (binary.parent.name.lower() != OMNIVOICE_RUNTIME_DIR_NAME
                or binary.parent.parent.name.lower() != OMNIVOICE_DIR_NAME
                or binary.parent.parent.parent.name.lower() != "bin"):
            return None
        return binary.parents[3]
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
        expected = (root_path / "bin" / OMNIVOICE_DIR_NAME / OMNIVOICE_CUDA_DIR_NAME
                    / "ggml-cuda.dll")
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
    """Return the verified bin/omnivoice/cuda/ggml-cuda.dll path or None.

    Requires a verified OmniVoice Fast build under ``root`` and a fresh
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
            "binary": str(root_path / "bin" / OMNIVOICE_DIR_NAME / OMNIVOICE_RUNTIME_DIR_NAME
                          / OMNIVOICE_FAST_EXE_NAMES[0]),
            "server_binary": str(root_path / "bin" / OMNIVOICE_DIR_NAME / OMNIVOICE_RUNTIME_DIR_NAME
                                 / OMNIVOICE_FAST_EXE_NAMES[1]),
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
    """Reject foreign GGML plugins next to the shared OmniVoice runtime files.

    The Vulkan/CPU path stays usable when checksums.sha256 is absent;
    only GGML plugin files present in the support folder are inspected.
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


def _verify_omnivoice_shared_tree(
    directory: Path,
    *,
    shared_pins: Mapping[str, str],
    hash_file,
    label: str = "OmniVoice-Fast shared",
) -> tuple[list[str], dict[str, str]]:
    """Verify the exact pinned shared DLL set and every SHA-256 pin."""
    errors = _verify_exact_entries(
        directory, frozenset(OMNIVOICE_FAST_SHARED_FILES), label,
    )
    verified: dict[str, str] = {}
    if _is_link_path(directory) or not directory.is_dir():
        return errors, verified
    try:
        resolved_dir = directory.resolve()
    except (OSError, ValueError):
        resolved_dir = directory
    for name in OMNIVOICE_FAST_SHARED_FILES:
        expected = shared_pins.get(name.lower(), "")
        if not _is_sha256(expected):
            errors.append(f"{label}: {name}: kein gültiger SHA-256-Pin")
            continue
        path = directory / name
        if _is_link_path(path) or not path.is_file():
            errors.append(f"{label}: {name}: Datei fehlt oder ist ein Link")
            continue
        try:
            resolved = path.resolve()
            same_parent = (
                os.path.normcase(str(resolved.parent))
                == os.path.normcase(str(resolved_dir))
            )
        except (OSError, ValueError):
            same_parent = False
        if not same_parent:
            errors.append(f"{label}: {name}: Datei liegt außerhalb des Shared-Ordners")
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
    return errors, verified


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


def _omnivoice_fast_layout(configured_binary: Path, configured_server: Path) -> dict:
    runtime_dir = configured_binary.parent
    if (configured_binary.name.lower() != OMNIVOICE_FAST_EXE_NAMES[0].lower()
            or configured_server.name.lower() != OMNIVOICE_FAST_EXE_NAMES[1].lower()):
        raise ValueError("OmniVoice-Fast: Modellpfade müssen auf die beiden Standard-EXE-Dateien zeigen")
    if (runtime_dir.name.lower() != OMNIVOICE_RUNTIME_DIR_NAME
            or runtime_dir.parent.name.lower() != OMNIVOICE_DIR_NAME
            or runtime_dir.parent.parent.name.lower() != "bin"
            or os.path.normcase(str(configured_server.parent)) != os.path.normcase(str(runtime_dir))):
        raise ValueError("OmniVoice-Fast: Pfadpaar muss gemeinsam unter bin/omnivoice/runtime liegen")
    support_dir = runtime_dir.parent / OMNIVOICE_SUPPORT_DIR_NAME
    return {
        "fast": True,
        "binary": configured_binary,
        "server_binary": configured_server,
        "runtime_dir": runtime_dir,
        "support_dir": support_dir,
        "configured_binary": configured_binary,
        "configured_server": configured_server,
        "cwd": support_dir,
    }


def omnivoice_runtime_layout(model: dict, *, root: Path | None = None) -> dict:
    """Return the active Fast executable pair and shared support directories."""
    omni = (model or {}).get("omnivoice") or {}
    binary_value = omni.get("binary") or "bin/omnivoice/runtime/omnivoice-tts-windows-x86_64.exe"
    server_value = omni.get("server_binary") or "bin/omnivoice/runtime/tts-server-windows-x86_64.exe"
    configured_binary = _resolve_path(binary_value, root=root)
    configured_server = _resolve_path(server_value, root=root)
    layout = _omnivoice_fast_layout(configured_binary, configured_server)
    layout["manifest"] = layout["runtime_dir"] / "checksums.sha256"
    return layout


def _omnivoice_fast_identity(model: dict, *, fresh: bool = False) -> dict:
    build = str(OMNIVOICE_FAST_BUILD or "").strip()
    build_label = build or "omnivoice.cpp fast (Build-Kennung ausstehend)"
    omni = (model or {}).get("omnivoice") or {}
    binary_value = omni.get("binary") or "bin/omnivoice/runtime/omnivoice-tts-windows-x86_64.exe"
    server_value = omni.get("server_binary") or "bin/omnivoice/runtime/tts-server-windows-x86_64.exe"
    try:
        configured_binary = _resolve_path(binary_value)
        configured_server = _resolve_path(server_value)
    except (OSError, ValueError) as exc:
        return _failed("omnivoice", build_label, [str(exc)])
    try:
        layout = _omnivoice_fast_layout(configured_binary, configured_server)
    except ValueError as exc:
        return _failed("omnivoice", build_label, [str(exc)])
    binary, server = layout["binary"], layout["server_binary"]
    support_dir = layout["support_dir"]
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
    raw_shared_pins = OMNIVOICE_FAST_SHARED_SHA256
    shared_pins: dict[str, str] = {}
    if not isinstance(raw_shared_pins, Mapping):
        errors.append("OmniVoice-Fast: OMNIVOICE_FAST_SHARED_SHA256 ist kein Objekt")
    else:
        for key, value in raw_shared_pins.items():
            if isinstance(value, str):
                shared_pins[str(key).strip().lower()] = value.strip().lower()
        expected_shared = {name.lower() for name in OMNIVOICE_FAST_SHARED_FILES}
        if set(shared_pins) != expected_shared:
            errors.append(
                "OmniVoice-Fast: OMNIVOICE_FAST_SHARED_SHA256 muss genau die 18 "
                "Shared-DLLs unter bin/omnivoice/shared abbilden"
            )
        for name in OMNIVOICE_FAST_SHARED_FILES:
            if not _is_sha256(shared_pins.get(name.lower(), "")):
                errors.append(f"OmniVoice-Fast: kein geprüfter SHA-256-Pin für shared/{name}")
    manifest_pin = str(OMNIVOICE_FAST_MANIFEST_SHA256 or "").strip().lower()
    if not _is_sha256(manifest_pin):
        errors.append("OmniVoice-Fast: kein geprüfter SHA-256-Pin für checksums.sha256")
    if not build:
        errors.append("OmniVoice-Fast: Build-Kennung fehlt (Build-Drone)")
    if errors:
        return _failed("omnivoice", build_label, errors)

    manifest = binary.parent / "checksums.sha256"
    plugin_root = _omnivoice_plugin_root(binary)
    plugin_dir = (plugin_root / "bin" / OMNIVOICE_DIR_NAME / OMNIVOICE_CUDA_DIR_NAME
                  if plugin_root is not None else None)
    plugin_path = plugin_dir / "ggml-cuda.dll" if plugin_dir is not None else None
    cache_key = (
        "fast",
        str(binary), _stat_key(binary),
        str(server), _stat_key(server),
        str(binary.parent), _dir_stat_key(binary.parent),
        str(manifest), _stat_key(manifest),
        str(support_dir), _dir_stat_key(support_dir),
        str(plugin_root) if plugin_root is not None else "",
        _stat_key(plugin_path) if plugin_path is not None else None,
        _dir_stat_key(plugin_dir) if plugin_dir is not None else (),
        str(OMNIVOICE_CUDA_PLUGIN_SHA256 or "").strip().lower(),
        build_label, manifest_pin,
        tuple(sorted(pins.items())),
        tuple(sorted(shared_pins.items())),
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

    fast_errors, fast_hashes = _verify_pinned_manifest_tree(
        binary.parent,
        pinned_names=OMNIVOICE_FAST_RUNTIME_FILES,
        exe_hashes=pins,
        manifest_sha=manifest_pin,
        label="OmniVoice-Fast",
        hash_file=hash_file,
        allow_extra_files=False,
    )
    errors.extend(fast_errors)
    try:
        check_omnivoice_directory(support_dir)
    except (ValueError, OSError) as exc:
        errors.append(f"OmniVoice-Unterstützungsordner: {exc}")
    shared_errors, shared_hashes = _verify_omnivoice_shared_tree(
        support_dir, shared_pins=shared_pins, hash_file=hash_file,
    )
    errors.extend(shared_errors)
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
        "shared_sha256": dict(sorted(shared_hashes.items())),
        "manifest_sha256": manifest_pin,
        "support_dir": str(support_dir),
        "cuda_plugin": cuda_plugin,
        "errors": [],
    }
    if not fresh:
        with _hash_lock:
            _omnivoice_cache[cache_key] = identity
    return dict(identity)


def verify_omnivoice_runtime(model: dict, *, root: Path | None = None, fresh: bool = False) -> dict:
    """Verify the active Fast runtime pair; model paths resolve under root."""
    layout = omnivoice_runtime_layout(model, root=root)
    identity_model = dict(model or {})
    omni = dict((model or {}).get("omnivoice") or {})
    omni["binary"] = str(layout["configured_binary"])
    omni["server_binary"] = str(layout["configured_server"])
    identity_model["omnivoice"] = omni
    return _omnivoice_fast_identity(identity_model, fresh=fresh)


def _omnivoice_identity(model: dict, *, fresh: bool = False) -> dict:
    return _omnivoice_fast_identity(model, fresh=fresh)


_QWEN_CUDA_OVERRIDE_ENV = "QWENTTS_CPP_CUDA_LIBRARY_PATH"
_QWEN_OVERRIDE_MESSAGE = "Qwen: Umgebungsüberschreibung für die native Bibliothek ist gesetzt."


def _qwen_env_override_error() -> str | None:
    """Reject the CUDA runtime-directory override; the fixed bundle is trusted instead."""
    if os.environ.get(_QWEN_CUDA_OVERRIDE_ENV):
        return _QWEN_OVERRIDE_MESSAGE
    return None


def _qwen_candidate_directory() -> Path:
    try:
        root = Path(ROOT).resolve()
        expected = root / "bin" / QWEN_DIR_NAME / QWEN_RUNTIME_DIR_NAME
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
    """Freshly verify all standard Qwen DLLs against the separately pinned hash list."""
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


def qwen_candidate_library() -> Path:
    """Return the freshly verified bin/qwen/runtime/qwen.dll (standard Qwen runtime)."""
    override_error = _qwen_env_override_error()
    if override_error is not None:
        raise ValueError(override_error)
    library, _hashes = _verify_qwen_candidate()
    return library


def _qwen_identity(model: dict) -> dict:
    global _qwen_verified
    del model
    errors: list[str] = []
    build = QWEN_CANDIDATE_BUILD
    override_error = _qwen_env_override_error()
    if override_error is not None:
        return _failed("qwen", build, [override_error])
    try:
        lib_dir = _qwen_candidate_directory()
    except ValueError as exc:
        return _failed("qwen", build, [str(exc)])
    status_error = _isolated_dll_directory_error(lib_dir, _qwen_candidate_dll_names())
    if status_error is not None:
        return _failed("qwen", build, [f"Qwen-Kandidat: {status_error}"])
    module_version = ""
    abi = 0
    import_error: Exception | None = None
    candidate_hashes: dict[str, str] = {}
    try:
        import qwentts_cpp
    except Exception as exc:  # noqa: BLE001 - missing/broken native binding means unverified
        qwentts_cpp = None
        import_error = exc
    cache_key: tuple | None = None
    if qwentts_cpp is not None:
        try:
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
        except Exception:  # noqa: BLE001 - broken module metadata means unverified
            cache_key = None
    if cache_key is not None:
        with _hash_lock:
            cached = _qwen_verified
        if cached is not None and cached[0] == cache_key:
            return dict(cached[1])
    try:
        _candidate_library, candidate_hashes = _verify_qwen_candidate()
    except ValueError as exc:
        return _failed("qwen", build, [str(exc)])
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
    dll_hash = candidate_hashes.get("qwen.dll", "")
    cuda_hash = candidate_hashes.get("ggml-cuda.dll", "")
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
        "candidate": True,
        "library_path": "bin/qwen/runtime/qwen.dll",
        "candidate_dll_sha256": dict(candidate_hashes),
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
    if (model or {}).get("category") == "other":
        return {}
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
