"""Placeholder for a future Kokoro adapter (RealtimeTTS ships a KokoroEngine, but it was not
installed, verified or licensed for this portable build). No catalog entry uses it yet.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Iterator

from .base import AudioChunk, EngineError, TTSEngine, Voice

_MESSAGE = (
    "Der Kokoro-Adapter ist nur als Platzhalter vorgesehen und in dieser Version nicht "
    "implementiert. Bitte Piper oder Qwen3-TTS verwenden."
)


class KokoroAdapter(TTSEngine):
    engine_id = "kokoro"

    def list_voices(self) -> list[Voice]:
        return []

    def load(self, root: Path) -> None:
        raise EngineError(_MESSAGE)

    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = ""
    ) -> Iterator[AudioChunk]:
        raise EngineError(_MESSAGE)

    def stop(self) -> None:
        pass

    def unload(self) -> None:
        pass
