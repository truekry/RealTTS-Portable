"""Self-tests for package_release.py (no network). Run: python tests/test_package_release.py"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "package_release.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import package_release  # noqa: E402

QWEN_BUNDLE_FILES = {
    "qwen.dll": b"test-qwen\n",
    "ggml.dll": b"test-ggml\n",
    "ggml-base.dll": b"test-ggml-base\n",
    "ggml-cpu.dll": b"test-ggml-cpu\n",
    "ggml-cuda.dll": b"test-ggml-cuda\n",
}
OMNI_PLUGIN_REL = "bin/omnivoice/cuda/ggml-cuda.dll"
OMNI_PLUGIN_BYTES = b"test-omnivoice-cuda-plugin\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bundle_pin_values() -> tuple[dict[str, str], str]:
    qwen = {name: _sha256_bytes(data) for name, data in QWEN_BUNDLE_FILES.items()}
    return qwen, _sha256_bytes(OMNI_PLUGIN_BYTES)


class PackageReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        _write(self.repo / "app/main.py", "print('ok')\n")
        _write(self.repo / "app/update.py", "# updater\n")
        _write(self.repo / "app/cacert.pem", "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
        for name in ("chapter_store", "prepared_files", "performance", "generation",
                     "audiobook_export", "audiobook_files", "audiobook_jobs", "audiobook_manifest",
                     "thermal", "epub"):
            _write(self.repo / f"app/core/{name}.py", f"# {name}\n")
        for name in ("app.js", "helpers.js", "index.html", "styles.css", "favicon.svg"):
            _write(self.repo / f"app/web/static/{name}", f"/* {name} */\n")
        _write(self.repo / "config/models.json", "{}\n")
        _write(self.repo / "config/config.yaml", "server-mode: false\n")
        _write(self.repo / "README.md", "# Release\n")
        _write(self.repo / "Start.bat", "@echo off\r\n")
        _write(self.repo / "Update.bat", "@echo off\r\n")
        _write(self.repo / "LICENSE", "MIT\n")
        for name in ("logs", "cache", "models", "voices"):
            _write(self.repo / name / ".gitkeep", "")
        git = [
            "git", "-C", str(self.repo),
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "-c", "commit.gpgsign=false",
        ]
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
        self.sha = subprocess.run(
            git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True,
        ).stdout.strip()
        # Nicht versionierte Laufzeitdaten, die nicht ins Paket gehören.
        _write(self.repo / "config/access_token.txt", "geheim\n")
        _write(self.repo / "config/settings.json", '{"user": true}\n')
        _write(self.repo / ".realtts-commit", "a" * 40 + "\n")
        _write(self.repo / "logs/app.log", "log\n")
        _write(self.repo / "cache/tmp.bin", "cache\n")
        _write(self.repo / "models/omnivoice/model.gguf", "weights\n")
        _write(self.repo / "voices/qwen/clones.json", "[]\n")
        _write(self.repo / "python_embeded/python.exe", "fake python\n")
        _write(self.repo / "python_embeded/Lib/site-packages/mod.py", "x = 1\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_bytes(self, rel: str, data: bytes) -> Path:
        path = self.repo / rel
        _write_bytes(path, data)
        return path

    def _commit_paths(self, message: str, *paths: str) -> None:
        git = [
            "git", "-C", str(self.repo),
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "-c", "commit.gpgsign=false",
        ]
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", "--", *paths], check=True)
        subprocess.run(git + ["commit", "-q", "-m", message], check=True)
        self.sha = subprocess.run(
            git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _add_bundles(self, *, qwen: bool = True, omni: bool = True, commit: bool = True) -> list[str]:
        paths: list[str] = []
        if qwen:
            for name, data in QWEN_BUNDLE_FILES.items():
                rel = f"bin/qwen/runtime/{name}"
                self._write_bytes(rel, data)
                paths.append(rel)
        if omni:
            self._write_bytes(OMNI_PLUGIN_REL, OMNI_PLUGIN_BYTES)
            paths.append(OMNI_PLUGIN_REL)
        if commit:
            self._commit_paths("add optional DLL bundles", *paths)
        return paths

    def _write_generation_pins(
        self,
        qwen: dict[str, str] | None = None,
        omni: str = "",
        shared: dict[str, str] | None = None,
    ) -> str:
        rel = "app/core/generation.py"
        text = (
            "# test fixture\n"
            f"QWEN_CANDIDATE_SHA256 = {repr(qwen or {})}\n"
            f"OMNIVOICE_CUDA_PLUGIN_SHA256 = {repr(omni)}\n"
        )
        if shared is not None:
            text += f"OMNIVOICE_FAST_SHARED_SHA256 = {repr(shared)}\n"
        _write(self.repo / rel, text)
        return rel

    @staticmethod
    def _shared_bundle_data() -> dict[str, bytes]:
        names = package_release.BUNDLE_SPECS["omnivoice_fast_shared"]["files"]
        return {name: ("shared-" + name + "\n").encode("utf-8") for name in names}

    def _add_shared_bundle(self, *, commit: bool = True) -> tuple[list[str], dict[str, str]]:
        data = self._shared_bundle_data()
        paths: list[str] = []
        for name, payload in data.items():
            rel = f"bin/omnivoice/shared/{name}"
            self._write_bytes(rel, payload)
            paths.append(rel)
        if commit:
            self._commit_paths("add shared DLL bundle", *paths)
        pins = {name: _sha256_bytes(payload) for name, payload in data.items()}
        return paths, pins

    def test_package_contains_only_tracked_files_and_python(self) -> None:
        dest = self.base / "out" / "RealTTS-Portable"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--source", str(self.repo), "--dest", str(dest), "--zip"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for rel in (
            "app/main.py", "app/update.py", "app/cacert.pem",
            "app/core/chapter_store.py", "app/core/prepared_files.py",
            "app/core/audiobook_export.py", "app/core/audiobook_files.py",
            "app/core/audiobook_jobs.py", "app/core/audiobook_manifest.py",
            "app/core/thermal.py", "app/core/epub.py",
            "app/core/performance.py", "app/core/generation.py",
            "app/web/static/app.js", "app/web/static/helpers.js",
            "app/web/static/index.html", "app/web/static/styles.css",
            "app/web/static/favicon.svg",
            "config/models.json", "config/config.yaml", "README.md",
            "Start.bat", "Update.bat", "LICENSE",
            "logs/.gitkeep", "cache/.gitkeep", "models/.gitkeep", "voices/.gitkeep",
            "python_embeded/python.exe", "python_embeded/Lib/site-packages/mod.py",
        ):
            self.assertTrue((dest / rel).is_file(), rel)
        self.assertEqual(
            (dest / "app/cacert.pem").read_text(encoding="utf-8"),
            (self.repo / "app/cacert.pem").read_text(encoding="utf-8"),
        )
        for rel in (
            "config/access_token.txt", "config/settings.json", "logs/app.log",
            "cache/tmp.bin", "models/omnivoice/model.gguf", "voices/qwen/clones.json",
        ):
            self.assertFalse((dest / rel).exists(), rel)
        self.assertEqual((dest / ".realtts-commit").read_text(encoding="utf-8").strip(), self.sha)

        # Quellordner bleibt unverändert.
        self.assertEqual((self.repo / "config/access_token.txt").read_text(encoding="utf-8"), "geheim\n")
        self.assertTrue((self.repo / "models/omnivoice/model.gguf").is_file())
        self.assertEqual((self.repo / ".realtts-commit").read_text(encoding="utf-8").strip(), "a" * 40)

        with zipfile.ZipFile(dest.parent / (dest.name + ".zip")) as archive:
            names = set(archive.namelist())
        self.assertIn("RealTTS-Portable/.realtts-commit", names)
        self.assertIn("RealTTS-Portable/app/cacert.pem", names)
        self.assertIn("RealTTS-Portable/app/core/chapter_store.py", names)
        self.assertIn("RealTTS-Portable/app/core/prepared_files.py", names)
        self.assertIn("RealTTS-Portable/app/core/audiobook_export.py", names)
        self.assertIn("RealTTS-Portable/app/core/audiobook_files.py", names)
        self.assertIn("RealTTS-Portable/app/core/epub.py", names)
        self.assertIn("RealTTS-Portable/app/core/performance.py", names)
        self.assertIn("RealTTS-Portable/app/core/generation.py", names)
        self.assertIn("RealTTS-Portable/app/web/static/helpers.js", names)
        self.assertIn("RealTTS-Portable/python_embeded/python.exe", names)
        self.assertNotIn("RealTTS-Portable/config/access_token.txt", names)
        # Keine temporären Arbeitsordner/Archive zurücklassen.
        leftovers = [p.name for p in dest.parent.iterdir() if p.name not in (dest.name, dest.name + ".zip")]
        self.assertEqual(leftovers, [])

    def test_python_embeded_cache_and_part_files_are_ignored(self) -> None:
        cache_files = (
            "python_embeded/Lib/site-packages/__pycache__/mod.cpython-312.pyc",
            "python_embeded/Lib/site-packages/__pycache__/orphan.cpython-312.pyc",
            "python_embeded/Lib/site-packages/.pytest_cache/state",
            "python_embeded/Lib/site-packages/download.part",
            "python_embeded/Lib/site-packages/upper.PYC",
        )
        for rel in cache_files:
            self._write_bytes(rel, b"cache\n")
        self._write_bytes("python_embeded/Lib/site-packages/other.py", b"y = 2\n")
        dest = self.base / "out" / "RealTTS-Portable"
        package_release.build_package(self.repo, dest, make_zip=True)
        for rel in (
            "python_embeded/Lib/site-packages/mod.py",
            "python_embeded/Lib/site-packages/other.py",
            "python_embeded/python.exe",
        ):
            self.assertTrue((dest / rel).is_file(), rel)
        for rel in cache_files:
            self.assertFalse((dest / rel).exists(), rel)
        self.assertFalse((dest / "python_embeded/Lib/site-packages/__pycache__").exists())
        self.assertFalse((dest / "python_embeded/Lib/site-packages/.pytest_cache").exists())
        with zipfile.ZipFile(dest.parent / (dest.name + ".zip")) as archive:
            names = set(archive.namelist())
        for rel in cache_files:
            self.assertNotIn(f"RealTTS-Portable/{rel}", names)
        self.assertIn("RealTTS-Portable/python_embeded/Lib/site-packages/mod.py", names)
        self.assertIn("RealTTS-Portable/python_embeded/Lib/site-packages/other.py", names)
        for rel in cache_files:
            self.assertTrue((self.repo / rel).is_file(), rel)

    def test_forcing_bundle_flags_require_complete_bundles(self) -> None:
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest, with_qwen_cuda=True)
        self.assertIn("bin/qwen/runtime", str(ctx.exception))
        self.assertIn("unvollständig", str(ctx.exception))
        self.assertFalse(dest.exists())

        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest, with_omnivoice_cuda=True)
        self.assertIn("bin/omnivoice/cuda", str(ctx.exception))
        self.assertIn("unvollständig", str(ctx.exception))
        self.assertFalse(dest.exists())

        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--source", str(self.repo), "--dest", str(dest), "--with-qwen-cuda"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("bin/qwen/runtime", result.stderr)
        self.assertFalse(dest.exists())

    def test_bundle_without_pinned_hashes_blocks_package(self) -> None:
        self._add_bundles(qwen=True, omni=False)
        generation = self._write_generation_pins({}, "")
        self._commit_paths("empty pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest, make_zip=True)
        self.assertIn("kein geprüfter SHA-256-Pin", str(ctx.exception))
        self.assertIn("QWEN_CANDIDATE_SHA256", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_omnivoice_bundle_without_pinned_hash_blocks_package(self) -> None:
        self._add_bundles(qwen=False, omni=True)
        generation = self._write_generation_pins({}, "")
        self._commit_paths("empty pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("kein geprüfter SHA-256-Pin", str(ctx.exception))
        self.assertIn("OMNIVOICE_CUDA_PLUGIN_SHA256", str(ctx.exception))
        self.assertIn("Bundle blockiert", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_complete_verified_bundles_are_packaged(self) -> None:
        rels = self._add_bundles(qwen=True, omni=True)
        qwen_pins, omni_pin = _bundle_pin_values()
        generation = self._write_generation_pins(qwen_pins, omni_pin)
        self._commit_paths("verified pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        package_release.build_package(self.repo, dest, make_zip=True)
        with zipfile.ZipFile(dest.parent / (dest.name + ".zip")) as archive:
            names = set(archive.namelist())
        for rel in rels:
            self.assertTrue((dest / rel).is_file(), rel)
            self.assertEqual((dest / rel).read_bytes(), (self.repo / rel).read_bytes(), rel)
            self.assertIn(f"RealTTS-Portable/{rel}", names)

    def test_complete_shared_bundle_is_packaged(self) -> None:
        rels, shared_pins = self._add_shared_bundle()
        generation = self._write_generation_pins(shared=shared_pins)
        self._commit_paths("verified shared pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        package_release.build_package(self.repo, dest, make_zip=True)
        with zipfile.ZipFile(dest.parent / (dest.name + ".zip")) as archive:
            names = set(archive.namelist())
        for rel in rels:
            self.assertTrue((dest / rel).is_file(), rel)
            self.assertIn(f"RealTTS-Portable/{rel}", names)

    def test_shared_bundle_tamper_is_rejected(self) -> None:
        _rels, shared_pins = self._add_shared_bundle(commit=False)
        self._write_bytes("bin/omnivoice/shared/ggml-vulkan.dll", b"tampered-shared\n")
        self._commit_paths(
            "tampered shared dll",
            *[f"bin/omnivoice/shared/{name}" for name in shared_pins],
        )
        generation = self._write_generation_pins(shared=shared_pins)
        self._commit_paths("verified shared pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("SHA-256-Prüfung fehlgeschlagen", str(ctx.exception))
        self.assertIn("bin/omnivoice/shared/ggml-vulkan.dll", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_shared_bundle_extra_file_is_rejected(self) -> None:
        rels, shared_pins = self._add_shared_bundle(commit=False)
        extra = "bin/omnivoice/shared/extra.dll"
        self._write_bytes(extra, b"extra\n")
        self._commit_paths("extra shared file", *rels, extra)
        generation = self._write_generation_pins(shared=shared_pins)
        self._commit_paths("verified shared pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("unerwartete Dateien", str(ctx.exception))
        self.assertIn(extra, str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_shared_bundle_missing_file_is_rejected(self) -> None:
        rels, shared_pins = self._add_shared_bundle(commit=False)
        missing = "bin/omnivoice/shared/ggml-base.dll"
        self._commit_paths("shared without one file", *[rel for rel in rels if rel != missing])
        generation = self._write_generation_pins(shared=shared_pins)
        self._commit_paths("verified shared pins", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("unvollständig", str(ctx.exception))
        self.assertIn(missing, str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_partial_qwen_bundle_is_rejected(self) -> None:
        self._write_bytes("bin/qwen/runtime/qwen.dll", QWEN_BUNDLE_FILES["qwen.dll"])
        self._write_bytes("bin/qwen/runtime/ggml-cuda.dll", QWEN_BUNDLE_FILES["ggml-cuda.dll"])
        self._commit_paths("partial qwen bundle", "bin/qwen/runtime/qwen.dll", "bin/qwen/runtime/ggml-cuda.dll")
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest, make_zip=True)
        message = str(ctx.exception)
        self.assertIn("unvollständig", message)
        self.assertIn("Teilpaket verhindert", message)
        self.assertIn("bin/qwen/runtime/ggml.dll", message)
        self.assertFalse(dest.exists())

    def test_unknown_tracked_bundle_file_is_rejected(self) -> None:
        rels = self._add_bundles(qwen=True, omni=False)
        self._write_bytes("bin/qwen/runtime/extra.dll", b"extra\n")
        self._commit_paths("unknown bundle file", *rels, "bin/qwen/runtime/extra.dll")
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("unerwartete Dateien", str(ctx.exception))
        self.assertIn("bin/qwen/runtime/extra.dll", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_unknown_untracked_bundle_file_is_rejected(self) -> None:
        self._add_bundles(qwen=True, omni=False)
        self._write_bytes("bin/qwen/runtime/extra.dll", b"untracked extra\n")
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("unerwartete Dateien", str(ctx.exception))
        self.assertIn("bin/qwen/runtime/extra.dll", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_bundle_subdirectory_is_rejected(self) -> None:
        rels = self._add_bundles(qwen=True, omni=False)
        self._write_bytes("bin/qwen/runtime/sub/extra.dll", b"sub\n")
        self._commit_paths("bundle subdir", *rels, "bin/qwen/runtime/sub/extra.dll")
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("Unterordner", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_bundle_hash_mismatch_is_rejected(self) -> None:
        self._add_bundles(qwen=True, omni=False)
        qwen_pins, omni_pin = _bundle_pin_values()
        qwen_pins["ggml-cuda.dll"] = "0" * 64
        generation = self._write_generation_pins(qwen_pins, omni_pin)
        self._commit_paths("wrong pin", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest, make_zip=True)
        self.assertIn("SHA-256-Prüfung fehlgeschlagen", str(ctx.exception))
        self.assertIn("bin/qwen/runtime/ggml-cuda.dll", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_pin_source_is_parsed_as_literal_only(self) -> None:
        self._add_bundles(qwen=True, omni=False)
        marker = self.base / "executed.txt"
        rel = "app/core/generation.py"
        _write(
            self.repo / rel,
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('executed')\n"
            "QWEN_CANDIDATE_SHA256 = dict.fromkeys(['qwen.dll'], 'a' * 64)\n"
            "OMNIVOICE_CUDA_PLUGIN_SHA256 = ''\n",
        )
        self._commit_paths("non-literal pin source", rel)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("kein einfacher Literalwert", str(ctx.exception))
        self.assertFalse(marker.exists())
        self.assertFalse(dest.exists())

    def test_qwen_pin_names_must_match_bundle(self) -> None:
        self._add_bundles(qwen=True, omni=False)
        qwen_pins, omni_pin = _bundle_pin_values()
        qwen_pins["extra.dll"] = "a" * 64
        generation = self._write_generation_pins(qwen_pins, omni_pin)
        self._commit_paths("pin name mismatch", generation)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("muss genau die Dateien", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_refuses_source_as_dest(self) -> None:
        with self.assertRaises(package_release.PackageError):
            package_release.build_package(self.repo, self.repo)

    def test_refuses_dirty_tracked_worktree(self) -> None:
        _write(self.repo / "app/main.py", "print('uncommitted')\n")
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("uncommittete Änderungen", str(ctx.exception))
        self.assertIn("app/main.py", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_untracked_runtime_files_do_not_block_packaging(self) -> None:
        # setUp legt nur nicht versionierte Laufzeitdaten an; Paketieren muss klappen.
        dest = self.base / "out" / "RealTTS-Portable"
        package_release.build_package(self.repo, dest)
        self.assertFalse((dest / "config/access_token.txt").exists())
        self.assertTrue((dest / ".realtts-commit").is_file())

    def test_refuses_release_without_new_module(self) -> None:
        git = [
            "git", "-C", str(self.repo),
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "-c", "commit.gpgsign=false",
        ]
        subprocess.run(["git", "-C", str(self.repo), "rm", "-q", "app/core/generation.py"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "remove generation"], check=True)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("app/core/generation.py", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_refuses_release_without_audiobook_export_module(self) -> None:
        git = [
            "git", "-C", str(self.repo),
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "-c", "commit.gpgsign=false",
        ]
        subprocess.run(
            ["git", "-C", str(self.repo), "rm", "-q", "app/core/audiobook_export.py"], check=True,
        )
        subprocess.run(git + ["commit", "-q", "-m", "remove audiobook export"], check=True)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("app/core/audiobook_export.py", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_tracked_runtime_and_private_data_never_packaged(self) -> None:
        private = (
            "config/settings.json",
            "config/settings.json.tmp",
            "config/settings.json.corrupt-20260102-030405",
            "config/settings.json.corrupt-20260102-030405-1",
            "config/access_token.txt",
            "logs/session.jsonl",
            "cache/chapter.pcm",
            "voices/qwen/clones.json",
            "voices/private.wav",
            "models/weights.bin",
            "app/core/__pycache__/prepared_files.cpython-312.pyc",
            "tests/.pytest_cache/state",
            "app/core/tmp.part",
        )
        for rel in private:
            _write(self.repo / rel, "privat\n")
        _write(self.repo / ".realtts-commit", "f" * 40 + "\n")
        git = ["git", "-C", str(self.repo), "-c", "user.email=test@example.invalid",
               "-c", "user.name=Test", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", *private, ".realtts-commit"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "tracked runtime data"], check=True)
        self.sha = subprocess.run(
            git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True,
        ).stdout.strip()

        dest = self.base / "out" / "RealTTS-Portable"
        package_release.build_package(self.repo, dest, make_zip=True)
        for rel in private:
            self.assertFalse((dest / rel).exists(), rel)
        self.assertEqual((dest / ".realtts-commit").read_text(encoding="utf-8").strip(), self.sha)
        self.assertTrue((dest / "logs/.gitkeep").is_file())
        self.assertTrue((dest / "cache/.gitkeep").is_file())
        self.assertTrue((dest / "voices/.gitkeep").is_file())
        self.assertTrue((dest / "models/.gitkeep").is_file())
        with zipfile.ZipFile(dest.parent / (dest.name + ".zip")) as archive:
            names = set(archive.namelist())
        for rel in private:
            self.assertNotIn(f"RealTTS-Portable/{rel}", names)
        # Quelldateien bleiben unangetastet.
        for rel in private:
            self.assertEqual((self.repo / rel).read_text(encoding="utf-8"), "privat\n")
        self.assertEqual((self.repo / ".realtts-commit").read_text(encoding="utf-8").strip(), "f" * 40)

    def test_refuses_release_without_tracked_ca_bundle(self) -> None:
        git = [
            "git", "-C", str(self.repo),
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "-c", "commit.gpgsign=false",
        ]
        subprocess.run(["git", "-C", str(self.repo), "rm", "-q", "app/cacert.pem"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "remove cacert"], check=True)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("app/cacert.pem", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_copy_failure_leaves_no_partial_dest_and_keeps_old_zip(self) -> None:
        out = self.base / "out"
        dest = out / "RealTTS-Portable"
        out.mkdir(parents=True, exist_ok=True)
        old_zip = out / (dest.name + ".zip")
        old_zip.write_bytes(b"alter zip")

        real_copy = package_release.shutil.copy2
        calls = []

        def failing_copy(src, dst, *args, **kwargs):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("Datentr\u00e4ger voll")
            return real_copy(src, dst, *args, **kwargs)

        with mock.patch.object(package_release.shutil, "copy2", side_effect=failing_copy):
            with self.assertRaises(OSError):
                package_release.build_package(self.repo, dest, make_zip=True)
        self.assertFalse(dest.exists())
        self.assertEqual(old_zip.read_bytes(), b"alter zip")
        self.assertEqual([p.name for p in out.iterdir()], [old_zip.name])

    def test_locked_zip_after_dest_rename_rolls_back_new_dest(self) -> None:
        out = self.base / "out"
        dest = out / "RealTTS-Portable"
        out.mkdir(parents=True, exist_ok=True)
        old_zip = out / (dest.name + ".zip")
        old_zip.write_bytes(b"alter zip")

        with mock.patch.object(package_release.os, "replace", side_effect=PermissionError("ZIP gesperrt")):
            with self.assertRaises(PermissionError):
                package_release.build_package(self.repo, dest, make_zip=True)

        self.assertFalse(dest.exists(), "neu angelegter Zielordner muss zurückgenommen werden")
        self.assertEqual(old_zip.read_bytes(), b"alter zip")
        self.assertEqual([p.name for p in out.iterdir()], [old_zip.name])

        # Nach Freigabe des ZIPs ist ein zweiter Lauf ohne manuelles Aufräumen möglich.
        package_release.build_package(self.repo, dest, make_zip=True)
        self.assertTrue((dest / "app/main.py").is_file())
        self.assertNotEqual(old_zip.read_bytes(), b"alter zip")
        self.assertEqual([p.name for p in out.iterdir() if p.name.endswith(".tmp")], [])

    def test_zip_failure_keeps_old_zip_and_leaves_no_dest(self) -> None:
        out = self.base / "out"
        dest = out / "RealTTS-Portable"
        out.mkdir(parents=True, exist_ok=True)
        old_zip = out / (dest.name + ".zip")
        old_zip.write_bytes(b"alter zip")

        class FailingZip:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def write(self, *args, **kwargs):
                raise OSError("Zip-Schreibfehler")

        with mock.patch.object(package_release.zipfile, "ZipFile", FailingZip):
            with self.assertRaises(OSError):
                package_release.build_package(self.repo, dest, make_zip=True)
        self.assertFalse(dest.exists())
        self.assertEqual(old_zip.read_bytes(), b"alter zip")
        self.assertEqual([p.name for p in out.iterdir()], [old_zip.name])


if __name__ == "__main__":
    unittest.main(verbosity=2)
