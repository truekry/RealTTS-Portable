"""Integration check 1.1: real engines, real audio chunks, real HTTP API (browser pull flow).

The server no longer plays audio: the client (here: this test, paced like browser playback)
pulls 24 kHz mono s16le PCM chunks via GET /api/audio/next (long-poll), reports the natural end
via POST /api/audio/finished, and the server finalises state/last_metrics only then.

Needs the catalog models installed under models/ (Piper DE/EN, Qwen 0.6B, Qwen 1.7B CustomVoice
Q4 + Q8, VoiceDesign Q4, Base Q4). Run with the portable interpreter:
    python tests/integration_check.py
Exit code 0 = all checks passed (0 FAIL). Prints measured values (single runs, no guarantee).
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import clones as clone_registry  # noqa: E402
from core import designs as design_registry  # noqa: E402
from core import hardware  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from core.paths import CATALOG_FILE, ROOT  # noqa: E402
from model_manager.catalog import load_catalog  # noqa: E402
from version import VERSION  # noqa: E402
from web.server import create_server  # noqa: E402
from web.service import AppService  # noqa: E402

FAILURES: list[str] = []
MEASURED: dict[str, dict] = {}
ACTIVATIONS: dict[str, list[float]] = {}

OUTPUT_RATE = 24000
PIPER_DE = "piper-de-kerstin-medium"
PIPER_EN = "piper-en-us-kristin"
QWEN_06 = "qwen3-tts-0.6b-customvoice-q8"
QWEN_17_Q4 = "qwen3-tts-1.7b-customvoice-q4"
QWEN_17_Q8 = "qwen3-tts-1.7b-customvoice-q8"
QWEN_VD = "qwen3-tts-1.7b-voicedesign-q4"
QWEN_BASE = "qwen3-tts-1.7b-base-q4"

PIPER_DE_TEXT = "Guten Tag! Das ist ein Test der Sprachausgabe. Der zweite Satz folgt direkt danach. Und hier ist der dritte Satz."
PIPER_LONG = "Dies ist ein langer Text, der absichtlich viele Sätze enthält, damit wir das Stoppen testen können. " * 8
QWEN_DE_TEXT = "Guten Abend! Qwen3 spricht diesen deutschen Text jetzt direkt auf der Grafikkarte. Die Sprachausgabe beginnt, bevor der ganze Text fertig ist."
REF_TEXT = "Guten Abend. Dies ist meine Referenzstimme. Bitte sprechen Sie diesen Satz freundlich nach."


def check(condition: bool, message: str) -> None:
    print(("  OK   " if condition else "  FAIL ") + message, flush=True)
    if not condition:
        FAILURES.append(message)


def fmt_ms(value) -> str:
    return "n/a" if value is None else f"{value * 1000:.0f} ms"


class Api:
    def __init__(self, service: AppService) -> None:
        self.service = service
        self.server = create_server(service, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.token = self.server.token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.max_state_latency = 0.0
        self.max_post_latency = 0.0
        self.state_calls = 0

    def state(self) -> dict:
        req = urllib.request.Request(self.base + "/api/state", headers={"X-App-Token": self.token})
        started = time.perf_counter()
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))
        latency = time.perf_counter() - started
        self.max_state_latency = max(self.max_state_latency, latency)
        self.state_calls += 1
        if latency >= 0.4:
            print(f"  [Latenz] /api/state {latency * 1000:.0f} ms (state={data.get('state')}, "
                  f"loaded={data.get('loaded_model')}, status={data.get('status_message')!r})", flush=True)
        return data

    def get_json(self, path: str, timeout: float = 30.0) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, headers={"X-App-Token": self.token})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def get_json_soft(self, path: str, timeout: float = 30.0) -> tuple[int, dict]:
        """Like get_json, but returns HTTP error status/body instead of raising (for stale checks)."""
        try:
            return self.get_json(path, timeout)
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                payload = {"ok": False, "error": str(exc)}
            return exc.code, payload

    def post(self, path: str, body: dict | None = None, expect_error: bool = False):
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers={
            "X-App-Token": self.token, "Content-Type": "application/json", "Origin": self.base,
        })
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
                status = response.status
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            status = exc.code
        self.max_post_latency = max(self.max_post_latency, time.perf_counter() - started)
        if expect_error:
            return status, payload
        if status != 200 or not payload.get("ok"):
            raise RuntimeError(f"POST {path} fehlgeschlagen ({status}): {payload}")
        return status, payload

    def wait(self, predicate, timeout: float, label: str) -> dict | None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            snap = self.state()
            if predicate(snap):
                return snap
            time.sleep(0.05)
        print(f"  TIMEOUT beim Warten auf: {label}", flush=True)
        return None

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Pull:
    """Browser-like client: long-polls PCM chunks, decodes them, and paces like real playback."""

    def __init__(self, api: Api, utterance_id: str, *, paced: bool = True) -> None:
        self.api = api
        self.utterance_id = utterance_id
        self.paced = paced
        self.after = 0
        self.chunks = 0
        self.audio_seconds = 0.0
        self.first_chunk_wall: float | None = None
        self.done = False
        self.cancelled = False
        self.error = ""
        self.stale = False
        self.pending_polls = 0

    def fetch(self) -> dict:
        query = urllib.parse.urlencode({"utterance": self.utterance_id, "after": self.after, "timeout": 20})
        status, payload = self.api.get_json("/api/audio/next?" + query, timeout=30.0)
        if status != 200 or payload.get("ok") is not True:
            raise RuntimeError(f"GET /api/audio/next fehlgeschlagen ({status}): {payload}")
        if payload.get("stale"):
            self.stale = True
            self.done = True
        elif payload.get("pending"):
            self.pending_polls += 1
        elif payload.get("done"):
            self.done = True
            self.cancelled = bool(payload.get("cancelled"))
            self.error = str(payload.get("error") or "")
        else:
            seq = int(payload["seq"])
            pcm = base64.b64decode(payload["pcm"])
            sample_rate = int(payload.get("sample_rate") or OUTPUT_RATE)
            duration = len(pcm) / 2.0 / float(sample_rate)
            if self.first_chunk_wall is None:
                self.first_chunk_wall = time.perf_counter()
            self.after = seq
            self.chunks += 1
            self.audio_seconds += duration
            if self.paced and duration > 0:
                time.sleep(duration)
        return payload

    def pull_until_done(self, max_seconds: float = 180.0) -> "Pull":
        deadline = time.perf_counter() + max_seconds
        while not self.done:
            if time.perf_counter() > deadline:
                raise RuntimeError(f"Audioabruf für {self.utterance_id} nach {max_seconds:.0f} s nicht fertig")
            self.fetch()
        return self

    def pull_until_audio(self, seconds: float, max_seconds: float = 60.0) -> "Pull":
        deadline = time.perf_counter() + max_seconds
        while not self.done and self.audio_seconds < seconds:
            if time.perf_counter() > deadline:
                raise RuntimeError(f"Audioabruf für {self.utterance_id}: nur {self.audio_seconds:.2f} s in {max_seconds:.0f} s")
            self.fetch()
        return self


def activate(api: Api, model_id: str, timeout: float = 120.0) -> dict | None:
    snap = api.state()
    if snap["active_model"] == model_id and snap["loaded_model"] != model_id:
        # Workaround (App-Bug, gemeldet): activate_model() ist ein No-Op, wenn das Modell laut
        # settings.json bereits aktiv, aber noch nicht geladen ist. Einmal auf ein anderes
        # installiertes Modell wechseln, damit die eigentliche Aktivierung Piper DE lädt.
        other = next((m["id"] for m in snap["models"]
                      if m["installed"] and m["id"] != model_id and m["engine"] == "piper"), None)
        if other:
            print(f"  Hinweis: {model_id} ist bereits aktiv, aber nicht geladen; wechsle kurz auf {other}", flush=True)
            api.post("/api/models/activate", {"model_id": other}, expect_error=False)
            api.wait(lambda s: s["state"] == "idle" and s["loaded_model"] == other, 60.0,
                     f"Zwischenmodell {other} geladen")
    started = time.perf_counter()
    status, payload = api.post("/api/models/activate", {"model_id": model_id}, expect_error=False)
    snap = api.wait(
        lambda s: s["state"] == "idle" and s["loaded_model"] == model_id and s["active_model"] == model_id,
        timeout, f"Modell {model_id} geladen",
    )
    elapsed = time.perf_counter() - started
    if snap is not None:
        ACTIVATIONS.setdefault(model_id, []).append(round(elapsed, 2))
        print(f"  Aktivieren/Laden {model_id}: {elapsed:.2f} s", flush=True)
        MEASURED[f"load {model_id}"] = {"seconds": round(elapsed, 2)}
    return snap


def select(api: Api, language: str, voice_id: str | None, instruct: str = "") -> dict:
    status, payload = api.post("/api/selection", {"language": language, "voice_id": voice_id, "instruct": instruct}, expect_error=False)
    return payload["selection"]


def start_speak(api: Api, label: str, text: str) -> tuple[float, str]:
    api.service.error_message = ""
    started = time.perf_counter()
    status, payload = api.post("/api/speak", {"text": text}, expect_error=False)
    utterance_id = str(payload.get("utterance_id") or "")
    check(bool(utterance_id), f"{label}: POST /api/speak liefert utterance_id")
    return started, utterance_id


def speak_and_wait(api: Api, label: str, text: str, *, timeout: float = 180.0) -> dict | None:
    started, utterance_id = start_speak(api, label, text)
    if not utterance_id:
        return None
    pull = Pull(api, utterance_id)
    pull.pull_until_done(timeout)
    if not pull.done or pull.cancelled or pull.error or pull.stale:
        check(False, f"{label}: Wiedergabe nicht natürlich beendet (done={pull.done}, cancelled={pull.cancelled}, "
                     f"error={pull.error!r}, stale={pull.stale})")
        api.wait(lambda s: s["state"] == "idle", 15.0, f"{label}: Zustand idle")
        return None
    status, payload = api.post("/api/audio/finished", {"utterance_id": utterance_id}, expect_error=False)
    if status != 200 or payload.get("ok") is not True or payload.get("accepted") is not True:
        check(False, f"{label}: POST /api/audio/finished nicht akzeptiert (HTTP {status}, {payload})")
    snap = api.wait(lambda s: s["state"] == "idle", 15.0, f"{label}: Zustand idle nach finished")
    if snap is None:
        return None
    metrics = snap["last_metrics"] or {}
    check(not snap["error"], f"{label}: keine Fehlermeldung ({snap['error']!r})")
    check(bool(metrics) and metrics.get("cancelled") is False, f"{label}: nicht abgebrochen")
    check(metrics.get("first_audio_seconds") is not None, f"{label}: Server-Metrik first_audio_seconds gesetzt")
    check(pull.first_chunk_wall is not None, f"{label}: erster Chunk beim Client angekommen")
    client_first = round(pull.first_chunk_wall - started, 3) if pull.first_chunk_wall else None
    if metrics:
        check(abs(float(metrics.get("audio_seconds") or 0.0) - pull.audio_seconds) < 0.05,
              f"{label}: Client-Audiodauer {pull.audio_seconds:.2f} s passt zur Server-Metrik {metrics.get('audio_seconds')} s")
    print(
        f"  Metriken {label}: laden {metrics.get('load_seconds')} s, "
        f"erster Chunk {fmt_ms(metrics.get('first_chunk_seconds'))}, "
        f"erster Ton Server {fmt_ms(metrics.get('first_audio_seconds'))} / Client {fmt_ms(client_first)}, "
        f"Audio {metrics.get('audio_seconds')} s (Client {pull.audio_seconds:.2f} s aus {pull.chunks} Chunks, "
        f"{pull.pending_polls} pending), gesamt {metrics.get('total_seconds')} s, Abschnitte {metrics.get('segments')}",
        flush=True,
    )
    MEASURED[label] = {
        **metrics,
        "client_first_audio_seconds": client_first,
        "client_audio_seconds": round(pull.audio_seconds, 3),
        "chunks": pull.chunks,
        "pending_polls": pull.pending_polls,
    }
    return metrics


def speak_stop_test(api: Api, label: str, min_audio_before_stop: float = 0.8) -> None:
    started, utterance_id = start_speak(api, label, PIPER_LONG)
    if not utterance_id:
        return
    snap = api.wait(lambda s: s["state"] == "playing", 120.0, f"{label}: Zustand playing")
    if snap is None:
        return
    pull = Pull(api, utterance_id)
    pull.pull_until_audio(min_audio_before_stop, 60.0)
    check(not pull.done, f"{label}: Wiedergabe läuft vor Stop noch ({pull.audio_seconds:.2f} s in {pull.chunks} Chunks abgerufen)")
    if pull.done:
        return
    stop_started = time.perf_counter()
    api.post("/api/stop", {}, expect_error=False)
    snap = api.wait(lambda s: s["state"] == "idle", 12.0, f"{label}: Zustand idle nach Stop")
    delay = time.perf_counter() - stop_started
    check(snap is not None and delay < 3.0, f"{label}: Stop in {delay * 1000:.0f} ms (Timeout 12 s, < 3000 ms)")
    if snap is None:
        return
    metrics = snap["last_metrics"] or {}
    check(metrics.get("cancelled") is True, f"{label}: als abgebrochen markiert")
    check(not snap["error"], f"{label}: keine Fehler nach Stop ({snap['error']!r})")
    query = urllib.parse.urlencode({"utterance": utterance_id, "after": pull.after, "timeout": 1})
    status, payload = api.get_json_soft("/api/audio/next?" + query, timeout=15.0)
    old_ok = status == 200 and payload.get("ok") is True and (
        payload.get("stale") is True or (payload.get("done") is True and payload.get("cancelled") is True)
    )
    check(old_ok, f"{label}: alte utterance danach stale oder done+cancelled (HTTP {status}, {payload})")
    MEASURED[label] = {
        "stop_ms": round(delay * 1000),
        "audio_before_stop_s": round(pull.audio_seconds, 2),
        "utterance_id": utterance_id,
    }


def speak_pause_resume(api: Api, label: str, text: str) -> None:
    started, utterance_id = start_speak(api, label, text)
    if not utterance_id:
        return
    snap = api.wait(lambda s: s["state"] == "playing", 120.0, f"{label}: Zustand playing")
    if snap is None:
        return
    pull = Pull(api, utterance_id)
    pull.pull_until_audio(0.8, 60.0)
    if pull.done:
        check(False, f"{label}: Text zu kurz für Pause (schon vor Pause fertig)")
        return
    api.post("/api/pause", {}, expect_error=False)
    snap = api.state()
    check(snap["paused"] is True and snap["state"] == "playing",
          f"{label}: Pause aktiv (paused={snap['paused']}, state={snap['state']})")
    # Während der Pause holt der Client keine Chunks ab (wie der Browser).
    pause_started = time.perf_counter()
    time.sleep(1.6)
    snap = api.state()
    check(snap["state"] == "playing" and snap["paused"] is True,
          f"{label}: läuft während Pause nicht weiter (paused={snap['paused']}, state={snap['state']})")
    pause_elapsed = time.perf_counter() - pause_started
    api.post("/api/resume", {}, expect_error=False)
    snap = api.state()
    check(snap["paused"] is False and snap["state"] == "playing",
          f"{label}: nach resume wieder aktiv (paused={snap['paused']}, state={snap['state']})")
    pull.pull_until_done(150.0)
    natural_end = pull.done and not pull.cancelled and not pull.error and not pull.stale
    check(natural_end, f"{label}: nach Fortsetzen fertig (done={pull.done}, cancelled={pull.cancelled}, "
                       f"error={pull.error!r}, stale={pull.stale})")
    if natural_end:
        status, payload = api.post("/api/audio/finished", {"utterance_id": utterance_id}, expect_error=False)
        if status != 200 or payload.get("ok") is not True or payload.get("accepted") is not True:
            check(False, f"{label}: POST /api/audio/finished nicht akzeptiert (HTTP {status}, {payload})")
    snap = api.wait(lambda s: s["state"] == "idle", 15.0, f"{label}: Zustand idle nach finished")
    if snap is None:
        return
    metrics = snap["last_metrics"] or {}
    check(not snap["error"], f"{label}: keine Fehlermeldung ({snap['error']!r})")
    check(bool(metrics) and metrics.get("cancelled") is False, f"{label}: nicht abgebrochen")
    audio_seconds = float(metrics.get("audio_seconds") or 0.0)
    total_seconds = float(metrics.get("total_seconds") or 0.0)
    check(total_seconds >= audio_seconds * 0.85 + 1.6,
          f"{label}: Gesamtzeit {total_seconds} s enthält die Pause (Audio {audio_seconds} s, Pause {pause_elapsed:.2f} s)")
    check(metrics.get("first_audio_seconds") is not None, f"{label}: Server-Metrik first_audio_seconds gesetzt")
    client_first = round(pull.first_chunk_wall - started, 3) if pull.first_chunk_wall else None
    print(
        f"  Metriken {label}: laden {metrics.get('load_seconds')} s, "
        f"erster Ton Server {fmt_ms(metrics.get('first_audio_seconds'))} / Client {fmt_ms(client_first)}, "
        f"Audio {audio_seconds} s (Client {pull.audio_seconds:.2f} s), gesamt {total_seconds} s, "
        f"Pause {pause_elapsed:.2f} s",
        flush=True,
    )
    MEASURED[label] = {**metrics, "client_first_audio_seconds": client_first,
                       "client_audio_seconds": round(pull.audio_seconds, 3)}


def make_reference_wav() -> bytes:
    from piper_tts import PiperVoice, SynthesisConfig

    model = ROOT / "models" / "piper" / "de_DE-kerstin-medium.onnx"
    voice = PiperVoice.load(str(model), download_dir=str(ROOT / "cache"))
    pcm = b"".join(chunk.audio_int16_bytes for chunk in voice.synthesize(REF_TEXT, syn_config=SynthesisConfig()))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(voice.config.sample_rate)
        handle.writeframes(pcm)
    return buffer.getvalue()


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    temp_root = Path(tmp.name)
    (temp_root / "logs").mkdir(parents=True, exist_ok=True)

    def rel_tmp(path) -> str:
        return Path(os.path.relpath(Path(path).resolve(), temp_root.resolve())).as_posix()

    def resolve_tmp(relative: str) -> Path:
        candidate = (temp_root / relative).resolve()
        if candidate != temp_root and temp_root not in candidate.parents:
            raise ValueError(f"Pfad verlässt Testordner: {relative}")
        return candidate

    patches = [
        mock.patch.object(clone_registry, "CLONES_DIR", temp_root / "voices" / "qwen" / "clones"),
        mock.patch.object(clone_registry, "CLONES_FILE", temp_root / "voices" / "qwen" / "clones.json"),
        mock.patch.object(clone_registry, "rel", rel_tmp),
        mock.patch.object(clone_registry, "resolve_relative", resolve_tmp),
        mock.patch.object(design_registry, "DESIGNS_FILE", temp_root / "voices" / "qwen" / "designs.json"),
        mock.patch.object(settings_mod, "SETTINGS_FILE", temp_root / "config" / "settings.json"),
        mock.patch.object(playback_mod, "LOGS_DIR", temp_root / "logs"),
        mock.patch.object(playback_mod, "METRICS_FILE", temp_root / "logs" / "metrics.jsonl"),
    ]
    for patch in patches:
        patch.start()
    service: AppService | None = None
    api: Api | None = None
    try:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[logging.FileHandler(temp_root / "logs" / "app.log", encoding="utf-8")],
        )
        catalog = load_catalog(CATALOG_FILE)
        required = [PIPER_DE, PIPER_EN, QWEN_06, QWEN_17_Q4, QWEN_17_Q8, QWEN_VD, QWEN_BASE]
        missing = [m for m in required if not (ROOT / next(f["path"] for f in next(x for x in catalog if x["id"] == m)["files"] if f.get("role", "").endswith("talker") or f["path"].endswith(".onnx"))).is_file()]
        if missing:
            print("SKIP: Für den Integrationstest fehlen installierte Modelle:", ", ".join(missing))
            print("      (network_download_check.py lädt Piper; Qwen-Modelle über die GUI/ModelManager herunterladen)")
            return 3

        service = AppService()
        api = Api(service)
        snap = api.wait(lambda s: s.get("audio_ready") is True and s["state"] == "idle", 30.0, "Dienst bereit")
        check(snap is not None, "Server und Wiedergabe-Worker gestartet")
        snap = api.state()
        print(f"Version {snap['version']} | GPU: {snap['hardware']['gpu']['summary']} | Modelle: {len(snap['models'])}", flush=True)
        check(snap["version"] == VERSION == "1.1", "API reports version 1.1")
        check(snap["audio_available"], f"Audioausgabe (Browser/Client) verfügbar ({snap['audio_error']!r})")
        check(snap["hardware"]["gpu"]["available"], "NVIDIA-GPU erkannt")
        check(len(snap["models"]) >= 15, f"Katalog enthält {len(snap['models'])} Modelle (>= 15)")

        # ------------------------------------------------------------------ Piper DE
        print("\n[1] Piper Deutsch (Kerstin): Aktivieren + Vorlesen", flush=True)
        snap = activate(api, PIPER_DE)
        check(snap is not None, "Piper DE aktiviert und geladen")
        selection = select(api, "de", "kerstin")
        check(selection["voice_id"] == "kerstin", "Stimme Kerstin gewählt")
        metrics = speak_and_wait(api, "Piper DE kalt", PIPER_DE_TEXT)
        check(metrics is not None and metrics["audio_seconds"] > 3.0, "Piper DE: Audio erzeugt und abgespielt")

        print("\n[2] Piper Englisch (Kristin) nach Modellwechsel", flush=True)
        snap = activate(api, PIPER_EN)
        check(snap is not None, "Piper EN aktiviert und geladen")
        check(select(api, "en", "kristin")["voice_id"] == "kristin", "Stimme Kristin gewählt")
        metrics = speak_and_wait(api, "Piper EN kalt", "Hello! This is the English test voice. It should read two sentences.")
        check(metrics is not None and metrics["audio_seconds"] > 2.0, "Piper EN: Audio erzeugt und abgespielt")

        print("\n[3] Piper: Pause / Fortsetzen", flush=True)
        snap = activate(api, PIPER_DE)
        check(snap is not None, "Piper DE erneut geladen")
        select(api, "de", "kerstin")
        speak_pause_resume(api, "Piper Pause", PIPER_DE_TEXT)

        print("\n[4] Piper: Stop mitten in der Wiedergabe", flush=True)
        speak_stop_test(api, "Piper Stop", 0.8)

        # ------------------------------------------------------------------ Qwen 0.6B
        print("\n[5] Qwen3-TTS 0.6B CustomVoice: Laden + Deutsch", flush=True)
        snap = activate(api, QWEN_06)
        check(snap is not None, "Qwen 0.6B aktiviert und geladen")
        check(snap is not None and snap["active_model_info"]["languages"] and len(snap["active_model_info"]["voices"]) == 90,
              "Qwen 0.6B: 10 Sprachen x 9 Stimmen")
        select(api, "de", "vivian:de")
        metrics = speak_and_wait(api, "Qwen 0.6B DE kalt", QWEN_DE_TEXT)
        check(metrics is not None and metrics["audio_seconds"] > 3.0 and metrics["load_seconds"] == 0.0,
              "Qwen 0.6B: vorgeladen und gesprochen")
        check(bool(ACTIVATIONS.get(QWEN_06)) and ACTIVATIONS[QWEN_06][-1] > 0.5,
              f"Qwen 0.6B: Laden beim Aktivieren dauerte {ACTIVATIONS.get(QWEN_06)} s")
        metrics = speak_and_wait(api, "Qwen 0.6B EN warm", "Hello! This is the warm multilingual Qwen engine speaking English.")
        check(metrics is not None and metrics["load_seconds"] == 0.0, "Qwen 0.6B: warm gehalten (kein erneutes Laden)")
        select(api, "de", "vivian:de")
        speak_pause_resume(api, "Qwen 0.6B Pause", QWEN_DE_TEXT)
        speak_stop_test(api, "Qwen 0.6B Stop", 0.8)

        # ------------------------------------------------------------------ Qwen 1.7B CustomVoice Q4
        print("\n[6] Qwen3-TTS 1.7B CustomVoice (Q4_K_M) mit Stimmstil", flush=True)
        snap = activate(api, QWEN_17_Q4)
        check(snap is not None, "Qwen 1.7B Q4 aktiviert und geladen")
        if snap:
            info = snap["active_model_info"]
            check(info["instruction"].get("supported") is True and info["instruction"].get("required") is False,
                  "Qwen 1.7B: optionale Stimmstil-Anweisung verfügbar")
        select(api, "de", "vivian:de", "Ruhig und warm sprechen.")
        api.post("/api/settings", {"volume": 0.8, "speed": 1.0}, expect_error=False)
        metrics = speak_and_wait(api, "Qwen 1.7B Q4 DE kalt", QWEN_DE_TEXT)
        check(metrics is not None and metrics["audio_seconds"] > 3.0, "Qwen 1.7B Q4: Audio erzeugt")
        check(metrics is not None and 0.0 <= metrics.get("load_seconds", 0) < 15.0, "Qwen 1.7B Q4: Ladezeit plausibel")

        # ------------------------------------------------------------------ Qwen 1.7B CustomVoice Q8
        print("\n[7] Qwen3-TTS 1.7B CustomVoice (Q8_0)", flush=True)
        snap = activate(api, QWEN_17_Q8)
        check(snap is not None, "Qwen 1.7B Q8 aktiviert und geladen")
        select(api, "de", "serena:de", "")
        metrics = speak_and_wait(api, "Qwen 1.7B Q8 DE kalt",
                                 "Guten Abend! Das ist das größere Modell in der Q8-Qualitätsstufe mit einer anderen Stimme.")
        check(metrics is not None and metrics["audio_seconds"] > 2.0, "Qwen 1.7B Q8: Audio erzeugt")

        # ------------------------------------------------------------------ Qwen VoiceDesign
        print("\n[8] Qwen3-TTS 1.7B VoiceDesign (Stimmbeschreibung)", flush=True)
        design_name = f"Teststimme {uuid.uuid4().hex[:8]}"
        snap = activate(api, QWEN_VD)
        check(snap is not None, "VoiceDesign aktiviert und geladen")
        if snap:
            info = snap["active_model_info"]
            check(info["mode"] == "voice_design" and info["instruction"].get("required") is True,
                  "VoiceDesign: Stimmbeschreibung ist Pflicht")
        select(api, "de", "design:de", "")
        status, payload = api.post("/api/speak", {"text": "Test ohne Beschreibung."}, expect_error=True)
        check(status == 400 and "Stimmbeschreibung" in payload.get("error", ""),
              f"VoiceDesign: leere Beschreibung wird abgelehnt ({status})")
        description = "Eine warme, freundliche weibliche Stimme, ruhig und klar."
        select(api, "de", "design:de", description)
        metrics = speak_and_wait(api, "Qwen VoiceDesign DE kalt",
                                 "Guten Abend! Diese Stimme wurde nur durch eine Beschreibung erzeugt.")
        check(metrics is not None and metrics["audio_seconds"] > 2.0, "VoiceDesign: Audio erzeugt")
        status, payload = api.post("/api/voices/designs/add", {"name": design_name, "instruction": description})
        design_id = (payload.get("design") or {}).get("id", "")
        check(bool(design_id), f"Stimme gespeichert ({design_id})")
        snap = api.state()
        saved = snap["active_model_info"].get("designs") or []
        check(any(d["id"] == design_id and d["instruction"] == description for d in saved),
              "Gespeicherte Stimme erscheint in der Stimmbibliothek")
        status, payload = api.post("/api/voices/designs/add", {"name": design_name, "instruction": description}, expect_error=True)
        check(status == 400 and "existiert bereits" in payload.get("error", ""), "Doppelter Name wird abgelehnt")
        # wie Klick auf „Verwenden“: gespeicherte Beschreibung auswählen und warm erneut sprechen
        select(api, "de", "design:de", "Eine junge, lebhafte Stimme mit einem leichten Akzent.")
        select(api, "de", "design:de", description)
        metrics = speak_and_wait(api, "Qwen VoiceDesign gespeicherte Stimme",
                                 "Guten Abend! Diese gespeicherte Stimme wird jetzt erneut verwendet.")
        check(metrics is not None and metrics["audio_seconds"] > 1.5, "Gespeicherte Stimme: erneut gesprochen")
        status, payload = api.post("/api/voices/designs/delete", {"design_id": design_id})
        check(status == 200, "Gespeicherte Stimme gelöscht")
        snap = api.state()
        check(not snap["active_model_info"].get("designs"), "Stimmbibliothek nach Löschen leer")

        # ------------------------------------------------------------------ Qwen Base / Cloning
        print("\n[9] Qwen3-TTS 1.7B Base: Referenzstimme hochladen + sprechen", flush=True)
        snap = activate(api, QWEN_BASE)
        check(snap is not None, "Qwen 1.7B Base aktiviert und geladen")
        if snap:
            info = snap["active_model_info"]
            check(info["cloning"] is True and info["voices"] == [], "Base: Voice Cloning aktiv, noch keine Referenzstimme")
        wav_bytes = make_reference_wav()
        print(f"  Referenz-WAV erzeugt: {len(wav_bytes)} Bytes", flush=True)
        status, payload = api.post("/api/voices/upload", {
            "name": f"Teststimme {uuid.uuid4().hex[:8]}", "transcript": REF_TEXT, "filename": "referenz.wav",
            "data": base64.b64encode(wav_bytes).decode("ascii"),
        })
        clone = payload.get("clone") or {}
        clone_id = clone.get("id", "")
        check(bool(clone_id), f"Referenzstimme hochgeladen ({clone_id}, {clone.get('duration_s')} s)")
        snap = api.state()
        info = snap["active_model_info"]
        clone_voice_id = f"clone:{clone_id}:de"
        check(any(v["id"] == clone_voice_id for v in info["voices"]), "Klon-Stimme erscheint in der Stimmenliste")
        check(any(c["id"] == clone_id for c in info["clones"]), "Klon erscheint in der Clone-Liste")
        selection = select(api, "de", clone_voice_id, "")
        check(selection["voice_id"] == clone_voice_id, "Klon-Stimme ausgewählt")
        metrics = speak_and_wait(api, "Qwen 1.7B Base Klon kalt",
                                 "Guten Abend! Das ist ein Test der Stimmklonung mit dem größeren Modell.")
        check(metrics is not None and metrics["audio_seconds"] > 2.0, "Voice Cloning: Audio erzeugt")
        metrics = speak_and_wait(api, "Qwen 1.7B Base Klon warm",
                                 "Und hier ist der zweite Satz mit derselben geklonten Stimme.")
        check(metrics is not None and metrics["audio_seconds"] > 1.0,
              "Voice Cloning: zweite Wiedergabe mit gespeicherter Referenzstimme")
        status, payload = api.post("/api/voices/delete", {"clone_id": clone_id})
        check(status == 200, "Referenzstimme gelöscht")
        snap = api.state()
        check(not snap["active_model_info"]["clones"], "Clone-Liste nach Löschen leer")
        status, payload = api.post("/api/speak", {"text": "Ohne Referenzstimme."}, expect_error=True)
        check(status == 400 and "Referenzstimme" in payload.get("error", ""), "Ohne Referenzstimme: klare Fehlermeldung")

        # ------------------------------------------------------------------ Tempo / Lautstärke
        print("\n[10] Sprechtempo 1,5× und Lautstärke (Piper)", flush=True)
        snap = activate(api, PIPER_DE)
        check(snap is not None, "Piper DE für Tempo-Test geladen")
        select(api, "de", "kerstin")
        api.post("/api/settings", {"volume": 0.5, "speed": 1.5}, expect_error=False)
        metrics_fast = speak_and_wait(api, "Piper Tempo 1,5x", PIPER_DE_TEXT)
        baseline = MEASURED.get("Piper DE kalt", {}).get("audio_seconds")
        if metrics_fast and metrics_fast.get("audio_seconds") and baseline:
            ratio = metrics_fast["audio_seconds"] / baseline
            check(0.45 <= ratio <= 0.85,
                  f"Tempo 1,5×: Audio {metrics_fast['audio_seconds']} s statt {baseline} s (Faktor {1 / ratio:.2f})")
        api.post("/api/settings", {"volume": 0.8, "speed": 1.0}, expect_error=False)
        snap = api.state()
        check(snap["settings"]["speed"] == 1.0, f"Tempo nach Test zurück auf 1,0 ({snap['settings']['speed']})")

        # ------------------------------------------------------------------ Verify API
        print("\n[11] Integritätsprüfung über die API", flush=True)
        status, payload = api.post("/api/models/verify", {"model_id": PIPER_DE}, expect_error=False)
        check(status == 200, "Prüfauftrag angenommen")
        snap = api.wait(lambda s: s["verify_result"] is not None and s["task"] is None, 30.0, "Integritätsprüfung fertig")
        if snap:
            vr = snap["verify_result"]
            check(vr["model_id"] == PIPER_DE and vr["ok"] is True, f"Integritätsprüfung Piper DE: {vr}")
        snap = api.wait(lambda s: s["state"] == "idle", 5.0, "idle nach Prüfung")

        # ------------------------------------------------------------------ GPU error path
        print("\n[12] Fehlerpfad ohne NVIDIA-GPU (simuliert, über die API)", flush=True)
        original_detect = hardware.detect_gpu
        hardware.detect_gpu = lambda: hardware.GpuInfo(
            False, error="Kein NVIDIA-Treiber gefunden (Test). Piper läuft ohne GPU auf der CPU."
        )
        try:
            api.post("/api/models/activate", {"model_id": QWEN_06}, expect_error=False)
            snap = api.wait(lambda s: s["state"] == "idle" and bool(s["error"]), 30.0, "GPU-Fehler gemeldet")
            check(snap is not None, "Aktivierung ohne GPU liefert Fehlermeldung")
            if snap:
                text = snap["error"]
                check("NVIDIA" in text and "Piper" in text, f"Verständliche Meldung mit CPU-Alternative: {text}")
        finally:
            hardware.detect_gpu = original_detect
        snap = activate(api, PIPER_DE)
        check(snap is not None and not snap["error"], "Nach GPU-Fehler: Piper wieder nutzbar")

        # ------------------------------------------------------------------ responsiveness
        print("\n[13] Server-Reaktionsfähigkeit während der Tests", flush=True)
        print(f"  {api.state_calls} Statusabfragen, maximale HTTP-Antwortzeit /api/state "
              f"{api.max_state_latency * 1000:.0f} ms, max. POST {api.max_post_latency * 1000:.0f} ms", flush=True)
        check(api.max_state_latency < 0.5,
              f"HTTP-Server blieb reaktionsfähig (max. /api/state {api.max_state_latency * 1000:.0f} ms < 500 ms)")

        # ------------------------------------------------------------------ shutdown endpoint
        status, payload = api.post("/api/shutdown", {}, expect_error=False)
        check(status == 200 and service.stop_event.is_set(), "Shutdown-Endpunkt beendet den Server")

        print("\n===== ZUSAMMENFASSUNG =====")
        if FAILURES:
            print(f"FEHLGESCHLAGEN ({len(FAILURES)}):")
            for item in FAILURES:
                print("  -", item)
            return 1
        print("Alle Integrationsprüfungen bestanden (0 FAIL).")
        return 0
    finally:
        if service is not None:
            try:
                service.shutdown()
            except Exception:  # noqa: BLE001
                pass
        if api is not None:
            api.close()
        print(f"Messwerte gespeichert in {playback_mod.METRICS_FILE}", flush=True)
        for patch in reversed(patches):
            patch.stop()
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
