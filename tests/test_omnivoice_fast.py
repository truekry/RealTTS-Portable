"""Fixtures for the opt-in OmniVoice Fast overlay (no GPU, no real child start).

Run: python tests/test_omnivoice_fast.py
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import package_release  # noqa: E402
from core import generation  # noqa: E402
from engines.base import EngineError  # noqa: E402
from engines.omnivoice_adapter import OmniVoiceAdapter  # noqa: E402

EXE_CLI = "omnivoice-tts-windows-x86_64.exe"
EXE_SERVER = "tts-server-windows-x86_64.exe"
FAST_DLLS = (
    "msvcp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "vcomp140.dll",
)
FAST_FILES = (EXE_CLI, EXE_SERVER, *FAST_DLLS)


def _write_manifest(directory: Path, names: tuple[str, ...]) -> str:
    lines = [
        f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}"
        for name in names
    ]
    manifest = directory / "checksums.sha256"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return hashlib.sha256(manifest.read_bytes()).hexdigest()


def _layout(root: Path) -> dict:
    omni_dir = root / "bin" / "omnivoice"
    fast_dir = root / "bin" / "omnivoice-fast"
    plugin_dir = root / "bin" / "omnivoice-cuda"
    for directory in (omni_dir, fast_dir, plugin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    (omni_dir / EXE_CLI).write_bytes(b"original-cli")
    (omni_dir / EXE_SERVER).write_bytes(b"original-server")
    (fast_dir / EXE_CLI).write_bytes(b"fast-cli")
    (fast_dir / EXE_SERVER).write_bytes(b"fast-server")
    for name in FAST_DLLS:
        vc_bytes = b"vc-runtime-" + name.encode("ascii")
        (omni_dir / name).write_bytes(vc_bytes)
        (fast_dir / name).write_bytes(vc_bytes)
    plugin = plugin_dir / "ggml-cuda.dll"
    plugin.write_bytes(b"cuda-plugin")
    base = root / "base.gguf"
    tokenizer = root / "tokenizer.gguf"
    base.write_bytes(b"base")
    tokenizer.write_bytes(b"tokenizer")
    fast_hashes = {
        name: hashlib.sha256((fast_dir / name).read_bytes()).hexdigest()
        for name in FAST_FILES
    }
    return {
        "root": root,
        "omni_dir": omni_dir,
        "fast_dir": fast_dir,
        "orig_exe": omni_dir / EXE_CLI,
        "orig_server": omni_dir / EXE_SERVER,
        "fast_exe": fast_dir / EXE_CLI,
        "fast_server": fast_dir / EXE_SERVER,
        "orig_hashes": {
            EXE_CLI: hashlib.sha256((omni_dir / EXE_CLI).read_bytes()).hexdigest(),
            EXE_SERVER: hashlib.sha256((omni_dir / EXE_SERVER).read_bytes()).hexdigest(),
        },
        "fast_hashes": fast_hashes,
        "orig_manifest_hash": _write_manifest(omni_dir, FAST_FILES),
        "fast_manifest_hash": _write_manifest(fast_dir, FAST_FILES),
        "plugin": plugin,
        "plugin_hash": hashlib.sha256(plugin.read_bytes()).hexdigest(),
        "build": "fixture fast build",
        "base": base,
        "tokenizer": tokenizer,
    }


def _model(info: dict) -> dict:
    return {
        "id": "omnivoice-fixture",
        "engine": "omnivoice",
        "omnivoice": {
            "binary": str(info["orig_exe"]),
            "server_binary": str(info["orig_server"]),
            "base": str(info["base"]),
            "tokenizer": str(info["tokenizer"]),
            "languages": [{"code": "de", "name": "German"}],
            "voices": [{"id": "narrator_female", "instruct": "female", "seed": 4242}],
        },
    }


def _patches(stack: contextlib.ExitStack, info: dict, *, fast_pins: bool = True) -> None:
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_BINARY_SHA256", info["orig_hashes"]))
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_MANIFEST_SHA256", info["orig_manifest_hash"]))
    stack.enter_context(mock.patch.object(generation, "OMNIVOICE_CUDA_PLUGIN_SHA256", info["plugin_hash"]))
    stack.enter_context(mock.patch.object(
        generation, "OMNIVOICE_FAST_BINARY_SHA256",
        info["fast_hashes"] if fast_pins else {},
    ))
    stack.enter_context(mock.patch.object(
        generation, "OMNIVOICE_FAST_MANIFEST_SHA256",
        info["fast_manifest_hash"] if fast_pins else "",
    ))
    stack.enter_context(mock.patch.object(
        generation, "OMNIVOICE_FAST_BUILD", info["build"] if fast_pins else "",
    ))
    stack.enter_context(mock.patch.dict(generation._omnivoice_cache, {}, clear=True))
    stack.enter_context(mock.patch.dict(generation._hash_cache, {}, clear=True))


class OmniVoiceFastGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-fast-")
        self.addCleanup(self.tmp.cleanup)
        self.info = _layout(Path(self.tmp.name))
        self.model = _model(self.info)

    def test_without_opt_in_original_identity_is_unchanged(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            stack.enter_context(mock.patch.dict(os.environ, {}, clear=False))
            os.environ.pop(generation.OMNIVOICE_FAST_ENV, None)
            identity = generation.runtime_identity(self.model)
        self.assertTrue(identity["verified"], identity)
        self.assertEqual(identity["build"], generation.OMNIVOICE_BUILD)
        self.assertNotIn("fast", identity)
        self.assertEqual(identity["binary_sha256"], self.info["orig_hashes"][EXE_CLI])

    def test_placeholders_fail_closed_with_clear_errors(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info, fast_pins=False)
            stack.enter_context(mock.patch.dict(os.environ, {generation.OMNIVOICE_FAST_ENV: "1"}, clear=False))
            identity = generation.runtime_identity(self.model)
        self.assertFalse(identity["verified"], identity)
        message = " ".join(identity["errors"])
        self.assertIn("kein geprüfter SHA-256-Pin", message)
        self.assertIn("Build-Kennung fehlt", message)

    def test_verified_fast_identity_and_exact_directories(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            stack.enter_context(mock.patch.dict(os.environ, {generation.OMNIVOICE_FAST_ENV: "1"}, clear=False))
            identity = generation.runtime_identity(self.model)
            self.assertTrue(identity["verified"], identity)
            self.assertTrue(identity["fast"])
            self.assertEqual(identity["build"], self.info["build"])
            self.assertEqual(Path(identity["binary"]).resolve(), self.info["fast_exe"].resolve())
            self.assertEqual(set(identity["runtime_sha256"]), set(FAST_FILES))
            self.assertEqual(identity["cuda_plugin"], {"verified": True, "sha256": self.info["plugin_hash"]})

            (self.info["fast_dir"] / "extra.dll").write_bytes(b"foreign")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any("unerwartete Datei" in error for error in broken["errors"]))
            (self.info["fast_dir"] / "extra.dll").unlink()

            (self.info["omni_dir"] / "ggml-extra.dll").write_bytes(b"foreign")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            (self.info["omni_dir"] / "ggml-extra.dll").unlink()

            dll_path = self.info["fast_dir"] / FAST_DLLS[0]
            dll_original = dll_path.read_bytes()
            dll_path.write_bytes(b"tampered-vc-runtime")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any(FAST_DLLS[0] in error for error in broken["errors"]))
            dll_path.write_bytes(dll_original)

            dll_path.unlink()
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            dll_path.write_bytes(dll_original)

            self.info["fast_exe"].write_bytes(b"fast-cli-tampered")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any("Build-Hash weicht ab" in error for error in broken["errors"]))


class OmniVoiceFastAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-fast-adapter-")
        self.addCleanup(self.tmp.cleanup)
        self.info = _layout(Path(self.tmp.name))
        self.model = _model(self.info)

    def test_load_uses_fast_pair_and_original_cwd(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            stack.enter_context(mock.patch.dict(os.environ, {generation.OMNIVOICE_FAST_ENV: "1"}, clear=False))
            adapter = OmniVoiceAdapter(self.model)
            self.addCleanup(adapter.unload)
            with mock.patch.object(adapter, "_start_server", return_value=True):
                adapter.load(self.info["root"])
            self.assertTrue(adapter._loaded)
            self.assertEqual(adapter._binary.resolve(), self.info["fast_exe"].resolve())
            self.assertEqual(adapter._server_binary.resolve(), self.info["fast_server"].resolve())
            self.assertEqual(adapter._runtime_cwd.resolve(), self.info["omni_dir"].resolve())
            self.assertEqual(
                adapter._child_runtime_cwd(self.info["fast_dir"]).resolve(),
                self.info["omni_dir"].resolve(),
            )
            env = adapter._build_child_env("vulkan", self.info["root"])
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(self.info["omni_dir"].resolve()))
            self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
            self.assertNotIn("GGML_BACKEND_PATH", env)

    def test_invalid_fast_install_raises_before_popen(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info, fast_pins=False)
            stack.enter_context(mock.patch.dict(os.environ, {generation.OMNIVOICE_FAST_ENV: "1"}, clear=False))
            adapter = OmniVoiceAdapter(self.model)
            self.addCleanup(adapter.unload)
            with mock.patch("engines.omnivoice_adapter.subprocess.Popen") as popen:
                with self.assertRaises(EngineError) as ctx:
                    adapter.load(self.info["root"])
            popen.assert_not_called()
            self.assertIn("OmniVoice-Fast", str(ctx.exception))
            self.assertFalse(adapter._loaded)

    def test_tampered_fast_install_blocks_restart(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            stack.enter_context(mock.patch.dict(os.environ, {generation.OMNIVOICE_FAST_ENV: "1"}, clear=False))
            adapter = OmniVoiceAdapter(self.model)
            self.addCleanup(adapter.unload)
            with mock.patch.object(adapter, "_start_server", return_value=True):
                adapter.load(self.info["root"])
            self.info["fast_exe"].write_bytes(b"tampered")
            with self.assertRaises(EngineError):
                adapter._verify_runtime_before_start(self.info["root"], adapter._server_binary.parent)


class OmniVoiceFastPackageTests(unittest.TestCase):
    def _source(self, *, pins: bool, manifest_override: bytes | None = None) -> tuple[Path, list[str]]:
        tmp = tempfile.TemporaryDirectory(prefix="realtts-fast-pkg-")
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name)
        (source / "app" / "core").mkdir(parents=True)
        fast_dir = source / "bin" / "omnivoice-fast"
        fast_dir.mkdir(parents=True)
        file_data = {EXE_CLI: b"cli", EXE_SERVER: b"server"}
        file_data.update({name: b"vc-" + name.encode("ascii") for name in FAST_DLLS})
        for name, data in file_data.items():
            (fast_dir / name).write_bytes(data)
        manifest_text = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in file_data.items()
        ).encode("utf-8")
        if manifest_override is not None:
            manifest_text = manifest_override
        (fast_dir / "checksums.sha256").write_bytes(manifest_text)
        exe_hashes = {name: hashlib.sha256(data).hexdigest() for name, data in file_data.items()}
        manifest_hash = hashlib.sha256(manifest_text).hexdigest()
        generation_text = (
            "Q = ''\n"
            "QWEN_CANDIDATE_SHA256 = {}\n"
            "OMNIVOICE_CUDA_PLUGIN_SHA256 = ''\n"
            + (
                f"OMNIVOICE_FAST_BINARY_SHA256 = {exe_hashes!r}\n"
                f"OMNIVOICE_FAST_MANIFEST_SHA256 = {manifest_hash!r}\n"
                if pins else
                "OMNIVOICE_FAST_BINARY_SHA256 = {}\n"
                "OMNIVOICE_FAST_MANIFEST_SHA256 = ''\n"
            )
        )
        (source / "app" / "core" / "generation.py").write_text(generation_text, encoding="utf-8")
        tracked = [
            f"bin/omnivoice-fast/{name}" for name in (*FAST_FILES, "checksums.sha256")
        ]
        return source, tracked

    def test_absent_fast_bundle_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="realtts-fast-pkg-absent-") as tmp:
            source = Path(tmp)
            (source / "app" / "core").mkdir(parents=True)
            (source / "app" / "core" / "generation.py").write_text("", encoding="utf-8")
            package_release._validate_bundle(
                source, [], "omnivoice_fast",
                package_release.BUNDLE_SPECS["omnivoice_fast"], False,
            )

    def test_placeholder_pins_block_fast_bundle(self) -> None:
        source, tracked = self._source(pins=False)
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source, tracked, "omnivoice_fast",
                package_release.BUNDLE_SPECS["omnivoice_fast"], False,
            )
        message = str(ctx.exception)
        self.assertIn("OMNIVOICE_FAST_BINARY_SHA256", message)
        self.assertIn("Bundle blockiert", message)

    def test_complete_fast_bundle_passes_and_mismatched_manifest_fails(self) -> None:
        source, tracked = self._source(pins=True)
        package_release._validate_bundle(
            source, tracked, "omnivoice_fast",
            package_release.BUNDLE_SPECS["omnivoice_fast"], False,
        )
        bad_manifest = "".join(
            f"{'0' * 64}  {name}\n" for name in FAST_FILES
        ).encode("utf-8")
        source2, tracked2 = self._source(pins=True, manifest_override=bad_manifest)
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source2, tracked2, "omnivoice_fast",
                package_release.BUNDLE_SPECS["omnivoice_fast"], False,
            )
        self.assertIn("stimmt nicht mit dem Pin", str(ctx.exception))

        incomplete_manifest = "".join(
            f"{hashlib.sha256(b'x').hexdigest()}  {name}\n" for name in FAST_FILES[:-1]
        ).encode("utf-8")
        source3, tracked3 = self._source(pins=True, manifest_override=incomplete_manifest)
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source3, tracked3, "omnivoice_fast",
                package_release.BUNDLE_SPECS["omnivoice_fast"], False,
            )
        self.assertIn("unvollständig", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
