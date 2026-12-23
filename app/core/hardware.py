"""NVIDIA GPU detection via nvidia-smi (required by Qwen; OmniVoice also runs on Vulkan/CPU)."""

from __future__ import annotations

import math
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Callable

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

GPU_QUERY_FIELDS = (
    "uuid",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "temperature.gpu",
    "power.draw",
    "clocks.current.sm",
)
GPU_QUERY_COMMAND = [
    "nvidia-smi",
    "--query-gpu=" + ",".join(GPU_QUERY_FIELDS),
    "--format=csv,noheader,nounits",
    "-l",
    "1",
]
_GPU_FIELD_KEYS = {
    "utilization.gpu": "gpu_util_pct",
    "memory.used": "gpu_mem_used_mb",
    "memory.total": "gpu_mem_total_mb",
    "temperature.gpu": "gpu_temp_c",
    "power.draw": "gpu_power_w",
    "clocks.current.sm": "gpu_sm_clock_mhz",
}
_SAFE_UUID_RE = re.compile(r"^(GPU|MIG)-[A-Za-z0-9_.:-]{1,80}$")

NVIDIA_REQUIRED_MESSAGE = (
    "Qwen3-TTS benötigt eine NVIDIA-GPU mit CUDA-12-kompatiblem Treiber. "
    "OmniVoice kann auch ohne NVIDIA-GPU über Vulkan oder CPU laufen. "
    "Piper läuft ohne GPU auf der CPU und ist als Alternative verfügbar."
)


@dataclass(frozen=True)
class GpuInfo:
    available: bool
    name: str = ""
    driver: str = ""
    memory_mb: int = 0
    error: str = ""

    def summary(self) -> str:
        if self.available:
            return f"{self.name}, Treiber {self.driver}, {self.memory_mb} MB VRAM"
        return self.error


def detect_gpu() -> GpuInfo:
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,driver_version,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return GpuInfo(
            False,
            error=f"Keine NVIDIA-GPU erkannt: nvidia-smi wurde nicht gefunden. {NVIDIA_REQUIRED_MESSAGE}",
        )
    except subprocess.TimeoutExpired:
        return GpuInfo(
            False,
            error=f"NVIDIA-Treiber antwortet nicht (nvidia-smi Zeitüberschreitung). {NVIDIA_REQUIRED_MESSAGE}",
        )
    except OSError as exc:
        return GpuInfo(
            False,
            error=f"NVIDIA-Treiber konnte nicht abgefragt werden: {exc}. {NVIDIA_REQUIRED_MESSAGE}",
        )

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        hint = detail[0] if detail else f"Exit-Code {completed.returncode}"
        return GpuInfo(
            False,
            error=(
                "NVIDIA-Treiber nicht nutzbar (nvidia-smi meldet: "
                f"{hint}). Bitte den NVIDIA-Treiber aktualisieren. {NVIDIA_REQUIRED_MESSAGE}"
            ),
        )

    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return GpuInfo(False, error=f"Keine NVIDIA-GPU gefunden (nvidia-smi liefert keine Geräte). {NVIDIA_REQUIRED_MESSAGE}")

    try:
        name, driver, memory = [part.strip() for part in lines[0].split(",")[:3]]
        memory_mb = int(float(memory))
    except ValueError:
        return GpuInfo(False, error=f"nvidia-smi-Ausgabe nicht lesbar: {lines[0]}. {NVIDIA_REQUIRED_MESSAGE}")

    return GpuInfo(True, name=name, driver=driver, memory_mb=memory_mb)


def _parse_gpu_number(text: str) -> int | float | None:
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


def parse_gpu_sample(line: str) -> dict | None:
    """Parse one nvidia-smi CSV query line; missing counters are omitted."""
    parts = [part.strip() for part in line.strip().split(",")]
    if len(parts) > len(GPU_QUERY_FIELDS) and not parts[0].startswith(("GPU-", "MIG-")):
        # Tolerate an optional leading timestamp column.
        parts = parts[1:]
    if len(parts) < len(GPU_QUERY_FIELDS):
        return None
    uuid = parts[0]
    if not _SAFE_UUID_RE.fullmatch(uuid):
        return None
    sample: dict[str, int | float | str] = {"gpu_uuid": uuid}
    for field, part in zip(GPU_QUERY_FIELDS[1:], parts[1:]):
        number = _parse_gpu_number(part)
        if number is not None:
            sample[_GPU_FIELD_KEYS[field]] = number
    return sample


class GpuMonitor:
    """Optional read-only 1 Hz GPU sampler using one long-lived nvidia-smi process."""

    def __init__(
        self,
        on_sample: Callable[[dict], None] | None = None,
        interval: float = 1.0,
        *,
        popen: Callable | None = None,
        command: list[str] | None = None,
    ) -> None:
        self._on_sample = on_sample
        self._interval = max(1.0, float(interval))
        self._popen = popen or subprocess.Popen
        self._command = list(command) if command is not None else list(GPU_QUERY_COMMAND)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc = None
        self.error = ""

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self.error = ""
            self._thread = threading.Thread(target=self._run, name="gpu-monitor", daemon=True)
            self._thread.start()

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        proc = None
        try:
            if self._stop.is_set():
                return
            command = list(self._command)
            if "-l" in command:
                index = command.index("-l") + 1
                if index < len(command):
                    command[index] = str(max(1, int(round(self._interval))))
            proc = self._popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
            with self._lock:
                self._proc = proc
            stdout = getattr(proc, "stdout", None)
            while not self._stop.is_set() and stdout is not None:
                line = stdout.readline()
                if not line:
                    break
                sample = parse_gpu_sample(line)
                if sample and self._on_sample is not None:
                    try:
                        self._on_sample(sample)
                    except Exception:  # noqa: BLE001 - diagnostics must not kill sampler
                        pass
        except OSError as exc:
            self.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - driver/pipe failure
            self.error = str(exc)
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:  # noqa: BLE001
                            try:
                                proc.kill()
                            except OSError:
                                pass
                except OSError:
                    pass
                for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    try:
                        if stream is not None:
                            stream.close()
                    except OSError:
                        pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._lock:
            proc = self._proc
            thread = self._thread
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
            if thread is not None and not thread.is_alive():
                self._thread = None
