"""Baut ein sauberes Release-Verzeichnis aus Git-Dateien plus python_embeded.

Aufruf (im Projektordner):
    python_embeded\\python.exe package_release.py --dest ..\\RealTTS-Portable-1.4 [--zip]

Kopiert nur von Git verfolgte Dateien (ohne Laufzeitdaten wie Zugriffstoken,
Einstellungen, Logs, Cache, Stimmen oder Modelle) sowie python_embeded in einen
neuen, leeren Zielordner und schreibt ``.realtts-commit`` aus dem aktuellen
Git-HEAD hinein. Der Quell-/Release-Ordner wird nie verändert oder gelöscht.
"""

from __future__ import annotations

import argparse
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
# Vom Updater benötigte Dateien sowie neue Module und statische Dateien müssen
# im Release enthalten sein (und damit im Git-Index stehen).
REQUIRED_FILES = (
    "app/update.py",
    "app/cacert.pem",
    "app/core/chapter_store.py",
    "app/core/pacing.py",
    "app/core/performance.py",
    "app/core/generation.py",
    "app/web/static/app.js",
    "app/web/static/helpers.js",
    "app/web/static/index.html",
    "app/web/static/styles.css",
    "app/web/static/favicon.svg",
)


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


def _is_runtime_data(rel: str) -> bool:
    """Laufzeitdaten, Geheimnisse, Logs, Cache, Modelle und Stimmen nicht mitpacken."""
    if rel in RUNTIME_FILES or rel == SETTINGS_TEMP_FILE or rel.startswith(SETTINGS_BACKUP_PREFIX):
        return True
    parts = rel.split("/")
    if parts[0] == "python_embeded":
        return True
    if any(part in CACHE_PARTS for part in parts) or rel.endswith((".pyc", ".pyo", ".part")):
        return True
    if parts[0] in RUNTIME_DIRS:
        return rel != f"{parts[0]}/.gitkeep"
    return False


def build_package(source: Path, dest: Path, make_zip: bool = False) -> tuple[Path, Path | None]:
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
    tracked = [rel for rel in _tracked_files(source) if not _is_runtime_data(rel)]
    missing_required = [rel for rel in REQUIRED_FILES if rel not in tracked]
    if missing_required:
        raise PackageError(
            "Erforderliche Release-Dateien fehlen im Git-Index (bitte committen): "
            + ", ".join(missing_required)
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
        shutil.copytree(py_dir, temp_dir / "python_embeded")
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
    args = parser.parse_args(argv)
    try:
        dest, zip_path = build_package(args.source, args.dest, args.zip)
    except (PackageError, OSError, shutil.Error) as exc:
        print(f"[RealTTS-Paket] Fehler: {exc}", file=sys.stderr)
        return 1
    print(f"[RealTTS-Paket] Release erstellt: {dest}")
    if zip_path is not None:
        print(f"[RealTTS-Paket] Archiv erstellt: {zip_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
