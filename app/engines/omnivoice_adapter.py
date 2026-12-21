"""OmniVoice adapter (k2-fsa/OmniVoice) via the native omnivoice.cpp GGUF runtime.

Uses the resident ``tts-server`` binary (model stays loaded, OpenAI-compatible loopback API)
so sentence segments synthesize without a model reload between them. Falls back to spawning
``omnivoice-tts`` per segment (streaming WAV on stdout) if the server binary is missing or
fails. Supports voice cloning from a reference clip (transcript required) and voice-design
presets (fixed taxonomy tags + deterministic seed). Output: 24 kHz mono s16le.
"""

from __future__ import annotations

import atexit
import base64
import hashlib
import io
import json
import logging
import os
import queue
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Iterator

from core import clones, designs
from .base import LOAD_CANCELLED_MESSAGE, AudioChunk, EngineError, LoadCancelled, TTSEngine, Voice

_SAMPLE_RATE = 24000
_CREATE_NO_WINDOW = 0x08000000
_GPU_CRASH_CODES = {0xC0000005, 0xC0000409, 0xC0000374}
_CANCEL_POLL = 0.05
_SERVER_READY_TIMEOUT = 30.0
_RUN_TIMEOUT = 120.0
_CHUNK_BYTES = 24000  # 0.5 s mono s16le at 24 kHz


def _is_native_crash(returncode: int | None) -> bool:
    return returncode is not None and (int(returncode) & 0xFFFFFFFF) in _GPU_CRASH_CODES


# Native children (resident tts-server and per-segment CLI processes) tracked process-wide so
# they are killed on interpreter exit even if a daemon worker is still blocked in load/synthesis.
_CHILDREN_LOCK = threading.Lock()
_CHILDREN: set[subprocess.Popen] = set()


def _track_child(proc: subprocess.Popen) -> None:
    with _CHILDREN_LOCK:
        _CHILDREN.add(proc)


def _untrack_child(proc: subprocess.Popen) -> None:
    with _CHILDREN_LOCK:
        _CHILDREN.discard(proc)


def _terminate(proc: subprocess.Popen, grace: float = 1.5) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass


def _cleanup_children() -> None:
    with _CHILDREN_LOCK:
        procs = list(_CHILDREN)
        _CHILDREN.clear()
    for proc in procs:
        _terminate(proc, grace=0.5)


atexit.register(_cleanup_children)


def _pump(stream, sink: "queue.Queue[bytes | None]") -> None:
    """Read a pipe as soon as bytes arrive (read1/os.read, not buffered read)."""
    try:
        fd = stream.fileno()
        while True:
            data = os.read(fd, 16384)
            if not data:
                break
            sink.put(data)
    except Exception:  # noqa: BLE001 - closing pipes during stop is expected
        pass
    finally:
        sink.put(None)


class _RunError(RuntimeError):
    pass


class _GpuCrash(_RunError):
    pass


class _ServerUnavailable(RuntimeError):
    pass


class _StartCancelled(Exception):
    pass


class OmniVoiceAdapter(TTSEngine):
    engine_id = "omnivoice"

    def __init__(self, model: dict) -> None:
        super().__init__(model)
        self._omni = model.get("omnivoice", {})
        self._languages = list(self._omni.get("languages", []))
        self._lang_names = {str(l["code"]): str(l.get("name") or l["code"]) for l in self._languages}
        self._presets = list(self._omni.get("voices", []))
        self._binary: Path | None = None
        self._server_binary: Path | None = None
        self._base: Path | None = None
        self._tokenizer: Path | None = None
        self._loaded = False
        self._force_cpu = False
        self._procs_lock = threading.Lock()
        self._procs: list[subprocess.Popen] = []
        self._server_proc: subprocess.Popen | None = None
        self._server_port: int | None = None
        self._server_log = None
        self._server_voices: dict[str, str] = {}
        self._server_voice_cache: dict[tuple, str] = {}
        self._root: Path | None = None
        self._server_active = False
        self._server_dirty = False

    # -- voices ----------------------------------------------------------------
    def list_voices(self) -> list[Voice]:
        voices: list[Voice] = []
        for preset in self._presets:
            for language in self._languages:
                voices.append(Voice(
                    id=f"preset:{preset['id']}:{language['code']}",
                    label=str(preset.get("label", preset["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    speaker=str(preset.get("instruct", "")),
                ))
        for clone in clones.list_clones():
            if not str(clone.get("ref_text", "")).strip():
                continue
            for language in self._languages:
                voices.append(Voice(
                    id=f"clone:{clone['id']}:{language['code']}",
                    label=str(clone.get("name", clone["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    ref_audio=str(clone.get("abs_path", "")),
                    ref_text=str(clone.get("ref_text", "")),
                    speed=float(clone.get("speed", 1.0)),
                ))
        for design in designs.list_designs():
            if str(design.get("engine") or "qwen") != "omnivoice":
                continue
            for language in self._languages:
                voices.append(Voice(
                    id=f"design:{design['id']}:{language['code']}",
                    label=str(design.get("name", design["id"])),
                    language=str(language["code"]),
                    language_name=str(language.get("name") or language["code"]),
                    speaker=str(design.get("instruction", "")),
                    speed=float(design.get("speed", 1.0)),
                ))
        return voices

    # -- loading -----------------------------------------------------------------
    def load(self, root: Path, cancel: threading.Event | None = None) -> None:
        if self._loaded:
            return
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        for key in ("binary", "base", "tokenizer"):
            if not self._omni.get(key):
                raise EngineError(f"OmniVoice-Konfiguration unvollständig: '{key}' fehlt.")
        binary = (root / self._omni["binary"]).resolve()
        base = (root / self._omni["base"]).resolve()
        tokenizer = (root / self._omni["tokenizer"]).resolve()
        if not binary.is_file():
            raise EngineError(f"OmniVoice-Laufzeit fehlt: {binary}. Bitte die Portable-Dateien prüfen.")
        if not base.is_file() or not tokenizer.is_file():
            raise EngineError("OmniVoice-Modelldateien fehlen. Bitte das Modell im Modellmanager herunterladen.")
        if cancel is not None and cancel.is_set():
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        self._binary, self._base, self._tokenizer = binary, base, tokenizer
        server_rel = self._omni.get("server_binary")
        server = (root / server_rel).resolve() if server_rel else binary.with_name("tts-server-windows-x86_64.exe")
        self._server_binary = server if server.is_file() else None
        self._root = root
        self._loaded = True
        started = self._start_server(root, cancel=cancel)
        if cancel is not None and cancel.is_set():
            self.unload()
            raise LoadCancelled(LOAD_CANCELLED_MESSAGE)
        self._server_active = started
        self._server_dirty = False
        logging.info(
            "OmniVoice geladen (GGUF, %s, %s)", base.name,
            "Resident-Server" if started else "CLI-Fallback",
        )

    def _start_server(self, root: Path, cancel: threading.Event | None = None,
                      warmup: bool = True) -> bool:
        self._stop_server()
        if self._server_binary is None or self._base is None or self._tokenizer is None:
            return False
        if cancel is not None and cancel.is_set():
            return False
        log_handle = None
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            logs_dir = root / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / "omnivoice-server.log"
            try:
                if log_path.is_file() and log_path.stat().st_size >= 2 * 1024 * 1024:
                    os.replace(log_path, log_path.with_name(log_path.name + ".1"))
            except OSError:
                pass
            log_handle = log_path.open("ab")
            env = os.environ.copy()
            if self._force_cpu:
                env["GGML_BACKEND"] = "CPU"
            argv = [
                str(self._server_binary), "--model", str(self._base), "--codec", str(self._tokenizer),
                "--host", "127.0.0.1", "--port", str(port),
            ]
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=subprocess.STDOUT,
                cwd=str(self._server_binary.parent), env=env,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            _track_child(proc)
            self._server_proc = proc
            self._server_port = port
            self._server_log = log_handle
            log_handle = None  # now owned by self._server_log
            self._server_voices = {}
            self._server_voice_cache = {}
            deadline = time.monotonic() + _SERVER_READY_TIMEOUT
            expected_id = self._base.name
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    raise _StartCancelled()
                if proc.poll() is not None:
                    raise RuntimeError(f"tts-server beendete sich beim Start (Exit-Code {proc.returncode})")
                try:
                    body = self._http("GET", "/v1/models", None, 2.0)
                    ids = [str(row.get("id")) for row in json.loads(body.decode("utf-8")).get("data", [])
                           if isinstance(row, dict)]
                    if expected_id not in ids:
                        raise RuntimeError("Port wird nicht von diesem Modell bedient")
                    self._http("GET", "/v1/audio/voices", None, 2.0)
                    break
                except _ServerUnavailable:
                    time.sleep(0.2)
            else:
                raise TimeoutError(f"nicht bereit nach {_SERVER_READY_TIMEOUT:.0f} s")
            # Warm-up: compiles GPU kernels once so the first user sentence is not delayed.
            if warmup:
                if cancel is not None and cancel.is_set():
                    raise _StartCancelled()
                default_lang = self._lang_names.get(str(self._languages[0]["code"]), "English") if self._languages else "English"
                try:
                    warm = self._server_request(
                        "/v1/audio/speech",
                        {"input": "Hallo.", "response_format": "wav", "language": default_lang},
                        120.0, cancel,
                    )
                    if cancel is not None and cancel.is_set():
                        raise _StartCancelled()
                    if warm is not None and not warm.startswith(b"RIFF"):
                        logging.debug("OmniVoice-Warmup lieferte kein WAV")
                except _ServerUnavailable as exc:
                    if cancel is not None and cancel.is_set():
                        raise _StartCancelled()
                    logging.debug("OmniVoice-Warmup fehlgeschlagen: %s", exc)
            if cancel is not None and cancel.is_set():
                raise _StartCancelled()
            logging.info("OmniVoice-Resident-Server bereit auf 127.0.0.1:%d", port)
            return True
        except _StartCancelled:
            logging.info("OmniVoice-Resident-Server-Start abgebrochen; Server wird beendet.")
            self._stop_server()
            return False
        except Exception as exc:  # noqa: BLE001 - fall back to the CLI path
            logging.warning("OmniVoice-Resident-Server nicht verfügbar (%s); nutze CLI-Fallback.", exc)
            self._stop_server()
            return False
        finally:
            if log_handle is not None:
                try:
                    log_handle.close()
                except OSError:
                    pass

    def _stop_server(self) -> None:
        proc, log_handle = self._server_proc, self._server_log
        self._server_proc = None
        self._server_port = None
        self._server_log = None
        self._server_voices = {}
        self._server_voice_cache = {}
        if proc is not None:
            _terminate(proc, grace=5.0)
            _untrack_child(proc)
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass

    def _ensure_server(self, cancel: threading.Event | None = None) -> None:
        """Restart a resident server that was terminated to abort a request or crashed."""
        if not self._server_dirty:
            return
        if cancel is not None and cancel.is_set():
            return
        self._server_dirty = False
        if not self._server_active or self._root is None:
            return
        logging.info("OmniVoice-Resident-Server wird neu gestartet")
        # A restart after a cancelled request or crash skips the expensive GPU warm-up.
        started = self._start_server(self._root, cancel=cancel, warmup=False)
        if cancel is not None and cancel.is_set() and not started:
            # Keep the restart pending so the next utterance can try again.
            self._server_dirty = True
            return
        self._server_active = started

    def _abort_server(self) -> None:
        """Terminate the resident server to abort in-flight inference (no native cancel)."""
        if self._server_proc is None and self._server_port is None:
            return
        logging.info("OmniVoice-Anfrage abgebrochen; Resident-Server wird beendet.")
        self._server_dirty = True
        self._stop_server()

    def _fail_server(self) -> None:
        """Drop the resident server and schedule a restart for the next sentence."""
        proc = self._server_proc
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                logging.warning(
                    "OmniVoice-Resident-Server wurde beendet (Exit-Code %s); Neustart vorgemerkt.", rc,
                )
                if _is_native_crash(rc):
                    self._force_cpu = True
        self._server_dirty = True
        self._stop_server()

    def _check_dead_server(self) -> None:
        proc = self._server_proc
        if proc is None or proc.poll() is None:
            return
        self._fail_server()

    def _http(self, method: str, path: str, payload: dict | None, timeout: float) -> bytes:
        port = self._server_port
        if port is None or self._server_proc is None or self._server_proc.poll() is not None:
            raise _ServerUnavailable("Resident-Server läuft nicht")
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
            request.data = json.dumps(payload).encode("utf-8")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:  # noqa: S310 - loopback only
                return response.read()
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            raise _ServerUnavailable(f"HTTP {exc.code}: {detail}".strip()) from exc
        except Exception as exc:  # noqa: BLE001 - URLError, timeout, connection reset
            raise _ServerUnavailable(str(exc)) from exc

    def _server_request(self, path: str, payload: dict, timeout: float,
                        cancel: threading.Event | None) -> bytes | None:
        """POST to the resident server; returns None if cancelled while waiting."""
        result_q: "queue.Queue[tuple[bool, object]]" = queue.Queue()

        def call() -> None:
            try:
                result_q.put((True, self._http("POST", path, payload, timeout)))
            except BaseException as exc:  # noqa: BLE001 - forwarded to the caller
                result_q.put((False, exc))

        threading.Thread(target=call, name="omnivoice-http", daemon=True).start()
        while True:
            try:
                ok, value = result_q.get(timeout=_CANCEL_POLL)
                break
            except queue.Empty:
                if cancel is not None and cancel.is_set():
                    self._abort_server()
                    return None
                if cancel is None:
                    continue
        if ok:
            return value  # type: ignore[return-value]
        raise _ServerUnavailable(str(value))

    # -- synthesis ------------------------------------------------------------------
    def synthesize_stream(
        self, text: str, voice: Voice, cancel: threading.Event, instruct: str = ""
    ) -> Iterator[AudioChunk]:
        if not self._loaded or self._binary is None or self._base is None or self._tokenizer is None:
            raise EngineError("OmniVoice-Modell ist nicht geladen.")
        language = voice.language_name or self._lang_names.get(voice.language, voice.language)
        if not language:
            raise EngineError(f"Keine OmniVoice-Sprache für Stimme {voice.id!r} hinterlegt.")
        if voice.ref_audio and not voice.ref_text.strip():
            raise EngineError(
                "OmniVoice benötigt ein Transkript der Referenzaufnahme. Bitte die "
                "Referenzstimme mit dem gesprochenen Text neu hochladen."
            )
        if voice.ref_audio and not Path(voice.ref_audio).is_file():
            raise EngineError("Die Referenz-Audiodatei der gewählten Stimme fehlt.")
        seed = self._seed_for(voice)
        self._check_dead_server()
        self._ensure_server(cancel)
        if cancel.is_set():
            return

        if self._server_port is not None and self._server_proc is not None and self._server_proc.poll() is None:
            yielded = False
            try:
                # Synthesize whole sentences only: tts-server answers after synthesizing the
                # complete request, and splitting inside a sentence causes audible stops.
                for chunk in self._synthesize_via_server(text, voice, language, seed, cancel):
                    yielded = True
                    yield chunk
                return
            except _ServerUnavailable as exc:
                self._fail_server()
                if yielded:
                    raise EngineError(f"OmniVoice-Serverfehler während der Ausgabe: {exc}") from exc
                logging.warning("OmniVoice-Server nicht verfügbar (%s); nutze CLI-Fallback.", exc)

        temp_paths: list[Path] = []
        try:
            argv = [
                str(self._binary), "--model", str(self._base), "--codec", str(self._tokenizer),
                "-o", "-", "--lang", language,
            ]
            if voice.ref_audio:
                ref_wav = self._prepare_wav(Path(voice.ref_audio), temp_paths)
                fd, name = tempfile.mkstemp(suffix=".ref.txt")
                os.close(fd)
                ref_txt = Path(name)
                temp_paths.append(ref_txt)
                ref_txt.write_text(voice.ref_text, encoding="utf-8")
                argv += ["--ref-wav", str(ref_wav), "--ref-text", str(ref_txt)]
            elif voice.speaker:
                argv += ["--instruct", voice.speaker]
            argv += ["--seed", str(seed)]

            for attempt in (0, 1):
                yielded = False
                try:
                    for chunk in self._run_once(argv, text, cancel, self._force_cpu or attempt == 1):
                        yielded = True
                        yield chunk
                    return
                except _GpuCrash as exc:
                    if yielded or attempt == 1:
                        raise EngineError(self._gpu_error(str(exc))) from exc
                    self._force_cpu = True
                    logging.warning("OmniVoice-GPU-Laufzeit abgestürzt; neuer Versuch auf der CPU.")
                except _RunError as exc:
                    raise EngineError(str(exc)) from exc
        finally:
            for path in temp_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _seed_for(self, voice: Voice) -> int:
        if voice.ref_audio or not voice.id.startswith("preset:"):
            return max(1, int.from_bytes(hashlib.sha256(voice.id.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF)
        preset_id = voice.id.split(":")[1] if voice.id.startswith("preset:") else ""
        preset = next((p for p in self._presets if str(p.get("id")) == preset_id), None)
        return max(1, int(preset.get("seed", 4242)) if preset else 4242)

    def _synthesize_via_server(self, text: str, voice: Voice, language: str, seed: int,
                               cancel: threading.Event) -> Iterator[AudioChunk]:
        temp_paths: list[Path] = []
        try:
            payload: dict = {
                "input": text.rstrip("\r\n"), "response_format": "wav",
                "language": language, "seed": int(seed),
            }
            if voice.ref_audio:
                name = self._server_voice(voice, temp_paths, cancel)
                if name is None:
                    return
                payload["voice"] = name
            elif voice.speaker:
                payload["instructions"] = voice.speaker
            body = self._server_request("/v1/audio/speech", payload, 300.0, cancel)
            if body is None or cancel.is_set():
                return
            if not body.startswith(b"RIFF"):
                raise _ServerUnavailable("Antwort war kein WAV")
            try:
                with wave.open(io.BytesIO(body), "rb") as wav:
                    pcm = wav.readframes(wav.getnframes())
            except Exception as exc:  # noqa: BLE001
                raise _ServerUnavailable(f"WAV nicht lesbar: {exc}") from exc
            for offset in range(0, len(pcm), _CHUNK_BYTES):
                if cancel.is_set():
                    return
                yield AudioChunk(pcm=pcm[offset:offset + _CHUNK_BYTES], sample_rate=_SAMPLE_RATE)
        finally:
            for path in temp_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _server_voice(self, voice: Voice, temp_paths: list[Path], cancel: threading.Event) -> str | None:
        source = Path(voice.ref_audio)
        try:
            stat = source.stat()
            stamp = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stamp = (0, 0)
        cache_key = (str(source), stamp, voice.ref_text)
        cached = self._server_voice_cache.get(cache_key)
        if cached:
            return cached
        ref_wav = self._prepare_wav(source, temp_paths)
        data = ref_wav.read_bytes()
        digest = hashlib.sha256(data + b"\0" + voice.ref_text.encode("utf-8")).hexdigest()
        name = "rt-" + digest[:32]
        if name not in self._server_voices:
            body = self._server_request("/v1/audio/voices", {
                "name": name, "ref_text": voice.ref_text,
                "wav_b64": base64.b64encode(data).decode("ascii"),
            }, 120.0, cancel)
            if body is None:
                return None
            self._server_voices[name] = name
        self._server_voice_cache[cache_key] = name
        return name

    def _prepare_wav(self, source: Path, temp_paths: list[Path]) -> Path:
        """Convert WAV/FLAC/OGG reference audio to a plain PCM16 mono WAV (runtime needs WAV)."""
        import soundfile as sf

        fd, name = tempfile.mkstemp(suffix=".ref.wav")
        os.close(fd)
        dest = Path(name)
        temp_paths.append(dest)
        try:
            data, rate = sf.read(str(source), dtype="float32", always_2d=True)
            if data.shape[1] > 1:
                data = data.mean(axis=1)
            else:
                data = data[:, 0]
            sf.write(str(dest), data, int(rate), subtype="PCM_16", format="WAV")
        except Exception as exc:  # noqa: BLE001 - soundfile raises various types
            raise EngineError(f"Referenz-Audiodatei konnte nicht gelesen werden: {exc}") from exc
        return dest

    def _run_once(self, argv: list[str], text: str, cancel: threading.Event, cpu: bool) -> Iterator[AudioChunk]:
        env = os.environ.copy()
        if cpu:
            env["GGML_BACKEND"] = "CPU"
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._binary.parent),
            env=env,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        _track_child(proc)
        with self._procs_lock:
            self._procs.append(proc)
        out_q: "queue.Queue[bytes | None]" = queue.Queue()
        deadline = time.monotonic() + _RUN_TIMEOUT
        err_buf = bytearray()
        err_lock = threading.Lock()

        def pump_err() -> None:
            try:
                fd = proc.stderr.fileno()
                while True:
                    data = os.read(fd, 8192)
                    if not data:
                        break
                    with err_lock:
                        err_buf.extend(data)
                        if len(err_buf) > 65536:
                            del err_buf[:-65536]
            except Exception:  # noqa: BLE001
                pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_q), name="omnivoice-out", daemon=True)
        t_err = threading.Thread(target=pump_err, name="omnivoice-err", daemon=True)
        t_out.start()
        t_err.start()
        try:
            try:
                proc.stdin.write(text.encode("utf-8"))
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

            buffer = bytearray()
            header_done = False
            audio_yielded = False
            while True:
                if cancel.is_set():
                    _terminate(proc)
                    return
                if time.monotonic() >= deadline:
                    _terminate(proc)
                    raise _RunError(self._timeout_error())
                try:
                    item = out_q.get(timeout=_CANCEL_POLL)
                except queue.Empty:
                    if proc.poll() is not None and not t_out.is_alive():
                        break
                    continue
                if item is None:
                    break
                buffer.extend(item)
                if not header_done:
                    consumed = self._parse_wav_header(buffer)
                    if consumed is None:
                        continue
                    del buffer[:consumed]
                    header_done = True
                while len(buffer) >= _CHUNK_BYTES:
                    chunk = bytes(buffer[:_CHUNK_BYTES])
                    del buffer[:_CHUNK_BYTES]
                    paused = time.monotonic()
                    audio_yielded = True
                    yield AudioChunk(pcm=chunk, sample_rate=_SAMPLE_RATE)
                    # Playback backpressure is not synthesis time.
                    deadline += time.monotonic() - paused
            if header_done and len(buffer) >= 2:
                usable = len(buffer) - (len(buffer) % 2)
                if usable:
                    paused = time.monotonic()
                    audio_yielded = True
                    yield AudioChunk(pcm=bytes(buffer[:usable]), sample_rate=_SAMPLE_RATE)
                    deadline += time.monotonic() - paused
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate(proc)
                raise _RunError(self._timeout_error())
            try:
                proc.wait(timeout=min(15.0, remaining))
            except subprocess.TimeoutExpired:
                _terminate(proc)
                if time.monotonic() >= deadline:
                    raise _RunError(self._timeout_error()) from None
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            t_err.join(timeout=2)
            rc = proc.returncode
            if cancel.is_set():
                return
            if rc is None:
                raise _RunError(
                    "OmniVoice-Syntheseprozess wurde nicht beendet (kein Exit-Code verfügbar)."
                )
            if rc != 0:
                message = self._clean_error(err_buf.decode("utf-8", "replace"))
                if _is_native_crash(rc):
                    raise _GpuCrash(message or f"Exit-Code {rc}")
                raise _RunError(self._friendly_error(message, rc))
            if not header_done:
                raise _RunError("OmniVoice-Synthese wurde ohne gültige WAV-Ausgabe beendet (Exit-Code 0).")
            if not audio_yielded:
                raise _RunError("OmniVoice-Synthese wurde ohne Audiodaten beendet (Exit-Code 0).")
        finally:
            if proc.poll() is None:
                _terminate(proc)
            _untrack_child(proc)
            with self._procs_lock:
                if proc in self._procs:
                    self._procs.remove(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

    @staticmethod
    def _parse_wav_header(buffer: bytearray) -> int | None:
        """Return header length once the 'data' chunk starts, else None (wait for more bytes)."""
        if len(buffer) < 12:
            return None
        if buffer[:4] != b"RIFF" or buffer[8:12] != b"WAVE":
            raise _RunError("OmniVoice lieferte keine gültige WAV-Ausgabe.")
        pos = 12
        while True:
            if len(buffer) < pos + 8:
                return None
            chunk_id = bytes(buffer[pos:pos + 4])
            size = int.from_bytes(buffer[pos + 4:pos + 8], "little")
            if chunk_id == b"data":
                return pos + 8
            pos += 8 + size + (size & 1)
            if pos > 1024 * 1024:
                raise _RunError("OmniVoice-WAV-Kopf ist unerwartet groß.")

    @staticmethod
    def _timeout_error() -> str:
        return f"OmniVoice-Synthese hat das Zeitlimit von {_RUN_TIMEOUT:g} Sekunden überschritten."

    @staticmethod
    def _clean_error(text: str) -> str:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        interesting = [l for l in lines if "error" in l.lower() or "fatal" in l.lower()
                       or "unsupported" in l.lower() or "failed" in l.lower()]
        return "\n".join(interesting[-4:] or lines[-4:])

    @staticmethod
    def _friendly_error(message: str, returncode: int) -> str:
        lowered = message.lower()
        if "instruct" in lowered and ("vocabulary" in lowered or "unsupported" in lowered):
            return "OmniVoice-Stimmvorgabe ungültig. Bitte eine der vorgefertigten Stimmen wählen."
        if "ref" in lowered and ("text" in lowered or "wav" in lowered):
            return f"OmniVoice-Referenzstimme konnte nicht verwendet werden: {message}"
        return f"OmniVoice-Synthese fehlgeschlagen (Exit-Code {returncode}): {message or 'keine Details'}"

    @staticmethod
    def _gpu_error(details: str) -> str:
        return (
            "OmniVoice ist auf der GPU-Laufzeit (Vulkan) abgestürzt und auch der CPU-Ausweichweg "
            f"schlug fehl. Details: {details}"
        )

    def stop(self) -> None:
        with self._procs_lock:
            procs = list(self._procs)
        for proc in procs:
            _terminate(proc)

    def unload(self) -> None:
        self.stop()
        self._stop_server()
        self._loaded = False
        self._binary = self._base = self._tokenizer = None
        self._root = None
        self._server_active = False
        self._server_dirty = False
