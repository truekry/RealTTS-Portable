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
import os
import queue
import threading
import time
from collections import deque

from engines.registry import create_engine
from . import pronunciation
from .audio import OUTPUT_RATE, ChunkProcessor
from .paths import LOGS_DIR, METRICS_FILE, ROOT
from .segmentation import split_text_spans
from .util import format_seconds


def _friendly(exc: BaseException) -> str:
    if isinstance(exc, RuntimeError):
        return str(exc).strip() or exc.__class__.__name__
    return f"Unerwarteter Fehler: {exc}"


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

    def __init__(self, models: list[dict], callbacks: PlaybackCallbacks | None = None) -> None:
        self._models = {model["id"]: model for model in models}
        self.callbacks = callbacks or PlaybackCallbacks()
        self._commands: queue.Queue = queue.Queue()
        self._cond = threading.Condition()
        self._cancel = threading.Event()
        self._pause_flag = False
        self._speed = 1.0
        self._speed_lock = threading.Lock()
        self._feed_lock = threading.Lock()
        self._feed: AudioFeed | None = None
        self._pending_utterance: str | None = None
        self._adapter = None
        self._loaded_model_id: str | None = None
        self._state_lock = threading.Lock()
        self._state = "idle"
        self._thread = threading.Thread(target=self._run, name="tts-worker", daemon=True)
        self._thread.start()

    # -- public, non-blocking API -------------------------------------------------
    def speak(self, model_id: str, text: str, voice_id: str, speed: float, instruct: str = "",
              utterance_id: str | None = None) -> str:
        utterance_id = str(utterance_id or f"u{int(time.time() * 1000)}")
        self._cancel.clear()
        with self._feed_lock:
            self._pending_utterance = utterance_id
        self._commands.put(("speak", {
            "model_id": model_id, "text": text, "voice_id": voice_id,
            "speed": float(speed), "instruct": str(instruct or ""), "utterance_id": utterance_id,
        }))
        return utterance_id

    def preload(self, model_id: str) -> None:
        # A stale Stop flag from an earlier utterance must not block a fresh activation.
        self._cancel.clear()
        self._commands.put(("preload", model_id))

    def unload(self, wait: bool = False) -> bool:
        done = threading.Event()
        self._commands.put(("unload", done))
        if not wait:
            return True
        return done.wait(self.UNLOAD_TIMEOUT_SECONDS)

    def _control_adapter(self, method: str) -> None:
        adapter = self._adapter
        fn = getattr(adapter, method, None) if adapter is not None else None
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001 - optional engine pause support
                logging.debug("Adapter.%s fehlgeschlagen", method, exc_info=True)

    def pause(self) -> None:
        with self._cond:
            self._pause_flag = True
            self._cond.notify_all()
        self._control_adapter("pause")

    def resume(self) -> None:
        with self._cond:
            self._pause_flag = False
            self._cond.notify_all()
        self._control_adapter("resume")

    def stop(self) -> None:
        self._cancel.set()
        with self._cond:
            was_paused = self._pause_flag
            self._pause_flag = False
            self._cond.notify_all()
        if was_paused:
            self._control_adapter("resume")
        with self._feed_lock:
            feed = self._feed
        if feed is not None:
            feed.cancel()

    def set_speed(self, speed: float) -> None:
        with self._speed_lock:
            self._speed = max(0.5, min(2.0, float(speed)))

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
        self._cancel.set()
        with self._cond:
            was_paused = self._pause_flag
            self._pause_flag = False
            self._cond.notify_all()
        if was_paused:
            self._control_adapter("resume")
        with self._feed_lock:
            feed = self._feed
        if feed is not None:
            feed.cancel()
        self._commands.put(("shutdown",))
        self._thread.join(timeout=6.0)

    # -- worker thread --------------------------------------------------------------
    def _emit_state(self, state: str) -> None:
        with self._state_lock:
            self._state = state
        self.callbacks.on_state(state)

    def _run(self) -> None:
        while True:
            command = self._commands.get()
            kind = command[0]
            if kind == "shutdown":
                break
            if kind == "speak":
                self._do_speak(command[1])
            elif kind == "preload":
                self._do_preload(command[1])
            elif kind == "unload":
                done = command[1] if len(command) > 1 else None
                try:
                    self._do_unload(announce=True)
                finally:
                    if done is not None:
                        done.set()
        self._do_unload()

    def _do_unload(self, announce: bool = False) -> None:
        adapter = self._adapter
        self._adapter = None
        self._loaded_model_id = None
        if adapter is not None:
            try:
                adapter.unload()
            except Exception:
                logging.exception("Engine konnte nicht entladen werden")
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

    def _do_preload(self, model_id: str) -> None:
        if self._cancel.is_set():
            self._emit_state("idle")
            return
        self._emit_state("loading")
        try:
            self._ensure_loaded(model_id, cancel=self._cancel)
        except Exception as exc:  # noqa: BLE001
            if not self._cancel.is_set():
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
                self._pending_utterance = None
        self.callbacks.on_error(message)
        self._emit_state("idle")

    def _wait_for_client_finish(self, feed: AudioFeed, audio_seconds: float) -> bool:
        """Wait until the browser reports that playback ended. Returns True if cancelled."""
        previous = time.monotonic()
        waited_running = 0.0
        waited_paused = 0.0
        limit = audio_seconds + self.CLIENT_FINISH_GRACE_SECONDS
        while True:
            if feed.finished_event.wait(0.1):
                break
            if self._cancel.is_set():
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
        return self._cancel.is_set()

    def _wait_while_paused(self, feed: AudioFeed) -> bool:
        """Block synthesis while playback is paused; False when cancelled or feed is gone."""
        while True:
            with self._cond:
                if self._cancel.is_set():
                    return False
                if not self._pause_flag:
                    return True
                self._cond.wait(0.1)
            if feed.cancelled or feed.error:
                return False

    def _finish_cancelled(self, feed: AudioFeed) -> None:
        feed.close(cancelled=True)
        with self._feed_lock:
            if self._feed is feed:
                self._feed = None
            self._pending_utterance = None
        self.callbacks.on_status("Wiedergabe gestoppt.")
        self._emit_state("idle")

    def _do_speak(self, job: dict) -> None:
        started = time.perf_counter()
        with self._cond:
            self._pause_flag = False
            self._cond.notify_all()

        model_id = str(job["model_id"])
        text = str(job["text"])
        voice_id = str(job["voice_id"])
        speed = float(job["speed"])
        instruct = str(job.get("instruct", ""))
        utterance_id = str(job["utterance_id"])
        self.set_speed(speed)
        buffer_seconds = float(self._models[model_id].get("playback_buffer_seconds", self.MAX_BUFFER_SECONDS))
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
        if self._cancel.is_set():
            # Stop was pressed before loading started: do not load the model.
            self._finish_cancelled(feed)
            return

        self._emit_state("loading")
        try:
            load_seconds = self._ensure_loaded(model_id, cancel=self._cancel)
        except Exception as exc:  # noqa: BLE001
            if self._cancel.is_set():
                self._finish_cancelled(feed)
            else:
                self._fail(_friendly(exc), feed)
            return
        if self._cancel.is_set():
            self._finish_cancelled(feed)
            return

        adapter = self._adapter
        voices = {voice.id: voice for voice in adapter.list_voices()}
        voice = voices.get(voice_id)
        if voice is None:
            self._fail("Die gewählte Stimme ist für das aktive Modell nicht verfügbar.", feed)
            return
        seg = self._models[model_id].get("segmentation") or {}
        segments = split_text_spans(
            text,
            max_chars=int(seg.get("max_chars", 220)),
            first_max_chars=int(seg.get("first_max_chars", 140)),
        )
        if not segments:
            self._fail("Bitte zuerst einen Text zum Vorlesen eingeben.", feed)
            return
        try:
            dictionary = pronunciation.compile_dictionary(pronunciation.list_entries())
        except pronunciation.PronunciationError as exc:
            logging.warning("Aussprache-Wörterbuch nicht lesbar: %s", exc)
            dictionary = pronunciation.compile_dictionary([])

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
            "first_chunk_seconds": None,
            "first_audio_seconds": None,
            "synthesis_seconds": None,
            "audio_seconds": 0.0,
            "total_seconds": None,
            "cancelled": False,
            "playback": "browser",
        }
        processor = ChunkProcessor(self.current_speed())
        error: str | None = None
        last_meta: dict | None = None
        synthesis_started = time.perf_counter()
        try:
            aborted = False
            for seg_index, (segment, seg_start, seg_end) in enumerate(segments):
                if self._cancel.is_set():
                    break
                if not self._wait_while_paused(feed):
                    aborted = True
                    break
                last_meta = {"index": seg_index, "start": seg_start, "end": seg_end, "text": segment}
                spoken_segment = dictionary.apply(segment)
                iterator = adapter.synthesize_stream(spoken_segment, voice, self._cancel, instruct)
                try:
                    while True:
                        if self._cancel.is_set():
                            break
                        if not self._wait_while_paused(feed):
                            aborted = True
                            break
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            break
                        if not self._wait_while_paused(feed):
                            aborted = True
                            break
                        processor.set_speed(self.current_speed())
                        processed = processor.process(chunk.pcm, chunk.sample_rate)
                        if not processed:
                            continue
                        if metrics["first_chunk_seconds"] is None:
                            metrics["first_chunk_seconds"] = round(time.perf_counter() - started, 3)
                        if not feed.push(processed, OUTPUT_RATE, last_meta):
                            aborted = True
                            break
                        metrics["audio_seconds"] += len(processed) / 2.0 / OUTPUT_RATE
                finally:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass
                if aborted:
                    break
            tail = processor.flush()
            if tail and not self._cancel.is_set() and not aborted:
                if feed.push(tail, OUTPUT_RATE, last_meta):
                    metrics["audio_seconds"] += len(tail) / 2.0 / OUTPUT_RATE
        except Exception as exc:  # noqa: BLE001
            logging.exception("Synthese fehlgeschlagen")
            error = _friendly(exc)
        if error is None and feed.error:
            error = feed.error
        metrics["synthesis_seconds"] = round(time.perf_counter() - synthesis_started, 3)

        cancelled = self._cancel.is_set() or feed.cancelled
        if error is not None:
            feed.close(cancelled=True, error=error)
        elif cancelled:
            feed.close(cancelled=True)
        else:
            feed.close()  # production finished; browser still plays queued chunks
            cancelled = self._wait_for_client_finish(feed, metrics["audio_seconds"])
            if cancelled:
                feed.cancel()
        if cancelled and error is None:
            # Let the browser know promptly that the utterance was stopped.
            feed.close(cancelled=True)

        first_fetch = feed.first_fetch_time
        metrics["first_audio_seconds"] = round(first_fetch - started, 3) if first_fetch else None
        metrics["cancelled"] = bool(cancelled)
        metrics["audio_seconds"] = round(metrics["audio_seconds"], 3)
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

        if error is not None:
            self.callbacks.on_error(error)
        elif cancelled:
            self.callbacks.on_status("Wiedergabe gestoppt.")
        else:
            self.callbacks.on_status("Fertig vorgelesen.")
        self._emit_state("idle")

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
        except OSError:
            logging.debug("Messwerte konnten nicht geschrieben werden", exc_info=True)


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
