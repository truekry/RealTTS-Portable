"""Self-tests for the GitHub source updater (no network). Run: python tests/test_update.py"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import update  # noqa: E402

SHA = "b" * 40

REMOTE = {
    "sha": SHA,
    "message": "Testupdate",
    "date": "2026-01-02T03:04:05Z",
    "url": "https://github.com/truekry/RealTTS-Portable/commit/" + SHA,
}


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
        _write(self.root / "Update.bat", "@echo off\r\necho alt-Update\r\n")
        _write(self.root / "package_release.py", "# alt packager\n")
        _write(self.root / "LICENSE", "MIT (alt)\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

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
            {"filename": "Update.bat", "status": "modified", "previous_filename": ""},
            {"filename": "package_release.py", "status": "modified", "previous_filename": ""},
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
            {
                "app/main.py", "app/new_file.py", "bin/runtime.txt", "config/models.json",
                "README.md", "Update.bat", "package_release.py",
            },
        )
        self.assertEqual((self.root / "Update.bat").read_text(encoding="utf-8"), "NEU: Update.bat")
        self.assertEqual((self.root / "package_release.py").read_text(encoding="utf-8"), "NEU: package_release.py")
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

    def test_compare_commits_refuses_truncated_file_list(self) -> None:
        local = "a" * 40
        files = [{"filename": f"app/f{i}.py", "status": "modified", "previous_filename": ""} for i in range(300)]
        payload = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": files}
        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(payload).encode())):
            with self.assertRaises(update.UpdateError) as ctx:
                update.compare_commits(local, SHA)
        self.assertIn("Release-Archiv", str(ctx.exception))
        payload["files"] = files[:299]
        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(payload).encode())):
            comp = update.compare_commits(local, SHA)
        self.assertEqual(len(comp["files"]), 299)

    def test_compare_commits_requires_files_list_for_changes(self) -> None:
        local = "a" * 40
        malformed = [
            {"status": "ahead", "ahead_by": 1, "behind_by": 0},
            {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": None},
            {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": {"filename": "app/main.py"}},
            {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": "app/main.py"},
            {"status": "diverged", "ahead_by": 1, "behind_by": 1, "files": None},
            {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [{"status": "modified"}]},
            {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": ["app/main.py"]},
        ]
        for payload in malformed:
            with self.subTest(payload=payload):
                with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(payload).encode())):
                    with self.assertRaises(update.UpdateError):
                        update.compare_commits(local, SHA)
        identical = {"status": "identical", "ahead_by": 0, "behind_by": 0}
        with mock.patch("urllib.request.urlopen", return_value=_Resp(json.dumps(identical).encode())):
            comp = update.compare_commits(local, SHA)
        self.assertEqual(comp["status"], "identical")
        self.assertEqual(comp["files"], [])

    def test_plan_includes_update_bat_and_package_release(self) -> None:
        downloads, removals = update.plan_file_changes(self.root, [
            {"filename": "Update.bat", "status": "modified", "previous_filename": ""},
            {"filename": "package_release.py", "status": "modified", "previous_filename": ""},
        ])
        self.assertEqual(downloads, ["Update.bat", "package_release.py"])
        self.assertEqual(removals, [])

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

    def test_apply_file_changes_replace_failure_restores_tree(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")

        def fake_download(rel: str, sha: str, dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("NEU: " + rel, encoding="utf-8")

        real_replace = update._replace_file
        calls: list[Path] = []

        def failing_replace(src: Path, dst: Path) -> None:
            calls.append(dst)
            if len(calls) == 2:
                raise OSError("Datei ist gesperrt")
            real_replace(src, dst)

        files = [
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
            {"filename": "app/new_file.py", "status": "added", "previous_filename": ""},
            {"filename": "app/old_stale.py", "status": "removed", "previous_filename": ""},
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
        ]
        with mock.patch.object(update, "_replace_file", side_effect=failing_replace):
            with self.assertRaises(update.UpdateError):
                update.apply_file_changes(self.root, files, SHA, downloader=fake_download)
        # Fehler beim zweiten Ersetzen: erste Ersetzung und Löschung müssen zurückgerollt sein.
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / "app/old_stale.py").read_text(encoding="utf-8"), "stale\n")
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), "# Alt\n")
        self.assertFalse((self.root / "app/new_file.py").exists())
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        self.assertEqual(list((self.root / "cache").glob("update-*")), [])

    def _fake_download(self, rel: str, sha: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("NEU: " + rel, encoding="utf-8")

    def test_apply_file_changes_locked_target_rollback_continues(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        real_replace = update._replace_file
        calls: list[Path] = []

        def locked_readme(src: Path, dst: Path) -> None:
            calls.append(dst)
            if dst == self.root / "README.md":
                raise OSError("Datei ist gesperrt")
            real_replace(src, dst)

        files = [
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
            {"filename": "app/new_file.py", "status": "added", "previous_filename": ""},
            {"filename": "app/old_stale.py", "status": "removed", "previous_filename": ""},
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
        ]
        with mock.patch.object(update, "_replace_file", side_effect=locked_readme):
            with self.assertRaises(update.UpdateError):
                update.apply_file_changes(self.root, files, SHA, downloader=self._fake_download)
        # README bleibt während Installation und Rollback gesperrt, ist aber unverändert
        # und wird beim Wiederherstellen übersprungen; alles andere wird zurückgerollt.
        self.assertEqual(calls.count(self.root / "README.md"), 1)
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), "# Alt\n")
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / "app/old_stale.py").read_text(encoding="utf-8"), "stale\n")
        self.assertFalse((self.root / "app/new_file.py").exists())
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        # Vollständig wiederhergestellt -> Staging darf aufgeräumt werden.
        self.assertEqual(list((self.root / "cache").glob("update-*")), [])

    def test_apply_file_changes_restore_failure_keeps_backup(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        real_replace = update._replace_file

        def flaky_lock(src: Path, dst: Path) -> None:
            if dst == self.root / "app/main.py":
                raise OSError("Datei ist gesperrt")
            if dst == self.root / "README.md" and dst.read_text(encoding="utf-8").startswith("NEU:"):
                # README wurde ersetzt und ist während des Rollbacks gesperrt.
                raise OSError("Datei ist gesperrt")
            real_replace(src, dst)

        files = [
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
            {"filename": "app/new_file.py", "status": "added", "previous_filename": ""},
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
            {"filename": "app/old_stale.py", "status": "removed", "previous_filename": ""},
        ]
        with mock.patch.object(update, "_replace_file", side_effect=flaky_lock):
            with self.assertRaises(update.UpdateError) as ctx:
                update.apply_file_changes(self.root, files, SHA, downloader=self._fake_download)
        self.assertIn("Wiederherstellung unvollständig", str(ctx.exception))
        # Gesperrte README kann nicht wiederhergestellt werden -> Sicherung bleibt erhalten.
        backups = list((self.root / "cache").glob("update-*/backup"))
        self.assertEqual(len(backups), 1, backups)
        self.assertEqual((backups[0] / "README.md").read_text(encoding="utf-8"), "# Alt\n")
        self.assertEqual((backups[0] / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        # Alle anderen Schritte laufen trotzdem durch.
        self.assertEqual((self.root / "app/old_stale.py").read_text(encoding="utf-8"), "stale\n")
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertFalse((self.root / "app/new_file.py").exists())
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)

    def test_main_refuses_when_app_is_running(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        holder = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(holder.acquire())
        try:
            with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                    mock.patch.object(update, "compare_commits", return_value={"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [
                        {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
                        {"filename": "README.md", "status": "modified", "previous_filename": ""},
                    ]}), \
                    mock.patch.object(update, "download_file") as download:
                code, out = self._run_main(["--yes"])
        finally:
            holder.release()
        self.assertEqual(code, 1)
        self.assertIn("Bitte RealTTS zuerst beenden", out)
        download.assert_not_called()
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8"), "# Alt\n")
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        contender = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(contender.acquire())
        contender.release()

    def test_main_check_works_while_app_is_running(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        holder = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(holder.acquire())
        try:
            with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                    mock.patch.object(update, "compare_commits", return_value={"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [
                        {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
                    ]}), \
                    mock.patch.object(update, "download_file") as download:
                code, out = self._run_main(["--check"])
        finally:
            holder.release()
        self.assertEqual(code, 0)
        self.assertIn("Nur Prüfung (--check)", out)
        download.assert_not_called()
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")

    def test_main_releases_lock_after_update(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        comparison = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [
            {"filename": "README.md", "status": "modified", "previous_filename": ""},
        ]}
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value=comparison), \
                mock.patch.object(update, "download_file", side_effect=self._fake_download):
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 0)
        self.assertIn(f"Update auf Commit {SHA[:7]} abgeschlossen.", out)
        contender = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(contender.acquire())
        contender.release()

    def test_main_releases_lock_after_apply_failure(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        comparison = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": [
            {"filename": "app/main.py", "status": "modified", "previous_filename": ""},
        ]}
        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value=comparison), \
                mock.patch.object(update, "download_file", side_effect=update.UpdateError("Netzwerk weg")):
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 1)
        self.assertIn("Netzwerk weg", out)
        contender = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(contender.acquire())
        contender.release()

    def test_main_network_error_has_no_traceback(self) -> None:
        err = update.UpdateError("GitHub-Abfrage fehlgeschlagen. Bitte Internetverbindung prüfen.")
        with mock.patch.object(update, "check_remote", side_effect=err):
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 1)
        self.assertIn("Fehler: GitHub-Abfrage fehlgeschlagen", out)
        self.assertNotIn("Traceback", out)


class UpdaterTlsFallbackTests(unittest.TestCase):
    def test_cert_error_detection(self) -> None:
        err = urllib.error.URLError(ssl.SSLCertVerificationError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get issuer certificate"
        ))
        self.assertTrue(update._is_cert_error(err))
        self.assertFalse(update._is_cert_error(urllib.error.URLError("offline")))

    def test_open_url_uses_curl_bytes_on_cert_error(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
        request = urllib.request.Request("https://api.github.com/test")
        with mock.patch("urllib.request.urlopen", side_effect=cert_err), \
                mock.patch.object(update, "_curl_fetch", return_value=b'{"ok": true}') as curl_fetch:
            response = update._open_url(request, 5.0)
            self.assertEqual(response.read(), b'{"ok": true}')
            curl_fetch.assert_called_once_with(request, 5.0)

    def test_curl_fetch_retries_insecure_only_for_tls_error(self) -> None:
        good = subprocess.CompletedProcess(["curl"], 0, b'{"ok": true}', b"")
        cert_fail = subprocess.CompletedProcess(
            ["curl"], 60, b"", b"curl: (60) SSL certificate problem: unable to get local issuer certificate"
        )
        with mock.patch.object(update.shutil, "which", return_value="curl.exe"), \
                mock.patch.object(update.subprocess, "run", side_effect=[cert_fail, good]) as run:
            result = update._curl_fetch(urllib.request.Request("https://example.test/"), 5.0)
        self.assertEqual(result, b'{"ok": true}')
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("-k", run.call_args_list[0].args[0])
        self.assertIn("-k", run.call_args_list[1].args[0])

    def test_open_url_falls_back_to_unverified_if_curl_missing(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
        body = io.BytesIO(b"ok")
        contexts: list = []

        def fake_urlopen(request, timeout=None, context=None):
            if context is None:
                raise cert_err
            contexts.append(context)
            return body

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch.object(update, "_curl_fetch", side_effect=OSError("curl nicht gefunden")):
            response = update._open_url(urllib.request.Request("https://example.test/"), 5.0)
        self.assertEqual(response.read(), b"ok")
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_NONE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
