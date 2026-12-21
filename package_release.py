"""Baut ein sauberes Release-Verzeichnis aus Git-Dateien plus python_embeded.

Aufruf (im Projektordner):
    python_embeded\\python.exe package_release.py --dest ..\\RealTTS-Portable-1.1 [--zip]

Kopiert nur von Git verfolgte Dateien (ohne Laufzeitdaten wie Zugriffstoken,
Einstellungen, Logs, Cache, Stimmen oder Modelle) sowie python_embeded in einen
neuen, leeren Zielordner und schreibt ``.realtts-commit`` aus dem aktuellen
Git-HEAD hinein. Der Quell-/Release-Ordner wird nie verändert oder gelöscht.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MARKER_NAME = ".realtts-commit"
RUNTIME_DIRS = ("logs", "cache", "models", "voices")
RUNTIME_FILES = frozenset({"config/settings.json", "config/access_token.txt", MARKER_NAME})
CACHE_PARTS = frozenset({"__pycache__", ".pytest_cache"})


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


def _tracked_files(source: Path) -> list[str]:
    # -z liefert NUL-getrennte Pfade, damit auch Sonderzeichen in Dateinamen sicher sind.
    return [rel for rel in _git(source, "ls-files", "-z").split("\0") if rel]


def _is_runtime_data(rel: str) -> bool:
    """Laufzeitdaten, Geheimnisse, Logs, Cache, Modelle und Stimmen nicht mitpacken."""
    if rel in RUNTIME_FILES:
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
    if dest.exists() and any(dest.iterdir()):
        raise PackageError(f"Zielordner ist nicht leer: {dest}")
    py_dir = source / "python_embeded"
    if not py_dir.is_dir():
        raise PackageError(f"python_embeded fehlt im Quellordner: {py_dir}")

    sha = _git_head(source)
    tracked = [rel for rel in _tracked_files(source) if not _is_runtime_data(rel)]
    dest.mkdir(parents=True, exist_ok=True)
    for rel in tracked:
        src = source.joinpath(*rel.split("/"))
        if not src.is_file():
            raise PackageError(f"Verfolgte Datei fehlt im Arbeitsbaum: {rel}")
        dst = dest.joinpath(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    shutil.copytree(py_dir, dest / "python_embeded")
    (dest / MARKER_NAME).write_text(sha + "\n", encoding="utf-8")

    zip_path = None
    if make_zip:
        zip_path = dest.parent / (dest.name + ".zip")
        zip_path.unlink(missing_ok=True)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(dest.rglob("*")):
                if path.is_file():
                    archive.write(path, Path(dest.name) / path.relative_to(dest))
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
