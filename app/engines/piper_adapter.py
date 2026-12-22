"""Piper adapter using the piper-tts Python package (native ONNX inference, no external CLI).

RealtimeTTS's own PiperEngine shells out to a separate piper.exe binary and was not used;
piper-tts bundles espeak-ng data and ONNX Runtime and streams one chunk per sentence.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Iterator

from core import generation as generation_options
from .base import LOAD_CANCELLED_MESSAGE, AudioChunk, EngineError, LoadCancelled, TTSEngine, Voice

_SAMPLE_TEXT = "Hallo."


def preload_espeak(voices) -> list[str]:
    """Warm up espeak-ng data/voice files for the given espeak voice codes (e.g. "de", "en", "no").

    The very first phonemize call for a voice costs ~0.3 s (cold: more) and holds the GIL,
    so app/main.py calls this before the window appears. Keeps first model load responsive.
    Unknown/invalid voice codes are skipped (the voice itself would report a clear error later).
    """
    from piper_tts.phonemize_espeak import ESPEAK_DATA_DIR, EspeakPhonemizer

    phonemizer = EspeakPhonemizer(ESPEAK_DATA_DIR)
    samples = {"de": "Hallo.", "en": "Hello."}
    warmed: list[str] = []
    for code in dict.fromkeys(str(v) for v in voices if v):
        try:
            phonemizer.phonemize(code, samples.get(code, "Test."))
            warmed.append(code)
        except Exception:  # noqa: BLE001 - an unknown code must not abort startup preloading
            logging.debug("eSpeak-Stimme %r konnte nicht vorgeladen werden", code, exc_info=True)
    return warmed


class PiperAdapter(TTSEngine):
    engine_id = "piper"

    def __init__(self, model: dict) -> None:
        super().__init__(model)
        self._voice = None
        self._sample_rate = 22050

    def list_voices(self) -> list[Voice]:
        return [
            Voice(id=str(v["id"]), label=str(v.get("label", v["id"])), language=str(v["language"]))
            for v in self.model.get("voices", [])
        ]

    def load(self, root: Path, cancel: threading.Event | None = None) -> None:
        if self._voice is not None:
            return
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        onnx_files = [f for f in self.model.get("files", []) if f["path"].endswith(".onnx")]
        if not onnx_files:
            raise EngineError("Modellkatalog enthält keine Piper-Modelldatei (.onnx).")
        onnx_path = root / onnx_files[0]["path"]
        config_path = onnx_path.with_name(onnx_path.name + ".json")
        if not onnx_path.is_file() or not config_path.is_file():
            raise EngineError("Piper-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.")
        try:
            from piper_tts import PiperVoice, SynthesisConfig
        except Exception as exc:
            raise EngineError(f"Piper-Bibliothek (piper-tts) konnte nicht importiert werden: {exc}") from exc
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        started = time.perf_counter()
        try:
            voice = PiperVoice.load(
                str(onnx_path),
                config_path=str(config_path),
                download_dir=str(root / "cache"),
            )
        except Exception as exc:
            raise EngineError(f"Piper-Modell konnte nicht geladen werden: {exc}") from exc
        loaded = time.perf_counter()
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)

        self._sample_rate = int(voice.config.sample_rate)
        self._voice = voice
        # Move espeak-ng / ONNX first-call overhead into model loading.
        cancelled = False
        try:
            for _chunk in voice.synthesize(_SAMPLE_TEXT, syn_config=SynthesisConfig()):
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    break
        except Exception:
            if cancel is not None and cancel.is_set():
                cancelled = True
            else:
                logging.warning("Piper-Aufwärmtest fehlgeschlagen; erster Satz wird entsprechend langsamer.", exc_info=True)
        if cancelled:
            self._voice = None
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        logging.info(
            "Piper-Modell geladen in %.3f s (ONNX %.3f s, Vorwärmen %.3f s)",
            time.perf_counter() - started,
            loaded - started,
            time.perf_counter() - loaded,
        )

    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
        generation: Mapping | None = None,
    ) -> Iterator[AudioChunk]:
        if generation:
            try:
                generation_options.validate_generation(self.model, generation)
            except ValueError as exc:
                raise EngineError(f"Ungültige Generierungseinstellungen: {exc}") from exc
        if self._voice is None:
            raise EngineError("Piper-Modell ist nicht geladen.")
        from piper_tts import SynthesisConfig

        try:
            chunks = self._voice.synthesize(text, syn_config=SynthesisConfig())
        except Exception as exc:
            raise EngineError(f"Piper-Synthese konnte nicht gestartet werden: {exc}") from exc
        try:
            for chunk in chunks:
                if cancel.is_set():
                    break
                pcm = chunk.audio_int16_bytes
                if pcm:
                    yield AudioChunk(pcm=pcm, sample_rate=int(chunk.sample_rate or self._sample_rate))
        except EngineError:
            raise
        except Exception as exc:
            raise EngineError(f"Piper-Synthese fehlgeschlagen: {exc}") from exc
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    def unload(self) -> None:
        self._voice = None
