"""Synthesis worker for browser playback (no host audio output).

The worker synthesizes PCM chunks on the server and exposes them through an AudioFeed that
the browser pulls via /api/audio/next (long-poll). Audio is played on the client PC in the
browser (Web Audio API); the worker waits for the client's /api/audio/finished before
reporting completion, so pause/volume/tempo/stop stay in sync with what the user hears.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import secrets
import threading
import time
from collections import deque
from contextlib import nullcontext
from types import MappingProxyType

from engines.registry import create_engine
from . import chapter_store, pacing, performance, prepared_files, pronunciation, segmentation
from . import generation as generation_options
from .audio import OUTPUT_RATE, ChunkProcessor
from .paths import LOGS_DIR, METRICS_FILE, ROOT
from .segmentation import split_text_spans
from .util import format_seconds

_SILENCE_CHUNK_BYTES = 48 * 250  # 250 ms of s16le mono at 24 kHz, bounded for backpressure/cancel
_MAX_QUEUED_COMMANDS = 8
_PLAYBACK_KINDS = ("speak", "replay")


class _CommandQueue:
    """Small bounded FIFO for worker commands; never blocks a submitting caller."""

    def __init__(self, maxsize: int = _MAX_QUEUED_COMMANDS) -> None:
        self._maxsize = max(1, int(maxsize))
        self._items: deque = deque()
        self._cond = threading.Condition()

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)

    def has_capacity(self) -> bool:
        with self._cond:
            return len(self._items) < self._maxsize

    def put(self, item, *, force: bool = False) -> bool:
        with self._cond:
            if not force and len(self._items) >= self._maxsize:
                return False
            self._items.append(item)
            self._cond.notify()
            return True

    def would_fit_replacing(self, replaced_kinds) -> bool:
        kinds = tuple(replaced_kinds)
        with self._cond:
            remaining = sum(
                1 for pending in self._items
                if not (pending and pending[0] in kinds)
            )
            return remaining < self._maxsize

    def put_replacing(self, item, replaced_kinds) -> tuple[bool, list]:
        """Atomically drop pending commands of the given kinds, then append."""
        kinds = tuple(replaced_kinds)
        with self._cond:
            removed = [pending for pending in self._items if pending and pending[0] in kinds]
            remaining = len(self._items) - len(removed)
            if remaining >= self._maxsize:
                return False, []
            self._items = deque(
                pending for pending in self._items
                if not (pending and pending[0] in kinds)
            )
            self._items.append(item)
            self._cond.notify()
            return True, removed

    def get(self):
        with self._cond:
            while not self._items:
                self._cond.wait()
            return self._items.popleft()


def _friendly(exc: BaseException) -> str:
    if isinstance(exc, RuntimeError):
        return str(exc).strip() or exc.__class__.__name__
    return f"Unerwarteter Fehler: {exc}"


def _exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name.isascii() and name.isidentifier() else "Exception"


def _log_error(phase: str, exc: BaseException, *, level: int = logging.ERROR) -> None:
    """Log only the safe exception class and phase; never traceback or raw messages."""
    logging.log(level, "Fehler in %s (%s)", phase, _exception_type(exc))


def _record(event: str, utterance_id: str | None = None, **numeric_fields) -> None:
    try:
        if utterance_id is None:
            performance.record(event, **numeric_fields)
        else:
            performance.record(event, utterance_id=utterance_id, **numeric_fields)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never affect playback
        _log_error("performance", exc, level=logging.DEBUG)


def _validate_pauses(value):
    return segmentation.validate_pauses({} if value is None else value)


def _validate_generation(model: dict, value):
    return generation_options.validate_generation(model, value)


def _snapshot_dictionary():
    """Compile the pronunciation dictionary once at submit time; returns (applier, seconds)."""
    started = time.perf_counter()
    try:
        dictionary = pronunciation.compile_dictionary(pronunciation.list_entries())
    except pronunciation.PronunciationError as exc:
        logging.warning("Aussprache-Wörterbuch nicht lesbar (%s)", _exception_type(exc))
        dictionary = pronunciation.compile_dictionary([])
    return dictionary, time.perf_counter() - started


def _queue_wait_seconds(job: dict) -> float:
    queued_at = job.get("queued_at")
    if queued_at is None:
        return 0.0
    try:
        return max(0.0, time.perf_counter() - float(queued_at))
    except (TypeError, ValueError):
        return 0.0


def _pause_for_boundary(boundary: str, pauses) -> int:
    if boundary == "paragraph":
        return int(pauses["paragraph"])
    if boundary == "line":
        return int(pauses["line"])
    if boundary == "sentence":
        return int(pauses["sentence"])
    return 0


_CHAPTER_BACKENDS = frozenset({"cuda", "vulkan", "cpu"})


def _chapter_backend_value(value) -> str:
    """Normalise an adapter backend label; anything unconfirmed is 'unknown'."""
    return value if isinstance(value, str) and value in _CHAPTER_BACKENDS else "unknown"


def _merged_intervals(intervals) -> list[tuple[float, float]]:
    ordered: list[tuple[float, float]] = []
    for item in intervals:
        try:
            lo, hi = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(lo) and math.isfinite(hi) and hi > lo:
            ordered.append((lo, hi))
    ordered.sort()
    merged: list[tuple[float, float]] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def _subtract_intervals(base, remove) -> list[tuple[float, float]]:
    cuts = _merged_intervals(remove)
    result: list[tuple[float, float]] = []
    for lo, hi in _merged_intervals(base):
        cursor = lo
        for cut_lo, cut_hi in cuts:
            if cut_hi <= cursor:
                continue
            if cut_lo >= hi:
                break
            if cut_lo > cursor:
                result.append((cursor, min(cut_lo, hi)))
            cursor = max(cursor, cut_hi)
            if cursor >= hi:
                break
        if cursor < hi:
            result.append((cursor, hi))
    return result


def _covered_seconds(intervals) -> float:
    return sum(hi - lo for lo, hi in _merged_intervals(intervals))


def _production_seconds(start: float, end: float, pauses, feed_blocks, native):
    """Return (production time, native share) for one segment on one monotone clock.

    Controller time excludes user pauses and feed blocking. Native production that
    ran in parallel with a blocked feed.push() is added back as an interval union
    without pauses, so overlap is counted once and pure buffer wait stays excluded.
    """
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        return 0.0, 0.0
    if end <= start:
        return 0.0, 0.0
    controller_time = _subtract_intervals([(start, end)], pauses)
    controller_time = _subtract_intervals(controller_time, feed_blocks)
    native_clipped = [
        (max(lo, start), min(hi, end))
        for lo, hi in _merged_intervals(native)
        if hi > start and lo < end
    ]
    native_active = _subtract_intervals(native_clipped, pauses)
    active = _covered_seconds(controller_time + native_active)
    return active, _covered_seconds(native_active)


class _ChaptersView:
    """Owner-scoped chapter API exposed as ``controller.chapters``."""

    def __init__(self, controller: "PlaybackController") -> None:
        self._controller = controller

    def list(self, owner):
        return self._controller._list_chapters(owner)

    def delete(self, owner, chapter_id) -> None:
        self._controller._delete_chapter(owner, chapter_id)

    def compatible(self, owner, chapter_id, model, voice_id):
        controller = self._controller
        adapter = controller._adapter
        backend = None
        if (adapter is not None
                and hasattr(adapter, "chapter_backend")
                and getattr(adapter, "engine_id", "omnivoice") == "omnivoice"):
            backend = _chapter_backend_value(getattr(adapter, "chapter_backend", "unknown"))
        if backend is None:
            return controller._chapters_store.compatible(owner, chapter_id, model, voice_id)
        return controller._chapters_store.compatible(
            owner, chapter_id, model, voice_id, backend=backend,
        )


class PlaybackCallbacks:
    """Observer hooks; all are called from the playback worker thread."""

    def __init__(self, *, on_state=None, on_status=None, on_error=None, on_model_loaded=None,
                 on_model_load_failed=None, on_metrics=None) -> None:
        self.on_state = on_state or (lambda state: None)
        self.on_status = on_status or (lambda message: None)
        self.on_error = on_error or (lambda message: None)
        self.on_model_loaded = on_model_loaded or (lambda model_id, seconds: None)
        self.on_model_load_failed = on_model_load_failed or (lambda model_id, message: None)
        self.on_metrics = on_metrics or (lambda metrics: None)


class AudioFeed:
    """Bounded queue of 24 kHz PCM chunks for one utterance, consumed by the browser."""

    def __init__(self, utterance_id: str, max_buffer_seconds: float = 30.0,
                 consumer_timeout: float = 30.0, is_paused=None,
                 paused_grace: float | None = 300.0) -> None:
        self.utterance_id = utterance_id
        self.max_buffer_seconds = float(max_buffer_seconds)
        self._consumer_timeout = float(consumer_timeout) if consumer_timeout is not None else None
        self._paused_grace = float(paused_grace) if paused_grace is not None else None
        self._is_paused = is_paused or (lambda: False)
        self._paused_since: float | None = None
        self._cond = threading.Condition()
        self._chunks: deque[tuple[int, bytes, int, dict | None]] = deque()
        self._next_seq = 1
        self._buffered_seconds = 0.0
        self._closed = False
        self._cancelled = False
        self._error = ""
        self._first_fetch_time: float | None = None
        self._last_consumer = time.monotonic()
        self.finished_event = threading.Event()
        self.created = time.perf_counter()

    @property
    def first_fetch_time(self) -> float | None:
        with self._cond:
            return self._first_fetch_time

    @property
    def cancelled(self) -> bool:
        with self._cond:
            return self._cancelled

    @property
    def error(self) -> str:
        with self._cond:
            return self._error

    def buffered_seconds(self) -> float:
        with self._cond:
            return self._buffered_seconds

    def expire_if_abandoned(self) -> bool:
        """Run the consumer/paused grace check even when no push is in progress."""
        with self._cond:
            return self._expire_if_abandoned()

    def _expire_if_abandoned(self) -> bool:
        """Cancel the feed when no client has fetched for too long (also while paused)."""
        if self._consumer_timeout is None:
            return False
        now = time.monotonic()
        if self._is_paused():
            if self._paused_since is None:
                self._paused_since = now
            if self._paused_grace is not None and now - self._paused_since > self._paused_grace:
                return self._cancel_abandoned()
            return False
        if self._paused_since is not None:
            # Unpausing restarts the regular consumer timeout from now.
            self._paused_since = None
            self._last_consumer = now
        if now - self._last_consumer <= self._consumer_timeout:
            return False
        return self._cancel_abandoned()

    def _cancel_abandoned(self) -> bool:
        self._cancelled = True
        if not self._error:
            self._error = "Kein Client hat Audiodaten abgerufen – Wiedergabe wurde beendet."
        self._closed = True
        self._chunks.clear()
        self._buffered_seconds = 0.0
        self._cond.notify_all()
        return True

    def push(self, pcm: bytes, sample_rate: int = OUTPUT_RATE, meta: dict | None = None) -> bool:
        """Queue a chunk; blocks while the client is behind (backpressure). False = cancelled."""
        if not pcm or sample_rate <= 0:
            return True
        duration = len(pcm) / 2.0 / float(sample_rate)
        with self._cond:
            if self._expire_if_abandoned():
                return False
            while (not self._closed and not self._cancelled
                   and self._chunks and self._buffered_seconds >= self.max_buffer_seconds):
                wait = 0.25
                if self._consumer_timeout is not None:
                    now = time.monotonic()
                    if self._is_paused():
                        if self._paused_grace is not None:
                            since = self._paused_since if self._paused_since is not None else now
                            wait = max(0.01, min(wait, self._paused_grace - (now - since)))
                    else:
                        remaining = self._consumer_timeout - (now - self._last_consumer)
                        wait = max(0.01, min(wait, remaining))
                self._cond.wait(wait)
                if self._expire_if_abandoned():
                    return False
            if self._closed or self._cancelled:
                return False
            seq = self._next_seq
            self._next_seq += 1
            self._chunks.append((seq, bytes(pcm), int(sample_rate), meta))
            self._buffered_seconds += duration
            self._cond.notify_all()
            return True

    def close(self, cancelled: bool = False, error: str = "") -> None:
        with self._cond:
            if cancelled:
                self._cancelled = True
            if error and not self._error:
                self._error = str(error)
            self._closed = True
            if self._cancelled or error:
                # Never deliver stale audio after stop or a synthesis error.
                self._chunks.clear()
                self._buffered_seconds = 0.0
            self._cond.notify_all()

    def cancel(self) -> None:
        with self._cond:
            self._cancelled = True
            self._closed = True
            self._chunks.clear()
            self._buffered_seconds = 0.0
            self._cond.notify_all()

    def next_chunk(self, after_seq: int, timeout: float) -> dict:
        """Long-poll for the next chunk with seq > after_seq (or pending/done/stale)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            self._last_consumer = time.monotonic()
            if self._paused_since is not None:
                self._paused_since = self._last_consumer
            while True:
                while self._chunks and self._chunks[0][0] <= after_seq:
                    _, pcm, sr, _meta = self._chunks.popleft()
                    self._buffered_seconds = max(0.0, self._buffered_seconds - len(pcm) / 2.0 / float(sr))
                    self._cond.notify_all()
                if self._chunks:
                    seq, pcm, sr, meta = self._chunks.popleft()
                    self._buffered_seconds = max(0.0, self._buffered_seconds - len(pcm) / 2.0 / float(sr))
                    if self._first_fetch_time is None:
                        self._first_fetch_time = time.perf_counter()
                    self._cond.notify_all()
                    return {"done": False, "pending": False, "stale": False, "seq": seq,
                            "pcm": pcm, "sample_rate": sr, "meta": meta}
                if self._closed:
                    return {"done": True, "pending": False, "stale": False,
                            "cancelled": self._cancelled, "error": self._error}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"done": False, "pending": True, "stale": False}
                self._cond.wait(min(remaining, 0.5))
                self._last_consumer = time.monotonic()
                if self._paused_since is not None:
                    self._paused_since = self._last_consumer


class PlaybackController:
    MAX_BUFFER_SECONDS = 30.0
    CONSUMER_TIMEOUT_SECONDS = 30.0
    # Extra time (beyond the audio duration) the worker waits for the client's "finished"
    # message before assuming the browser tab is gone and ending the utterance.
    CLIENT_FINISH_GRACE_SECONDS = 45.0
    # Maximum time a paused utterance may wait without the client fetching/reporting finished.
    PAUSED_GRACE_SECONDS = 300.0
    UNLOAD_TIMEOUT_SECONDS = 30.0
    METRICS_MAX_BYTES = 2 * 1024 * 1024
    MAX_QUEUED_COMMANDS = _MAX_QUEUED_COMMANDS

    def __init__(self, models: list[dict], callbacks: PlaybackCallbacks | None = None) -> None:
        self._models = {model["id"]: model for model in models}
        self.callbacks = callbacks or PlaybackCallbacks()
        self._commands = _CommandQueue(self.MAX_QUEUED_COMMANDS)
        self._cond = threading.Condition()
        self._cancel = threading.Event()
        self._cancel_lock = threading.Lock()
        self._live_cancels: dict[threading.Event, str] = {}
        self._submit_lock = threading.Lock()
        self._pause_flag = False
        self._pause_since: float | None = None
        self._pause_intervals: list[tuple[float, float]] = []
        self._speed = 1.0
        self._speed_lock = threading.Lock()
        self._feed_lock = threading.Lock()
        self._feed: AudioFeed | None = None
        self._pending_utterance: str | None = None
        self._adapter = None
        self._loaded_model_id: str | None = None
        self._state_lock = threading.Lock()
        self._state = "idle"
        self._chapters_store = chapter_store.ChapterStore()
        self.prepared_files = prepared_files.PreparedFileStore()
        self.chapters = _ChaptersView(self)
        self._prepare_lock = threading.Lock()
        self._prepare_jobs: dict[str, tuple[str, dict]] = {}
        self._chapter_models: dict[str, str] = {}
        self._shutdown_event = threading.Event()
        self._serial_lock = threading.Lock()
        self._latest_serial = 0
        self._session_lock = threading.Lock()
        self._session_uid: str | None = None
        self._session_serial: int | None = None
        self._pacer = None
        self._last_report_seq = -1
        self._pacer_lock = threading.RLock()
        self._thread = threading.Thread(target=self._run, name="tts-worker", daemon=True)
        self._thread.start()

    # -- public, non-blocking API -------------------------------------------------
    def _next_serial(self) -> int:
        with self._serial_lock:
            self._latest_serial += 1
            return self._latest_serial

    def _is_superseded(self, job: dict) -> bool:
        serial = job.get("serial")
        if serial is None:
            return False
        with self._serial_lock:
            return serial != self._latest_serial

    # -- per-job cancellation -----------------------------------------------------------
    def _new_cancel(self, kind: str) -> threading.Event:
        event = threading.Event()
        with self._cancel_lock:
            self._cancel = event
            self._live_cancels[event] = kind
        return event

    def _forget_cancel(self, event) -> None:
        if event is None:
            return
        with self._cancel_lock:
            self._live_cancels.pop(event, None)

    def _cancel_live(self, kinds=None) -> list[threading.Event]:
        with self._cancel_lock:
            events = [
                event for event, kind in self._live_cancels.items()
                if kinds is None or kind in kinds
            ]
        for event in events:
            event.set()
        return events

    def _job_cancel_event(self, job: dict) -> threading.Event:
        event = job.get("cancel") if job else None
        return event if event is not None else self._cancel

    def _job_cancelled(self, job: dict) -> bool:
        if self._job_cancel_event(job).is_set():
            return True
        external = job.get("external_cancel") if job else None
        return bool(external is not None and external.is_set())

    def _job_aborted(self, feed: AudioFeed, job: dict) -> bool:
        return (self._job_cancelled(job) or self._is_superseded(job)
                or feed.cancelled or bool(feed.error))

    # -- pause interval accounting -----------------------------------------------------
    def _close_pause_locked(self, now: float) -> None:
        if self._pause_since is not None:
            end = max(self._pause_since, now)
            self._pause_intervals.append((self._pause_since, end))
            self._pause_since = None

    def _reset_pause_tracking(self) -> None:
        with self._cond:
            self._pause_flag = False
            self._pause_since = None
            self._pause_intervals = []
            self._cond.notify_all()

    def _pause_overlaps(self, start: float, end: float) -> list[tuple[float, float]]:
        if end <= start:
            return []
        overlaps: list[tuple[float, float]] = []
        with self._cond:
            for begin, finish in self._pause_intervals:
                lo = max(begin, start)
                hi = min(finish, end)
                if hi > lo:
                    overlaps.append((lo, hi))
            if self._pause_since is not None:
                lo = max(self._pause_since, start)
                if end > lo:
                    overlaps.append((lo, end))
        return overlaps

    def _paused_within(self, start: float, end: float) -> float:
        return _covered_seconds(self._pause_overlaps(start, end))

    def _prune_pause_intervals(self, before: float) -> None:
        with self._cond:
            self._pause_intervals = [
                (begin, finish) for begin, finish in self._pause_intervals if finish > before
            ]

    def _discard_pending_command(self, command) -> None:
        """Cancel and release resources of a command removed before the worker took it."""
        if not command:
            return
        kind = command[0]
        if kind in ("speak", "replay"):
            job = command[1]
            event = job.get("cancel")
            if event is not None:
                event.set()
                self._forget_cancel(event)
            if kind == "replay":
                handle = job.get("handle")
                if handle is not None:
                    try:
                        handle.close()
                    except Exception as exc:  # noqa: BLE001 - best effort pin release
                        _log_error("replay-handle-close", exc, level=logging.DEBUG)
            utterance_id = job.get("utterance_id")
            with self._feed_lock:
                if self._pending_utterance == utterance_id:
                    self._pending_utterance = None
        elif kind == "preload" and len(command) > 2:
            event = command[2]
            if event is not None:
                event.set()
                self._forget_cancel(event)

    def _cancel_pending_playback(self, removed: list) -> None:
        for command in removed:
            self._discard_pending_command(command)

    def speak(self, model_id: str, text: str, voice_id: str, speed: float, instruct: str = "",
              utterance_id: str | None = None, *, mode: str = "live", pauses_ms=None,
              generation=None) -> str:
        if not isinstance(mode, str) or mode not in ("live", "balanced"):
            raise ValueError("Unbekannter Wiedergabemodus.")
        pauses = _validate_pauses(pauses_ms)
        model = self._models.get(model_id)
        if model is None:
            if generation:
                raise ValueError("Unbekanntes Modell für Generierungseinstellungen.")
            validated_generation = _validate_generation({}, None)
        else:
            validated_generation = _validate_generation(model, generation)
        if isinstance(speed, bool):
            raise ValueError("Ungültige Geschwindigkeit.")
        speed_value = float(speed)
        if not math.isfinite(speed_value):
            raise ValueError("Ungültige Geschwindigkeit.")
        utterance_id = str(utterance_id or f"u{int(time.time() * 1000)}")
        pacer = self._make_pacer() if mode == "balanced" else None
        dictionary, pronunciation_seconds = _snapshot_dictionary()
        with self._submit_lock:
            if not self._commands.would_fit_replacing(_PLAYBACK_KINDS):
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
            self._cancel_live(_PLAYBACK_KINDS)
            serial = self._next_serial()
            cancel = self._new_cancel("speak")
            job = {
                "model_id": model_id, "text": text, "voice_id": voice_id,
                "speed": speed_value, "instruct": str(instruct or ""), "utterance_id": utterance_id,
                "mode": mode, "pauses_ms": pauses, "generation": validated_generation,
                "pacer": pacer, "serial": serial, "dictionary": dictionary,
                "pronunciation_seconds": pronunciation_seconds, "cancel": cancel,
                "queued_at": time.perf_counter(),
            }
            ok, removed = self._commands.put_replacing(("speak", job), _PLAYBACK_KINDS)
            if not ok:
                cancel.set()
                self._forget_cancel(cancel)
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
            self._cancel_pending_playback(removed)
            with self._feed_lock:
                previous_feed = self._feed
                self._pending_utterance = utterance_id
            if previous_feed is not None:
                previous_feed.cancel()
            self._begin_session(utterance_id, serial, pacer)
        return utterance_id

    def _make_pacer(self):
        try:
            return pacing.Pacer()
        except Exception as exc:  # noqa: BLE001 - pacing is experimental; playback keeps working
            _log_error("pacer", exc, level=logging.DEBUG)
            return None

    def _begin_session(self, utterance_id: str, serial: int, pacer) -> None:
        with self._session_lock:
            self._session_uid = utterance_id
            self._session_serial = serial
            self._pacer = pacer
            self._last_report_seq = -1

    def _end_session(self, job: dict) -> None:
        serial = job.get("serial")
        if serial is None:
            return
        with self._session_lock:
            if self._session_serial == serial:
                self._session_uid = None
                self._session_serial = None
                self._pacer = None
                self._last_report_seq = -1

    # -- chapter preparation and replay ---------------------------------------------
    def prepare(self, owner, origin, model_id, text, voice_id, instruct="", generation=None,
                speed=1.0, pauses_ms=None) -> str:
        if self._shutdown_event.is_set():
            raise ValueError("Wiedergabe wird beendet.")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner muss ein nicht leeres Token sein.")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Bitte zuerst einen Text zum Vorlesen eingeben.")
        model = self._models.get(model_id)
        if model is None:
            raise ValueError("Unbekanntes Modell.")
        if isinstance(speed, bool):
            raise ValueError("Ungültige Geschwindigkeit.")
        speed_value = float(speed)
        if not math.isfinite(speed_value):
            raise ValueError("Ungültige Geschwindigkeit.")
        speed_value = max(0.5, min(2.0, speed_value))
        pauses = _validate_pauses(pauses_ms)
        validated_generation = _validate_generation(model, generation)
        seed = validated_generation.get("seed") if validated_generation else None
        if seed is None:
            seed = (
                secrets.randbelow(generation_options.SEED_MAX - generation_options.SEED_MIN + 1)
                + generation_options.SEED_MIN
            )
            if "seed" in generation_options.capabilities(model):
                merged = dict(validated_generation)
                merged["seed"] = seed
                validated_generation = MappingProxyType(merged)
        seed = int(seed)
        filename = prepared_files.prepared_filename(seed)
        dictionary, pronunciation_seconds = _snapshot_dictionary()
        with self._submit_lock:
            if not self._commands.has_capacity():
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
            chapter_id = self._chapters_store.create(owner, origin)
            cancel = self._new_cancel("prepare")
            job = {
                "chapter_id": chapter_id, "owner": owner, "model_id": model_id, "text": text,
                "voice_id": str(voice_id), "instruct": str(instruct or ""),
                "generation": validated_generation, "cancel": cancel,
                "speed": speed_value, "pauses_ms": pauses,
                "seed": seed, "filename": filename,
                "dictionary": dictionary, "pronunciation_seconds": pronunciation_seconds,
                "queued_at": time.perf_counter(),
            }
            with self._prepare_lock:
                self._prepare_jobs[chapter_id] = (owner, job)
                self._chapter_models[chapter_id] = model_id
            if not self._commands.put(("prepare", job)):
                self._forget_cancel(cancel)
                cancel.set()
                with self._prepare_lock:
                    self._prepare_jobs.pop(chapter_id, None)
                    self._chapter_models.pop(chapter_id, None)
                try:
                    self._chapters_store.cancel(owner, chapter_id)
                except Exception as exc:  # noqa: BLE001 - best effort cleanup
                    _log_error("prepare-queue-cancel", exc, level=logging.DEBUG)
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
        return chapter_id

    def _list_chapters(self, owner):
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner muss ein nicht leeres Token sein.")
        return self._chapters_store.list(owner)

    def cancel_chapter(self, owner, chapter_id) -> None:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner muss ein nicht leeres Token sein.")
        if not isinstance(chapter_id, str) or not chapter_id.strip():
            raise ValueError("chapter_id muss eine Zeichenkette sein.")
        with self._prepare_lock:
            entry = self._prepare_jobs.get(chapter_id)
        if entry is not None and entry[0] == owner:
            entry[1]["cancel"].set()
        self._chapters_store.cancel(owner, chapter_id)

    def _delete_chapter(self, owner, chapter_id) -> None:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner muss ein nicht leeres Token sein.")
        if not isinstance(chapter_id, str) or not chapter_id.strip():
            raise ValueError("chapter_id muss eine Zeichenkette sein.")
        with self._prepare_lock:
            entry = self._prepare_jobs.get(chapter_id)
        if entry is not None and entry[0] == owner:
            entry[1]["cancel"].set()
        self._chapters_store.delete(owner, chapter_id)
        with self._prepare_lock:
            self._chapter_models.pop(chapter_id, None)

    def replay(self, owner, chapter_id, segment_index, speed, pauses_ms, utterance_id,
               *, cancel: threading.Event | None = None) -> str:
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner muss ein nicht leeres Token sein.")
        if not isinstance(chapter_id, str) or not chapter_id.strip():
            raise ValueError("chapter_id muss eine Zeichenkette sein.")
        if isinstance(segment_index, bool) or not isinstance(segment_index, int) or segment_index < 0:
            raise ValueError("Segmentindex muss eine nicht negative Ganzzahl sein.")
        if isinstance(speed, bool):
            raise ValueError("Ungültige Geschwindigkeit.")
        speed_value = float(speed)
        if not math.isfinite(speed_value):
            raise ValueError("Ungültige Geschwindigkeit.")
        pauses = _validate_pauses(pauses_ms)
        if not isinstance(utterance_id, str) or not utterance_id.strip():
            raise ValueError("utterance_id muss eine Zeichenkette sein.")
        if cancel is not None and cancel.is_set():
            raise ValueError("Wiedergabe wurde abgebrochen.")
        handle = self._chapters_store.open_replay(
            owner, chapter_id, segment_index, cancel=cancel,
        )
        if cancel is not None and cancel.is_set():
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - best effort pin release
                _log_error("replay-handle-close", exc, level=logging.DEBUG)
            raise ValueError("Wiedergabe wurde abgebrochen.")
        queued = False
        try:
            with self._submit_lock:
                if cancel is not None and cancel.is_set():
                    raise ValueError("Wiedergabe wurde abgebrochen.")
                if not self._commands.would_fit_replacing(_PLAYBACK_KINDS):
                    raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
                self._cancel_live(_PLAYBACK_KINDS)
                serial = self._next_serial()
                job_cancel = self._new_cancel("replay")
                job = {
                    "owner": owner, "chapter_id": chapter_id, "segment_index": segment_index,
                    "speed": max(0.5, min(2.0, speed_value)), "pauses_ms": pauses,
                    "utterance_id": utterance_id, "handle": handle, "serial": serial,
                    "cancel": job_cancel, "external_cancel": cancel,
                    "queued_at": time.perf_counter(),
                }
                ok, removed = self._commands.put_replacing(("replay", job), _PLAYBACK_KINDS)
                if not ok:
                    job_cancel.set()
                    self._forget_cancel(job_cancel)
                    raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
                queued = True
                self._cancel_pending_playback(removed)
                with self._feed_lock:
                    previous_feed = self._feed
                    self._pending_utterance = utterance_id
                if previous_feed is not None:
                    previous_feed.cancel()
                self._begin_session(utterance_id, serial, None)
        except Exception:
            if not queued:
                try:
                    handle.close()
                except Exception as close_exc:  # noqa: BLE001 - best effort pin release
                    _log_error("replay-handle-close", close_exc, level=logging.DEBUG)
            raise
        return utterance_id

    def feedback(self, utterance_id, report_seq, lead, pending, last_seq, suspended, gaps) -> bool:
        if not isinstance(utterance_id, str) or not utterance_id.strip():
            raise ValueError("utterance_id muss eine Zeichenkette sein.")
        if isinstance(report_seq, bool) or not isinstance(report_seq, int) or report_seq < 0:
            raise ValueError("Ungültige Berichtsfolge.")
        for name, value in (("lead", lead), ("pending", pending), ("gaps", gaps)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Ungültiger Wert für {name}.")
            if not math.isfinite(float(value)) or float(value) < 0:
                raise ValueError(f"Ungültiger Wert für {name}.")
        if isinstance(last_seq, bool) or not isinstance(last_seq, int) or last_seq < 0:
            raise ValueError("Ungültiger Wert für last_seq.")
        if not isinstance(suspended, bool):
            raise ValueError("Ungültiger Wert für suspended.")
        with self._session_lock:
            if self._session_uid != utterance_id:
                return False
            if report_seq <= self._last_report_seq:
                return False
            pacer = self._pacer
            if pacer is None:
                self._last_report_seq = report_seq
                return True
            try:
                with self._pacer_lock:
                    accepted = bool(pacer.feedback(
                        report_seq, float(lead), float(pending), last_seq, suspended, float(gaps)
                    ))
            except Exception as exc:  # noqa: BLE001 - feedback must never break browser scheduling
                _log_error("pacing-feedback", exc, level=logging.DEBUG)
                return False
            if accepted:
                self._last_report_seq = report_seq
            return accepted

    def preload(self, model_id: str) -> None:
        # A stale Stop flag from an earlier job must not block a fresh activation; each
        # preload gets its own cancel event so an old load stays cancelled.
        with self._submit_lock:
            if not self._commands.would_fit_replacing(("preload",)):
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
            self._cancel_live(("preload",))
            event = self._new_cancel("preload")
            ok, removed = self._commands.put_replacing(("preload", model_id, event), ("preload",))
            if not ok:
                event.set()
                self._forget_cancel(event)
                raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")
            self._cancel_pending_playback(removed)

    def unload(self, wait: bool = False) -> bool:
        done = threading.Event()
        if not self._commands.put(("unload", done)):
            return False
        if not wait:
            return True
        return done.wait(self.UNLOAD_TIMEOUT_SECONDS)

    def _control_adapter(self, method: str) -> None:
        adapter = self._adapter
        fn = getattr(adapter, method, None) if adapter is not None else None
        if callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - optional engine pause support
                _log_error(f"adapter-{method}", exc, level=logging.DEBUG)

    def pause(self) -> None:
        with self._cond:
            if not self._pause_flag:
                self._pause_flag = True
                self._pause_since = time.perf_counter()
            self._cond.notify_all()
        self._control_adapter("pause")

    def resume(self) -> None:
        with self._cond:
            if self._pause_flag:
                self._close_pause_locked(time.perf_counter())
            self._pause_flag = False
            self._cond.notify_all()
        self._control_adapter("resume")

    def stop(self) -> None:
        with self._submit_lock:
            self._next_serial()
            self._cancel_live()
            self._cancel.set()
            with self._session_lock:
                self._session_uid = None
                self._session_serial = None
                self._pacer = None
                self._last_report_seq = -1
            with self._cond:
                was_paused = self._pause_flag
                if was_paused:
                    self._close_pause_locked(time.perf_counter())
                self._pause_flag = False
                self._cond.notify_all()
            with self._feed_lock:
                feed = self._feed
            if feed is not None:
                feed.cancel()
        if was_paused:
            self._control_adapter("resume")

    def set_speed(self, speed: float) -> None:
        if isinstance(speed, bool):
            raise ValueError("Ungültige Geschwindigkeit.")
        value = float(speed)
        if not math.isfinite(value):
            raise ValueError("Ungültige Geschwindigkeit.")
        value = max(0.5, min(2.0, value))
        with self._speed_lock:
            previous = self._speed
            self._speed = value
        if abs(previous - value) < 1e-9:
            return
        with self._session_lock:
            pacer = self._pacer
        if pacer is not None:
            try:
                with self._pacer_lock:
                    pacer.reset()
            except Exception as exc:  # noqa: BLE001 - pacing must not break playback
                _log_error("pacing-reset", exc, level=logging.DEBUG)
        with self._cond:
            self._cond.notify_all()

    def current_speed(self) -> float:
        with self._speed_lock:
            return self._speed

    def audio_next(self, utterance_id: str, after_seq: int, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._feed_lock:
                feed = self._feed
                pending = self._pending_utterance
            if feed is not None and feed.utterance_id == utterance_id:
                remaining = max(0.0, deadline - time.monotonic())
                return feed.next_chunk(after_seq, remaining)
            if pending != utterance_id:
                return {"stale": True, "done": True, "pending": False}
            # The speak command is queued (e.g. waiting behind model loading); keep waiting.
            if time.monotonic() >= deadline:
                return {"done": False, "pending": True, "stale": False}
            time.sleep(0.03)

    def audio_finished(self, utterance_id: str) -> bool:
        with self._feed_lock:
            feed = self._feed
        if feed is not None and feed.utterance_id == utterance_id:
            feed.finished_event.set()
            return True
        return False

    def loaded_model_id(self) -> str | None:
        return self._loaded_model_id

    def state(self) -> str:
        with self._state_lock:
            return self._state

    def shutdown(self) -> None:
        self._shutdown_event.set()
        with self._submit_lock:
            with self._prepare_lock:
                jobs = [job for _owner, job in self._prepare_jobs.values()]
            for job in jobs:
                job["cancel"].set()
            self._cancel_live()
            with self._session_lock:
                self._session_uid = None
                self._session_serial = None
                self._pacer = None
                self._last_report_seq = -1
            self._cancel.set()
            with self._cond:
                was_paused = self._pause_flag
                if was_paused:
                    self._close_pause_locked(time.perf_counter())
                self._pause_flag = False
                self._cond.notify_all()
            with self._feed_lock:
                feed = self._feed
            if feed is not None:
                feed.cancel()
            self._commands.put(("shutdown",), force=True)
        if was_paused:
            self._control_adapter("resume")
        self._thread.join(timeout=6.0)
        try:
            self._chapters_store.shutdown()
        except Exception as exc:  # noqa: BLE001 - best effort cleanup
            _log_error("chapter-store-shutdown", exc, level=logging.DEBUG)

    # -- worker thread --------------------------------------------------------------
    def _emit_state(self, state: str) -> None:
        with self._state_lock:
            self._state = state
        try:
            self.callbacks.on_state(state)
        except Exception as exc:  # noqa: BLE001 - callbacks must not kill the worker
            _log_error("state-callback", exc)

    def _performance_context(self, utterance_id: str):
        factory = getattr(performance, "utterance", None)
        if utterance_id and callable(factory):
            try:
                return factory(utterance_id)
            except Exception as exc:  # noqa: BLE001 - diagnostics must not break playback
                _log_error("performance-context", exc, level=logging.DEBUG)
        return nullcontext()

    def _recover_worker_failure(self, job: dict, exc: BaseException) -> None:
        message = _friendly(exc)
        utterance_id = job.get("utterance_id")
        chapter_id = job.get("chapter_id")
        if chapter_id is not None and utterance_id is None:
            try:
                self._chapters_store.fail(str(chapter_id), message)
            except Exception:  # noqa: BLE001 - already failed/cancelled/deleted
                pass
            with self._prepare_lock:
                entry = self._prepare_jobs.get(str(chapter_id))
                if entry is not None and entry[1] is job:
                    self._prepare_jobs.pop(str(chapter_id), None)
            return
        try:
            uid = str(utterance_id) if utterance_id is not None else None
            with self._feed_lock:
                feed = self._feed
                pending = self._pending_utterance
            if feed is not None and uid is not None and feed.utterance_id == uid:
                self._fail(message, feed)
                return
            if uid is not None and pending == uid:
                with self._feed_lock:
                    if self._pending_utterance == uid:
                        self._pending_utterance = None
            self.callbacks.on_error(message)
            self._emit_state("idle")
        except Exception as exc:  # noqa: BLE001 - callbacks must not kill the worker
            _log_error("worker-recovery", exc)
            try:
                with self._feed_lock:
                    feed = self._feed
                    if feed is not None and (utterance_id is None or feed.utterance_id == str(utterance_id)):
                        feed.cancel()
                        self._feed = None
                    if utterance_id is not None and self._pending_utterance == str(utterance_id):
                        self._pending_utterance = None
                self._emit_state("idle")
            except Exception as reset_exc:  # noqa: BLE001
                _log_error("worker-state-reset", reset_exc)

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            # Close the submit transaction (publish + pending/session/feed updates) before
            # touching job state; the lock is never held during work or callbacks.
            with self._submit_lock:
                pass
            kind = command[0]
            if kind == "shutdown":
                break
            if kind == "speak":
                job = command[1]
                try:
                    with self._performance_context(str(job.get("utterance_id") or "")):
                        self._do_speak(job)
                except Exception as exc:  # noqa: BLE001 - worker must stay alive
                    _log_error("playback", exc)
                    self._recover_worker_failure(job, exc)
                finally:
                    self._end_session(job)
                    self._forget_cancel(job.get("cancel"))
            elif kind == "replay":
                job = command[1]
                try:
                    with self._performance_context(str(job.get("utterance_id") or "")):
                        self._do_replay(job)
                except Exception as exc:  # noqa: BLE001 - worker must stay alive
                    _log_error("replay", exc)
                    self._recover_worker_failure(job, exc)
                finally:
                    self._end_session(job)
                    self._forget_cancel(job.get("cancel"))
            elif kind == "prepare":
                job = command[1]
                try:
                    with self._performance_context(str(job.get("chapter_id") or "")):
                        self._emit_state("loading")
                        self._do_prepare(job)
                except Exception as exc:  # noqa: BLE001 - worker must stay alive
                    _log_error("prepare", exc)
                    self._recover_worker_failure(job, exc)
                finally:
                    self._forget_cancel(job.get("cancel"))
                    self._emit_state("idle")
            elif kind == "preload":
                event = command[2] if len(command) > 2 else None
                try:
                    self._do_preload(command[1], event)
                except Exception as exc:  # noqa: BLE001 - worker must stay alive
                    _log_error("preload", exc)
                    self._emit_state("idle")
                finally:
                    self._forget_cancel(event)
            elif kind == "unload":
                done = command[1] if len(command) > 1 else None
                try:
                    self._do_unload(announce=True)
                except Exception as exc:  # noqa: BLE001 - worker must stay alive
                    _log_error("unload", exc)
                finally:
                    if done is not None:
                        done.set()
        try:
            self._do_unload()
        except Exception as exc:  # noqa: BLE001
            _log_error("shutdown-unload", exc)

    def _do_unload(self, announce: bool = False) -> None:
        adapter = self._adapter
        self._adapter = None
        self._loaded_model_id = None
        if adapter is not None:
            try:
                adapter.unload()
            except Exception as exc:
                _log_error("engine-unload", exc)
            if announce:
                self.callbacks.on_status("Modell entladen (Arbeitsspeicher/VRAM freigegeben).")

    def _ensure_loaded(self, model_id: str, cancel: threading.Event | None = None) -> float:
        if self._adapter is not None and self._loaded_model_id == model_id:
            return 0.0
        if model_id not in self._models:
            raise RuntimeError(f"Unbekanntes Modell: {model_id!r}")
        self._do_unload()
        model = self._models[model_id]
        self.callbacks.on_status(f"Lade Modell „{model['name']}“ … (einmalig, bitte warten)")
        started = time.perf_counter()
        adapter = create_engine(model)
        cancel = self._cancel if cancel is None else cancel
        try:
            adapter.load(ROOT, cancel=cancel)
        except Exception:
            try:
                adapter.unload()
            except Exception:
                pass
            raise
        elapsed = time.perf_counter() - started
        self._adapter = adapter
        self._loaded_model_id = model_id
        self.callbacks.on_model_loaded(model_id, elapsed)
        self.callbacks.on_status(
            f"Modell „{model['name']}“ geladen in {format_seconds(elapsed)} (bleibt warm, bis das Modell wechselt)."
        )
        return elapsed

    def _do_preload(self, model_id: str, cancel: threading.Event | None = None) -> None:
        event = self._cancel if cancel is None else cancel
        if event.is_set():
            self._emit_state("idle")
            return
        self._emit_state("loading")
        try:
            self._ensure_loaded(model_id, cancel=event)
        except Exception as exc:  # noqa: BLE001
            if not event.is_set():
                message = _friendly(exc)
                self.callbacks.on_model_load_failed(model_id, message)
                self.callbacks.on_error(message)
        finally:
            self._emit_state("idle")

    def _fail(self, message: str, feed: AudioFeed | None = None) -> None:
        if feed is not None:
            feed.close(cancelled=True, error=message)
            with self._feed_lock:
                if self._feed is feed:
                    self._feed = None
                if self._pending_utterance == feed.utterance_id:
                    self._pending_utterance = None
        self.callbacks.on_error(message)
        self._emit_state("idle")

    def _wait_for_client_finish(self, feed: AudioFeed, audio_seconds: float, cancel_check=None) -> bool:
        """Wait until the browser reports that playback ended. Returns True if cancelled."""
        cancel_check = cancel_check or self._cancel.is_set
        previous = time.monotonic()
        waited_running = 0.0
        waited_paused = 0.0
        limit = audio_seconds + self.CLIENT_FINISH_GRACE_SECONDS
        while True:
            if feed.finished_event.wait(0.1):
                break
            if cancel_check() or feed.cancelled:
                return True
            now = time.monotonic()
            delta = now - previous
            previous = now
            with self._cond:
                paused = self._pause_flag
            if paused:
                waited_paused += delta
                if waited_paused > self.PAUSED_GRACE_SECONDS:
                    logging.warning(
                        "Wiedergabe war zu lange pausiert (%.0f s) – Wiedergabe wird beendet.",
                        waited_paused,
                    )
                    return True
            else:
                waited_paused = 0.0
                waited_running += delta
                if waited_running > limit:
                    logging.warning(
                        "Browser hat das Wiedergabeende nicht gemeldet (%.0f s ohne Fortschritt) – "
                        "Wiedergabe wird beendet.", waited_running,
                    )
                    return True
        return bool(cancel_check())

    def _wait_while_paused(self, feed: AudioFeed, job: dict | None = None) -> bool:
        """Block synthesis while playback is paused; False when cancelled/feed is gone."""
        while True:
            with self._cond:
                if job is None:
                    if self._cancel.is_set():
                        return False
                else:
                    if self._job_cancelled(job) or self._is_superseded(job):
                        return False
                if not self._pause_flag:
                    return True
                self._cond.wait(0.1)
            if feed.expire_if_abandoned() or feed.cancelled or feed.error:
                return False

    def _finish_cancelled(self, feed: AudioFeed) -> None:
        feed.close(cancelled=True)
        with self._feed_lock:
            if self._feed is feed:
                self._feed = None
            if self._pending_utterance == feed.utterance_id:
                self._pending_utterance = None
        self.callbacks.on_status("Wiedergabe gestoppt.")
        self._emit_state("idle")

    # -- pause, pacing and audio helpers ---------------------------------------------
    def _job_aborted(self, feed: AudioFeed, job: dict) -> bool:
        return (self._job_cancelled(job) or self._is_superseded(job)
                or feed.cancelled or bool(feed.error))

    def _push_audio(self, feed: AudioFeed, pcm: bytes, meta, metrics: dict, *, speech: bool,
                    blocks: list | None = None):
        """Push one processed/output chunk; returns (ok, feed-block seconds)."""
        if not pcm:
            return True, 0.0
        pushed = time.perf_counter()
        ok = feed.push(pcm, OUTPUT_RATE, meta)
        finished = time.perf_counter()
        if blocks is not None:
            blocks.append((pushed, finished))
        # A blocked push while the user paused is pause time, not feed backpressure.
        waited = max(0.0, (finished - pushed) - self._paused_within(pushed, finished))
        if ok:
            seconds = len(pcm) / 2.0 / OUTPUT_RATE
            metrics["audio_seconds"] += seconds
            if speech:
                metrics["speech_seconds"] += seconds
            else:
                metrics["silence_seconds"] += seconds
        return ok, waited

    def _emit_pause(self, feed: AudioFeed, ms: int, processor: ChunkProcessor, meta,
                    metrics: dict, job: dict):
        """Flush WSOLA tail and insert configured silence (never sleeps the worker)."""
        waited = 0.0
        if ms <= 0:
            return True, waited
        if self._job_aborted(feed, job):
            return False, waited
        tail = processor.flush()
        if tail:
            ok, wait = self._push_audio(feed, tail, meta, metrics, speech=True)
            waited += wait
            if not ok:
                return False, waited
        remaining = 48 * int(ms)  # 24 frames/ms * 2 bytes at OUTPUT_RATE
        while remaining > 0:
            if self._job_aborted(feed, job):
                return False, waited
            if not self._wait_while_paused(feed, job):
                return False, waited
            size = min(remaining, _SILENCE_CHUNK_BYTES)
            ok, wait = self._push_audio(feed, b"\x00" * size, {"silence": True}, metrics, speech=False)
            waited += wait
            if not ok:
                return False, waited
            remaining -= size
        return True, waited

    def _pacer_should_wait(self, pacer, feed: AudioFeed, capacity_seconds: float, waiting: bool) -> bool:
        if pacer is None:
            return False
        try:
            with self._pacer_lock:
                return bool(pacer.should_wait(
                    feed.buffered_seconds(), capacity_seconds, waiting=waiting
                ))
        except Exception as exc:  # noqa: BLE001 - pacing must never break playback
            _log_error("pacing-decision", exc, level=logging.DEBUG)
            return False

    def _wait_for_pacing(self, pacer, feed: AudioFeed, capacity_seconds: float, job: dict):
        """Cancellable pre-request wait for Balanced playback; returns (proceed, waited)."""
        started = time.perf_counter()
        if pacer is None or not self._pacer_should_wait(pacer, feed, capacity_seconds, False):
            return True, 0.0
        while True:
            if self._job_aborted(feed, job):
                return False, time.perf_counter() - started
            if not self._wait_while_paused(feed, job):
                return False, time.perf_counter() - started
            if self._job_aborted(feed, job):
                return False, time.perf_counter() - started
            if not self._pacer_should_wait(pacer, feed, capacity_seconds, True):
                return True, time.perf_counter() - started
            with self._cond:
                if (self._job_cancelled(job) or self._is_superseded(job)
                        or feed.cancelled or feed.error):
                    return False, time.perf_counter() - started
                self._cond.wait(0.25)

    def _pacer_observe(self, pacer, active_seconds: float, speech_seconds: float,
                       first_output_seconds: float, stall_seconds: float) -> None:
        if pacer is None:
            return
        try:
            with self._pacer_lock:
                pacer.observe(
                    max(0.0, float(active_seconds)),
                    max(0.0, float(speech_seconds)),
                    max(0.0, float(first_output_seconds)),
                    max(0.0, float(stall_seconds)),
                )
        except Exception as exc:  # noqa: BLE001 - pacing must never break playback
            _log_error("pacing-observe", exc, level=logging.DEBUG)

    def _stream_call(self, adapter, spoken_text: str, voice, cancel, instruct: str, generation):
        stream_kwargs = {"generation": generation} if generation else {}
        if stream_kwargs:
            return adapter.synthesize_stream(spoken_text, voice, cancel, instruct, **stream_kwargs)
        return adapter.synthesize_stream(spoken_text, voice, cancel, instruct)

    @staticmethod
    def _adapter_production_intervals(adapter, start: float, end: float):
        """Optional adapter hook: native synthesis spans on the shared perf_counter clock.

        Raw spans are normalised and validated once by the interval helpers.
        """
        resolver = getattr(adapter, "production_intervals", None)
        if not callable(resolver):
            return ()
        try:
            raw = resolver(start, end)
            return tuple(raw or ())
        except Exception as exc:  # noqa: BLE001 - diagnostics must never break playback
            _log_error("adapter-production-intervals", exc, level=logging.DEBUG)
            return ()

    def _finalize_utterance(self, feed: AudioFeed, metrics: dict, started: float,
                            error: str | None, superseded: bool, cancel_check=None) -> None:
        if error is None and feed.error:
            error = feed.error
        cancel_check = cancel_check or self._cancel.is_set
        metrics["synthesis_seconds"] = round(metrics.get("synthesis_seconds") or 0.0, 3)
        cancelled = cancel_check() or feed.cancelled or superseded
        if error is not None:
            feed.close(cancelled=True, error=error)
        elif cancelled:
            feed.close(cancelled=True)
        else:
            feed.close()  # production finished; browser still plays queued chunks
            cancelled = self._wait_for_client_finish(feed, metrics["audio_seconds"], cancel_check)
            if cancelled:
                feed.cancel()
        if cancelled and error is None:
            # Let the browser know promptly that the utterance was stopped.
            feed.close(cancelled=True)
        first_fetch = feed.first_fetch_time
        metrics["first_audio_seconds"] = round(first_fetch - started, 3) if first_fetch else None
        metrics["cancelled"] = bool(cancelled)
        metrics["audio_seconds"] = round(metrics["audio_seconds"], 3)
        metrics["speech_seconds"] = round(metrics["speech_seconds"], 3)
        metrics["silence_seconds"] = round(metrics["silence_seconds"], 3)
        metrics["total_seconds"] = round(time.perf_counter() - started, 3)
        if error is not None:
            # error result is already reported through on_error; keep playable chunks out of reach
            with self._feed_lock:
                if self._feed is feed:
                    self._feed = None
        elif not cancelled:
            with self._feed_lock:
                if self._feed is feed:
                    self._feed = None
        self._write_metric(metrics)
        self.callbacks.on_metrics(metrics)
        _record(
            "playback.utterance", metrics.get("utterance_id"),
            audio_seconds=metrics["audio_seconds"],
            speech_seconds=metrics["speech_seconds"],
            silence_seconds=metrics["silence_seconds"],
            total_seconds=metrics["total_seconds"],
            cancelled=1 if cancelled else 0,
            error=1 if error is not None else 0,
        )
        if error is not None:
            self.callbacks.on_error(error)
        elif cancelled:
            self.callbacks.on_status("Wiedergabe gestoppt.")
        else:
            self.callbacks.on_status("Fertig vorgelesen.")
        self._emit_state("idle")

    def _do_speak(self, job: dict) -> None:
        started = time.perf_counter()
        self._reset_pause_tracking()

        model_id = str(job["model_id"])
        text = str(job["text"])
        voice_id = str(job["voice_id"])
        speed = float(job["speed"])
        instruct = str(job.get("instruct", ""))
        utterance_id = str(job["utterance_id"])
        mode = str(job.get("mode", "live"))
        queue_wait = _queue_wait_seconds(job)
        _record("playback.queue", utterance_id, seconds=queue_wait)
        pauses = job.get("pauses_ms")
        if pauses is None:
            pauses = _validate_pauses(None)
        dictionary = job.get("dictionary")
        if dictionary is None:
            dictionary, pronunciation_seconds = _snapshot_dictionary()
        else:
            pronunciation_seconds = float(job.get("pronunciation_seconds", 0.0))
        generation = job.get("generation")
        pacer = job.get("pacer")
        if mode == "balanced" and pacer is None:
            pacer = self._make_pacer()
        self.set_speed(speed)
        model_config = self._models.get(model_id, {})
        buffer_seconds = float(model_config.get("playback_buffer_seconds", self.MAX_BUFFER_SECONDS))
        with self._feed_lock:
            if self._feed is not None:
                self._feed.cancel()
            feed = AudioFeed(utterance_id, buffer_seconds,
                             consumer_timeout=self.CONSUMER_TIMEOUT_SECONDS,
                             is_paused=lambda: self._pause_flag,
                             paused_grace=self.PAUSED_GRACE_SECONDS)
            self._feed = feed
            if self._pending_utterance == utterance_id:
                self._pending_utterance = None
        if self._job_cancelled(job) or self._is_superseded(job):
            # Stop/restart happened before loading started: do not load the model.
            self._finish_cancelled(feed)
            return

        job_cancel = self._job_cancel_event(job)
        self._emit_state("loading")
        try:
            load_seconds = self._ensure_loaded(model_id, cancel=job_cancel)
        except Exception as exc:  # noqa: BLE001
            if self._job_cancelled(job) or self._is_superseded(job):
                self._finish_cancelled(feed)
            else:
                self._fail(_friendly(exc), feed)
            return
        if self._job_cancelled(job) or self._is_superseded(job):
            self._finish_cancelled(feed)
            return

        adapter = self._adapter
        try:
            voices = {voice.id: voice for voice in adapter.list_voices()}
        except Exception as exc:  # noqa: BLE001
            if self._job_cancelled(job) or self._is_superseded(job):
                self._finish_cancelled(feed)
            else:
                self._fail(_friendly(exc), feed)
            return
        voice = voices.get(voice_id)
        if voice is None:
            self._fail("Die gewählte Stimme ist für das aktive Modell nicht verfügbar.", feed)
            return
        split_started = time.perf_counter()
        seg = self._models[model_id].get("segmentation") or {}
        live_text = text.replace("\r\n", "\n").replace("\r", "\n")
        segments = split_text_spans(
            live_text,
            max_chars=int(seg.get("max_chars", 220)),
            first_max_chars=int(seg.get("first_max_chars", 140)),
        )
        split_seconds = time.perf_counter() - split_started
        if not segments:
            self._fail("Bitte zuerst einen Text zum Vorlesen eingeben.", feed)
            return
        _record("playback.load", utterance_id, seconds=load_seconds)
        _record("playback.split", utterance_id, seconds=split_seconds, segments=len(segments))
        _record("playback.pronunciation", utterance_id, seconds=pronunciation_seconds)

        self._emit_state("playing")
        self.callbacks.on_status(f"Vorlesen mit {self._models[model_id]['name']} …")

        metrics: dict = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model_id": model_id,
            "engine": adapter.engine_id,
            "voice_id": voice_id,
            "utterance_id": utterance_id,
            "segments": len(segments),
            "characters": len(text),
            "load_seconds": round(load_seconds, 3),
            "queue_wait_seconds": round(queue_wait, 3),
            "pronunciation_seconds": round(pronunciation_seconds, 3),
            "first_chunk_seconds": None,
            "first_audio_seconds": None,
            "synthesis_seconds": None,
            "audio_seconds": 0.0,
            "speech_seconds": 0.0,
            "silence_seconds": 0.0,
            "total_seconds": None,
            "cancelled": False,
            "playback": "browser",
            "mode": mode,
        }
        processor = ChunkProcessor(self.current_speed())
        error: str | None = None
        last_meta: dict | None = None
        synthesis_started = time.perf_counter()
        try:
            aborted = False
            pause_active = any(int(value) for value in pauses.values()) and len(segments) > 1
            for seg_index, (segment, seg_start, seg_end) in enumerate(segments):
                if self._job_aborted(feed, job):
                    aborted = True
                    break
                if not self._wait_while_paused(feed, job):
                    aborted = True
                    break
                proceed, pacing_wait = self._wait_for_pacing(pacer, feed, buffer_seconds, job)
                if not proceed:
                    aborted = True
                    break
                if not self._wait_while_paused(feed, job) or self._job_aborted(feed, job):
                    aborted = True
                    break
                last_meta = {"index": seg_index, "start": seg_start, "end": seg_end, "text": segment}
                segment_started = time.perf_counter()
                spoken_segment = dictionary.apply(segment)
                adapter_started = time.perf_counter()
                iterator = self._stream_call(
                    adapter, spoken_segment, voice, job_cancel, instruct, generation
                )
                feed_wait = 0.0
                feed_blocks: list[tuple[float, float]] = []
                adapter_seconds = 0.0
                process_seconds = 0.0
                segment_speech = 0.0
                first_output: float | None = None
                inter_chunk_stall = 0.0
                received_chunk = False
                try:
                    while True:
                        if self._job_cancelled(job) or self._is_superseded(job) or feed.cancelled or feed.error:
                            break
                        if not self._wait_while_paused(feed, job):
                            aborted = True
                            break
                        adapter_at = time.perf_counter()
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            adapter_end = time.perf_counter()
                            raw_elapsed = adapter_end - adapter_at
                            adapter_seconds += max(0.0, raw_elapsed - self._paused_within(adapter_at, adapter_end))
                            break
                        adapter_end = time.perf_counter()
                        call_elapsed = max(
                            0.0, (adapter_end - adapter_at) - self._paused_within(adapter_at, adapter_end)
                        )
                        adapter_seconds += call_elapsed
                        if received_chunk:
                            # Largest production wait between chunks; excludes feed/pause waits.
                            inter_chunk_stall = max(inter_chunk_stall, call_elapsed)
                        else:
                            received_chunk = True
                        if not self._wait_while_paused(feed, job):
                            aborted = True
                            break
                        processor.set_speed(self.current_speed())
                        process_at = time.perf_counter()
                        processed = processor.process(chunk.pcm, chunk.sample_rate)
                        process_seconds += time.perf_counter() - process_at
                        if not processed:
                            continue
                        now = time.perf_counter()
                        if first_output is None:
                            first_output = max(
                                0.0, (now - adapter_started) - self._paused_within(adapter_started, now)
                            )
                        if metrics["first_chunk_seconds"] is None:
                            metrics["first_chunk_seconds"] = round(now - started, 3)
                        ok, wait = self._push_audio(
                            feed, processed, last_meta, metrics, speech=True, blocks=feed_blocks,
                        )
                        feed_wait += wait
                        if not ok:
                            aborted = True
                            break
                        segment_speech += len(processed) / 2.0 / OUTPUT_RATE
                finally:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass
                segment_ended = time.perf_counter()
                pause_overlaps = self._pause_overlaps(segment_started, segment_ended)
                segment_paused = _covered_seconds(pause_overlaps)
                native_intervals = self._adapter_production_intervals(
                    adapter, segment_started, segment_ended,
                )
                active_seconds, native_seconds = _production_seconds(
                    segment_started, segment_ended, pause_overlaps,
                    feed_blocks, native_intervals,
                )
                _record(
                    "playback.segment", utterance_id,
                    index=seg_index,
                    active_seconds=active_seconds,
                    native_seconds=native_seconds,
                    adapter_seconds=adapter_seconds,
                    process_seconds=process_seconds,
                    first_output_seconds=first_output if first_output is not None else -1.0,
                    feed_wait_seconds=feed_wait,
                    pause_wait_seconds=segment_paused,
                    pacing_wait_seconds=pacing_wait,
                    stall_seconds=inter_chunk_stall,
                    speech_seconds=segment_speech,
                    cancelled=1 if aborted else 0,
                )
                self._prune_pause_intervals(segment_ended)
                if aborted:
                    break
                if segment_speech > 0:
                    self._pacer_observe(
                        pacer, active_seconds, segment_speech,
                        first_output if first_output is not None else 0.0, inter_chunk_stall,
                    )
                if seg_index + 1 < len(segments):
                    boundary = ""
                    if pause_active:
                        boundary = segmentation.boundary_after(live_text, segments, seg_index)
                    pause_ms = _pause_for_boundary(boundary, pauses)
                    if pause_ms > 0:
                        ok, boundary_wait = self._emit_pause(
                            feed, pause_ms, processor, last_meta, metrics, job
                        )
                        _record(
                            "playback.pause", utterance_id,
                            milliseconds=pause_ms,
                            feed_wait_seconds=boundary_wait,
                            index=seg_index,
                        )
                        if not ok:
                            aborted = True
                            break
            flush_started = time.perf_counter()
            tail = processor.flush()
            flush_seconds = time.perf_counter() - flush_started
            _record("playback.flush", utterance_id, seconds=flush_seconds)
            if tail and not self._job_cancelled(job) and not self._is_superseded(job) and not aborted:
                if last_meta is not None:
                    ok, _wait = self._push_audio(feed, tail, last_meta, metrics, speech=True)
                    if not ok:
                        aborted = True
        except Exception as exc:  # noqa: BLE001
            _log_error("synthesize", exc)
            error = _friendly(exc)
        metrics["synthesis_seconds"] = round(time.perf_counter() - synthesis_started, 3)
        self._finalize_utterance(
            feed, metrics, started, error, self._is_superseded(job),
            lambda: self._job_cancelled(job),
        )
        _record("playback.cancel", utterance_id, cancelled=1 if metrics["cancelled"] else 0)

    def _do_replay(self, job: dict) -> None:
        started = time.perf_counter()
        handle = job["handle"]
        try:
            self._reset_pause_tracking()
            utterance_id = str(job["utterance_id"])
            chapter_id = str(job["chapter_id"])
            queue_wait = _queue_wait_seconds(job)
            _record("playback.queue", utterance_id, seconds=queue_wait)
            segment_index = int(job["segment_index"])
            pauses = job.get("pauses_ms")
            if pauses is None:
                pauses = _validate_pauses(None)
            self.set_speed(float(job.get("speed", 1.0)))
            with self._prepare_lock:
                model_id = self._chapter_models.get(chapter_id, "")
            model = self._models.get(model_id) if model_id else None
            buffer_seconds = float(
                model.get("playback_buffer_seconds", self.MAX_BUFFER_SECONDS)
                if model is not None else self.MAX_BUFFER_SECONDS
            )
            spans = list(handle.spans)
            boundaries = list(getattr(handle, "boundaries", []) or [])
            with self._feed_lock:
                if self._feed is not None:
                    self._feed.cancel()
                feed = AudioFeed(utterance_id, buffer_seconds,
                                 consumer_timeout=self.CONSUMER_TIMEOUT_SECONDS,
                                 is_paused=lambda: self._pause_flag,
                                 paused_grace=self.PAUSED_GRACE_SECONDS)
                self._feed = feed
                if self._pending_utterance == utterance_id:
                    self._pending_utterance = None
            if self._job_cancelled(job) or self._is_superseded(job):
                self._finish_cancelled(feed)
                return
            self._emit_state("playing")
            self.callbacks.on_status("Wiedergabe aus vorbereitetem Kapitel …")
            metrics: dict = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "model_id": model_id,
                "engine": "chapter",
                "voice_id": "",
                "utterance_id": utterance_id,
                "segments": len(spans),
                "characters": 0,
                "load_seconds": 0.0,
                "queue_wait_seconds": round(queue_wait, 3),
                "first_chunk_seconds": None,
                "first_audio_seconds": None,
                "synthesis_seconds": None,
                "audio_seconds": 0.0,
                "speech_seconds": 0.0,
                "silence_seconds": 0.0,
                "total_seconds": None,
                "cancelled": False,
                "playback": "browser",
                "mode": "replay",
            }
            processor = ChunkProcessor(self.current_speed())
            error: str | None = None
            last_meta: dict | None = None
            synthesis_started = time.perf_counter()
            try:
                aborted = False
                for rel_index, span in enumerate(spans):
                    seg_text, seg_start, seg_end = span[0], int(span[1]), int(span[2])
                    meta = {
                        "index": segment_index + rel_index,
                        "start": seg_start, "end": seg_end, "text": str(seg_text),
                    }
                    if self._job_aborted(feed, job):
                        aborted = True
                        break
                    if not self._wait_while_paused(feed, job):
                        aborted = True
                        break
                    last_meta = meta
                    feed_wait = 0.0
                    segment_speech = 0.0
                    for item in handle.chunks(rel_index):
                        if self._job_aborted(feed, job):
                            aborted = True
                            break
                        if not self._wait_while_paused(feed, job):
                            aborted = True
                            break
                        pcm, rate = item
                        processor.set_speed(self.current_speed())
                        processed = processor.process(pcm, int(rate))
                        if not processed:
                            continue
                        if self._job_aborted(feed, job):
                            aborted = True
                            break
                        if metrics["first_chunk_seconds"] is None:
                            metrics["first_chunk_seconds"] = round(time.perf_counter() - started, 3)
                        ok, wait = self._push_audio(feed, processed, meta, metrics, speech=True)
                        feed_wait += wait
                        if not ok:
                            aborted = True
                            break
                        segment_speech += len(processed) / 2.0 / OUTPUT_RATE
                    if aborted:
                        break
                    _record(
                        "playback.replay_segment", utterance_id,
                        index=segment_index + rel_index,
                        speech_seconds=segment_speech,
                        feed_wait_seconds=feed_wait,
                    )
                    if rel_index + 1 < len(spans):
                        boundary = boundaries[rel_index] if rel_index < len(boundaries) else ""
                        pause_ms = _pause_for_boundary(boundary, pauses)
                        if pause_ms > 0:
                            ok, boundary_wait = self._emit_pause(
                                feed, pause_ms, processor, meta, metrics, job
                            )
                            _record(
                                "playback.pause", utterance_id,
                                milliseconds=pause_ms,
                                feed_wait_seconds=boundary_wait,
                                index=segment_index + rel_index,
                            )
                            if not ok:
                                aborted = True
                                break
                tail = processor.flush()
                if (tail and last_meta is not None and not aborted and not self._job_cancelled(job)
                        and not self._is_superseded(job)):
                    self._push_audio(feed, tail, last_meta, metrics, speech=True)
            except Exception as exc:  # noqa: BLE001
                _log_error("replay", exc)
                error = _friendly(exc)
            metrics["synthesis_seconds"] = round(time.perf_counter() - synthesis_started, 3)
            self._finalize_utterance(
                feed, metrics, started, error, self._is_superseded(job),
                lambda: self._job_cancelled(job),
            )
        finally:
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - best effort pin release
                _log_error("replay-handle-close", exc, level=logging.DEBUG)

    # -- chapter preparation worker ---------------------------------------------------
    def _do_prepare(self, job: dict) -> None:
        chapter_id = str(job["chapter_id"])
        owner = str(job["owner"])
        cancel = job["cancel"]
        model_id = str(job["model_id"])
        text = str(job["text"])
        voice_id = str(job["voice_id"])
        instruct = str(job.get("instruct", ""))
        generation = job.get("generation")
        started = time.perf_counter()
        queue_wait = _queue_wait_seconds(job)
        _record("playback.queue", chapter_id, seconds=queue_wait)
        dictionary = job.get("dictionary")
        if dictionary is None:
            dictionary, pronunciation_seconds = _snapshot_dictionary()
        else:
            pronunciation_seconds = float(job.get("pronunciation_seconds", 0.0))

        def aborted() -> bool:
            return cancel.is_set() or self._shutdown_event.is_set()

        def mark_cancelled() -> None:
            try:
                self._chapters_store.cancel(owner, chapter_id)
            except Exception:  # noqa: BLE001 - already cancelled/deleted/finished
                pass

        def mark_failed(message: str) -> None:
            try:
                self._chapters_store.fail(chapter_id, message)
            except Exception as exc:  # noqa: BLE001 - chapter may be gone or already failed
                _log_error("prepare-fail-store", exc, level=logging.DEBUG)

        try:
            if aborted():
                mark_cancelled()
                return
            try:
                load_seconds = self._ensure_loaded(model_id, cancel=cancel)
            except Exception as exc:  # noqa: BLE001
                if aborted():
                    mark_cancelled()
                else:
                    mark_failed(_friendly(exc))
                return
            if aborted():
                mark_cancelled()
                return
            adapter = self._adapter
            try:
                voice = {item.id: item for item in adapter.list_voices()}.get(voice_id)
            except Exception as exc:  # noqa: BLE001
                mark_failed(_friendly(exc))
                return
            if voice is None:
                mark_failed("Die gewählte Stimme ist für das aktive Modell nicht verfügbar.")
                return
            model = self._models[model_id]
            segments = segmentation.split_paragraph_spans(text)
            if not segments:
                mark_failed("Bitte zuerst einen Text zum Vorlesen eingeben.")
                return
            spoken_texts = [dictionary.apply(segment) for segment, _start, _end in segments]
            boundary_kinds = list(segmentation.boundaries(text, segments))
            if len(boundary_kinds) != len(segments):
                raise RuntimeError("Segmentgrenzen passen nicht zur Segmentierung.")
            identity = chapter_store.take_identity(
                model, voice_id, instruct, str(getattr(voice, "language", "")),
                text, spoken_texts, dict(generation) if generation else None,
            )
            if aborted():
                mark_cancelled()
                return
            self._chapters_store.begin(chapter_id, identity, segments, boundary_kinds)
            _record(
                "playback.prepare.begin", chapter_id,
                segments=len(segments), characters=len(text), load_seconds=load_seconds,
                queue_wait_seconds=queue_wait, pronunciation_seconds=pronunciation_seconds,
            )
            tracks_chapter_backend = hasattr(adapter, "chapter_backend")
            prepared_backends: set[str] = set()
            # Raw chunks go to the chapter store (replay re-applies speed/pauses); the
            # persisted WAV already contains speed and configured pauses.
            speed = float(job.get("speed", 1.0))
            pauses = job.get("pauses_ms")
            if pauses is None:
                pauses = _validate_pauses(None)
            processor = ChunkProcessor(speed)
            prepared_chunks: list[tuple[bytes, int]] = []
            stopped = False
            for index, (segment, _seg_start, _seg_end) in enumerate(segments):
                if aborted():
                    stopped = True
                    break
                segment_started = time.perf_counter()
                chunks: list[tuple[bytes, int]] = []
                iterator = None
                try:
                    iterator = self._stream_call(
                        adapter, spoken_texts[index], voice, cancel, instruct, generation
                    )
                    for chunk in iterator:
                        if aborted():
                            stopped = True
                            break
                        pcm = bytes(chunk.pcm)
                        rate = int(chunk.sample_rate)
                        if pcm and rate > 0:
                            chunks.append((pcm, rate))
                finally:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass
                if stopped or aborted():
                    stopped = True
                    break
                if not chunks:
                    raise RuntimeError("Synthese lieferte keine Audiodaten.")
                self._chapters_store.append(chapter_id, index, chunks)
                for pcm, rate in chunks:
                    if not pcm:
                        continue
                    processed = processor.process(pcm, rate)
                    if processed:
                        prepared_chunks.append((processed, OUTPUT_RATE))
                if index + 1 < len(segments):
                    boundary = boundary_kinds[index] if index < len(boundary_kinds) else ""
                    pause_ms = _pause_for_boundary(boundary, pauses)
                    if pause_ms > 0:
                        tail = processor.flush()
                        if tail:
                            prepared_chunks.append((tail, OUTPUT_RATE))
                        prepared_chunks.append((b"\x00" * (48 * int(pause_ms)), OUTPUT_RATE))
                if tracks_chapter_backend:
                    prepared_backends.add(_chapter_backend_value(
                        getattr(adapter, "chapter_backend", "unknown")
                    ))
                _record(
                    "playback.prepare.segment", chapter_id,
                    index=index, chunks=len(chunks),
                    bytes=sum(len(pcm) for pcm, _rate in chunks),
                    seconds=time.perf_counter() - segment_started,
                )
            if stopped or aborted():
                mark_cancelled()
                return
            tail = processor.flush()
            if tail:
                prepared_chunks.append((tail, OUTPUT_RATE))
            # Persist before finish so a visible ready chapter always has its prepared file.
            try:
                self.prepared_files.save(text, prepared_chunks, filename=job.get("filename"))
            except Exception as exc:  # noqa: BLE001 - chapter stays ready if file persistence fails
                _log_error("prepared-file-save", exc)
            if tracks_chapter_backend:
                if len(prepared_backends) == 1 and "unknown" not in prepared_backends:
                    prepared_backend = next(iter(prepared_backends))
                else:
                    prepared_backend = "unknown"
                self._chapters_store.finish(chapter_id, backend=prepared_backend)
            else:
                self._chapters_store.finish(chapter_id)
            _record(
                "playback.prepare.finish", chapter_id,
                segments=len(segments), seconds=time.perf_counter() - started,
            )
        except Exception as exc:  # noqa: BLE001
            if aborted():
                mark_cancelled()
            else:
                _log_error("prepare", exc)
                mark_failed(_friendly(exc))
        finally:
            with self._prepare_lock:
                entry = self._prepare_jobs.get(chapter_id)
                if entry is not None and entry[1] is job:
                    self._prepare_jobs.pop(chapter_id, None)

    @classmethod
    def _write_metric(cls, metrics: dict) -> None:
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            try:
                if METRICS_FILE.is_file() and METRICS_FILE.stat().st_size >= cls.METRICS_MAX_BYTES:
                    os.replace(METRICS_FILE, METRICS_FILE.with_name(METRICS_FILE.name + ".1"))
            except OSError:
                pass
            with open(METRICS_FILE, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(metrics, ensure_ascii=False) + "\n")
        except OSError as exc:
            _log_error("metrics-write", exc, level=logging.DEBUG)


def encode_chunk_response(result: dict) -> dict:
    """Convert an AudioFeed result into a JSON-serialisable API response."""
    if result.get("stale"):
        return {"ok": True, "stale": True, "done": True, "pending": False}
    if result.get("pending"):
        return {"ok": True, "pending": True, "done": False, "stale": False}
    if result.get("done"):
        return {"ok": True, "done": True, "pending": False, "stale": False,
                "cancelled": bool(result.get("cancelled")), "error": result.get("error", "")}
    response = {
        "ok": True, "done": False, "pending": False, "stale": False,
        "seq": int(result["seq"]),
        "sample_rate": int(result["sample_rate"]),
        "pcm": base64.b64encode(result["pcm"]).decode("ascii"),
    }
    if result.get("meta") is not None:
        response["segment"] = result["meta"]
    return response
