"""Baut ein sauberes Release-Verzeichnis aus Git-Dateien plus python_embeded.

Aufruf (im Projektordner):
    python_embeded\\python.exe package_release.py --dest ..\\RealTTS-Portable-1.5.1 [--zip]

Kopiert nur von Git verfolgte Dateien (ohne Laufzeitdaten wie Zugriffstoken,
Einstellungen, Logs, Cache, Stimmen oder Modelle) sowie python_embeded (ohne
Cache-Verzeichnisse und temporäre .pyc/.pyo/.part-Dateien) in einen neuen,
leeren Zielordner und schreibt ``.realtts-commit`` aus dem aktuellen Git-HEAD
hinein. Der Quell-/Release-Ordner wird nie verändert oder gelöscht.

Optionale DLL-Bundles (bin/qwen/runtime, bin/omnivoice/cuda, bin/omnivoice/runtime,
bin/omnivoice/shared) werden automatisch geprüft, sobald dort Dateien vorhanden
sind, oder per --with-qwen-cuda, --with-omnivoice-cuda bzw. --with-omnivoice-fast
erzwungen. bin/qwen/runtime und bin/omnivoice/runtime sind die Standard-Laufzeiten,
bin/omnivoice/shared enthält die gemeinsamen OmniVoice-Fast-DLLs und
bin/omnivoice/cuda ist das optionale CUDA-Plugin.
Fehlende, unerwartete oder nicht gegen die festen SHA-256-Pins geprüfte Dateien
verhindern den Paketbau. Die Pins kommen ausschließlich aus den einfachen
Literal-Konstanten QWEN_CANDIDATE_SHA256, OMNIVOICE_CUDA_PLUGIN_SHA256,
OMNIVOICE_FAST_BINARY_SHA256, OMNIVOICE_FAST_MANIFEST_SHA256 und
OMNIVOICE_FAST_SHARED_SHA256 in app/core/generation.py.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MARKER_NAME = ".realtts-commit"
RUNTIME_DIRS = ("logs", "cache", "models", "voices")
SETTINGS_FILE = "config/settings.json"
SETTINGS_TEMP_FILE = SETTINGS_FILE + ".tmp"
SETTINGS_BACKUP_PREFIX = SETTINGS_FILE + ".corrupt-"
RUNTIME_FILES = frozenset({SETTINGS_FILE, "config/access_token.txt", MARKER_NAME})
CACHE_PARTS = frozenset({"__pycache__", ".pytest_cache"})
CACHE_SUFFIXES = (".pyc", ".pyo", ".part")
# Vom Updater benötigte Dateien sowie neue Module und statische Dateien müssen
# im Release enthalten sein (und damit im Git-Index stehen).
REQUIRED_FILES = (
    "app/update.py",
    "app/cacert.pem",
    "app/core/chapter_store.py",
    "app/core/audiobook_export.py",
    "app/core/audiobook_files.py",
    "app/core/audiobook_jobs.py",
    "app/core/audiobook_manifest.py",
    "app/core/thermal.py",
    "app/core/epub.py",
    "app/core/performance.py",
    "app/core/generation.py",
    "app/web/static/app.js",
    "app/web/static/helpers.js",
    "app/web/static/index.html",
    "app/web/static/styles.css",
    "app/web/static/favicon.svg",
)

# Optionale, getrennt geprüfte DLL-Bundles (erwartete Dateiliste). Die
# SHA-256-Pins werden nicht hier dupliziert, sondern bei Aktivierung als
# einfache Literale aus app/core/generation.py gelesen (QWEN_CANDIDATE_SHA256,
# OMNIVOICE_CUDA_PLUGIN_SHA256, OMNIVOICE_FAST_SHARED_SHA256); kein Import oder
# Ausführen des Quellcodes.
BUNDLE_SPECS = {
    "qwen_cuda": {
        "directory": "bin/qwen/runtime",
        "label": "Qwen-CUDA-Laufzeit",
        "pin_name": "QWEN_CANDIDATE_SHA256",
        "files": (
            "qwen.dll",
            "ggml.dll",
            "ggml-base.dll",
            "ggml-cpu.dll",
            "ggml-cuda.dll",
        ),
    },
    "omnivoice_cuda": {
        "directory": "bin/omnivoice/cuda",
        "label": "OmniVoice-CUDA-Plugin",
        "pin_name": "OMNIVOICE_CUDA_PLUGIN_SHA256",
        "files": (
            "ggml-cuda.dll",
        ),
    },
    "omnivoice_fast": {
        "directory": "bin/omnivoice/runtime",
        "label": "OmniVoice-Fast (Standard)",
        "pin_name": "OMNIVOICE_FAST_BINARY_SHA256",
        "manifest_pin_name": "OMNIVOICE_FAST_MANIFEST_SHA256",
        "manifest_file": "checksums.sha256",
        "files": (
            "omnivoice-tts-windows-x86_64.exe",
            "tts-server-windows-x86_64.exe",
            "msvcp140.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            "vcomp140.dll",
            "checksums.sha256",
        ),
    },
    "omnivoice_fast_shared": {
        "directory": "bin/omnivoice/shared",
        "label": "OmniVoice-Fast Shared-Laufzeit",
        "pin_name": "OMNIVOICE_FAST_SHARED_SHA256",
        "files": (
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
        ),
    },
}
GENERATION_FILE = "app/core/generation.py"


class PackageError(Exception):
    """Fehler, der dem Benutzer ohne Traceback angezeigt wird."""


def _git(source: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(source), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError as exc:
        raise PackageError(f"Git konnte nicht ausgeführt werden: {exc}") from exc
    if result.returncode != 0:
        raise PackageError(f"Git-Befehl fehlgeschlagen ({' '.join(args)}): {result.stderr.strip()}")
    return result.stdout


def _git_head(source: Path) -> str:
    sha = _git(source, "rev-parse", "HEAD").strip()
    if len(sha) != 40 or any(c not in "0123456789abcdefABCDEF" for c in sha):
        raise PackageError(f"Ungültiger Git-HEAD: {sha!r}")
    return sha


def _ensure_clean_worktree(source: Path) -> None:
    """Uncommittete Änderungen an verfolgten Dateien würden nicht zum HEAD-Marker passen."""
    status = _git(source, "status", "--porcelain", "--untracked-files=no")
    changed = [line for line in status.splitlines() if line.strip()]
    if not changed:
        return
    names = [line[3:] if len(line) > 3 else line.strip() for line in changed]
    preview = ", ".join(names[:5])
    if len(names) > 5:
        preview += f" (+{len(names) - 5} weitere)"
    raise PackageError(
        f"Git-Arbeitsbaum hat uncommittete Änderungen an verfolgten Dateien: {preview}. "
        "Bitte zuerst committen oder Änderungen verwerfen; das Release würde sonst nicht "
        "zum Commit-Marker passen."
    )


def _tracked_files(source: Path) -> list[str]:
    # -z liefert NUL-getrennte Pfade, damit auch Sonderzeichen in Dateinamen sicher sind.
    return [rel for rel in _git(source, "ls-files", "-z").split("\0") if rel]


def _is_cache_name(name: str) -> bool:
    lowered = name.lower()
    return lowered in CACHE_PARTS or lowered.endswith(CACHE_SUFFIXES)


def _ignore_runtime_cache(directory: str, names: list[str]) -> set[str]:
    """Cache-Verzeichnisse und temporäre Dateien beim Kopieren von python_embeded ignorieren."""
    del directory
    return {name for name in names if _is_cache_name(name)}


def _is_runtime_data(rel: str) -> bool:
    """Laufzeitdaten, Geheimnisse, Logs, Cache, Modelle und Stimmen nicht mitpacken."""
    if rel in RUNTIME_FILES or rel == SETTINGS_TEMP_FILE or rel.startswith(SETTINGS_BACKUP_PREFIX):
        return True
    parts = rel.split("/")
    if parts[0] == "python_embeded":
        return True
    if any(_is_cache_name(part) for part in parts):
        return True
    if parts[0] in RUNTIME_DIRS:
        return rel != f"{parts[0]}/.gitkeep"
    return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdefABCDEF" for char in value)
    )


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def _literal_constants(path: Path, names: set[str]) -> dict[str, object]:
    """Nur einfache Literal-Zuweisungen lesen; nichts importieren oder ausführen."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise PackageError(f"Pin-Quelle {GENERATION_FILE} nicht lesbar: {exc}") from exc
    values: dict[str, object] = {}
    for node in tree.body:
        target: str | None = None
        value_node: ast.AST | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value_node = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value_node = node.target.id, node.value
        if target not in names:
            continue
        if target in values:
            raise PackageError(f"Pin-Konstante {target} ist in {GENERATION_FILE} mehrfach definiert.")
        try:
            values[target] = ast.literal_eval(value_node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError) as exc:
            raise PackageError(
                f"Pin-Konstante {target} in {GENERATION_FILE} ist kein einfacher Literalwert."
            ) from exc
    return values


def _trusted_bundle_pins(source: Path, spec: dict) -> dict[str, str]:
    """SHA-256-Pins aus der einzigen vertrauenswürdigen Quelle generation.py lesen."""
    pin_name = str(spec["pin_name"])
    expected_names = set(spec["files"])
    manifest_pin_name = spec.get("manifest_pin_name")
    manifest_file = spec.get("manifest_file")
    constant_names = {pin_name}
    if manifest_pin_name:
        constant_names.add(str(manifest_pin_name))
    constants = _literal_constants(source / GENERATION_FILE, constant_names)
    if manifest_pin_name:
        if pin_name not in constants:
            raise PackageError(
                f"kein geprüfter SHA-256-Pin {pin_name} in {GENERATION_FILE} hinterlegt; Bundle blockiert."
            )
        raw = constants[pin_name]
        binary_names = expected_names - {manifest_file}
        if not isinstance(raw, dict) or {str(key).lower() for key in raw} != {n.lower() for n in binary_names}:
            raise PackageError(
                f"kein geprüfter SHA-256-Pin: {pin_name} in {GENERATION_FILE} muss genau die "
                f"Dateien {', '.join(sorted(binary_names))} abbilden; Bundle blockiert."
            )
        pins: dict[str, str] = {}
        for key, value in raw.items():
            name = next((expected for expected in binary_names if expected.lower() == str(key).lower()), None)
            if name is None or not _is_sha256(value):
                raise PackageError(
                    f"kein geprüfter SHA-256-Pin für {key} in {pin_name} ({GENERATION_FILE}); Bundle blockiert."
                )
            pins[name] = value.lower()
        manifest_pin = constants.get(str(manifest_pin_name))
        if not _is_sha256(manifest_pin):
            raise PackageError(
                f"kein geprüfter SHA-256-Pin für {manifest_pin_name} in {GENERATION_FILE}; Bundle blockiert."
            )
        pins[str(manifest_file)] = manifest_pin.lower()
        return pins
    if pin_name not in constants:
        raise PackageError(
            f"kein geprüfter SHA-256-Pin {pin_name} in {GENERATION_FILE} hinterlegt; Bundle blockiert."
        )
    raw = constants[pin_name]
    if isinstance(raw, dict):
        if {str(key).lower() for key in raw} != {name.lower() for name in expected_names}:
            raise PackageError(
                f"kein geprüfter SHA-256-Pin: {pin_name} in {GENERATION_FILE} muss genau die "
                f"Dateien {', '.join(sorted(expected_names))} abbilden."
            )
        pins: dict[str, str] = {}
        for key, value in raw.items():
            name = next(
                (expected for expected in expected_names if expected.lower() == str(key).lower()),
                None,
            )
            if name is None or not _is_sha256(value):
                raise PackageError(
                    f"kein geprüfter SHA-256-Pin für {key} in {pin_name} ({GENERATION_FILE}); Bundle blockiert."
                )
            pins[name] = value.lower()
        return pins
    if not isinstance(raw, str) or not _is_sha256(raw):
        raise PackageError(
            f"kein geprüfter SHA-256-Pin für {pin_name} in {GENERATION_FILE}; Bundle blockiert."
        )
    return {next(iter(expected_names)): raw.lower()}


def _validate_bundle(source: Path, tracked_all: list[str], key: str, spec: dict, forced: bool) -> bool:
    """Ein optionales DLL-Bundle bei Aktivierung vollständig und hashgeprüft verlangen."""
    directory_rel = str(spec["directory"]).strip("/")
    label = str(spec.get("label") or key)
    expected_names = set(spec["files"])
    expected = {f"{directory_rel}/{name}" for name in expected_names}
    prefix = directory_rel + "/"
    bundle_dir = source
    for part in directory_rel.split("/"):
        bundle_dir = bundle_dir / part
        if _is_link(bundle_dir):
            raise PackageError(f"{label}: Symlink/Junction im Bundle-Pfad nicht zulässig: {bundle_dir.relative_to(source).as_posix()}.")

    if bundle_dir.exists() and not bundle_dir.is_dir():
        raise PackageError(f"{label}: {directory_rel} ist kein Ordner.")

    disk_files: list[str] = []
    disk_dirs: list[str] = []
    if bundle_dir.is_dir():
        try:
            with os.scandir(bundle_dir) as entries:
                entries = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            raise PackageError(f"{label}: Bundle-Ordner {directory_rel} nicht lesbar: {exc}") from exc
        for entry in entries:
            rel = f"{directory_rel}/{entry.name}"
            path = Path(entry.path)
            if _is_link(path):
                raise PackageError(f"{label}: Symlink/Junction im Bundle nicht zulässig: {rel}")
            if entry.is_dir(follow_symlinks=False):
                disk_dirs.append(rel)
            elif entry.is_file(follow_symlinks=False):
                disk_files.append(rel)
            else:
                raise PackageError(f"{label}: unerwarteter Eintrag im Bundle: {rel}")

    tracked_in_bundle = [rel for rel in tracked_all if rel == directory_rel or rel.startswith(prefix)]
    active = forced or bool(tracked_in_bundle) or bool(disk_files) or bool(disk_dirs)
    if not active:
        return False

    if disk_dirs:
        raise PackageError(
            f"{label}: Unterordner im Bundle nicht zulässig: {', '.join(disk_dirs[:5])}."
        )

    unknown = sorted(
        {rel for rel in tracked_in_bundle if rel not in expected}
        | {rel for rel in disk_files if rel not in expected}
    )
    if unknown:
        raise PackageError(
            f"{label}: unerwartete Dateien im Bundle {directory_rel}: {', '.join(unknown[:8])}. "
            f"Erlaubt sind genau: {', '.join(sorted(expected_names))}."
        )

    missing_index = [rel for rel in sorted(expected) if rel not in tracked_all]
    missing_disk = [rel for rel in sorted(expected) if not source.joinpath(*rel.split("/")).is_file()]
    if missing_index or missing_disk:
        details: list[str] = []
        if missing_index:
            details.append("nicht in Git: " + ", ".join(missing_index))
        if missing_disk:
            details.append("fehlt im Arbeitsbaum: " + ", ".join(missing_disk))
        raise PackageError(
            f"{label}: Bundle {directory_rel} ist unvollständig (Teilpaket verhindert). "
            + "; ".join(details)
        )

    pins = _trusted_bundle_pins(source, spec)
    for name in sorted(expected_names):
        rel = f"{directory_rel}/{name}"
        expected_hash = pins[name]
        actual = _sha256_file(source.joinpath(*rel.split("/")))
        if actual != expected_hash:
            raise PackageError(
                f"{label}: SHA-256-Prüfung fehlgeschlagen für {rel}: erwartet {expected_hash}, "
                f"erhalten {actual}. Es wurde kein Paket erstellt."
            )
    manifest_file = spec.get("manifest_file")
    if manifest_file:
        manifest_file = str(manifest_file)
        manifest_rel = f"{directory_rel}/{manifest_file}"
        binary_names = expected_names - {manifest_file}
        manifest_path = source.joinpath(*manifest_rel.split("/"))
        try:
            manifest_lines = manifest_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise PackageError(f"{label}: Manifest {manifest_rel} nicht lesbar: {exc}") from exc
        manifest_entries: dict[str, str] = {}
        for raw_line in manifest_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            parts = stripped.split(None, 1)
            if len(parts) != 2:
                raise PackageError(f"{label}: Manifest {manifest_rel} enthält eine ungültige Zeile.")
            declared_hash, name = parts[0].strip().lower(), parts[1].strip()
            canonical = next((item for item in binary_names if item.lower() == name.lower()), None)
            if canonical is None or canonical in manifest_entries:
                raise PackageError(f"{label}: Manifest {manifest_rel} nennt eine unerwartete oder doppelte Datei: {name!r}.")
            manifest_entries[canonical] = declared_hash
        missing_manifest = sorted(binary_names - set(manifest_entries))
        if missing_manifest:
            raise PackageError(
                f"{label}: Manifest {manifest_rel} ist unvollständig: {', '.join(missing_manifest)}."
            )
        for name in sorted(binary_names):
            if manifest_entries[name] != pins[name]:
                raise PackageError(
                    f"{label}: Manifest {manifest_rel} stimmt nicht mit dem Pin für {name} überein."
                )
    return True


def _validate_bundles(
    source: Path,
    tracked_all: list[str],
    with_qwen_cuda: bool = False,
    with_omnivoice_cuda: bool = False,
    with_omnivoice_fast: bool = False,
) -> None:
    forced = {
        "qwen_cuda": bool(with_qwen_cuda),
        "omnivoice_cuda": bool(with_omnivoice_cuda),
        "omnivoice_fast": bool(with_omnivoice_fast),
    }
    fast_active = False
    for key, spec in BUNDLE_SPECS.items():
        if key == "omnivoice_fast_shared":
            continue
        active = _validate_bundle(source, tracked_all, key, spec, forced.get(key, False))
        if key == "omnivoice_fast":
            fast_active = active
    # Der Shared-Ordner gehört zur Fast-Laufzeit und wird mit ihr oder bei
    # eigenen Dateien im Shared-Ordner gegen dieselben Pins geprüft.
    _validate_bundle(
        source, tracked_all, "omnivoice_fast_shared",
        BUNDLE_SPECS["omnivoice_fast_shared"],
        bool(with_omnivoice_fast) or fast_active,
    )


def build_package(
    source: Path,
    dest: Path,
    make_zip: bool = False,
    with_qwen_cuda: bool = False,
    with_omnivoice_cuda: bool = False,
    with_omnivoice_fast: bool = False,
) -> tuple[Path, Path | None]:
    """Release-Ordner (und optional Zip) aus Git-Dateien + python_embeded erzeugen."""
    source = Path(source).resolve()
    dest = Path(dest).resolve()
    if not (source / ".git").exists():
        raise PackageError(f"Kein Git-Repository: {source}")
    if dest == source or source in dest.parents or dest in source.parents:
        raise PackageError("Zielordner darf nicht mit dem Quellordner identisch oder verschachtelt sein.")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise PackageError(f"Zielordner ist nicht leer: {dest}")
    py_dir = source / "python_embeded"
    if not py_dir.is_dir():
        raise PackageError(f"python_embeded fehlt im Quellordner: {py_dir}")

    _ensure_clean_worktree(source)
    sha = _git_head(source)
    tracked_all = _tracked_files(source)
    tracked = [rel for rel in tracked_all if not _is_runtime_data(rel)]
    missing_required = [rel for rel in REQUIRED_FILES if rel not in tracked]
    if missing_required:
        raise PackageError(
            "Erforderliche Release-Dateien fehlen im Git-Index (bitte committen): "
            + ", ".join(missing_required)
        )
    _validate_bundles(
        source, tracked_all, with_qwen_cuda, with_omnivoice_cuda, with_omnivoice_fast,
    )

    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_dir: Path | None = Path(tempfile.mkdtemp(prefix=f".{dest.name}.tmp-", dir=dest.parent))
    temp_zip: Path | None = None
    zip_path: Path | None = None
    dest_created = False
    try:
        for rel in tracked:
            src = source.joinpath(*rel.split("/"))
            if not src.is_file():
                raise PackageError(f"Verfolgte Datei fehlt im Arbeitsbaum: {rel}")
            dst = temp_dir.joinpath(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        shutil.copytree(py_dir, temp_dir / "python_embeded", ignore=_ignore_runtime_cache)
        (temp_dir / MARKER_NAME).write_text(sha + "\n", encoding="utf-8")

        if make_zip:
            zip_path = dest.parent / (dest.name + ".zip")
            fd, temp_zip_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".zip.tmp", dir=dest.parent)
            os.close(fd)
            temp_zip = Path(temp_zip_name)
            with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(temp_dir.rglob("*")):
                    if path.is_file():
                        archive.write(path, Path(dest.name) / path.relative_to(temp_dir))

        if dest.exists():
            dest.rmdir()  # oben geprüft: höchstens ein leerer Zielordner
        os.rename(temp_dir, dest)
        temp_dir = None
        dest_created = True  # erst nach erfolgreichem Umbenennen gehört dest zu diesem Lauf
        if temp_zip is not None:
            os.replace(temp_zip, zip_path)
            temp_zip = None
    except BaseException as exc:
        cleanup_error: OSError | None = None
        if dest_created:
            # Only remove the directory created by this run; never touch anything else.
            try:
                if dest.is_dir():
                    shutil.rmtree(dest)
                elif dest.exists():
                    dest.unlink()
            except OSError as cleanup_exc:
                cleanup_error = cleanup_exc
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if temp_zip is not None:
            try:
                temp_zip.unlink(missing_ok=True)
            except OSError:
                pass
        if cleanup_error is not None:
            raise PackageError(
                f"Fehler beim Erstellen des Release ({exc}); der neu angelegte Zielordner "
                f"{dest} konnte nicht zurückgenommen werden: {cleanup_error}"
            ) from exc
        raise
    return dest, zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="package_release.py",
        description="Baut ein sauberes RealTTS-Release ohne Laufzeitdaten aus Git-Dateien und python_embeded.",
    )
    parser.add_argument("--source", type=Path, default=ROOT, help="Git-Quellordner (Standard: Skriptordner)")
    parser.add_argument("--dest", type=Path, required=True, help="Neuer, leerer Zielordner für das Release")
    parser.add_argument("--zip", action="store_true", help="Zusätzlich <dest>.zip erzeugen")
    parser.add_argument(
        "--with-qwen-cuda", action="store_true",
        help="Qwen-CUDA-Laufzeit bin/qwen/runtime (Standard) erzwingen und hashgeprüft verlangen",
    )
    parser.add_argument(
        "--with-omnivoice-cuda", action="store_true",
        help="Optionales OmniVoice-CUDA-Plugin bin/omnivoice/cuda erzwingen und hashgeprüft verlangen",
    )
    parser.add_argument(
        "--with-omnivoice-fast", action="store_true",
        help="OmniVoice-Fast-Laufzeit bin/omnivoice/runtime (Standard) erzwingen und hashgeprüft verlangen",
    )
    args = parser.parse_args(argv)
    try:
        dest, zip_path = build_package(
            args.source, args.dest, args.zip,
            with_qwen_cuda=args.with_qwen_cuda,
            with_omnivoice_cuda=args.with_omnivoice_cuda,
            with_omnivoice_fast=args.with_omnivoice_fast,
        )
    except (PackageError, OSError, shutil.Error) as exc:
        print(f"[RealTTS-Paket] Fehler: {exc}", file=sys.stderr)
        return 1
    print(f"[RealTTS-Paket] Release erstellt: {dest}")
    if zip_path is not None:
        print(f"[RealTTS-Paket] Archiv erstellt: {zip_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
