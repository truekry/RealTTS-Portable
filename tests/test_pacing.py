"""Tests for pure Balanced capacity/pacing decisions and regression traces.

Run: python tests/test_pacing.py
"""

from __future__ import annotations

import math
import sys
import threading
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import pacing  # noqa: E402
from core.pacing import (  # noqa: E402
    LONG_WINDOW_SECONDS,
    SHORT_WINDOW_SECONDS,
    Pacer,
    capacity_ratio,
    minimum_initial_wait,
)


class FakeClock:
    """Deterministic monotonic clock for tests."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _qualified_pacer(*, experimental: bool = True, active: float = 2.5,
                     speech: float = 4.0, count: int = 20):
    clock = FakeClock(1000.0)
    pacer = Pacer(clock=clock, experimental=experimental)
    for _ in range(count):
        pacer.observe(active, speech, active, 0.0)
        clock.advance(active)
    return pacer, clock


def _add_samples(pacer: Pacer, *, count: int, active: float, speech: float) -> None:
    for _ in range(count):
        pacer.observe(active, speech, active, 0.0)


class CapacityCalculationTests(unittest.TestCase):
    def test_capacity_ratio_is_active_over_post_speed_speech(self) -> None:
        self.assertAlmostEqual(capacity_ratio(2.6, 4.0), 0.65)
        self.assertAlmostEqual(capacity_ratio(0.0, 4.0), 0.0)
        self.assertAlmostEqual(capacity_ratio(5.25, 5.0), 1.05)

    def test_capacity_ratio_rejects_invalid_values(self) -> None:
        for active, speech in (
            (-1.0, 4.0), (1.0, 0.0), (1.0, -1.0), (True, 4.0),
            (float("nan"), 4.0), (float("inf"), 4.0), (1.0, float("inf")),
        ):
            with self.subTest(active=active, speech=speech):
                with self.assertRaises(ValueError):
                    capacity_ratio(active, speech)

    def test_minimum_initial_wait_whole_wav_sequence(self) -> None:
        # C = [2,2,2], A = [3,3,3]: diffs are 2, 1, 0.
        self.assertAlmostEqual(minimum_initial_wait([2.0, 2.0, 2.0], [3.0, 3.0, 3.0]), 2.0)

    def test_minimum_initial_wait_includes_known_pause(self) -> None:
        # A = [1,10] contains a scheduled pause in the second interval.
        self.assertAlmostEqual(minimum_initial_wait([2.0, 2.0], [1.0, 10.0]), 3.0)

    def test_minimum_initial_wait_streaming_arrivals(self) -> None:
        self.assertAlmostEqual(
            minimum_initial_wait([0.5, 0.5, 2.0], [1.0, 1.0, 1.0]), 1.0
        )

    def test_minimum_initial_wait_empty_and_invalid(self) -> None:
        self.assertEqual(minimum_initial_wait([], []), 0.0)
        with self.assertRaises(ValueError):
            minimum_initial_wait([1.0], [])
        with self.assertRaises(ValueError):
            minimum_initial_wait([-1.0], [2.0])
        with self.assertRaises(ValueError):
            minimum_initial_wait([float("nan")], [2.0])
        with self.assertRaises(ValueError):
            minimum_initial_wait([True], [2.0])


class FeedbackValidationTests(unittest.TestCase):
    def test_accepts_valid_report(self) -> None:
        clock = FakeClock(500.0)
        pacer = Pacer(clock=clock)
        self.assertTrue(pacer.feedback(1, 1.5, 2.5, 7, False, 0.0))
        snap = pacer.snapshot()
        self.assertEqual(snap["last_report_seq"], 1)
        self.assertEqual(snap["last_seq"], 7)
        self.assertFalse(snap["feedback_stale"])
        self.assertFalse(snap["suspended"])

    def test_rejects_stale_and_out_of_order_reports(self) -> None:
        clock = FakeClock(500.0)
        pacer = Pacer(clock=clock)
        self.assertTrue(pacer.feedback(1, 1.0, 2.0, 5, False, 0.0))
        before = pacer.snapshot()
        for report in (
            (1, 1.0, 2.0, 5, False, 0.0),
            (0, 1.0, 2.0, 5, False, 0.0),
            (2, 1.0, 2.0, 4, False, 0.0),  # last_seq went backwards
        ):
            with self.subTest(report=report):
                self.assertFalse(pacer.feedback(*report))
                after = pacer.snapshot()
                self.assertEqual(after["last_report_seq"], before["last_report_seq"])
                self.assertEqual(after["last_seq"], before["last_seq"])
        self.assertTrue(pacer.feedback(2, 0.0, 0.0, 5, False, 0.0))
        self.assertTrue(pacer.feedback(3, 0.0, 0.0, 6, True, 0.0))

    def test_rejects_malformed_fields_without_mutation(self) -> None:
        valid = [2, 1.0, 2.0, 4, False, 0.0]
        bad_values = [
            (0, True), (0, -1), (0, 1.5), (0, "2"), (0, None),
            (1, -0.1), (1, float("nan")), (1, float("inf")), (1, -float("inf")),
            (1, True), (1, "1.0"), (1, None), (1, 3600.1),
            (2, -0.1), (2, float("nan")), (2, True), (2, None),
            (3, True), (3, -1), (3, 1.2), (3, "4"), (3, None),
            (4, 0), (4, 1), (4, "false"), (4, None),
            (5, -0.1), (5, float("nan")), (5, float("inf")), (5, True),
            (5, "0"), (5, None), (5, 1.5), (5, 0.5),
        ]
        for index, value in bad_values:
            with self.subTest(field=index, value=value):
                clock = FakeClock(500.0)
                pacer = Pacer(clock=clock)
                self.assertTrue(pacer.feedback(1, 0.0, 0.0, 3, False, 0.0))
                args = list(valid)
                args[index] = value
                self.assertFalse(pacer.feedback(*args))
                snap = pacer.snapshot()
                self.assertEqual(snap["last_report_seq"], 1)
                self.assertEqual(snap["last_seq"], 3)

    def test_gap_counter_disables_trial_without_adding_seconds(self) -> None:
        pacer, _clock = _qualified_pacer()
        self.assertTrue(pacer.snapshot()["trial_active"])
        self.assertTrue(pacer.feedback(1, 0.0, 0.0, 0, False, 1.0))
        snap = pacer.snapshot()
        self.assertFalse(snap["trial_active"])
        self.assertTrue(snap["recent_gap"])
        self.assertEqual(snap["gap_count"], 1)
        self.assertAlmostEqual(snap["cumulative_deficits"], 0.0)
        self.assertAlmostEqual(snap["low_watermark"], 24.0)

    def test_repeated_cumulative_gap_count_does_not_restart_cooldown(self) -> None:
        pacer, clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(1, 0.0, 0.0, 0, False, 1.0))
        self.assertTrue(pacer.snapshot()["recent_gap"])
        clock.advance(30.0)
        # The browser keeps reporting its cumulative counter value of 1.
        self.assertTrue(pacer.feedback(2, 0.0, 0.0, 0, False, 1.0))
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["cumulative_deficits"], 0.0)
        self.assertEqual(snap["gap_count"], 1)
        self.assertTrue(snap["recent_gap"])
        clock.advance(31.0)
        self.assertTrue(pacer.feedback(3, 20.0, 10.0, 0, False, 1.0))
        snap = pacer.snapshot()
        self.assertFalse(snap["recent_gap"])
        self.assertTrue(snap["trial_active"])
        self.assertTrue(pacer.should_wait(0.0, 60.0))
        # A further increase is a new gap and disables waits again.
        self.assertTrue(pacer.feedback(4, 20.0, 10.0, 0, False, 2.0))
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["cumulative_deficits"], 0.0)
        self.assertEqual(snap["gap_count"], 2)
        self.assertFalse(snap["trial_active"])
        self.assertFalse(pacer.should_wait(0.0, 60.0))

    def test_gap_counter_strictly_cumulative_and_outliers(self) -> None:
        clock = FakeClock(1000.0)
        pacer = Pacer(clock=clock, experimental=True)
        _add_samples(pacer, count=20, active=2.5, speech=4.0)
        self.assertTrue(pacer.feedback(1, 0.0, 0.0, 0, False, 2))
        self.assertTrue(pacer.snapshot()["recent_gap"])
        # Decreasing cumulative counter is an out-of-order report: rejected,
        # no state mutation and the same report_seq remains usable afterwards.
        self.assertFalse(pacer.feedback(2, 100.0, 100.0, 0, False, 1))
        before = pacer.snapshot()
        self.assertEqual(before["last_report_seq"], 1)
        self.assertEqual(before["gap_count"], 2)
        self.assertAlmostEqual(before["cumulative_deficits"], 0.0)
        self.assertTrue(pacer.feedback(2, 0.0, 0.0, 0, False, 2))
        # Fractional, negative and non-numeric counters are invalid.
        for index, value in enumerate((1.5, -1, -1.5, True, "2", None, float("nan"), float("inf"))):
            with self.subTest(gaps=value):
                self.assertFalse(pacer.feedback(3 + index, 0.0, 0.0, 0, False, value))
        # A huge outlier only sets the cooldown; it never becomes seconds.
        huge = 10 ** 9
        self.assertTrue(pacer.feedback(20, 0.0, 0.0, 0, False, huge))
        snap = pacer.snapshot()
        self.assertEqual(snap["gap_count"], huge)
        self.assertAlmostEqual(snap["cumulative_deficits"], 0.0)
        self.assertAlmostEqual(snap["low_watermark"], 24.0)
        self.assertTrue(snap["recent_gap"])
        clock.advance(61.0)
        self.assertTrue(pacer.feedback(21, 30.0, 0.0, 0, False, huge))
        snap = pacer.snapshot()
        self.assertFalse(snap["recent_gap"])
        self.assertTrue(snap["trial_active"])
        self.assertAlmostEqual(snap["low_watermark"], 24.0)
        self.assertTrue(pacer.should_wait(0.0, 60.0))

    def test_production_deficit_estimated_in_seconds_from_history(self) -> None:
        clock = FakeClock(1000.0)
        pacer = Pacer(clock=clock, experimental=True)
        for _ in range(19):
            pacer.observe(0.5, 4.0, 0.5, 0.0)  # no deficit
        pacer.observe(40.0, 4.0, 0.5, 0.0)  # outlier: 36 s deficit
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["cumulative_deficits"], 36.0)
        self.assertAlmostEqual(snap["p95_next_output"], 0.5)
        self.assertAlmostEqual(snap["jitter"], 0.0)
        self.assertAlmostEqual(snap["low_watermark"], 36.5)
        self.assertAlmostEqual(snap["high_watermark"], 42.5)
        self.assertTrue(snap["trial_active"])
        self.assertTrue(pacer.feedback(1, 42.5, 0.0, 0, False, 0))
        self.assertTrue(pacer.should_wait(0.0, 50.0))
        self.assertFalse(pacer.should_wait(0.0, 42.0))
        # Faster segments do not erase an observed deficit; reset clears it.
        pacer.observe(2.0, 4.0, 2.0, 0.0)
        self.assertAlmostEqual(pacer.snapshot()["cumulative_deficits"], 36.0)
        pacer.reset()
        self.assertAlmostEqual(pacer.snapshot()["cumulative_deficits"], 0.0)

    def test_threadsafe_concurrent_access(self) -> None:
        pacer = Pacer(clock=lambda: 1000.0, experimental=True)
        errors: list[BaseException] = []
        observations = 150

        def observe_worker() -> None:
            try:
                for _ in range(observations):
                    pacer.observe(2.0, 4.0, 2.0, 0.0)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        def feedback_worker(offset: int) -> None:
            try:
                for index in range(1, 151):
                    seq = offset * 150 + index
                    pacer.feedback(seq, 0.0, 0.0, index, False, 0.0)
                    pacer.should_wait(30.0, 60.0, waiting=bool(index % 2))
                    snapshot = pacer.snapshot()
                    self.assertTrue(math.isfinite(snapshot["low_watermark"]))
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=observe_worker)]
        threads.extend(threading.Thread(target=feedback_worker, args=(index,)) for index in range(4))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(pacer.snapshot()["segments"], observations)

    def test_new_job_gets_fresh_cursors_and_old_job_is_isolated(self) -> None:
        clock = FakeClock(500.0)
        old = Pacer(clock=clock)
        self.assertTrue(old.feedback(1, 1.0, 1.0, 5, False, 0.0))
        self.assertFalse(old.feedback(1, 1.0, 1.0, 5, False, 0.0))
        new = Pacer(clock=clock)
        self.assertTrue(new.feedback(1, 0.0, 0.0, 0, False, 0.0))
        self.assertEqual(new.snapshot()["last_report_seq"], 1)
        self.assertEqual(old.snapshot()["last_report_seq"], 1)


class PacerPolicyTests(unittest.TestCase):
    def test_default_pacing_is_locked(self) -> None:
        pacer, _clock = _qualified_pacer(experimental=False)
        self.assertTrue(pacer.feedback(1, 20.0, 20.0, 0, False, 0.0))
        self.assertFalse(pacer.should_wait(10.0, 60.0))
        self.assertFalse(pacer.should_wait(60.0, 60.0, waiting=True))
        snap = pacer.snapshot()
        self.assertFalse(snap["experimental"])
        self.assertEqual(snap["decision"], "locked")

    def test_requires_twenty_segments_and_sixty_output_seconds(self) -> None:
        clock = FakeClock(1000.0)
        pacer = Pacer(clock=clock, experimental=True)
        _add_samples(pacer, count=19, active=2.5, speech=4.0)
        self.assertTrue(pacer.feedback(1, 20.0, 10.0, 0, False, 0.0))
        self.assertFalse(pacer.should_wait(0.0, 60.0))
        self.assertEqual(pacer.snapshot()["segments"], 19)

        pacer2 = Pacer(clock=clock, experimental=True)
        _add_samples(pacer2, count=20, active=1.5, speech=3.0)
        self.assertTrue(pacer2.feedback(1, 20.0, 10.0, 0, False, 0.0))
        snap = pacer2.snapshot()
        self.assertEqual(snap["segments"], 20)
        self.assertAlmostEqual(snap["output_seconds"], 60.0)
        self.assertTrue(snap["trial_active"])
        self.assertTrue(pacer2.should_wait(0.0, 60.0))

    def test_trial_entry_below_080_and_hysteresis_exit_above_090(self) -> None:
        # Exactly 0.80 must not enter; 0.79 may enter.
        clock = FakeClock(1000.0)
        at_limit = Pacer(clock=clock, experimental=True)
        _add_samples(at_limit, count=20, active=3.2, speech=4.0)
        self.assertTrue(at_limit.feedback(1, 20.0, 10.0, 0, False, 0.0))
        self.assertAlmostEqual(at_limit.snapshot()["r_short"], 0.80)
        self.assertFalse(at_limit.should_wait(0.0, 60.0))

        below = Pacer(clock=clock, experimental=True)
        _add_samples(below, count=20, active=3.16, speech=4.0)
        self.assertTrue(below.feedback(1, 20.0, 10.0, 0, False, 0.0))
        self.assertTrue(below.should_wait(0.0, 60.0))

        # 60 one-second outputs at R=0.79 qualify the 60 s window.
        pacer = Pacer(clock=clock, experimental=True)
        _add_samples(pacer, count=60, active=0.79, speech=1.0)
        self.assertTrue(pacer.feedback(1, 20.0, 10.0, 0, False, 0.0))
        self.assertTrue(pacer.should_wait(0.0, 60.0))
        # R rises above 0.80 but stays below 0.90: existing trial continues.
        _add_samples(pacer, count=1, active=2.0, speech=1.0)
        snap = pacer.snapshot()
        self.assertGreater(snap["r_short"], 0.80)
        self.assertLess(snap["r_short"], 0.90)
        self.assertTrue(snap["trial_active"])
        self.assertTrue(pacer.should_wait(0.0, 60.0))
        # R above 0.90 disables waiting immediately.
        _add_samples(pacer, count=10, active=2.0, speech=1.0)
        snap = pacer.snapshot()
        self.assertGreater(snap["r_short"], 0.90)
        self.assertFalse(snap["trial_active"])
        self.assertFalse(pacer.should_wait(0.0, 60.0))
        # Short window drops below 0.80, but the 5 min window still blocks re-entry.
        _add_samples(pacer, count=60, active=0.7, speech=1.0)
        snap = pacer.snapshot()
        self.assertLess(snap["r_short"], 0.80)
        self.assertGreater(snap["r_long"], 0.80)
        self.assertFalse(snap["trial_active"])
        self.assertFalse(pacer.should_wait(0.0, 60.0))
        # Enough fresh output brings the 5 min window below 0.80 as well.
        _add_samples(pacer, count=70, active=0.7, speech=1.0)
        snap = pacer.snapshot()
        self.assertLess(snap["r_long"], 0.80)
        self.assertTrue(snap["trial_active"])
        self.assertTrue(pacer.should_wait(0.0, 60.0))

    def test_window_coverage_reported(self) -> None:
        clock = FakeClock(1000.0)
        pacer = Pacer(clock=clock, experimental=True)
        _add_samples(pacer, count=15, active=2.0, speech=4.0)
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["output_seconds"], 60.0)
        self.assertAlmostEqual(snap["coverage_short"], 1.0)
        self.assertAlmostEqual(snap["coverage_long"], 60.0 / LONG_WINDOW_SECONDS)
        self.assertAlmostEqual(snap["r_short"], 0.5)
        self.assertAlmostEqual(snap["r_long"], 0.5)

    def test_high_low_hysteresis_and_capacity_fit(self) -> None:
        pacer, clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(1, 0.0, 0.0, 0, False, 0.0))
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["low_watermark"], 24.0)
        self.assertAlmostEqual(snap["high_watermark"], 30.0)
        self.assertFalse(pacer.should_wait(29.999, 40.0))
        self.assertTrue(pacer.should_wait(30.0, 40.0))
        self.assertFalse(pacer.should_wait(30.0, 29.9))  # high does not fit safely
        self.assertTrue(pacer.should_wait(30.0, 30.0))
        self.assertTrue(pacer.should_wait(24.1, 40.0, waiting=True))
        self.assertFalse(pacer.should_wait(24.0, 40.0, waiting=True))
        self.assertFalse(pacer.should_wait(24.0, 40.0, waiting=False))

    def test_invalid_reserve_arguments_never_wait(self) -> None:
        pacer, _clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(1, 20.0, 20.0, 0, False, 0.0))
        for feed, capacity in (
            (-1.0, 40.0), (float("nan"), 40.0), (float("inf"), 40.0),
            (True, 40.0), ("10", 40.0), (None, 40.0),
            (10.0, 0.0), (10.0, -1.0), (10.0, float("nan")), (10.0, True),
            (10.0, None), (10.0, 3601.0),
        ):
            with self.subTest(feed=feed, capacity=capacity):
                self.assertFalse(pacer.should_wait(feed, capacity))
        self.assertFalse(pacer.should_wait(30.0, 40.0, waiting=1))  # type: ignore[arg-type]

    def test_p95_jitter_deficits_and_gap_cooldown(self) -> None:
        clock = FakeClock(0.0)
        pacer = Pacer(clock=clock, experimental=True)
        for value in range(1, 21):
            pacer.observe(60.0, 100.0, float(value), 0.0)
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["p95_next_output"], 19.0)
        self.assertAlmostEqual(snap["jitter"], 8.5)  # p95 - median(10.5)
        self.assertAlmostEqual(snap["low_watermark"], 27.5)
        self.assertAlmostEqual(snap["high_watermark"], 33.5)
        self.assertTrue(pacer.feedback(1, 20.0, 13.5, 0, False, 0))
        self.assertTrue(pacer.should_wait(0.0, 50.0))
        self.assertFalse(pacer.should_wait(0.0, 33.0))  # high=33.5 > capacity

        self.assertTrue(pacer.feedback(2, 20.0, 13.5, 0, False, 1))
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["cumulative_deficits"], 0.0)
        self.assertEqual(snap["gap_count"], 1)
        self.assertAlmostEqual(snap["low_watermark"], 27.5)
        self.assertAlmostEqual(snap["high_watermark"], 33.5)
        self.assertFalse(snap["trial_active"])
        self.assertTrue(snap["recent_gap"])
        self.assertFalse(pacer.should_wait(40.0, 50.0))

        clock.advance(59.0)
        self.assertTrue(pacer.feedback(3, 0.0, 0.0, 0, False, 1))
        self.assertFalse(pacer.should_wait(40.0, 50.0))
        clock.advance(1.5)
        self.assertTrue(pacer.feedback(4, 20.0, 13.5, 0, False, 1))
        snap = pacer.snapshot()
        self.assertFalse(snap["recent_gap"])
        self.assertTrue(snap["trial_active"])
        self.assertAlmostEqual(snap["low_watermark"], 27.5)
        self.assertTrue(pacer.should_wait(0.0, 50.0))

    def test_streaming_stalls_add_to_next_output_wait(self) -> None:
        clock = FakeClock(0.0)
        pacer = Pacer(clock=clock, experimental=True)
        for _ in range(20):
            pacer.observe(4.0, 8.0, 1.0, 2.0)  # next output = first + stall = 3 s
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["p95_next_output"], 3.0)
        self.assertAlmostEqual(snap["low_watermark"], 24.0)

    def test_long_wav_completion_watermark_and_capacity(self) -> None:
        clock = FakeClock(100.0)
        pacer = Pacer(clock=clock, experimental=True)
        for _ in range(20):
            pacer.observe(30.0, 60.0, 30.0, 0.0)  # whole WAV finishes after 30 s
            clock.advance(30.0)
        snap = pacer.snapshot()
        self.assertAlmostEqual(snap["p95_next_output"], 30.0)
        self.assertAlmostEqual(snap["low_watermark"], 30.0)
        self.assertAlmostEqual(snap["high_watermark"], 36.0)
        self.assertTrue(pacer.feedback(1, 20.0, 16.0, 0, False, 0.0))
        self.assertTrue(pacer.should_wait(0.0, 36.0))
        self.assertFalse(pacer.should_wait(0.0, 35.9))

    def test_elapsed_playback_discount_and_stale_feedback(self) -> None:
        pacer, clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(1, 10.0, 10.0, 0, False, 0.0))
        self.assertTrue(pacer.should_wait(10.0, 40.0))  # 20 + 10 = 30
        clock.advance(0.5)
        self.assertFalse(pacer.should_wait(10.0, 40.0))  # 19.5 + 10 = 29.5

        pacer2, clock2 = _qualified_pacer()
        self.assertTrue(pacer2.feedback(1, 20.0, 20.0, 0, False, 0.0))
        clock2.advance(3.0)
        self.assertTrue(pacer2.should_wait(10.0, 60.0))  # still fresh at 3 s
        clock2.advance(0.01)
        self.assertFalse(pacer2.should_wait(10.0, 60.0))
        self.assertTrue(pacer2.snapshot()["feedback_stale"])

    def test_suspended_feedback_never_waits(self) -> None:
        pacer, _clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(1, 20.0, 20.0, 0, True, 0.0))
        self.assertFalse(pacer.should_wait(10.0, 60.0))
        self.assertFalse(pacer.should_wait(24.1, 60.0, waiting=True))
        snap = pacer.snapshot()
        self.assertTrue(snap["suspended"])
        self.assertFalse(snap["feedback_stale"])

    def test_reset_clears_estimates_but_keeps_sequence_cursors(self) -> None:
        pacer, clock = _qualified_pacer()
        self.assertTrue(pacer.feedback(5, 20.0, 10.0, 9, False, 0.0))
        self.assertTrue(pacer.should_wait(0.0, 60.0))
        pacer.reset()
        snap = pacer.snapshot()
        self.assertEqual(snap["segments"], 0)
        self.assertAlmostEqual(snap["output_seconds"], 0.0)
        self.assertFalse(snap["trial_active"])
        self.assertTrue(snap["feedback_stale"])
        self.assertIsNone(snap["last_reserve"])
        self.assertFalse(pacer.should_wait(40.0, 60.0))
        # Old telemetry stays rejected; fresh reports are accepted after reset.
        self.assertFalse(pacer.feedback(5, 20.0, 10.0, 9, False, 0.0))
        self.assertFalse(pacer.feedback(4, 20.0, 10.0, 9, False, 0.0))
        self.assertTrue(pacer.feedback(6, 20.0, 10.0, 9, False, 0.0))
        self.assertFalse(pacer.should_wait(40.0, 60.0))  # not yet re-qualified
        _add_samples(pacer, count=20, active=2.5, speech=4.0)
        clock.advance(10.0)
        self.assertTrue(pacer.feedback(7, 20.0, 10.0, 9, False, 0.0))
        self.assertTrue(pacer.should_wait(0.0, 60.0))


# --------------------------------------------------------------------------- traces
def _rate_fast(_request: int) -> float:
    return 0.65


def _rate_temporary(request: int) -> float:
    if request <= 300:
        return 0.65
    if request <= 360:
        return 1.05
    return 0.65


def _rate_sustained(request: int) -> float:
    if request <= 300:
        return 0.65
    return 1.05


def _simulate_fixed(rate_fn, policy, *, requests: int = 900, output: float = 4.0) -> dict:
    """Simulate the regression table controls with atomic 4 s outputs."""
    ready = 0.0
    playing = False
    gaps = 0.0
    waits = 0.0
    streak = 0.0
    longest = 0.0
    for request in range(1, requests + 1):
        if playing:
            if policy == "ceiling":
                if ready > 68.0:
                    wait = ready - 68.0
                    ready -= wait
                    waits += wait
                    streak = 0.0
            else:
                high, low = policy
                if ready >= high:
                    wait = ready - low
                    ready -= wait
                    waits += wait
                    streak = 0.0
        work = output * rate_fn(request)
        streak += work
        longest = max(longest, streak)
        if playing:
            ready -= work
            if ready < 0.0:
                gaps += -ready
                ready = 0.0
        ready += output
        playing = True
    return {"gaps": gaps, "longest_work": longest, "waits": waits}


def _simulate_adaptive(rate_fn, pacer_factory, *, capacity: float = 68.0,
                       requests: int = 900, output: float = 4.0) -> dict:
    clock = FakeClock(1000.0)
    pacer = pacer_factory(clock)
    ready = 0.0
    playing = False
    gaps = 0.0
    gap_count = 0
    backpressure_wait = 0.0
    pacing_wait = 0.0
    pacing_waits = 0
    streak = 0.0
    longest = 0.0
    report_seq = 0
    last_seq = 0

    def report() -> None:
        nonlocal report_seq
        report_seq += 1
        if not pacer.feedback(report_seq, 0.0, 0.0, last_seq, False, gap_count):
            raise AssertionError("simulation feedback was rejected")

    for request in range(1, requests + 1):
        rate = rate_fn(request)
        if playing:
            # Existing feed backpressure / ceiling control also applies when paused.
            if ready > capacity:
                wait = ready - capacity
                ready -= wait
                clock.advance(wait)
                backpressure_wait += wait
                streak = 0.0
            report()
            waiting = False
            while pacer.should_wait(ready, capacity, waiting=waiting):
                waiting = True
                low = pacer.snapshot()["low_watermark"]
                step = min(pacing.WAIT_REFRESH_SECONDS, max(0.0, ready - low))
                if step <= 1e-12:
                    break
                ready -= step
                clock.advance(step)
                pacing_wait += step
                pacing_waits += 1
                streak = 0.0
                report()
        work = output * rate
        clock.advance(work)
        streak += work
        longest = max(longest, streak)
        if playing:
            ready -= work
            if ready < 0.0:
                shortfall = -ready
                gaps += shortfall
                gap_count += 1
                ready = 0.0
        ready += output
        playing = True
        last_seq = request
        pacer.observe(work, output, work, 0.0)
    return {
        "gaps": gaps,
        "longest_work": longest,
        "backpressure_wait": backpressure_wait,
        "pacing_wait": pacing_wait,
        "pacing_steps": pacing_waits,
    }


class RegressionTraceTests(unittest.TestCase):
    def test_fixed_controls_reproduce_regression_table(self) -> None:
        fast = _rate_fast
        temporary = _rate_temporary
        sustained = _rate_sustained
        expected_fast = {
            "ceiling": 122.2,
            (16, 10): 26.0,
            (30, 24): 52.0,
        }
        for policy, longest in expected_fast.items():
            with self.subTest(policy=policy):
                result = _simulate_fixed(fast, policy)
                self.assertAlmostEqual(result["longest_work"], longest, places=6)
                self.assertAlmostEqual(result["gaps"], 0.0, places=6)

        expected_gaps = {
            "ceiling": (0.0, 56.0),
            (16, 10): (6.0, 114.0),
            (30, 24): (0.0, 100.0),
        }
        for policy, (temp_gap, sustained_gap) in expected_gaps.items():
            with self.subTest(policy=policy):
                temp = _simulate_fixed(temporary, policy)
                steady = _simulate_fixed(sustained, policy)
                self.assertAlmostEqual(temp["gaps"], temp_gap, places=6)
                self.assertAlmostEqual(steady["gaps"], sustained_gap, places=6)

    def test_locked_default_matches_original_without_extra_gaps(self) -> None:
        for name, rate_fn in (("fast", _rate_fast), ("temporary", _rate_temporary),
                              ("sustained", _rate_sustained)):
            with self.subTest(trace=name):
                baseline = _simulate_fixed(rate_fn, "ceiling")
                paced = _simulate_adaptive(rate_fn, lambda clock: Pacer(clock=clock))
                self.assertAlmostEqual(paced["gaps"], baseline["gaps"], places=6)
                self.assertAlmostEqual(paced["longest_work"], baseline["longest_work"], places=6)
                self.assertEqual(paced["pacing_wait"], 0.0)
                self.assertEqual(paced["pacing_steps"], 0)

    def test_experimental_policy_fast_and_temporary_traces(self) -> None:
        fast_baseline = _simulate_fixed(_rate_fast, "ceiling")
        fast = _simulate_adaptive(_rate_fast, lambda clock: Pacer(clock=clock, experimental=True))
        self.assertAlmostEqual(fast["gaps"], fast_baseline["gaps"], places=6)
        self.assertLess(fast["longest_work"], fast_baseline["longest_work"])
        self.assertAlmostEqual(fast["longest_work"], 52.0, places=6)
        self.assertGreater(fast["pacing_wait"], 0.0)

        temporary_baseline = _simulate_fixed(_rate_temporary, "ceiling")
        temporary = _simulate_adaptive(
            _rate_temporary, lambda clock: Pacer(clock=clock, experimental=True)
        )
        self.assertAlmostEqual(temporary["gaps"], temporary_baseline["gaps"], places=6)

    def test_experimental_policy_sustained_slowdown_shows_extra_gap(self) -> None:
        # Known limitation of the literal experimental policy: holding a lower
        # reserve before a sustained slowdown deepens the later gap.  This is why
        # discretionary waits stay locked unless explicitly enabled.
        baseline = _simulate_fixed(_rate_sustained, "ceiling")
        experimental = _simulate_adaptive(
            _rate_sustained, lambda clock: Pacer(clock=clock, experimental=True)
        )
        self.assertAlmostEqual(baseline["gaps"], 56.0, places=6)
        self.assertAlmostEqual(experimental["gaps"], 100.0, places=6)
        self.assertGreater(experimental["gaps"], baseline["gaps"])
        # The default pacer must not produce that extra gap.
        locked = _simulate_adaptive(_rate_sustained, lambda clock: Pacer(clock=clock))
        self.assertAlmostEqual(locked["gaps"], baseline["gaps"], places=6)

    def test_simulation_speed_change_and_restart_reset_state(self) -> None:
        clock = FakeClock(1000.0)
        pacer = Pacer(clock=clock, experimental=True)
        for _ in range(20):
            pacer.observe(2.5, 4.0, 2.5, 0.0)
            clock.advance(2.5)
        self.assertTrue(pacer.feedback(1, 20.0, 10.0, 0, False, 0.0))
        self.assertTrue(pacer.should_wait(0.0, 60.0))
        pacer.reset()  # speed change invalidates time estimates
        self.assertFalse(pacer.should_wait(30.0, 60.0))
        # Immediate restart uses a fresh Pacer; old telemetry cannot leak into it.
        restarted = Pacer(clock=clock, experimental=True)
        self.assertTrue(restarted.feedback(1, 0.0, 0.0, 0, False, 0.0))
        self.assertFalse(restarted.should_wait(30.0, 60.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
