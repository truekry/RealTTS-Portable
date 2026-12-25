"""Tests for the global host temperature guard (Section 5).

Simulated sensor values only; no real hardware sensors are queried.
Run with the portable interpreter: python tests/test_thermal.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import clones, designs, pronunciation  # noqa: E402
from core import chapter_store as chapter_store_mod  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from core import thermal  # noqa: E402
from core.playback import PlaybackCallbacks, PlaybackController  # noqa: E402
from core.tasks import TaskCallbacks, TaskController  # noqa: E402
from core.settings import Settings  # noqa: E402
from core.thermal import (  # noqa: E402
    DEFAULT_POLL_INTERVAL, DEFAULT_STABLE_SECONDS, DEFAULT_TEMPERATURE_LIMIT,
    RESUME_MARGIN, ThermalCancelled, ThermalMonitor, parse_lhm_gpu_output,
    parse_nvidia_temperature_output, validate_temperature_limit,
)
from engines.base import AudioChunk, Voice  # noqa: E402
from core.hardware import GpuInfo  # noqa: E402
from model_manager.manager import ModelManager  # noqa: E402
from web.server import create_server  # noqa: E402
from web.service import AppService  # noqa: E402

MODEL_ID = "piper-de-kerstin-medium"
OWNER = "a" * 32
REQUEST_ID = "b" * 32


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _sensor_monitor(cpu=45.0, gpus=None, *, limit=87.0, stable=30.0,
                    stale=10.0, clock=None, start=False):
    """ThermalMonitor with mutable fake sensors; returns (monitor, state)."""
    state = {"cpu": cpu, "gpus": dict(gpus or {})}

    def read_cpu():
        return state["cpu"]

    def read_gpus():
        return dict(state["gpus"])

    monitor = ThermalMonitor(
        limit=limit, poll_interval=0.02 if start else 2.0, stable_seconds=stable,
        stale_seconds=stale, cpu_reader=read_cpu, gpu_reader=read_gpus,
        clock=clock or FakeClock(), start=start,
    )
    return monitor, state


class _RecordingEngine:
    """Deterministic fake TTS engine shared with playback integration tests."""

    chunk_count = 1
    after_segment = None

    def __init__(self, model: dict) -> None:
        self.model = model
        self.engine_id = str(model.get("engine") or "fake")
        self.load_calls = 0
        self.synth_texts: list[str] = []

    def list_voices(self) -> list[Voice]:
        return [Voice(id="fake:de", label="Fake", language="de")]

    def load(self, root, cancel=None) -> None:
        self.load_calls += 1
        type(self).total_loads += 1

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event,
                          instruct: str = "", generation=None):
        self.synth_texts.append(text)
        type(self).all_texts.append(text)
        for _ in range(self.chunk_count):
            if cancel.is_set():
                return
            yield AudioChunk(pcm=b"\x10\x00" * 240, sample_rate=24000)
        callback = type(self).after_segment
        if callback is not None:
            callback(text, self)

    def unload(self) -> None:
        type(self).unloads += 1


_RecordingEngine.total_loads = 0
_RecordingEngine.unloads = 0
_RecordingEngine.all_texts = []


def _consume_feed(controller: PlaybackController, utterance_id: str, timeout: float = 5.0) -> list[bytes]:
    chunks: list[bytes] = []
    seq = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = controller.audio_next(utterance_id, seq, 0.1)
        if result.get("stale"):
            break
        if result.get("pending"):
            continue
        if result.get("done"):
            controller.audio_finished(utterance_id)
            break
        chunks.append(bytes(result["pcm"]))
        seq = int(result["seq"])
    return chunks


def _isolated_patches(root: Path) -> list:
    return [
        mock.patch.object(clones, "CLONES_DIR", root / "voices" / "qwen" / "clones"),
        mock.patch.object(clones, "CLONES_FILE", root / "voices" / "qwen" / "clones.json"),
        mock.patch.object(designs, "DESIGNS_FILE", root / "voices" / "qwen" / "designs.json"),
        mock.patch.object(pronunciation, "PRONUNCIATION_FILE", root / "voices" / "pronunciation.json"),
        mock.patch.object(settings_mod, "SETTINGS_FILE", root / "config" / "settings.json"),
        mock.patch.object(playback_mod, "LOGS_DIR", root / "logs"),
        mock.patch.object(playback_mod, "METRICS_FILE", root / "logs" / "metrics.jsonl"),
        mock.patch("core.paths.CACHE_DIR", root / "cache"),
        mock.patch.object(chapter_store_mod, "CACHE_DIR", root / "cache"),
        mock.patch("web.service.create_engine", side_effect=lambda model: _RecordingEngine(model)),
        mock.patch("core.playback.create_engine", side_effect=lambda model: _RecordingEngine(model)),
    ]


def _post_json(base: str, token: str, path: str, body: dict):
    request = urllib.request.Request(
        base + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"X-App-Token": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _get_json(base: str, token: str, path: str):
    request = urllib.request.Request(base + path, headers={"X-App-Token": token})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


class TemperatureLimitSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "settings.json"

    def test_constants_and_defaults(self) -> None:
        self.assertEqual(DEFAULT_TEMPERATURE_LIMIT, 87.0)
        self.assertEqual(RESUME_MARGIN, 20.0)
        self.assertEqual(DEFAULT_POLL_INTERVAL, 2.0)
        self.assertEqual(DEFAULT_STABLE_SECONDS, 30.0)
        self.assertEqual(Settings(self.path).get("temperature_limit"), 87.0)

    def test_validation_accepts_range_and_rejects_invalid(self) -> None:
        for value, expected in ((30, 30.0), (75, 75.0), ("87.5", 87.5), (110, 110.0)):
            self.assertEqual(validate_temperature_limit(value), expected)
        for bad in (29.9, 110.1, 0, -5, True, False, None, "", "heiß", "nan", float("nan"),
                    float("inf"), [75], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_temperature_limit(bad)

    def test_persist_and_reload(self) -> None:
        settings = Settings(self.path)
        settings.set("temperature_limit", 75)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["temperature_limit"], 75.0)
        self.assertEqual(Settings(self.path).get("temperature_limit"), 75.0)

    def test_invalid_stored_value_falls_back_to_default(self) -> None:
        for bad in (20, 200, "heiß", True, None, float("nan")):
            with self.subTest(bad=bad):
                self.path.write_text(json.dumps({"temperature_limit": bad}), encoding="utf-8")
                self.assertEqual(Settings(self.path).get("temperature_limit"), 87.0)

    def test_set_rejects_invalid_and_keeps_previous_value(self) -> None:
        settings = Settings(self.path)
        settings.set("temperature_limit", 75)
        with self.assertRaises(ValueError):
            settings.set("temperature_limit", 200)
        self.assertEqual(settings.get("temperature_limit"), 75.0)

    def test_thermal_monitoring_default_persist_and_validation(self) -> None:
        self.assertIs(Settings(self.path).get("thermal_monitoring"), True)
        settings = Settings(self.path)
        settings.set("thermal_monitoring", False)
        self.assertIs(settings.get("thermal_monitoring"), False)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIs(saved["thermal_monitoring"], False)
        self.assertIs(Settings(self.path).get("thermal_monitoring"), False)
        settings.set("thermal_monitoring", True)
        self.assertIs(Settings(self.path).get("thermal_monitoring"), True)
        for bad in ("false", "true", 0, 1, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    settings.set("thermal_monitoring", bad)
                self.assertIs(settings.get("thermal_monitoring"), True)
        for bad in ("false", 0, 1, None, [], {}):
            with self.subTest(stored=bad):
                self.path.write_text(json.dumps({"thermal_monitoring": bad}), encoding="utf-8")
                self.assertIs(Settings(self.path).get("thermal_monitoring"), True)


class SensorProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        thermal._CPU_RETRY_AFTER = 0.0
        thermal._GPU_RETRY_AFTER = 0.0
        self.addCleanup(setattr, thermal, "_CPU_RETRY_AFTER", 0.0)
        self.addCleanup(setattr, thermal, "_GPU_RETRY_AFTER", 0.0)

    def test_parse_nvidia_lines_reports_missing_as_none(self) -> None:
        output = "0, 44\n1, [N/A]\nkaputt, 50\n2, 55.5\n0, 99\n"
        self.assertEqual(parse_nvidia_temperature_output(output), {"0": 44.0, "1": None, "2": 55.5})
        self.assertEqual(parse_nvidia_temperature_output(""), {})

    def test_parse_lhm_gpu_output(self) -> None:
        self.assertEqual(parse_lhm_gpu_output("[55.5, null, 60]"), {"0": 55.5, "1": None, "2": 60.0})
        self.assertEqual(parse_lhm_gpu_output("62"), {"0": 62.0})
        self.assertEqual(parse_lhm_gpu_output("kein json"), {})

    def test_out_of_range_values_become_none(self) -> None:
        self.assertEqual(parse_nvidia_temperature_output("0, 999\n1, -50\n"), {"0": None, "1": None})
        self.assertEqual(parse_lhm_gpu_output("[999]"), {"0": None})

    def test_nvidia_reader_uses_nvidia_smi_output(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="0, 44\n1, 51\n", stderr="")
        with mock.patch.object(thermal.subprocess, "run", return_value=completed) as run:
            self.assertEqual(thermal.read_gpu_temperatures(), {"0": 44.0, "1": 51.0})
        self.assertIn("nvidia-smi", run.call_args.args[0][0])

    def test_nvidia_failure_falls_back_to_lhm(self) -> None:
        with mock.patch.object(thermal.subprocess, "run", side_effect=FileNotFoundError()), \
                mock.patch.object(thermal, "_read_lhm_gpu_temperatures", return_value={"0": 52.0}) as lhm:
            self.assertEqual(thermal.read_gpu_temperatures(), {"0": 52.0})
        lhm.assert_called_once()

    def test_gpu_reader_returns_empty_when_no_provider(self) -> None:
        with mock.patch.object(thermal.subprocess, "run", side_effect=FileNotFoundError()), \
                mock.patch.object(thermal, "_read_lhm_gpu_temperatures", return_value={}):
            self.assertEqual(thermal.read_gpu_temperatures(), {})

    def test_cpu_reader_parses_powershell_output_and_backs_off(self) -> None:
        with mock.patch.object(thermal, "_powershell", return_value="45.5") as query:
            self.assertEqual(thermal.read_cpu_temperature(), 45.5)
            self.assertEqual(thermal.read_cpu_temperature(), 45.5)
        self.assertEqual(query.call_count, 2)

        thermal._CPU_RETRY_AFTER = 0.0
        with mock.patch.object(thermal, "_powershell", return_value=None) as query:
            self.assertIsNone(thermal.read_cpu_temperature())
            self.assertIsNone(thermal.read_cpu_temperature())
        self.assertEqual(query.call_count, 1, "fehlender Sensor wird nicht alle 2 s neu abgefragt")

        thermal._CPU_RETRY_AFTER = 0.0
        with mock.patch.object(thermal, "_powershell", return_value="999"):
            self.assertIsNone(thermal.read_cpu_temperature())


class ThermalMonitorStateTests(unittest.TestCase):
    def _make(self, **kwargs):
        clock = kwargs.pop("clock", FakeClock())
        monitor, state = _sensor_monitor(clock=clock, **kwargs)
        return monitor, state, clock

    def test_default_thresholds_and_snapshot_shape(self) -> None:
        monitor, state, _clock = self._make(gpus={"0": 40.0})
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertEqual(set(snapshot), {"cpu", "gpus", "state", "reason", "limit"})
        self.assertEqual(snapshot["cpu"], 45.0)
        self.assertEqual(snapshot["gpus"], {"0": 40.0})
        self.assertEqual(snapshot["state"], "ok")
        self.assertEqual(snapshot["reason"], "")
        self.assertEqual(snapshot["limit"], 87.0)
        self.assertEqual(monitor.resume_limit, 67.0)
        monitor.checkpoint(gpu_ids=())  # ready: returns immediately

    def test_86_ok_87_and_88_pause_then_cooldown_hysteresis(self) -> None:
        monitor, state, clock = self._make()
        for temp in (86.0,):
            state["cpu"] = temp
            monitor.poll_once()
            self.assertEqual(monitor.snapshot()["state"], "ok", temp)
            monitor.checkpoint()
        for temp in (87.0, 88.0):
            state["cpu"] = temp
            monitor.poll_once()
            snapshot = monitor.snapshot()
            self.assertEqual(snapshot["state"], "paused", temp)
            self.assertIn("CPU", snapshot["reason"])
            self.assertIn("≥ 87 °C", snapshot["reason"])
            with self.assertRaises(ThermalCancelled):
                monitor.checkpoint(cancelled=lambda: True)
        # Cool down to resume limit 67; stable time must be continuous 30 s.
        state["cpu"] = 67.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "cooling")
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)
        clock.advance(15.0)
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["state"], "cooling")
        self.assertIn("15/30 s", snapshot["reason"])
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)
        clock.advance(15.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.checkpoint()

    def test_cooling_above_resume_limit_resets_stability_timer(self) -> None:
        monitor, state, clock = self._make()
        state["cpu"] = 90.0
        monitor.poll_once()
        state["cpu"] = 60.0
        monitor.poll_once()
        clock.advance(20.0)
        monitor.poll_once()
        state["cpu"] = 68.0  # above 67 -> timer resets
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "cooling")
        self.assertIn("> 67 °C", monitor.snapshot()["reason"])
        state["cpu"] = 60.0
        monitor.poll_once()
        clock.advance(29.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "cooling")
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)
        clock.advance(1.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")

    def test_custom_limit_75_and_resume_55(self) -> None:
        monitor, state, clock = self._make(limit=75.0)
        self.assertEqual(monitor.resume_limit, 55.0)
        state["cpu"] = 74.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        state["cpu"] = 75.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "paused")
        state["cpu"] = 56.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "cooling")
        state["cpu"] = 55.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")

    def test_limit_change_restarts_cooldown_and_applies_immediately(self) -> None:
        monitor, state, clock = self._make()
        state["cpu"] = 88.0
        monitor.poll_once()
        state["cpu"] = 58.0
        monitor.poll_once()
        clock.advance(20.0)
        monitor.poll_once()
        monitor.set_limit(80.0)  # resume limit 60; cooldown restarts
        self.assertEqual(monitor.resume_limit, 60.0)
        clock.advance(20.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "cooling")
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)
        clock.advance(10.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")

        # A lower limit applies on the next evaluation even while running.
        state["cpu"] = 79.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.set_limit(75.0)
        self.assertEqual(monitor.snapshot()["state"], "paused")
        with self.assertRaises(ValueError):
            monitor.set_limit(200.0)
        self.assertEqual(monitor.limit, 75.0)

    def test_multiple_gpus_lock_shared_and_require_all_cooled(self) -> None:
        monitor, state, clock = self._make(gpus={"0": 50.0, "1": 60.0})
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["gpus"], {"0": 50.0, "1": 60.0})
        state["gpus"] = {"0": 50.0, "1": 88.0}
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["state"], "paused")
        self.assertIn("GPU 1", snapshot["reason"])
        # Shared lock blocks CPU-only and single-GPU checkpoints alike.
        for gpu_ids in ((), ("0",), ("0", "1")):
            with self.assertRaises(ThermalCancelled):
                monitor.checkpoint(gpu_ids=gpu_ids, cancelled=lambda: True)
        state["gpus"] = {"0": 88.0, "1": 50.0}
        monitor.poll_once()
        self.assertIn("GPU 0", monitor.snapshot()["reason"])
        state["gpus"] = {"0": 60.0, "1": 50.0}
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.checkpoint(gpu_ids=("0", "1"))

    def test_missing_sensors_never_zero_and_block_only_required_sources(self) -> None:
        # The CPU sensor is optional: without any sensor, CPU-only work may start;
        # GPU work still requires a reading for its involved GPU.
        monitor, state, _clock = self._make(cpu=None, gpus={})
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertIsNone(snapshot["cpu"])
        self.assertEqual(snapshot["gpus"], {})
        self.assertEqual(snapshot["state"], "ok")
        monitor.checkpoint()
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)

        state["cpu"] = 50.0
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.checkpoint()
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)

        state["gpus"] = {"0": None}
        state["cpu"] = None
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertIsNone(snapshot["cpu"])
        self.assertEqual(snapshot["gpus"], {"0": None})
        self.assertEqual(snapshot["state"], "sensor_error")
        self.assertIn("GPU-Sensor 0", snapshot["reason"])
        # CPU-only work is not blocked by an uninvolved GPU without sensor.
        monitor.checkpoint(gpu_ids=())
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)

        state["gpus"] = {"0": 55.0}
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.checkpoint(gpu_ids=("0",))

    def test_stale_readings_become_missing_not_zero(self) -> None:
        monitor, state, clock = self._make(gpus={"0": 55.0}, stale=10.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        clock.advance(11.0)
        snapshot = monitor.snapshot()
        self.assertIsNone(snapshot["cpu"])
        self.assertEqual(snapshot["gpus"], {"0": None})
        self.assertEqual(snapshot["state"], "sensor_error")
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)

    def test_cooling_not_measurable_while_locked(self) -> None:
        monitor, state, clock = self._make()
        state["cpu"] = 90.0
        monitor.poll_once()
        state["cpu"] = None
        monitor.poll_once()
        snapshot = monitor.snapshot()
        self.assertEqual(snapshot["state"], "sensor_error")
        self.assertIn("Abkühlung nicht messbar", snapshot["reason"])
        with self.assertRaises(ThermalCancelled):
            monitor.checkpoint(cancelled=lambda: True)
        state["cpu"] = 50.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")


class ThermalMonitoringDisabledTests(unittest.TestCase):
    def _monitor(self, *, enabled=True, start=False, cpu=45.0, gpus=None, clock=None):
        state = {"cpu": cpu, "gpus": dict(gpus if gpus is not None else {"0": 50.0})}
        calls = {"cpu": 0, "gpu": 0}

        def read_cpu():
            calls["cpu"] += 1
            return state["cpu"]

        def read_gpus():
            calls["gpu"] += 1
            return dict(state["gpus"])

        monitor = ThermalMonitor(
            limit=87.0, poll_interval=0.02, stable_seconds=30.0, stale_seconds=10.0,
            cpu_reader=read_cpu, gpu_reader=read_gpus, clock=clock or FakeClock(),
            start=start, enabled=enabled,
        )
        return monitor, state, calls

    def test_disabled_constructor_stops_polling_and_checkpoint(self) -> None:
        monitor, state, calls = self._monitor(enabled=False, start=True)
        try:
            time.sleep(0.1)
            self.assertFalse(monitor.enabled)
            self.assertIsNone(monitor._thread)
            monitor.poll_once()
            time.sleep(0.1)
            self.assertEqual(calls, {"cpu": 0, "gpu": 0})
            self.assertEqual(monitor.snapshot(), {
                "cpu": None, "gpus": {}, "state": "disabled",
                "reason": "Temperaturüberwachung deaktiviert", "limit": 87.0,
            })
            started = time.monotonic()
            monitor.checkpoint(gpu_ids=("0",))
            self.assertLess(time.monotonic() - started, 0.2)
            with self.assertRaises(ThermalCancelled):
                monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)
            # Missing GPU/CPU sensors cannot block or report sensor errors while disabled.
            state["cpu"] = None
            state["gpus"] = {"0": None}
            monitor.checkpoint(gpu_ids=("0",))
            self.assertEqual(monitor.snapshot()["state"], "disabled")
        finally:
            monitor.shutdown()
        self.assertIsNone(monitor._thread)

    def test_set_enabled_rejects_non_bool(self) -> None:
        monitor, _state, _calls = self._monitor()
        for bad in ("false", "true", 0, 1, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    monitor.set_enabled(bad)
        self.assertTrue(monitor.enabled)

    def test_disable_stops_running_polling_and_releases_waiting_checkpoint(self) -> None:
        clock = FakeClock()
        monitor, state, calls = self._monitor(start=True, cpu=90.0, clock=clock)
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and monitor.snapshot()["state"] != "paused":
                time.sleep(0.01)
            self.assertEqual(monitor.snapshot()["state"], "paused")
            outcome: dict = {}

            def worker() -> None:
                monitor.checkpoint(gpu_ids=("0",))
                outcome["done"] = True

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            time.sleep(0.1)
            self.assertNotIn("done", outcome)
            self.assertFalse(monitor.set_enabled(False))
            thread.join(timeout=2.0)
            self.assertTrue(outcome.get("done"), "Checkpoint muss beim Deaktivieren freigegeben werden")
            time.sleep(0.1)
            calls_after_disable = dict(calls)
            time.sleep(0.15)
            self.assertEqual(calls, calls_after_disable, "deaktiviert darf kein Sensor mehr gelesen werden")
            self.assertEqual(monitor.snapshot()["state"], "disabled")
            self.assertEqual(monitor.snapshot()["cpu"], None)
            self.assertEqual(monitor.snapshot()["gpus"], {})
            state["cpu"] = None
            state["gpus"] = {"0": None}
            monitor.checkpoint(gpu_ids=("0",))
            self.assertEqual(monitor.snapshot()["state"], "disabled")
        finally:
            monitor.shutdown()
        self.assertIsNone(monitor._thread)

    def test_reenable_resets_lock_and_waits_for_fresh_readings(self) -> None:
        clock = FakeClock()
        monitor, state, calls = self._monitor(start=False, cpu=90.0, clock=clock)
        try:
            monitor.poll_once()
            self.assertEqual(monitor.snapshot()["state"], "paused")
            monitor.set_enabled(False)
            state["cpu"] = 50.0
            calls_before = dict(calls)
            self.assertTrue(monitor.set_enabled(True))
            self.assertEqual(calls, calls_before, "Reaktivieren darf nicht selbst Sensoren lesen")
            snapshot = monitor.snapshot()
            self.assertIsNone(snapshot["cpu"])
            self.assertEqual(snapshot["gpus"], {})
            self.assertNotEqual(snapshot["state"], "ok")
            with self.assertRaises(ThermalCancelled):
                monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)
            monitor.poll_once()
            self.assertEqual(monitor.snapshot()["state"], "ok")
            self.assertEqual(monitor.snapshot()["cpu"], 50.0)
            monitor.checkpoint(gpu_ids=("0",))
        finally:
            monitor.shutdown()

    def test_reenable_with_hot_fresh_reading_locks_again(self) -> None:
        clock = FakeClock()
        monitor, state, _calls = self._monitor(start=False, cpu=45.0, clock=clock)
        try:
            monitor.poll_once()
            self.assertEqual(monitor.snapshot()["state"], "ok")
            monitor.set_enabled(False)
            state["cpu"] = 91.0
            monitor.set_enabled(True)
            monitor.poll_once()
            self.assertEqual(monitor.snapshot()["state"], "paused")
            with self.assertRaises(ThermalCancelled):
                monitor.checkpoint(gpu_ids=("0",), cancelled=lambda: True)
        finally:
            monitor.shutdown()

    def test_shutdown_works_while_disabled(self) -> None:
        monitor, _state, _calls = self._monitor(start=True)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and monitor.snapshot()["state"] != "ok":
            time.sleep(0.01)
        self.assertEqual(monitor.snapshot()["state"], "ok")
        monitor.set_enabled(False)
        monitor.shutdown()
        self.assertIsNone(monitor._thread)
        monitor.shutdown()


class ThermalCheckpointThreadTests(unittest.TestCase):
    def test_waiting_checkpoint_can_be_cancelled(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=90.0, clock=clock)
        monitor.poll_once()
        cancel_flag = threading.Event()
        outcome: dict = {}

        def worker() -> None:
            try:
                monitor.checkpoint(cancelled=cancel_flag.is_set)
                outcome["result"] = "ready"
            except BaseException as exc:  # noqa: BLE001
                outcome["result"] = type(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.15)
        self.assertTrue(thread.is_alive(), "Checkpoint muss bei aktiver Sperre warten")
        cancel_flag.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertIs(outcome.get("result"), ThermalCancelled)

    def test_waiting_checkpoint_wakes_after_cooldown(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=88.0, clock=clock)
        monitor.poll_once()
        outcome: dict = {}

        def worker() -> None:
            monitor.checkpoint()
            outcome["done"] = True

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.1)
        self.assertNotIn("done", outcome)
        state["cpu"] = 60.0
        clock.advance(1.0)
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        thread.join(timeout=2.0)
        self.assertTrue(outcome.get("done"))
        self.assertEqual(monitor.snapshot()["state"], "ok")

    def test_shared_lock_blocks_concurrent_checkpoints(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=91.0, clock=clock)
        monitor.poll_once()
        finished: list[int] = []
        threads = [
            threading.Thread(target=lambda: (monitor.checkpoint(), finished.append(1)), daemon=True)
            for _ in range(3)
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.15)
        self.assertEqual(finished, [])
        state["cpu"] = 50.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        for thread in threads:
            thread.join(timeout=2.0)
        self.assertEqual(len(finished), 3)

    def test_background_thread_polls_and_shutdown_stops_it(self) -> None:
        readings = {"cpu": 50.0}
        monitor = ThermalMonitor(
            limit=87.0, poll_interval=0.02, stable_seconds=0.0, stale_seconds=5.0,
            cpu_reader=lambda: readings["cpu"], gpu_reader=lambda: {}, start=True,
        )
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and monitor.snapshot()["cpu"] != 50.0:
                time.sleep(0.01)
            self.assertEqual(monitor.snapshot()["cpu"], 50.0)
            readings["cpu"] = 90.0
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and monitor.snapshot()["state"] != "paused":
                time.sleep(0.01)
            self.assertEqual(monitor.snapshot()["state"], "paused")
        finally:
            monitor.shutdown()
        self.assertIsNone(monitor._thread)


class PlaybackThermalGateTests(unittest.TestCase):
    MODEL = {
        "id": "fake", "name": "Fake", "engine": "fake", "languages": ["de"],
        "playback_buffer_seconds": 5.0,
        "segmentation": {"max_chars": 220, "first_max_chars": 140},
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        _RecordingEngine.total_loads = 0
        _RecordingEngine.unloads = 0
        _RecordingEngine.all_texts = []
        _RecordingEngine.after_segment = None
        _RecordingEngine.chunk_count = 1
        self.events: dict = {}
        self._patches = [
            mock.patch("core.playback.create_engine", side_effect=lambda model: _RecordingEngine(model)),
            mock.patch.object(playback_mod, "LOGS_DIR", root / "logs"),
            mock.patch.object(playback_mod, "METRICS_FILE", root / "logs" / "metrics.jsonl"),
            mock.patch("core.paths.CACHE_DIR", root / "cache"),
            mock.patch.object(chapter_store_mod, "CACHE_DIR", root / "cache"),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])

    def _controller(self, thermal_monitor: ThermalMonitor) -> PlaybackController:
        callbacks = PlaybackCallbacks(
            on_state=lambda state: self.events.setdefault("states", []).append(state),
            on_error=lambda message: self.events.setdefault("errors", []).append(message),
            on_status=lambda message: self.events.setdefault("status", []).append(message),
            on_metrics=lambda metrics: self.events.setdefault("metrics", []).append(metrics),
        )
        controller = PlaybackController([dict(self.MODEL)], callbacks, thermal=thermal_monitor)
        self.addCleanup(controller.shutdown)
        return controller

    def _wait_for(self, predicate, timeout: float = 5.0, message: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"timeout waiting for {message}")

    def test_model_load_waits_for_thermal_lock(self) -> None:
        clock = FakeClock()
        monitor, state, = _sensor_monitor(cpu=90.0, clock=clock)
        monitor.poll_once()
        controller = self._controller(monitor)
        controller.preload("fake")
        time.sleep(0.15)
        self.assertEqual(_RecordingEngine.total_loads, 0, "Modellinitialisierung darf gesperrt sein")
        self.assertIsNone(controller.loaded_model_id())
        self.assertEqual(monitor.snapshot()["state"], "paused")
        state["cpu"] = 50.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self._wait_for(lambda: controller.loaded_model_id() == "fake", message="model load after cooldown")
        self.assertEqual(_RecordingEngine.total_loads, 1)

    def test_speak_pauses_between_segments_without_loss_or_duplicates(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=45.0, clock=clock)
        monitor.poll_once()

        def after_first_segment(text: str, _engine) -> None:
            if text == "Erster Satz.":
                state["cpu"] = 88.0
                monitor.poll_once()

        _RecordingEngine.after_segment = after_first_segment
        controller = self._controller(monitor)
        utterance_id = "u-thermal"
        controller.speak("fake", "Erster Satz. Zweiter Satz. Dritter Satz.", "fake:de", 1.0,
                         utterance_id=utterance_id)
        chunks: list[bytes] = []
        consumer = threading.Thread(
            target=lambda: chunks.extend(_consume_feed(controller, utterance_id, timeout=6.0)),
            daemon=True,
        )
        consumer.start()
        self._wait_for(lambda: monitor.snapshot()["state"] == "paused", message="thermal pause")
        self.assertEqual(_RecordingEngine.all_texts, ["Erster Satz."])
        self.assertFalse(self.events.get("metrics"), "Wiedergabe darf nicht abgeschlossen sein")
        # Cooldown: 30 stable seconds at <= 67 °C.
        state["cpu"] = 60.0
        monitor.poll_once()
        clock.advance(29.0)
        monitor.poll_once()
        time.sleep(0.1)
        self.assertEqual(_RecordingEngine.all_texts, ["Erster Satz."])
        clock.advance(1.0)
        monitor.poll_once()
        self._wait_for(lambda: len(_RecordingEngine.all_texts) == 3, message="remaining segments")
        self._wait_for(lambda: controller.state() == "idle" and self.events.get("metrics"),
                       message="utterance finish")
        consumer.join(timeout=2.0)
        self.assertEqual(self.events.get("errors", []), [])
        self.assertEqual(
            _RecordingEngine.all_texts,
            ["Erster Satz.", "Zweiter Satz.", "Dritter Satz."],
        )
        self.assertTrue(chunks)
        self.assertFalse(self.events["metrics"][-1]["cancelled"])

    def test_stop_while_thermally_paused_cancels_cleanly(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=90.0, clock=clock)
        monitor.poll_once()
        controller = self._controller(monitor)
        utterance_id = "u-cancel-thermal"
        controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id=utterance_id)
        time.sleep(0.15)
        self.assertEqual(_RecordingEngine.total_loads, 0)
        controller.stop()
        self._wait_for(
            lambda: controller.state() == "idle" and "Wiedergabe gestoppt." in self.events.get("status", []),
            message="cancelled utterance stop",
        )
        self.assertEqual(self.events.get("errors", []), [])
        self.assertEqual(_RecordingEngine.total_loads, 0)

    def test_prepare_waits_for_thermal_lock_and_cancels_cleanly(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=90.0, clock=clock)
        monitor.poll_once()
        controller = self._controller(monitor)
        chapter_id = controller.prepare(
            OWNER, 0, "fake", "Hallo Welt.", "fake:de", speed=1.0,
        )
        time.sleep(0.15)
        self.assertEqual(_RecordingEngine.total_loads, 0)
        self.assertEqual(_RecordingEngine.all_texts, [])
        chapters = controller.chapters.list(OWNER)
        self.assertTrue(any(item["chapter_id"] == chapter_id for item in chapters))
        controller.cancel_chapter(OWNER, chapter_id)
        self._wait_for(
            lambda: next(
                (item.get("state") for item in controller.chapters.list(OWNER)
                 if item["chapter_id"] == chapter_id), None,
            ) == "cancelled",
            message="chapter cancelled",
        )
        self.assertEqual(_RecordingEngine.total_loads, 0)

    def test_manual_pause_is_not_bypassed_by_thermal_resume(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=45.0, clock=clock)
        monitor.poll_once()

        def after_first_segment(text: str, _engine) -> None:
            if text == "Erster Satz.":
                state["cpu"] = 88.0
                monitor.poll_once()

        _RecordingEngine.after_segment = after_first_segment
        controller = self._controller(monitor)
        utterance_id = "u-manual-pause"
        controller.speak("fake", "Erster Satz. Zweiter Satz.", "fake:de", 1.0,
                         utterance_id=utterance_id)
        consumer = threading.Thread(
            target=lambda: _consume_feed(controller, utterance_id, timeout=6.0), daemon=True,
        )
        consumer.start()
        self._wait_for(lambda: monitor.snapshot()["state"] == "paused", message="thermal pause")
        controller.pause()
        state["cpu"] = 60.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "ok")
        time.sleep(0.15)
        self.assertEqual(_RecordingEngine.all_texts, ["Erster Satz."],
                         "manuelle Pause bleibt nach Abkühlung aktiv")
        controller.resume()
        self._wait_for(lambda: len(_RecordingEngine.all_texts) == 2, message="second segment after resume")
        self._wait_for(lambda: controller.state() == "idle" and self.events.get("metrics"),
                       message="utterance finish after manual resume")
        consumer.join(timeout=2.0)
        self.assertEqual(self.events.get("errors", []), [])

    def test_model_gpu_ids_for_involved_engines(self) -> None:
        self.assertEqual(playback_mod._model_gpu_ids({"engine": "qwen"}), ("0",))
        self.assertEqual(playback_mod._model_gpu_ids({"engine": "piper"}), ())
        with mock.patch.dict(os.environ, {"REALTTS_OMNIVOICE_BACKEND": "cpu"}):
            self.assertEqual(playback_mod._model_gpu_ids({"engine": "omnivoice"}), ())
        with mock.patch.dict(os.environ, {"REALTTS_OMNIVOICE_BACKEND": ""}):
            self.assertEqual(playback_mod._model_gpu_ids({"engine": "omnivoice"}), ("0",))

    def test_qwen_load_requires_gpu_sensor(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=45.0, gpus={"0": None}, clock=clock)
        monitor.poll_once()
        self.assertEqual(monitor.snapshot()["state"], "sensor_error")
        qwen_model = {
            "id": "qwen", "name": "Qwen", "engine": "qwen", "languages": ["de"],
            "playback_buffer_seconds": 5.0,
            "segmentation": {"max_chars": 220, "first_max_chars": 140},
        }
        controller = PlaybackController([qwen_model], PlaybackCallbacks(), thermal=monitor)
        self.addCleanup(controller.shutdown)
        controller.preload("qwen")
        time.sleep(0.15)
        self.assertEqual(_RecordingEngine.total_loads, 0,
                         "GPU-Engine darf ohne GPU-Sensor nicht laden")
        state["gpus"] = {"0": 50.0}
        monitor.poll_once()
        self._wait_for(lambda: controller.loaded_model_id() == "qwen", message="qwen load with sensor")
        self.assertEqual(_RecordingEngine.total_loads, 1)

    def test_disabled_monitor_does_not_block_qwen_with_missing_gpu_sensor(self) -> None:
        monitor, _state, _calls = ThermalMonitoringDisabledTests()._monitor(
            enabled=False, start=True, cpu=None, gpus={"0": None},
        )
        self.addCleanup(monitor.shutdown)
        qwen_model = {
            "id": "qwen", "name": "Qwen", "engine": "qwen", "languages": ["de"],
            "playback_buffer_seconds": 5.0,
            "segmentation": {"max_chars": 220, "first_max_chars": 140},
        }
        controller = PlaybackController([qwen_model], PlaybackCallbacks(), thermal=monitor)
        self.addCleanup(controller.shutdown)
        controller.preload("qwen")
        self._wait_for(lambda: controller.loaded_model_id() == "qwen", message="qwen load while disabled")
        self.assertEqual(_RecordingEngine.total_loads, 1)
        self.assertEqual(monitor.snapshot()["state"], "disabled")

    def test_prepare_resumes_after_cooldown(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=45.0, clock=clock)
        monitor.poll_once()

        def after_first_segment(text: str, _engine) -> None:
            if not state.get("triggered") and _RecordingEngine.all_texts:
                state["triggered"] = True
                state["cpu"] = 89.0
                monitor.poll_once()

        _RecordingEngine.after_segment = after_first_segment
        controller = self._controller(monitor)
        chapter_id = controller.prepare(
            OWNER, 0, "fake", "Erster Absatz.\n\nZweiter Absatz.", "fake:de", speed=1.0,
        )
        self._wait_for(lambda: monitor.snapshot()["state"] == "paused", message="prepare thermal pause")
        self.assertEqual(_RecordingEngine.all_texts, ["Erster Absatz."])
        state["cpu"] = 60.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        self._wait_for(
            lambda: next(
                (item.get("state") for item in controller.chapters.list(OWNER)
                 if item["chapter_id"] == chapter_id), None,
            ) == "ready",
            timeout=8.0,
            message="chapter ready after cooldown",
        )
        self.assertEqual(_RecordingEngine.all_texts, ["Erster Absatz.", "Zweiter Absatz."])


class TaskThermalGateTests(unittest.TestCase):
    def test_download_and_verify_wait_for_thermal_lock(self) -> None:
        clock = FakeClock()
        monitor, state = _sensor_monitor(cpu=90.0, clock=clock)
        monitor.poll_once()
        events: dict = {}
        calls: list[str] = []

        class FakeManager:
            def download(self, model_id, progress=None, cancel=None):
                calls.append("download")

            def verify(self, model_id, cancel=None):
                calls.append("verify")
                return True, ["ok"]

        callbacks = TaskCallbacks(
            on_download_finished=lambda model_id: events.setdefault("download_done", []).append(model_id),
            on_verify_finished=lambda model_id, ok, messages: events.setdefault(
                "verify_done", []).append((model_id, ok)),
        )
        controller = TaskController(FakeManager(), callbacks, thermal=monitor)
        self.assertTrue(controller.start_verify("m1"))
        time.sleep(0.15)
        self.assertEqual(calls, [])
        state["cpu"] = 50.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not events.get("verify_done"):
            time.sleep(0.01)
        self.assertEqual(calls, ["verify"])
        self.assertEqual(events.get("verify_done"), [("m1", True)])

        state["cpu"] = 91.0
        monitor.poll_once()
        self.assertTrue(controller.start_download("m1"))
        time.sleep(0.15)
        self.assertEqual(calls, ["verify"])
        state["cpu"] = 50.0
        monitor.poll_once()
        clock.advance(30.0)
        monitor.poll_once()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not events.get("download_done"):
            time.sleep(0.01)
        self.assertEqual(calls, ["verify", "download"])


class TaskThermalDisabledTests(unittest.TestCase):
    def test_disabled_monitor_never_blocks_download_or_verify(self) -> None:
        monitor, _state, _calls = ThermalMonitoringDisabledTests()._monitor(
            enabled=False, start=True, cpu=None, gpus={"0": None},
        )
        self.addCleanup(monitor.shutdown)
        events: dict = {}
        calls: list[str] = []

        class FakeManager:
            def download(self, model_id, progress=None, cancel=None):
                calls.append("download")

            def verify(self, model_id, cancel=None):
                calls.append("verify")
                return True, ["ok"]

        callbacks = TaskCallbacks(
            on_download_finished=lambda model_id: events.setdefault("download_done", []).append(model_id),
            on_verify_finished=lambda model_id, ok, messages: events.setdefault(
                "verify_done", []).append((model_id, ok)),
        )
        controller = TaskController(FakeManager(), callbacks, thermal=monitor)
        self.assertTrue(controller.start_verify("m1"))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not events.get("verify_done"):
            time.sleep(0.01)
        self.assertEqual(calls, ["verify"])
        self.assertEqual(events.get("verify_done"), [("m1", True)])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and controller.running_kind() is not None:
            time.sleep(0.01)
        self.assertTrue(controller.start_download("m1"))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not events.get("download_done"):
            time.sleep(0.01)
        self.assertEqual(calls, ["verify", "download"])
        self.assertEqual(monitor.snapshot()["state"], "disabled")


class AppServiceThermalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _RecordingEngine.total_loads = 0
        _RecordingEngine.unloads = 0
        _RecordingEngine.all_texts = []
        _RecordingEngine.after_segment = None
        _RecordingEngine.chunk_count = 1
        self.sensors = {"cpu": 45.0, "gpus": {"0": 40.0}}
        self.cpu_reader = mock.Mock(side_effect=lambda: self.sensors["cpu"])
        self.gpu_reader = mock.Mock(side_effect=lambda: dict(self.sensors["gpus"]))
        self._patches = _isolated_patches(self.root) + [
            mock.patch("web.service.detect_gpu",
                       return_value=GpuInfo(True, name="Fake GPU", driver="1", memory_mb=1024)),
            mock.patch("core.thermal.read_cpu_temperature", new=self.cpu_reader),
            mock.patch("core.thermal.read_gpu_temperatures", new=self.gpu_reader),
        ]
        original_status = ModelManager.status

        def fake_status(manager, model_id: str) -> dict:
            result = dict(original_status(manager, model_id))
            if model_id == MODEL_ID:
                result.update(installed=True, have=result["total"],
                              complete_files=result["file_count"], part_files=0)
            return result

        self._patches.append(mock.patch.object(ModelManager, "status", fake_status))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.services: list[AppService] = []
        self.addCleanup(self._shutdown_services)

    def _shutdown_services(self) -> None:
        for service in reversed(self.services):
            try:
                service.shutdown()
            except Exception:  # noqa: BLE001
                pass

    def _service(self) -> AppService:
        service = AppService()
        self.services.append(service)
        service.active_model_id = MODEL_ID
        service.settings.set("active_model", MODEL_ID, save=False)
        return service

    def _poll_until(self, predicate, timeout: float = 4.0, message: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"timeout waiting for {message}")

    def test_snapshot_contains_thermal_and_settings_limit(self) -> None:
        service = self._service()
        self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok",
                         message="thermal ok")
        snapshot = service.snapshot()
        self.assertEqual(
            set(snapshot["thermal"]), {"cpu", "gpus", "state", "reason", "limit"},
        )
        self.assertEqual(snapshot["thermal"]["cpu"], 45.0)
        self.assertEqual(snapshot["thermal"]["gpus"], {"0": 40.0})
        self.assertEqual(snapshot["thermal"]["limit"], 87.0)
        self.assertEqual(snapshot["settings"]["temperature_limit"], 87.0)

    def test_settings_route_persists_limit_rejects_invalid_and_restores(self) -> None:
        service = self._service()
        server = create_server(service, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            status, payload = _post_json(base, server.token, "/api/settings",
                                         {"temperature_limit": 75, "volume": 0.6, "speed": 1.2})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["settings"]["temperature_limit"], 75.0)
            self.assertAlmostEqual(payload["settings"]["volume"], 0.6)
            self.assertEqual(service.thermal.limit, 75.0)
            self.assertEqual(service.thermal.resume_limit, 55.0)
            for bad in (20, 200, "heiß", True, "nan"):
                status, payload = _post_json(base, server.token, "/api/settings",
                                             {"temperature_limit": bad, "volume": 0.2})
                self.assertEqual(status, 400, (bad, payload))
                self.assertEqual(service.thermal.limit, 75.0)
                self.assertAlmostEqual(float(service.settings.get("volume")), 0.6)
            _status, state = _get_json(base, server.token, "/api/state")
            self.assertEqual(state["thermal"]["limit"], 75.0)
            self.assertEqual(state["settings"]["temperature_limit"], 75.0)
            saved = json.loads((self.root / "config" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["temperature_limit"], 75.0)
            # Reset to the default threshold works through the same route.
            status, payload = _post_json(base, server.token, "/api/settings",
                                         {"temperature_limit": 87})
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["settings"]["temperature_limit"], 87.0)
            self.assertEqual(service.thermal.limit, 87.0)
            # Persist 75 again, then simulate an app restart and verify restore.
            status, _ = _post_json(base, server.token, "/api/settings", {"temperature_limit": 75})
            self.assertEqual(status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        restarted = self._service()
        self.assertEqual(restarted.thermal.limit, 75.0)
        self.assertEqual(restarted.snapshot()["thermal"]["limit"], 75.0)
        self.assertEqual(restarted.snapshot()["settings"]["temperature_limit"], 75.0)

    def test_limit_change_while_running_applies_to_snapshot_and_job(self) -> None:
        service = self._service()
        server = create_server(service, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok")
            self.sensors["cpu"] = 80.0
            service.thermal.poll_once()
            self.assertEqual(service.snapshot()["thermal"]["state"], "ok")
            status, payload = _post_json(base, server.token, "/api/settings", {"temperature_limit": 75})
            self.assertEqual(status, 200, payload)
            self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "paused",
                             message="paused after limit lowered")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_speak_and_prepare_are_blocked_while_host_is_hot(self) -> None:
        service = self._service()
        self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok")
        self.sensors["cpu"] = 90.0
        service.thermal.poll_once()
        self.assertEqual(service.snapshot()["thermal"]["state"], "paused")

        # Direct API call must block model loading and synthesis.
        result = service.speak("Hallo Welt.")
        self.assertTrue(result.get("ok"))
        utterance_id = result["utterance_id"]
        time.sleep(0.2)
        self.assertEqual(_RecordingEngine.total_loads, 0)
        self.assertEqual(_RecordingEngine.all_texts, [])
        self.assertEqual(service.snapshot()["thermal"]["state"], "paused")
        service.stop_playback()
        self._poll_until(lambda: service.state == "idle", message="stopped speak")
        self.assertEqual(_RecordingEngine.total_loads, 0)
        self.assertEqual(service.error_message, "")

        # Prepared chapter is blocked before model load as well and can be cancelled.
        prepared = service.prepare(OWNER, "Hallo Welt. Zweiter Satz.", request_id=REQUEST_ID)
        chapter_id = prepared["chapter_id"]
        time.sleep(0.2)
        self.assertEqual(_RecordingEngine.total_loads, 0)
        self.assertEqual(_RecordingEngine.all_texts, [])
        service.stop_playback(request_id=REQUEST_ID, owner=OWNER)
        self._poll_until(lambda: service.state == "idle", message="stopped prepare")
        chapters = service.list_chapters(OWNER)["chapters"]
        self.assertEqual(
            next(c.get("state") for c in chapters if c["chapter_id"] == chapter_id), "cancelled",
        )
        self.assertEqual(_RecordingEngine.total_loads, 0)

        # After cooling the same direct API path works again.
        self.sensors["cpu"] = 50.0
        service.thermal.stable_seconds = 0.0
        service.thermal.poll_once()
        service.thermal.poll_once()
        result = service.speak("Hallo Welt.")
        self.assertTrue(result.get("ok"))
        utterance_id = result["utterance_id"]
        chunks: list[dict] = []
        deadline = time.monotonic() + 5.0
        seq = 0
        while time.monotonic() < deadline:
            response = service.audio_next(utterance_id, seq, 0.1)
            if response.get("pending"):
                continue
            if response.get("done"):
                service.audio_finished(utterance_id)
                break
            chunks.append(response)
            seq = response["seq"]
        self._poll_until(lambda: service.state == "idle", message="speak finished")
        self.assertTrue(chunks)
        self.assertEqual(_RecordingEngine.all_texts, ["Hallo Welt."])

    def test_settings_route_persists_thermal_monitoring_and_restores(self) -> None:
        service = self._service()
        server = create_server(service, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok")
            self.assertIs(service.snapshot()["settings"]["thermal_monitoring"], True)
            for bad in ("false", "true", 0, 1, None, [], {}):
                status, payload = _post_json(base, server.token, "/api/settings",
                                             {"thermal_monitoring": bad, "volume": 0.2})
                self.assertEqual(status, 400, (bad, payload))
                self.assertIs(service.thermal.enabled, True)
                self.assertAlmostEqual(float(service.settings.get("volume")), 0.8)
                self.assertIs(service.settings.get("thermal_monitoring"), True)
            status, payload = _post_json(base, server.token, "/api/settings",
                                         {"thermal_monitoring": False, "volume": 0.6})
            self.assertEqual(status, 200, payload)
            self.assertIs(payload["settings"]["thermal_monitoring"], False)
            self.assertAlmostEqual(payload["settings"]["volume"], 0.6)
            self.assertIs(service.thermal.enabled, False)
            saved = json.loads((self.root / "config" / "settings.json").read_text(encoding="utf-8"))
            self.assertIs(saved["thermal_monitoring"], False)
            self.assertAlmostEqual(saved["volume"], 0.6)
            state = service.snapshot()
            self.assertIs(state["settings"]["thermal_monitoring"], False)
            self.assertEqual(state["thermal"], {
                "cpu": None, "gpus": {}, "state": "disabled",
                "reason": "Temperaturüberwachung deaktiviert", "limit": 87.0,
            })
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        calls_before = (self.cpu_reader.call_count, self.gpu_reader.call_count)
        restarted = self._service()
        self.assertIs(restarted.thermal.enabled, False)
        self.assertIs(restarted.snapshot()["settings"]["thermal_monitoring"], False)
        self.assertEqual(restarted.snapshot()["thermal"]["state"], "disabled")
        time.sleep(0.1)
        self.assertEqual((self.cpu_reader.call_count, self.gpu_reader.call_count), calls_before)
        # Re-enabling starts polling again and returns to fresh readings.
        restarted.set_settings(thermal_monitoring=True)
        self.assertIs(restarted.thermal.enabled, True)
        self._poll_until(lambda: restarted.snapshot()["thermal"]["state"] == "ok",
                         message="thermal polling resumed after re-enable")
        self.assertIs(restarted.snapshot()["settings"]["thermal_monitoring"], True)

    def test_disabled_monitoring_blocks_nothing_even_without_sensors(self) -> None:
        service = self._service()
        self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok")
        self.sensors["cpu"] = None
        self.sensors["gpus"] = {"0": None}
        service.set_settings(thermal_monitoring=False)
        time.sleep(0.05)
        self.assertIs(service.thermal.enabled, False)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["thermal"]["state"], "disabled")
        self.assertEqual(snapshot["thermal"]["reason"], "Temperaturüberwachung deaktiviert")
        # GPU-required checkpoints must pass immediately without any sensor reading.
        check_calls = (self.cpu_reader.call_count, self.gpu_reader.call_count)
        service.thermal.checkpoint(gpu_ids=("0",))
        time.sleep(0.1)
        self.assertEqual((self.cpu_reader.call_count, self.gpu_reader.call_count), check_calls)
        result = service.speak("Hallo Welt.")
        self.assertTrue(result.get("ok"))
        utterance_id = result["utterance_id"]
        chunks: list[dict] = []
        deadline = time.monotonic() + 5.0
        seq = 0
        while time.monotonic() < deadline:
            response = service.audio_next(utterance_id, seq, 0.1)
            if response.get("pending"):
                continue
            if response.get("done"):
                service.audio_finished(utterance_id)
                break
            chunks.append(response)
            seq = response["seq"]
        self._poll_until(lambda: service.state == "idle", message="speak finished while disabled")
        self.assertTrue(chunks)
        self.assertEqual(_RecordingEngine.all_texts, ["Hallo Welt."])
        self.assertEqual(service.snapshot()["thermal"]["state"], "disabled")
        self.assertEqual(service.error_message, "")

    def test_activate_model_waits_for_thermal_lock(self) -> None:
        service = self._service()
        self._poll_until(lambda: service.snapshot()["thermal"]["state"] == "ok")
        self.sensors["cpu"] = 91.0
        service.thermal.poll_once()
        self.assertEqual(service.snapshot()["thermal"]["state"], "paused")
        service.active_model_id = None
        service.settings.set("active_model", None, save=False)
        result = service.activate_model(MODEL_ID)
        self.assertTrue(result.get("ok"))
        time.sleep(0.2)
        self.assertEqual(_RecordingEngine.total_loads, 0)
        self.assertIsNone(service.playback.loaded_model_id())
        service.thermal.stable_seconds = 0.0
        self.sensors["cpu"] = 50.0
        service.thermal.poll_once()
        self._poll_until(lambda: service.playback.loaded_model_id() == MODEL_ID,
                         message="activation loaded after cooldown")
        self.assertEqual(_RecordingEngine.total_loads, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
