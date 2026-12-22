"""Self-tests for performance diagnostics, GPU sampling and generation contracts."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import generation, hardware, performance  # noqa: E402
from engines.base import EngineError  # noqa: E402


class _FakeProc:
    def __init__(self, lines: list[str], block_event: threading.Event | None = None) -> None:
        self._lines = list(lines)
        self._block = block_event
        self.stdout = self
        self.stderr = self
        self.pid = 1234
        self.terminated = False
        self.killed = False
        self.closed = False
        self.returncode = None
        self._index = 0

    def readline(self) -> str:
        if self._index < len(self._lines):
            line = self._lines[self._index]
            self._index += 1
            return line
        if self._block is not None and not self._block.is_set():
            self._block.wait(5.0)
        self.returncode = 0
        return ""

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        if self._block is not None:
            self._block.set()

    def kill(self) -> None:
        self.killed = True
        self.terminate()

    def close(self) -> None:
        self.closed = True


class PerformanceRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        performance.reset()
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-perf-test-")
        self.addCleanup(self.tmp.cleanup)
        self.log_path = Path(self.tmp.name) / "performance.jsonl"
        self.env = mock.patch.dict(
            os.environ,
            {
                performance.ENV_VAR: str(self.log_path),
                performance.GPU_ENV_VAR: "0",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(performance.reset)

    def test_disabled_is_noop_and_starts_no_process(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(performance.ENV_VAR, None)
            os.environ.pop(performance.GPU_ENV_VAR, None)
            with mock.patch("core.hardware.GpuMonitor", side_effect=AssertionError("GPU monitor must not start")):
                performance.record("should_not_exist", value=1, utterance_id="u1")
            self.assertEqual(performance.events(), [])
            self.assertFalse(self.log_path.exists())

    def test_record_writes_bounded_ring_and_jsonl(self) -> None:
        performance.record(
            "adapter_event",
            value=1,
            ratio=0.25,
            flag=True,
            bad=float("nan"),
            text="secret text",
            utterance_id="u-1",
        )
        performance.record("adapter_event", value=2, utterance_id="bad id\n")
        events = performance.events()
        self.assertEqual(len(events), 2)
        first, second = events
        self.assertEqual(first["event"], "adapter_event")
        self.assertEqual(first["value"], 1)
        self.assertEqual(first["ratio"], 0.25)
        self.assertEqual(first["flag"], 1)
        self.assertEqual(first["utterance_id"], "u-1")
        self.assertNotIn("text", first)
        self.assertNotIn("bad", first)
        self.assertNotIn("utterance_id", second)
        self.assertIsInstance(first["t"], float)
        self.assertLessEqual(first["t"], second["t"])
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["event"], "adapter_event")

    def test_utterance_context_tags_records(self) -> None:
        with performance.utterance("utt-42"):
            performance.record("inside", value=1)
            with performance.utterance("utt-43"):
                performance.record("nested", value=2)
            performance.record("after_nested", value=3)
        performance.record("outside", value=4)
        by_event = {event["event"]: event for event in performance.events()}
        self.assertEqual(by_event["inside"]["utterance_id"], "utt-42")
        self.assertEqual(by_event["nested"]["utterance_id"], "utt-43")
        self.assertEqual(by_event["after_nested"]["utterance_id"], "utt-42")
        self.assertNotIn("utterance_id", by_event["outside"])

    def test_bounded_ring_keeps_newest_events(self) -> None:
        total = performance.MAX_EVENTS + 5
        for index in range(total):
            performance.record("ring_event", value=index)
        events = performance.events()
        self.assertEqual(len(events), performance.MAX_EVENTS)
        self.assertEqual(events[0]["value"], 5)
        self.assertEqual(events[-1]["value"], total - 1)

    def test_rotating_jsonl(self) -> None:
        with mock.patch.object(performance, "MAX_LOG_BYTES", 200):
            for index in range(12):
                performance.record("rotate_" + "x" * 40, value=index)
        self.assertTrue(self.log_path.is_file())
        backup = self.log_path.with_name(self.log_path.name + ".1")
        self.assertTrue(backup.is_file())
        self.assertGreater(backup.stat().st_size, 0)
        self.assertLess(self.log_path.stat().st_size, 1000)

    def test_path_switch_resets_handle_and_ring(self) -> None:
        performance.record("first", value=1)
        second_path = Path(self.tmp.name) / "second.jsonl"
        with mock.patch.dict(os.environ, {performance.ENV_VAR: str(second_path)}, clear=False):
            performance.record("second", value=2)
        self.assertEqual([e["event"] for e in performance.events()], ["second"])
        self.assertTrue(second_path.is_file())

    def test_gpu_monitor_integration_and_shutdown(self) -> None:
        started = threading.Event()
        stopped = threading.Event()
        instances: list = []

        class FakeMonitor:
            def __init__(self, on_sample=None, interval=1.0) -> None:
                self.on_sample = on_sample
                self.interval = interval
                instances.append(self)

            def start(self) -> None:
                started.set()

            def stop(self) -> None:
                stopped.set()

        with mock.patch.dict(os.environ, {performance.GPU_ENV_VAR: "1"}, clear=False), \
                mock.patch("core.hardware.GpuMonitor", FakeMonitor):
            performance.reset()
            performance.record("before_gpu", value=1)
            self.assertTrue(started.wait(1.0))
            self.assertEqual(len(instances), 1)
            self.assertEqual(instances[0].interval, 1.0)
            instances[0].on_sample({"gpu_uuid": "GPU-abc-123", "gpu_util_pct": 7})
            performance.record("after_gpu", value=2)
            performance.record("after_gpu_2", value=3)
            self.assertEqual(len(instances), 1, "GPU monitor must start only once")
            performance.shutdown()
            self.assertTrue(stopped.is_set())
            events = performance.events()
            gpu_events = [e for e in events if e["event"] == "gpu_sample"]
            self.assertEqual(len(gpu_events), 1)
            self.assertEqual(gpu_events[0]["gpu_uuid"], "GPU-abc-123")
            self.assertEqual(gpu_events[0]["gpu_util_pct"], 7)


class HardwareSamplerTests(unittest.TestCase):
    def test_parse_gpu_sample_handles_missing_counters(self) -> None:
        line = (
            "GPU-8fd6182d-bdb0-1950-f1f4-eb1606eb1e73, 4, 636, [N/A], 47, "
            "[Not Supported], 1605\n"
        )
        sample = hardware.parse_gpu_sample(line)
        self.assertEqual(sample["gpu_uuid"], "GPU-8fd6182d-bdb0-1950-f1f4-eb1606eb1e73")
        self.assertEqual(sample["gpu_util_pct"], 4)
        self.assertEqual(sample["gpu_mem_used_mb"], 636)
        self.assertNotIn("gpu_mem_total_mb", sample)
        self.assertEqual(sample["gpu_temp_c"], 47)
        self.assertNotIn("gpu_power_w", sample)
        self.assertEqual(sample["gpu_sm_clock_mhz"], 1605)

    def test_parse_gpu_sample_accepts_optional_timestamp_and_rejects_bad_lines(self) -> None:
        line = (
            "2026/12/22 13:31:51.762, GPU-abc, 6, 595, 8192, 47, 58.92, 1605\n"
        )
        sample = hardware.parse_gpu_sample(line)
        self.assertEqual(sample["gpu_uuid"], "GPU-abc")
        self.assertEqual(sample["gpu_power_w"], 58.92)
        self.assertIsNone(hardware.parse_gpu_sample("not, a, gpu, line"))
        self.assertIsNone(hardware.parse_gpu_sample("GPU-abc, 1"))
        self.assertIsNone(hardware.parse_gpu_sample("[N/A], 1, 2, 3, 4, 5, 6"))

    def test_monitor_reads_samples_and_stops_cleanly(self) -> None:
        lines = [
            "GPU-abc, 4, 636, 8192, 47, 60.31, 1605\n",
            "GPU-abc, 8, [N/A], 8192, 48, [N/A], 1610\n",
        ]
        proc = _FakeProc(lines)
        created: list[list[str]] = []
        samples: list[dict] = []
        done = threading.Event()

        def fake_popen(command, **kwargs):
            created.append(list(command))
            return proc

        def on_sample(sample):
            samples.append(sample)
            if len(samples) == 2:
                done.set()

        monitor = hardware.GpuMonitor(on_sample=on_sample, popen=fake_popen)
        monitor.start()
        self.assertTrue(done.wait(2.0))
        deadline = time.monotonic() + 2.0
        while monitor.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[1]["gpu_util_pct"], 8)
        self.assertNotIn("gpu_mem_used_mb", samples[1])
        self.assertNotIn("gpu_power_w", samples[1])
        self.assertIn("-l", created[0])
        self.assertEqual(created[0][created[0].index("-l") + 1], "1")
        self.assertTrue(proc.closed)

    def test_monitor_handles_missing_nvidia_smi(self) -> None:
        def fake_popen(command, **kwargs):
            raise FileNotFoundError("nvidia-smi")

        monitor = hardware.GpuMonitor(popen=fake_popen)
        monitor.start()
        deadline = time.monotonic() + 2.0
        while monitor.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()
        self.assertIn("nvidia-smi", monitor.error)

    def test_monitor_stop_unblocks_blocked_reader(self) -> None:
        block = threading.Event()
        proc = _FakeProc([], block_event=block)
        monitor = hardware.GpuMonitor(popen=lambda *a, **k: proc)
        monitor.start()
        time.sleep(0.05)
        started = time.monotonic()
        monitor.stop(timeout=2.0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertTrue(proc.terminated)
        self.assertFalse(monitor.is_running())


class GenerationContractTests(unittest.TestCase):
    def test_capabilities_only_seed_for_verified_engines(self) -> None:
        self.assertEqual(generation.capabilities({"engine": "piper"}), {})
        self.assertEqual(generation.capabilities({"engine": "unknown"}), {})
        for engine in ("omnivoice", "qwen"):
            caps = generation.capabilities({"engine": engine})
            self.assertEqual(set(caps), {"seed"})
            self.assertIsInstance(caps["seed"]["min"], int)
            self.assertIsInstance(caps["seed"]["max"], int)
            self.assertLess(caps["seed"]["min"], caps["seed"]["max"])

    def test_capabilities_are_limited_to_verified_build_identity(self) -> None:
        omni = generation.runtime_identity({"engine": "omnivoice"})
        self.assertTrue(omni["verified"], omni)
        self.assertEqual(omni["build"], generation.OMNIVOICE_BUILD)
        qwen = generation.runtime_identity({"engine": "qwen"})
        self.assertTrue(qwen["verified"], qwen)
        self.assertEqual(qwen["build"], generation.QWEN_BUILD)
        self.assertEqual(qwen["abi"], generation.QWEN_ABI)
        self.assertTrue(generation.runtime_identity({"engine": "piper"})["verified"])

        fake = {
            "engine": "omnivoice",
            "omnivoice": {
                "binary": "bin/omnivoice/does-not-exist.exe",
                "server_binary": "bin/omnivoice/does-not-exist-server.exe",
            },
        }
        identity = generation.runtime_identity(fake)
        self.assertFalse(identity["verified"])
        self.assertTrue(identity["errors"])
        self.assertEqual(generation.capabilities(fake), {})
        with self.assertRaises(ValueError):
            generation.validate_generation(fake, {"seed": 1})

    def test_defaults_skip_runtime_verification(self) -> None:
        with mock.patch.object(generation, "capabilities", side_effect=AssertionError("runtime check")), \
                mock.patch.object(generation, "runtime_identity", side_effect=AssertionError("runtime check")):
            self.assertEqual(dict(generation.validate_generation({"engine": "qwen"}, {})), {})
            self.assertEqual(dict(generation.validate_generation({"engine": "qwen"}, None)), {})
            self.assertEqual(dict(generation.validate_generation({"engine": "omnivoice"}, {})), {})
        with mock.patch.object(generation, "capabilities", side_effect=AssertionError("runtime check")):
            with self.assertRaises(ValueError):
                generation.validate_generation({"engine": "qwen"}, [])

    def test_nonempty_override_still_verifies_runtime(self) -> None:
        with mock.patch.object(generation, "capabilities", wraps=generation.capabilities) as spy:
            validated = generation.validate_generation({"engine": "qwen"}, {"seed": 1})
        self.assertEqual(validated["seed"], 1)
        spy.assert_called_once()

    def test_qwen_identity_does_not_repeat_metadata_calls(self) -> None:
        with mock.patch.object(generation, "_qwen_verified", None), \
                mock.patch.object(
                    generation.importlib.metadata, "version",
                    wraps=generation.importlib.metadata.version,
                ) as version:
            first = generation.runtime_identity({"engine": "qwen"})
            second = generation.runtime_identity({"engine": "qwen"})
        self.assertTrue(first["verified"], first)
        self.assertEqual(first, second)
        self.assertEqual(version.call_count, 2)

    def test_validate_generation_accepts_missing_and_boundaries(self) -> None:
        model = {"engine": "omnivoice"}
        self.assertEqual(dict(generation.validate_generation(model, {})), {})
        self.assertEqual(dict(generation.validate_generation(model, None)), {})
        for seed in (0, 1, generation.SEED_MAX):
            validated = generation.validate_generation(model, {"seed": seed})
            self.assertEqual(validated["seed"], seed)
            with self.assertRaises(TypeError):
                validated["seed"] = 1  # type: ignore[index]

    def test_validate_generation_rejects_invalid_values(self) -> None:
        model = {"engine": "omnivoice"}
        invalid = [
            {"seed": -1},
            {"seed": generation.SEED_MAX + 1},
            {"seed": 1.0},
            {"seed": True},
            {"seed": "1"},
            {"seed": float("nan")},
            {"seed": float("inf")},
            {"steps": 32},
            {"cfg": 2.0},
            [],
            "seed=1",
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    generation.validate_generation(model, value)
        with self.assertRaises(ValueError):
            generation.validate_generation({"engine": "piper"}, {"seed": 1})

    def test_sha256_file_read_error_becomes_value_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-generation-") as temp:
            path = Path(temp) / "blocked.bin"
            path.write_bytes(b"x")
            with mock.patch.object(Path, "open", side_effect=PermissionError("gesperrt")):
                with self.assertRaises(ValueError):
                    generation._sha256_file(path)

    def test_omnivoice_permission_error_does_not_escape_or_disable_other_engines(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-generation-") as temp:
            root = Path(temp)
            binary = root / "omnivoice-tts-windows-x86_64.exe"
            server = root / "tts-server-windows-x86_64.exe"
            manifest = root / "checksums.sha256"
            binary.write_bytes(b"exe")
            server.write_bytes(b"server")
            manifest.write_text("", encoding="utf-8")
            model = {
                "engine": "omnivoice",
                "omnivoice": {"binary": str(binary), "server_binary": str(server)},
            }
            with mock.patch.dict(generation._omnivoice_cache, {}, clear=True), \
                    mock.patch.object(generation, "_sha256_file", side_effect=PermissionError("gesperrt")):
                identity = generation.runtime_identity(model)
                caps = generation.capabilities(model)
            self.assertFalse(identity["verified"])
            self.assertTrue(identity["errors"])
            self.assertEqual(caps, {})
            self.assertEqual(dict(generation.validate_generation(model, {})), {})
        self.assertTrue(generation.runtime_identity({"engine": "piper"})["verified"])

    def test_missing_omnivoice_manifest_is_unverified_but_defaults_work(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-generation-") as temp:
            root = Path(temp)
            binary = root / "omnivoice-tts-windows-x86_64.exe"
            server = root / "tts-server-windows-x86_64.exe"
            binary.write_bytes(b"exe")
            server.write_bytes(b"server")
            model = {
                "engine": "omnivoice",
                "omnivoice": {"binary": str(binary), "server_binary": str(server)},
            }
            hashes = {
                "omnivoice-tts-windows-x86_64.exe": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "tts-server-windows-x86_64.exe": hashlib.sha256(server.read_bytes()).hexdigest(),
            }
            with mock.patch.dict(generation._omnivoice_cache, {}, clear=True), \
                    mock.patch.dict(generation._hash_cache, {}, clear=True), \
                    mock.patch.object(generation, "OMNIVOICE_BINARY_SHA256", hashes):
                identity = generation.runtime_identity(model)
                self.assertFalse(identity["verified"])
                self.assertTrue(any("checksums.sha256" in error for error in identity["errors"]))
                self.assertEqual(generation.capabilities(model), {})
                self.assertEqual(dict(generation.validate_generation(model, {})), {})
                with self.assertRaises(ValueError):
                    generation.validate_generation(model, {"seed": 1})

    def test_omnivoice_verified_cache_detects_changed_runtime_file_without_rehashing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-generation-") as temp:
            root = Path(temp)
            binary = root / "omnivoice-tts-windows-x86_64.exe"
            server = root / "tts-server-windows-x86_64.exe"
            extra = root / "ggml-extra.dll"
            manifest = root / "checksums.sha256"
            binary.write_bytes(b"exe")
            server.write_bytes(b"server")
            extra.write_bytes(b"dll-1")
            names = [
                "omnivoice-tts-windows-x86_64.exe",
                "tts-server-windows-x86_64.exe",
                "ggml-extra.dll",
            ]
            lines = [
                f"{hashlib.sha256((root / name).read_bytes()).hexdigest()}  {name}"
                for name in names
            ]
            manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
            model = {
                "engine": "omnivoice",
                "omnivoice": {"binary": str(binary), "server_binary": str(server)},
            }
            hashes = {
                "omnivoice-tts-windows-x86_64.exe": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "tts-server-windows-x86_64.exe": hashlib.sha256(server.read_bytes()).hexdigest(),
            }
            manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
            with mock.patch.dict(generation._omnivoice_cache, {}, clear=True), \
                    mock.patch.dict(generation._hash_cache, {}, clear=True), \
                    mock.patch.object(generation, "OMNIVOICE_BINARY_SHA256", hashes), \
                    mock.patch.object(generation, "OMNIVOICE_MANIFEST_SHA256", manifest_hash), \
                    mock.patch.object(generation, "_sha256_file", wraps=generation._sha256_file) as sha:
                first = generation.runtime_identity(model)
                self.assertTrue(first["verified"], first)
                calls = sha.call_count
                second = generation.runtime_identity(model)
                self.assertEqual(second, first)
                self.assertEqual(sha.call_count, calls, "unchanged build must not be rehashed")
                extra.write_bytes(b"dll-2-changed")
                third = generation.runtime_identity(model)
                self.assertFalse(third["verified"], third)
                self.assertTrue(any("ggml-extra.dll" in error for error in third["errors"]))

    def test_qwen_verified_cache_detects_changed_dll_without_rehashing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-dll-") as temp:
            root = Path(temp)
            lib = root / "lib"
            lib.mkdir()
            qwen_dll = lib / "qwen.dll"
            cuda_dll = lib / "ggml-cuda.dll"
            qwen_dll.write_bytes(b"qwen-1")
            cuda_dll.write_bytes(b"cuda-1")
            fake_module = types.ModuleType("qwentts_cpp")
            fake_module.__file__ = str(root / "__init__.py")
            fake_module.__version__ = generation.QWEN_NATIVE_VERSION
            fake_module.QT_ABI_VERSION = generation.QWEN_ABI
            versions = {
                "realtimetts": generation.QWEN_REALTIMETTS_VERSION,
                "realtimetts-qwen-native": generation.QWEN_NATIVE_VERSION,
            }
            with mock.patch.object(generation, "_qwen_verified", None), \
                    mock.patch.dict(generation._hash_cache, {}, clear=True), \
                    mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}), \
                    mock.patch.object(
                        generation.importlib.metadata, "version",
                        side_effect=lambda name: versions[name],
                    ), \
                    mock.patch.object(
                        generation, "QWEN_DLL_SHA256",
                        hashlib.sha256(qwen_dll.read_bytes()).hexdigest(),
                    ), \
                    mock.patch.object(
                        generation, "QWEN_GGML_CUDA_SHA256",
                        hashlib.sha256(cuda_dll.read_bytes()).hexdigest(),
                    ), \
                    mock.patch.object(generation, "_sha256_file", wraps=generation._sha256_file) as sha:
                first = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(first["verified"], first)
                calls = sha.call_count
                second = generation.runtime_identity({"engine": "qwen"})
                self.assertEqual(second, first)
                self.assertEqual(sha.call_count, calls, "unchanged build must not be rehashed")
                cuda_dll.write_bytes(b"cuda-changed")
                third = generation.runtime_identity({"engine": "qwen"})
                self.assertFalse(third["verified"], third)
                self.assertTrue(any("ggml-cuda.dll" in error for error in third["errors"]))

    def test_piper_rejects_overrides(self) -> None:
        from engines.piper_adapter import PiperAdapter

        adapter = PiperAdapter({"engine": "piper", "voices": []})
        with self.assertRaises(EngineError):
            list(adapter.synthesize_stream("Hallo.", None, threading.Event(), generation={"seed": 1}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
