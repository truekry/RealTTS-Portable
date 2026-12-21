"""Engine adapter registry. Adapter classes are imported lazily by adapter id."""

from __future__ import annotations

from .base import EngineCapabilities, EngineError, TTSEngine, Voice

_ADAPTER_IDS = ("piper", "qwen", "kokoro", "omnivoice")


def create_engine(model: dict) -> TTSEngine:
    engine_id = str(model.get("engine", ""))
    if engine_id == "piper":
        from .piper_adapter import PiperAdapter
        return PiperAdapter(model)
    if engine_id == "qwen":
        from .qwen_adapter import QwenAdapter
        return QwenAdapter(model)
    if engine_id == "kokoro":
        from .kokoro_adapter import KokoroAdapter
        return KokoroAdapter(model)
    if engine_id == "omnivoice":
        from .omnivoice_adapter import OmniVoiceAdapter
        return OmniVoiceAdapter(model)
    raise EngineError(f"Unbekannter Engine-Adapter: {engine_id!r}")


__all__ = ["EngineCapabilities", "EngineError", "TTSEngine", "Voice", "create_engine"]
