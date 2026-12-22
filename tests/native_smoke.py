"""Sequential real-adapter smoke test for the downloaded model set.

This script loads one adapter at a time, feeds an unpaced sink (all chunks are
consumed immediately), hashes the PCM in memory and never writes audio files.
It does not touch settings, downloads, clones or designs.  Run it only after
the three models are installed and verified by the ModelManager.

Usage:
    python_embeded\\python.exe tests\\native_smoke.py --dry-run
    python_embeded\\python.exe tests\\native_smoke.py
    python_embeded\\python.exe tests\\native_smoke.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import generation, hardware  # noqa: E402
from engines.registry import create_engine  # noqa: E402
from model_manager.manager import ModelManager  # noqa: E402

DEFAULT_TEXT = "Guten Tag. Das ist ein kurzer Test für die Sprachausgabe."
MODEL_IDS = {
    "qwen": "qwen3-tts-0.6b-customvoice-q8",
    "omnivoice": "omnivoice-q8",
    "piper": "piper-de-kerstin-medium",
}


class GpuCollector:
    """1 Hz read-only nvidia-smi sampler plus snapshots around each run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._samples: list[dict] = []
        self._monitor: hardware.GpuMonitor | None = None

    def start(self) -> None:
        self._monitor = hardware.GpuMonitor(on_sample=self._on_sample, interval=1.0)
        self._monitor.start()

    def stop(self) -> None:
        monitor, self._monitor = self._monitor, None
        if monitor is not None:
            monitor.stop()

    def _on_sample(self, sample: dict) -> None:
        with self._lock:
            self._samples.append({"t": time.monotonic(), **sample})

    @staticmethod
    def snapshot() -> dict:
        command = [
            "nvidia-smi",
            "--query-gpu=" + ",".join(hardware.GPU_QUERY_FIELDS),
            "--format=csv,noheader,nounits",
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=8,
                creationflags=hardware.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"devices": [], "error": str(exc)}
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip().splitlines()
            return {"devices": [], "error": detail[0] if detail else f"Exit-Code {completed.returncode}"}
        devices = []
        for line in completed.stdout.splitlines():
            sample = hardware.parse_gpu_sample(line)
            if sample:
                devices.append(sample)
        return {"devices": devices, "error": ""}

    def window(self, start: float, end: float) -> list[dict]:
        with self._lock:
            return [
                dict(sample) for sample in self._samples
                if start - 0.25 <= float(sample["t"]) <= end + 0.25
            ]


def _find_german_voice(adapter, engine: str):
    voices = adapter.list_voices()
    if engine == "omnivoice":
        preferred = next((v for v in voices if v.id == "preset:narrator_female:de"), None)
    elif engine == "qwen":
        preferred = next(
            (v for v in voices if v.speaker.lower() == "vivian" and v.language == "de"), None
        )
    else:
        preferred = next((v for v in voices if v.language == "de"), None)
    if preferred is not None:
        return preferred
    fallback = next((v for v in voices if v.language == "de"), None)
    if fallback is None:
        raise RuntimeError(f"Keine deutsche Standardstimme für {engine} gefunden.")
    return fallback


def _run_one(label: str, adapter, voice, override: dict | None, text: str,
             gpu: GpuCollector) -> dict:
    generation_map = None
    if override is not None:
        generation_map = generation.validate_generation(adapter.model, override)
    cancel = threading.Event()
    gpu_before = gpu.snapshot()
    started_mono = time.monotonic()
    started = time.perf_counter()
    first_chunk_ms = None
    chunks = 0
    pcm_bytes = 0
    rates: set[int] = set()
    digest = hashlib.sha256()
    error = None
    iterator = None
    try:
        kwargs = {"generation": generation_map} if generation_map else {}
        iterator = adapter.synthesize_stream(text, voice, cancel, "", **kwargs)
        for chunk in iterator:
            now = time.perf_counter()
            if first_chunk_ms is None:
                first_chunk_ms = (now - started) * 1000.0
            chunks += 1
            pcm_bytes += len(chunk.pcm)
            digest.update(chunk.pcm)
            rates.add(int(chunk.sample_rate))
    except Exception as exc:  # noqa: BLE001 - report and continue with the next case
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if iterator is not None:
            close = getattr(iterator, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
    total_ms = (time.perf_counter() - started) * 1000.0
    ended_mono = time.monotonic()
    gpu_after = gpu.snapshot()
    sample_rate = next(iter(rates)) if len(rates) == 1 else None
    audio_seconds = (pcm_bytes / 2.0 / sample_rate) if sample_rate else None
    engine = getattr(adapter, "_engine", None)
    engine_seed_after = getattr(engine, "seed", None) if engine is not None else None
    return {
        "label": label,
        "engine": str(adapter.engine_id),
        "voice_id": voice.id,
        "generation": dict(generation_map) if generation_map else {},
        "sha256": digest.hexdigest() if pcm_bytes else "",
        "pcm_bytes": pcm_bytes,
        "sample_rate": sample_rate,
        "audio_seconds": audio_seconds,
        "chunks": chunks,
        "first_chunk_ms": first_chunk_ms,
        "total_ms": total_ms,
        "error": error,
        "engine_seed_after": engine_seed_after,
        "gpu_before": gpu_before,
        "gpu_after": gpu_after,
        "gpu_samples": gpu.window(started_mono, ended_mono),
    }


def _check(checks: list[dict], name: str, passed: bool, detail: str = "",
           required: bool = True) -> None:
    checks.append({
        "name": name,
        "passed": bool(passed),
        "required": bool(required),
        "detail": detail,
    })


def _completed(result: dict) -> bool:
    return (
        result["error"] is None
        and result["pcm_bytes"] > 0
        and result["audio_seconds"] is not None
        and result["audio_seconds"] > 0
    )


def _seed_sequence(prefix: str, adapter, voice, text: str, gpu: GpuCollector,
                   engine: str) -> tuple[list[dict], list[dict]]:
    runs = [
        _run_one(f"{prefix}/default-1", adapter, voice, None, text, gpu),
        _run_one(f"{prefix}/seed0-a", adapter, voice, {"seed": 0}, text, gpu),
        _run_one(f"{prefix}/seed0-b", adapter, voice, {"seed": 0}, text, gpu),
        _run_one(f"{prefix}/seed1", adapter, voice, {"seed": 1}, text, gpu),
        _run_one(f"{prefix}/seedmax", adapter, voice, {"seed": generation.SEED_MAX}, text, gpu),
        _run_one(f"{prefix}/default-2", adapter, voice, None, text, gpu),
    ]
    checks: list[dict] = []
    for result in runs:
        _check(
            checks,
            f"{result['label']}: completed",
            _completed(result),
            result["error"] or f"audio={result['audio_seconds']}s chunks={result['chunks']}",
        )
    if all(_completed(result) for result in runs):
        default1, seed0a, seed0b, seed1, seedmax, default2 = runs
        _check(
            checks,
            f"{prefix}: seed 0 repeat equal",
            seed0a["sha256"] == seed0b["sha256"],
            f"{seed0a['sha256'][:12]} vs {seed0b['sha256'][:12]}",
        )
        _check(
            checks,
            f"{prefix}: seed 0 vs seed 1 differ",
            seed0a["sha256"] != seed1["sha256"],
            f"{seed0a['sha256'][:12]} vs {seed1['sha256'][:12]}",
        )
        _check(
            checks,
            f"{prefix}: seed max differs from seed 0",
            seedmax["sha256"] != seed0a["sha256"],
            f"max={generation.SEED_MAX} hash={seedmax['sha256'][:12]}",
        )
        _check(
            checks,
            f"{prefix}: default vs seed 0 differ",
            default1["sha256"] != seed0a["sha256"],
            f"{default1['sha256'][:12]} vs {seed0a['sha256'][:12]}",
            required=False,
        )
        if engine == "omnivoice":
            _check(
                checks,
                f"{prefix}: default repeat equal",
                default1["sha256"] == default2["sha256"],
                f"{default1['sha256'][:12]} vs {default2['sha256'][:12]}",
            )
        else:
            _check(
                checks,
                f"{prefix}: default repeat observed",
                True,
                f"equal={default1['sha256'] == default2['sha256']} "
                f"({default1['sha256'][:12]} vs {default2['sha256'][:12]})",
                required=False,
            )
            _check(
                checks,
                f"{prefix}: default seed restored",
                all(result.get("engine_seed_after") in (None, -1) for result in runs),
                f"seed_after={[result.get('engine_seed_after') for result in runs]}",
            )
    return runs, checks


def _run_section(name: str, runner, gpu: GpuCollector) -> dict:
    try:
        runs, checks, meta = runner(gpu)
        return {"name": name, "runs": runs, "checks": checks, "meta": meta, "error": None}
    except Exception as exc:  # noqa: BLE001 - keep testing the remaining adapters
        return {
            "name": name,
            "runs": [],
            "checks": [{
                "name": f"{name}: section",
                "passed": False,
                "required": True,
                "detail": f"{type(exc).__name__}: {exc}",
            }],
            "meta": {},
            "error": f"{type(exc).__name__}: {exc}",
        }


def _piper_runner(manager: ModelManager, text: str):
    model = manager.get(MODEL_IDS["piper"])
    def run(gpu: GpuCollector):
        adapter = create_engine(model)
        try:
            adapter.load(ROOT)
            voice = _find_german_voice(adapter, "piper")
            runs = [
                _run_one("piper/default-1", adapter, voice, None, text, gpu),
                _run_one("piper/default-2", adapter, voice, None, text, gpu),
            ]
            checks: list[dict] = []
            for result in runs:
                _check(
                    checks,
                    f"{result['label']}: completed",
                    _completed(result),
                    result["error"] or f"audio={result['audio_seconds']}s",
                )
            if all(_completed(result) for result in runs):
                _check(
                    checks,
                    "piper: repeat hash observed",
                    True,
                    f"equal={runs[0]['sha256'] == runs[1]['sha256']}",
                    required=False,
                )
            _check(
                checks,
                "piper: no generation controls",
                generation.capabilities(model) == {},
                str(generation.capabilities(model)),
            )
            meta = {"backend": "CPU", "voice": voice.id}
            return runs, checks, meta
        finally:
            adapter.unload()
    return run


def _qwen_runner(manager: ModelManager, text: str):
    model = manager.get(MODEL_IDS["qwen"])
    def run(gpu: GpuCollector):
        gpu_info = hardware.detect_gpu()
        if not gpu_info.available:
            raise RuntimeError(f"Qwen CUDA nicht verfügbar: {gpu_info.error}")
        adapter = create_engine(model)
        try:
            adapter.load(ROOT)
            engine = getattr(adapter, "_engine", None)
            if engine is None:
                raise RuntimeError("Qwen-Engine wurde nicht geladen.")
            voice = _find_german_voice(adapter, "qwen")
            runs, checks = _seed_sequence("qwen-cuda", adapter, voice, text, gpu, "qwen")
            meta = {
                "backend": "CUDA",
                "gpu": gpu_info.summary(),
                "voice": voice.id,
                "native_version": getattr(engine, "native_version", None),
                "model_type": getattr(engine, "model_type", None),
                "instruction_control": getattr(engine, "instruction_control", None),
                "binding_version": getattr(engine, "binding_version", None),
                "native_abi_version": getattr(engine, "native_abi_version", None),
            }
            return runs, checks, meta
        finally:
            adapter.unload()
    return run


def _omnivoice_resident_runner(manager: ModelManager, text: str):
    model = manager.get(MODEL_IDS["omnivoice"])
    def run(gpu: GpuCollector):
        adapter = create_engine(model)
        try:
            adapter.load(ROOT)
            if not adapter._server_active or adapter._server_proc is None or adapter._server_proc.poll() is not None:
                raise RuntimeError("OmniVoice-Resident-Server ist nicht aktiv.")
            voice = _find_german_voice(adapter, "omnivoice")
            runs, checks = _seed_sequence(
                "omnivoice-resident", adapter, voice, text, gpu, "omnivoice"
            )
            meta = {
                "backend": "resident server",
                "voice": voice.id,
                "server_port": adapter._server_port,
                "server_generation": adapter._server_generation,
                "backend_status": adapter.backend_status(),
            }
            return runs, checks, meta
        finally:
            adapter.unload()
    return run


def _omnivoice_cli_runner(manager: ModelManager, text: str):
    model = manager.get(MODEL_IDS["omnivoice"])
    def run(gpu: GpuCollector):
        adapter = create_engine(model)
        original_start = adapter._start_server
        adapter._start_server = lambda *args, **kwargs: False  # force CLI path, keep model identity
        try:
            adapter.load(ROOT)
            adapter._start_server = original_start
            if adapter._server_active or adapter._server_port is not None:
                raise RuntimeError("OmniVoice-CLI-Pfad wurde nicht isoliert.")
            voice = _find_german_voice(adapter, "omnivoice")
            runs, checks = _seed_sequence("omnivoice-cli", adapter, voice, text, gpu, "omnivoice")
            meta = {
                "backend": "CLI fallback",
                "voice": voice.id,
                "cli_generation": adapter._cli_generation,
                "backend_status": adapter.backend_status(),
            }
            return runs, checks, meta
        finally:
            adapter._start_server = original_start
            adapter.unload()
    return run


def _print_human(report: dict) -> None:
    print("RealTTS native smoke (unpaced sink, no audio files written)")
    print(f"text: {report['text']}")
    print("")
    for section in report["sections"]:
        print(f"== {section['name']} ==")
        if section["error"]:
            print(f"  ERROR: {section['error']}")
        if section["meta"]:
            print("  meta: " + json.dumps(section["meta"], ensure_ascii=False))
        for result in section["runs"]:
            generation_label = result["generation"] or "default"
            print(
                f"  {result['label']}: voice={result['voice_id']} gen={generation_label} "
                f"hash={result['sha256'][:16] or '-'} audio={result['audio_seconds']}s "
                f"first={result['first_chunk_ms']}ms total={result['total_ms']:.1f}ms "
                f"chunks={result['chunks']} error={result['error']}"
            )
            before = result["gpu_before"].get("devices") or []
            after = result["gpu_after"].get("devices") or []
            if before or after:
                print(
                    f"    gpu before={json.dumps(before, ensure_ascii=False)} "
                    f"after={json.dumps(after, ensure_ascii=False)} "
                    f"samples={len(result['gpu_samples'])}"
                )
        for check in section["checks"]:
            status = "PASS" if check["passed"] else ("FAIL" if check["required"] else "OBSERVE")
            print(f"  [{status}] {check['name']} ({check['detail']})")
        print("")
    print("== summary checks ==")
    for check in report["checks"]:
        status = "PASS" if check["passed"] else ("FAIL" if check["required"] else "OBSERVE")
        print(f"  [{status}] {check['name']} ({check['detail']})")
    summary = report["summary"]
    print("")
    print(
        f"runs={summary['runs']} failed_required={summary['failed_required']} "
        f"failed_optional={summary['failed_optional']} gpu_samples={summary['gpu_samples']}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", default=DEFAULT_TEXT, help="German smoke text")
    parser.add_argument("--dry-run", action="store_true", help="Check install/identity/voices only")
    parser.add_argument("--json", action="store_true", help="Print the complete report as JSON")
    args = parser.parse_args(argv)

    manager = ModelManager()
    setup_errors: list[str] = []
    identities: dict[str, dict] = {}
    for engine, model_id in MODEL_IDS.items():
        status = manager.status(model_id)
        model = manager.get(model_id)
        identity = generation.runtime_identity(model)
        identities[model_id] = identity
        if not status["installed"]:
            setup_errors.append(f"{model_id}: nicht installiert ({status['complete_files']}/{status['file_count']})")
        if not identity["verified"]:
            setup_errors.append(f"{model_id}: Build-Identität nicht verifiziert: {identity.get('errors')}")
    if setup_errors:
        print("Setup nicht vollständig:", file=sys.stderr)
        for message in setup_errors:
            print(f"  - {message}", file=sys.stderr)
        return 2

    planned: dict[str, str] = {}
    for engine, model_id in MODEL_IDS.items():
        adapter = create_engine(manager.get(model_id))
        planned[engine] = _find_german_voice(adapter, engine).id
    if args.dry_run:
        print("Dry-run: Modelle installiert und Build-Identitäten verifiziert.")
        for model_id, identity in identities.items():
            print(f"  {model_id}: {identity['build']}")
        print(f"  voices: {planned}")
        return 0

    settings_path = ROOT / "config" / "settings.json"
    settings_before = settings_path.read_bytes() if settings_path.is_file() else None
    gpu = GpuCollector()
    gpu.start()
    sections: list[dict] = []
    try:
        sections.append(_run_section("piper", _piper_runner(manager, args.text), gpu))
        sections.append(_run_section("qwen-cuda", _qwen_runner(manager, args.text), gpu))
        sections.append(_run_section(
            "omnivoice-resident", _omnivoice_resident_runner(manager, args.text), gpu
        ))
        sections.append(_run_section(
            "omnivoice-cli", _omnivoice_cli_runner(manager, args.text), gpu
        ))
    finally:
        gpu.stop()

    settings_after = settings_path.read_bytes() if settings_path.is_file() else None
    summary_checks: list[dict] = []
    _check(
        summary_checks,
        "config/settings.json unchanged",
        settings_before == settings_after,
        "unchanged" if settings_before == settings_after else "changed during smoke run",
    )
    by_name = {section["name"]: section for section in sections}
    resident = by_name.get("omnivoice-resident", {}).get("runs") or []
    cli = by_name.get("omnivoice-cli", {}).get("runs") or []
    if resident and cli:
        for index, label in ((0, "default"), (1, "seed0")):
            if index < len(resident) and index < len(cli):
                same = resident[index]["sha256"] == cli[index]["sha256"]
                _check(
                    summary_checks,
                    f"omnivoice resident vs cli {label} hash",
                    True,
                    f"equal={same} ({resident[index]['sha256'][:12]} vs {cli[index]['sha256'][:12]})",
                    required=False,
                )

    all_checks = [check for section in sections for check in section["checks"]] + summary_checks
    failed_required = [c for c in all_checks if c["required"] and not c["passed"]]
    failed_optional = [c for c in all_checks if not c["required"] and not c["passed"]]
    with_gpu = sum(len(section["runs"]) for section in sections)
    report = {
        "text": args.text,
        "identities": identities,
        "planned_voices": planned,
        "sections": sections,
        "checks": summary_checks,
        "summary": {
            "runs": with_gpu,
            "failed_required": len(failed_required),
            "failed_optional": len(failed_optional),
            "gpu_samples": sum(len(run["gpu_samples"]) for section in sections for run in section["runs"]),
        },
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 1 if failed_required else 0


if __name__ == "__main__":
    raise SystemExit(main())
