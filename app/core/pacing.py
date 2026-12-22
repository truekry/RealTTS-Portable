"""Pure pacing and capacity decisions for the Balanced playback mode.

This module never sleeps, starts engines or touches I/O. ``Pacer`` is created once
per Balanced job and shared between the browser-telemetry thread and the playback
worker thread; the caller owns the cancellable wait loop that periodically calls
``should_wait(..., waiting=True)``.

Experimental waits are locked by default (``Pacer()``).  The regression traces
show that the reserve-matching policy can extend a sustained slowdown gap; the
playback integration must opt in explicitly with ``Pacer(experimental=True)``
only after physical validation.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass

SHORT_WINDOW_SECONDS = 60.0
LONG_WINDOW_SECONDS = 300.0
MIN_MATCHED_SEGMENTS = 20
MIN_MATCHED_OUTPUT_SECONDS = 60.0
TRIAL_ENTER_MAX_R = 0.80
TRIAL_EXIT_MAX_R = 0.90
MIN_LOW_WATERMARK_SECONDS = 24.0
HIGH_WATERMARK_DELTA_SECONDS = 6.0
FEEDBACK_STALE_SECONDS = 3.0
RECENT_GAP_SECONDS = 60.0
MAX_FEEDBACK_SECONDS = 3600.0
WAIT_REFRESH_SECONDS = 0.25


def _as_seconds(value, *, allow_zero: bool = True, maximum: float | None = None) -> float | None:
    """Return a finite non-negative float, or None for invalid input."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0.0:
        return None
    if not allow_zero and number == 0.0:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def _as_count(value) -> int | None:
    """Return a finite non-negative integer count, or None for invalid input."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, float) or not math.isfinite(value) or value < 0.0:
        return None
    if not value.is_integer():
        return None
    return int(value)


def _require_seconds(value, name: str, *, allow_zero: bool = True) -> float:
    number = _as_seconds(value, allow_zero=allow_zero)
    if number is None:
        raise ValueError(f"{name} must be a finite non-negative number")
    return number


def capacity_ratio(active_seconds: float, speech_seconds: float) -> float:
    """Active production wall seconds per playable post-speed speech second."""
    active = _require_seconds(active_seconds, "active_seconds")
    speech = _require_seconds(speech_seconds, "speech_seconds", allow_zero=False)
    return active / speech


def minimum_initial_wait(production_seconds, available_seconds) -> float:
    """Minimum initial wait for a known trace.

    ``production_seconds`` holds successive production durations C and
    ``available_seconds`` the corresponding playable durations A including
    scheduled pauses.  Returns max_i(sum(C[:i + 1]) - sum(A[:i]), 0).
    """
    production = [_require_seconds(value, "production_seconds") for value in production_seconds]
    available = [_require_seconds(value, "available_seconds") for value in available_seconds]
    if len(production) != len(available):
        raise ValueError("production_seconds and available_seconds must have the same length")
    cumulative_production = 0.0
    available_before = 0.0
    wait = 0.0
    for produced, playable in zip(production, available):
        cumulative_production += produced
        wait = max(wait, cumulative_production - available_before)
        available_before += playable
    return wait


@dataclass(frozen=True)
class _Sample:
    active: float
    speech: float
    next_output: float


class Pacer:
    """Thread-safe decision state for one Balanced job.

    ``clock`` is an injectable monotonic clock returning seconds.  ``feedback``
    accepts browser telemetry (one report per second in the real client) and
    returns False for stale, malformed or out-of-order reports.  ``observe`` is
    called once per finished native segment.  ``observe`` expects
    ``first_output_seconds`` to be the full WAV completion for whole-WAV engines
    and the first usable output for streaming engines; ``stall_seconds`` is the
    additional inter-chunk stall sum (0 for whole-WAV engines).
    """

    def __init__(self, clock=None, *, experimental: bool = False) -> None:
        self._clock = time.monotonic if clock is None else clock
        self._experimental = bool(experimental)
        self._lock = threading.Lock()
        self._samples: deque[_Sample] = deque()
        self._latencies: deque[float] = deque()
        self._segment_count = 0
        self._output_seconds = 0.0
        self._retained_speech = 0.0
        self._trial_active = False
        self._cumulative_deficits = 0.0
        self._last_gap_time: float | None = None
        self._last_gaps_reported = 0
        self._last_report_seq: int | None = None
        self._last_seq_seen: int | None = None
        self._lead = 0.0
        self._pending = 0.0
        self._suspended = False
        self._report_time: float | None = None
        self._last_reserve: float | None = None
        self._last_decision = "idle"

    # -- public API -----------------------------------------------------------
    def feedback(self, report_seq, lead, pending, last_seq, suspended, gaps) -> bool:
        """Validate and accept one browser telemetry report.

        ``lead`` and ``pending`` are browser-held seconds.  ``gaps`` is the
        strictly cumulative non-negative gap counter for the utterance; only an
        increase starts the underrun cooldown and it never contributes to the
        deficit seconds used for the watermark.
        """
        if isinstance(report_seq, bool) or not isinstance(report_seq, int) or report_seq < 0:
            return False
        if isinstance(last_seq, bool) or not isinstance(last_seq, int) or last_seq < 0:
            return False
        if not isinstance(suspended, bool):
            return False
        lead_value = _as_seconds(lead, maximum=MAX_FEEDBACK_SECONDS)
        pending_value = _as_seconds(pending, maximum=MAX_FEEDBACK_SECONDS)
        gaps_value = _as_count(gaps)
        if lead_value is None or pending_value is None or gaps_value is None:
            return False
        with self._lock:
            if self._last_report_seq is not None and report_seq <= self._last_report_seq:
                return False
            if self._last_seq_seen is not None and last_seq < self._last_seq_seen:
                return False
            if gaps_value < self._last_gaps_reported:
                return False
            now = float(self._clock())
            self._last_report_seq = report_seq
            self._last_seq_seen = last_seq
            self._lead = lead_value
            self._pending = pending_value
            self._suspended = suspended
            self._report_time = now
            if gaps_value > self._last_gaps_reported:
                self._last_gap_time = now
                self._trial_active = False
            self._last_gaps_reported = gaps_value
            self._refresh_trial(now)
            return True

    def observe(self, active_seconds, speech_seconds, first_output_seconds, stall_seconds) -> None:
        """Record one finished, matched native segment.

        A segment whose active production time exceeds its playable speech
        duration contributes that difference in seconds to the observed
        cumulative production deficit used by the low watermark.
        """
        active = _require_seconds(active_seconds, "active_seconds")
        speech = _require_seconds(speech_seconds, "speech_seconds", allow_zero=False)
        first_output = _require_seconds(first_output_seconds, "first_output_seconds")
        stall = _require_seconds(stall_seconds, "stall_seconds")
        next_output = first_output + stall
        deficit = max(0.0, active - speech)
        with self._lock:
            now = float(self._clock())
            self._samples.append(_Sample(active=active, speech=speech, next_output=next_output))
            self._latencies.append(next_output)
            self._segment_count += 1
            self._output_seconds += speech
            self._cumulative_deficits += deficit
            self._retained_speech += speech
            while len(self._samples) > 1 and self._retained_speech > LONG_WINDOW_SECONDS:
                removed = self._samples.popleft()
                self._retained_speech -= removed.speech
            self._refresh_trial(now)

    def reset(self) -> None:
        """Reset capacity and latency estimates after a speed or backend change.

        Telemetry sequence cursors stay monotonic; the current reserve is
        invalidated until a fresh report arrives.
        """
        with self._lock:
            self._samples.clear()
            self._latencies.clear()
            self._segment_count = 0
            self._output_seconds = 0.0
            self._retained_speech = 0.0
            self._trial_active = False
            self._cumulative_deficits = 0.0
            self._last_gap_time = None
            self._lead = 0.0
            self._pending = 0.0
            self._suspended = False
            self._report_time = None
            self._last_reserve = None
            self._last_decision = "reset"

    def should_wait(self, feed_seconds, capacity_seconds, waiting: bool = False) -> bool:
        """Return True if the playback worker should idle before the next request."""
        if not isinstance(waiting, bool):
            return False
        feed = _as_seconds(feed_seconds, maximum=MAX_FEEDBACK_SECONDS)
        capacity = _as_seconds(capacity_seconds, allow_zero=False, maximum=MAX_FEEDBACK_SECONDS)
        if feed is None or capacity is None:
            return False
        with self._lock:
            if not self._experimental:
                self._last_decision = "locked"
                return False
            now = float(self._clock())
            self._refresh_trial(now)
            if not self._trial_active:
                self._last_decision = "ineligible"
                return False
            if not self._feedback_fresh(now):
                self._last_decision = "stale"
                return False
            if self._suspended:
                self._last_decision = "suspended"
                return False
            p95, jitter, deficits = self._latency_stats()
            required = p95 + jitter + deficits
            low = max(MIN_LOW_WATERMARK_SECONDS, required)
            high = low + HIGH_WATERMARK_DELTA_SECONDS
            if high > capacity:
                self._last_decision = "no_capacity"
                return False
            reserve = self._reserve(now, feed)
            self._last_reserve = reserve
            r_short = self._window_ratio(SHORT_WINDOW_SECONDS)
            r_long = self._window_ratio(LONG_WINDOW_SECONDS)
            if reserve <= required or r_short >= 1.0 or r_long >= 1.0:
                self._last_decision = "deficit_forecast"
                return False
            if waiting:
                if reserve > low:
                    self._last_decision = "hold"
                    return True
                self._last_decision = "release"
                return False
            if reserve >= high:
                self._last_decision = "wait"
                return True
            self._last_decision = "produce"
            return False

    def snapshot(self) -> dict:
        """Return a consistent copy of the pacer state for diagnostics and tests."""
        with self._lock:
            now = float(self._clock())
            self._refresh_trial(now)
            r_short, coverage_short = self._window_stats(SHORT_WINDOW_SECONDS)
            r_long, coverage_long = self._window_stats(LONG_WINDOW_SECONDS)
            p95, jitter, deficits = self._latency_stats()
            required = p95 + jitter + deficits
            low = max(MIN_LOW_WATERMARK_SECONDS, required)
            age = None if self._report_time is None else max(0.0, now - self._report_time)
            return {
                "experimental": self._experimental,
                "segments": self._segment_count,
                "output_seconds": self._output_seconds,
                "r_short": r_short,
                "coverage_short": coverage_short,
                "r_long": r_long,
                "coverage_long": coverage_long,
                "p95_next_output": p95,
                "jitter": jitter,
                "cumulative_deficits": deficits,
                "low_watermark": low,
                "high_watermark": low + HIGH_WATERMARK_DELTA_SECONDS,
                "trial_active": self._trial_active,
                "recent_gap": self._recent_gap(now),
                "feedback_age": age,
                "feedback_stale": not self._feedback_fresh(now),
                "suspended": self._suspended,
                "last_report_seq": self._last_report_seq,
                "last_seq": self._last_seq_seen,
                "gap_count": self._last_gaps_reported,
                "last_reserve": self._last_reserve,
                "decision": self._last_decision,
            }

    # -- internals (called with the lock held) --------------------------------
    def _feedback_fresh(self, now: float) -> bool:
        if self._report_time is None:
            return False
        return (now - self._report_time) <= FEEDBACK_STALE_SECONDS

    def _recent_gap(self, now: float) -> bool:
        if self._last_gap_time is None:
            return False
        return (now - self._last_gap_time) < RECENT_GAP_SECONDS

    def _refresh_trial(self, now: float) -> None:
        r_short = self._window_ratio(SHORT_WINDOW_SECONDS)
        r_long = self._window_ratio(LONG_WINDOW_SECONDS)
        recent_gap = self._recent_gap(now)
        if self._trial_active:
            if (recent_gap or r_short > TRIAL_EXIT_MAX_R
                    or r_long > TRIAL_EXIT_MAX_R):
                self._trial_active = False
            return
        if (self._segment_count >= MIN_MATCHED_SEGMENTS
                and self._output_seconds >= MIN_MATCHED_OUTPUT_SECONDS
                and not recent_gap
                and r_short < TRIAL_ENTER_MAX_R
                and r_long < TRIAL_ENTER_MAX_R):
            self._trial_active = True

    def _window_stats(self, window: float) -> tuple[float, float]:
        remaining = window
        active = 0.0
        speech = 0.0
        for sample in reversed(self._samples):
            if remaining <= 0.0:
                break
            take = sample.speech if sample.speech <= remaining else remaining
            fraction = take / sample.speech
            active += sample.active * fraction
            speech += take
            remaining -= take
        ratio = active / speech if speech > 0.0 else 0.0
        coverage = min(1.0, self._output_seconds / window) if window > 0.0 else 0.0
        return ratio, coverage

    def _window_ratio(self, window: float) -> float:
        return self._window_stats(window)[0]

    def _latency_stats(self) -> tuple[float, float, float]:
        if not self._latencies:
            return 0.0, 0.0, self._cumulative_deficits
        values = sorted(self._latencies)
        count = len(values)
        index = max(0, min(count - 1, math.ceil(0.95 * count) - 1))
        p95 = values[index]
        middle = count // 2
        if count % 2:
            median = values[middle]
        else:
            median = 0.5 * (values[middle - 1] + values[middle])
        jitter = max(0.0, p95 - median)
        return p95, jitter, self._cumulative_deficits

    def _reserve(self, now: float, feed_seconds: float) -> float:
        elapsed = 0.0
        if not self._suspended and self._report_time is not None:
            elapsed = max(0.0, now - self._report_time)
        client = max(0.0, self._lead + self._pending - elapsed)
        return client + feed_seconds
