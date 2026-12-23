"""Catalog, resumable downloads (HTTP Range), SHA-256 verification and deletion."""

from __future__ import annotations

import hashlib
import http.client
import logging
import os
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from core.paths import CATALOG_FILE, MODELS_DIR, ROOT, resolve_relative
from core.util import format_bytes
from .catalog import load_catalog

ProgressCallback = Callable[[int, int, str], None]

_HASH_CHUNK = 1024 * 1024
_NET_CHUNK = 128 * 1024
_MIN_FREE_MARGIN = 16 * 1024 * 1024
_MAX_ATTEMPTS = 4
_SOCKET_TIMEOUT = 20.0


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
    def _file_size(path: Path) -> int | None:
        try:
            return path.stat().st_size if path.is_file() else None
        except OSError:
            return None

    @classmethod
    def part_file(cls, relative_path: str) -> Path:
        return cls._part_path(resolve_relative(relative_path))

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
        stale: list[Path] = []
        needed = 0
        report(0, total, "Prüfsumme vorhandener Dateien prüfen …")
        hashed_bytes = 0
        for index, entry in enumerate(model["files"]):
            dest = resolve_relative(entry["path"])
            size = int(entry["size"])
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
            dest.parent.mkdir(parents=True, exist_ok=True)
            if index in already_valid:
                try:
                    part.unlink(missing_ok=True)
                except OSError as exc:
                    logging.debug("Veraltete Teildatei %s konnte nicht entfernt werden: %s", part.name, exc)
                base += size
                report(base, total, f"{dest.name} ist bereits vorhanden und geprüft")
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
            headers = {"User-Agent": "RealTTS-Portable/1.4", "Accept-Encoding": "identity"}
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"
            try:
                response = urlopen(Request(url, headers=headers), timeout=_SOCKET_TIMEOUT)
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
