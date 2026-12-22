#!/usr/bin/env python3
"""Optional isolated startup benchmark: PlaybackController -> first AudioFeed chunk.

No CI thresholds are enforced. Each target is snapshotted into a temporary directory;
the baseline comes from ``git archive`` (only ``app`` and ``config/models.json``) and the
candidate from the current working tree's ``app`` and ``config/models.json``. No user
data or checkout files are modified. Output contains synthetic timings only.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zipfile
from pathlib import Path

BASELINE_REF = "9e546f0ea10bf6840acbd4692f2ef205be9bf1ee"
DEFAULT_MODEL_ID = "qwen3-tts-0.6b-customvoice-q8"
SIZES = (5000, 50000, 200000)
FIXTURES = ("prose", "dialogue", "one_liner", "no_punctuation")
SYNTHESIS_MODES = ("streaming", "whole_wav")
DEFAULT_REPEATS = 1
DEFAULT_TIMEOUT = 180.0
VOICE_ID = "benchmark:de"

_FIXTURE_UNITS = {
    "prose": (
        "Der Wind wehte über das Feld, und am Abend kam der Regen. "
        "Im Dorf brannte noch ein Licht, während die Straßen dunkel wurden. "
        "Mara zog ihren Mantel enger und ging langsam den Weg zum Bahnhof hinunter.\n\n"
    ),
    "dialogue": (
        "„Hast du das gehört?“ fragte Mara und blieb an der Tür stehen. "
        "„Ja, es kommt aus dem Keller“, antwortete Jonas leise.\n"
    ),
    "one_liner": (
        "Der Zug fuhr langsam durch das Tal, während der Regen an die Fenster schlug. "
    ),
    "no_punctuation": (
        "der wind wehte über das feld und am abend kam der regen im dorf brannte noch ein licht "
    ),
}


def _fixture_text(name: str, chars: int) -> str:
    unit = _FIXTURE_UNITS[name]
    text = (unit * (chars // len(unit) + 1))[:chars]
    assert len(text) == chars
    if name == "one_liner":
        assert "\n" not in text
    elif name == "no_punctuation":
        assert not any(mark in text for mark in ".!?,;:…")
    return text


def _snapshot_baseline(repo: Path, ref: str, dest: Path) -> str:
    archive = dest.parent / "baseline.zip"
    completed = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    revision = completed.stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=zip", "--output", str(archive),
         revision, "app", "config/models.json"],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            target = (dest / member).resolve()
            if target != root and root not in target.parents:
                raise RuntimeError(f"Unerwarteter Archivpfad: {member!r}")
        bundle.extractall(dest)
    return revision


def _snapshot_candidate(repo: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        repo / "app", dest / "app",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    (dest / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo / "config" / "models.json", dest / "config" / "models.json")


def _worker(snapshot: Path, model_id: str, repeats: int, timeout: float, result_path: Path) -> None:
    sys.path.insert(0, str(snapshot / "app"))

    catalog = json.loads((snapshot / "config" / "models.json").read_text(encoding="utf-8-sig"))
    model = next((item for item in catalog.get("models", []) if item.get("id") == model_id), None)
    if model is None:
        raise RuntimeError(f"Modell nicht im Katalog: {model_id!r}")

    import core.playback as playback
    from core import pronunciation
    from engines.base import AudioChunk, Voice

    scratch = snapshot / "_benchmark_runtime"
    (scratch / "logs").mkdir(parents=True, exist_ok=True)
    (scratch / "voices").mkdir(parents=True, exist_ok=True)
    playback.ROOT = scratch
    playback.LOGS_DIR = scratch / "logs"
    playback.METRICS_FILE = scratch / "logs" / "metrics.jsonl"
    pronunciation.PRONUNCIATION_FILE = scratch / "voices" / "pronunciation.json"

    pattern = b"\x10\x00\x20\x00"
    bytes_per_char = 960  # 20 ms mono s16le at 24 kHz, deterministic
    stream_chunk_bytes = 1920    # 40 ms
    wav_chunk_bytes = 24000      # 0.5 s, like the whole-WAV adapter

    class FakeEngine:
        engine_id = "benchmark"

        def __init__(self, model_config: dict, mode: str) -> None:
            self.model = model_config
            self._mode = mode

        def list_voices(self) -> list[Voice]:
            return [Voice(id=VOICE_ID, label="Synthetic", language="de")]

        def load(self, root: Path, cancel=None) -> None:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("abgebrochen")

        def synthesize_stream(self, text: str, voice: Voice, cancel, instruct: str = ""):
            total_bytes = max(1, len(text)) * bytes_per_char
            if self._mode == "whole_wav":
                frames = total_bytes // 2
                wav_buffer = io.BytesIO()
                with wave.open(wav_buffer, "wb") as writer:
                    writer.setnchannels(1)
                    writer.setsampwidth(2)
                    writer.setframerate(24000)
                    writer.writeframes((pattern * ((total_bytes + 3) // 4))[:total_bytes])
                with wave.open(io.BytesIO(wav_buffer.getvalue()), "rb") as reader:
                    pcm = reader.readframes(reader.getnframes())
                assert len(pcm) == frames * 2
                for offset in range(0, len(pcm), wav_chunk_bytes):
                    if cancel.is_set():
                        return
                    yield AudioChunk(pcm=pcm[offset:offset + wav_chunk_bytes], sample_rate=24000)
            else:
                remaining = total_bytes
                while remaining > 0:
                    if cancel.is_set():
                        return
                    count = min(stream_chunk_bytes, remaining)
                    count -= count % 2
                    remaining -= count
                    yield AudioChunk(
                        pcm=(pattern * ((count + 3) // 4))[:count], sample_rate=24000
                    )

        def unload(self) -> None:
            pass

    def measure(text: str, mode: str) -> float:
        errors: list[str] = []
        feed_ready = threading.Event()
        callbacks = playback.PlaybackCallbacks(
            on_state=lambda state: feed_ready.set() if state != "idle" else None,
            on_error=errors.append,
            on_metrics=lambda _metrics: None,
        )
        playback.create_engine = lambda config: FakeEngine(config, mode)
        controller = playback.PlaybackController([dict(model)], callbacks)
        utterance_id = "benchmark-utterance"
        try:
            started = time.perf_counter()
            controller.speak(model_id, text, VOICE_ID, 1.0, utterance_id=utterance_id)
            # "loading" is emitted after the feed exists; avoid audio_next's 30 ms pending sleep.
            if not feed_ready.wait(timeout):
                raise TimeoutError("AudioFeed wurde nicht veröffentlicht")
            result = controller.audio_next(utterance_id, 0, timeout)
            elapsed = time.perf_counter() - started
            controller.stop()
            if result.get("pending") or result.get("done") or result.get("stale"):
                raise RuntimeError(f"Kein AudioFeed-Chunk erhalten: {result!r}")
            pcm = result.get("pcm") or b""
            if not pcm:
                raise RuntimeError("Leerer AudioFeed-Chunk")
        finally:
            controller.stop()
            controller.shutdown()
        if errors:
            raise RuntimeError(f"PlaybackController-Fehler: {errors[0]}")
        return elapsed

    results = []
    for chars in SIZES:
        for fixture in FIXTURES:
            text = _fixture_text(fixture, chars)
            for mode in SYNTHESIS_MODES:
                samples = [measure(text, mode) for _ in range(repeats)]
                results.append({
                    "chars": chars,
                    "fixture": fixture,
                    "synthesis": mode,
                    "repeats": repeats,
                    "median_s": round(statistics.median(samples), 6),
                    "min_s": round(min(samples), 6),
                    "max_s": round(max(samples), 6),
                    "samples_s": [round(value, 6) for value in samples],
                })
    result_path.write_text(json.dumps(results, ensure_ascii=True), encoding="utf-8")


def _run_target(repo: Path, target: str, args: argparse.Namespace) -> dict:
    report: dict = {}
    for name in ("baseline", "candidate") if args.target == "both" else (args.target,):
        with tempfile.TemporaryDirectory(prefix=f"realtts-bench-{name}-") as tmp:
            base = Path(tmp)
            snapshot = base / "snapshot"
            if name == "baseline":
                revision = _snapshot_baseline(repo, args.baseline_ref, snapshot)
            else:
                _snapshot_candidate(repo, snapshot)
                revision = "worktree"
            result_file = base / "result.json"
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            command = [
                sys.executable, str(Path(__file__).resolve()),
                "--_worker", str(snapshot),
                "--model-id", args.model_id,
                "--repeats", str(args.repeats),
                "--timeout", str(args.timeout),
                "--result", str(result_file),
            ]
            completed = subprocess.run(
                command, cwd=str(snapshot), env=env,
                capture_output=True, text=True, encoding="utf-8",
            )
            if completed.returncode != 0:
                details = completed.stderr.strip() or completed.stdout.strip()
                raise RuntimeError(f"Benchmark für {name} fehlgeschlagen:\n{details}")
            report[name] = {"revision": revision, "results": json.loads(
                result_file.read_text(encoding="utf-8"))}
    return report


def _print_report(report: dict) -> None:
    print(f"RealTTS startup benchmark (synthetic, isolated; no thresholds)")
    print(f"model={report['model_id']} repeats={report['repeats']} "
          f"timeout={report['timeout_s']}s")
    header = (f"{'target':<10} {'chars':>6} {'fixture':<15} {'synthesis':<10} "
              f"{'n':>2} {'median_s':>10} {'min_s':>10} {'max_s':>10}")
    print()
    print(header)
    print("-" * len(header))
    for target, payload in report["targets"].items():
        for row in payload["results"]:
            print(
                f"{target:<10} {row['chars']:>6} {row['fixture']:<15} {row['synthesis']:<10} "
                f"{row['repeats']:>2} {row['median_s']:>10.6f} {row['min_s']:>10.6f} "
                f"{row['max_s']:>10.6f}"
            )
    targets = report["targets"]
    if "baseline" in targets and "candidate" in targets:
        baseline = {
            (row["chars"], row["fixture"], row["synthesis"]): row["median_s"]
            for row in targets["baseline"]["results"]
        }
        candidate = {
            (row["chars"], row["fixture"], row["synthesis"]): row["median_s"]
            for row in targets["candidate"]["results"]
        }
        print()
        print("Informational ratio candidate / baseline (< 1 is faster; not a gate)")
        print(f"{'chars':>6} {'fixture':<15} {'synthesis':<10} {'baseline_s':>10} "
              f"{'candidate_s':>11} {'ratio':>8}")
        print("-" * 68)
        for key in baseline:
            base_s = baseline[key]
            cand_s = candidate.get(key)
            ratio = f"{cand_s / base_s:8.3f}" if base_s and cand_s is not None else "     n/a"
            print(f"{key[0]:>6} {key[1]:<15} {key[2]:<10} {base_s:>10.6f} "
                  f"{cand_s if cand_s is not None else float('nan'):>11.6f} {ratio}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Optional isolated RealTTS startup benchmark (no CI thresholds).",
    )
    parser.add_argument("--target", choices=("baseline", "candidate", "both"), default="both")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--baseline-ref", default=BASELINE_REF)
    parser.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    parser.add_argument("--json", dest="json_path", type=Path, default=None,
                        help="Optional path for the anonymised JSON report.")
    parser.add_argument("--_worker", dest="worker_root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--result", dest="result_path", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker_root is None:
        if args.repeats < 1:
            parser.error("--repeats muss mindestens 1 sein")
        if args.timeout <= 0:
            parser.error("--timeout muss positiv sein")
        if not args.repo.is_dir():
            parser.error(f"Repository nicht gefunden: {args.repo}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.worker_root is not None:
        if args.result_path is None:
            raise SystemExit("--_worker benötigt --result")
        _worker(args.worker_root, args.model_id, args.repeats, args.timeout, args.result_path)
        return 0
    targets = _run_target(args.repo, args.target, args)
    report = {
        "schema": 1,
        "model_id": args.model_id,
        "repeats": args.repeats,
        "timeout_s": args.timeout,
        "lengths": list(SIZES),
        "fixtures": list(FIXTURES),
        "synthesis_modes": list(SYNTHESIS_MODES),
        "targets": targets,
    }
    _print_report(report)
    if args.json_path is not None:
        args.json_path.write_text(
            json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
