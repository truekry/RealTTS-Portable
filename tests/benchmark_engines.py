#!/usr/bin/env python3
"""Optional engine comparison benchmark for RealTTS (Qwen vs OmniVoice).

Runs against the RealTTS checkout passed via --repo; weights are read-only. No
downloads, no audio output, no voice/settings changes, no device setting changes.
Read-only nvidia-smi monitoring with passive cool-down (>=74 C -> <=68 C) and a
hard 80 C stop.

Outputs (per-pass results and the optional JSON report) are written outside the
repository: by default into a newly created temporary directory. Existing files
and directories are never overwritten or removed.

Usage:
    python tests/benchmark_engines.py --repo <release> --weights-root <release> --json <new-report.json>
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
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
import traceback
from ctypes import wintypes
from pathlib import Path

sys.dont_write_bytecode = True

SPEED = 1.0
OUTPUT_RATE = 24000
DEFAULT_TIMEOUT = 90.0
DEFAULT_TEMP_LIMIT = 80.0
DEFAULT_COOL_TRIGGER = 74.0
DEFAULT_COOL_TARGET = 68.0
DEFAULT_GPU_BUDGET = 440.0
DEFAULT_WALL_BUDGET = 240.0
MAX_GPU_BUDGET_HARD = 480.0

MODEL_IDS = {
    "qwen": "qwen3-tts-0.6b-customvoice-q8",
    "omnivoice": "omnivoice-q8",
}
VOICES = {
    "qwen": "vivian:de",
    "omnivoice": "preset:narrator_female:de",
}
VOICE_LANG = {"qwen": "german", "omnivoice": "German"}

COLD_TEXT = "Guten Tag, die Sprachausgabe ist jetzt bereit."
WARM_SENTENCES = [
    "Guten Morgen, wie geht es dir heute?",
    "Der Zug nach München fährt pünktlich um acht Uhr vom Hauptbahnhof ab.",
    "Im Sommer fahren wir mit dem Fahrrad an den See und machen ein Picknick.",
    "Bitte schalte das Licht aus, bevor du das Haus verlässt.",
    "Die Bibliothek bleibt am Samstag bis achtzehn Uhr geöffnet.",
    "Nach dem Regen roch die Luft im Garten frisch nach Erde und Blumen.",
    "Kannst du mir bitte kurz erklären, wie dieses neue Gerät funktioniert?",
    "Am Dienstag treffen sich die Kolleginnen und Kollegen zur Besprechung im Konferenzraum.",
    "Der Bäcker an der Ecke verkauft jeden Morgen warme Brötchen und frische Brezeln.",
    "Wir haben den ganzen Nachmittag im Museum verbracht und viel über die Geschichte der Stadt gelernt.",
    "Pass bitte auf dich auf!",
    "Der Herbstwind wirbelte die bunten Blätter über den stillen Hof.",
    "Meine Schwester hat mir zum Geburtstag ein spannendes Buch über Astronomie geschenkt.",
    "Wenn du Zeit hast, können wir heute Abend gemeinsam kochen und einen Film schauen.",
    "Das kleine Café am Marktplatz ist bekannt für seinen starken Kaffee und den leckeren Apfelkuchen.",
    "Die Kinder spielten fröhlich im Schnee, bis ihre Wangen rot wurden und die Sonne unterging.",
    "Ich habe gestern eine lange Wanderung durch den Wald gemacht und dabei einen ruhigen Bach entdeckt.",
    "Bitte denken Sie daran, Ihre Unterlagen vor der Abreise vollständig zu prüfen.",
    "Der alte Leuchtturm steht seit über hundert Jahren an der felsigen Küste und trotzt jedem Sturm.",
    "In der nächsten Woche beginnt das neue Semester, und die Studierenden kehren aus den Ferien zurück.",
    "Hast du schon gehört, dass unser Nachbar sein Haus verkauft und nach Wien zieht?",
    "Die Veranstaltung wurde wegen des starken Regens kurzfristig in die Stadthalle verlegt.",
    "Nach einer langen und anstrengenden Arbeitswoche freue ich mich auf ein ruhiges Wochenende mit meiner Familie.",
    "Der Techniker überprüfte sorgfältig alle Leitungen, bevor er die Maschine wieder in Betrieb nahm.",
    "Auf dem Wochenmarkt kauften wir frisches Gemüse, Käse, Brot und einen Strauß bunter Blumen.",
    "Die Geschichte beginnt in einem kleinen Dorf am Rand der Berge, wo alle Bewohner einander kennen.",
    "Während die Sonne langsam hinter den Hügeln verschwand, wurde es im Tal merklich kühler.",
    "Bitte senden Sie mir die Bestätigung per E-Mail, sobald die Buchung abgeschlossen ist.",
    "Obwohl der Weg steil und steinig war, erreichten wir den Gipfel noch vor dem Mittagessen.",
    "Am Ende eines langen Tages saß sie noch lange am Fenster, sah den Sternen zu und dachte an die Reise, die vor ihr lag.",
]
ABORT_TEXT = (
    "An einem ruhigen Sonntagmorgen ging Frau Weber mit ihrem Hund durch den Stadtpark, "
    "während die ersten Sonnenstrahlen die nassen Wege erwärmten. "
    "Sie blieb an der alten Brücke stehen und beobachtete, wie das Wasser langsam unter den steinernen Bögen dahinfloss. "
    "In der Ferne läuteten die Glocken der Dorfkirche, und ein leichter Wind trug den Duft von frisch gemähtem Gras über den Platz. "
    "Nach einer Weile setzte sie sich auf eine Bank und las die Nachrichten, die ihr Bruder ihr aus Hamburg geschickt hatte. "
    "Darin berichtete er von einer langen Reise entlang der Nordsee, von kleinen Fischerdörfern, stürmischen Nächten und einem Leuchtturm, "
    "der schon seit Generationen den Schiffen den Weg nach Hause wies. "
    "Frau Weber lächelte, steckte das Telefon in ihre Tasche und beschloss, am Nachmittag ebenfalls einen Spaziergang am Wasser zu machen."
)
RESTART_SENTENCES = [
    "Nach der Unterbrechung läuft die Sprachausgabe wieder normal weiter.",
    "Die nächste Aufgabe ist abgeschlossen und alles funktioniert wie erwartet.",
]
# 3 shortest + 3 longest of the 30 sentences (0-based indices).
RAW_SUBSET_INDICES = [10, 0, 3, 9, 22, 29]
CPU_SUBSET_INDICES = [10, 29]  # shortest (24 chars) and longest (118 chars)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
else:
    _kernel32 = _psapi = None


class EnduranceError(RuntimeError):
    def __init__(self, message: str, record: dict | None = None) -> None:
        super().__init__(message)
        self.record = record


class SafetyStop(RuntimeError):
    pass


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


_DEVICE_ID_PATTERNS = (
    re.compile(r"\b(?:GPU|MIG)-[A-Za-z0-9_.:-]{4,}\b"),
    re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    re.compile(r"\b(?:[0-9A-Fa-f]{4}:)?[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-9A-Fa-f]\b"),
)
_REPORT_BLOCKED_KEYS = frozenset({"worker_stdout_tail", "worker_stderr_tail", "gpu_uuid", "device_uuid", "serial"})
_DRIVE_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\"'<>|\r\n]*")
_POSIX_ABS_RE = re.compile(r"(?<![\w:])/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+")


def _redact_text(value: object, repo: Path | None = None, runtime: Path | None = None) -> str:
    text = str(value or "")
    for path, label in ((repo, "<code>"), (runtime, "<runtime>")):
        if path is not None:
            raw = str(path)
            if raw:
                text = text.replace(raw, label).replace(raw.replace("\\", "/"), label)
    text = _DRIVE_PATH_RE.sub("<path>", text)
    text = _POSIX_ABS_RE.sub("<path>", text)
    for pattern in _DEVICE_ID_PATTERNS:
        text = pattern.sub("<device-id>", text)
    return " ".join(text.split())


def _sanitize_error(error: object, repo: Path | None = None, runtime: Path | None = None) -> str:
    text = str(error or "").strip() or error.__class__.__name__
    return _redact_text(text, repo, runtime)[:1200]


def _sanitize_report(value: object, repo: Path | None = None, runtime: Path | None = None) -> object:
    if isinstance(value, dict):
        return {
            str(key): _sanitize_report(item, repo, runtime)
            for key, item in value.items()
            if str(key) not in _REPORT_BLOCKED_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_report(item, repo, runtime) for item in value]
    if isinstance(value, str):
        return _redact_text(value, repo, runtime)
    return value


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    handle = _kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return ctypes.get_last_error() == 5
        return code.value == 259
    finally:
        _kernel32.CloseHandle(handle)


def _process_memory(pid: int | None = None) -> dict | None:
    if os.name != "nt":
        return None
    close = pid is not None
    handle = _kernel32.GetCurrentProcess() if pid is None else _kernel32.OpenProcess(0x1000 | 0x0400, False, int(pid))
    if not handle:
        return None
    try:
        counters = _PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return {
            "ws_mb": round(counters.WorkingSetSize / 1048576.0, 2),
            "private_mb": round(counters.PrivateUsage / 1048576.0, 2),
            "peak_ws_mb": round(counters.PeakWorkingSetSize / 1048576.0, 2),
        }
    finally:
        if close:
            _kernel32.CloseHandle(handle)


_GPU_FIELDS = (
    "temperature.gpu", "utilization.gpu", "memory.used", "memory.total",
    "power.draw", "power.limit", "clocks.current.sm", "clocks.current.memory", "fan.speed",
)
_GPU_KEYS = (
    "temperature_c", "util_pct", "mem_used_mb", "mem_total_mb",
    "power_w", "power_limit_w", "sm_clock_mhz", "mem_clock_mhz", "fan_pct",
)


def _number(text: str) -> float | int | None:
    value = text.strip()
    if not value or value.startswith("[") or value.upper() in {"N/A", "NA", "NONE"}:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def query_gpu_name() -> str:
    command = ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return "unknown"
    if completed.returncode != 0:
        return "unknown"
    for line in completed.stdout.splitlines():
        name = _redact_text(line).strip()
        if name:
            return name[:120]
    return "unknown"


def query_gpu() -> dict:
    command = ["nvidia-smi", "--query-gpu=" + ",".join(_GPU_FIELDS), "--format=csv,noheader,nounits"]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=5, creationflags=CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        return {"error": _sanitize_error(exc)}
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return {"error": _sanitize_error(detail[0] if detail else f"Exit-Code {completed.returncode}")}
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return {"error": "nvidia-smi lieferte keine GPU-Zeile"}
    parts = [part.strip() for part in lines[0].split(",")]
    if len(parts) < len(_GPU_KEYS):
        return {"error": f"nvidia-smi-Zeile unvollstaendig ({len(parts)} Felder statt {len(_GPU_KEYS)})"}
    result = {key: _number(part) for key, part in zip(_GPU_KEYS, parts)}
    result["error"] = ""
    return result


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
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": round(float(min(values)), 3),
        "median": round(float(statistics.median(values)), 3),
        "mean": round(float(statistics.mean(values)), 3),
        "p95": round(float(_percentile(values, 0.95)), 3),
        "worst": round(float(max(values)), 3),
    }


def _slope(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    xs = list(range(len(values)))
    mx = statistics.mean(xs)
    my = statistics.mean(values)
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return None
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, values)) / denom, 4)


def _check(checks: list[dict], name: str, passed: bool, detail: str = "") -> None:
    checks.append({"name": name, "passed": bool(passed), "detail": str(detail)[:600]})


class GpuMonitor:
    def __init__(self, temp_limit: float, wall_budget: float, get_server_pid=None,
                 on_hard_stop=None, interval: float = 0.25) -> None:
        self.temp_limit = float(temp_limit)
        self.wall_budget = float(wall_budget)
        self.get_server_pid = get_server_pid
        self.on_hard_stop = on_hard_stop
        self.interval = float(interval)
        self._lock = threading.Lock()
        self._samples: list[dict] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = time.monotonic()
        self._budget_start: float | None = None
        self.phase = "init"
        self.stop_reason = ""
        self.over_temp = False
        self.monitor_errors = 0
        self.last_error = ""

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="engine-compare-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self.phase = phase

    def start_budget(self) -> None:
        self._budget_start = time.monotonic()

    def _set_stop(self, reason: str) -> None:
        first = False
        with self._lock:
            if not self.stop_reason:
                self.stop_reason = reason
                first = True
        if first and callable(self.on_hard_stop):
            try:
                self.on_hard_stop()
            except Exception:  # noqa: BLE001
                pass

    def raise_if_stop(self) -> None:
        if self.stop_reason:
            raise SafetyStop(f"Sicherheitsstopp: {self.stop_reason}")

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample()
            if self._budget_start is not None and time.monotonic() - self._budget_start >= self.wall_budget:
                self._set_stop("wall_budget")
            self._stop.wait(self.interval)

    def _sample(self) -> dict:
        gpu = query_gpu()
        server_pid = None
        if callable(self.get_server_pid):
            try:
                server_pid = self.get_server_pid()
            except Exception:  # noqa: BLE001
                server_pid = None
        worker_mem = _process_memory() or {}
        server_mem = _process_memory(server_pid) if server_pid else None
        with self._lock:
            sample = {
                "t": round(time.monotonic() - self._t0, 3),
                "phase": self.phase,
                "server_pid": server_pid,
                "worker_ws_mb": worker_mem.get("ws_mb"),
                "worker_private_mb": worker_mem.get("private_mb"),
                "server_ws_mb": (server_mem or {}).get("ws_mb"),
            }
            sample.update(gpu)
            self._samples.append(sample)
        if gpu.get("error"):
            self.monitor_errors += 1
            self.last_error = str(gpu["error"])
            if self.monitor_errors >= 3:
                self._set_stop("monitor_error")
        else:
            self.monitor_errors = 0
            temp = gpu.get("temperature_c")
            if temp is not None and float(temp) >= self.temp_limit:
                with self._lock:
                    self.over_temp = True
                self._set_stop("temperature")
        return sample

    def snapshot(self, label: str = "") -> dict:
        sample = self._sample()
        return {
            "label": label,
            "t": sample["t"],
            "phase": sample["phase"],
            "server_pid": sample["server_pid"],
            "worker_mem": _process_memory() or {},
            "server_mem": _process_memory(sample["server_pid"]) if sample["server_pid"] else None,
            "gpu": {key: sample.get(key) for key in _GPU_KEYS + ("error",)},
        }

    def latest(self) -> dict:
        with self._lock:
            return dict(self._samples[-1]) if self._samples else {}

    def samples(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._samples]

    def phase_summary(self) -> dict:
        groups: dict[str, list[dict]] = {}
        for sample in self.samples():
            phase = str(sample.get("phase") or "")
            if phase in {"cold", "cooling", "abort", "restart", "unload", "after", "load"}:
                group = phase
            elif phase.startswith("warm-"):
                try:
                    idx = int(phase.split("-", 1)[1])
                except ValueError:
                    idx = 0
                group = "warm_1_10" if idx <= 10 else ("warm_11_20" if idx <= 20 else "warm_21_30")
            elif phase.startswith("raw-"):
                group = "raw"
            else:
                group = "other"
            groups.setdefault(group, []).append(sample)
        summary = {}
        for group, items in groups.items():
            def vals(key: str) -> list[float]:
                return [float(item[key]) for item in items if item.get(key) is not None]
            summary[group] = {
                "samples": len(items),
                "temperature_c": _stats(vals("temperature_c")),
                "util_pct": _stats(vals("util_pct")),
                "mem_used_mb": _stats(vals("mem_used_mb")),
                "power_w": _stats(vals("power_w")),
                "sm_clock_mhz": _stats(vals("sm_clock_mhz")),
                "worker_ws_mb": _stats(vals("worker_ws_mb")),
                "server_ws_mb": _stats(vals("server_ws_mb")),
            }
        return summary


class Probe:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.feed_ready = threading.Event()
        self.idle = threading.Event()
        self.errors: list[str] = []
        self.metrics: list[dict] = []
        self.states: list[str] = []
        self.statuses: list[str] = []
        self.model_loaded: list[tuple[str, float]] = []
        self.model_load_failed: list[tuple[str, str]] = []

    def reset(self) -> None:
        with self._lock:
            self.feed_ready = threading.Event()
            self.idle = threading.Event()
            self.errors = []
            self.metrics = []
            self.states = []

    def on_state(self, state: str) -> None:
        with self._lock:
            self.states.append(str(state))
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

    def on_status(self, message: str) -> None:
        with self._lock:
            self.statuses.append(str(message))

    def on_model_loaded(self, model_id: str, seconds: float) -> None:
        with self._lock:
            self.model_loaded.append((str(model_id), float(seconds)))

    def on_model_load_failed(self, model_id: str, message: str) -> None:
        with self._lock:
            self.model_load_failed.append((str(model_id), str(message)))


class FileDeltaTracker:
    """Read only newly appended lines from a text file."""
    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.pending = ""

    def read_new(self) -> list[str]:
        if not self.path.is_file():
            return []
        try:
            size = self.path.stat().st_size
            if size < self.offset:
                self.offset = 0
                self.pending = ""
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
                self.offset = handle.tell()
        except OSError:
            return []
        if not data:
            return []
        text = self.pending + data.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self.pending = lines.pop()
        return lines


class JsonlDeltaTracker(FileDeltaTracker):
    def read_new(self) -> list[dict]:
        events = []
        for line in super().read_new():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return events


def _parse_server_lines(lines: list[str]) -> dict:
    parsed = {
        "lines": len(lines),
        "generate_ms": [],
        "codec_decode_ms": [],
        "total_ms": [],
        "lm_forward_ms": [],
        "lm_steps": [],
        "t_frames": [],
        "audio_s": [],
        "rtf": [],
        "backends": [],
        "listening": [],
        "stream_modes": [],
        "prompts": [],
        "done": 0,
    }
    for line in lines:
        m = re.search(r"\[Perf\] Generate ([0-9.]+) ms", line)
        if m:
            parsed["generate_ms"].append(float(m.group(1)))
        m = re.search(r"\[Perf\] CodecDecode ([0-9.]+) ms", line)
        if m:
            parsed["codec_decode_ms"].append(float(m.group(1)))
        m = re.search(r"\[Perf\] Total ([0-9.]+) ms \(T=(\d+), audio ([0-9.]+) s, RTF ([0-9.]+)\)", line)
        if m:
            parsed["total_ms"].append(float(m.group(1)))
            parsed["t_frames"].append(int(m.group(2)))
            parsed["audio_s"].append(float(m.group(3)))
            parsed["rtf"].append(float(m.group(4)))
        m = re.search(r"\[MaskGIT\] Total LM forward: ([0-9.]+) ms across (\d+) steps", line)
        if m:
            parsed["lm_forward_ms"].append(float(m.group(1)))
            parsed["lm_steps"].append(int(m.group(2)))
        m = re.search(r"\[Load\] LM backend: (.+)", line)
        if m:
            parsed["backends"].append(m.group(1).strip())
        m = re.search(r"\[Server\] listening on (127\.0\.0\.1:\d+)", line)
        if m:
            parsed["listening"].append(m.group(1))
        m = re.search(r"\[TTS-Stream\] (.+)", line)
        if m:
            parsed["stream_modes"].append(m.group(1).strip())
        m = re.search(r"\[Prompt\] Built: (.+)", line)
        if m:
            parsed["prompts"].append(m.group(1).strip())
        if "[TTS-Stream] Done" in line:
            parsed["done"] += 1
    return parsed


def _sum_blocks(block: dict | None) -> dict | None:
    if not block:
        return None
    return {
        "blocks": len(block.get("total_ms") or []),
        "generate_ms": round(sum(block.get("generate_ms") or []), 3),
        "codec_decode_ms": round(sum(block.get("codec_decode_ms") or []), 3),
        "total_ms": round(sum(block.get("total_ms") or []), 3),
        "lm_forward_ms": round(sum(block.get("lm_forward_ms") or []), 3),
        "t_frames": list(block.get("t_frames") or []),
        "audio_s": [round(v, 4) for v in (block.get("audio_s") or [])],
        "rtf": list(block.get("rtf") or []),
        "done": block.get("done") or 0,
    }


def _preflight_model(model: dict, repo: Path, weights_root: Path) -> None:
    def resolve(rel: str) -> Path:
        rel_s = str(rel).replace("\\", "/")
        return (weights_root / rel_s) if rel_s.startswith("models/") else (repo / rel_s)

    missing = 0
    incomplete = 0
    for entry in model.get("files", []):
        path = resolve(entry["path"])
        if not path.is_file():
            missing += 1
        elif "size" in entry and path.stat().st_size != int(entry["size"]):
            incomplete += 1
    if missing or incomplete:
        raise RuntimeError(f"Modelldateien nicht bereit ({missing} fehlen, {incomplete} unvollständig).")
    if str(model.get("engine", "")) == "omnivoice":
        omni = model.get("omnivoice") or {}
        for key in ("binary", "base", "tokenizer"):
            value = omni.get(key)
            if not value or not resolve(value).is_file():
                raise RuntimeError(f"OmniVoice-Laufzeit oder Modelldatei fehlt ({key}).")


def _absolute_model(model: dict, repo: Path, weights_root: Path) -> dict:
    def resolve(rel: str) -> str:
        rel_s = str(rel).replace("\\", "/")
        base = weights_root if rel_s.startswith("models/") else repo
        return str((base / rel_s).resolve())

    result = copy.deepcopy(model)
    for entry in result.get("files", []):
        entry["path"] = resolve(entry["path"])
    omni = result.get("omnivoice")
    if isinstance(omni, dict):
        for key in ("binary", "server_binary"):
            if omni.get(key):
                omni[key] = resolve(omni[key])
        for key in ("base", "tokenizer"):
            if omni.get(key):
                omni[key] = resolve(omni[key])
    return result


def _isolate_runtime(repo: Path, runtime: Path) -> None:
    for name in ("cache", "logs", "voices", "config"):
        (runtime / name).mkdir(parents=True, exist_ok=True)
    (runtime / "cache" / "qwen").mkdir(parents=True, exist_ok=True)
    (runtime / "voices" / "qwen").mkdir(parents=True, exist_ok=True)
    perf_path = runtime / "logs" / "performance.jsonl"
    os.environ["REALTTS_PERFORMANCE_LOG"] = str(perf_path)
    os.environ["REALTTS_PERFORMANCE_GPU"] = "0"
    os.environ["HF_HOME"] = str(runtime / "cache" / "huggingface")
    os.environ["HF_HUB_CACHE"] = str(runtime / "cache" / "huggingface" / "hub")
    os.environ["XDG_CACHE_HOME"] = str(runtime / "cache" / "xdg")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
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


def _new_pcm_acc() -> dict:
    return {"bytes": 0, "samples": 0, "sum_sq": 0, "sum": 0, "peak": 0,
            "nonzero": 0, "clipped": 0, "chunks": 0, "sha": hashlib.sha256()}


def _feed_pcm(acc: dict, pcm: bytes) -> None:
    if len(pcm) % 2:
        raise RuntimeError("PCM enthält eine ungerade Byteanzahl.")
    if not pcm:
        return
    import numpy as np
    arr = np.frombuffer(pcm, dtype="<i2")
    if arr.size == 0:
        return
    a64 = arr.astype(np.int64)
    acc["bytes"] += len(pcm)
    acc["samples"] += int(arr.size)
    acc["chunks"] += 1
    acc["sum_sq"] += int(np.dot(a64, a64))
    acc["sum"] += int(arr.sum())
    acc["peak"] = max(acc["peak"], int(np.abs(a64).max()))
    acc["nonzero"] += int(np.count_nonzero(arr))
    acc["clipped"] += int(np.count_nonzero(np.abs(arr) >= 32767))
    acc["sha"].update(pcm)


def _finish_pcm(acc: dict) -> dict:
    samples = int(acc["samples"])
    duration = samples / float(OUTPUT_RATE) if samples else 0.0
    rms = math.sqrt(acc["sum_sq"] / samples) if samples else 0.0
    mean = acc["sum"] / samples if samples else 0.0
    nonzero_ratio = acc["nonzero"] / samples if samples else 0.0
    clipped_ratio = acc["clipped"] / samples if samples else 0.0
    errors: list[str] = []
    if acc["bytes"] <= 0 or samples <= 0:
        errors.append("keine PCM-Daten")
    if acc["bytes"] % 2:
        errors.append("ungerade Byteanzahl")
    if duration < 0.15:
        errors.append(f"Audio zu kurz ({duration:.3f} s)")
    if duration > 60.0:
        errors.append(f"Audio unplausibel lang ({duration:.3f} s)")
    if rms < 20.0:
        errors.append(f"RMS zu niedrig ({rms:.2f})")
    if acc["peak"] < 100:
        errors.append(f"Peak zu niedrig ({acc['peak']})")
    if nonzero_ratio < 0.01:
        errors.append(f"fast nur Nullwerte ({nonzero_ratio:.4f})")
    if clipped_ratio > 0.05:
        errors.append(f"zu viel Clipping ({clipped_ratio:.4f})")
    if abs(mean) > 8000.0:
        errors.append(f"extremer DC-Offset ({mean:.1f})")
    return {
        "bytes": int(acc["bytes"]), "samples": samples, "chunks": int(acc["chunks"]),
        "seconds": round(duration, 4), "rms": round(rms, 2), "peak": int(acc["peak"]),
        "mean": round(mean, 2), "nonzero_ratio": round(nonzero_ratio, 4),
        "clipped_ratio": round(clipped_ratio, 6),
        "dc_offset_warning": abs(mean) > 1000.0,
        "sha256_prefix": acc["sha"].hexdigest()[:16],
        "valid": not errors, "errors": errors,
    }


def _wrap_http(adapter, http_calls: list[dict]) -> None:
    if getattr(adapter, "engine_id", "") != "omnivoice":
        return
    original = adapter._server_request

    def timed_request(path, payload, timeout, cancel):
        started = time.perf_counter()
        body = None
        try:
            body = original(path, payload, timeout, cancel)
            return body
        finally:
            ended = time.perf_counter()
            http_calls.append({
                "start_perf": started,
                "end_perf": ended,
                "duration_ms": round((ended - started) * 1000.0, 3),
                "body_bytes": len(body) if body else 0,
                "body_none": body is None,
                "cancelled": bool(cancel is not None and cancel.is_set()),
            })

    adapter._server_request = timed_request


def _adapter_state(controller, engine: str, probe: Probe | None, engine_creations: list[dict]) -> dict:
    adapter = getattr(controller, "_adapter", None) if controller is not None else None
    state = {
        "adapter_id": id(adapter) if adapter is not None else None,
        "loaded_model_id": controller.loaded_model_id() if controller is not None else None,
        "engine_creations": len(engine_creations),
        "model_loaded_callbacks": len(probe.model_loaded) if probe is not None else 0,
        "engine": engine,
    }
    if adapter is None:
        state["inner_id"] = None
        return state
    if engine == "qwen":
        inner = getattr(adapter, "_engine", None)
        state["inner_id"] = id(inner) if inner is not None else None
        producer = getattr(adapter, "_producer", None)
        state["producer_alive"] = bool(producer is not None and producer.is_alive())
        state["native_version"] = getattr(inner, "native_version", None)
        state["model_type"] = getattr(inner, "model_type", None)
        state["binding_version"] = getattr(inner, "binding_version", None)
        state["native_abi_version"] = getattr(inner, "native_abi_version", None)
    elif engine == "omnivoice":
        proc = getattr(adapter, "_server_proc", None)
        state["inner_id"] = int(proc.pid) if proc is not None else None
        state["server_port"] = getattr(adapter, "_server_port", None)
        state["server_generation"] = getattr(adapter, "_server_generation", None)
        state["server_active"] = bool(getattr(adapter, "_server_active", False))
        state["server_dirty"] = bool(getattr(adapter, "_server_dirty", False))
        state["server_proc_running"] = bool(proc is not None and proc.poll() is None)
        state["server_pid_alive"] = _pid_alive(state["inner_id"])
        state["force_cpu"] = bool(getattr(adapter, "_force_cpu", False))
        state["backend_status"] = adapter.backend_status() if hasattr(adapter, "backend_status") else None
    return state


def _wait_event(event: threading.Event, timeout: float, monitor: GpuMonitor, label: str) -> None:
    deadline = time.monotonic() + timeout
    while not event.wait(0.05):
        monitor.raise_if_stop()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{label}: Zeitlimit von {timeout:.0f} s überschritten.")


def _thermal_pause(monitor: GpuMonitor, trigger: float, target: float, max_wait: float) -> dict | None:
    if trigger <= 0.0:
        return None
    monitor.set_phase("cooling")
    probe = monitor.snapshot("cooling_probe")
    temp = (probe.get("gpu") or {}).get("temperature_c")
    if temp is None or float(temp) < trigger:
        return None
    started = time.monotonic()
    min_temp = float(temp)
    while True:
        monitor.raise_if_stop()
        cur = monitor.latest()
        value = cur.get("temperature_c")
        if value is not None:
            min_temp = min(min_temp, float(value))
            if float(value) <= target:
                break
        if time.monotonic() - started >= max_wait:
            raise SafetyStop(f"cooling_timeout: {value} °C > {target} °C nach {max_wait:.0f} s")
        time.sleep(0.2)
    after = monitor.latest()
    return {
        "before_c": temp, "after_c": after.get("temperature_c"), "min_c": min_temp,
        "waited_s": round(time.monotonic() - started, 3), "target_c": target,
    }


def _active_elapsed(phase_started: float, cooling_total_s: float) -> float:
    return max(0.0, time.monotonic() - phase_started - cooling_total_s)


def _run_controller_utterance(controller, probe: Probe, model_id: str, voice_id: str, text: str,
                              engine: str, timeout: float, monitor: GpuMonitor,
                              engine_creations: list[dict], expected: dict | None,
                              checks: list[dict], label: str, http_calls: list[dict],
                              server_tracker: FileDeltaTracker | None, perf_tracker: JsonlDeltaTracker) -> dict:
    probe.reset()
    uid = f"cmp-{time.monotonic_ns()}"
    started = time.perf_counter()
    started_mono = time.monotonic()
    deadline = started_mono + timeout
    acc = _new_pcm_acc()
    first_pcm_ms = None
    drain_ms = None
    chunks = 0
    seen_meta_indices: set[int] = set()
    sample_rates: set[int] = set()
    http_before = len(http_calls)
    perf_before_events = perf_tracker.read_new()  # drain any startup/load events
    server_before_lines = server_tracker.read_new() if server_tracker is not None else []
    try:
        controller.speak(model_id, text, voice_id, SPEED, instruct="", utterance_id=uid,
                         mode="live", pauses_ms=None)
        while not probe.feed_ready.wait(0.05):
            monitor.raise_if_stop()
            if time.monotonic() >= deadline:
                raise TimeoutError("AudioFeed wurde nicht veröffentlicht.")
        seq = 0
        while True:
            monitor.raise_if_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("audio_next hat das Zeitlimit überschritten.")
            result = controller.audio_next(uid, seq, min(0.2, remaining))
            if result.get("pending"):
                continue
            if result.get("stale"):
                raise RuntimeError("AudioFeed ist veraltet.")
            if result.get("done"):
                if result.get("cancelled"):
                    raise RuntimeError("Wiedergabe wurde unerwartet abgebrochen.")
                if result.get("error"):
                    raise RuntimeError(str(result["error"]))
                drain_ms = (time.perf_counter() - started) * 1000.0
                break
            pcm = result.get("pcm") or b""
            if not pcm:
                continue
            if first_pcm_ms is None:
                first_pcm_ms = (time.perf_counter() - started) * 1000.0
            seq = int(result["seq"])
            chunks += 1
            sample_rates.add(int(result.get("sample_rate") or 0))
            meta = result.get("meta")
            if isinstance(meta, dict) and "index" in meta:
                seen_meta_indices.add(int(meta["index"]))
            _feed_pcm(acc, pcm)
        if first_pcm_ms is None or drain_ms is None or acc["bytes"] <= 0:
            raise RuntimeError("Es wurden keine vollständigen PCM-Daten abgerufen.")
        if not controller.audio_finished(uid):
            raise RuntimeError("audio_finished wurde nicht angenommen.")
        _wait_event(probe.idle, max(5.0, timeout), monitor, "Warten auf idle")
        finished_ms = (time.perf_counter() - started) * 1000.0
        if probe.errors:
            raise RuntimeError(probe.errors[0])
        metrics = probe.metrics[-1] if probe.metrics else {}
        if not metrics or metrics.get("cancelled"):
            raise RuntimeError("Wiedergabe wurde nicht sauber abgeschlossen.")
    except Exception:
        controller.stop()
        raise
    pcm = _finish_pcm(acc)
    state = _adapter_state(controller, engine, probe, engine_creations)
    perf_events = perf_tracker.read_new()
    if server_tracker is not None:
        time.sleep(0.03)
        server_lines = server_before_lines + server_tracker.read_new()
        parsed_server = _parse_server_lines(server_lines)
        if not parsed_server["total_ms"]:
            time.sleep(0.12)
            server_lines += server_tracker.read_new()
            parsed_server = _parse_server_lines(server_lines)
        server_block = _sum_blocks(parsed_server)
    else:
        server_block = None
    new_http = http_calls[http_before:]
    http = new_http[-1] if new_http else None
    failures: list[str] = []
    if sample_rates != {OUTPUT_RATE}:
        failures.append(f"unerwartete Ausgaberate: {sorted(sample_rates)}")
    if not pcm["valid"]:
        failures.append("PCM ungültig: " + ", ".join(pcm["errors"]))
    if seen_meta_indices != {0}:
        failures.append(f"unerwartete Segmentindizes: {sorted(seen_meta_indices)}")
    if int(metrics.get("segments") or 0) != 1:
        failures.append(f"segments={metrics.get('segments')} statt 1")
    if abs(float(metrics.get("audio_seconds") or 0.0) - pcm["seconds"]) > 0.05:
        failures.append(f"audio_seconds={metrics.get('audio_seconds')} != PCM {pcm['seconds']:.4f}")
    if probe.errors:
        failures.append("Probe-Fehler: " + "; ".join(probe.errors))
    if probe.model_load_failed:
        failures.append(f"Modell-Ladefehler: {probe.model_load_failed}")
    if state.get("adapter_id") is None:
        failures.append("kein Adapter geladen")
    if state.get("loaded_model_id") != model_id:
        failures.append(f"loaded_model_id={state.get('loaded_model_id')!r} statt {model_id!r}")
    if state.get("engine_creations") != 1:
        failures.append(f"engine_creations={state.get('engine_creations')} statt 1")
    if state.get("model_loaded_callbacks") != 1:
        failures.append(f"model_loaded_callbacks={state.get('model_loaded_callbacks')} statt 1")
    if engine == "qwen":
        if state.get("inner_id") is None or state.get("producer_alive"):
            failures.append(f"Qwen-Zustand unerwartet: inner={state.get('inner_id')} producer_alive={state.get('producer_alive')}")
    elif engine == "omnivoice":
        if not state.get("server_active") or not state.get("server_proc_running") or state.get("inner_id") is None:
            failures.append(f"OmniVoice-Server nicht aktiv: {state}")
    if expected is not None:
        if state.get("adapter_id") != expected.get("adapter_id"):
            failures.append("Adapter nicht wiederverwendet")
        if state.get("engine_creations") != 1 or state.get("model_loaded_callbacks") != 1:
            failures.append("Engine/Modell unerwartet neu geladen")
        if expected.get("inner_id") is not None and state.get("inner_id") != expected.get("inner_id"):
            failures.append(f"innere Engine geändert: {state.get('inner_id')} != {expected.get('inner_id')}")
        if expected.get("inner_id_not") is not None:
            if state.get("inner_id") == expected.get("inner_id_not") or _pid_alive(expected.get("inner_id_not")):
                failures.append(f"alte Server-PID {expected.get('inner_id_not')} noch aktiv")
        if expected.get("min_generation") is not None and (state.get("server_generation") or 0) < int(expected["min_generation"]):
            failures.append(f"Servergeneration {state.get('server_generation')} < {expected['min_generation']}")
        if expected.get("require_zero_load") and float(metrics.get("load_seconds") or 0.0) != 0.0:
            failures.append(f"load_seconds={metrics.get('load_seconds')} statt 0.0")
    if label:
        _check(checks, f"{label}: PCM/Ablauf/Engine", not failures,
               f"pcm={pcm['seconds']}s first={first_pcm_ms:.1f}ms finished={finished_ms:.1f}ms "
               + ("; ".join(failures) if failures else "ok"))
    record = {
        "label": label, "text": text, "chars": len(text),
        "first_pcm_ms": round(first_pcm_ms, 3), "drain_ms": round(drain_ms, 3),
        "finished_ms": round(finished_ms, 3), "pcm": pcm, "chunks": chunks,
        "sample_rates": sorted(sample_rates), "meta_indices": sorted(seen_meta_indices),
        "metrics": {k: metrics.get(k) for k in (
            "segments", "load_seconds", "synthesis_seconds", "audio_seconds", "speech_seconds",
            "silence_seconds", "total_seconds", "first_chunk_seconds", "queue_wait_seconds",
            "cancelled", "engine", "model_id", "voice_id")},
        "state": state,
        "http": http,
        "server_perf": server_block,
        "perf_events": perf_events,
        "worker_mem": _process_memory() or {},
        "server_mem": _process_memory(state.get("inner_id")) if engine == "omnivoice" and state.get("inner_id") else None,
        "gpu_latest": monitor.latest(),
    }
    if failures:
        raise EnduranceError(f"{label}: " + "; ".join(failures), record)
    return record


def _run_controller_abort(controller, probe: Probe, model_id: str, voice_id: str, text: str,
                          engine: str, timeout: float, monitor: GpuMonitor,
                          engine_creations: list[dict], checks: list[dict],
                          http_calls: list[dict], server_tracker: FileDeltaTracker | None,
                          perf_tracker: JsonlDeltaTracker) -> dict:
    probe.reset()
    uid = f"abort-{time.monotonic_ns()}"
    started = time.perf_counter()
    deadline = time.monotonic() + timeout
    failures: list[str] = []
    http_before = len(http_calls)
    perf_tracker.read_new()
    if server_tracker is not None:
        server_tracker.read_new()
    stage = ""
    wait_before_stop_ms = None
    old_pid = None
    old_generation = None
    stop_called = False
    try:
        controller.speak(model_id, text, voice_id, SPEED, instruct="", utterance_id=uid,
                         mode="live", pauses_ms=None)
        if engine == "qwen":
            while True:
                monitor.raise_if_stop()
                if time.monotonic() >= deadline:
                    raise TimeoutError("Qwen-Abbruch: Producer nicht aktiv.")
                if probe.metrics:
                    raise RuntimeError("Qwen-Segment vor Abbruch fertig.")
                adapter = getattr(controller, "_adapter", None)
                producer = getattr(adapter, "_producer", None) if adapter is not None else None
                if controller.state() == "playing" and producer is not None and producer.is_alive():
                    time.sleep(0.15)
                    if producer.is_alive() and not probe.metrics:
                        stage = "qwen_producer_alive"
                        wait_before_stop_ms = round((time.perf_counter() - started) * 1000.0, 3)
                        break
                time.sleep(0.02)
        else:
            while controller.state() != "playing":
                monitor.raise_if_stop()
                if time.monotonic() >= deadline:
                    raise TimeoutError("OmniVoice-Abbruch: playing nicht erreicht.")
                if probe.metrics:
                    raise RuntimeError("OmniVoice-Segment vor Abbruch fertig.")
                time.sleep(0.02)
            adapter = getattr(controller, "_adapter", None)
            proc = getattr(adapter, "_server_proc", None) if adapter is not None else None
            if proc is None or proc.poll() is not None:
                raise RuntimeError("OmniVoice-Server vor Abbruch nicht aktiv.")
            time.sleep(0.4)
            if probe.metrics or proc.poll() is not None:
                raise RuntimeError("OmniVoice-Segment/Server vor Abbruch beendet.")
            stage = "omnivoice_request_inflight"
            old_pid = int(proc.pid)
            old_generation = int(getattr(adapter, "_server_generation", 0) or 0)
            wait_before_stop_ms = round((time.perf_counter() - started) * 1000.0, 3)
        before = _adapter_state(controller, engine, probe, engine_creations)
        controller.stop()
        stop_called = True
        _wait_event(probe.idle, 30.0, monitor, "Warten auf idle nach Abbruch")
        if not probe.metrics or not probe.metrics[-1].get("cancelled"):
            failures.append("Metriken melden cancelled nicht True")
        if probe.errors:
            failures.append("Probe-Fehler: " + "; ".join(probe.errors))
        after = _adapter_state(controller, engine, probe, engine_creations)
        if after.get("adapter_id") != before.get("adapter_id") or after.get("loaded_model_id") != model_id:
            failures.append("Adapter/Modell nach Abbruch geändert")
        if engine == "qwen":
            if after.get("inner_id") != before.get("inner_id") or after.get("producer_alive"):
                failures.append("Qwen-Engine nach Abbruch geändert oder Producer lebt")
        else:
            if before.get("inner_id") != old_pid or after.get("inner_id") is not None:
                failures.append(f"OmniVoice-PID vor/nach Abbruch unerwartet: {before.get('inner_id')}/{after.get('inner_id')}")
            if not after.get("server_dirty") or _pid_alive(old_pid):
                failures.append(f"OmniVoice-Server nicht sauber beendet/vorgemerkt (dirty={after.get('server_dirty')}, old_alive={_pid_alive(old_pid)})")
        perf_events = perf_tracker.read_new()
        if server_tracker is not None:
            time.sleep(0.03)
            server_block = _sum_blocks(_parse_server_lines(server_tracker.read_new()))
            server_tracker.pending = ""
        else:
            server_block = None
        new_http = http_calls[http_before:]
        abort_ms = round((time.perf_counter() - started) * 1000.0, 3)
        _check(checks, "Abbruch: Stop/cancelled/Engine-Erhalt", not failures,
               f"stage={stage} abort_ms={abort_ms} " + ("; ".join(failures) if failures else "ok"))
        record = {
            "text": text, "chars": len(text), "stage": stage, "wait_before_stop_ms": wait_before_stop_ms,
            "abort_ms": abort_ms, "old_server_pid": old_pid, "old_generation": old_generation,
            "before": before, "after": after, "metrics": probe.metrics[-1] if probe.metrics else {},
            "http": new_http[-1] if new_http else None, "server_perf": server_block,
            "perf_events": perf_events, "gpu_latest": monitor.latest(),
        }
        if failures:
            raise EnduranceError("Abbruch: " + "; ".join(failures), record)
        return record
    except Exception:
        if not stop_called:
            controller.stop()
        raise


def _summarize_warm(warm: list[dict], engine: str) -> dict:
    if not warm:
        return {"n": 0}
    first = [float(x.get("first_pcm_ms", x.get("first_chunk_ms", 0.0))) for x in warm]
    finished = [float(x.get("finished_ms", x.get("total_ms", 0.0))) for x in warm]
    pcm_s = [float(x["pcm"]["seconds"]) for x in warm]
    prod = [s / (f / 1000.0) for f, s in zip(finished, pcm_s) if f > 0]
    rtf = [f / (s * 1000.0) for f, s in zip(finished, pcm_s) if s > 0]
    chars = [float(x["chars"]) for x in warm]
    # Simple linear fit: finished_ms = intercept + slope * audio_seconds
    n = len(warm)
    mx = statistics.mean(pcm_s)
    my = statistics.mean(finished)
    denom = sum((x - mx) ** 2 for x in pcm_s)
    slope = (sum((x - mx) * (y - my) for x, y in zip(pcm_s, finished)) / denom) if denom > 0 else None
    intercept = (my - slope * mx) if slope is not None else None
    summary = {
        "n": n,
        "total_audio_seconds": round(sum(pcm_s), 3),
        "total_wall_seconds": round(sum(finished) / 1000.0, 3),
        "first_pcm_ms": _stats(first),
        "drain_ms": _stats([float(x.get("drain_ms", 0.0)) for x in warm]),
        "finished_ms": _stats(finished),
        "pcm_seconds": _stats(pcm_s),
        "wall_to_audio_ratio": _stats(rtf),
        "audio_seconds_per_wall_second": _stats(prod),
        "first_10": {
            "first_pcm_ms": _stats(first[:10]), "finished_ms": _stats(finished[:10]),
            "audio_seconds_per_wall_second": _stats(prod[:10]),
        },
        "last_10": {
            "first_pcm_ms": _stats(first[-10:]), "finished_ms": _stats(finished[-10:]),
            "audio_seconds_per_wall_second": _stats(prod[-10:]),
        },
        "first_pcm_slope_ms_per_segment": _slope(first),
        "finished_slope_ms_per_segment": _slope(finished),
        "finished_per_audio_second_fit": {
            "intercept_ms": round(intercept, 3) if intercept is not None else None,
            "slope_ms_per_audio_second": round(slope, 3) if slope is not None else None,
        },
        "sha256_unique": len({x["pcm"]["sha256_prefix"] for x in warm}),
        "all_pcm_valid": all(x["pcm"]["valid"] for x in warm),
        "dc_offset_warnings": [x["label"] for x in warm if x["pcm"].get("dc_offset_warning")],
    }
    # Short/long buckets: 8 shortest and 8 longest by chars (deterministic)
    order = sorted(range(n), key=lambda i: (warm[i]["chars"], i))
    short_idx = order[:8]
    long_idx = order[-8:]
    summary["short_8"] = {
        "chars": _stats([float(warm[i]["chars"]) for i in short_idx]),
        "finished_ms": _stats([finished[i] for i in short_idx]),
        "pcm_seconds": _stats([pcm_s[i] for i in short_idx]),
        "audio_seconds_per_wall_second": _stats([prod[i] for i in short_idx]),
    }
    summary["long_8"] = {
        "chars": _stats([float(warm[i]["chars"]) for i in long_idx]),
        "finished_ms": _stats([finished[i] for i in long_idx]),
        "pcm_seconds": _stats([pcm_s[i] for i in long_idx]),
        "audio_seconds_per_wall_second": _stats([prod[i] for i in long_idx]),
    }
    if engine == "qwen":
        ev_first = []
        ev_ret = []
        ev_total = []
        ev_queue = []
        for x in warm:
            for ev in x.get("perf_events") or []:
                if ev.get("event") == "qwen_first_output":
                    ev_first.append(float(ev.get("producer_ms") or 0.0))
                elif ev.get("event") == "qwen_producer_return":
                    ev_ret.append(float(ev.get("duration_ms") or 0.0))
                elif ev.get("event") == "qwen_synthesize_done":
                    ev_total.append(float(ev.get("total_ms") or 0.0))
                    ev_queue.append(float(ev.get("consumer_queue_wait_ms") or 0.0))
        summary["qwen_events"] = {
            "first_output_producer_ms": _stats(ev_first),
            "producer_return_ms": _stats(ev_ret),
            "synthesize_done_total_ms": _stats(ev_total),
            "consumer_queue_wait_ms": _stats(ev_queue),
        }
    else:
        http_ms = [float(x["http"]["duration_ms"]) for x in warm if x.get("http")]
        server_total = [float(x["server_perf"]["total_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        generate = [float(x["server_perf"]["generate_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        codec = [float(x["server_perf"]["codec_decode_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        lm = [float(x["server_perf"]["lm_forward_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        post_http_first = []
        for x in warm:
            if x.get("http") and x.get("first_pcm_ms") is not None:
                post_http_first.append(max(0.0, float(x["first_pcm_ms"]) - float(x["http"]["duration_ms"])))
        summary["omnivoice_events"] = {
            "http_wait_ms": _stats(http_ms),
            "server_total_ms": _stats(server_total),
            "server_generate_ms": _stats(generate),
            "server_codec_decode_ms": _stats(codec),
            "server_lm_forward_ms": _stats(lm),
            "first_pcm_minus_http_ms": _stats(post_http_first),
        }
    return summary


def _summarize_controller_events(warm: list[dict]) -> dict:
    keys = ("adapter_seconds", "process_seconds", "first_output_seconds", "feed_wait_seconds",
            "pause_wait_seconds", "pacing_wait_seconds", "stall_seconds", "speech_seconds", "active_seconds")
    collected = {key: [] for key in keys}
    for item in warm:
        for ev in item.get("perf_events") or []:
            if ev.get("event") == "playback.segment":
                for key in keys:
                    if key in ev and ev[key] is not None:
                        collected[key].append(float(ev[key]))
    return {key: _stats(vals) for key, vals in collected.items()}


def _summarize_memory(warm: list[dict], monitor: GpuMonitor, snapshots: dict, baseline: dict) -> dict:
    def vals_from(items, getter):
        return [float(v) for v in (getter(x) for x in items) if v is not None]
    ws = vals_from(warm, lambda x: (x.get("worker_mem") or {}).get("ws_mb"))
    private = vals_from(warm, lambda x: (x.get("worker_mem") or {}).get("private_mb"))
    server = vals_from(warm, lambda x: (x.get("server_mem") or {}).get("ws_mb"))
    vram = vals_from(warm, lambda x: (x.get("gpu_latest") or {}).get("mem_used_mb"))
    samples = monitor.samples()
    peak_vram = max((float(s["mem_used_mb"]) for s in samples if s.get("mem_used_mb") is not None), default=None)
    base_vram = (baseline.get("gpu") or {}).get("mem_used_mb")
    after = snapshots.get("after_unload") or {}
    after_vram = (after.get("gpu") or {}).get("mem_used_mb")
    return {
        "worker_ws_mb": _stats(ws),
        "worker_private_mb": _stats(private),
        "server_ws_mb": _stats(server),
        "vram_used_mb": _stats(vram),
        "worker_ws_slope_mb_per_segment": _slope(ws),
        "server_ws_slope_mb_per_segment": _slope(server),
        "vram_slope_mb_per_segment": _slope(vram),
        "peak_vram_used_mb": peak_vram,
        "baseline_vram_used_mb": base_vram,
        "after_unload_vram_used_mb": after_vram,
        "peak_vram_delta_vs_baseline_mb": round(peak_vram - float(base_vram), 2) if peak_vram is not None and base_vram is not None else None,
        "after_unload_vram_delta_vs_baseline_mb": round(float(after_vram) - float(base_vram), 2) if after_vram is not None and base_vram is not None else None,
    }


def _worker_controller(args, repo: Path, weights_root: Path, runtime: Path, model: dict,
                       worker_model: dict, engine: str, model_id: str, voice_id: str,
                       checks: list[dict], result: dict, monitor_holder: dict) -> None:
    import core.playback as playback
    from core.audio import OUTPUT_RATE as rate_check
    if int(rate_check) != OUTPUT_RATE:
        raise RuntimeError("Unerwartete Ausgaberate des PlaybackControllers.")
    import numpy  # noqa: F401

    http_calls: list[dict] = []
    server_log = runtime / "logs" / "omnivoice-server.log"
    server_tracker = FileDeltaTracker(server_log) if engine == "omnivoice" else None
    perf_tracker = JsonlDeltaTracker(runtime / "logs" / "performance.jsonl")
    active_cancel = threading.Event()
    monitor_holder["active_cancel"] = active_cancel
    monitor = monitor_holder["monitor"]
    adapter_ref = None

    def get_server_pid() -> int | None:
        if engine != "omnivoice" or adapter_ref is None:
            return None
        proc = getattr(adapter_ref, "_server_proc", None)
        return int(proc.pid) if proc is not None and proc.poll() is None else None

    monitor.get_server_pid = get_server_pid
    probe = Probe()
    callbacks = playback.PlaybackCallbacks(
        on_state=probe.on_state, on_status=probe.on_status, on_error=probe.on_error,
        on_metrics=probe.on_metrics, on_model_loaded=probe.on_model_loaded,
        on_model_load_failed=probe.on_model_load_failed,
    )
    engine_creations: list[dict] = []
    original_create = playback.create_engine

    def counting_create(model_cfg):
        nonlocal adapter_ref
        created = original_create(model_cfg)
        engine_creations.append({"model_id": model_cfg.get("id"), "adapter_id": id(created)})
        if engine == "omnivoice":
            _wrap_http(created, http_calls)
        adapter_ref = created
        return created

    playback.create_engine = counting_create
    controller = playback.PlaybackController([worker_model], callbacks)
    monitor_holder["controller"] = controller
    if controller.current_speed() != SPEED:
        controller.set_speed(SPEED)
    phase_started = time.monotonic()
    cooling_pauses: list[dict] = result["cooling_pauses"]
    result["controller"] = {"http_calls_total": 0}

    def pause_for_thermal(next_label: str) -> None:
        cool = _thermal_pause(monitor, args.cool_trigger, args.cool_target, 90.0)
        if cool:
            cooling_pauses.append({"step": next_label, **cool})
            result["cooling_total_s"] = round(result.get("cooling_total_s", 0.0) + cool["waited_s"], 3)
        monitor.raise_if_stop()
        if _active_elapsed(phase_started, result.get("cooling_total_s", 0.0)) > args.active_budget:
            raise SafetyStop("gpu_budget")
        monitor.set_phase(next_label)

    current_step = {"step": "cold", "text": COLD_TEXT}
    pause_for_thermal("cold")
    cold = _run_controller_utterance(
        controller, probe, model_id, voice_id, COLD_TEXT, engine, args.timeout, monitor,
        engine_creations, None, checks, "cold", http_calls, server_tracker, perf_tracker,
    )
    adapter_ref = getattr(controller, "_adapter", None)
    result["cold"] = cold
    result["snapshots"]["after_cold"] = monitor.snapshot("after_cold")
    cold_state = cold["state"]
    if engine == "omnivoice" and cold_state.get("inner_id"):
        result["server_pids"].append(int(cold_state["inner_id"]))
    base_expected = {
        "adapter_id": cold_state["adapter_id"], "loaded_model_id": model_id,
        "engine_creations": 1, "model_loaded_callbacks": 1,
        "inner_id": cold_state["inner_id"], "require_zero_load": True,
    }
    _check(checks, "cold: eine Engine-Erstellung / ein Ladecallback",
           len(engine_creations) == 1 and len(probe.model_loaded) == 1 and not probe.model_load_failed,
           f"creations={len(engine_creations)} loaded={len(probe.model_loaded)} failed={probe.model_load_failed}")
    warm = result["warm"]
    for idx, sentence in enumerate(WARM_SENTENCES, 1):
        step = f"warm-{idx:02d}"
        current_step = {"step": step, "text": sentence}
        pause_for_thermal(step)
        rec = _run_controller_utterance(
            controller, probe, model_id, voice_id, sentence, engine, args.timeout, monitor,
            engine_creations, base_expected, checks, step, http_calls, server_tracker, perf_tracker,
        )
        warm.append(rec)
    result["snapshots"]["after_warm"] = monitor.snapshot("after_warm")
    result["warm_summary"] = _summarize_warm(warm, engine)
    result["controller_events"] = _summarize_controller_events(warm)
    _check(checks, "warm: 30 Segmente vollständig/PCM gültig",
           len(warm) == 30 and all(x["pcm"]["valid"] for x in warm),
           f"n={len(warm)} valid={sum(1 for x in warm if x['pcm']['valid'])}")
    warm_inner = sorted({x["state"]["inner_id"] for x in warm})
    warm_adapters = sorted({x["state"]["adapter_id"] for x in warm})
    _check(checks, "warm: Adapter/innere Engine wiederverwendet",
           len(warm_adapters) == 1 and warm_adapters[0] == base_expected["adapter_id"]
           and (engine == "omnivoice" or warm_inner == [base_expected["inner_id"]]),
           f"adapters={warm_adapters} inner={warm_inner}")
    if engine == "omnivoice":
        _check(checks, "warm: OmniVoice-Server-PID identisch", len(warm_inner) == 1 and warm_inner[0] == base_expected["inner_id"],
               f"pids={warm_inner}")
    _check(checks, "warm: load_seconds=0 in allen 30 Segmenten",
           all(float((x.get("metrics") or {}).get("load_seconds") or 0.0) == 0.0 for x in warm),
           f"load_seconds={sorted({(x.get('metrics') or {}).get('load_seconds') for x in warm})}")
    if args.restart:
        current_step = {"step": "abort", "text": ABORT_TEXT}
        pause_for_thermal("abort")
        abort = _run_controller_abort(
            controller, probe, model_id, voice_id, ABORT_TEXT, engine, max(args.timeout, 45.0),
            monitor, engine_creations, checks, http_calls, server_tracker, perf_tracker,
        )
        result["abort"] = abort
        result["snapshots"]["after_abort"] = monitor.snapshot("after_abort")
        if engine == "omnivoice" and abort.get("old_server_pid"):
            result["server_pids"].append(int(abort["old_server_pid"]))
        restart_expected = dict(base_expected)
        if engine == "omnivoice":
            restart_expected["inner_id"] = None
            restart_expected["inner_id_not"] = abort.get("old_server_pid")
            restart_expected["min_generation"] = int(abort.get("old_generation") or 0) + 1
        restarts = result["restart"]
        for idx, sentence in enumerate(RESTART_SENTENCES, 1):
            step = f"restart-{idx}"
            current_step = {"step": step, "text": sentence}
            pause_for_thermal(step)
            rec = _run_controller_utterance(
                controller, probe, model_id, voice_id, sentence, engine,
                max(args.timeout, 90.0) if engine == "omnivoice" and idx == 1 else args.timeout,
                monitor, engine_creations, restart_expected, checks, step, http_calls,
                server_tracker, perf_tracker,
            )
            restarts.append(rec)
            if engine == "omnivoice":
                new_pid = rec["state"].get("inner_id")
                if new_pid:
                    result["server_pids"].append(int(new_pid))
                restart_expected = dict(base_expected)
                restart_expected["inner_id"] = new_pid
                restart_expected["min_generation"] = int(abort.get("old_generation") or 0) + 1
        result["snapshots"]["after_restart"] = monitor.snapshot("after_restart")
        if engine == "omnivoice" and restarts:
            old_pid = abort.get("old_server_pid")
            new_pid = restarts[0]["state"].get("inner_id")
            new_gen = restarts[0]["state"].get("server_generation")
            _check(checks, "restart: OmniVoice-Server neu gestartet, Adapter wiederverwendet",
                   new_pid != old_pid and not _pid_alive(old_pid)
                   and new_gen == int(abort.get("old_generation") or 0) + 1
                   and restarts[0]["state"]["adapter_id"] == base_expected["adapter_id"],
                   f"old_pid={old_pid} new_pid={new_pid} old_alive={_pid_alive(old_pid)} "
                   f"old_gen={abort.get('old_generation')} new_gen={new_gen}")
            if len(restarts) > 1:
                _check(checks, "restart: zweites Segment nutzt denselben neuen Server",
                       restarts[1]["state"].get("inner_id") == new_pid,
                       f"pid1={new_pid} pid2={restarts[1]['state'].get('inner_id')}")
        elif engine == "qwen":
            _check(checks, "restart: Qwen-Engine nach Abbruch weiter dieselbe",
                   all(x["state"].get("inner_id") == base_expected["inner_id"] for x in restarts),
                   f"inner={[x['state'].get('inner_id') for x in restarts]}")

    current_step = {"step": "unload"}
    monitor.set_phase("unload")
    unloaded = controller.unload(wait=True)
    loaded_after = controller.loaded_model_id()
    after_unload = _adapter_state(controller, engine, probe, engine_creations)
    result["snapshots"]["after_unload_immediate"] = monitor.snapshot("after_unload_immediate")
    _check(checks, "unload: Modell entladen", bool(unloaded) and loaded_after is None
           and after_unload.get("adapter_id") is None and after_unload.get("inner_id") is None,
           f"unloaded={unloaded} loaded_after={loaded_after} state={after_unload}")
    controller.shutdown()
    thread = getattr(controller, "_thread", None)
    _check(checks, "shutdown: Worker-Thread beendet", thread is None or not thread.is_alive(),
           f"alive={bool(thread is not None and thread.is_alive())}")
    monitor.set_phase("after")
    time.sleep(1.0)
    after = monitor.snapshot("after_unload")
    result["snapshots"]["after_unload"] = after
    result["gpu_phase_seconds"] = round(time.monotonic() - phase_started, 3)
    result["gpu_active_seconds"] = round(max(0.0, result["gpu_phase_seconds"] - result.get("cooling_total_s", 0.0)), 3)
    result["controller"]["http_calls_total"] = len(http_calls)
    result["controller"]["http_calls_summary"] = _stats([float(c["duration_ms"]) for c in http_calls])
    result["memory"] = _summarize_memory(warm, monitor, result["snapshots"], result["snapshots"].get("baseline") or {})
    result["adapter"] = {
        "engine_creations": engine_creations, "model_loaded": probe.model_loaded,
        "model_load_failed": probe.model_load_failed, "cold_state": cold_state,
        "warm_adapter_ids": warm_adapters, "warm_inner_ids": warm_inner,
        "abort_old_server_pid": (result.get("abort") or {}).get("old_server_pid"),
        "abort_old_generation": (result.get("abort") or {}).get("old_generation"),
        "restart_inner_ids": [x["state"].get("inner_id") for x in result["restart"]],
        "restart_generation": (result["restart"][0]["state"].get("server_generation") if result["restart"] else None),
    }


def _worker_raw(args, repo: Path, weights_root: Path, runtime: Path, model: dict,
                worker_model: dict, engine: str, model_id: str, voice_id: str,
                checks: list[dict], result: dict, monitor_holder: dict) -> None:
    from engines.registry import create_engine
    from core import performance

    http_calls: list[dict] = []
    server_log = runtime / "logs" / "omnivoice-server.log"
    server_tracker = FileDeltaTracker(server_log) if engine == "omnivoice" else None
    perf_tracker = JsonlDeltaTracker(runtime / "logs" / "performance.jsonl")
    active_cancel = threading.Event()
    monitor_holder["active_cancel"] = active_cancel
    monitor = monitor_holder["monitor"]
    adapter = create_engine(worker_model)
    monitor_holder["adapter"] = adapter
    if engine == "omnivoice":
        _wrap_http(adapter, http_calls)
    if args.cpu and engine == "omnivoice":
        adapter._force_cpu = True
    monitor_holder["get_server_pid"] = lambda: (
        int(adapter._server_proc.pid)
        if engine == "omnivoice" and getattr(adapter, "_server_proc", None) is not None
        and adapter._server_proc.poll() is None else None
    )
    monitor.get_server_pid = monitor_holder["get_server_pid"]
    phase_started = time.monotonic()
    cooling_pauses: list[dict] = result["cooling_pauses"]
    result["raw"] = {"path": "raw", "cpu": bool(args.cpu)}
    load_started = time.perf_counter()
    adapter.load(runtime)
    load_ms = (time.perf_counter() - load_started) * 1000.0
    result["load_ms"] = round(load_ms, 3)
    result["snapshots"]["after_load"] = monitor.snapshot("after_load")
    if engine == "omnivoice":
        proc = getattr(adapter, "_server_proc", None)
        if proc is not None and proc.poll() is None:
            result["server_pids"].append(int(proc.pid))
        result["backend_status"] = adapter.backend_status() if hasattr(adapter, "backend_status") else None
        result["force_cpu"] = bool(getattr(adapter, "_force_cpu", False))
    voices = {v.id: v for v in adapter.list_voices()}
    voice = voices.get(voice_id)
    if voice is None:
        raise RuntimeError(f"Stimme {voice_id!r} nicht verfügbar.")
    perf_tracker.read_new()
    if server_tracker is not None:
        result["server_load_log"] = _sum_blocks(_parse_server_lines(server_tracker.read_new()))

    def pause_for_thermal(next_label: str) -> None:
        cool = _thermal_pause(monitor, args.cool_trigger, args.cool_target, 90.0)
        if cool:
            cooling_pauses.append({"step": next_label, **cool})
            result["cooling_total_s"] = round(result.get("cooling_total_s", 0.0) + cool["waited_s"], 3)
        monitor.raise_if_stop()
        if not args.cpu and _active_elapsed(phase_started, result.get("cooling_total_s", 0.0)) > args.active_budget:
            raise SafetyStop("gpu_budget")
        monitor.set_phase(next_label)

    def run_raw(label: str, text: str) -> dict:
        monitor.raise_if_stop()
        active_cancel.clear()
        uid = f"raw-{time.monotonic_ns()}"
        perf_tracker.read_new()
        server_before = server_tracker.read_new() if server_tracker is not None else []
        http_before = len(http_calls)
        acc = _new_pcm_acc()
        started = time.perf_counter()
        first_chunk_perf = None
        chunks = 0
        rates: set[int] = set()
        cancel = threading.Event()
        active_cancel_holder = monitor_holder
        active_cancel_holder["active_cancel"] = cancel
        try:
            with performance.utterance(uid):
                iterator = adapter.synthesize_stream(text, voice, cancel)
                try:
                    for chunk in iterator:
                        if monitor.stop_reason or cancel.is_set():
                            monitor.raise_if_stop()
                            raise SafetyStop("Synthese abgebrochen")
                        now = time.perf_counter()
                        if first_chunk_perf is None:
                            first_chunk_perf = now
                        chunks += 1
                        rates.add(int(chunk.sample_rate))
                        _feed_pcm(acc, chunk.pcm)
                finally:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass
            monitor.raise_if_stop()
            if cancel.is_set():
                raise SafetyStop("Synthese abgebrochen")
        except Exception:
            cancel.set()
            raise
        total_perf = time.perf_counter()
        total_ms = (total_perf - started) * 1000.0
        first_ms = (first_chunk_perf - started) * 1000.0 if first_chunk_perf is not None else None
        pcm = _finish_pcm(acc)
        perf_events = perf_tracker.read_new()
        if server_tracker is not None:
            time.sleep(0.03)
            lines = server_before + server_tracker.read_new()
            parsed_server = _parse_server_lines(lines)
            if not parsed_server["total_ms"]:
                time.sleep(0.12)
                lines += server_tracker.read_new()
                parsed_server = _parse_server_lines(lines)
            server_block = _sum_blocks(parsed_server)
        else:
            server_block = None
        new_http = http_calls[http_before:]
        http = new_http[-1] if new_http else None
        decode_ms = None
        post_http_ms = None
        pre_http_ms = None
        if http is not None:
            pre_http_ms = round((http["start_perf"] - started) * 1000.0, 3)
            post_http_ms = round((total_perf - http["end_perf"]) * 1000.0, 3)
            if first_chunk_perf is not None:
                decode_ms = round(max(0.0, (first_chunk_perf - http["end_perf"]) * 1000.0), 3)
        failures = []
        if rates != {OUTPUT_RATE}:
            failures.append(f"Raten={sorted(rates)}")
        if not pcm["valid"]:
            failures.append("PCM ungültig: " + ", ".join(pcm["errors"]))
        if first_ms is None:
            failures.append("kein erster Chunk")
        if engine == "omnivoice":
            state = {
                "adapter_id": id(adapter), "inner_id": int(adapter._server_proc.pid) if getattr(adapter, "_server_proc", None) is not None and adapter._server_proc.poll() is None else None,
                "server_generation": getattr(adapter, "_server_generation", None),
                "force_cpu": bool(getattr(adapter, "_force_cpu", False)),
                "server_active": bool(getattr(adapter, "_server_active", False)),
            }
            if state["inner_id"] is None:
                failures.append("OmniVoice-Server nicht aktiv")
        else:
            state = {"adapter_id": id(adapter), "inner_id": id(getattr(adapter, "_engine", None)),
                     "native_version": getattr(getattr(adapter, "_engine", None), "native_version", None),
                     "model_type": getattr(getattr(adapter, "_engine", None), "model_type", None)}
        _check(checks, f"{label}: Rohadapter PCM/Ablauf", not failures,
               f"pcm={pcm['seconds']}s first={first_ms} total={total_ms:.1f}ms "
               + ("; ".join(failures) if failures else "ok"))
        record = {
            "label": label, "text": text, "chars": len(text),
            "first_chunk_ms": round(first_ms, 3) if first_ms is not None else None,
            "total_ms": round(total_ms, 3),
            "pcm": pcm, "chunks": chunks, "sample_rates": sorted(rates),
            "http": http, "http_wait_ms": http["duration_ms"] if http else None,
            "pre_http_ms": pre_http_ms, "decode_to_first_ms": decode_ms, "post_http_to_total_ms": post_http_ms,
            "server_perf": server_block, "perf_events": perf_events,
            "state": state, "worker_mem": _process_memory() or {},
            "server_mem": _process_memory(state.get("inner_id")) if engine == "omnivoice" and state.get("inner_id") else None,
            "gpu_latest": monitor.latest(),
        }
        if failures:
            raise EnduranceError(f"{label}: " + "; ".join(failures), record)
        return record

    if not args.cpu:
        current_step = {"step": "raw-cold", "text": COLD_TEXT}
        pause_for_thermal("cold")
        result["cold"] = run_raw("raw-cold", COLD_TEXT)
        indices = RAW_SUBSET_INDICES
    else:
        indices = CPU_SUBSET_INDICES
    warm = result["warm"]
    for pos, index in enumerate(indices, 1):
        sentence = WARM_SENTENCES[index]
        label = f"raw-{pos:02d}-s{index + 1:02d}"
        current_step = {"step": label, "text": sentence}
        pause_for_thermal(label)
        warm.append(run_raw(label, sentence))
    result["snapshots"]["after_warm"] = monitor.snapshot("after_warm")
    result["warm_summary"] = _summarize_warm(warm, engine)
    # raw-specific breakdown
    if engine == "omnivoice":
        http_ms = [float(x["http_wait_ms"]) for x in warm if x.get("http_wait_ms") is not None]
        total_ms = [float(x["total_ms"]) for x in warm]
        server_total = [float(x["server_perf"]["total_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        gen = [float(x["server_perf"]["generate_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        codec = [float(x["server_perf"]["codec_decode_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        lm = [float(x["server_perf"]["lm_forward_ms"]) for x in warm if x.get("server_perf") and x["server_perf"].get("blocks")]
        decode = [float(x["decode_to_first_ms"]) for x in warm if x.get("decode_to_first_ms") is not None]
        post_http = [float(x["post_http_to_total_ms"]) for x in warm if x.get("post_http_to_total_ms") is not None]
        pre_http = [float(x["pre_http_ms"]) for x in warm if x.get("pre_http_ms") is not None]
        result["raw_breakdown"] = {
            "raw_total_ms": _stats(total_ms), "http_wait_ms": _stats(http_ms),
            "pre_http_ms": _stats(pre_http),
            "server_total_ms": _stats(server_total), "server_generate_ms": _stats(gen),
            "server_codec_decode_ms": _stats(codec), "server_lm_forward_ms": _stats(lm),
            "local_decode_to_first_ms": _stats(decode), "post_http_to_total_ms": _stats(post_http),
        }
    else:
        first = [float(x["first_chunk_ms"]) for x in warm if x.get("first_chunk_ms") is not None]
        total = [float(x["total_ms"]) for x in warm]
        q_first, q_ret, q_total, q_queue = [], [], [], []
        for x in warm:
            for ev in x.get("perf_events") or []:
                if ev.get("event") == "qwen_first_output":
                    q_first.append(float(ev.get("producer_ms") or 0.0))
                elif ev.get("event") == "qwen_producer_return":
                    q_ret.append(float(ev.get("duration_ms") or 0.0))
                elif ev.get("event") == "qwen_synthesize_done":
                    q_total.append(float(ev.get("total_ms") or 0.0))
                    q_queue.append(float(ev.get("consumer_queue_wait_ms") or 0.0))
        result["raw_breakdown"] = {
            "raw_first_chunk_ms": _stats(first), "raw_total_ms": _stats(total),
            "qwen_first_output_producer_ms": _stats(q_first),
            "qwen_producer_return_ms": _stats(q_ret),
            "qwen_synthesize_done_total_ms": _stats(q_total),
            "qwen_consumer_queue_wait_ms": _stats(q_queue),
        }
    result["snapshots"]["after_unload_immediate"] = monitor.snapshot("after_unload_immediate")
    adapter.unload()
    monitor.set_phase("after")
    time.sleep(1.0)
    result["snapshots"]["after_unload"] = monitor.snapshot("after_unload")
    if engine == "omnivoice":
        result["server_unload_pids_alive"] = [pid for pid in result["server_pids"] if _pid_alive(pid)]
        _check(checks, "raw: OmniVoice-Server nach Unload beendet",
               not result["server_unload_pids_alive"], f"alive={result['server_unload_pids_alive']}")
    result["gpu_phase_seconds"] = round(time.monotonic() - phase_started, 3)
    result["gpu_active_seconds"] = round(max(0.0, result["gpu_phase_seconds"] - result.get("cooling_total_s", 0.0)), 3)
    result["memory"] = _summarize_memory(warm, monitor, result["snapshots"], result["snapshots"].get("baseline") or {})
    result["adapter"] = {
        "engine_creations": 1, "cold_state": (warm[0]["state"] if warm else None),
        "warm_inner_ids": sorted({x["state"].get("inner_id") for x in warm}),
    }


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _new_run_dir(base_arg: Path | None, repo: Path) -> Path:
    if base_arg is None:
        base = Path(tempfile.mkdtemp(prefix="realtts-benchmark-engines-"))
    else:
        parent = Path(base_arg).expanduser().resolve()
        if _is_inside(parent, repo):
            raise ValueError("--base-dir darf nicht im Repository liegen.")
        if not parent.exists():
            raise ValueError("--base-dir muss als vorhandenes Verzeichnis existieren.")
        if not parent.is_dir():
            raise ValueError("--base-dir ist kein Verzeichnis.")
        base = Path(tempfile.mkdtemp(prefix="realtts-benchmark-engines-", dir=str(parent)))
    base = base.resolve()
    if _is_inside(base, repo):
        raise ValueError("Ausgabeverzeichnis darf nicht im Repository liegen.")
    return base


def _prepare_report_path(path_arg: Path | None, repo: Path) -> Path | None:
    if path_arg is None:
        return None
    out = Path(path_arg).expanduser().resolve()
    if _is_inside(out, repo):
        raise ValueError("--json darf nicht im Repository liegen.")
    if out.exists() or out.is_symlink():
        raise ValueError("--json existiert bereits und wird nicht ueberschrieben.")
    if out.parent.exists() and not out.parent.is_dir():
        raise ValueError("Elternpfad fuer --json ist kein Verzeichnis.")
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def _write_new_file(path: Path, payload: str) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)


def _snapshot_diff_counts(diffs: dict) -> dict:
    return {
        name: {
            "added": len(value.get("added") or []),
            "removed": len(value.get("removed") or []),
            "changed": len(value.get("changed") or []),
        }
        for name, value in diffs.items()
    }


def _worker_main(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    weights_root = args.weights_root.resolve()
    runtime = args.runtime.resolve()
    result_path = args.result.resolve()
    if _is_inside(runtime, repo) or _is_inside(result_path, repo):
        print("Worker: Ausgabepfade duerfen nicht im Repository liegen.", file=sys.stderr)
        return 2
    if result_path.exists() or result_path.is_symlink():
        print("Worker: Ergebnisdatei existiert bereits und wird nicht ueberschrieben.", file=sys.stderr)
        return 2
    engine = args.engine
    model_id = MODEL_IDS[engine]
    voice_id = VOICES[engine]
    checks: list[dict] = []
    current_step = {"step": "init"}
    result: dict = {
        "pass": args.pass_name, "engine": engine, "path": args.path, "cpu": bool(args.cpu),
        "model_id": model_id, "voice_id": voice_id, "worker_pid": os.getpid(),
        "status": "error", "error": None, "stop_reason": None, "checks": checks,
        "cold": None, "warm": [], "warm_summary": None, "abort": None, "restart": [],
        "snapshots": {}, "memory": None, "phase_summary": None, "gpu_samples": [],
        "server_pids": [], "cooling_pauses": [], "cooling_total_s": 0.0,
        "gpu_phase_seconds": None, "gpu_active_seconds": None,
        "temp_limit_c": args.temp_limit, "cool_trigger_c": args.cool_trigger,
        "cool_target_c": args.cool_target, "active_budget_s": args.active_budget,
        "failure_step": None,
    }
    monitor_holder: dict = {"monitor": None, "active_cancel": None, "controller": None, "adapter": None}
    phase_started = None
    monitor = None
    try:
        runtime.mkdir(parents=True, exist_ok=False)
        _isolate_runtime(repo, runtime)
        catalog = json.loads((repo / "config" / "models.json").read_text(encoding="utf-8-sig"))
        model = next((m for m in catalog.get("models", []) if m.get("id") == model_id), None)
        if model is None:
            raise RuntimeError(f"Modell nicht im Katalog: {model_id}")
        _preflight_model(model, repo, weights_root)
        worker_model = _absolute_model(model, repo, weights_root)

        baseline_gpu = query_gpu()
        if baseline_gpu.get("error"):
            raise RuntimeError(f"GPU-Abfrage vor Start fehlgeschlagen: {baseline_gpu['error']}")
        if baseline_gpu.get("temperature_c") is not None and float(baseline_gpu["temperature_c"]) >= args.temp_limit:
            raise SafetyStop(f"GPU-Temperatur vor Start {baseline_gpu['temperature_c']} °C >= {args.temp_limit} °C")

        def on_hard_stop() -> None:
            cancel = monitor_holder.get("active_cancel")
            if isinstance(cancel, threading.Event):
                cancel.set()

        monitor = GpuMonitor(args.temp_limit, args.wall_budget, on_hard_stop=on_hard_stop, interval=0.25)
        monitor_holder["monitor"] = monitor
        baseline_snapshot = monitor.snapshot("baseline")
        result["snapshots"]["baseline"] = baseline_snapshot
        monitor.start()
        monitor.set_phase("load")
        monitor.start_budget()
        phase_started = time.monotonic()
        if args.path == "controller":
            _worker_controller(args, repo, weights_root, runtime, model, worker_model, engine,
                               model_id, voice_id, checks, result, monitor_holder)
        else:
            _worker_raw(args, repo, weights_root, runtime, model, worker_model, engine,
                        model_id, voice_id, checks, result, monitor_holder)
        if monitor.stop_reason:
            raise SafetyStop(f"Sicherheitsstopp: {monitor.stop_reason}")
        failed = [c for c in checks if not c["passed"]]
        result["status"] = "ok" if not failed else "error"
        if failed:
            result["error"] = "; ".join(f"{c['name']}: {c['detail']}" for c in failed[:5])
        return 0 if result["status"] == "ok" else 1
    except SafetyStop as exc:
        if monitor is not None:
            result["stop_reason"] = monitor.stop_reason or "safety_stop"
        result["status"] = "safety_stop"
        result["error"] = _sanitize_error(exc, repo, runtime)
        result["failure_step"] = current_step
        return 3
    except Exception as exc:  # noqa: BLE001
        result["status"] = "error"
        result["error"] = _sanitize_error(exc, repo, runtime)
        result["failure_step"] = current_step
        if isinstance(exc, EnduranceError) and exc.record is not None:
            result["failure_record"] = exc.record
        if monitor is not None and monitor.stop_reason:
            result["stop_reason"] = monitor.stop_reason
            if monitor.stop_reason in {"temperature", "monitor_error", "wall_budget", "gpu_budget"}:
                result["status"] = "safety_stop"
        return 3 if result["status"] == "safety_stop" else 1
    finally:
        try:
            controller = monitor_holder.get("controller")
            adapter = monitor_holder.get("adapter")
            if controller is not None:
                try:
                    controller.unload(wait=True)
                except Exception:
                    pass
                try:
                    controller.shutdown()
                except Exception:
                    pass
            elif adapter is not None:
                try:
                    adapter.unload()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if monitor is not None:
                if "after_unload" not in result["snapshots"]:
                    result["snapshots"]["after_unload"] = monitor.snapshot("after_unload")
                if phase_started is not None:
                    if result.get("gpu_phase_seconds") is None:
                        result["gpu_phase_seconds"] = round(time.monotonic() - phase_started, 3)
                    if result.get("gpu_active_seconds") is None:
                        result["gpu_active_seconds"] = round(max(0.0, result["gpu_phase_seconds"] - result.get("cooling_total_s", 0.0)), 3)
                result["gpu_samples"] = monitor.samples()
                result["phase_summary"] = monitor.phase_summary()
                if result.get("warm_summary") is None and result.get("warm"):
                    try:
                        result["warm_summary"] = _summarize_warm(result["warm"], engine)
                    except Exception:
                        pass
                if result.get("memory") is None and result.get("warm"):
                    try:
                        result["memory"] = _summarize_memory(result["warm"], monitor, result["snapshots"], result["snapshots"].get("baseline") or {})
                    except Exception:
                        pass
                monitor.stop()
        except Exception:
            pass
        try:
            result_path.parent.mkdir(parents=True, exist_ok=True)
            safe_result = _sanitize_report(result, repo, runtime)
            _write_new_file(result_path, json.dumps(safe_result, ensure_ascii=False, indent=2) + "\n")
        except Exception as exc:  # noqa: BLE001
            print(
                f"Ergebnis konnte nicht geschrieben werden: {_sanitize_error(exc, repo, runtime)}",
                file=sys.stderr,
            )


# ------------------------------- parent -------------------------------------

GPU_PASSES = [
    {"name": "ctrl-order1-qwen", "engine": "qwen", "path": "controller", "mode": "all", "restart": True, "order": 1},
    {"name": "ctrl-order1-omni", "engine": "omnivoice", "path": "controller", "mode": "all", "restart": True, "order": 1},
    {"name": "ctrl-order2-omni", "engine": "omnivoice", "path": "controller", "mode": "all", "restart": False, "order": 2},
    {"name": "ctrl-order2-qwen", "engine": "qwen", "path": "controller", "mode": "all", "restart": False, "order": 2},
    {"name": "raw-qwen", "engine": "qwen", "path": "raw", "mode": "subset", "restart": False, "order": 0},
    {"name": "raw-omni", "engine": "omnivoice", "path": "raw", "mode": "subset", "restart": False, "order": 0},
]
CPU_PASS = {"name": "raw-omni-cpu", "engine": "omnivoice", "path": "raw", "mode": "cpu", "restart": False, "order": 0, "cpu": True}


def _snapshot_files(root: Path, names: tuple[str, ...]) -> dict:
    out = {}
    for name in names:
        directory = root / name
        entries = []
        if directory.exists():
            for path in sorted(directory.rglob("*")):
                if path.is_file():
                    stat = path.stat()
                    entries.append({"path": path.relative_to(root).as_posix(), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
        out[name] = entries
    return out


def _diff_snapshot(before: dict, after: dict) -> dict:
    diffs = {}
    for name in sorted(set(before) | set(after)):
        b = {i["path"]: (i["size"], i["mtime_ns"]) for i in before.get(name, [])}
        a = {i["path"]: (i["size"], i["mtime_ns"]) for i in after.get(name, [])}
        added = sorted(set(a) - set(b)); removed = sorted(set(b) - set(a))
        changed = sorted(p for p in set(a) & set(b) if a[p] != b[p])
        if added or removed or changed:
            diffs[name] = {"added": added, "removed": removed, "changed": changed}
    return diffs


def _wait_for_cool_baseline(target_c: float, max_wait_s: float = 45.0) -> dict:
    started = time.monotonic()
    samples = []
    while True:
        gpu = query_gpu()
        if gpu.get("error"):
            return {"error": gpu["error"], "waited_s": round(time.monotonic() - started, 3)}
        temp = gpu.get("temperature_c")
        samples.append({"t": round(time.monotonic() - started, 3), "temperature_c": temp, "mem_used_mb": gpu.get("mem_used_mb")})
        if temp is not None and float(temp) <= target_c:
            break
        if time.monotonic() - started >= max_wait_s:
            break
        time.sleep(0.5)
    return {"start_c": samples[0].get("temperature_c") if samples else None,
            "end_c": samples[-1].get("temperature_c") if samples else None,
            "waited_s": round(time.monotonic() - started, 3), "target_c": target_c,
            "samples": len(samples)}


def _parent_main(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    weights_root = args.weights_root.resolve()
    try:
        report_path = _prepare_report_path(args.json, repo)
        base = _new_run_dir(args.base_dir, repo)
    except (OSError, ValueError) as exc:
        print(f"Fehler: {_sanitize_error(exc, repo)}", file=sys.stderr)
        return 2
    gpu_name = query_gpu_name()
    started_local = _iso_now()
    temp_limit = float(args.temp_limit)
    cool_trigger = float(args.cool_trigger)
    cool_target = float(args.cool_target)
    active_budget_total = float(args.gpu_budget)
    if active_budget_total > MAX_GPU_BUDGET_HARD:
        active_budget_total = MAX_GPU_BUDGET_HARD
    checks: list[dict] = []
    results: dict[str, dict] = {}
    tracked_pids: list[int] = []
    skipped: list[dict] = []
    gpu_active_sum = 0.0
    gpu_phase_sum = 0.0
    stop_all = False
    stop_reason = ""
    baseline_gpu = query_gpu()
    baseline_snapshot = {"label": "parent_baseline", "gpu": {k: baseline_gpu.get(k) for k in _GPU_KEYS + ("error",)},
                         "worker_mem": _process_memory() or {}}
    config_before = {name: hashlib.sha256((repo / "config" / name).read_bytes()).hexdigest()
                     for name in ("settings.json", "config.yaml", "models.json") if (repo / "config" / name).is_file()}
    weights_before = _snapshot_files(weights_root, ("models", "voices", "config"))
    code_before = _snapshot_files(repo, ("app", "config"))
    if baseline_gpu.get("error"):
        _check(checks, "Baseline-GPU-Abfrage", False, _sanitize_error(baseline_gpu["error"], repo))
        stop_all = True; stop_reason = "gpu_query_error"
    elif baseline_gpu.get("temperature_c") is not None and float(baseline_gpu["temperature_c"]) >= temp_limit:
        _check(checks, "Baseline-Temperatur unter 80 °C", False, f"{baseline_gpu['temperature_c']} °C")
        stop_all = True; stop_reason = "temperature"
    else:
        _check(checks, "Baseline-Temperatur unter 80 °C", True, f"{baseline_gpu['temperature_c']} °C")

    def run_pass(spec: dict, is_gpu: bool) -> None:
        nonlocal stop_all, stop_reason, gpu_active_sum, gpu_phase_sum
        name = spec["name"]
        if stop_all:
            skipped.append({"pass": name, "reason": stop_reason or "vorheriger Fehler"})
            print(f"[PASS] {name}: ÜBERSPRUNGEN ({stop_reason or 'vorheriger Fehler'})", flush=True)
            return
        if is_gpu:
            remaining = active_budget_total - gpu_active_sum
            if remaining < 12.0:
                stop_all = True; stop_reason = "gpu_budget"
                skipped.append({"pass": name, "reason": "GPU-Budget erschöpft"})
                print(f"[PASS] {name}: ÜBERSPRUNGEN (GPU-Budget erschöpft)", flush=True)
                return
            pass_active_budget = min(remaining, 150.0)
        else:
            pass_active_budget = 9999.0
        baseline_wait = _wait_for_cool_baseline(args.baseline_temp, args.baseline_wait) if is_gpu else None
        runtime = base / f"runtime-{name}"
        result_path = base / f"result-{name}.json"
        if runtime.exists() or result_path.exists() or result_path.is_symlink():
            raise RuntimeError(f"Vorhandene Ausgabe wird nicht ueberschrieben: {name}")
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        env["REALTTS_PERFORMANCE_GPU"] = "0"
        env.pop("REALTTS_PERFORMANCE_LOG", None)
        command = [
            sys.executable, str(Path(__file__).resolve()), "--worker",
            "--repo", str(repo), "--weights-root", str(weights_root),
            "--runtime", str(runtime), "--result", str(result_path),
            "--pass-name", name, "--engine", spec["engine"], "--path", spec["path"],
            "--mode", spec["mode"], "--active-budget", str(pass_active_budget),
            "--wall-budget", str(args.wall_budget), "--timeout", str(args.timeout),
            "--temp-limit", str(temp_limit), "--cool-trigger", str(cool_trigger),
            "--cool-target", str(cool_target),
        ]
        if spec.get("restart"):
            command.append("--restart")
        if spec.get("cpu"):
            command.append("--cpu")
        print(f"[PASS] {name} ({spec['engine']} {spec['path']} {spec['mode']}): "
              f"budget_active={pass_active_budget:.0f}s wall_cap={args.wall_budget:.0f}s ...", flush=True)
        launch_started = time.monotonic()
        timed_out = False
        stdout = stderr = ""
        returncode = None
        worker_pid = None
        try:
            proc = subprocess.Popen(command, cwd=str(base), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
            worker_pid = proc.pid
            tracked_pids.append(int(proc.pid))
            try:
                stdout, stderr = proc.communicate(timeout=float(args.wall_budget) + 40.0)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, text=True,
                               timeout=15, creationflags=CREATE_NO_WINDOW)
                try:
                    stdout, stderr = proc.communicate(timeout=10.0)
                except Exception:
                    pass
                returncode = proc.returncode
        except Exception:  # noqa: BLE001
            stdout, stderr = "", ""
            returncode = -1
        wall = round(time.monotonic() - launch_started, 3)
        if result_path.is_file():
            try:
                entry = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                entry = {"pass": name, "status": "error",
                         "error": f"Ergebnis-JSON nicht lesbar: {_sanitize_error(exc, repo, base)}"}
        else:
            entry = {"pass": name, "status": "error",
                     "error": f"Worker lieferte kein Ergebnis (Exit {returncode}, timeout={timed_out})."}
        entry["worker_exit_code"] = returncode
        entry["worker_timeout"] = timed_out
        entry["parent_wall_seconds"] = wall
        entry["baseline_wait"] = baseline_wait
        if worker_pid:
            entry["worker_pid"] = worker_pid
        for pid in entry.get("server_pids") or []:
            if int(pid) not in tracked_pids:
                tracked_pids.append(int(pid))
        if is_gpu:
            gpu_active_sum += float(entry.get("gpu_active_seconds") or 0.0)
            gpu_phase_sum += float(entry.get("gpu_phase_seconds") or 0.0)
        time.sleep(0.5)
        lingering = sorted({pid for pid in tracked_pids if _pid_alive(pid)})
        entry["lingering_pids_after_pass"] = lingering
        gpu_after = query_gpu()
        entry["gpu_after_pass"] = {k: gpu_after.get(k) for k in _GPU_KEYS + ("error",)}
        entry = _sanitize_report(entry, repo, base)
        results[name] = entry
        _print_pass_summary(entry)
        if lingering:
            print(f"  WARNUNG: Prozesse leben noch: {lingering}", flush=True)
        if timed_out or returncode != 0 or entry.get("status") != "ok":
            stop_all = True
            stop_reason = entry.get("stop_reason") or entry.get("status") or f"exit_{returncode}"
            print(f"  STOPP: {stop_reason} -> weitere GPU-Pässe werden nicht gestartet.", flush=True)
        if is_gpu and gpu_after.get("temperature_c") is not None and float(gpu_after["temperature_c"]) >= temp_limit:
            stop_all = True; stop_reason = "temperature"
            print(f"  STOPP: Temperatur {gpu_after['temperature_c']} °C >= {temp_limit} °C", flush=True)
        if is_gpu and gpu_active_sum >= active_budget_total:
            stop_all = True; stop_reason = "gpu_budget"

    for spec in GPU_PASSES:
        run_pass(spec, True)
    if not args.skip_cpu and not stop_all:
        run_pass(CPU_PASS, False)
    elif not args.skip_cpu:
        skipped.append({"pass": CPU_PASS["name"], "reason": stop_reason or "vorheriger Fehler"})

    time.sleep(0.5)
    final_gpu = query_gpu()
    final_snapshot = {"label": "parent_final", "gpu": {k: final_gpu.get(k) for k in _GPU_KEYS + ("error",)},
                      "worker_mem": _process_memory() or {}}
    config_after = {name: hashlib.sha256((repo / "config" / name).read_bytes()).hexdigest()
                    for name in ("settings.json", "config.yaml", "models.json") if (repo / "config" / name).is_file()}
    weights_after = _snapshot_files(weights_root, ("models", "voices", "config"))
    code_after = _snapshot_files(repo, ("app", "config"))
    weights_diffs = _diff_snapshot(weights_before, weights_after)
    code_diffs = _diff_snapshot(code_before, code_after)
    weights_diff_counts = _snapshot_diff_counts(weights_diffs)
    code_diff_counts = _snapshot_diff_counts(code_diffs)
    lingering_final = sorted({pid for pid in tracked_pids if _pid_alive(pid)})
    _check(checks, "GPU-Aktivzeit insgesamt <= 480 s (Ziel <= Budget)",
           gpu_active_sum <= MAX_GPU_BUDGET_HARD and gpu_active_sum <= active_budget_total + 1e-6,
           f"gpu_active_sum_s={gpu_active_sum:.3f} budget_s={active_budget_total:.1f} hard_limit_s={MAX_GPU_BUDGET_HARD:.1f}")
    _check(checks, "Alle angeforderten GPU-Pässe ohne Fehler/Sicherheitsstopp",
           not any(s.get("pass") in {p["name"] for p in GPU_PASSES} for s in skipped)
           and all(results.get(s["name"], {}).get("status") == "ok" for s in GPU_PASSES),
           f"skipped={skipped}")
    cpu_name = CPU_PASS["name"]
    cpu_ran = cpu_name in results
    cpu_skipped = any(s.get("pass") == cpu_name for s in skipped)
    _check(checks, "CPU-Pass (OmniVoice CPU) ok oder bewusst übersprungen",
           args.skip_cpu or (cpu_ran and results.get(cpu_name, {}).get("status") == "ok" and not cpu_skipped),
           f"skip_cpu={args.skip_cpu} ran={cpu_ran} skipped={cpu_skipped} "
           f"status={results.get(cpu_name, {}).get('status')} error={results.get(cpu_name, {}).get('error')}")
    _check(checks, "Keine überhöhte GPU-Temperatur (harte Grenze 80 °C)",
           float(final_gpu.get("temperature_c") or 0.0) < temp_limit
           and all(r.get("stop_reason") != "temperature" for r in results.values()),
           f"final_temp={final_gpu.get('temperature_c')} limit={temp_limit}")
    _check(checks, "Gewichte/Stimmen/Config im Gewichts-Repo unverändert", not weights_diffs, f"diffs={weights_diff_counts}")
    _check(checks, "Code-/Config-Snapshot unverändert", not code_diffs, f"diffs={code_diff_counts}")
    _check(checks, "Keine Testprozesse mehr aktiv", not lingering_final, f"tracked={tracked_pids} lingering={lingering_final}")
    failed_checks = [c for c in checks if not c["passed"]]
    report = {
        "schema": 1, "started_local": started_local, "finished_local": _iso_now(),
        "python": sys.version.split()[0], "gpu": gpu_name,
        "temp_limit_c": temp_limit, "cool_trigger_c": cool_trigger, "cool_target_c": cool_target,
        "gpu_budget_total_s": active_budget_total, "gpu_active_sum_s": round(gpu_active_sum, 3),
        "gpu_phase_sum_s": round(gpu_phase_sum, 3),
        "baseline_snapshot": baseline_snapshot, "final_snapshot": final_snapshot,
        "passes": results, "skipped": skipped, "stop_reason": stop_reason,
        "tracked_pids": tracked_pids, "lingering_pids": lingering_final,
        "weights_snapshot_diffs": weights_diff_counts, "code_snapshot_diffs": code_diff_counts,
        "config_hashes_before": config_before, "config_hashes_after": config_after,
        "checks": checks, "failed_checks": failed_checks,
        "status": "ok" if not failed_checks and not skipped else "error",
    }
    report = _sanitize_report(report, repo, base)
    if report_path is not None:
        try:
            _write_new_file(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        except OSError as exc:
            print(
                f"Report konnte nicht geschrieben werden: {_sanitize_error(exc, repo, base)}",
                file=sys.stderr,
            )
            return 1
    print("")
    print(f"Ausgaben: neu erstelltes Verzeichnis ausserhalb des Repos: {base}")
    print("== Gesamtchecks ==")
    for item in report["checks"]:
        print(f"  [{'PASS' if item['passed'] else 'FAIL'}] {item['name']} ({item['detail']})")
    print(f"status={report['status']} gpu={report['gpu']} gpu_active_sum_s={report['gpu_active_sum_s']} "
          f"gpu_phase_sum_s={report['gpu_phase_sum_s']} lingering={lingering_final}")
    return 0 if report["status"] == "ok" else 1


def _print_pass_summary(entry: dict) -> None:
    print(f"  status={entry.get('status')} error={entry.get('error')}")
    if entry.get("cold"):
        c = entry["cold"]
        first = c.get("first_pcm_ms", c.get("first_chunk_ms"))
        total = c.get("finished_ms", c.get("total_ms"))
        print(f"  cold: first={first}ms total={total}ms pcm={c['pcm']['seconds']}s valid={c['pcm']['valid']} load_ms={entry.get('load_ms')}")
    warm = entry.get("warm") or []
    ws = entry.get("warm_summary") or {}
    if warm:
        print(f"  warm n={ws.get('n')} valid={ws.get('all_pcm_valid')} audio={ws.get('total_audio_seconds')}s wall={ws.get('total_wall_seconds')}s")
        print(f"    first_pcm_ms={ws.get('first_pcm_ms')} finished_ms={ws.get('finished_ms')}")
        print(f"    audio_per_wall={ws.get('audio_seconds_per_wall_second')}")
        print(f"    short8={ws.get('short_8')}")
        print(f"    long8={ws.get('long_8')}")
        if entry.get("controller_events"):
            print(f"    controller_events={entry['controller_events']}")
        if entry.get("raw_breakdown"):
            print(f"    raw_breakdown={entry['raw_breakdown']}")
        if ws.get("qwen_events"):
            print(f"    qwen_events={ws['qwen_events']}")
        if ws.get("omnivoice_events"):
            print(f"    omnivoice_events={ws['omnivoice_events']}")
    if entry.get("abort"):
        ab = entry["abort"]
        print(f"  abort: stage={ab.get('stage')} abort_ms={ab.get('abort_ms')} old_pid={ab.get('old_server_pid')} old_gen={ab.get('old_generation')}")
    for r in entry.get("restart") or []:
        print(f"  {r.get('label')}: first={r.get('first_pcm_ms')} finished={r.get('finished_ms')} load={r.get('metrics',{}).get('load_seconds')} inner={r.get('state',{}).get('inner_id')} gen={r.get('state',{}).get('server_generation')}")
    if entry.get("cooling_pauses"):
        print(f"  cooling_pauses={len(entry['cooling_pauses'])} cooling_total_s={entry.get('cooling_total_s')} "
              f"first={entry['cooling_pauses'][:3]} last={entry['cooling_pauses'][-3:]}")
    if entry.get("gpu_active_seconds") is not None:
        print(f"  gpu_phase_s={entry.get('gpu_phase_seconds')} gpu_active_s={entry.get('gpu_active_seconds')}")
    ps = entry.get("phase_summary") or {}
    for group in ("cold", "warm_1_10", "warm_11_20", "warm_21_30", "cooling", "abort", "restart", "unload", "after", "raw"):
        it = ps.get(group)
        if it:
            print(f"  phase {group}: n={it['samples']} temp_max={it['temperature_c'].get('worst')}C "
                  f"util_mean={it['util_pct'].get('mean')}% power_mean={it['power_w'].get('mean')}W "
                  f"clock_mean={it['sm_clock_mhz'].get('mean')}MHz vram_max={it['mem_used_mb'].get('worst')}MB")


def _dry_run(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(); weights_root = args.weights_root.resolve()
    print("DRY RUN: keine Modellladung, kein GPU-Test")
    print("gpu=not queried (dry run; no nvidia-smi call)")
    lengths = [len(s) for s in WARM_SENTENCES]
    print(f"warm_sentences={len(lengths)} min={min(lengths)} max={max(lengths)} lengths={lengths}")
    print(f"raw_subset={[(i + 1, len(WARM_SENTENCES[i])) for i in RAW_SUBSET_INDICES]}")
    print(f"cpu_subset={[(i + 1, len(WARM_SENTENCES[i])) for i in CPU_SUBSET_INDICES]}")
    print(f"cold_chars={len(COLD_TEXT)} abort_chars={len(ABORT_TEXT)} restart_chars={[len(s) for s in RESTART_SENTENCES]}")
    catalog = json.loads((repo / "config" / "models.json").read_text(encoding="utf-8-sig"))
    for engine, model_id in MODEL_IDS.items():
        model = next((m for m in catalog.get("models", []) if m.get("id") == model_id), None)
        if model is None:
            print(f"{engine}: MISSING IN CATALOG")
            continue
        _preflight_model(model, repo, weights_root)
        abs_model = _absolute_model(model, repo, weights_root)
        print(f"{engine}: model={model_id} voice={VOICES[engine]} files_ok=True")
    print(f"temp_limit={args.temp_limit} cool_trigger={args.cool_trigger} cool_target={args.cool_target} "
          f"gpu_budget={args.gpu_budget} wall_budget={args.wall_budget}")
    print("passes=" + ", ".join(spec["name"] for spec in GPU_PASSES) + f", {CPU_PASS['name']}")
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Optional RealTTS engine comparison benchmark")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--weights-root", type=Path, default=None)
    parser.add_argument("--base-dir", type=Path, default=None,
                        help="Vorhandenes Elternverzeichnis fuer ein neu erstelltes Laufverzeichnis ausserhalb des Repos.")
    parser.add_argument("--json", type=Path, default=None,
                        help="Neue Reportdatei ausserhalb des Repos; vorhandene Dateien werden nie ueberschrieben.")
    parser.add_argument("--pass-name", default="")
    parser.add_argument("--engine", choices=("qwen", "omnivoice"), default="qwen")
    parser.add_argument("--path", choices=("controller", "raw"), default="controller")
    parser.add_argument("--mode", choices=("all", "subset", "cpu"), default="all")
    parser.add_argument("--runtime", type=Path, default=None)
    parser.add_argument("--result", type=Path, default=None)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--temp-limit", type=float, default=DEFAULT_TEMP_LIMIT)
    parser.add_argument("--cool-trigger", type=float, default=DEFAULT_COOL_TRIGGER)
    parser.add_argument("--cool-target", type=float, default=DEFAULT_COOL_TARGET)
    parser.add_argument("--gpu-budget", type=float, default=DEFAULT_GPU_BUDGET)
    parser.add_argument("--active-budget", type=float, default=150.0)
    parser.add_argument("--wall-budget", type=float, default=DEFAULT_WALL_BUDGET)
    parser.add_argument("--baseline-temp", type=float, default=52.0)
    parser.add_argument("--baseline-wait", type=float, default=45.0)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--skip-cpu", action="store_true")
    args = parser.parse_args(argv)
    if args.weights_root is None:
        args.weights_root = args.repo
    if args.worker and (not args.pass_name or args.runtime is None or args.result is None):
        parser.error("Worker-Argumente unvollständig")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.worker:
        return _worker_main(args)
    if args.dry_run:
        return _dry_run(args)
    return _parent_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
