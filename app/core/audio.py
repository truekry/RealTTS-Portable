"""PCM helpers: sample-rate conversion and a streaming WSOLA time-stretcher (pitch-preserving speed)."""

from __future__ import annotations

import numpy as np

OUTPUT_RATE = 24000


def pcm_duration(pcm: bytes, sample_rate: int) -> float:
    return len(pcm) / 2.0 / float(sample_rate)


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linear-interpolation resampler for mono s16le PCM."""
    if not pcm or src_rate == dst_rate:
        return pcm
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return b""
    count = int(round(samples.size * dst_rate / float(src_rate)))
    if count <= 0:
        return b""
    positions = np.arange(count, dtype=np.float64) * (src_rate / float(dst_rate))
    positions = np.minimum(positions, samples.size - 1.0)
    out = np.interp(positions, np.arange(samples.size, dtype=np.float64), samples)
    return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()


class StreamingTimeStretcher:
    """WSOLA (waveform-similarity overlap-add) that changes tempo without changing pitch.

    Feed s16le mono PCM chunks with feed() and call flush() at the end of the utterance.
    """

    def __init__(self, sample_rate: int, speed: float) -> None:
        self.sample_rate = int(sample_rate)
        self.speed = float(speed)
        if self.speed <= 0:
            raise ValueError("speed must be positive")
        # 20 ms synthesis hop, 40 ms Hann window at 50 % overlap gives constant overlap-add.
        self.hop = max(64, int(round(0.02 * self.sample_rate)))
        self.frame = 2 * self.hop
        self.search = max(32, int(round(0.008 * self.sample_rate)))
        self.window = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(self.frame) / self.frame)).astype(np.float32)
        self._buf = np.zeros(0, dtype=np.float32)
        self._next_pos = 0.0
        self._tail: np.ndarray | None = None
        self._overlap: np.ndarray | None = None
        self._started = False
        self._flushed = False

    @staticmethod
    def _to_float(pcm: bytes) -> np.ndarray:
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0

    @staticmethod
    def _to_pcm(samples: np.ndarray) -> bytes:
        if samples.size == 0:
            return b""
        return np.clip(np.rint(samples * 32768.0), -32768, 32767).astype("<i2").tobytes()

    def _best_candidate(self, lo: int, hi: int, nominal: int) -> int:
        if self._tail is None or hi <= lo:
            return min(max(nominal, lo), hi)
        target = self._tail
        hop = self.hop
        target_norm = float(np.sqrt(np.dot(target, target))) + 1e-9
        search = float(max(1, self.search))
        # One vectorized correlation pass over every candidate window instead of a Python loop.
        span = self._buf[lo: hi + hop]
        correlations = np.correlate(span, target, mode="valid")
        squares = np.cumsum(span.astype(np.float64) ** 2)
        squares = np.concatenate(([0.0], squares))
        norms = np.sqrt(squares[hop:] - squares[:-hop])
        correlations = correlations / (norms * target_norm + 1e-9)
        # Prefer the position nearest to the ideal tempo when matches are equally good
        # (periodic signals have aliases; without this the tempo would drift).
        distances = (np.arange(lo, hi + 1, dtype=np.float64) - nominal) / search
        scores = correlations - 0.15 * distances * distances
        return lo + int(np.argmax(scores))

    def _process(self, final: bool) -> np.ndarray:
        hop, frame, search = self.hop, self.frame, self.search
        out: list[np.ndarray] = []
        real_end = len(self._buf)

        if not self._started:
            needed = frame if final else frame + search
            if len(self._buf) < needed:
                if not final:
                    return np.zeros(0, dtype=np.float32)
                if len(self._buf) < frame:
                    self._buf = np.concatenate((self._buf, np.zeros(frame - len(self._buf), dtype=np.float32)))
            segment = self._buf[:frame]
            windowed = segment * self.window
            out.append(windowed[:hop].copy())
            self._overlap = windowed[hop:].copy()
            self._tail = self._buf[hop:frame].copy()
            self._next_pos = hop * self.speed
            self._started = True

        while True:
            nominal = int(round(self._next_pos))
            if final:
                if nominal >= real_end:
                    break
                if nominal + frame > len(self._buf):
                    pad = nominal + frame - len(self._buf)
                    self._buf = np.concatenate((self._buf, np.zeros(pad, dtype=np.float32)))
            else:
                # Wait until the full similarity search window is available.
                if nominal + frame + search > len(self._buf):
                    break

            lo = max(0, nominal - search)
            hi = min(len(self._buf) - frame, nominal + search)
            candidate = self._best_candidate(lo, hi, nominal)
            segment = self._buf[candidate: candidate + frame]
            windowed = segment * self.window
            out.append(windowed[:hop] + self._overlap)
            self._overlap = windowed[hop:].copy()
            self._tail = self._buf[candidate + hop: candidate + frame].copy()
            # Advance along the ideal output-timeline position, not the matched position, so the
            # tempo stays exact (phase alignment is handled by the search, not by drifting).
            self._next_pos = nominal + hop * self.speed

            if not final:
                drop = int(round(self._next_pos)) - search - 2 * hop
                if drop > 4 * hop:
                    self._buf = self._buf[drop:]
                    self._next_pos -= drop
                    real_end -= drop

        if final:
            if self._overlap is not None:
                out.append(self._overlap)
                self._overlap = None
            self._buf = np.zeros(0, dtype=np.float32)

        if not out:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(out)

    def feed(self, pcm: bytes) -> bytes:
        samples = self._to_float(pcm)
        if samples.size:
            if self._buf.size:
                self._buf = np.concatenate((self._buf, samples))
            else:
                self._buf = samples.copy()
        return self._to_pcm(self._process(final=False))

    def flush(self) -> bytes:
        if self._flushed:
            return b""
        self._flushed = True
        return self._to_pcm(self._process(final=True))


def time_stretch_pcm(pcm: bytes, sample_rate: int, speed: float) -> bytes:
    """Non-streaming helper used by tests and diagnostics."""
    if abs(speed - 1.0) < 1e-6 or not pcm:
        return pcm
    stretcher = StreamingTimeStretcher(sample_rate, speed)
    return stretcher.feed(pcm) + stretcher.flush()


class ChunkProcessor:
    """Per-utterance audio preparation for client playback.

    Converts engine chunks to 24 kHz mono s16le and applies the current speaking speed with
    WSOLA. The speed may change on the fly; a new speed takes effect from the next chunk.
    """

    def __init__(self, speed: float = 1.0) -> None:
        self._speed = max(0.5, min(2.0, float(speed)))
        self._stretcher: StreamingTimeStretcher | None = None
        self._stretcher_speed: float | None = None

    @property
    def speed(self) -> float:
        return self._speed

    def set_speed(self, speed: float) -> None:
        self._speed = max(0.5, min(2.0, float(speed)))

    def process(self, pcm: bytes, sample_rate: int) -> bytes:
        if not pcm:
            return b""
        pcm24 = resample_pcm16(pcm, sample_rate, OUTPUT_RATE)
        if not pcm24:
            return b""
        if abs(self._speed - 1.0) < 1e-6:
            if self._stretcher is not None:
                tail = self._stretcher.flush()
                self._stretcher = None
                self._stretcher_speed = None
                return tail + pcm24
            return pcm24
        prefix = b""
        if self._stretcher is None or self._stretcher_speed is None or abs(self._stretcher_speed - self._speed) > 1e-6:
            if self._stretcher is not None:
                prefix = self._stretcher.flush()
            self._stretcher = StreamingTimeStretcher(OUTPUT_RATE, self._speed)
            self._stretcher_speed = self._speed
        return prefix + self._stretcher.feed(pcm24)

    def flush(self) -> bytes:
        if self._stretcher is not None:
            tail = self._stretcher.flush()
            self._stretcher = None
            self._stretcher_speed = None
            return tail
        return b""
