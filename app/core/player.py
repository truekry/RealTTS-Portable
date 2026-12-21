"""PyAudio callback player: 24 kHz mono s16 output, pause/resume/stop, gain and live tempo."""

from __future__ import annotations

import logging
import threading
import time

import numpy as np
import pyaudio

from .audio import OUTPUT_RATE, StreamingTimeStretcher, resample_pcm16


class AudioPlayerError(RuntimeError):
    pass


def _apply_volume(data: bytes, volume: float) -> bytes:
    samples = np.frombuffer(data, dtype="<i2").astype(np.float32) * float(volume)
    return np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()


class AudioPlayer:
    FRAMES_PER_BUFFER = 1024  # ~42.7 ms at 24 kHz

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._buffer = bytearray()
        self._paused = False
        self._stopping = True
        self._volume = 0.8
        self._speed = 1.0
        self._stretcher: StreamingTimeStretcher | None = None
        self._input_done = False
        self._drained_event = threading.Event()
        self._first_audio_time: float | None = None
        self._last_callback_time = time.perf_counter()
        self._pa = pyaudio.PyAudio()
        try:
            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=OUTPUT_RATE,
                output=True,
                frames_per_buffer=self.FRAMES_PER_BUFFER,
                stream_callback=self._callback,
                start=False,
            )
            self._stream.start_stream()
        except Exception as exc:
            try:
                self._pa.terminate()
            finally:
                self._pa = None
            raise AudioPlayerError(
                "Kein Audio-Ausgabegerät verfügbar oder PortAudio-Fehler: " f"{exc}"
            ) from exc

    # -- PortAudio callback thread -----------------------------------------
    def _callback(self, in_data, frame_count, time_info, status_flags):
        needed = frame_count * 2
        drained = False
        has_audio = False
        with self._lock:
            self._last_callback_time = time.perf_counter()
            volume = self._volume
            if not self._paused and not self._stopping and self._buffer:
                available = min(len(self._buffer), needed)
                data = bytes(self._buffer[:available])
                del self._buffer[:available]
                has_audio = True
                if self._first_audio_time is None:
                    self._first_audio_time = time.perf_counter()
                if len(data) < needed:
                    data += bytes(needed - len(data))
                if len(self._buffer) == 0 and self._input_done:
                    drained = True
            else:
                data = bytes(needed)
        if has_audio and volume != 1.0:
            data = _apply_volume(data, volume)
        if drained:
            self._drained_event.set()
        return (data, pyaudio.paContinue)

    # -- worker API ---------------------------------------------------------
    def begin_utterance(self) -> None:
        with self._lock:
            self._buffer.clear()
            self._stretcher = None
            self._paused = False
            self._stopping = False
            self._input_done = False
            self._first_audio_time = None
            self._drained_event.clear()

    def feed(self, pcm: bytes, sample_rate: int) -> None:
        if not pcm:
            return
        pcm24 = resample_pcm16(pcm, sample_rate, OUTPUT_RATE)
        if not pcm24:
            return
        with self._lock:
            speed = self._speed
            if abs(speed - 1.0) > 1e-6:
                if self._stretcher is None or abs(self._stretcher.speed - speed) > 1e-6:
                    if self._stretcher is not None:
                        tail = self._stretcher.flush()
                        if tail:
                            self._buffer.extend(tail)
                    self._stretcher = StreamingTimeStretcher(OUTPUT_RATE, speed)
                out = self._stretcher.feed(pcm24)
            else:
                out = pcm24
                if self._stretcher is not None:
                    self._buffer.extend(self._stretcher.flush())
                    self._stretcher = None
            if out:
                self._buffer.extend(out)

    def finish_utterance(self) -> None:
        with self._lock:
            if self._stretcher is not None:
                tail = self._stretcher.flush()
                if tail:
                    self._buffer.extend(tail)
                self._stretcher = None
            self._input_done = True
            if not self._buffer and not self._paused:
                self._drained_event.set()

    def pause(self) -> None:
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            self._paused = False
            self._input_done = False
            self._buffer.clear()
            self._stretcher = None
            self._drained_event.clear()

    # -- status -------------------------------------------------------------
    def buffered_seconds(self) -> float:
        with self._lock:
            return len(self._buffer) / 2.0 / OUTPUT_RATE

    def set_volume(self, volume: float) -> None:
        with self._lock:
            self._volume = max(0.0, min(1.0, float(volume)))

    def set_speed(self, speed: float) -> None:
        with self._lock:
            self._speed = max(0.5, min(2.0, float(speed)))

    @property
    def first_audio_time(self) -> float | None:
        with self._lock:
            return self._first_audio_time

    @property
    def last_callback_time(self) -> float:
        with self._lock:
            return self._last_callback_time

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def wait_drained(self, timeout: float = 0.05) -> bool:
        return self._drained_event.wait(timeout)

    def shutdown(self) -> None:
        try:
            with self._lock:
                self._stopping = True
                self._buffer.clear()
            if self._stream is not None:
                try:
                    self._stream.stop_stream()
                finally:
                    self._stream.close()
        except Exception:
            logging.exception("Audio-Stream konnte nicht sauber geschlossen werden")
        finally:
            self._stream = None
            if self._pa is not None:
                try:
                    self._pa.terminate()
                finally:
                    self._pa = None
