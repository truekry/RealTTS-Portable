"""Uniform engine adapter interface. These names are our own abstraction, not RealtimeTTS API."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class EngineError(RuntimeError):
    """User-facing engine failure with a clear message."""


LOAD_CANCELLED_MESSAGE = "Modell-Laden abgebrochen: Stopp angefordert."


class LoadCancelled(EngineError):
    """Raised when load() stops because its cancel event was set."""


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
class AudioChunk:
    pcm: bytes        # mono signed 16-bit little-endian PCM
    sample_rate: int


class TTSEngine(ABC):
    engine_id = "base"

    def __init__(self, model: dict) -> None:
        self.model = model

    @abstractmethod
    def list_voices(self) -> list[Voice]:
        """Available voices; must work without loading the model."""

    @abstractmethod
    def load(self, root: Path, cancel: threading.Event | None = None) -> None:
        """Load the model (blocking; called from the worker thread only).

        ``cancel`` may be set while loading; adapters check it at interruptible points,
        clean up and raise ``LoadCancelled`` so the caller can treat the load as stopped.
        """

    @abstractmethod
    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
        generation: Mapping | None = None,
    ) -> Iterator[AudioChunk]:
        """Yield PCM chunks for one text segment; stop promptly when cancel is set.

        ``instruct`` is an optional style instruction (Qwen 1.7B CustomVoice) or the required
        voice description (Qwen VoiceDesign); engines without support ignore it.
        ``generation`` carries validated per-job overrides; ``None``/empty keeps defaults.
        """

    @abstractmethod
    def unload(self) -> None:
        """Free model resources (GPU VRAM, ONNX session)."""
