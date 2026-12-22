"""Self-tests for package_release.py (no network). Run: python tests/test_package_release.py"""

from __future__ import annotations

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


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class PackageReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        _write(self.repo / "app/main.py", "print('ok')\n")
        _write(self.repo / "app/update.py", "# updater\n")
        _write(self.repo / "app/cacert.pem", "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
        for name in ("chapter_store", "pacing", "performance", "generation"):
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

    def test_package_contains_only_tracked_files_and_python(self) -> None:
        dest = self.base / "out" / "RealTTS-Portable"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--source", str(self.repo), "--dest", str(dest), "--zip"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for rel in (
            "app/main.py", "app/update.py", "app/cacert.pem",
            "app/core/chapter_store.py", "app/core/pacing.py",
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
        self.assertIn("RealTTS-Portable/app/core/pacing.py", names)
        self.assertIn("RealTTS-Portable/app/core/performance.py", names)
        self.assertIn("RealTTS-Portable/app/core/generation.py", names)
        self.assertIn("RealTTS-Portable/app/web/static/helpers.js", names)
        self.assertIn("RealTTS-Portable/python_embeded/python.exe", names)
        self.assertNotIn("RealTTS-Portable/config/access_token.txt", names)
        # Keine temporären Arbeitsordner/Archive zurücklassen.
        leftovers = [p.name for p in dest.parent.iterdir() if p.name not in (dest.name, dest.name + ".zip")]
        self.assertEqual(leftovers, [])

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
        subprocess.run(["git", "-C", str(self.repo), "rm", "-q", "app/core/pacing.py"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "remove pacing"], check=True)
        dest = self.base / "out" / "RealTTS-Portable"
        with self.assertRaises(package_release.PackageError) as ctx:
            package_release.build_package(self.repo, dest)
        self.assertIn("app/core/pacing.py", str(ctx.exception))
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
            "app/core/__pycache__/pacing.cpython-312.pyc",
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
