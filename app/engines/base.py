"""Uniform engine adapter interface. These names are our own abstraction, not RealtimeTTS API."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class EngineError(RuntimeError):
    """User-facing engine failure with a clear message."""


@dataclass(frozen=True)
class Voice:
    id: str
    label: str
    language: str            # short language code, e.g. "de"
    language_name: str = ""  # engine-specific language name, e.g. "german"
    speaker: str = ""        # engine-specific speaker id, e.g. "vivian"
    ref_audio: str = ""      # absolute path to a reference audio file (voice cloning)
    ref_text: str = ""       # transcript of the reference audio (optional, improves cloning)
    speed: float = 0.0       # optional default speaking speed for saved voices (0 = none)


@dataclass(frozen=True)
class EngineCapabilities:
    languages: tuple[str, ...]
    streaming: str  # "chunked" (sub-sentence) or "sentence"
    speed_control: bool
    gpu: bool
    voice_cloning: bool = False
    instruction_control: bool = False
    voice_design: bool = False

    @staticmethod
    def from_model(model: dict) -> "EngineCapabilities":
        caps = model.get("capabilities", {})
        return EngineCapabilities(
            languages=tuple(model.get("languages", [])),
            streaming=str(caps.get("streaming", "sentence")),
            speed_control=bool(caps.get("speed_control", False)),
            gpu=bool(caps.get("gpu", False)),
            voice_cloning=bool(caps.get("voice_cloning", False)),
            instruction_control=bool(caps.get("instruction_control", False)),
            voice_design=bool(caps.get("voice_design", False)),
        )


@dataclass(frozen=True)
class AudioChunk:
    pcm: bytes        # mono signed 16-bit little-endian PCM
    sample_rate: int


class TTSEngine(ABC):
    engine_id = "base"

    def __init__(self, model: dict) -> None:
        self.model = model
        self.capabilities = EngineCapabilities.from_model(model)

    @abstractmethod
    def list_voices(self) -> list[Voice]:
        """Available voices; must work without loading the model."""

    @abstractmethod
    def load(self, root: Path) -> None:
        """Load the model (blocking; called from the worker thread only)."""

    @abstractmethod
    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = ""
    ) -> Iterator[AudioChunk]:
        """Yield PCM chunks for one text segment; stop promptly when cancel is set.

        ``instruct`` is an optional style instruction (Qwen 1.7B CustomVoice) or the required
        voice description (Qwen VoiceDesign); engines without support ignore it.
        """

    @abstractmethod
    def stop(self) -> None:
        """Abort running synthesis."""

    @abstractmethod
    def unload(self) -> None:
        """Free model resources (GPU VRAM, ONNX session)."""

    def pause(self) -> None:
        """Optional: suspend background generation while playback is paused."""

    def resume(self) -> None:
        """Optional: resume generation after pause."""
