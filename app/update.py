"""Quellcode-Updater für RealTTS Portable (nur Standardbibliothek).

Prüft GitHub auf neue Commits im Branch ``main`` und lädt nur geänderte verwaltete Dateien.
Benutzerdaten (config/config.yaml, settings.json, access_token.txt, voices/,
models/, logs/, cache/, python_embeded/, .git/) bleiben unangetastet.
Aufruf über Update.bat oder: python app/update.py [--check] [--yes]
"""

from __future__ import annotations

import argparse
import filecmp
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from core.instance_lock import InstanceLock, lock_path  # noqa: E402

REPO = "truekry/RealTTS-Portable"
BRANCH = "main"
ROOT = Path(__file__).resolve().parents[1]
MARKER_NAME = ".realtts-commit"
USER_AGENT = "RealTTS-Portable-Updater"
CACERT_FILE = _APP_DIR / "cacert.pem"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
MANUAL_DOWNLOAD_HINT = (
    f"Bitte das aktuelle Release-ZIP manuell von GitHub Releases herunterladen: {RELEASES_URL} "
    "und die vorhandenen Benutzerdaten übernehmen (Anleitung in README.md)."
)
COMMITS_URL = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"
COMPARE_URL = f"https://api.github.com/repos/{REPO}/compare/"
RAW_URL = f"https://raw.githubusercontent.com/{REPO}/"
API_TIMEOUT = 20
DOWNLOAD_TIMEOUT = 120
# Downloads use a stall limit (no/low progress for DOWNLOAD_TIMEOUT seconds) plus a generous
# absolute cap, so slow connections can finish large files while dead transfers still abort.
DOWNLOAD_STALL_MIN_SPEED = 1024  # bytes per second; curl --speed-limit
DOWNLOAD_MAX_TIME = 60 * 60  # seconds; curl --max-time and subprocess hard cap
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

MANAGED_DIRS = ("app", "bin", "tests")
MANAGED_PREFIXES = tuple(name + "/" for name in MANAGED_DIRS)
# Dateien außerhalb der verwalteten Ordner, die aktualisiert werden dürfen.
MANAGED_FILES = frozenset({
    "config/models.json", "config/config.yaml", "README.md", "Start.bat", "LICENSE",
    "Update.bat", "package_release.py",
})


class UpdateError(Exception):
    """Fehler, der dem Benutzer ohne Traceback angezeigt wird."""


def _short(sha: str) -> str:
    return sha[:7]


def _is_cert_error(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLCertVerificationError) or isinstance(exc, ssl.SSLCertVerificationError):
        return True
    text = str(reason).lower()
    return (
        "certificate_verify_failed" in text
        or "certificate verify failed" in text
        or "unable to get issuer certificate" in text
        or "unable to get local issuer certificate" in text
    )


def _is_tls_error(exc: BaseException) -> bool:
    if _is_cert_error(exc):
        return True
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError) or isinstance(exc, ssl.SSLError):
        return True
    text = f"{reason} {exc}".lower()
    return any(token in text for token in (
        "certificate", "ssl", "tls", "schannel", "issuer", "sec_e_",
    ))


def _network_error_message(prefix: str, exc: BaseException) -> str:
    if _is_tls_error(exc):
        return (
            f"{prefix}: Sichere HTTPS-Verbindung fehlgeschlagen (TLS-Zertifikats- und "
            f"Hostnamenprüfung). {MANUAL_DOWNLOAD_HINT} Details: {exc}"
        )
    return (
        f"{prefix}: {exc}. Bitte Internetverbindung prüfen oder das Release-ZIP manuell "
        f"von GitHub Releases herunterladen: {RELEASES_URL}"
    )


def _ssl_context() -> ssl.SSLContext:
    """Windows/system trust store plus bundled Mozilla CA bundle; verification always on."""
    context = ssl.create_default_context()
    if CACERT_FILE.is_file():
        try:
            context.load_verify_locations(cafile=str(CACERT_FILE))
        except (OSError, ssl.SSLError) as exc:
            raise UpdateError(
                f"Mitgeliefertes CA-Bundle konnte nicht geladen werden ({CACERT_FILE}): {exc}. "
                + MANUAL_DOWNLOAD_HINT
            ) from exc
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise UpdateError(
            "TLS-Zertifikats- und Hostnamenprüfung sind nicht aktiv; es wird nichts geladen. "
            + MANUAL_DOWNLOAD_HINT
        )
    return context


def _require_https(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.netloc:
        raise UpdateError(
            f"Unsichere URL abgelehnt (nur HTTPS erlaubt): {url!r}. {MANUAL_DOWNLOAD_HINT}"
        )


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTPS redirects only, never downgrade to HTTP or another scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if urllib.parse.urlsplit(target).scheme.lower() != "https":
            raise UpdateError(
                f"Weiterleitung auf eine unsichere Adresse wurde blockiert (nur HTTPS erlaubt): {target}"
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


def _urlopen_https(request: urllib.request.Request, timeout: float, context: ssl.SSLContext):
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _HttpsOnlyRedirectHandler(),
    )
    return opener.open(request, timeout=timeout)


def _find_curl() -> str | None:
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        system_curl = Path(system_root) / "System32" / "curl.exe"
        if system_curl.is_file():
            return str(system_curl)
    return shutil.which("curl.exe") or shutil.which("curl")


def _curl_fetch(request: urllib.request.Request, timeout: float, *, download: bool = False) -> bytes:
    """Fallback via Windows/system curl with verified TLS and HTTPS-only redirects.

    API requests keep the total ``timeout``. File downloads use a stall timeout
    (``--speed-limit``/``--speed-time``) instead of aborting every slow transfer at the
    connect timeout, plus a generous absolute ``DOWNLOAD_MAX_TIME`` cap.
    """
    _require_https(request.full_url)
    curl = _find_curl()
    if not curl:
        raise OSError("curl nicht gefunden")
    header_args: list[str] = []
    for key, value in request.header_items():
        if key.lower() == "host":
            continue
        header_args.extend(["-H", f"{key}: {value}"])
    total_time = DOWNLOAD_MAX_TIME if download else float(timeout)
    args = [
        curl, "-q", "-sS", "-L", "-f",
        "--proto", "=https",
        "--proto-redir", "=https",
        "--connect-timeout", str(max(1, min(15, int(timeout)))),
    ]
    if download:
        args += [
            "--speed-limit", str(max(1, int(DOWNLOAD_STALL_MIN_SPEED))),
            "--speed-time", str(max(1, int(timeout))),
        ]
    args += ["--max-time", str(max(1, int(total_time)))]
    args += header_args + [request.full_url]
    try:
        proc = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=total_time + 5.0,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(str(exc)) from exc
    if proc.returncode == 0:
        return proc.stdout
    message = proc.stderr.decode("utf-8", "replace").strip() or f"curl Exit-Code {proc.returncode}"
    raise OSError(message)


def _open_url(request: urllib.request.Request, timeout: float, *, download: bool = False):
    """HTTPS-only fetch with TLS verification, Windows curl fallback and no insecure retry."""
    _require_https(request.full_url)
    last: BaseException | None = None
    for attempt in range(3):
        try:
            return _urlopen_https(request, timeout, _ssl_context())
        except UpdateError:
            raise
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            if _is_tls_error(exc):
                try:
                    if download:
                        return io.BytesIO(_curl_fetch(request, timeout, download=True))
                    return io.BytesIO(_curl_fetch(request, timeout))
                except OSError as curl_exc:
                    raise UpdateError(
                        "Sichere HTTPS-Verbindung fehlgeschlagen (TLS-Zertifikats- und "
                        f"Hostnamenprüfung). Details: {exc}; curl: {curl_exc}. "
                        + MANUAL_DOWNLOAD_HINT
                    ) from curl_exc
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
    except (OSError, ValueError) as exc:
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
    except UpdateError as exc:
        raise UpdateError(f"GitHub-Abfrage fehlgeschlagen: {exc}") from exc
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub-Abfrage fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise UpdateError(_network_error_message("GitHub-Abfrage fehlgeschlagen", exc)) from exc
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
    if not isinstance(sha, str) or not _SHA_RE.match(sha.strip()):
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
    except UpdateError as exc:
        raise UpdateError(f"GitHub-Vergleich fehlgeschlagen: {exc}") from exc
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(
                f"Vergleich fehlgeschlagen: Commit {base[:7]} ist auf GitHub nicht bekannt. "
                f"Bitte das aktuelle Release-ZIP manuell von GitHub Releases herunterladen: {RELEASES_URL}"
            ) from exc
        raise UpdateError(f"GitHub-Vergleich fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise UpdateError(_network_error_message("GitHub-Vergleich fehlgeschlagen", exc)) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpdateError("GitHub-Antwort konnte nicht gelesen werden (ungültiges JSON).") from exc

    try:
        status = str(payload["status"])
        ahead_by = int(payload.get("ahead_by", 0))
        behind_by = int(payload.get("behind_by", 0))
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateError("Unerwartete Antwort von GitHub (Vergleichsdaten fehlen).") from exc
    if status not in ("ahead", "behind", "diverged", "identical"):
        raise UpdateError(f"Unerwarteter Vergleichsstatus von GitHub: {status!r}")
    raw_files = payload.get("files")
    if raw_files is None and status == "identical":
        raw_files = []
    if not isinstance(raw_files, list):
        raise UpdateError(
            "Unerwartete Antwort von GitHub (Dateiliste im Vergleich fehlt oder ist ungültig). "
            "Es wurde nichts aktualisiert."
        )
    if len(raw_files) >= 300:
        raise UpdateError(
            "Der Vergleich umfasst 300 oder mehr geänderte Dateien; GitHub liefert höchstens 300 "
            f"Einträge, das Update wäre unvollständig. Bitte das aktuelle Release-ZIP manuell von "
            f"GitHub Releases herunterladen: {RELEASES_URL}"
        )
    files: list[dict] = []
    for item in raw_files:
        if not isinstance(item, dict) or not isinstance(item.get("filename"), str) or not item["filename"]:
            raise UpdateError(
                "Unerwartete Antwort von GitHub (ungültiger Dateieintrag im Vergleich). "
                "Es wurde nichts aktualisiert."
            )
        files.append({
            "filename": item["filename"],
            "status": str(item.get("status") or ""),
            "previous_filename": str(item.get("previous_filename") or ""),
            "sha": str(item.get("sha") or ""),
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


def _git_blob_sha_file(path: Path) -> str:
    """Git-Blob-SHA-1 einer Datei berechnen (wie GitHub sie im Compare-API liefert)."""
    size = path.stat().st_size
    digest = hashlib.sha1()
    digest.update(f"blob {size}\0".encode("ascii"))
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _content_length(response) -> int | None:
    """Content-Length der Antwort, falls vorhanden und gültig; sonst None."""
    value = None
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            value = headers.get("Content-Length")
            if value is None:
                value = headers.get("content-length")
        except (AttributeError, TypeError, ValueError):
            value = None
    if value is None:
        getheader = getattr(response, "getheader", None)
        if callable(getheader):
            try:
                value = getheader("Content-Length")
            except (AttributeError, TypeError, ValueError):
                value = None
    if value is None:
        return None
    try:
        total = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


def download_file(rel: str, sha: str, dest: Path, progress=None) -> None:
    """Eine einzelne Datei des konkreten Ziel-Commits herunterladen (raw.githubusercontent.com)."""
    if not _valid_rel_path(rel):
        raise UpdateError(f"Unsicherer Dateipfad im Update: {rel!r}")
    if not _SHA_RE.match(str(sha or "")):
        raise UpdateError("Kein gültiger Commit-Hash angegeben.")
    url = RAW_URL + urllib.parse.quote(sha, safe="") + "/" + urllib.parse.quote(rel, safe="/")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with _open_url(request, DOWNLOAD_TIMEOUT, download=True) as response, open(dest, "wb") as out:
            total = _content_length(response)
            done = 0
            if progress is not None:
                progress(done, total)
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
    except UpdateError as exc:
        raise UpdateError(f"Download von {rel} fehlgeschlagen: {exc}") from exc
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"Download von {rel} fehlgeschlagen: HTTP {exc.code} {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise UpdateError(_network_error_message(f"Download von {rel} fehlgeschlagen", exc)) from exc


_DEFAULT_DOWNLOAD_FILE = download_file


def apply_file_changes(root: Path, files: list[dict], sha: str, downloader=None, progress=None) -> tuple[int, int, int]:
    """Nur geänderte verwaltete Dateien herunterladen und anwenden.

    Liefert (heruntergeladene Dateien, gelöschte Dateien, geladene Bytes).
    Unveränderte Dateien werden weder geladen noch angefasst; erst nach
    erfolgreichem Download aller Dateien wird etwas ersetzt. Vor jedem Eingriff
    in den Zielbaum werden alle betroffenen Dateien gesichert und bei einem
    Fehler wiederhergestellt.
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

    expected_hashes: dict[str, str] = {}
    for item in files or []:
        filename = str(item.get("filename") or "")
        blob_sha = str(item.get("sha") or "").strip()
        if filename and _SHA_RE.match(blob_sha):
            expected_hashes[filename] = blob_sha.lower()
    missing_hashes = [rel for rel in downloads if rel not in expected_hashes]
    if missing_hashes:
        raise UpdateError(
            "Integritätsprüfung nicht möglich: GitHub hat für folgende Dateien keinen gültigen "
            f"Datei-Hash geliefert: {', '.join(missing_hashes[:5])}. Es wurde nichts installiert. "
            + MANUAL_DOWNLOAD_HINT
        )

    staging: Path | None = None
    backup_dir: Path | None = None
    keep_staging = False
    try:
        cache_dir = root / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f"update-{os.getpid()}-", dir=cache_dir))
        backup_dir = staging / "backup"
        total_bytes = 0
        download_count = len(downloads)
        # Fortschritt nur mit dem echten download_file; injizierte/tests-gemockte Downloader
        # behalten die bisherige 3-Argument-Signatur.
        report_progress = downloader is None and progress is not None and fetch is _DEFAULT_DOWNLOAD_FILE
        for index, rel in enumerate(downloads, start=1):
            dest = staging.joinpath(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            if report_progress:
                def _on_block(done: int, total: int | None, _rel=rel, _index=index) -> None:
                    progress(_index, download_count, _rel, done, total)
                fetch(rel, sha, dest, progress=_on_block)
            else:
                fetch(rel, sha, dest)
            if not dest.is_file():
                raise UpdateError(
                    f"Download von {rel} unvollständig: Datei fehlt im temporären Ordner. "
                    "Es wurde nichts installiert. " + MANUAL_DOWNLOAD_HINT
                )
            actual = _git_blob_sha_file(dest)
            expected = expected_hashes[rel]
            if actual.lower() != expected:
                raise UpdateError(
                    f"Integritätsprüfung fehlgeschlagen für {rel}: erwarteter Git-Hash {expected}, "
                    f"erhalten {actual}. Es wurde nichts installiert. " + MANUAL_DOWNLOAD_HINT
                )
            total_bytes += dest.stat().st_size

        # Alle betroffenen Dateien sichern, bevor der Zielbaum verändert wird.
        marker = root / MARKER_NAME
        marker_existed = marker.is_file()
        backed_up: list[str] = []
        created: list[str] = []
        for rel in removals:
            if rel == "config/config.yaml":
                continue
            target = root.joinpath(*rel.split("/"))
            if target.is_file() or target.is_symlink():
                _backup_file(target, backup_dir.joinpath(*rel.split("/")))
                backed_up.append(rel)
        for rel in downloads:
            target = root.joinpath(*rel.split("/"))
            if rel == "config/config.yaml" and target.exists():
                continue
            if target.is_file() or target.is_symlink():
                _backup_file(target, backup_dir.joinpath(*rel.split("/")))
                backed_up.append(rel)
            else:
                created.append(rel)
        if marker_existed:
            _backup_file(marker, backup_dir / MARKER_NAME)

        try:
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
        except BaseException as exc:
            rollback_errors = _restore_backups(root, backup_dir, backed_up, created, marker_existed)
            if rollback_errors:
                keep_staging = True
                raise UpdateError(
                    f"Update fehlgeschlagen und Wiederherstellung unvollständig: {exc}; "
                    + "; ".join(rollback_errors)
                    + f". Sicherungskopie bleibt liegen: {backup_dir}"
                ) from exc
            raise
        return installed, removed, total_bytes
    except UpdateError:
        raise
    except (OSError, shutil.Error, http.client.HTTPException) as exc:
        raise UpdateError(f"Update fehlgeschlagen: {exc}") from exc
    finally:
        if staging is not None and not keep_staging:
            shutil.rmtree(staging, ignore_errors=True)


def _backup_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _same_content(left: Path, right: Path) -> bool:
    try:
        if not left.is_file() or not right.is_file():
            return False
        if left.stat().st_size != right.stat().st_size:
            return False
        return filecmp.cmp(left, right, shallow=False)
    except OSError:
        return False


def _restore_backups(root: Path, backup_dir: Path, backed_up: list[str], created: list[str], marker_existed: bool) -> list[str]:
    """Gesicherte Dateien bestmöglich zurückkopieren und neu angelegte Dateien entfernen.

    Liefert eine Liste der Fehler; leer bedeutet vollständige Wiederherstellung.
    Ziele, deren Inhalt bereits der Sicherung entspricht (z. B. nie ersetzte oder
    gesperrte Dateien), werden nicht erneut geschrieben.
    """
    errors: list[str] = []
    for rel in backed_up:
        target = root.joinpath(*rel.split("/"))
        source = backup_dir.joinpath(*rel.split("/"))
        try:
            if _same_content(source, target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            _replace_file(source, target)
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    for rel in created:
        target = root.joinpath(*rel.split("/"))
        try:
            if target.is_file() or target.is_symlink():
                target.unlink()
        except OSError as exc:
            errors.append(f"{rel}: {exc}")
    marker = root / MARKER_NAME
    try:
        if marker_existed:
            source = backup_dir / MARKER_NAME
            if not _same_content(source, marker):
                _replace_file(source, marker)
        else:
            marker.unlink(missing_ok=True)
    except OSError as exc:
        errors.append(f"{MARKER_NAME}: {exc}")
    return errors


def _is_managed(rel: str) -> bool:
    return rel.startswith(MANAGED_PREFIXES) or rel in MANAGED_FILES


def _is_cache_file(rel: str) -> bool:
    parts = rel.split("/")
    return "__pycache__" in parts or ".pytest_cache" in parts or rel.endswith((".pyc", ".pyo", ".part"))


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


def _fmt_kb(num_bytes: int) -> str:
    return f"{num_bytes / 1024:.1f} KB"


class _ConsoleProgress:
    """Download-Fortschritt pro Datei: interaktiv laufende Zeile, sonst eine Zeile je Datei."""

    def __init__(self, stream=None) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.interactive = bool(getattr(self.stream, "isatty", lambda: False)())
        self._line_open = False
        self._width = 0
        self._pending: str | None = None
        self._pending_key: tuple[int, str] | None = None

    @staticmethod
    def _format(index: int, total: int, rel: str, done: int, total_bytes: int | None) -> str:
        line = f"[{index}/{total}] {rel}"
        if total_bytes:
            done = min(done, total_bytes)
            pct = int(done * 100 / total_bytes)
            return f"{line}  {pct} % ({_fmt_kb(done)} / {_fmt_kb(total_bytes)})"
        return f"{line}  {_fmt_kb(done)}"

    def update(self, index: int, total: int, rel: str, done: int, total_bytes: int | None) -> None:
        line = self._format(index, total, rel, done, total_bytes)
        if self.interactive:
            self.stream.write("\r" + line.ljust(self._width))
            self.stream.flush()
            self._width = max(self._width, len(line))
            self._line_open = True
            if total_bytes and done >= total_bytes:
                self._end_line()
            return
        key = (index, rel)
        if self._pending is not None and self._pending_key != key:
            self._flush_pending()
        self._pending = line
        self._pending_key = key
        if total_bytes and done >= total_bytes:
            self._flush_pending()

    def _flush_pending(self) -> None:
        if self._pending is not None:
            self.stream.write(self._pending + "\n")
            self.stream.flush()
            self._pending = None
            self._pending_key = None

    def _end_line(self) -> None:
        if self._line_open:
            self.stream.write("\n")
            self.stream.flush()
            self._line_open = False
            self._width = 0

    def close(self) -> None:
        if self.interactive:
            self._end_line()
        else:
            self._flush_pending()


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
        print(f"Bitte einmalig das aktuelle Release-ZIP manuell von GitHub Releases herunterladen: {RELEASES_URL}")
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

    lock = InstanceLock(lock_path(ROOT))
    if not lock.acquire():
        print("[RealTTS-Update] Bitte RealTTS zuerst beenden, bevor das Update installiert wird.")
        print("Es wurden keine Dateien verändert.")
        return 1
    progress = _ConsoleProgress()
    try:
        installed, removed, total_bytes = apply_file_changes(
            ROOT, comparison["files"], sha, progress=progress.update,
        )
    except UpdateError as exc:
        print(f"[RealTTS-Update] Fehler: {exc}")
        return 1
    finally:
        progress.close()
        lock.release()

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
