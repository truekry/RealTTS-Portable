"""Background download / verification tasks (one at a time) with plain callbacks."""

from __future__ import annotations

import logging
import threading

from model_manager.manager import DownloadCancelled, DownloadError, ModelManager


class TaskCallbacks:
    """Observer hooks; all are called from the task worker thread."""

    def __init__(self, *, on_progress=None, on_download_finished=None, on_download_failed=None,
                 on_download_cancelled=None, on_verify_finished=None, on_state_changed=None) -> None:
        self.on_progress = on_progress or (lambda model_id, done, total, label: None)
        self.on_download_finished = on_download_finished or (lambda model_id: None)
        self.on_download_failed = on_download_failed or (lambda model_id, message: None)
        self.on_download_cancelled = on_download_cancelled or (lambda model_id: None)
        self.on_verify_finished = on_verify_finished or (lambda model_id, ok, messages: None)
        self.on_state_changed = on_state_changed or (lambda running: None)


class TaskController:
    def __init__(self, manager: ModelManager, callbacks: TaskCallbacks | None = None) -> None:
        self._manager = manager
        self.callbacks = callbacks or TaskCallbacks()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel: threading.Event | None = None
        self._kind: str | None = None
        self._model_id: str | None = None

    # -- state ---------------------------------------------------------------
    def is_running(self, model_id: str | None = None) -> bool:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return False
            return model_id is None or self._model_id == model_id

    def running_kind(self) -> str | None:
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                return self._kind
            return None

    def running_model_id(self) -> str | None:
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                return self._model_id
            return None

    def _start(self, kind: str, model_id: str, target) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            cancel = threading.Event()
            self._cancel = cancel
            self._kind = kind
            self._model_id = model_id
            self._thread = threading.Thread(target=target, args=(model_id, cancel),
                                            name=f"model-{kind}", daemon=True)
            self._thread.start()
        self.callbacks.on_state_changed(True)
        return True

    def _finish(self) -> None:
        with self._lock:
            self._thread = None
            self._cancel = None
            self._kind = None
            self._model_id = None
        self.callbacks.on_state_changed(False)

    # -- download ------------------------------------------------------------
    def start_download(self, model_id: str) -> bool:
        return self._start("download", model_id, self._download_worker)

    def cancel_download(self) -> None:
        with self._lock:
            if self._kind == "download" and self._cancel is not None:
                self._cancel.set()

    def _download_worker(self, model_id: str, cancel: threading.Event) -> None:
        def progress(done: int, total: int, label: str) -> None:
            self.callbacks.on_progress(model_id, int(done), int(total), label)

        outcome, message = "finished", ""
        try:
            self._manager.download(model_id, progress=progress, cancel=cancel)
        except DownloadCancelled:
            outcome = "cancelled"
        except DownloadError as exc:
            outcome, message = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001
            logging.exception("Unerwarteter Downloadfehler")
            outcome, message = "failed", f"Unerwarteter Fehler beim Download: {exc}"
        self._finish()
        if outcome == "finished":
            self.callbacks.on_download_finished(model_id)
        elif outcome == "cancelled":
            self.callbacks.on_download_cancelled(model_id)
        else:
            self.callbacks.on_download_failed(model_id, message)

    # -- verification ----------------------------------------------------------
    def start_verify(self, model_id: str) -> bool:
        return self._start("verify", model_id, self._verify_worker)

    def _verify_worker(self, model_id: str, cancel: threading.Event) -> None:
        try:
            ok, messages = self._manager.verify(model_id, cancel=cancel)
        except Exception as exc:  # noqa: BLE001
            logging.exception("Integritätsprüfung fehlgeschlagen")
            ok, messages = False, [f"Prüfung fehlgeschlagen: {exc}"]
        self._finish()
        self.callbacks.on_verify_finished(model_id, ok, messages)
