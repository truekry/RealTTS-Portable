#!/usr/bin/env python3
"""Optional native playback benchmark for the installed RealTTS model weights.

Runs real PlaybackController + adapters with isolated runtime settings (no auth token,
settings.json, pronunciation, clones, voice designs, logs or caches from the checkout).
Each selected model gets one cold start, --repeats warm starts, and optionally one
chapter preparation followed by two replays after the model was unloaded.
No CI thresholds are enforced. Measurements contain no user data or filesystem paths.

Examples:
    python tests/benchmark_native.py --help
    python tests/benchmark_native.py --repeats 30 --prepare-replay
    python tests/benchmark_native.py --models piper-de-kerstin-medium --repeats 2
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

PHRASE = "Der Wind weht leise über das Feld."
SPEED = 1.0
OUTPUT_RATE = 24000
DEFAULT_REPEATS = 30
DEFAULT_TIMEOUT = 600.0
MODEL_ORDER = (
    "omnivoice-q8",
    "qwen3-tts-0.6b-customvoice-q8",
    "piper-de-kerstin-medium",
)
VOICES = {
    "omnivoice-q8": "preset:narrator_female:de",
    "qwen3-tts-0.6b-customvoice-q8": "vivian:de",
    "piper-de-kerstin-medium": "kerstin",
}


def _sanitize_error(error: object, repo: Path | None = None, runtime: Path | None = None) -> str:
    text = str(error or "").strip() or error.__class__.__name__
    for path, label in ((repo, "<repo>"), (runtime, "<runtime>")):
        if path is not None:
            raw = str(path)
            text = text.replace(raw, label).replace(raw.replace("\\", "/"), label)
    text = text.replace(PHRASE, "<phrase>")
    text = re.sub(r"[A-Za-z]:[\\/][^\s\"'<>|]+", "<path>", text)
    text = re.sub(r"\\\\[^\s\"'<>|]+", "<path>", text)
    text = " ".join(text.split())
    return text[:600]


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    low = int(math.floor(position))
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _stats(values: list[float]) -> dict:
    return {
        "median": round(float(statistics.median(values)), 3),
        "p95": round(float(_percentile(values, 0.95)), 3),
        "worst": round(float(max(values)), 3),
    }


def _pcm_stats(values: list[float]) -> dict:
    return {
        "median": round(float(statistics.median(values)), 4),
        "min": round(float(min(values)), 4),
        "max": round(float(max(values)), 4),
    }


def _sample_for_json(sample: dict) -> dict:
    return {
        "first_pcm_ms": round(sample["first_pcm_ms"], 3),
        "drain_ms": round(sample["drain_ms"], 3),
        "finished_ms": round(sample["finished_ms"], 3),
        "pcm_seconds": round(sample["pcm_seconds"], 4),
        "pcm_bytes": sample["pcm_bytes"],
        "chunks": sample["chunks"],
    }


class _Probe:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.feed_ready = threading.Event()
        self.idle = threading.Event()
        self.errors: list[str] = []
        self.metrics: list[dict] = []

    def reset(self) -> None:
        with self._lock:
            self.feed_ready = threading.Event()
            self.idle = threading.Event()
            self.errors = []
            self.metrics = []

    def on_state(self, state: str) -> None:
        if state == "idle":
            self.idle.set()
        else:
            self.feed_ready.set()

    def on_error(self, message: str) -> None:
        with self._lock:
            self.errors.append(str(message))

    def on_metrics(self, metrics: dict) -> None:
        with self._lock:
            self.metrics.append(dict(metrics))


def _run_utterance(controller, probe: _Probe, start, timeout: float, *, collect_pcm: bool = False) -> dict:
    probe.reset()
    uid = f"bench-{time.monotonic_ns()}"
    started = time.perf_counter()
    buffer = bytearray() if collect_pcm else None
    try:
        start(uid)
        if not probe.feed_ready.wait(timeout):
            raise TimeoutError("AudioFeed wurde nicht veröffentlicht.")
        seq = 0
        first_pcm_ms: float | None = None
        drain_ms: float | None = None
        pcm_bytes = 0
        chunks = 0
        while True:
            result = controller.audio_next(uid, seq, timeout)
            observed = time.perf_counter()
            if result.get("pending"):
                raise TimeoutError("audio_next meldet pending bis zum Timeout.")
            if result.get("stale"):
                raise RuntimeError("AudioFeed ist veraltet.")
            if result.get("done"):
                if result.get("cancelled"):
                    raise RuntimeError("Wiedergabe wurde unerwartet abgebrochen.")
                if result.get("error"):
                    raise RuntimeError(str(result["error"]))
                drain_ms = (observed - started) * 1000.0
                break
            pcm = result.get("pcm") or b""
            if not pcm:
                continue
            if first_pcm_ms is None:
                first_pcm_ms = (observed - started) * 1000.0
            seq = int(result["seq"])
            chunks += 1
            pcm_bytes += len(pcm)
            if buffer is not None:
                buffer.extend(pcm)
        if first_pcm_ms is None or drain_ms is None or pcm_bytes <= 0:
            raise RuntimeError("Es wurden keine PCM-Daten abgerufen.")
        if not controller.audio_finished(uid):
            raise RuntimeError("audio_finished wurde nicht angenommen.")
        if not probe.idle.wait(timeout):
            raise TimeoutError("PlaybackController wurde nach audio_finished nicht idle.")
        finished_ms = (time.perf_counter() - started) * 1000.0
        if probe.errors:
            raise RuntimeError(probe.errors[0])
        if not probe.metrics or probe.metrics[-1].get("cancelled"):
            raise RuntimeError("Wiedergabe wurde nicht sauber abgeschlossen.")
    except Exception:
        controller.stop()
        raise
    return {
        "first_pcm_ms": first_pcm_ms,
        "drain_ms": drain_ms,
        "finished_ms": finished_ms,
        "pcm_seconds": pcm_bytes / 2.0 / float(OUTPUT_RATE),
        "pcm_bytes": pcm_bytes,
        "chunks": chunks,
        "pcm": bytes(buffer) if buffer is not None else None,
    }


def _preflight_model(model: dict, repo: Path) -> None:
    missing = 0
    incomplete = 0
    for entry in model.get("files", []):
        path = repo / str(entry["path"])
        if not path.is_file():
            missing += 1
        elif "size" in entry and path.stat().st_size != int(entry["size"]):
            incomplete += 1
    if missing or incomplete:
        raise RuntimeError(
            f"Modelldateien nicht bereit ({missing} fehlen, {incomplete} unvollständig)."
        )
    if str(model.get("engine", "")) == "omnivoice":
        omni = model.get("omnivoice") or {}
        for key in ("binary", "base", "tokenizer"):
            value = omni.get(key)
            if not value or not (repo / str(value)).is_file():
                raise RuntimeError(f"OmniVoice-Laufzeit oder Modelldatei fehlt ({key}).")


def _absolute_model(model: dict, repo: Path) -> dict:
    result = copy.deepcopy(model)
    for entry in result.get("files", []):
        entry["path"] = str((repo / str(entry["path"])).resolve())
    omni = result.get("omnivoice")
    if isinstance(omni, dict):
        for key in ("binary", "server_binary", "base", "tokenizer"):
            value = omni.get(key)
            if value:
                omni[key] = str((repo / str(value)).resolve())
    return result


def _isolate_runtime(repo: Path, runtime: Path) -> None:
    for name in ("cache", "logs", "voices", "config"):
        (runtime / name).mkdir(parents=True, exist_ok=True)
    os.environ.pop("REALTTS_PERFORMANCE_LOG", None)
    os.environ["REALTTS_PERFORMANCE_GPU"] = "0"
    os.environ["HF_HOME"] = str(runtime / "cache" / "huggingface")
    os.environ["HF_HUB_CACHE"] = str(runtime / "cache" / "huggingface" / "hub")
    os.environ["XDG_CACHE_HOME"] = str(runtime / "cache" / "xdg")
    sys.dont_write_bytecode = True

    app_dir = repo / "app"
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))

    from core import chapter_store, clones, designs, paths, performance, pronunciation

    paths.ROOT = runtime
    paths.APP_DIR = repo / "app"
    paths.MODELS_DIR = runtime / "models"
    paths.VOICES_DIR = runtime / "voices"
    paths.CONFIG_DIR = runtime / "config"
    paths.CACHE_DIR = runtime / "cache"
    paths.LOGS_DIR = runtime / "logs"
    paths.CATALOG_FILE = runtime / "config" / "models.json"
    paths.SETTINGS_FILE = runtime / "config" / "settings.json"
    paths.CONFIG_YAML_FILE = runtime / "config" / "config.yaml"
    paths.ACCESS_TOKEN_FILE = runtime / "config" / "access_token.txt"
    paths.LOG_FILE = runtime / "logs" / "app.log"
    paths.METRICS_FILE = runtime / "logs" / "metrics.jsonl"

    chapter_store.CACHE_DIR = runtime / "cache"
    clones.ROOT = runtime
    clones.VOICES_DIR = runtime / "voices"
    clones.CLONES_DIR = runtime / "voices" / "qwen" / "clones"
    clones.CLONES_FILE = runtime / "voices" / "qwen" / "clones.json"
    designs.VOICES_DIR = runtime / "voices"
    designs.DESIGNS_FILE = runtime / "voices" / "qwen" / "designs.json"
    pronunciation.VOICES_DIR = runtime / "voices"
    pronunciation.PRONUNCIATION_FILE = runtime / "voices" / "pronunciation.json"
    performance.LOGS_DIR = runtime / "logs"

    import core.playback as playback

    playback.ROOT = runtime
    playback.LOGS_DIR = runtime / "logs"
    playback.METRICS_FILE = runtime / "logs" / "metrics.jsonl"


def _wait_chapter_ready(controller, owner: str, chapter_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        entry = next(
            (item for item in controller.chapters.list(owner) if item.get("chapter_id") == chapter_id),
            None,
        )
        if entry is None:
            raise RuntimeError("Vorbereitetes Kapitel ist nicht mehr vorhanden.")
        state = entry.get("state")
        if state == "ready":
            return entry
        if state in ("failed", "cancelled", "deleted"):
            raise RuntimeError(str(entry.get("error") or f"Kapitelstatus: {state}"))
        if time.monotonic() >= deadline:
            raise TimeoutError("Kapitelvorbereitung hat das Zeitlimit überschritten.")
        time.sleep(0.05)


def _measure_model(repo: Path, runtime: Path, model_id: str, repeats: int,
                   timeout: float, prepare_replay: bool) -> dict:
    voice_id = VOICES[model_id]
    catalog = json.loads((repo / "config" / "models.json").read_text(encoding="utf-8-sig"))
    model = next((item for item in catalog.get("models", []) if item.get("id") == model_id), None)
    if model is None:
        raise RuntimeError(f"Modell nicht im Katalog: {model_id}")
    _preflight_model(model, repo)
    worker_model = _absolute_model(model, repo)
    _isolate_runtime(repo, runtime)

    from core.audio import OUTPUT_RATE as output_rate_check
    if int(output_rate_check) != OUTPUT_RATE:
        raise RuntimeError("Unerwartete Ausgaberate des PlaybackControllers.")
    import core.playback as playback

    probe = _Probe()
    callbacks = playback.PlaybackCallbacks(
        on_state=probe.on_state,
        on_error=probe.on_error,
        on_metrics=probe.on_metrics,
    )
    controller = playback.PlaybackController([worker_model], callbacks)
    try:
        if controller.current_speed() != SPEED:
            controller.set_speed(SPEED)

        def start_live(uid: str) -> None:
            controller.speak(
                model_id, PHRASE, voice_id, SPEED,
                utterance_id=uid, mode="live", pauses_ms=None,
            )

        cold = _run_utterance(controller, probe, start_live, timeout)
        warm = [_run_utterance(controller, probe, start_live, timeout) for _ in range(repeats)]

        warm_summary = {
            "n": repeats,
            "first_pcm_ms": _stats([item["first_pcm_ms"] for item in warm]),
            "drain_ms": _stats([item["drain_ms"] for item in warm]),
            "finished_ms": _stats([item["finished_ms"] for item in warm]),
            "pcm_seconds": _pcm_stats([item["pcm_seconds"] for item in warm]),
        }

        replay_report = None
        if prepare_replay:
            owner = "benchmark-owner"
            prepare_started = time.perf_counter()
            chapter_id = controller.prepare(
                owner, {"benchmark": "native"}, model_id, PHRASE, voice_id,
                instruct="", generation=None,
            )
            chapter = _wait_chapter_ready(controller, owner, chapter_id, timeout)
            prepare_ms = (time.perf_counter() - prepare_started) * 1000.0

            unloaded = controller.unload(wait=True)
            loaded_after_unload = controller.loaded_model_id()
            if not unloaded or loaded_after_unload is not None:
                raise RuntimeError("Modell konnte vor dem Replay nicht entladen werden.")

            def start_replay(uid: str) -> None:
                controller.replay(owner, chapter_id, 0, SPEED, None, uid)

            replay1 = _run_utterance(
                controller, probe, start_replay, timeout, collect_pcm=True
            )
            if controller.loaded_model_id() is not None:
                raise RuntimeError("Replay hat das Modell unerwartet geladen.")
            controller.unload(wait=True)
            if controller.loaded_model_id() is not None:
                raise RuntimeError("Modell ist zwischen den Replays geladen.")
            replay2 = _run_utterance(
                controller, probe, start_replay, timeout, collect_pcm=True
            )
            loaded_after_replays = controller.loaded_model_id()
            if loaded_after_replays is not None:
                raise RuntimeError("Replay hat das Modell unerwartet geladen.")
            pcm_equal = replay1["pcm"] == replay2["pcm"]
            replay_report = {
                "prepare_ms": round(prepare_ms, 3),
                "chapter_segments": int(chapter.get("segments", 0)),
                "chapter_bytes": int(chapter.get("bytes", 0)),
                "unloaded_before_replay": True,
                "unloaded_between_replays": True,
                "engine_loaded_after_replays": bool(loaded_after_replays is not None),
                "replay1": _sample_for_json(replay1),
                "replay2": _sample_for_json(replay2),
                "pcm_equal": bool(pcm_equal),
                "pcm_bytes": len(replay1["pcm"] or b""),
                "pcm_seconds": round(replay1["pcm_seconds"], 4),
            }

        return {
            "model_id": model_id,
            "voice_id": voice_id,
            "cold": _sample_for_json(cold),
            "warm": warm_summary,
            "prepare_replay": replay_report,
        }
    finally:
        try:
            controller.unload(wait=True)
        except Exception:  # noqa: BLE001 - cleanup only
            pass
        try:
            controller.shutdown()
        except Exception:  # noqa: BLE001 - cleanup only
            pass


def _worker_main(args: argparse.Namespace) -> int:
    repo = args._repo.resolve()
    runtime = args._runtime.resolve()
    result_path = args._result.resolve()
    try:
        result = _measure_model(
            repo, runtime, args._model_id, args._repeats, args._timeout, args._prepare_replay
        )
    except Exception as exc:  # noqa: BLE001 - report per-model failure and keep going
        result = {
            "model_id": args._model_id,
            "voice_id": VOICES.get(args._model_id, ""),
            "error": _sanitize_error(exc, repo, runtime),
        }
    result_path.write_text(json.dumps(result, ensure_ascii=True), encoding="utf-8")
    return 0


def _print_report(report: dict) -> None:
    print("RealTTS native benchmark (live, no pacing, isolated settings; synthetic phrase)")
    print(
        f"repeats={report['repeats']} speed={report['speed']} "
        f"phrase_chars={report['phrase_chars']} timeout_s={report['timeout_s']} "
        f"prepare_replay={'yes' if report['prepare_replay_requested'] else 'no'}"
    )
    for model_id, entry in report["results"].items():
        print()
        print(f"{model_id} (voice={entry.get('voice_id', '')})")
        if entry.get("error"):
            print(f"  ERROR: {entry['error']}")
            continue
        cold = entry["cold"]
        print(
            "  cold: "
            f"first_pcm={cold['first_pcm_ms']:.3f} ms  "
            f"drain={cold['drain_ms']:.3f} ms  "
            f"finished={cold['finished_ms']:.3f} ms  "
            f"pcm={cold['pcm_seconds']:.4f} s"
        )
        warm = entry["warm"]
        for key, label in (
            ("first_pcm_ms", "warm first_pcm"),
            ("drain_ms", "warm drain"),
            ("finished_ms", "warm finished"),
        ):
            stats = warm[key]
            print(
                f"  {label} (n={warm['n']}, ms): median={stats['median']:.3f}  "
                f"p95={stats['p95']:.3f}  worst={stats['worst']:.3f}"
            )
        pcm = warm["pcm_seconds"]
        print(
            f"  warm pcm (s): median={pcm['median']:.4f}  "
            f"min={pcm['min']:.4f}  max={pcm['max']:.4f}"
        )
        replay = entry.get("prepare_replay")
        if replay:
            print(
                f"  prepare/replay: prepare={replay['prepare_ms']:.3f} ms  "
                f"replay1={replay['replay1']['finished_ms']:.3f} ms  "
                f"replay2={replay['replay2']['finished_ms']:.3f} ms  "
                f"pcm_equal={'yes' if replay['pcm_equal'] else 'NO'}  "
                f"pcm={replay['pcm_seconds']:.4f} s  "
                f"unloaded={replay['unloaded_before_replay'] and replay['unloaded_between_replays']}"
            )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Optional native RealTTS benchmark with isolated runtime settings. "
            "Measures cold start and warm repetitions; no CI thresholds."
        )
    )
    parser.add_argument(
        "--models", nargs="+", choices=MODEL_ORDER, default=list(MODEL_ORDER),
        help="Model IDs to measure (default: all three German voices).",
    )
    parser.add_argument(
        "--repeats", type=int, default=DEFAULT_REPEATS,
        help=f"Warm repetitions per model (default: {DEFAULT_REPEATS}).",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT,
        help=f"Per-step timeout in seconds (default: {DEFAULT_TIMEOUT:g}).",
    )
    parser.add_argument(
        "--prepare-replay", action="store_true",
        help="Also prepare one chapter, unload, replay twice and compare PCM bytes.",
    )
    parser.add_argument(
        "--json", dest="json_path", type=Path, default=None,
        help="Optional path for the anonymised JSON report.",
    )
    parser.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_model-id", dest="_model_id", help=argparse.SUPPRESS)
    parser.add_argument("--_runtime", dest="_runtime", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_repo", dest="_repo", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_result", dest="_result", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_repeats", dest="_repeats", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--_timeout", dest="_timeout", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--_prepare-replay", dest="_prepare_replay", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args._worker:
        if args.repeats < 1:
            parser.error("--repeats muss mindestens 1 sein")
        if args.timeout <= 0:
            parser.error("--timeout muss positiv sein")
        args.models = list(dict.fromkeys(args.models))
    else:
        if not args._model_id or args._runtime is None or args._repo is None or args._result is None:
            parser.error("Interner Worker-Aufruf unvollständig")
        if args._repeats is None:
            args._repeats = args.repeats
        if args._timeout is None:
            args._timeout = args.timeout
    return args


def _run_worker_subprocess(repo: Path, model_id: str, runtime: Path, result_path: Path,
                           args: argparse.Namespace) -> dict:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["REALTTS_PERFORMANCE_GPU"] = "0"
    env.pop("REALTTS_PERFORMANCE_LOG", None)
    command = [
        sys.executable, str(Path(__file__).resolve()),
        "--_worker",
        "--_model-id", model_id,
        "--_runtime", str(runtime),
        "--_repo", str(repo),
        "--_result", str(result_path),
        "--_repeats", str(args.repeats),
        "--_timeout", str(args.timeout),
    ]
    if args.prepare_replay:
        command.append("--_prepare-replay")
    completed = subprocess.run(
        command, cwd=str(repo), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if completed.returncode != 0 or not result_path.is_file():
        detail = completed.stderr.strip() or completed.stdout.strip() or "keine Ausgabe"
        return {
            "model_id": model_id,
            "voice_id": VOICES.get(model_id, ""),
            "error": _sanitize_error(
                f"Worker fehlgeschlagen (Exit {completed.returncode}): {detail[-500:]}",
                repo, runtime,
            ),
        }
    return json.loads(result_path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args._worker:
        return _worker_main(args)
    repo = Path(__file__).resolve().parents[1].resolve()
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="realtts-native-", ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        for index, model_id in enumerate(args.models):
            print(
                f"[{index + 1}/{len(args.models)}] {model_id}: cold + {args.repeats} warm"
                + (" + prepare/replay" if args.prepare_replay else ""),
                flush=True,
            )
            runtime = base / f"runtime-{index}"
            result_path = base / f"result-{index}.json"
            entry = _run_worker_subprocess(repo, model_id, runtime, result_path, args)
            results[model_id] = entry
            if entry.get("error"):
                print(f"  ERROR: {entry['error']}", flush=True)
    report = {
        "schema": 1,
        "models": list(args.models),
        "repeats": args.repeats,
        "speed": SPEED,
        "phrase_chars": len(PHRASE),
        "timeout_s": args.timeout,
        "prepare_replay_requested": bool(args.prepare_replay),
        "p95_method": "linear",
        "results": results,
    }
    _print_report(report)
    if args.json_path is not None:
        args.json_path.write_text(
            json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
        )
    failed = any(entry.get("error") for entry in results.values())
    replay_failed = any(
        (entry.get("prepare_replay") or {}).get("pcm_equal") is False
        for entry in results.values()
    )
    return 1 if failed or replay_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
