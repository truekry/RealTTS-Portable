"""NVIDIA GPU detection via nvidia-smi (required by Qwen; OmniVoice also runs on Vulkan/CPU)."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_NVIDIA_HINT = (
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
            error=f"Keine NVIDIA-GPU erkannt: nvidia-smi wurde nicht gefunden. {_NVIDIA_HINT}",
        )
    except subprocess.TimeoutExpired:
        return GpuInfo(
            False,
            error=f"NVIDIA-Treiber antwortet nicht (nvidia-smi Zeitüberschreitung). {_NVIDIA_HINT}",
        )
    except OSError as exc:
        return GpuInfo(
            False,
            error=f"NVIDIA-Treiber konnte nicht abgefragt werden: {exc}. {_NVIDIA_HINT}",
        )

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        hint = detail[0] if detail else f"Exit-Code {completed.returncode}"
        return GpuInfo(
            False,
            error=(
                "NVIDIA-Treiber nicht nutzbar (nvidia-smi meldet: "
                f"{hint}). Bitte den NVIDIA-Treiber aktualisieren. {_NVIDIA_HINT}"
            ),
        )

    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return GpuInfo(False, error=f"Keine NVIDIA-GPU gefunden (nvidia-smi liefert keine Geräte). {_NVIDIA_HINT}")

    try:
        name, driver, memory = [part.strip() for part in lines[0].split(",")[:3]]
        memory_mb = int(float(memory))
    except ValueError:
        return GpuInfo(False, error=f"nvidia-smi-Ausgabe nicht lesbar: {lines[0]}. {_NVIDIA_HINT}")

    return GpuInfo(True, name=name, driver=driver, memory_mb=memory_mb)
