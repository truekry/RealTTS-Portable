"""Self-tests for the GitHub source updater (no network). Run: python tests/test_update.py"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import update  # noqa: E402

TOP = "truekry-RealTTS-Portable-test/"
ARCHIVE_FILES = {
    "app/main.py": "print('neu main')\n",
    "app/new_file.py": "NEU = True\n",
    "bin/runtime.txt": "runtime neu\n",
    "tests/x.py": "# neu\n",
    "config/models.json": '{"models": ["neu"]}\n',
    "config/config.yaml": "port: 9999\n",
    "README.md": "# Neu\n",
    "Start.bat": "@echo off\r\necho neu\r\n",
    "LICENSE": "MIT (neu)\n",
}
SHA = "b" * 40

REMOTE = {
    "sha": SHA,
    "message": "Testupdate",
    "date": "2026-01-02T03:04:05Z",
    "url": "https://github.com/truekry/RealTTS-Portable/commit/" + SHA,
}


def build_zip(dest: Path, files: dict[str, str] = ARCHIVE_FILES) -> Path:
    with zipfile.ZipFile(dest, "w") as archive:
        for rel, text in files.items():
            archive.writestr(TOP + rel, text)
    return dest


class _Resp:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class UpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.archive = build_zip(self.base / "update.zip", {
            **ARCHIVE_FILES,
            "app/__pycache__/main.cpython-312.pyc": "cache",
            "app/ignored.pyo": "cache",
            ".gitignore": "python_embeded/\n",
            "extra/not_managed.txt": "nicht kopieren\n",
        })
        # Vorhandene Portable-Installation mit Benutzerdaten
        _write(self.root / "app/main.py", "alt main\n")
        _write(self.root / "app/old_stale.py", "stale\n")
        _write(self.root / "app/oldpkg/mod.py", "stale mod\n")
        _write(self.root / "bin/runtime.txt", "runtime alt\n")
        _write(self.root / "bin/old_runtime.bin", "stale bin\n")
        _write(self.root / "tests/x.py", "# alt\n")
        _write(self.root / "tests/old_stale.py", "stale test\n")
        _write(self.root / "config/models.json", "{}\n")
        _write(self.root / "config/config.yaml", "port: 1234 # benutzerdefiniert\n")
        _write(self.root / "config/settings.json", '{"user": true}\n')
        _write(self.root / "config/access_token.txt", "geheim\n")
        _write(self.root / "voices/userfile", "voice\n")
        _write(self.root / "models/weight", "weight\n")
        _write(self.root / "logs/app.log", "log\n")
        _write(self.root / "python_embeded/fake.txt", "py\n")
        _write(self.root / ".git/HEAD", "ref: refs/heads/main\n")
        _write(self.root / ".gitignore", "python_embeded/\n")
        _write(self.root / "README.md", "# Alt\n")
        _write(self.root / "Start.bat", "@echo off\r\necho alt\r\n")
        _write(self.root / "LICENSE", "MIT (alt)\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_apply_archive_updates_managed_and_preserves_user_data(self) -> None:
        count = update.apply_archive(self.root, self.archive, SHA)

        self.assertGreater(count, 0)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), ARCHIVE_FILES["app/main.py"])
        self.assertEqual((self.root / "app/new_file.py").read_text(encoding="utf-8"), ARCHIVE_FILES["app/new_file.py"])
        self.assertEqual((self.root / "bin/runtime.txt").read_text(encoding="utf-8"), ARCHIVE_FILES["bin/runtime.txt"])
        self.assertEqual((self.root / "tests/x.py").read_text(encoding="utf-8"), ARCHIVE_FILES["tests/x.py"])
        self.assertEqual((self.root / "config/models.json").read_text(encoding="utf-8"), ARCHIVE_FILES["config/models.json"])
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), ARCHIVE_FILES["README.md"])
        self.assertEqual((self.root / "Start.bat").read_bytes(), ARCHIVE_FILES["Start.bat"].encode("utf-8"))
        self.assertEqual((self.root / "LICENSE").read_text(encoding="utf-8"), ARCHIVE_FILES["LICENSE"])

        # Veraltete Dateien in verwalteten Ordnern entfernt
        self.assertFalse((self.root / "app/old_stale.py").exists())
        self.assertFalse((self.root / "app/oldpkg").exists())
        self.assertFalse((self.root / "bin/old_runtime.bin").exists())
        self.assertFalse((self.root / "tests/old_stale.py").exists())

        # Caches und nicht verwaltete Archivdateien nicht übernommen
        self.assertFalse((self.root / "app/__pycache__").exists())
        self.assertFalse((self.root / "app/ignored.pyo").exists())
        self.assertFalse((self.root / "extra").exists())

        # Benutzerdaten unverändert
        self.assertEqual((self.root / "config/config.yaml").read_text(encoding="utf-8"), "port: 1234 # benutzerdefiniert\n")
        self.assertEqual((self.root / "config/settings.json").read_text(encoding="utf-8"), '{"user": true}\n')
        self.assertEqual((self.root / "config/access_token.txt").read_text(encoding="utf-8"), "geheim\n")
        self.assertEqual((self.root / "voices/userfile").read_text(encoding="utf-8"), "voice\n")
        self.assertEqual((self.root / "models/weight").read_text(encoding="utf-8"), "weight\n")
        self.assertEqual((self.root / "logs/app.log").read_text(encoding="utf-8"), "log\n")
        self.assertEqual((self.root / "python_embeded/fake.txt").read_text(encoding="utf-8"), "py\n")
        self.assertEqual((self.root / ".git/HEAD").read_text(encoding="utf-8"), "ref: refs/heads/main\n")
        self.assertEqual((self.root / ".gitignore").read_text(encoding="utf-8"), "python_embeded/\n")

        # Marker und aufgeräumter Cache
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), SHA)
        self.assertEqual(list((self.root / "cache").glob("update-*")), [])
        # Zip außerhalb des Root-Ordners wurde nicht angefasst
        self.assertTrue(self.archive.exists())

    def test_apply_archive_copies_config_yaml_only_when_missing(self) -> None:
        fresh = self.base / "fresh"
        fresh.mkdir()
        update.apply_archive(fresh, self.archive, SHA)
        self.assertEqual((fresh / "config/config.yaml").read_text(encoding="utf-8"), ARCHIVE_FILES["config/config.yaml"])
        self.assertEqual((fresh / "app/main.py").read_text(encoding="utf-8"), ARCHIVE_FILES["app/main.py"])

    def test_apply_archive_rejects_unsafe_entries(self) -> None:
        def run_case(name: str, add) -> None:
            root = self.base / ("unsafe-" + name.replace("/", "_").replace(":", "_").replace(".", "_"))
            _write(root / "app/main.py", "alt main\n")
            archive = self.base / f"unsafe-{name.replace('/', '_').replace(':', '_')}.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr(TOP + "app/main.py", "neu main\n")
                add(zf)
            with self.assertRaises(update.UpdateError):
                update.apply_archive(root, archive, SHA)
            self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
            self.assertFalse((root / ".realtts-commit").exists())
            self.assertEqual(list((root / "cache").glob("update-*")), [])

        run_case("dotdot", lambda zf: zf.writestr(TOP + "../evil.txt", "x"))
        run_case("nested-dotdot", lambda zf: zf.writestr(TOP + "app/../../evil.txt", "x"))
        run_case("absolute", lambda zf: zf.writestr("/absolute.txt", "x"))
        run_case("drive", lambda zf: zf.writestr("C:/drive.txt", "x"))

        def add_symlink(zf: zipfile.ZipFile) -> None:
            info = zipfile.ZipInfo(TOP + "app/link.py")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "main.py")

        run_case("symlink", add_symlink)

    def test_check_remote_parses_and_sends_headers(self) -> None:
        payload = {
            "sha": SHA,
            "html_url": REMOTE["url"],
            "commit": {"message": "Testupdate\n\nDetails", "author": {"date": "2026-01-02T03:04:05Z"}},
        }
        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(payload).encode())) as urlopen:
            remote = update.check_remote()
        self.assertEqual(remote["sha"], SHA)
        self.assertEqual(remote["message"], "Testupdate\n\nDetails")
        self.assertEqual(remote["date"], "2026-01-02T03:04:05Z")
        self.assertEqual(remote["url"], REMOTE["url"])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, update.COMMITS_URL)
        self.assertEqual(request.get_header("User-agent"), "RealTTS-Portable-Updater")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")

    def test_check_remote_errors(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(update.COMMITS_URL, 403, "rate limit", {}, None)):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b"kein json")):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b'{"sha": "x"}')):
            with self.assertRaises(update.UpdateError):
                update.check_remote()

    def test_download_archive_verifies_zip(self) -> None:
        good = self.base / "good.zip"
        with zipfile.ZipFile(good, "w") as zf:
            zf.writestr(TOP + "app/main.py", "x")
        data = good.read_bytes()
        dest = self.base / "cache" / "dl.zip"
        with mock.patch("urllib.request.urlopen", return_value=_Resp(data)):
            self.assertEqual(update.download_archive(dest), dest)
        self.assertEqual(dest.read_bytes(), data)

        bad_dest = self.base / "cache" / "bad.zip"
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b"kein zip")):
            with self.assertRaises(update.UpdateError):
                update.download_archive(bad_dest)

    def _run_main(self, argv: list[str]):
        out = io.StringIO()
        with mock.patch.object(update, "ROOT", self.root), contextlib.redirect_stdout(out):
            code = update.main(argv)
        return code, out.getvalue()

    def test_main_check_without_marker_refuses(self) -> None:
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits") as compare, \
                mock.patch.object(update, "download_file") as download:
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 1)
        compare.assert_not_called()
        download.assert_not_called()
        self.assertIn("Kein lokaler Update-Marker", out)
        self.assertIn("nichts geladen", out)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")

    def test_main_already_current(self) -> None:
        _write(self.root / ".realtts-commit", SHA + "\n")
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits") as compare, \
                mock.patch.object(update, "download_file") as download:
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 0)
        compare.assert_not_called()
        download.assert_not_called()
        self.assertIn(f"Bereits aktuell (Commit {SHA[:7]}).", out)
        self.assertNotIn("Update verfügbar", out)

    def test_main_declined_prompt(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value={"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [
                    {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
                ]}), \
                mock.patch.object(update, "download_file") as download, \
                mock.patch("builtins.input", return_value="n") as prompt:
            code, out = self._run_main([])
        self.assertEqual(code, 0)
        prompt.assert_called_once_with("Update installieren? [j/N] ")
        download.assert_not_called()
        self.assertIn("Update abgebrochen.", out)
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)

    def test_main_yes_downloads_only_newer_changed_files(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        _write(self.root / "tests/x.py", "# unverändert\n")
        files = [
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
            {"filename": "app/new_file.py", "status": "added", "previous_filename": ""},
            {"filename": "app/old_stale.py", "status": "removed", "previous_filename": ""},
            {"filename": "bin/runtime.txt", "status": "modified", "previous_filename": ""},
            {"filename": "tests/old_stale.py", "status": "removed", "previous_filename": ""},
            # tests/x.py steht absichtlich nicht in der Änderungsliste und bleibt unangetastet
            {"filename": "config/config.yaml", "status": "modified", "previous_filename": ""},
            {"filename": "config/models.json", "status": "modified", "previous_filename": ""},
            {"filename": "extra/not_managed.txt", "status": "modified", "previous_filename": ""},
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
            {"filename": "app/__pycache__/x.pyc", "status": "modified", "previous_filename": ""},
        ]
        downloaded: list[str] = []

        def fake_download(rel: str, sha: str, dest: Path) -> None:
            downloaded.append(rel)
            self.assertEqual(sha, SHA)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("NEU: " + rel, encoding="utf-8")

        comparison = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": files}
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value=comparison), \
                mock.patch.object(update, "download_file", side_effect=fake_download), \
                mock.patch("builtins.input", side_effect=AssertionError("keine Rückfrage erwartet")):
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 0)
        self.assertIn(f"Update auf Commit {SHA[:7]} abgeschlossen.", out)
        self.assertIn("Start.bat", out)
        self.assertEqual(
            set(downloaded),
            {"app/main.py", "app/new_file.py", "bin/runtime.txt", "config/models.json", "README.md"},
        )
        self.assertEqual((self.root / "app/new_file.py").read_text(encoding="utf-8"), "NEU: app/new_file.py")
        self.assertFalse((self.root / "app/old_stale.py").exists())
        self.assertFalse((self.root / "tests/old_stale.py").exists())
        self.assertFalse((self.root / "extra").exists())
        self.assertEqual((self.root / "tests/x.py").read_text(encoding="utf-8"), "# unverändert\n")
        self.assertEqual((self.root / "config/config.yaml").read_text(encoding="utf-8"), "port: 1234 # benutzerdefiniert\n")
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), SHA)
        self.assertEqual(list((self.root / "cache").glob("update-*")), [])

    def test_main_refuses_older_remote(self) -> None:
        local = "c" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value={"status": "behind", "ahead_by": 0, "behind_by": 2, "files": []}), \
                mock.patch.object(update, "download_file") as download:
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 0)
        download.assert_not_called()
        self.assertIn("neuer als GitHub", out)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)

    def test_main_refuses_diverged_history(self) -> None:
        local = "d" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value={"status": "diverged", "ahead_by": 1, "behind_by": 1, "files": [
                    {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
                ]}), \
                mock.patch.object(update, "download_file") as download:
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 1)
        download.assert_not_called()
        self.assertIn("auseinandergelaufen", out)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")

    def test_compare_commits_parses_and_sends_headers(self) -> None:
        local = "a" * 40
        payload = {
            "status": "ahead", "ahead_by": 1, "behind_by": 0,
            "files": [{"filename": "app/main.py", "status": "modified", "previous_filename": ""}],
        }
        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(payload).encode())) as urlopen:
            comp = update.compare_commits(local, SHA)
        self.assertEqual(comp["status"], "ahead")
        self.assertEqual(comp["files"], [{"filename": "app/main.py", "status": "modified", "previous_filename": ""}])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, update.COMPARE_URL + local + "..." + SHA)
        self.assertEqual(request.get_header("User-agent"), "RealTTS-Portable-Updater")

    def test_plan_file_changes_renames_and_safety(self) -> None:
        downloads, removals = update.plan_file_changes(self.root, [
            {"filename": "app/neu.py", "status": "renamed", "previous_filename": "app/alt.py"},
            {"filename": "config/config.yaml", "status": "modified", "previous_filename": ""},
        ])
        self.assertEqual(downloads, ["app/neu.py"])
        self.assertEqual(removals, ["app/alt.py"])
        with self.assertRaises(update.UpdateError):
            update.plan_file_changes(self.root, [{"filename": "../evil.py", "status": "modified", "previous_filename": ""}])

    def test_apply_file_changes_failure_keeps_original(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        calls = []

        def failing(rel: str, sha: str, dest: Path) -> None:
            calls.append(rel)
            if len(calls) == 2:
                raise update.UpdateError("Netzwerk weg")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("NEU", encoding="utf-8")

        files = [
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
        ]
        with self.assertRaises(update.UpdateError):
            update.apply_file_changes(self.root, files, SHA, downloader=failing)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), "# Alt\n")
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        self.assertEqual(list((self.root / "cache").glob("update-*")), [])

    def test_main_network_error_has_no_traceback(self) -> None:
        err = update.UpdateError("GitHub-Abfrage fehlgeschlagen. Bitte Internetverbindung prüfen.")
        with mock.patch.object(update, "check_remote", side_effect=err):
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 1)
        self.assertIn("Fehler: GitHub-Abfrage fehlgeschlagen", out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
