"""Qwen3-TTS adapter built on RealtimeTTS's verified QwenEngine (qwentts.cpp native backend).

Supports three checkpoint families from the pinned Qwen3-TTS GGUF repository:
  * custom_voice  (0.6B / 1.7B): named built-in speakers, 1.7B also accepts style instructions
  * voice_design  (1.7B): voice described by a text instruction
  * base          (1.7B): voice cloning from a reference audio file (x-vector or ICL with transcript)
Models are local GGUF files downloaded through the model manager. Output: 24 kHz mono s16le.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Iterator

from core import clones, generation as generation_options, performance
from .base import LOAD_CANCELLED_MESSAGE, AudioChunk, EngineError, LoadCancelled, TTSEngine, Voice

_DONE = object()
_QUEUE_INTERVAL = 0.05
_MAX_INSTRUCT_CHARS = 600
_PRODUCER_JOIN_TIMEOUT = 5.0
_MISSING = object()


def _queue_depth(engine) -> int | None:
    qsize = getattr(getattr(engine, "queue", None), "qsize", None)
    if not callable(qsize):
        return None
    try:
        return int(qsize())
    except Exception:  # noqa: BLE001 - optional instrumentation
        return None


class QwenAdapter(TTSEngine):
    engine_id = "qwen"

    def __init__(self, model: dict) -> None:
        super().__init__(model)
        self._qwen = model.get("qwen", {})
        self._mode = str(self._qwen.get("mode", "custom_voice"))
        self._languages = list(self._qwen.get("languages", []))
        self._lang_names = {str(l["code"]): str(l["name"]) for l in self._languages}
        self._engine = None
        self._speaker_map: dict[str, str] = {}
        self._active_voice_key: tuple | None = None
        self._producer: threading.Thread | None = None
        self._production_lock = threading.Lock()
        self._production_span: tuple[float, float] | None = None

    # -- voices ----------------------------------------------------------------
    def list_voices(self) -> list[Voice]:
        if self._mode == "custom_voice":
            voices: list[Voice] = []
            for speaker in self._qwen.get("speakers", []):
                for language in self._languages:
                    voices.append(Voice(
                        id=f"{speaker['id']}:{language['code']}",
                        label=str(speaker.get("label", speaker["id"])),
                        language=str(language["code"]),
                        language_name=str(language["name"]),
                        speaker=str(speaker["id"]),
                    ))
            return voices
        if self._mode == "voice_design":
            return [
                Voice(
                    id=f"design:{language['code']}",
                    label="Stimmdesign",
                    language=str(language["code"]),
                    language_name=str(language["name"]),
                )
                for language in self._languages
            ]
        if self._mode == "base":
            voices = []
            for clone in clones.list_clones():
                for language in self._languages:
                    voices.append(Voice(
                        id=f"clone:{clone['id']}:{language['code']}",
                        label=str(clone.get("name", clone["id"])),
                        language=str(language["code"]),
                        language_name=str(language["name"]),
                        ref_audio=str(clone.get("abs_path", "")),
                        ref_text=str(clone.get("ref_text", "")),
                        speed=float(clone.get("speed", 1.0)),
                    ))
            return voices
        raise EngineError(f"Unbekannter Qwen-Modelltyp: {self._mode!r}")

    # -- loading -----------------------------------------------------------------
    def load(self, root: Path, cancel: threading.Event | None = None) -> None:
        if self._engine is not None:
            return
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        from core.hardware import detect_gpu

        gpu = detect_gpu()
        if not gpu.available:
            raise EngineError("Qwen3-TTS kann nicht geladen werden: " + gpu.error)

        files = {f.get("role"): f for f in self.model.get("files", [])}
        talker = files.get("talker")
        codec = files.get("codec")
        if not talker or not codec:
            raise EngineError("Modellkatalog enthält keine Qwen-Modelldateien (Talker/Codec).")
        talker_path = root / talker["path"]
        codec_path = root / codec["path"]
        if not talker_path.is_file() or not codec_path.is_file():
            raise EngineError("Qwen-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.")
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)

        try:
            from RealtimeTTS import QwenEngine, QwenVoice
        except Exception as exc:
            raise EngineError(f"RealtimeTTS QwenEngine konnte nicht importiert werden: {exc}") from exc
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)

        try:
            candidate_library = generation_options.qwen_candidate_library()
        except ValueError as exc:
            raise EngineError(f"Qwen-Laufzeitkandidat nicht verwendbar: {exc}") from exc

        initial_voice = None
        if self._mode == "custom_voice":
            speakers = [s["id"] for s in self._qwen.get("speakers", [])]
            default_speaker = "vivian" if "vivian" in speakers else (speakers[0] if speakers else "")
            if default_speaker:
                initial_voice = QwenVoice(name=default_speaker, speaker=default_speaker, language="english")
        elif self._mode == "voice_design":
            initial_voice = QwenVoice(name="design", language="english",
                                      instruct="A clear, natural voice at a moderate pace.")

        started = time.perf_counter()
        try:
            engine = QwenEngine(
                model_id=str(self._qwen.get("model_id", "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice")),
                quant=str(self._qwen.get("quant", "Q8_0")),
                talker_path=str(talker_path),
                codec_path=str(codec_path),
                voice=initial_voice,
                model_cache_dir=str(root / "cache" / "qwen"),
                voice_cache_dir=str(root / "voices" / "qwen"),
                local_files_only=True,
                warmup=True,
                library_path=candidate_library,
            )
        except Exception as exc:
            raise EngineError(self._translate_error(exc, gpu, phase="Laden")) from exc

        if cancel is not None and cancel.is_set():
            # A native load cannot be interrupted mid-call, but a stopped load must not keep VRAM.
            self._shutdown_engine(engine)
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)

        speaker_map = {name.lower(): name for name in (engine.speaker_names or [])}
        if self._mode == "custom_voice":
            catalog_speakers = [s["id"].lower() for s in self._qwen.get("speakers", [])]
            missing = [s for s in catalog_speakers if s not in speaker_map]
            if missing:
                self._shutdown_engine(engine)
                raise EngineError("Das geladene Qwen-Modell kennt die Katalog-Stimmen nicht: " + ", ".join(missing))
            self._speaker_map = speaker_map
            self._active_voice_key = ("cv", "vivian" if "vivian" in speaker_map else next(iter(speaker_map), ""), "english", "")
        elif self._mode == "voice_design":
            self._active_voice_key = ("vd", "english", "A clear, natural voice at a moderate pace.")
        else:
            self._active_voice_key = None
        if cancel is not None and cancel.is_set():
            self._shutdown_engine(engine)
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        self._engine = engine
        elapsed = time.perf_counter() - started
        performance.record("qwen_load", duration_ms=elapsed * 1000.0, warmup=1)
        logging.info(
            "Qwen geladen in %.2f s (%s, Modus %s, Typ %s, Steuerung: %s)",
            elapsed, engine.native_version, self._mode,
            engine.model_type, getattr(engine, "instruction_control", False),
        )

    # -- voice selection -----------------------------------------------------------
    def _select_voice(self, voice: Voice, instruct: str) -> None:
        engine = self._engine
        if engine is None:
            raise EngineError("Qwen-Modell ist nicht geladen.")
        instruction = (instruct or "").strip()
        if len(instruction) > _MAX_INSTRUCT_CHARS:
            raise EngineError(f"Die Stimm-Anweisung ist zu lang (höchstens {_MAX_INSTRUCT_CHARS} Zeichen).")
        language_name = voice.language_name or self._lang_names.get(voice.language, "")
        if not language_name:
            raise EngineError(f"Keine Qwen-Sprache für Stimme {voice.id!r} hinterlegt.")
        from RealtimeTTS import QwenVoice

        try:
            if self._mode == "custom_voice":
                speaker = self._speaker_map.get(voice.speaker.lower())
                if speaker is None:
                    raise EngineError(f"Unbekannte Qwen-Stimme: {voice.speaker!r}")
                if instruction and not getattr(engine, "instruction_control", False):
                    raise EngineError(
                        "Stimmstil-Anweisungen unterstützt nur Qwen3-TTS 1.7B CustomVoice. "
                        "Für das 0.6B-Modell das Feld leer lassen."
                    )
                qwen_voice = QwenVoice(name=speaker, speaker=speaker, language=language_name,
                                       instruct=instruction or None)
                key = ("cv", speaker, language_name, instruction)
            elif self._mode == "voice_design":
                if not instruction:
                    raise EngineError(
                        "Bitte eine Stimmbeschreibung eingeben, z. B. „Eine warme, freundliche "
                        "weibliche Stimme, ruhig und klar.“"
                    )
                qwen_voice = QwenVoice(name="design", language=language_name, instruct=instruction)
                key = ("vd", language_name, instruction)
            elif self._mode == "base":
                ref_audio = voice.ref_audio
                if not ref_audio or not Path(ref_audio).is_file():
                    raise EngineError(
                        "Keine Referenzstimme verfügbar. Bitte im Bereich Stimmklonung eine "
                        "Referenzdatei (WAV, FLAC oder OGG) hochladen."
                    )
                ref_text = voice.ref_text.strip() or None
                qwen_voice = QwenVoice(name=voice.id, ref_audio=ref_audio, ref_text=ref_text,
                                       language=language_name)
                try:
                    stat = Path(ref_audio).stat()
                    stamp = (stat.st_size, stat.st_mtime_ns)
                except OSError:
                    stamp = (0, 0)
                key = ("base", voice.id, language_name, stamp, ref_text or "")
            else:
                raise EngineError(f"Unbekannter Qwen-Modelltyp: {self._mode!r}")
        except ValueError as exc:
            raise EngineError(f"Stimme konnte nicht vorbereitet werden: {exc}") from exc

        if key == self._active_voice_key:
            return
        started = time.perf_counter()
        try:
            engine.set_voice(qwen_voice)
        except ValueError as exc:
            raise EngineError(f"Stimmwechsel fehlgeschlagen: {exc}") from exc
        except Exception as exc:
            raise EngineError(self._translate_error(exc, None, phase="Stimmwechsel")) from exc
        self._active_voice_key = key
        elapsed = time.perf_counter() - started
        performance.record("qwen_voice_change", duration_ms=elapsed * 1000.0, changed=1)
        logging.info("Qwen-Stimme gewechselt (%.2f s)", elapsed)

    # -- synthesis ------------------------------------------------------------------
    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
        generation: Mapping | None = None,
    ) -> Iterator[AudioChunk]:
        seed_override: int | None = None
        if generation:
            try:
                validated = generation_options.validate_generation(self.model, generation)
            except ValueError as exc:
                raise EngineError(f"Ungültige Generierungseinstellungen: {exc}") from exc
            seed_override = validated.get("seed")

        stream_started = time.perf_counter()
        engine = self._engine
        if engine is None:
            raise EngineError("Qwen-Modell ist nicht geladen.")
        self._wait_previous_producer()
        self._clear_production_span()
        self._select_voice(voice, instruct)

        # Remove stale chunks from a previously cancelled utterance. Safe to drain here
        # because no previous producer may still be alive (checked above).
        while True:
            try:
                engine.queue.get_nowait()
            except queue.Empty:
                break

        start_fields: dict = {"chars": len(text)}
        if seed_override is not None:
            start_fields["seed_override"] = seed_override
        depth = _queue_depth(engine)
        if depth is not None:
            start_fields["queue_depth"] = depth
        performance.record("qwen_synthesize_start", **start_fields)

        errors: list[BaseException] = []
        producer_started = time.perf_counter()
        context_uid = performance.current_utterance_id()
        seed_state: dict[str, object] = {}

        def produce() -> None:
            if context_uid:
                performance.set_utterance_id(context_uid)
            synth_started = time.perf_counter()
            try:
                if seed_override is not None:
                    seed_state["previous"] = getattr(engine, "seed", _MISSING)
                    engine.seed = int(seed_override)
                depth_at_start = _queue_depth(engine)
                fields = {"producer_elapsed_ms": (time.perf_counter() - producer_started) * 1000.0}
                if depth_at_start is not None:
                    fields["queue_depth"] = depth_at_start
                performance.record("qwen_producer_start", **fields)
                native_started = time.perf_counter()
                try:
                    ok = engine.synthesize(text)
                finally:
                    native_ended = time.perf_counter()
                    self._record_production_span(native_started, native_ended)
                synth_ms = (time.perf_counter() - synth_started) * 1000.0
                depth_after = _queue_depth(engine)
                fields = {"duration_ms": synth_ms, "ok": 1 if ok else 0}
                if depth_after is not None:
                    fields["queue_depth"] = depth_after
                performance.record("qwen_producer_return", **fields)
                if not ok:
                    errors.append(engine.last_error or EngineError("Qwen-Synthese wurde vom Backend abgelehnt."))
            except BaseException as exc:  # noqa: BLE001 - forwarded to the caller below
                errors.append(exc)
                performance.record(
                    "qwen_producer_error",
                    duration_ms=(time.perf_counter() - synth_started) * 1000.0,
                    ok=0,
                )
            finally:
                if "previous" in seed_state:
                    previous_seed = seed_state["previous"]
                    try:
                        if previous_seed is _MISSING:
                            delattr(engine, "seed")
                        else:
                            engine.seed = previous_seed
                    except Exception:  # noqa: BLE001 - restore is best effort
                        pass
                engine.queue.put(_DONE)
                if self._producer is threading.current_thread():
                    self._producer = None
                if context_uid:
                    performance.clear_utterance_id()

        producer = threading.Thread(target=produce, name="qwen-synthesis", daemon=True)
        self._producer = producer
        try:
            producer.start()
        except BaseException:
            if self._producer is producer:
                self._producer = None
            raise
        consumer_wait = 0.0
        chunks = 0
        pcm_bytes = 0
        first_output_recorded = False
        try:
            while True:
                if cancel.is_set():
                    engine.stop()
                    break
                wait_started = time.perf_counter()
                try:
                    item = engine.queue.get(timeout=_QUEUE_INTERVAL)
                except queue.Empty:
                    consumer_wait += time.perf_counter() - wait_started
                    continue
                consumer_wait += time.perf_counter() - wait_started
                if item is _DONE or item is None:
                    break
                if isinstance(item, (bytes, bytearray)) and item:
                    now = time.perf_counter()
                    if not first_output_recorded:
                        first_output_recorded = True
                        fields = {
                            "elapsed_ms": (now - stream_started) * 1000.0,
                            "producer_ms": (now - producer_started) * 1000.0,
                        }
                        depth = _queue_depth(engine)
                        if depth is not None:
                            fields["queue_depth"] = depth
                        performance.record("qwen_first_output", **fields)
                    chunks += 1
                    pcm_bytes += len(item)
                    yield AudioChunk(pcm=bytes(item), sample_rate=24000)
            if errors and not cancel.is_set():
                raise EngineError(self._translate_error(errors[0], None, phase="Synthese"))
        finally:
            join_started = time.perf_counter()
            if cancel.is_set() or producer.is_alive():
                engine.stop()
            producer.join(timeout=_PRODUCER_JOIN_TIMEOUT)
            join_ms = (time.perf_counter() - join_started) * 1000.0
            alive = producer.is_alive()
            performance.record(
                "qwen_producer_join",
                duration_ms=join_ms,
                alive=1 if alive else 0,
                cancelled=1 if cancel.is_set() else 0,
            )
            if alive:
                logging.warning(
                    "Qwen-Synthesethread hat nach Stop nicht innerhalb von %g s geendet; "
                    "die nächste Synthese wartet, bis sie beendet ist.",
                    _PRODUCER_JOIN_TIMEOUT,
                )
            elif self._producer is producer:
                self._producer = None
            performance.record(
                "qwen_synthesize_done",
                total_ms=(time.perf_counter() - stream_started) * 1000.0,
                consumer_queue_wait_ms=consumer_wait * 1000.0,
                chunks=chunks,
                pcm_bytes=pcm_bytes,
                cancelled=1 if cancel.is_set() else 0,
            )

    def _clear_production_span(self) -> None:
        with self._production_lock:
            self._production_span = None

    def _record_production_span(self, started: float, ended: float) -> None:
        if ended <= started:
            return
        with self._production_lock:
            self._production_span = (started, ended)

    def production_intervals(self, start: float, end: float) -> list[tuple[float, float]]:
        """Last completed native synthesis interval overlapping [start, end] (perf_counter time).

        Used by the playback worker to count parallel native production once even
        while it is blocked pushing audio into a full feed. There is one native call
        per segment, so only the last completed span is kept; it is cleared before
        each new synthesis starts.
        """
        try:
            start_value, end_value = float(start), float(end)
        except (TypeError, ValueError):
            return []
        if end_value <= start_value:
            return []
        with self._production_lock:
            span = self._production_span
        if span is None:
            return []
        lo = max(span[0], start_value)
        hi = min(span[1], end_value)
        return [(lo, hi)] if hi > lo else []

    def _wait_previous_producer(self) -> None:
        previous = self._producer
        if previous is None:
            return
        if previous.is_alive():
            raise EngineError(
                "Die vorherige Qwen-Synthese läuft nach dem Stopp noch. "
                "Bitte kurz warten und dann erneut vorlesen."
            )
        self._producer = None

    @staticmethod
    def _shutdown_engine(engine) -> None:
        try:
            engine.shutdown()
        except Exception:
            logging.exception("QwenEngine.shutdown fehlgeschlagen")

    def pause(self) -> None:
        if self._engine is not None:
            try:
                self._engine.pause(timeout=0.05)
            except Exception:  # noqa: BLE001
                logging.debug("QwenEngine.pause fehlgeschlagen", exc_info=True)

    def resume(self) -> None:
        if self._engine is not None:
            try:
                self._engine.resume()
            except Exception:  # noqa: BLE001
                logging.debug("QwenEngine.resume fehlgeschlagen", exc_info=True)

    def unload(self) -> None:
        engine, self._engine = self._engine, None
        self._active_voice_key = None
        self._producer = None
        self._clear_production_span()
        if engine is not None:
            self._shutdown_engine(engine)

    @staticmethod
    def _translate_error(exc: BaseException, gpu, phase: str) -> str:
        if isinstance(exc, EngineError):
            return str(exc)
        text = str(exc).strip() or exc.__class__.__name__
        lowered = text.lower()
        if "out of memory" in lowered or "vram" in lowered or ("alloc" in lowered and "cuda" in lowered):
            return (
                "Nicht genügend GPU-Speicher (VRAM) für dieses Qwen3-TTS-Modell. Bitte andere "
                "GPU-Anwendungen schließen, die Q4_K_M-Variante bzw. das 0.6B-Modell wählen oder "
                f"Piper (CPU) verwenden. Details: {text}"
            )
        gpu_hints = ("cuda", "driver", "nvml", "cublas", "cudart", "no kernel image", "compute capability")
        if any(hint in lowered for hint in gpu_hints):
            gpu_text = gpu.summary() if gpu is not None else "siehe Details"
            return (
                f"Qwen3-TTS konnte nicht auf der NVIDIA-GPU gestartet werden ({phase}; GPU: {gpu_text}). "
                "Möglicherweise ist der NVIDIA-Treiber zu alt oder nicht CUDA-12-kompatibel. Bitte den "
                f"NVIDIA-Treiber aktualisieren oder Piper (CPU) verwenden. Details: {text}"
            )
        return f"Qwen3-TTS ({phase}) fehlgeschlagen: {text}"
