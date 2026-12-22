"""Segmentation benchmark. Run: python_embeded\\python.exe tests\\benchmark_segmentation.py"""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core.segmentation import boundary_after, boundaries, split_text_spans  # noqa: E402

_SENTENCE = "Der Wind wehte über das Feld. Am Abend kam der Regen."
_RUNS = 5
_SIZES = (5_000, 50_000, 200_000, 2_000_000)


def _repeat(unit: str, length: int) -> str:
    return (unit * (length // len(unit) + 1))[:length]


def _fixtures() -> list[tuple[str, int, str]]:
    fixtures: list[tuple[str, int, str]] = []
    for length in _SIZES:
        fixtures.extend([
            ("Short lines", length, _repeat(_SENTENCE + "\n", length)),
            ("One paragraph", length, _repeat(_SENTENCE + " ", length)),
            ("Repeated Ja.", length, _repeat("Ja. ", length)),
            ("One long token", length, "a" * length),
        ])
    return fixtures


def main() -> None:
    print(
        f"{'Chars':>7}  {'Fixture':<15} {'Segments':>8}  {'Split ms':>9}  {'First bnd ms':>12}  "
        f"{'All bnd ms':>10}  {'Total live ms':>13}  {'Total all ms':>12}",
        flush=True,
    )
    for name, length, text in _fixtures():
        split_runs: list[float] = []
        first_runs: list[float] = []
        all_runs: list[float] = []
        segments = 0
        for _ in range(_RUNS):
            started = time.perf_counter()
            spans = split_text_spans(text)
            split_done = time.perf_counter()
            boundary_after(text, spans, 0)
            first_done = time.perf_counter()
            boundaries(text, spans)
            all_done = time.perf_counter()
            split_runs.append((split_done - started) * 1000.0)
            first_runs.append((first_done - split_done) * 1000.0)
            all_runs.append((all_done - first_done) * 1000.0)
            segments = len(spans)
        split_med = statistics.median(split_runs)
        first_med = statistics.median(first_runs)
        all_med = statistics.median(all_runs)
        print(
            f"{length:>7}  {name:<15} {segments:>8}  {split_med:>9.2f}  {first_med:>12.4f}  "
            f"{all_med:>10.2f}  {split_med + first_med:>13.2f}  {split_med + all_med:>12.2f}",
            flush=True,
        )


if __name__ == "__main__":
    main()
