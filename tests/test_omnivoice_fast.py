"""Fixtures for the OmniVoice Fast runtime (no GPU, no real child start).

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
SHARED_FILES = generation.OMNIVOICE_FAST_SHARED_FILES
SHARED_DATA = {name: b"shared-" + name.encode("ascii") for name in SHARED_FILES}


def _write_manifest(directory: Path, names: tuple[str, ...]) -> str:
    lines = [
        f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}"
        for name in names
    ]
    manifest = directory / "checksums.sha256"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return hashlib.sha256(manifest.read_bytes()).hexdigest()


def _layout(root: Path) -> dict:
    support_dir = root / "bin" / "omnivoice" / "shared"
    runtime_dir = root / "bin" / "omnivoice" / "runtime"
    plugin_dir = root / "bin" / "omnivoice" / "cuda"
    for directory in (support_dir, runtime_dir, plugin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    for name, data in SHARED_DATA.items():
        (support_dir / name).write_bytes(data)
    shared_hashes = {
        name: hashlib.sha256((support_dir / name).read_bytes()).hexdigest()
        for name in SHARED_FILES
    }
    (runtime_dir / EXE_CLI).write_bytes(b"fast-cli")
    (runtime_dir / EXE_SERVER).write_bytes(b"fast-server")
    for name in FAST_DLLS:
        (runtime_dir / name).write_bytes(b"vc-runtime-" + name.encode("ascii"))
    plugin = plugin_dir / "ggml-cuda.dll"
    plugin.write_bytes(b"cuda-plugin")
    base = root / "base.gguf"
    tokenizer = root / "tokenizer.gguf"
    base.write_bytes(b"base")
    tokenizer.write_bytes(b"tokenizer")
    fast_hashes = {
        name: hashlib.sha256((runtime_dir / name).read_bytes()).hexdigest()
        for name in FAST_FILES
    }
    return {
        "root": root,
        "support_dir": support_dir,
        "runtime_dir": runtime_dir,
        "configured_exe": runtime_dir / EXE_CLI,
        "configured_server": runtime_dir / EXE_SERVER,
        "fast_exe": runtime_dir / EXE_CLI,
        "fast_server": runtime_dir / EXE_SERVER,
        "fast_hashes": fast_hashes,
        "fast_manifest_hash": _write_manifest(runtime_dir, FAST_FILES),
        "shared_hashes": shared_hashes,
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
            "binary": str(info["configured_exe"]),
            "server_binary": str(info["configured_server"]),
            "base": str(info["base"]),
            "tokenizer": str(info["tokenizer"]),
            "languages": [{"code": "de", "name": "German"}],
            "voices": [{"id": "narrator_female", "instruct": "female", "seed": 4242}],
        },
    }


def _patches(stack: contextlib.ExitStack, info: dict, *, fast_pins: bool = True) -> None:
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
        generation, "OMNIVOICE_FAST_SHARED_SHA256",
        info["shared_hashes"] if fast_pins else {},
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

    def test_fast_is_default_without_original_executables_or_manifest(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            identity = generation.runtime_identity(self.model)
        self.assertTrue(identity["verified"], identity)
        self.assertTrue(identity["fast"])
        self.assertEqual(identity["build"], self.info["build"])
        self.assertEqual(Path(identity["binary"]).resolve(), self.info["fast_exe"].resolve())
        self.assertTrue(self.info["fast_exe"].is_file())
        self.assertFalse((self.info["support_dir"] / EXE_CLI).exists())
        self.assertFalse((self.info["support_dir"] / EXE_SERVER).exists())
        self.assertFalse((self.info["support_dir"] / "checksums.sha256").exists())

    def test_placeholders_fail_closed_with_clear_errors(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info, fast_pins=False)
            identity = generation.runtime_identity(self.model)
        self.assertFalse(identity["verified"], identity)
        message = " ".join(identity["errors"])
        self.assertIn("kein geprüfter SHA-256-Pin", message)
        self.assertIn("Build-Kennung fehlt", message)

    def test_verified_fast_identity_and_exact_directories(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            identity = generation.runtime_identity(self.model)
            self.assertTrue(identity["verified"], identity)
            self.assertTrue(identity["fast"])
            self.assertEqual(identity["build"], self.info["build"])
            self.assertEqual(Path(identity["binary"]).resolve(), self.info["fast_exe"].resolve())
            self.assertEqual(set(identity["runtime_sha256"]), set(FAST_FILES))
            self.assertEqual(set(identity["shared_sha256"]), set(SHARED_FILES))
            self.assertEqual(identity["shared_sha256"], self.info["shared_hashes"])
            self.assertEqual(identity["cuda_plugin"], {"verified": True, "sha256": self.info["plugin_hash"]})

            (self.info["runtime_dir"] / "extra.dll").write_bytes(b"foreign")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any("unerwartete Datei" in error for error in broken["errors"]))
            (self.info["runtime_dir"] / "extra.dll").unlink()

            (self.info["support_dir"] / "ggml-extra.dll").write_bytes(b"foreign")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any("ggml-extra.dll" in error for error in broken["errors"]))
            (self.info["support_dir"] / "ggml-extra.dll").unlink()

            dll_path = self.info["runtime_dir"] / FAST_DLLS[0]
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

    def test_shared_vulkan_tamper_fails_closed(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            identity = generation.runtime_identity(self.model)
            self.assertTrue(identity["verified"], identity)
            shared_vulkan = self.info["support_dir"] / "ggml-vulkan.dll"
            original = shared_vulkan.read_bytes()
            stat = shared_vulkan.stat()
            shared_vulkan.write_bytes(b"tampered-shared-vulkan")
            broken = generation.runtime_identity(self.model)
            self.assertFalse(broken["verified"], broken)
            self.assertTrue(any("ggml-vulkan.dll" in error for error in broken["errors"]))
            self.assertTrue(any("Build-Hash weicht ab" in error for error in broken["errors"]))
            # Same size and restored mtime: a fresh check must still hash the bytes.
            replacement = bytes([original[0] ^ 0xFF]) + original[1:]
            shared_vulkan.write_bytes(replacement)
            os.utime(shared_vulkan, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            fresh = generation.verify_omnivoice_runtime(
                self.model, root=self.info["root"], fresh=True,
            )
            self.assertFalse(fresh["verified"], fresh)
            self.assertTrue(any("ggml-vulkan.dll" in error for error in fresh["errors"]))

    def test_shared_missing_extra_and_subdirectory_are_rejected(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            self.assertTrue(generation.runtime_identity(self.model)["verified"])
            shared_base = self.info["support_dir"] / "ggml-base.dll"
            original = shared_base.read_bytes()
            shared_base.unlink()
            missing = generation.runtime_identity(self.model)
            self.assertFalse(missing["verified"], missing)
            self.assertTrue(any("ggml-base.dll" in error for error in missing["errors"]))
            shared_base.write_bytes(original)

            extra = self.info["support_dir"] / "foreign.bin"
            extra.write_bytes(b"extra")
            with_extra = generation.runtime_identity(self.model)
            self.assertFalse(with_extra["verified"], with_extra)
            self.assertTrue(any("foreign.bin" in error for error in with_extra["errors"]))
            extra.unlink()
            self.assertTrue(generation.runtime_identity(self.model)["verified"])

            subdir = self.info["support_dir"] / "nested"
            subdir.mkdir()
            with_subdir = generation.runtime_identity(self.model)
            self.assertFalse(with_subdir["verified"], with_subdir)
            self.assertTrue(any("Unterordner" in error for error in with_subdir["errors"]))
            subdir.rmdir()
            self.assertTrue(generation.runtime_identity(self.model)["verified"])


class OmniVoiceFastAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="realtts-omni-fast-adapter-")
        self.addCleanup(self.tmp.cleanup)
        self.info = _layout(Path(self.tmp.name))
        self.model = _model(self.info)

    def test_load_uses_fast_pair_and_support_cwd(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info)
            adapter = OmniVoiceAdapter(self.model)
            self.addCleanup(adapter.unload)
            with mock.patch.object(adapter, "_start_server", return_value=True):
                adapter.load(self.info["root"])
            self.assertTrue(adapter._loaded)
            self.assertEqual(adapter._binary.resolve(), self.info["fast_exe"].resolve())
            self.assertEqual(adapter._server_binary.resolve(), self.info["fast_server"].resolve())
            self.assertEqual(adapter._runtime_cwd.resolve(), self.info["support_dir"].resolve())
            self.assertEqual(
                adapter._child_runtime_cwd(self.info["runtime_dir"]).resolve(),
                self.info["support_dir"].resolve(),
            )
            env = adapter._build_child_env("vulkan", self.info["root"])
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(self.info["support_dir"].resolve()))
            self.assertEqual(env["GGML_BACKEND"], "Vulkan0")
            self.assertNotIn("GGML_BACKEND_PATH", env)

    def test_invalid_fast_install_raises_before_popen(self) -> None:
        with contextlib.ExitStack() as stack:
            _patches(stack, self.info, fast_pins=False)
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
        fast_dir = source / "bin" / "omnivoice" / "runtime"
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
            f"bin/omnivoice/runtime/{name}" for name in (*FAST_FILES, "checksums.sha256")
        ]
        return source, tracked

    def _shared_source(self) -> tuple[Path, list[str], Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory(prefix="realtts-fast-shared-pkg-")
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name)
        (source / "app" / "core").mkdir(parents=True)
        shared_dir = source / "bin" / "omnivoice" / "shared"
        shared_dir.mkdir(parents=True)
        for name, data in SHARED_DATA.items():
            (shared_dir / name).write_bytes(data)
        shared_hashes = {
            name: hashlib.sha256(data).hexdigest() for name, data in SHARED_DATA.items()
        }
        generation_text = (
            "# test fixture\n"
            f"OMNIVOICE_FAST_SHARED_SHA256 = {shared_hashes!r}\n"
        )
        (source / "app" / "core" / "generation.py").write_text(generation_text, encoding="utf-8")
        tracked = [f"bin/omnivoice/shared/{name}" for name in SHARED_FILES]
        return source, tracked, shared_dir, shared_hashes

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

    def test_complete_shared_bundle_passes_and_tamper_fails(self) -> None:
        source, tracked, shared_dir, _hashes = self._shared_source()
        spec = package_release.BUNDLE_SPECS["omnivoice_fast_shared"]
        package_release._validate_bundle(
            source, tracked, "omnivoice_fast_shared", spec, False,
        )
        (shared_dir / "ggml-vulkan.dll").write_bytes(b"tampered-shared-vulkan")
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source, tracked, "omnivoice_fast_shared", spec, False,
            )
        message = str(ctx.exception)
        self.assertIn("SHA-256-Prüfung fehlgeschlagen", message)
        self.assertIn("bin/omnivoice/shared/ggml-vulkan.dll", message)

    def test_shared_bundle_missing_extra_and_pins_are_rejected(self) -> None:
        spec = package_release.BUNDLE_SPECS["omnivoice_fast_shared"]

        source, tracked, shared_dir, _hashes = self._shared_source()
        (shared_dir / "ggml-base.dll").unlink()
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source, tracked, "omnivoice_fast_shared", spec, False,
            )
        self.assertIn("unvollständig", str(ctx.exception))
        self.assertIn("bin/omnivoice/shared/ggml-base.dll", str(ctx.exception))

        source2, tracked2, shared_dir2, _hashes2 = self._shared_source()
        extra_rel = "bin/omnivoice/shared/extra.dll"
        (shared_dir2 / "extra.dll").write_bytes(b"extra")
        tracked2.append(extra_rel)
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source2, tracked2, "omnivoice_fast_shared", spec, False,
            )
        self.assertIn("unerwartete Dateien", str(ctx.exception))
        self.assertIn(extra_rel, str(ctx.exception))

        source3, tracked3, shared_dir3, _hashes3 = self._shared_source()
        (shared_dir3 / "nested").mkdir()
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source3, tracked3, "omnivoice_fast_shared", spec, False,
            )
        self.assertIn("Unterordner", str(ctx.exception))

        source4, tracked4, _shared_dir4, _hashes4 = self._shared_source()
        (source4 / "app" / "core" / "generation.py").write_text(
            "OMNIVOICE_FAST_SHARED_SHA256 = {}\n", encoding="utf-8",
        )
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundle(
                source4, tracked4, "omnivoice_fast_shared", spec, False,
            )
        message = str(ctx.exception)
        self.assertIn("OMNIVOICE_FAST_SHARED_SHA256", message)
        self.assertIn("muss genau die Dateien", message)

    def test_shared_bundle_missing_when_fast_runtime_present_is_rejected(self) -> None:
        source, tracked = self._source(pins=True)
        shared_hashes = {
            name: hashlib.sha256(data).hexdigest() for name, data in SHARED_DATA.items()
        }
        generation_path = source / "app" / "core" / "generation.py"
        generation_text = generation_path.read_text(encoding="utf-8")
        generation_text += f"OMNIVOICE_FAST_SHARED_SHA256 = {shared_hashes!r}\n"
        generation_path.write_text(generation_text, encoding="utf-8")
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release._validate_bundles(source, tracked)
        message = str(ctx.exception)
        self.assertIn("bin/omnivoice/shared", message)
        self.assertIn("unvollständig", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
