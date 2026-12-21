"""Quellcode-Updater für RealTTS Portable (nur Standardbibliothek).

Prüft GitHub auf neue Commits im Branch ``main`` und spielt das Quellarchiv ein.
Benutzerdaten (config/config.yaml, settings.json, access_token.txt, voices/,
models/, logs/, cache/, python_embeded/, .git/) bleiben unangetastet.
Aufruf über Update.bat oder: python app/update.py [--check] [--yes]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO = "truekry/RealTTS-Portable"
BRANCH = "main"
ROOT = Path(__file__).resolve().parents[1]
MARKER_NAME = ".realtts-commit"
USER_AGENT = "RealTTS-Portable-Updater"
COMMITS_URL = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
COMPARE_URL = f"https://api.github.com/repos/{REPO}/compare/"
ARCHIVE_URL = f"https://codeload.github.com/{REPO}/zipball/{BRANCH}"
RAW_URL = f"https://raw.githubusercontent.com/{REPO}/"
API_TIMEOUT = 20
DOWNLOAD_TIMEOUT = 120
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

MANAGED_DIRS = ("app", "bin", "tests")
MANAGED_PREFIXES = tuple(name + "/" for name in MANAGED_DIRS)
# Dateien außerhalb der verwalteten Ordner, die aktualisiert werden dürfen.
MANAGED_FILES = frozenset({"config/models.json", "config/config.yaml", "README.md", "Start.bat", "LICENSE"})


class UpdateError(Exception):
    """Fehler, der dem Benutzer ohne Traceback angezeigt wird."""


def _short(sha: str) -> str:
    return sha[:7]


def _open_url(request: urllib.request.Request, timeout: float):
    """urllib.request.urlopen mit kurzen Wiederholungen bei instabilen Verbindungen/TLS."""
    last: BaseException | None = None
    for attempt in range(3):
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < 2:
                time.sleep(0.3 * (attempt + 1))
    raise last if last is not None else OSError("Netzwerkfehler")


def read_local_commit(root: Path | None = None) -> str | None:
    """Lokalen Commit aus ``.realtts-commit`` lesen; None wenn nicht vorhanden."""
    marker = (Path(root) if root is not None else ROOT) / MARKER_NAME
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UpdateError(f"Lokaler Update-Marker konnte nicht gelesen werden: {exc}") from exc
    return value or None


def check_remote() -> dict[str, str]:
    """Letzten Commit von GitHub abfragen."""
    request = urllib.request.Request(
        COMMITS_URL,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    try:
        with _open_url(request, API_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub-Abfrage fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(
            f"GitHub-Abfrage fehlgeschlagen. Bitte Internetverbindung prüfen. Details: {exc}"
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpdateError("GitHub-Antwort konnte nicht gelesen werden (ungültiges JSON).") from exc

    try:
        sha = payload["sha"]
        commit = payload["commit"]
        message = commit["message"]
        date = commit["author"]["date"]
        url = payload.get("html_url", "")
    except (KeyError, TypeError) as exc:
        raise UpdateError("Unerwartete Antwort von GitHub (erwartete Felder fehlen).") from exc
    if not isinstance(sha, str) or not sha.strip():
        raise UpdateError("Unerwartete Antwort von GitHub (ungültiger Commit-Hash).")
    return {
        "sha": sha.strip(),
        "message": str(message).strip(),
        "date": str(date),
        "url": str(url),
    }


def compare_commits(base: str, head: str) -> dict:
    """Vergleich base...head abfragen; liefert Status und geänderte Dateien (nur Metadaten)."""
    if not _SHA_RE.match(str(base or "")) or not _SHA_RE.match(str(head or "")):
        raise UpdateError("Ungültiger Commit-Hash für den Versionsvergleich.")
    url = COMPARE_URL + urllib.parse.quote(base) + "..." + urllib.parse.quote(head)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    try:
        with _open_url(request, API_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(
                f"Vergleich fehlgeschlagen: Commit {base[:7]} ist auf GitHub nicht bekannt. "
                "Bitte das aktuelle Release-Archiv verwenden."
            ) from exc
        raise UpdateError(f"GitHub-Vergleich fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(
            f"GitHub-Vergleich fehlgeschlagen. Bitte Internetverbindung prüfen. Details: {exc}"
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpdateError("GitHub-Antwort konnte nicht gelesen werden (ungültiges JSON).") from exc

    try:
        status = str(payload["status"])
        ahead_by = int(payload.get("ahead_by", 0))
        behind_by = int(payload.get("behind_by", 0))
        raw_files = payload.get("files") or []
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("Unerwartete Antwort von GitHub (Vergleichsdaten fehlen).") from exc
    if status not in ("ahead", "behind", "diverged", "identical"):
        raise UpdateError(f"Unerwarteter Vergleichsstatus von GitHub: {status!r}")
    files: list[dict] = []
    for item in raw_files:
        if isinstance(item, dict) and isinstance(item.get("filename"), str):
            files.append({
                "filename": item["filename"],
                "status": str(item.get("status") or ""),
                "previous_filename": str(item.get("previous_filename") or ""),
            })
    return {"status": status, "ahead_by": ahead_by, "behind_by": behind_by, "files": files}


def _valid_rel_path(rel: str) -> bool:
    if not rel or rel.startswith(("/", "\\")) or "\\" in rel or ":" in rel:
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def plan_file_changes(root: Path, files: list[dict]) -> tuple[list[str], list[str]]:
    """Aus dem Commit-Vergleich die zu ladenden und zu löschenden verwalteten Dateien bestimmen."""
    root = Path(root)
    downloads: list[str] = []
    removals: list[str] = []
    for item in files or []:
        filename = str(item.get("filename") or "")
        previous = str(item.get("previous_filename") or "")
        status = str(item.get("status") or "")
        if filename and not _valid_rel_path(filename):
            raise UpdateError(f"Unsicherer Dateipfad im Update: {filename!r}")
        if previous and not _valid_rel_path(previous):
            raise UpdateError(f"Unsicherer Dateipfad im Update: {previous!r}")
        if status == "removed":
            if _is_managed(filename) and not _is_cache_file(filename):
                removals.append(filename)
            continue
        if status == "renamed" and previous and _is_managed(previous) and not _is_cache_file(previous):
            removals.append(previous)
        if not _is_managed(filename) or _is_cache_file(filename):
            continue
        if filename == "config/config.yaml" and (root / filename).exists():
            continue  # Benutzereinstellungen nie überschreiben
        downloads.append(filename)
    # Duplikate entfernen und Reihenfolge stabil halten
    downloads = list(dict.fromkeys(downloads))
    removals = [path for path in dict.fromkeys(removals) if path not in downloads]
    return downloads, removals


def download_file(rel: str, sha: str, dest: Path) -> None:
    """Eine einzelne Datei des Ziel-Commits herunterladen (raw.githubusercontent.com)."""
    if not _valid_rel_path(rel):
        raise UpdateError(f"Unsicherer Dateipfad im Update: {rel!r}")
    url = RAW_URL + urllib.parse.quote(sha, safe="") + "/" + urllib.parse.quote(rel, safe="/")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with _open_url(request, DOWNLOAD_TIMEOUT) as response, open(dest, "wb") as out:
            shutil.copyfileobj(response, out, length=64 * 1024)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"Download von {rel} fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"Download von {rel} fehlgeschlagen. Bitte Internetverbindung prüfen. Details: {exc}") from exc


def apply_file_changes(root: Path, files: list[dict], sha: str, downloader=None) -> tuple[int, int, int]:
    """Nur geänderte verwaltete Dateien herunterladen und anwenden.

    Liefert (heruntergeladene Dateien, gelöschte Dateien, geladene Bytes).
    Unveränderte Dateien werden weder geladen noch angefasst; erst nach
    erfolgreichem Download aller Dateien wird etwas ersetzt.
    """
    root = Path(root)
    sha = str(sha).strip()
    if not _SHA_RE.match(sha):
        raise UpdateError("Kein gültiger Commit-Hash angegeben.")
    fetch = downloader or download_file
    downloads, removals = plan_file_changes(root, files)
    if not downloads and not removals:
        _write_marker(root, sha)
        return 0, 0, 0
    staging = root / "cache" / f"update-{os.getpid()}"
    total_bytes = 0
    try:
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        for rel in downloads:
            dest = staging.joinpath(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            fetch(rel, sha, dest)
            total_bytes += dest.stat().st_size if dest.is_file() else 0
        removed = 0
        for rel in removals:
            if rel == "config/config.yaml":
                continue
            target = root.joinpath(*rel.split("/"))
            if target.is_file() or target.is_symlink():
                target.unlink()
                removed += 1
        installed = 0
        for rel in downloads:
            target = root.joinpath(*rel.split("/"))
            if rel == "config/config.yaml" and target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            _replace_file(staging.joinpath(*rel.split("/")), target)
            installed += 1
        _write_marker(root, sha)
        return installed, removed, total_bytes
    except UpdateError:
        raise
    except (OSError, shutil.Error) as exc:
        raise UpdateError(f"Update fehlgeschlagen: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def download_archive(dest: Path) -> Path:
    """Quellarchiv des Branches nach ``dest`` herunterladen und Integrität prüfen."""
    dest = Path(dest)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(f"Zielordner für den Download konnte nicht erstellt werden: {exc}") from exc

    request = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response, open(dest, "wb") as out:
            shutil.copyfileobj(response, out, length=64 * 1024)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"Download fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"Download fehlgeschlagen. Bitte Internetverbindung prüfen. Details: {exc}") from exc

    try:
        with zipfile.ZipFile(dest) as archive:
            bad_member = archive.testzip()
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"Heruntergeladenes Archiv ist ungültig: {exc}") from exc
    if bad_member is not None:
        raise UpdateError(f"Heruntergeladenes Archiv ist beschädigt (Datei: {bad_member}).")
    return dest


def _safe_members(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
    """Alle Dateien prüfen und um das obere Archivverzeichnis kürzen.

    Lehnt symbolische Links, absolute Pfade, Laufwerksbuchstaben und ``..`` ab.
    """
    entries: list[tuple[zipfile.ZipInfo, str]] = []
    top_levels: set[str] = set()
    for info in archive.infolist():
        name = info.filename
        if stat.S_ISLNK(info.external_attr >> 16):
            raise UpdateError(f"Unsicheres Archiv: symbolischer Link {name!r}")
        if name.startswith(("/", "\\")) or "\\" in name or ":" in name:
            raise UpdateError(f"Unsicheres Archiv: absoluter oder ungültiger Pfad {name!r}")
        parts = [part for part in name.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts):
            raise UpdateError(f"Unsicheres Archiv: Pfad mit '..' {name!r}")
        if not parts:
            continue
        if len(parts) == 1:
            if info.is_dir():
                top_levels.add(parts[0])
                continue
            raise UpdateError(f"Unerwartete Archivstruktur: {name!r}")
        top_levels.add(parts[0])
        if info.is_dir():
            continue
        entries.append((info, "/".join(parts[1:])))
    if len(top_levels) != 1 or not entries:
        raise UpdateError("Unerwartete Archivstruktur: kein einzelnes oberes Verzeichnis mit Dateien gefunden.")
    return entries


def _is_managed(rel: str) -> bool:
    return rel.startswith(MANAGED_PREFIXES) or rel in MANAGED_FILES


def _is_cache_file(rel: str) -> bool:
    return "__pycache__" in rel.split("/") or rel.endswith((".pyc", ".pyo"))


def _extract_archive(archive_path: Path, staging: Path) -> dict[str, set[str]]:
    """Verwaltete Dateien sicher nach ``staging`` entpacken; Rückgabe: Dateien je Ordner."""
    try:
        archive = zipfile.ZipFile(archive_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"Archiv kann nicht geöffnet werden: {exc}") from exc

    managed: dict[str, set[str]] = {name: set() for name in MANAGED_DIRS}
    staging_root = staging.resolve()
    with archive:
        entries = _safe_members(archive)
        for info, rel in entries:
            if _is_cache_file(rel) or not _is_managed(rel):
                continue
            dest = staging.joinpath(*rel.split("/"))
            if not dest.resolve().is_relative_to(staging_root):
                raise UpdateError(f"Unsicheres Archiv: Pfad außerhalb des Zielordners {rel!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            for name in MANAGED_DIRS:
                if rel.startswith(name + "/"):
                    managed[name].add(rel)
                    break
    return managed


def _replace_file(src: Path, dst: Path) -> None:
    """Datei über eine temporäre Nebendatei ersetzen, damit ``dst`` bei Fehlern heil bleibt."""
    tmp = dst.with_name(dst.name + ".realtts-new")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_stale(top: Path, keep: set[str]) -> None:
    """Dateien in ``top`` löschen, die nicht mehr im Archiv enthalten sind."""
    if not top.is_dir():
        return
    for path in sorted(top.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_file() or path.is_symlink():
            if f"{top.name}/{path.relative_to(top).as_posix()}" not in keep:
                path.unlink()
        elif path.is_dir():
            try:
                path.rmdir()  # entfernt nur leere Ordner
            except OSError:
                pass


def _install_staged(root: Path, staging: Path, managed: dict[str, set[str]]) -> int:
    installed = 0
    for src in sorted(staging.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(staging).as_posix()
        dst = root.joinpath(*rel.split("/"))
        if rel == "config/config.yaml" and dst.exists():
            continue  # Benutzereinstellungen nie überschreiben
        dst.parent.mkdir(parents=True, exist_ok=True)
        _replace_file(src, dst)
        installed += 1
    for name, keep in managed.items():
        if keep:  # Ordner nur aufräumen, wenn das Archiv ihn auch liefert
            _prune_stale(root / name, keep)
    return installed


def _write_marker(root: Path, sha: str) -> None:
    marker = root / MARKER_NAME
    tmp = root / (MARKER_NAME + ".tmp")
    try:
        tmp.write_text(sha + "\n", encoding="utf-8")
        os.replace(tmp, marker)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def apply_archive(root: Path, archive_path: Path, sha: str) -> int:
    """Archiv in ``root`` einspielen und Commit-Marker schreiben.

    Gibt die Anzahl kopierter Dateien zurück. Bei Fehlern wird UpdateError
    ausgelöst; vorhandene Dateien bleiben so weit wie möglich unverändert.
    """
    root = Path(root)
    archive_path = Path(archive_path)
    sha = str(sha).strip()
    if not sha:
        raise UpdateError("Kein Commit-Hash angegeben.")
    staging = root / "cache" / f"update-{os.getpid()}"
    try:
        staging.parent.mkdir(parents=True, exist_ok=True)
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        managed = _extract_archive(archive_path, staging)
        installed = _install_staged(root, staging, managed)
        _write_marker(root, sha)
        return installed
    except UpdateError:
        raise
    except (OSError, zipfile.BadZipFile, shutil.Error) as exc:
        raise UpdateError(f"Update fehlgeschlagen: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _print_remote(remote: dict[str, str], local: str | None) -> None:
    print("Update verfügbar:")
    print(f"  Lokal:     {_short(local) if local else 'unbekannt'}")
    print(f"  Remote:    {_short(remote['sha'])}")
    print(f"  Datum:     {remote['date']}")
    print(f"  Nachricht: {remote['message']}")
    if remote.get("url"):
        print(f"  Details:   {remote['url']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="update.py",
        description="Prüft GitHub auf Quellcode-Updates für RealTTS Portable und installiert sie.",
    )
    parser.add_argument("--check", action="store_true", help="Nur prüfen, nichts installieren")
    parser.add_argument("--yes", action="store_true", help="Update ohne Rückfrage installieren")
    args = parser.parse_args(argv)

    try:
        remote = check_remote()
        local = read_local_commit(ROOT)
    except UpdateError as exc:
        print(f"[RealTTS-Update] Fehler: {exc}")
        return 1

    sha = remote["sha"]
    if local is None:
        print("[RealTTS-Update] Fehler: Kein lokaler Update-Marker (.realtts-commit) vorhanden.")
        print("Ohne Marker ist nicht feststellbar, welche Dateien neuer sind – es wird nichts geladen.")
        print("Bitte einmalig das aktuelle Release-Archiv verwenden (enthält den Marker).")
        return 1
    if local.lower() == sha.lower():
        print(f"Bereits aktuell (Commit {_short(sha)}).")
        return 0
    if not _SHA_RE.match(local):
        print(f"[RealTTS-Update] Fehler: Ungültiger lokaler Update-Marker: {local!r}")
        return 1

    try:
        comparison = compare_commits(local, sha)
    except UpdateError as exc:
        print(f"[RealTTS-Update] Fehler: {exc}")
        return 1
    status = comparison["status"]
    if status == "behind":
        print(f"Lokaler Stand ({_short(local)}) ist neuer als GitHub ({_short(sha)}) – kein Update geladen.")
        return 0
    if status == "diverged":
        print(f"Lokaler Stand ({_short(local)}) und GitHub ({_short(sha)}) sind auseinandergelaufen.")
        print("Automatisches Update abgebrochen – es wurden keine Dateien geladen oder überschrieben.")
        return 1
    if status == "identical":
        print(f"Bereits aktuell (Commit {_short(sha)}).")
        return 0

    try:
        downloads, removals = plan_file_changes(ROOT, comparison["files"])
    except UpdateError as exc:
        print(f"[RealTTS-Update] Fehler: {exc}")
        return 1

    _print_remote(remote, local)
    changed_count = len(downloads) + len(removals)
    if not changed_count:
        print("Keine relevanten Dateien geändert – kein Download nötig.")
    else:
        print(f"Geänderte Dateien: {len(downloads)} zum Laden, {len(removals)} zum Entfernen")
        for rel in downloads[:12]:
            print(f"  + {rel}")
        if len(downloads) > 12:
            print(f"  … und {len(downloads) - 12} weitere")
        for rel in removals[:12]:
            print(f"  - {rel}")

    if args.check:
        print("Nur Prüfung (--check): Es wurde nichts installiert.")
        return 0

    if not args.yes:
        try:
            answer = input("Update installieren? [j/N] ")
        except (EOFError, KeyboardInterrupt):
            print()
            print("Update abgebrochen.")
            return 0
        if answer.strip().lower() not in ("j", "ja", "y", "yes"):
            print("Update abgebrochen.")
            return 0

    try:
        installed, removed, total_bytes = apply_file_changes(ROOT, comparison["files"], sha)
    except UpdateError as exc:
        print(f"[RealTTS-Update] Fehler: {exc}")
        return 1

    if installed == 0 and removed == 0 and total_bytes == 0:
        print("Keine Dateien geändert.")
    else:
        print(f"{installed} Datei(en) geladen ({total_bytes / 1024:.1f} KB), {removed} Datei(en) entfernt.")
    print(f"Update auf Commit {_short(sha)} abgeschlossen.")
    print("RealTTS Portable kann jetzt wieder über Start.bat gestartet werden.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        sys.exit(130)
    except Exception as exc:  # letzte Sicherung: nie mit Traceback enden
        print(f"[RealTTS-Update] Unerwarteter Fehler: {exc}")
        sys.exit(1)
