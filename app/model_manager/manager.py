"""Catalog, resumable downloads (HTTP Range), SHA-256 verification and deletion."""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import shutil
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from core.paths import APP_DIR, CATALOG_FILE, MODELS_DIR, ROOT, resolve_relative
from core.util import format_bytes, is_link_path
from .catalog import load_catalog

ProgressCallback = Callable[[int, int, str], None]

CACERT_FILE = APP_DIR / "cacert.pem"
_HASH_CHUNK = 1024 * 1024
_NET_CHUNK = 128 * 1024
_MIN_FREE_MARGIN = 16 * 1024 * 1024
_MAX_ATTEMPTS = 4
_SOCKET_TIMEOUT = 20.0


def _ssl_context() -> ssl.SSLContext:
    """Windows trust store plus bundled Mozilla CA bundle; verification always on."""
    context = ssl.create_default_context()
    if CACERT_FILE.is_file():
        try:
            context.load_verify_locations(cafile=str(CACERT_FILE))
        except (OSError, ssl.SSLError) as exc:
            raise DownloadError(
                f"Mitgeliefertes CA-Bundle konnte nicht geladen werden ({CACERT_FILE}): {exc}."
            ) from exc
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise DownloadError(
            "TLS-Zertifikats- und Hostnamenprüfung sind nicht aktiv; es wird nichts geladen."
        )
    return context


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTPS redirects only, never downgrade to HTTP or another scheme."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if urllib.parse.urlsplit(target).scheme.lower() != "https":
            raise DownloadError(
                f"Weiterleitung auf eine unsichere Adresse wurde blockiert (nur HTTPS erlaubt): {target}"
            )
        return super().redirect_request(req, fp, code, msg, headers, target)


def _urlopen_https(request: urllib.request.Request, timeout: float, context: ssl.SSLContext):
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _HttpsOnlyRedirectHandler(),
    )
    return opener.open(request, timeout=timeout)


def _open_url(request: urllib.request.Request, timeout: float):
    if urllib.parse.urlsplit(request.full_url).scheme.lower() == "https":
        return _urlopen_https(request, timeout, _ssl_context())
    return urlopen(request, timeout=timeout)


class DownloadError(RuntimeError):
    """Download or verification failure with a user-facing German message."""


class DownloadCancelled(Exception):
    """Raised when the user cancels a download (partial file is kept for resume)."""


class _Interrupted(Exception):
    pass


class _Corrupt(Exception):
    pass


class ModelManager:
    def __init__(self, catalog_path: Path = CATALOG_FILE) -> None:
        self._models = load_catalog(catalog_path)
        self._by_id = {model["id"]: model for model in self._models}

    # -- catalog ------------------------------------------------------------
    def models(self) -> list[dict]:
        return list(self._models)

    def has(self, model_id: str) -> bool:
        return model_id in self._by_id

    def get(self, model_id: str) -> dict:
        if model_id not in self._by_id:
            raise KeyError(f"Unbekannte Modell-ID: {model_id!r}")
        return self._by_id[model_id]

    @staticmethod
    def total_bytes(model: dict) -> int:
        return sum(int(entry["size"]) for entry in model.get("files", []))

    @staticmethod
    def _part_path(dest: Path) -> Path:
        return dest.with_name(dest.name + ".part")

    @staticmethod
    def _extract_temp_path(dest: Path) -> Path:
        return dest.with_name(f".{dest.name}.extract.tmp")

    @staticmethod
    def _file_size(path: Path) -> int | None:
        try:
            return path.stat().st_size if path.is_file() else None
        except OSError:
            return None

    @classmethod
    def part_file(cls, relative_path: str) -> Path:
        return cls._part_path(resolve_relative(relative_path))

    @staticmethod
    def _extract_targets(entry: dict) -> list[tuple[dict, Path]]:
        return [(spec, resolve_relative(spec["path"])) for spec in entry.get("extract") or []]

    @classmethod
    def _extracted_complete(cls, entry: dict) -> bool:
        specs = cls._extract_targets(entry)
        return bool(specs) and all(
            cls._file_size(target) == int(spec["size"]) for spec, target in specs
        )

    # -- status / verification ---------------------------------------------
    def status(self, model_id: str) -> dict:
        model = self.get(model_id)
        total = 0
        have = 0
        complete_files = 0
        part_files = 0
        installed = True
        for entry in model["files"]:
            size = int(entry["size"])
            total += size
            dest = resolve_relative(entry["path"])
            specs = entry.get("extract") or []
            if specs:
                targets = self._extract_targets(entry)
                if all(self._file_size(target) == int(spec["size"]) for spec, target in targets):
                    have += size
                    complete_files += 1
                    continue
                installed = False
                archive_part = self._part_path(dest)
                part_size = self._file_size(archive_part)
                progress = 0
                if part_size is not None:
                    if part_size <= size:
                        progress = max(progress, part_size)
                    part_files += 1
                archive_size = self._file_size(dest)
                if archive_size is not None and archive_size <= size:
                    progress = max(progress, archive_size)
                target_bytes = sum(
                    min(int(spec["size"]), self._file_size(target) or 0)
                    for spec, target in targets
                )
                progress = max(progress, min(size, target_bytes))
                have += progress
                continue
            part = self._part_path(dest)
            if self._file_size(dest) == size:
                have += size
                complete_files += 1
            else:
                installed = False
                part_size = self._file_size(part)
                if part_size is not None:
                    if part_size <= size:
                        have += part_size
                    part_files += 1
        return {
            "installed": installed,
            "have": have,
            "total": total,
            "complete_files": complete_files,
            "part_files": part_files,
            "file_count": len(model["files"]),
        }

    def verify(self, model_id: str, cancel: threading.Event | None = None) -> tuple[bool, list[str]]:
        model = self.get(model_id)
        cancel = cancel or threading.Event()
        ok = True
        messages: list[str] = []
        for entry in model["files"]:
            self._check_cancel(cancel)
            specs = entry.get("extract") or []
            if specs:
                for spec, dest in self._extract_targets(entry):
                    self._check_cancel(cancel)
                    name = dest.name
                    if not dest.is_file():
                        ok = False
                        messages.append(f"{name}: Datei fehlt")
                        continue
                    actual_size = dest.stat().st_size
                    expected_size = int(spec["size"])
                    if actual_size != expected_size:
                        ok = False
                        messages.append(
                            f"{name}: falsche Größe ({format_bytes(actual_size)} statt {format_bytes(expected_size)})"
                        )
                        continue
                    digest = self._sha256(dest, cancel)
                    if digest != str(spec["sha256"]).lower():
                        ok = False
                        messages.append(f"{name}: SHA-256 stimmt nicht (Datei beschädigt)")
                    else:
                        messages.append(f"{name}: OK")
                continue
            dest = resolve_relative(entry["path"])
            name = dest.name
            if not dest.is_file():
                ok = False
                messages.append(f"{name}: Datei fehlt")
                continue
            actual_size = dest.stat().st_size
            expected_size = int(entry["size"])
            if actual_size != expected_size:
                ok = False
                messages.append(f"{name}: falsche Größe ({format_bytes(actual_size)} statt {format_bytes(expected_size)})")
                continue
            digest = self._sha256(dest, cancel)
            if digest != str(entry["sha256"]).lower():
                ok = False
                messages.append(f"{name}: SHA-256 stimmt nicht (Datei beschädigt)")
            else:
                messages.append(f"{name}: OK")
        return ok, messages

    def _model_in_use(self, model: dict, deleted_paths: set[str]) -> bool:
        """True if the model is installed or has its own partial download on disk."""
        files = model.get("files", [])
        if not files:
            return False
        states = []
        for entry in files:
            dest = resolve_relative(entry["path"])
            complete = self._file_size(dest) == int(entry["size"])
            partial = self._file_size(self._part_path(dest)) is not None
            states.append((entry, complete, partial))
        if all(complete for _entry, complete, _partial in states):
            return True
        for entry, complete, partial in states:
            if partial:
                return True
            if complete and entry["path"] not in deleted_paths:
                return True
        return False

    def delete(self, model_id: str) -> None:
        model = self.get(model_id)
        deleted_paths = {entry["path"] for entry in model["files"]}
        # Files shared with another model that still needs them (installed or partially
        # downloaded, e.g. the Qwen tokenizer) must stay, also after a restart.
        shared_paths: set[str] = set()
        for other in self._models:
            if other["id"] == model_id or not self._model_in_use(other, deleted_paths):
                continue
            for entry in other.get("files", []):
                if entry["path"] in deleted_paths:
                    shared_paths.add(entry["path"])
        for entry in model["files"]:
            dest = resolve_relative(entry["path"])
            if entry["path"] in shared_paths:
                continue
            self._part_path(dest).unlink(missing_ok=True)
            dest.unlink(missing_ok=True)
            for _spec, target in self._extract_targets(entry):
                self._extract_temp_path(target).unlink(missing_ok=True)
                self._part_path(target).unlink(missing_ok=True)
                target.unlink(missing_ok=True)
            parent = dest.parent
            try:
                while parent != MODELS_DIR and MODELS_DIR in parent.parents and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            except OSError:
                pass
        logging.info("Modell %s gelöscht", model_id)

    # -- download -----------------------------------------------------------
    def download(
        self,
        model_id: str,
        progress: ProgressCallback | None = None,
        cancel: threading.Event | None = None,
    ) -> None:
        model = self.get(model_id)
        cancel = cancel or threading.Event()
        report = progress or (lambda done, total, label: None)
        total = self.total_bytes(model)

        # Hash existing same-size files up front so corrupt ones are downloaded again.
        # Invalid destination files and oversized partials are removed before the
        # free-space check so their space is actually free during this download.
        already_valid: set[int] = set()
        archive_from_dest: set[int] = set()
        stale: list[Path] = []
        needed = 0
        report(0, total, "Prüfsumme vorhandener Dateien prüfen …")
        hashed_bytes = 0
        for index, entry in enumerate(model["files"]):
            dest = resolve_relative(entry["path"])
            size = int(entry["size"])
            specs = entry.get("extract") or []
            if specs:
                targets = self._extract_targets(entry)
                for _spec, target in targets:
                    temp = self._extract_temp_path(target)
                    if self._file_size(temp) is not None:
                        stale.append(temp)
                all_valid = True
                for spec, target in targets:
                    if self._file_size(target) != int(spec["size"]):
                        all_valid = False
                        break

                    def on_target_hash(count: int, _name: str = target.name) -> None:
                        nonlocal hashed_bytes
                        hashed_bytes += count
                        report(hashed_bytes, total, f"Prüfsumme vorhandener Dateien prüfen: {_name}")

                    try:
                        digest = self._sha256(target, cancel, on_read=on_target_hash)
                    except OSError:
                        all_valid = False
                        break
                    if digest != str(spec["sha256"]).lower():
                        all_valid = False
                        break
                if all_valid:
                    already_valid.add(index)
                    for leftover in (dest, self._part_path(dest)):
                        if self._file_size(leftover) is not None:
                            stale.append(leftover)
                    continue
                for _spec, target in targets:
                    if self._file_size(target) is not None:
                        stale.append(target)
                dest_size = self._file_size(dest)
                if dest_size == size:
                    def on_archive_hash(count: int, _name: str = dest.name) -> None:
                        nonlocal hashed_bytes
                        hashed_bytes += count
                        report(hashed_bytes, total, f"Prüfsumme vorhandener Dateien prüfen: {_name}")

                    if self._sha256(dest, cancel, on_read=on_archive_hash) == str(entry["sha256"]).lower():
                        archive_from_dest.add(index)
                        if self._file_size(self._part_path(dest)) is not None:
                            stale.append(self._part_path(dest))
                        continue
                if dest_size is not None:
                    stale.append(dest)
                part = self._part_path(dest)
                part_size = self._file_size(part)
                if part_size is not None and part_size > size:
                    stale.append(part)
                    part_size = None
                have = part_size if part_size is not None else 0
                needed += size - have
                continue
            dest_size = self._file_size(dest)
            if dest_size == size:
                def on_hash_read(count: int, _name: str = dest.name) -> None:
                    nonlocal hashed_bytes
                    hashed_bytes += count
                    report(hashed_bytes, total, f"Prüfsumme vorhandener Dateien prüfen: {_name}")

                if self._sha256(dest, cancel, on_read=on_hash_read) == str(entry["sha256"]).lower():
                    already_valid.add(index)
                    continue
            if dest_size is not None:
                stale.append(dest)
            part = self._part_path(dest)
            part_size = self._file_size(part)
            if part_size is not None and part_size > size:
                stale.append(part)
                part_size = None
            have = part_size if part_size is not None else 0
            needed += size - have
        self._check_cancel(cancel)
        for path in stale:
            path.unlink(missing_ok=True)
        free = shutil.disk_usage(ROOT).free
        required = needed + _MIN_FREE_MARGIN
        if free < required:
            raise DownloadError(
                f"Nicht genügend Speicherplatz für „{model['name']}“: benötigt werden noch "
                f"{format_bytes(max(0, required))} (inkl. Reserve), frei sind "
                f"{format_bytes(free)} auf dem Laufwerk von RealTTS Portable."
            )

        base = 0
        for index, entry in enumerate(model["files"]):
            self._check_cancel(cancel)
            size = int(entry["size"])
            dest = resolve_relative(entry["path"])
            part = self._part_path(dest)
            specs = entry.get("extract") or []
            dest.parent.mkdir(parents=True, exist_ok=True)
            if index in already_valid:
                try:
                    part.unlink(missing_ok=True)
                except OSError as exc:
                    logging.debug("Veraltete Teildatei %s konnte nicht entfernt werden: %s", part.name, exc)
                base += size
                label = (
                    f"{dest.name} ist bereits entpackt und geprüft" if specs
                    else f"{dest.name} ist bereits vorhanden und geprüft"
                )
                report(base, total, label)
                continue
            if specs:
                if index in archive_from_dest:
                    source = dest
                    report(base, total, f"Archiv {dest.name} wird entpackt …")
                else:
                    if dest.is_file():
                        dest.unlink()
                    self._download_file(entry, part, base, total, report, cancel)
                    report(base + size, total, f"Prüfsumme prüfen: {dest.name}")
                    digest = self._sha256(part, cancel)
                    if digest != str(entry["sha256"]).lower():
                        try:
                            part.unlink(missing_ok=True)
                            removed_note = " und wurde entfernt"
                        except OSError as cleanup_exc:
                            logging.warning(
                                "Beschädigte Teildatei %s konnte nicht entfernt werden: %s",
                                part.name, cleanup_exc,
                            )
                            removed_note = ""
                        raise DownloadError(
                            f"Integritätsprüfung fehlgeschlagen für {dest.name}: Die heruntergeladene Datei "
                            f"ist beschädigt (SHA-256 stimmt nicht){removed_note}. Bitte erneut herunterladen."
                        )
                    source = part
                try:
                    self._extract_archive(entry, source, cancel, report, base, total)
                except DownloadError:
                    try:
                        source.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                try:
                    source.unlink(missing_ok=True)
                except OSError as exc:
                    logging.warning("Archivdatei %s konnte nicht entfernt werden: %s", source.name, exc)
                base += size
                report(base, total, f"{dest.name} entpackt und geprüft")
                continue
            if dest.is_file():
                dest.unlink()
            self._download_file(entry, part, base, total, report, cancel)
            report(base + size, total, f"Prüfsumme prüfen: {dest.name}")
            digest = self._sha256(part, cancel)
            if digest != str(entry["sha256"]).lower():
                try:
                    part.unlink(missing_ok=True)
                    removed_note = " und wurde entfernt"
                except OSError as cleanup_exc:
                    logging.warning(
                        "Beschädigte Teildatei %s konnte nicht entfernt werden: %s", part.name, cleanup_exc
                    )
                    removed_note = ""
                raise DownloadError(
                    f"Integritätsprüfung fehlgeschlagen für {dest.name}: Die heruntergeladene Datei "
                    f"ist beschädigt (SHA-256 stimmt nicht){removed_note}. Bitte erneut herunterladen."
                )
            os.replace(part, dest)
            base += size
            report(base, total, f"{dest.name} installiert und geprüft")
        logging.info("Modell %s vollständig heruntergeladen und geprüft", model_id)

    @staticmethod
    def _validate_archive_member(member: str) -> None:
        if (
            not isinstance(member, str) or not member or member.startswith("/")
            or "\\" in member or ":" in member
            or any(part in ("", ".", "..") for part in member.split("/"))
        ):
            raise DownloadError(f"Ungültiger Archiv-Eintrag: {member!r}.")

    def _extract_archive(
        self,
        entry: dict,
        archive_path: Path,
        cancel: threading.Event,
        report: ProgressCallback,
        base: int,
        total: int,
    ) -> None:
        specs = self._extract_targets(entry)
        temps: list[tuple[Path, Path]] = []
        try:
            if is_link_path(archive_path):
                raise DownloadError(f"Archiv {archive_path.name} ist ein Link und wird nicht entpackt.")
            try:
                archive = zipfile.ZipFile(archive_path, "r")
            except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
                raise DownloadError(
                    f"Archiv {archive_path.name} konnte nicht gelesen werden: {exc}"
                ) from None
            with archive:
                infos = {info.filename: info for info in archive.infolist()}
                for spec, dest in specs:
                    self._check_cancel(cancel)
                    member = str(spec["member"])
                    self._validate_archive_member(member)
                    info = infos.get(member)
                    if info is None or info.is_dir():
                        raise DownloadError(
                            f"Archiv {archive_path.name} enthält die Datei {member} nicht."
                        )
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        raise DownloadError(
                            f"Archiv {archive_path.name}: {member} ist ein Link und wird nicht entpackt."
                        )
                    if is_link_path(dest):
                        raise DownloadError(f"Zielpfad {dest.name} ist ein Link und wird nicht überschrieben.")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    temp = self._extract_temp_path(dest)
                    if is_link_path(temp):
                        raise DownloadError(f"Temporäre Datei {temp.name} ist ein Link.")
                    temps.append((temp, dest))
                    expected = int(spec["size"])
                    written = 0
                    digest = hashlib.sha256()
                    try:
                        with archive.open(info, "r") as source, open(temp, "wb") as out:
                            while True:
                                self._check_cancel(cancel)
                                chunk = source.read(_HASH_CHUNK)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > expected:
                                    raise DownloadError(
                                        f"Archiv {archive_path.name}: {member} ist größer als erwartet."
                                    )
                                digest.update(chunk)
                                out.write(chunk)
                    except DownloadError:
                        raise
                    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                        raise DownloadError(
                            f"Archiv {archive_path.name} konnte nicht entpackt werden: {exc}"
                        ) from None
                    if written != expected:
                        raise DownloadError(
                            f"Archiv {archive_path.name}: {dest.name} hat eine unerwartete Größe."
                        )
                    if digest.hexdigest() != str(spec["sha256"]).lower():
                        raise DownloadError(
                            f"Entpackte Datei {dest.name} ist beschädigt (SHA-256 stimmt nicht)."
                        )
                    report(base + int(entry["size"]), total, f"Entpackt und geprüft: {dest.name}")
            self._check_cancel(cancel)
            for temp, dest in temps:
                try:
                    os.replace(temp, dest)
                except OSError as exc:
                    raise DownloadError(
                        f"Entpackte Datei {dest.name} konnte nicht veröffentlicht werden: {exc}"
                    ) from None
            temps.clear()
        finally:
            for temp, _dest in temps:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _download_file(
        self,
        entry: dict,
        part: Path,
        base: int,
        total: int,
        report: ProgressCallback,
        cancel: threading.Event,
    ) -> None:
        size = int(entry["size"])
        url = str(entry["url"])
        name = part.name[:-5] if part.name.endswith(".part") else part.name
        attempts = 0
        while True:
            self._check_cancel(cancel)
            part_size = self._file_size(part)
            offset = part_size if part_size is not None else 0
            if offset > size:
                try:
                    part.unlink(missing_ok=True)
                except OSError as exc:
                    raise DownloadError(
                        f"Beschädigte Teildatei {name} konnte nicht entfernt werden: {exc}."
                    ) from exc
                offset = 0
            if offset == size:
                return
            headers = {"User-Agent": "RealTTS-Portable/1.5.1", "Accept-Encoding": "identity"}
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"
            try:
                response = _open_url(Request(url, headers=headers), _SOCKET_TIMEOUT)
            except HTTPError as exc:
                if exc.code == 416 and offset > 0:
                    try:
                        part.unlink(missing_ok=True)
                    except OSError as cleanup_exc:
                        raise DownloadError(
                            f"Beschädigte Teildatei {name} konnte nicht entfernt werden: {cleanup_exc}."
                        ) from exc
                    continue
                attempts += 1
                if attempts >= _MAX_ATTEMPTS or exc.code in (401, 403, 404, 410):
                    raise DownloadError(
                        f"Download von {name} fehlgeschlagen: HTTP {exc.code} {exc.reason} ({url})"
                    ) from exc
                time.sleep(min(2.0, 0.5 * attempts))
                continue
            except (URLError, socket.timeout, OSError) as exc:
                attempts += 1
                if attempts >= _MAX_ATTEMPTS:
                    reason = getattr(exc, "reason", exc)
                    raise DownloadError(
                        f"Netzwerkfehler beim Herunterladen von {name}: {reason}. Bitte Internetverbindung "
                        "prüfen und den Download erneut starten (er wird fortgesetzt)."
                    ) from exc
                time.sleep(min(2.0, 0.5 * attempts))
                continue

            with response:
                status = getattr(response, "status", 200)
                if offset > 0 and status == 206:
                    content_range = response.headers.get("Content-Range", "")
                    try:
                        start = int(content_range.split()[1].split("-")[0])
                    except (IndexError, ValueError):
                        start = offset
                    if start == offset:
                        mode = "ab"
                    else:
                        mode = "wb"
                        offset = 0
                else:
                    mode = "wb"
                    offset = 0
                try:
                    with open(part, mode) as handle:
                        while True:
                            self._check_cancel(cancel)
                            try:
                                chunk = response.read(_NET_CHUNK)
                            except (socket.timeout, OSError, http.client.IncompleteRead, http.client.HTTPException) as exc:
                                raise _Interrupted(str(getattr(exc, "reason", exc)) or exc.__class__.__name__) from exc
                            if not chunk:
                                break
                            handle.write(chunk)
                            offset += len(chunk)
                            if offset > size:
                                raise _Corrupt(f"Die Datei {name} ist größer als im Katalog angegeben.")
                            report(base + offset, total, f"Lade herunter: {name}")
                except _Interrupted as exc:
                    attempts += 1
                    if attempts >= _MAX_ATTEMPTS:
                        raise DownloadError(
                            f"Download von {name} wurde unterbrochen: {exc}. Bitte erneut starten "
                            "(der Download wird fortgesetzt)."
                        ) from exc
                    time.sleep(min(2.0, 0.5 * attempts))
                    continue
                except _Corrupt as exc:
                    try:
                        part.unlink(missing_ok=True)
                    except OSError as cleanup_exc:
                        logging.warning(
                            "Beschädigte Teildatei %s konnte nicht entfernt werden: %s",
                            part.name, cleanup_exc,
                        )
                    raise DownloadError(f"Downloadfehler: {exc}") from exc
                except (DownloadError, DownloadCancelled):
                    raise
                except OSError as exc:
                    # Keep the partial file: a transient lock or full disk must not discard
                    # resumable progress. The next attempt continues via Range.
                    raise DownloadError(
                        f"Schreibfehler beim Herunterladen von {name}: {exc}. Möglicherweise ist der "
                        "Datenträger voll oder nicht beschreibbar. Die Teildatei bleibt für eine "
                        "spätere Fortsetzung erhalten."
                    ) from exc

            if offset == size:
                return
            attempts += 1
            if attempts >= _MAX_ATTEMPTS:
                raise DownloadError(
                    f"Download von {name} unvollständig ({format_bytes(offset)} von {format_bytes(size)}). "
                    "Bitte erneut starten; der Download wird fortgesetzt."
                )
            time.sleep(min(2.0, 0.5 * attempts))

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _check_cancel(cancel: threading.Event) -> None:
        if cancel.is_set():
            raise DownloadCancelled()

    @staticmethod
    def _sha256(path: Path, cancel: threading.Event, on_read: Callable[[int], None] | None = None) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while True:
                ModelManager._check_cancel(cancel)
                block = handle.read(_HASH_CHUNK)
                if not block:
                    break
                digest.update(block)
                if on_read is not None:
                    on_read(len(block))
        return digest.hexdigest()
