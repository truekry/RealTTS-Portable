"""Self-tests for performance diagnostics, GPU sampling and generation contracts."""

from __future__ import annotations

import contextlib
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


def _write_omnivoice_tree(root: Path, *, manifest: bool = True) -> dict:
    bin_dir = root / "bin" / "omnivoice"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / "omnivoice-tts-windows-x86_64.exe"
    server = bin_dir / "tts-server-windows-x86_64.exe"
    binary.write_bytes(b"omnivoice-exe-original")
    server.write_bytes(b"omnivoice-server-original")
    binary_hashes = {
        "omnivoice-tts-windows-x86_64.exe": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "tts-server-windows-x86_64.exe": hashlib.sha256(server.read_bytes()).hexdigest(),
    }
    manifest_path = bin_dir / "checksums.sha256"
    manifest_hash = ""
    if manifest:
        lines = [f"{binary_hashes[name]}  {name}" for name in sorted(binary_hashes)]
        manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    return {
        "bin_dir": bin_dir,
        "binary": binary,
        "server": server,
        "manifest": manifest_path,
        "binary_hashes": binary_hashes,
        "manifest_hash": manifest_hash,
    }


def _omni_patches(stack: contextlib.ExitStack, info: dict, *, plugin_hash: str) -> None:
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_BINARY_SHA256", info["binary_hashes"]))
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_MANIFEST_SHA256", info["manifest_hash"]))
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_CUDA_PLUGIN_SHA256", plugin_hash))
    stack.enter_context(mock.patch.dict(generation._omnivoice_cache, {}, clear=True))
    stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))


def _write_candidate_dlls(directory: Path, prefix: bytes = b"candidate") -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for index, name in enumerate(generation.QWEN_CANDIDATE_DLLS):
        path = directory / name
        path.write_bytes(prefix + b"-" + name.encode("ascii") + b"-" + bytes([index + 1]))
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _candidate_patches(stack: contextlib.ExitStack, root: Path, hashes: dict[str, str],
                       *, flag: bool = True) -> None:
    stack.enter_context(mock.patch.object(generation, "ROOT", root))
    stack.enter_context(mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", hashes))
    stack.enter_context(mock.patch.dict(os.environ, {
        generation.QWEN_CANDIDATE_ENV: "1" if flag else "0",
        "QWENTTS_CPP_CUDA_LIBRARY_PATH": "",
        "QWENTTS_CPP_LIBRARY": "",
        "QWEN_LIBRARY_PATH": "",
    }, clear=False))


def _fake_qwen_module(root: Path, *, abi: int = 5) -> types.ModuleType:
    wheel_dir = root / "wheel" / "qwentts_cpp"
    (wheel_dir / "lib").mkdir(parents=True, exist_ok=True)
    module = types.ModuleType("qwentts_cpp")
    module.__file__ = str(wheel_dir / "__init__.py")
    module.__version__ = generation.QWEN_NATIVE_VERSION
    module.QT_ABI_VERSION = abi
    return module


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


class GenerationTrustContractTests(unittest.TestCase):
    def test_verified_omnivoice_cuda_requires_verified_original_and_trusted_hash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-cuda-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            plugin_dir = root / "bin" / "omnivoice-cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash="")
                self.assertIsNone(generation.verified_omnivoice_cuda(root))
                with mock.patch.object(generation, "OMNIVOICE_CUDA_PLUGIN_SHA256", "0" * 64):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))
                with mock.patch.object(generation, "OMNIVOICE_CUDA_PLUGIN_SHA256", digest):
                    self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                    stat = plugin.stat()
                    original = plugin.read_bytes()
                    replacement = bytes([original[0] ^ 0xFF]) + original[1:]
                    self.assertEqual(len(replacement), len(original))
                    plugin.write_bytes(replacement)
                    os.utime(plugin, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))
                    plugin.write_bytes(original)
                    os.utime(plugin, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                    self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                    info["binary"].write_bytes(b"omnivoice-exe-tampered")
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))
                    info["binary"].write_bytes(b"omnivoice-exe-original")
                    info["manifest"].unlink()
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))

    def test_verified_omnivoice_cuda_ignores_env_and_rejects_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-env-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            other = root / "other" / "bin" / "omnivoice-cuda"
            other.mkdir(parents=True)
            other_plugin = other / "ggml-cuda.dll"
            other_plugin.write_bytes(b"plugin-other")
            digest = hashlib.sha256(other_plugin.read_bytes()).hexdigest()
            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash=digest)
                stack.enter_context(mock.patch.dict(os.environ, {
                    "GGML_BACKEND_PATH": str(other),
                    "QWENTTS_CPP_LIBRARY": str(other_plugin),
                }, clear=False))
                self.assertIsNone(generation.verified_omnivoice_cuda(root))
                plugin_dir = root / "bin" / "omnivoice-cuda"
                plugin_dir.mkdir(parents=True)
                plugin = plugin_dir / "ggml-cuda.dll"
                plugin.write_bytes(b"plugin-other")
                self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                plugin.unlink()
                plugin.mkdir()
                self.assertIsNone(generation.verified_omnivoice_cuda(root))
                plugin.rmdir()
                plugin.write_bytes(b"plugin-other")
                with mock.patch.object(Path, "is_symlink", new=lambda self: self.name == "ggml-cuda.dll"):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))

    def test_check_omnivoice_directory_allows_shipped_set_without_manifest(self) -> None:
        shipped = (
            "ggml-base.dll", "ggml.dll", "ggml-vulkan.dll",
            "ggml-cpu-alderlake.dll", "ggml-cpu-cannonlake.dll", "ggml-cpu-cascadelake.dll",
            "ggml-cpu-haswell.dll", "ggml-cpu-icelake.dll", "ggml-cpu-sandybridge.dll",
            "ggml-cpu-skylakex.dll", "ggml-cpu-sse42.dll", "ggml-cpu-x64.dll",
        )
        with tempfile.TemporaryDirectory(prefix="realtts-omni-dir-") as temp:
            directory = Path(temp)
            for name in shipped:
                (directory / name).write_bytes(b"dll")
            (directory / "msvcp140.dll").write_bytes(b"runtime")
            generation.check_omnivoice_directory(directory)  # no checksums.sha256 present
            (directory / "checksums.sha256").write_text("", encoding="utf-8")
            generation.check_omnivoice_directory(directory)

    def test_check_omnivoice_directory_rejects_foreign_ggml_plugins(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-foreign-") as temp:
            directory = Path(temp)
            (directory / "ggml-base.dll").write_bytes(b"dll")
            (directory / "ggml-vulkan.dll").write_bytes(b"dll")
            (directory / "ggml-cpu-x64.dll").write_bytes(b"dll")
            for name in ("ggml-cuda.dll", "GGML-CUDA.DLL", "ggml-sycl.dll", "ggml-cpu.dll", "ggml-extra.dll"):
                path = directory / name
                path.write_bytes(b"foreign")
                with self.subTest(name=name):
                    with self.assertRaises(ValueError):
                        generation.check_omnivoice_directory(directory)
                path.unlink()
            generation.check_omnivoice_directory(directory)
            with self.assertRaises(ValueError):
                generation.check_omnivoice_directory(directory / "missing")

    def test_omnivoice_runtime_identity_tracks_verified_plugin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-identity-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            plugin_dir = root / "bin" / "omnivoice-cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            digest_one = hashlib.sha256(plugin.read_bytes()).hexdigest()
            model = {
                "engine": "omnivoice",
                "omnivoice": {
                    "binary": str(info["binary"]),
                    "server_binary": str(info["server"]),
                },
            }
            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash=digest_one)
                first = generation.runtime_identity(model)
                self.assertTrue(first["verified"], first)
                self.assertEqual(first["cuda_plugin"], {"verified": True, "sha256": digest_one})
                self.assertEqual(generation.runtime_identity(model), first)
                plugin.write_bytes(b"plugin-two-longer")
                digest_two = hashlib.sha256(plugin.read_bytes()).hexdigest()
                with mock.patch.object(generation, "OMNIVOICE_CUDA_PLUGIN_SHA256", digest_two):
                    second = generation.runtime_identity(model)
                    self.assertTrue(second["verified"], second)
                    self.assertEqual(second["cuda_plugin"], {"verified": True, "sha256": digest_two})
                    self.assertNotEqual(first, second)
                    plugin.write_bytes(b"plugin-three-tampered")
                    third = generation.runtime_identity(model)
                    self.assertTrue(third["verified"], third)
                    self.assertIsNone(third["cuda_plugin"])
                    self.assertNotEqual(second, third)


    def test_verified_omnivoice_cuda_hashes_each_file_once_and_requires_identity_confirmation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-once-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            plugin_dir = root / "bin" / "omnivoice-cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash=digest)
                real_hash = generation._sha256_file
                hashed: list[Path] = []

                def counting_hash(path, *, fresh=False):
                    hashed.append(Path(path).resolve())
                    return real_hash(path, fresh=fresh)

                with mock.patch.object(generation, "_sha256_file", side_effect=counting_hash):
                    self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                expected = {
                    info["binary"].resolve(),
                    info["server"].resolve(),
                    info["manifest"].resolve(),
                    plugin.resolve(),
                }
                self.assertEqual(set(hashed), expected)
                self.assertEqual(len(hashed), len(expected), "each file must be hashed once per call")
                for confirmed in (
                    {"verified": True, "sha256": "0" * 64},
                    {"verified": False, "sha256": digest},
                    None,
                ):
                    with mock.patch.object(generation, "_omnivoice_identity", return_value={
                        "engine": "omnivoice", "verified": True, "build": generation.OMNIVOICE_BUILD,
                        "errors": [], "cuda_plugin": confirmed,
                    }):
                        self.assertIsNone(generation.verified_omnivoice_cuda(root))
                with mock.patch.object(generation, "_omnivoice_identity", return_value={
                    "engine": "omnivoice", "verified": False, "build": generation.OMNIVOICE_BUILD,
                    "errors": ["kaputt"], "cuda_plugin": {"verified": True, "sha256": digest},
                }):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))

    def test_isolated_candidate_folders_reject_foreign_dlls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-foreign-cand-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            plugin_dir = root / "bin" / "omnivoice-cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
            model = {
                "engine": "omnivoice",
                "omnivoice": {
                    "binary": str(info["binary"]),
                    "server_binary": str(info["server"]),
                },
            }
            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash=digest)
                self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                (plugin_dir / "ggml-extra.dll").write_bytes(b"foreign")
                self.assertIsNone(generation.verified_omnivoice_cuda(root))
                identity = generation.runtime_identity(model)
                self.assertTrue(identity["verified"], identity)
                self.assertIsNone(identity["cuda_plugin"])
                (plugin_dir / "ggml-extra.dll").unlink()
                self.assertEqual(generation.verified_omnivoice_cuda(root), plugin.resolve())
                self.assertIsNotNone(generation.runtime_identity(model)["cuda_plugin"])

        with tempfile.TemporaryDirectory(prefix="realtts-qwen-foreign-cand-") as temp:
            root = Path(temp)
            directory = root / "bin" / "qwen-cuda"
            hashes = _write_candidate_dlls(directory)
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, hashes, flag=True)
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                self.assertEqual(generation.qwen_candidate_library(), (directory / "qwen.dll").resolve())
                (directory / "extra.dll").write_bytes(b"foreign")
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                self.assertFalse(generation.runtime_identity({"engine": "qwen"})["verified"])
                (directory / "extra.dll").unlink()
                self.assertEqual(generation.qwen_candidate_library(), (directory / "qwen.dll").resolve())
                verified = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(verified["verified"], verified)
                (directory / "extra.dll").write_bytes(b"foreign")
                self.assertFalse(generation.runtime_identity({"engine": "qwen"})["verified"])
                (directory / "extra.dll").unlink()
                self.assertTrue(generation.runtime_identity({"engine": "qwen"})["verified"])

    def test_candidate_helpers_fail_closed_on_access_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-access-errors-") as temp:
            root = Path(temp)
            info = _write_omnivoice_tree(root)
            plugin_dir = root / "bin" / "omnivoice-cuda"
            plugin_dir.mkdir(parents=True)
            plugin = plugin_dir / "ggml-cuda.dll"
            plugin.write_bytes(b"plugin-one")
            digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
            real_is_file = Path.is_file

            def denied_candidate_is_file(self):
                if "omnivoice-cuda" in self.parts:
                    raise PermissionError("gesperrt")
                return real_is_file(self)

            with contextlib.ExitStack() as stack:
                _omni_patches(stack, info, plugin_hash=digest)
                with mock.patch.object(Path, "is_file", new=denied_candidate_is_file):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))
                with mock.patch.object(generation.os, "scandir", side_effect=PermissionError("gesperrt")):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))

                class _UnreadablePlugin:
                    name = "ggml-cuda.dll"

                    def is_symlink(self):
                        return False

                    def is_file(self):
                        raise PermissionError("gesperrt")

                with mock.patch.object(generation.os, "scandir", return_value=[_UnreadablePlugin()]):
                    self.assertIsNone(generation.verified_omnivoice_cuda(root))

        with tempfile.TemporaryDirectory(prefix="realtts-access-qwen-") as temp:
            root = Path(temp)
            directory = root / "bin" / "qwen-cuda"
            hashes = _write_candidate_dlls(directory)
            real_is_file = Path.is_file

            def denied_qwen_is_file(self):
                if "qwen-cuda" in self.parts:
                    raise PermissionError("gesperrt")
                return real_is_file(self)

            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, hashes, flag=True)
                with mock.patch.object(Path, "is_file", new=denied_qwen_is_file):
                    with self.assertRaises(ValueError):
                        generation.qwen_candidate_library()
                    self.assertFalse(generation.runtime_identity({"engine": "qwen"})["verified"])
                with mock.patch.object(generation.os, "scandir", side_effect=PermissionError("gesperrt")):
                    with self.assertRaises(ValueError):
                        generation.qwen_candidate_library()
                    self.assertFalse(generation.runtime_identity({"engine": "qwen"})["verified"])

                class _UnreadableCandidate:
                    name = "qwen.dll"

                    def is_symlink(self):
                        return False

                    def is_file(self):
                        raise PermissionError("gesperrt")

                with mock.patch.object(generation.os, "scandir", return_value=[_UnreadableCandidate()]):
                    with self.assertRaises(ValueError):
                        generation.qwen_candidate_library()

    def test_check_omnivoice_directory_errors_have_no_paths_and_handle_access_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-omni-errors-") as temp:
            directory = Path(temp)
            with mock.patch.object(generation.os, "scandir", side_effect=PermissionError("gesperrt")):
                with self.assertRaises(ValueError) as ctx:
                    generation.check_omnivoice_directory(directory)
            self.assertNotIn(str(directory), str(ctx.exception))
            missing = directory / "missing"
            with self.assertRaises(ValueError) as ctx:
                generation.check_omnivoice_directory(missing)
            self.assertNotIn(str(missing), str(ctx.exception))

            class _UnreadableEntry:
                name = "ggml-base.dll"

                def is_symlink(self):
                    raise PermissionError("gesperrt")

                def is_file(self):
                    return True

            with mock.patch.object(generation.os, "scandir", return_value=[_UnreadableEntry()]):
                with self.assertRaises(ValueError) as ctx:
                    generation.check_omnivoice_directory(directory)
            self.assertNotIn(str(directory), str(ctx.exception))
            self.assertIn("ggml-base.dll", str(ctx.exception))


class QwenCandidateContractTests(unittest.TestCase):
    def _versions(self) -> dict[str, str]:
        return {
            "realtimetts": generation.QWEN_REALTIMETTS_VERSION,
            "realtimetts-qwen-native": generation.QWEN_NATIVE_VERSION,
        }

    def test_qwen_candidate_library_returns_none_without_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-cand-") as temp:
            root = Path(temp)
            directory = root / "bin" / "qwen-cuda"
            hashes = _write_candidate_dlls(directory)
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, hashes, flag=False)
                self.assertIsNone(generation.qwen_candidate_library())
                stack.enter_context(mock.patch.dict(
                    os.environ, {generation.QWEN_CANDIDATE_ENV: ""}, clear=False,
                ))
                self.assertIsNone(generation.qwen_candidate_library())
                stack.enter_context(mock.patch.dict(
                    os.environ, {generation.QWEN_CANDIDATE_ENV: "1"}, clear=False,
                ))
                self.assertEqual(
                    generation.qwen_candidate_library(), (directory / "qwen.dll").resolve(),
                )

    def test_qwen_candidate_library_requires_full_hash_list_and_all_dlls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-hashes-") as temp:
            root = Path(temp)
            directory = root / "bin" / "qwen-cuda"
            hashes = _write_candidate_dlls(directory)
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, {}, flag=True)
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                incomplete = dict(hashes)
                incomplete.pop("ggml-cpu.dll")
                stack.enter_context(mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", incomplete))
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                wrong = dict(hashes)
                wrong["ggml-cuda.dll"] = "0" * 64
                stack.enter_context(mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", wrong))
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                stack.enter_context(mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", hashes))
                self.assertEqual(
                    generation.qwen_candidate_library(), (directory / "qwen.dll").resolve(),
                )
                (directory / "ggml-base.dll").unlink()
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()

    def test_qwen_candidate_library_hashes_fresh_and_rejects_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-fresh-") as temp:
            root = Path(temp)
            directory = root / "bin" / "qwen-cuda"
            hashes = _write_candidate_dlls(directory)
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, hashes, flag=True)
                target = directory / "qwen.dll"
                self.assertEqual(generation.qwen_candidate_library(), target.resolve())
                stat = target.stat()
                original = target.read_bytes()
                replacement = bytes([original[0] ^ 0xFF]) + original[1:]
                self.assertEqual(len(replacement), len(original))
                target.write_bytes(replacement)
                os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                target.write_bytes(original)
                os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(generation.qwen_candidate_library(), target.resolve())
                with mock.patch.object(Path, "is_symlink", new=lambda self: self.name == "qwen.dll"):
                    with self.assertRaises(ValueError):
                        generation.qwen_candidate_library()

    def test_qwen_candidate_library_ignores_foreign_env_and_rejects_symlinked_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-env-") as temp:
            root = Path(temp)
            foreign = root / "foreign"
            hashes = _write_candidate_dlls(foreign)
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, hashes, flag=True)
                stack.enter_context(mock.patch.dict(os.environ, {
                    "QWENTTS_CPP_LIBRARY": str(foreign / "qwen.dll"),
                    "QWEN_LIBRARY_PATH": str(foreign / "qwen.dll"),
                }, clear=False))
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                candidate_dir = root / "bin" / "qwen-cuda"
                _write_candidate_dlls(candidate_dir)
                self.assertEqual(
                    generation.qwen_candidate_library(), (candidate_dir / "qwen.dll").resolve(),
                )
                # A symlinked candidate directory must not be accepted as the local folder.
                import shutil
                shutil.rmtree(candidate_dir)
                try:
                    os.symlink(foreign, candidate_dir, target_is_directory=True)
                except (OSError, NotImplementedError):
                    return
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()

    def test_qwen_identity_uses_candidate_files_and_reports_hashes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-identity-") as temp:
            root = Path(temp)
            candidate_dir = root / "bin" / "qwen-cuda"
            candidate_hashes = _write_candidate_dlls(candidate_dir)
            fake_module = _fake_qwen_module(root)
            wheel_lib = root / "wheel" / "qwentts_cpp" / "lib"
            (wheel_lib / "qwen.dll").write_bytes(b"wheel-qwen")
            (wheel_lib / "ggml-cuda.dll").write_bytes(b"wheel-cuda")
            wheel_qwen_hash = hashlib.sha256((wheel_lib / "qwen.dll").read_bytes()).hexdigest()
            wheel_cuda_hash = hashlib.sha256((wheel_lib / "ggml-cuda.dll").read_bytes()).hexdigest()
            versions = self._versions()
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, candidate_hashes, flag=True)
                stack.enter_context(mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}))
                stack.enter_context(mock.patch.object(
                    generation.importlib.metadata, "version", side_effect=lambda name: versions[name],
                ))
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                stack.enter_context(mock.patch.object(generation, "QWEN_DLL_SHA256", wheel_qwen_hash))
                stack.enter_context(mock.patch.object(generation, "QWEN_GGML_CUDA_SHA256", wheel_cuda_hash))
                identity = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(identity["verified"], identity)
                self.assertEqual(identity["build"], generation.QWEN_CANDIDATE_BUILD)
                self.assertEqual(identity["abi"], generation.QWEN_ABI)
                self.assertTrue(identity["candidate"])
                self.assertEqual(identity["library_path"], "bin/qwen-cuda/qwen.dll")
                self.assertEqual(identity["qwen_dll_sha256"], candidate_hashes["qwen.dll"])
                self.assertEqual(identity["ggml_cuda_sha256"], candidate_hashes["ggml-cuda.dll"])
                self.assertEqual(identity["candidate_dll_sha256"], candidate_hashes)
                self.assertNotEqual(identity["qwen_dll_sha256"], wheel_qwen_hash)
                (candidate_dir / "ggml-cpu.dll").unlink()
                missing = generation.runtime_identity({"engine": "qwen"})
                self.assertFalse(missing["verified"], missing)
                self.assertTrue(any("Qwen-Kandidat" in error for error in missing["errors"]))
                _write_candidate_dlls(candidate_dir)
                with mock.patch.object(generation, "_qwen_verified", None):
                    fake_module.QT_ABI_VERSION = generation.QWEN_ABI - 1
                    wrong_abi = generation.runtime_identity({"engine": "qwen"})
                    self.assertFalse(wrong_abi["verified"], wrong_abi)
                    self.assertTrue(any("ABI" in error for error in wrong_abi["errors"]))
                with mock.patch.object(generation, "_qwen_verified", None), \
                        mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", {}):
                    unknown = generation.runtime_identity({"engine": "qwen"})
                    self.assertFalse(unknown["verified"], unknown)
                    self.assertTrue(any("Qwen-Kandidat" in error for error in unknown["errors"]))

    def test_qwen_identity_cache_separates_candidate_and_wheel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-cache-") as temp:
            root = Path(temp)
            candidate_dir = root / "bin" / "qwen-cuda"
            candidate_hashes = _write_candidate_dlls(candidate_dir)
            fake_module = _fake_qwen_module(root)
            wheel_lib = root / "wheel" / "qwentts_cpp" / "lib"
            (wheel_lib / "qwen.dll").write_bytes(b"wheel-qwen")
            (wheel_lib / "ggml-cuda.dll").write_bytes(b"wheel-cuda")
            wheel_qwen_hash = hashlib.sha256((wheel_lib / "qwen.dll").read_bytes()).hexdigest()
            wheel_cuda_hash = hashlib.sha256((wheel_lib / "ggml-cuda.dll").read_bytes()).hexdigest()
            versions = self._versions()
            with contextlib.ExitStack() as stack:
                _candidate_patches(stack, root, candidate_hashes, flag=False)
                stack.enter_context(mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}))
                stack.enter_context(mock.patch.object(
                    generation.importlib.metadata, "version", side_effect=lambda name: versions[name],
                ))
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                stack.enter_context(mock.patch.object(generation, "QWEN_DLL_SHA256", wheel_qwen_hash))
                stack.enter_context(mock.patch.object(generation, "QWEN_GGML_CUDA_SHA256", wheel_cuda_hash))
                original = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(original["verified"], original)
                self.assertEqual(original["build"], generation.QWEN_BUILD)
                self.assertEqual(original["qwen_dll_sha256"], wheel_qwen_hash)
                self.assertNotIn("candidate", original)
                with mock.patch.dict(os.environ, {generation.QWEN_CANDIDATE_ENV: "1"}, clear=False):
                    candidate = generation.runtime_identity({"engine": "qwen"})
                    self.assertTrue(candidate["verified"], candidate)
                    self.assertEqual(candidate["build"], generation.QWEN_CANDIDATE_BUILD)
                    self.assertTrue(candidate["candidate"])
                    self.assertEqual(candidate["qwen_dll_sha256"], candidate_hashes["qwen.dll"])
                    self.assertNotEqual(candidate, original)
                again = generation.runtime_identity({"engine": "qwen"})
                self.assertEqual(again, original)
                (candidate_dir / "ggml-cuda.dll").write_bytes(b"candidate-tampered")
                with mock.patch.dict(os.environ, {generation.QWEN_CANDIDATE_ENV: "1"}, clear=False):
                    tampered = generation.runtime_identity({"engine": "qwen"})
                    self.assertFalse(tampered["verified"], tampered)
                self.assertEqual(generation.runtime_identity({"engine": "qwen"}), original)

    def test_qwen_identity_candidate_without_confirmed_hash_list_is_unverified(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-unconfirmed-") as temp:
            root = Path(temp)
            candidate_dir = root / "bin" / "qwen-cuda"
            _write_candidate_dlls(candidate_dir)
            fake_module = _fake_qwen_module(root)
            versions = self._versions()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(generation, "ROOT", root))
                stack.enter_context(mock.patch.dict(
                    os.environ, {
                        generation.QWEN_CANDIDATE_ENV: "1",
                        "QWENTTS_CPP_CUDA_LIBRARY_PATH": "",
                        "QWENTTS_CPP_LIBRARY": "",
                        "QWEN_LIBRARY_PATH": "",
                    },
                    clear=False,
                ))
                stack.enter_context(mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}))
                stack.enter_context(mock.patch.object(
                    generation.importlib.metadata, "version", side_effect=lambda name: versions[name],
                ))
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                stack.enter_context(mock.patch.object(generation, "QWEN_CANDIDATE_SHA256", {}))
                with self.assertRaises(ValueError):
                    generation.qwen_candidate_library()
                identity = generation.runtime_identity({"engine": "qwen"})
                self.assertFalse(identity["verified"], identity)
                self.assertTrue(any("Qwen-Kandidat" in error for error in identity["errors"]))


    def test_qwen_original_identity_rejects_binding_env_overrides_before_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-env-orig-") as temp:
            root = Path(temp)
            candidate_dir = root / "bin" / "qwen-cuda"
            candidate_hashes = _write_candidate_dlls(candidate_dir)
            fake_module = _fake_qwen_module(root)
            wheel_lib = root / "wheel" / "qwentts_cpp" / "lib"
            (wheel_lib / "qwen.dll").write_bytes(b"wheel-qwen")
            (wheel_lib / "ggml-cuda.dll").write_bytes(b"wheel-cuda")
            wheel_qwen_hash = hashlib.sha256((wheel_lib / "qwen.dll").read_bytes()).hexdigest()
            wheel_cuda_hash = hashlib.sha256((wheel_lib / "ggml-cuda.dll").read_bytes()).hexdigest()
            versions = self._versions()
            override_envs = (
                "QWENTTS_CPP_CUDA_LIBRARY_PATH",
                "QWENTTS_CPP_LIBRARY",
                "QWEN_LIBRARY_PATH",
            )
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(
                    os.environ, {name: "" for name in override_envs}, clear=False,
                ))
                _candidate_patches(stack, root, candidate_hashes, flag=False)
                stack.enter_context(mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}))
                stack.enter_context(mock.patch.object(
                    generation.importlib.metadata, "version", side_effect=lambda name: versions[name],
                ))
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                stack.enter_context(mock.patch.object(generation, "QWEN_DLL_SHA256", wheel_qwen_hash))
                stack.enter_context(mock.patch.object(generation, "QWEN_GGML_CUDA_SHA256", wheel_cuda_hash))
                original = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(original["verified"], original)
                secret = str(root / "foreign" / "qwen.dll")
                for name in override_envs:
                    with self.subTest(env=name):
                        with mock.patch.dict(os.environ, {name: secret}, clear=False):
                            blocked = generation.runtime_identity({"engine": "qwen"})
                            self.assertFalse(blocked["verified"], blocked)
                            message = " ".join(blocked["errors"])
                            self.assertTrue(message)
                            self.assertNotIn(secret, message)
                            self.assertNotIn(str(root), message)
                            with self.assertRaises(ValueError) as ctx:
                                generation.qwen_candidate_library()
                            self.assertNotIn(secret, str(ctx.exception))
                            self.assertNotIn(str(root), str(ctx.exception))
                        self.assertEqual(generation.runtime_identity({"engine": "qwen"}), original)

    def test_qwen_candidate_ignores_library_overrides_and_rejects_cuda_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-qwen-env-cand-") as temp:
            root = Path(temp)
            candidate_dir = root / "bin" / "qwen-cuda"
            candidate_hashes = _write_candidate_dlls(candidate_dir)
            fake_module = _fake_qwen_module(root)
            wheel_lib = root / "wheel" / "qwentts_cpp" / "lib"
            (wheel_lib / "qwen.dll").write_bytes(b"wheel-qwen")
            (wheel_lib / "ggml-cuda.dll").write_bytes(b"wheel-cuda")
            wheel_qwen_hash = hashlib.sha256((wheel_lib / "qwen.dll").read_bytes()).hexdigest()
            wheel_cuda_hash = hashlib.sha256((wheel_lib / "ggml-cuda.dll").read_bytes()).hexdigest()
            versions = self._versions()
            override_envs = (
                "QWENTTS_CPP_CUDA_LIBRARY_PATH",
                "QWENTTS_CPP_LIBRARY",
                "QWEN_LIBRARY_PATH",
            )
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(
                    os.environ, {name: "" for name in override_envs}, clear=False,
                ))
                _candidate_patches(stack, root, candidate_hashes, flag=True)
                stack.enter_context(mock.patch.dict(sys.modules, {"qwentts_cpp": fake_module}))
                stack.enter_context(mock.patch.object(
                    generation.importlib.metadata, "version", side_effect=lambda name: versions[name],
                ))
                stack.enter_context(mock.patch.object(generation, "_qwen_verified", None))
                stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))
                stack.enter_context(mock.patch.object(generation, "QWEN_DLL_SHA256", wheel_qwen_hash))
                stack.enter_context(mock.patch.object(generation, "QWEN_GGML_CUDA_SHA256", wheel_cuda_hash))
                candidate = generation.runtime_identity({"engine": "qwen"})
                self.assertTrue(candidate["verified"], candidate)
                library = (candidate_dir / "qwen.dll").resolve()
                self.assertEqual(generation.qwen_candidate_library(), library)
                secret = str(root / "foreign" / "qwen.dll")
                for name in ("QWENTTS_CPP_LIBRARY", "QWEN_LIBRARY_PATH"):
                    with self.subTest(env=name):
                        with mock.patch.dict(os.environ, {name: secret}, clear=False):
                            self.assertEqual(generation.runtime_identity({"engine": "qwen"}), candidate)
                            self.assertEqual(generation.qwen_candidate_library(), library)
                with mock.patch.dict(
                    os.environ, {"QWENTTS_CPP_CUDA_LIBRARY_PATH": secret}, clear=False,
                ):
                    blocked = generation.runtime_identity({"engine": "qwen"})
                    self.assertFalse(blocked["verified"], blocked)
                    message = " ".join(blocked["errors"])
                    self.assertTrue(message)
                    self.assertNotIn(secret, message)
                    self.assertNotIn(str(root), message)
                    with self.assertRaises(ValueError) as ctx:
                        generation.qwen_candidate_library()
                    self.assertNotIn(secret, str(ctx.exception))
                    self.assertNotIn(str(root), str(ctx.exception))
                self.assertEqual(generation.runtime_identity({"engine": "qwen"}), candidate)
                self.assertEqual(generation.qwen_candidate_library(), library)


if __name__ == "__main__":
    unittest.main(verbosity=2)
