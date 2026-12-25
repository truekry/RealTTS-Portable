"""Background download / verification tasks (one at a time) with plain callbacks."""

from __future__ import annotations

import logging
import threading

from model_manager.manager import DownloadCancelled, DownloadError, ModelManager

from .thermal import ThermalCancelled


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
    def __init__(self, manager: ModelManager, callbacks: TaskCallbacks | None = None, *,
                 thermal=None) -> None:
        self._manager = manager
        self.callbacks = callbacks or TaskCallbacks()
        self._thermal = thermal
        self._lock = threading.Lock()
        self._notify_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._cancel: threading.Event | None = None
        self._kind: str | None = None
        self._active = False
        self._generation = 0

    # -- state ---------------------------------------------------------------
    def running_kind(self) -> str | None:
        with self._lock:
            if self._active:
                return self._kind
            return None

    def _start(self, kind: str, model_id: str, target) -> bool:
        # Hold the notification lock across the whole transition so True is delivered
        # before the worker can run and no later task can overtake a pending False.
        with self._notify_lock:
            with self._lock:
                if self._active:
                    return False
                cancel = threading.Event()
                self._generation += 1
                generation = self._generation
                self._cancel = cancel
                self._kind = kind
                self._active = True
                thread = threading.Thread(
                    target=self._run_worker,
                    args=(generation, target, model_id, cancel),
                    name=f"model-{kind}", daemon=True,
                )
                self._thread = thread
            self.callbacks.on_state_changed(True)
            try:
                thread.start()
            except Exception:  # noqa: BLE001
                logging.exception("Task-Thread konnte nicht gestartet werden")
                self._clear_state(generation)
                self.callbacks.on_state_changed(False)
                return False
        return True

    def _run_worker(self, generation: int, target, model_id: str, cancel: threading.Event) -> None:
        try:
            target(model_id, cancel)
        finally:
            self._finish(generation)

    def _clear_state(self, generation: int) -> bool:
        with self._lock:
            if self._generation != generation or not self._active:
                return False
            self._thread = None
            self._cancel = None
            self._kind = None
            self._active = False
            return True

    def _finish(self, generation: int) -> None:
        # A newer task cannot have started while _active is True; clearing and notifying
        # under the notification lock keeps stale finishes from following a newer True.
        with self._notify_lock:
            if not self._clear_state(generation):
                return
            self.callbacks.on_state_changed(False)

    # -- download ------------------------------------------------------------
    def start_download(self, model_id: str) -> bool:
        return self._start("download", model_id, self._download_worker)

    def cancel_download(self) -> None:
        with self._lock:
            if self._kind == "download" and self._cancel is not None:
                self._cancel.set()

    def _thermal_ready(self, cancel: threading.Event) -> bool:
        if self._thermal is None:
            return not cancel.is_set()
        try:
            self._thermal.checkpoint(gpu_ids=(), cancelled=cancel.is_set)
            return True
        except ThermalCancelled:
            return False

    def _download_worker(self, model_id: str, cancel: threading.Event) -> None:
        def progress(done: int, total: int, label: str) -> None:
            self.callbacks.on_progress(model_id, int(done), int(total), label)

        outcome, message = "finished", ""
        if not self._thermal_ready(cancel):
            self.callbacks.on_download_cancelled(model_id)
            return
        try:
            self._manager.download(model_id, progress=progress, cancel=cancel)
        except DownloadCancelled:
            outcome = "cancelled"
        except DownloadError as exc:
            outcome, message = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001
            logging.exception("Unerwarteter Downloadfehler")
            outcome, message = "failed", f"Unerwarteter Fehler beim Download: {exc}"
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
        if not self._thermal_ready(cancel):
            self.callbacks.on_verify_finished(model_id, False, ["Integritätsprüfung abgebrochen."])
            return
        try:
            ok, messages = self._manager.verify(model_id, cancel=cancel)
        except Exception as exc:  # noqa: BLE001
            logging.exception("Integritätsprüfung fehlgeschlagen")
            ok, messages = False, [f"Prüfung fehlgeschlagen: {exc}"]
        self.callbacks.on_verify_finished(model_id, ok, messages)
