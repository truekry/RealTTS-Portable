"""Real network download check (needs internet + Hugging Face access).

Downloads/verifies the two Piper voices through ModelManager exactly like the GUI does:
cancel halfway, resume from the partial file, complete, SHA-256 verification.
Run inside the portable folder: python tests/network_download_check.py
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from model_manager.manager import DownloadCancelled, ModelManager  # noqa: E402

MODEL_DE = "piper-de-kerstin-medium"
MODEL_EN = "piper-en-us-kristin"
FAILURES: list[str] = []


def check(ok: bool, message: str) -> None:
    print(("  OK   " if ok else "  FAIL ") + message, flush=True)
    if not ok:
        FAILURES.append(message)


def main() -> int:
    manager = ModelManager()
    manager.delete(MODEL_DE)
    manager.delete(MODEL_EN)

    print("[1] Download Kerstin starten, nach ~3 MB abbrechen", flush=True)
    cancel = threading.Event()

    def cancel_after_some(done: int, total: int, label: str) -> None:
        if done >= 3_000_000:
            cancel.set()

    started = time.perf_counter()
    try:
        manager.download(MODEL_DE, progress=cancel_after_some, cancel=cancel)
        check(False, "Abbruch wurde nicht ausgelöst (Download war schneller als 3 MB?)")
    except DownloadCancelled:
        check(True, "Download abgebrochen (DownloadCancelled)")
    part = manager.part_file(manager.get(MODEL_DE)["files"][0]["path"])
    status = manager.status(MODEL_DE)
    check(part.is_file() and part.stat().st_size >= 3_000_000, f"Teildatei erhalten: {part.stat().st_size if part.is_file() else 0} Bytes")
    check(not status["installed"] and status["part_files"] == 1, f"Status nach Abbruch: {status}")

    print("[2] Kerstin fortsetzen und abschließen", flush=True)
    resume_started = time.perf_counter()
    progress_calls = []

    def progress(done: int, total: int, label: str) -> None:
        progress_calls.append(done)

    manager.download(MODEL_DE, progress=progress)
    resumed = time.perf_counter() - resume_started
    status = manager.status(MODEL_DE)
    check(status["installed"], f"Kerstin installiert nach Fortsetzen ({resumed:.1f} s)")
    check(not part.exists(), "Teildatei nach Abschluss entfernt")
    ok, messages = manager.verify(MODEL_DE)
    check(ok, f"Integrität Kerstin: {'; '.join(messages)}")

    print("[3] Kristin (Englisch) herunterladen", flush=True)
    started = time.perf_counter()
    manager.download(MODEL_EN, progress=progress)
    elapsed = time.perf_counter() - started
    size_mb = manager.total_bytes(manager.get(MODEL_EN)) / 1024 / 1024
    check(manager.status(MODEL_EN)["installed"], f"Kristin installiert in {elapsed:.1f} s ({size_mb / elapsed:.1f} MB/s)")
    ok, messages = manager.verify(MODEL_EN)
    check(ok, f"Integrität Kristin: {'; '.join(messages)}")

    print("[4] Erneuter Download eines installierten Modells (idempotent, kein Netz nötig)", flush=True)
    manager.download(MODEL_DE)

    print("\n===== ZUSAMMENFASSUNG =====")
    if FAILURES:
        print("FEHLGESCHLAGEN:", *FAILURES, sep="\n  - ")
        return 1
    print("Alle Netzwerk-Downloadprüfungen bestanden.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
