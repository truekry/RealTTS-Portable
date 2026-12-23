"""Self-tests for the GitHub source updater (no network). Run: python tests/test_update.py"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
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
    def __init__(self, data: bytes, headers: dict[str, str] | None = None) -> None:
        self._stream = io.BytesIO(data)
        self.headers = headers or {}

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def _entry(filename: str, status: str = "modified", previous: str = "", data: bytes | None = None) -> dict:
    entry = {"filename": filename, "status": status, "previous_filename": previous}
    if status != "removed":
        if data is None:
            data = ("NEU: " + filename).encode("utf-8")
        entry["sha"] = _blob_sha(data)
    return entry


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
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(payload).encode())) as urlopen:
            remote = update.check_remote()
        self.assertEqual(remote["sha"], SHA)
        self.assertEqual(remote["message"], "Testupdate\n\nDetails")
        self.assertEqual(remote["date"], "2026-01-02T03:04:05Z")
        self.assertEqual(remote["url"], REMOTE["url"])
        request = urlopen.call_args.args[0]
        context = urlopen.call_args.args[2]
        self.assertEqual(request.full_url, update.COMMITS_URL)
        self.assertTrue(request.full_url.startswith("https://"))
        self.assertEqual(request.get_header("User-agent"), "RealTTS-Portable-Updater")
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_check_remote_errors(self) -> None:
        with mock.patch.object(update, "_urlopen_https", side_effect=urllib.error.URLError("offline")):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch.object(update, "_urlopen_https", side_effect=urllib.error.HTTPError(update.COMMITS_URL, 403, "rate limit", {}, None)):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(b"kein json")):
            with self.assertRaises(update.UpdateError):
                update.check_remote()
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(b'{"sha": "x"}')):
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

    def test_non_utf8_marker_raises_update_error(self) -> None:
        marker = self.root / ".realtts-commit"
        payload = "Grüße\n" + "a" * 40 + "\n"
        for data in (payload.encode("utf-16"), payload.encode("cp1252")):
            with self.subTest(encoding=len(data)):
                marker.write_bytes(data)
                with self.assertRaises(update.UpdateError) as ctx:
                    update.read_local_commit(self.root)
                self.assertIn("Lokaler Update-Marker konnte nicht gelesen werden", str(ctx.exception))
                self.assertEqual(marker.read_bytes(), data)

    def test_main_non_utf8_marker_reports_error_without_traceback(self) -> None:
        marker = self.root / ".realtts-commit"
        data = "Grüße\n".encode("utf-16")
        marker.write_bytes(data)
        with mock.patch.object(update, "check_remote", return_value=REMOTE):
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 1)
        self.assertIn("Lokaler Update-Marker konnte nicht gelesen werden", out)
        self.assertEqual(marker.read_bytes(), data)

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
            _entry("app/main.py"),
            _entry("app/new_file.py", "added"),
            _entry("app/old_stale.py", "removed"),
            _entry("bin/runtime.txt"),
            _entry("tests/old_stale.py", "removed"),
            # tests/x.py steht absichtlich nicht in der Änderungsliste und bleibt unangetastet
            _entry("config/config.yaml"),
            _entry("config/models.json"),
            _entry("extra/not_managed.txt"),
            _entry("README.md"),
            _entry("Update.bat"),
            _entry("package_release.py"),
            _entry("app/__pycache__/x.pyc"),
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
        blob = "c" * 40
        payload = {
            "status": "ahead", "ahead_by": 1, "behind_by": 0,
            "files": [{"filename": "app/main.py", "status": "modified", "previous_filename": "", "sha": blob}],
        }
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(payload).encode())) as urlopen:
            comp = update.compare_commits(local, SHA)
        self.assertEqual(comp["status"], "ahead")
        self.assertEqual(comp["files"], [{
            "filename": "app/main.py", "status": "modified", "previous_filename": "", "sha": blob,
        }])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, update.COMPARE_URL + local + "..." + SHA)
        self.assertEqual(request.get_header("User-agent"), "RealTTS-Portable-Updater")

    def test_compare_commits_refuses_truncated_file_list(self) -> None:
        local = "a" * 40
        files = [{"filename": f"app/f{i}.py", "status": "modified", "previous_filename": ""} for i in range(300)]
        payload = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": files}
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(payload).encode())):
            with self.assertRaises(update.UpdateError) as ctx:
                update.compare_commits(local, SHA)
        self.assertIn("Release-ZIP", str(ctx.exception))
        self.assertIn(update.RELEASES_URL, str(ctx.exception))
        payload["files"] = files[:299]
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(payload).encode())):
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
                with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(payload).encode())):
                    with self.assertRaises(update.UpdateError):
                        update.compare_commits(local, SHA)
        identical = {"status": "identical", "ahead_by": 0, "behind_by": 0}
        with mock.patch.object(update, "_urlopen_https", return_value=_Resp(json.dumps(identical).encode())):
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

    def test_plan_and_apply_new_modules_and_static_files(self) -> None:
        new_paths = [
            "app/core/chapter_store.py",
            "app/core/prepared_files.py",
            "app/core/performance.py",
            "app/core/generation.py",
            "app/web/static/app.js",
            "app/web/static/helpers.js",
            "app/web/static/index.html",
            "app/web/static/styles.css",
            "app/web/static/favicon.svg",
        ]
        files = [_entry(rel, "added") for rel in new_paths]
        files.append(_entry("app/core/old_module.py", "removed"))
        downloads, removals = update.plan_file_changes(self.root, files)
        self.assertEqual(downloads, new_paths)
        self.assertEqual(removals, ["app/core/old_module.py"])

        installed, removed, _ = update.apply_file_changes(
            self.root, files, SHA, downloader=self._fake_download,
        )
        self.assertEqual(installed, len(new_paths))
        self.assertEqual(removed, 0)  # app/core/old_module.py existiert im Testbaum nicht
        for rel in new_paths:
            self.assertEqual((self.root / rel).read_text(encoding="utf-8"), "NEU: " + rel)
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), SHA)

    def test_plan_never_touches_runtime_private_or_cache_data(self) -> None:
        protected = [
            "logs/session.jsonl",
            "cache/chapter.pcm",
            "cache/update-1/backup/app/main.py",
            "voices/qwen/clones.json",
            "voices/private.wav",
            "models/weights.bin",
            "config/settings.json",
            "config/access_token.txt",
            "python_embeded/python.exe",
            ".realtts-commit",
            "app/core/__pycache__/prepared_files.cpython-312.pyc",
            "tests/.pytest_cache/state",
            "app/core/tmp.part",
        ]
        files = []
        for rel in protected:
            files.append(_entry(rel, "modified"))
            files.append(_entry(rel, "removed"))
        downloads, removals = update.plan_file_changes(self.root, files)
        self.assertEqual(downloads, [])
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
            _entry("app/main.py", data=b"NEU"),
            _entry("README.md", data=b"NEU"),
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
            _entry("app/main.py"),
            _entry("app/new_file.py", "added"),
            _entry("app/old_stale.py", "removed"),
            _entry("README.md"),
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
            _entry("app/main.py"),
            _entry("app/new_file.py", "added"),
            _entry("app/old_stale.py", "removed"),
            _entry("README.md"),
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
            _entry("README.md"),
            _entry("app/new_file.py", "added"),
            _entry("app/main.py"),
            _entry("app/old_stale.py", "removed"),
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
                        _entry("app/main.py"),
                        _entry("README.md"),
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
                        _entry("app/main.py"),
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
            _entry("README.md"),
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
            _entry("app/main.py"),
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

    def test_apply_file_changes_reports_progress_per_file(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        payloads = {
            "app/main.py": b"new main " * 20000,
            "README.md": b"new readme\n",
        }
        files = [_entry(rel, data=data) for rel, data in payloads.items()]
        events: list[tuple[int, int, str, int, int | None]] = []

        def fake_open(request, timeout, *, download=False):
            rel = next(rel for rel in payloads if request.full_url.endswith("/" + rel))
            data = payloads[rel]
            return _Resp(data, {"Content-Length": str(len(data))})

        with mock.patch.object(update, "_open_url", side_effect=fake_open):
            installed, removed, total = update.apply_file_changes(
                self.root, files, SHA, progress=lambda *args: events.append(args),
            )
        self.assertEqual(installed, 2)
        self.assertEqual(removed, 0)
        self.assertEqual(total, sum(len(data) for data in payloads.values()))
        self.assertEqual(list(dict.fromkeys(e[2] for e in events)), list(payloads))
        for index, (rel, data) in enumerate(payloads.items(), start=1):
            file_events = [e for e in events if e[2] == rel]
            self.assertTrue(file_events)
            self.assertEqual({e[0] for e in file_events}, {index})
            self.assertEqual({e[1] for e in file_events}, {len(payloads)})
            self.assertEqual({e[4] for e in file_events}, {len(data)})
            dones = [e[3] for e in file_events]
            self.assertEqual(dones[0], 0)
            self.assertEqual(dones[-1], len(data))
            self.assertEqual(dones, sorted(dones))
            self.assertEqual(len(dones), len(set(dones)))
            if len(data) > 64 * 1024:
                self.assertGreater(len(dones), 2)
            self.assertEqual((self.root / rel).read_bytes(), data)

    def test_main_shows_file_progress_in_noninteractive_output(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        payloads = {
            "app/main.py": b"new main " * 20000,
            "README.md": b"new readme\n",
        }
        files = [_entry(rel, data=data) for rel, data in payloads.items()]
        comparison = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "files": files}

        def fake_open(request, timeout, *, download=False):
            rel = next(rel for rel in payloads if request.full_url.endswith("/" + rel))
            data = payloads[rel]
            return _Resp(data, {"Content-Length": str(len(data))})

        with mock.patch.object(update, "check_remote", return_value=REMOTE), \
                mock.patch.object(update, "compare_commits", return_value=comparison), \
                mock.patch.object(update, "_open_url", side_effect=fake_open), \
                mock.patch("builtins.input", side_effect=AssertionError("keine Rückfrage erwartet")):
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 0)
        self.assertNotIn("\r", out)
        lines = out.splitlines()
        for index, rel in enumerate(payloads, start=1):
            matches = [line for line in lines if line.startswith(f"[{index}/2] {rel}")]
            self.assertEqual(len(matches), 1, lines)
            self.assertIn("100 %", matches[0])
            self.assertIn("KB", matches[0])
        self.assertIn("2 Datei(en) geladen", out)
        self.assertIn(f"Update auf Commit {SHA[:7]} abgeschlossen.", out)

    def test_console_progress_noninteractive_one_line_per_file(self) -> None:
        stream = io.StringIO()
        reporter = update._ConsoleProgress(stream)
        self.assertFalse(reporter.interactive)
        reporter.update(1, 2, "app/main.py", 0, None)
        reporter.update(1, 2, "app/main.py", 1024, None)
        reporter.update(2, 2, "README.md", 0, None)
        reporter.update(2, 2, "README.md", 512, None)
        reporter.close()
        self.assertEqual(stream.getvalue().splitlines(), [
            "[1/2] app/main.py  1.0 KB",
            "[2/2] README.md  0.5 KB",
        ])

    def test_console_progress_interactive_uses_carriage_return_and_final_newline(self) -> None:
        class _Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        stream = _Tty()
        reporter = update._ConsoleProgress(stream)
        self.assertTrue(reporter.interactive)
        reporter.update(1, 2, "app/main.py", 0, 1024)
        reporter.update(1, 2, "app/main.py", 512, 1024)
        reporter.update(1, 2, "app/main.py", 1024, 1024)
        reporter.update(2, 2, "README.md", 2048, None)
        reporter.close()
        text = stream.getvalue()
        self.assertIn("\r[1/2] app/main.py", text)
        self.assertIn("50 % (0.5 KB / 1.0 KB)", text)
        self.assertIn("100 % (1.0 KB / 1.0 KB)\n", text)
        self.assertIn("\r[2/2] README.md  2.0 KB", text)
        self.assertTrue(text.endswith("\n"))

    def test_main_tls_error_never_changes_files_or_marker(self) -> None:
        local = "a" * 40
        _write(self.root / ".realtts-commit", local + "\n")
        err = update.UpdateError(
            "GitHub-Abfrage fehlgeschlagen. TLS-Zertifikatsprüfung fehlgeschlagen."
        )
        with mock.patch.object(update, "check_remote", side_effect=err), \
                mock.patch.object(update, "download_file") as download:
            code, out = self._run_main(["--yes"])
        self.assertEqual(code, 1)
        download.assert_not_called()
        self.assertIn("TLS-Zertifikatsprüfung", out)
        self.assertEqual((self.root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((self.root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)

    def test_main_network_error_has_no_traceback(self) -> None:
        err = update.UpdateError("GitHub-Abfrage fehlgeschlagen. Bitte Internetverbindung prüfen.")
        with mock.patch.object(update, "check_remote", side_effect=err):
            code, out = self._run_main(["--check"])
        self.assertEqual(code, 1)
        self.assertIn("Fehler: GitHub-Abfrage fehlgeschlagen", out)
        self.assertNotIn("Traceback", out)


class UpdaterSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cert_error_detection(self) -> None:
        err = urllib.error.URLError(ssl.SSLCertVerificationError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get issuer certificate"
        ))
        self.assertTrue(update._is_cert_error(err))
        self.assertTrue(update._is_tls_error(err))
        self.assertFalse(update._is_cert_error(urllib.error.URLError("offline")))
        self.assertFalse(update._is_tls_error(urllib.error.URLError("offline")))

    def test_open_url_uses_curl_bytes_on_cert_error(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
        request = urllib.request.Request("https://api.github.com/test")
        contexts: list[ssl.SSLContext] = []

        def fail(request, timeout, context):
            contexts.append(context)
            raise cert_err

        with mock.patch.object(update, "_urlopen_https", side_effect=fail), \
                mock.patch.object(update, "_curl_fetch", return_value=b'{"ok": true}') as curl_fetch:
            response = update._open_url(request, 5.0)
            self.assertEqual(response.read(), b'{"ok": true}')
            curl_fetch.assert_called_once_with(request, 5.0)
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(contexts[0].check_hostname)

    def test_ssl_context_enforces_verification_and_loads_bundle(self) -> None:
        context = update._ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertTrue(update.CACERT_FILE.is_file())
        self.assertGreater(context.cert_store_stats()["x509_ca"], 100)

    def test_bundled_ca_bundle_is_mozilla_bundle(self) -> None:
        text = update.CACERT_FILE.read_text(encoding="utf-8", errors="replace")
        self.assertIn("Bundle of CA Root Certificates", text)
        self.assertIn("BEGIN CERTIFICATE", text)
        self.assertGreaterEqual(text.count("BEGIN CERTIFICATE"), 100)

    def test_ssl_context_without_bundle_still_requires_verification(self) -> None:
        with mock.patch.object(update, "CACERT_FILE", self.base / "missing-ca.pem"):
            context = update._ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_ssl_context_rejects_broken_bundle(self) -> None:
        broken = self.base / "broken-ca.pem"
        broken.write_text("not a certificate\n", encoding="ascii")
        with mock.patch.object(update, "CACERT_FILE", broken):
            with self.assertRaises(update.UpdateError) as ctx:
                update._ssl_context()
        self.assertIn("CA-Bundle", str(ctx.exception))

    def test_curl_fetch_uses_verified_curl_only(self) -> None:
        good = subprocess.CompletedProcess(["curl"], 0, b'{"ok": true}', b"")
        with mock.patch.object(update, "_find_curl", return_value="C:/Windows/System32/curl.exe"), \
                mock.patch.object(update.subprocess, "run", return_value=good) as run:
            result = update._curl_fetch(urllib.request.Request("https://example.test/"), 5.0)
        self.assertEqual(result, b'{"ok": true}')
        args = run.call_args.args[0]
        self.assertEqual(args[0], "C:/Windows/System32/curl.exe")
        self.assertEqual(args[1], "-q")
        self.assertIn("--proto", args)
        self.assertIn("=https", args)
        self.assertIn("--proto-redir", args)
        self.assertEqual(args[args.index("--proto") + 1], "=https")
        self.assertEqual(args[args.index("--proto-redir") + 1], "=https")
        self.assertNotIn("-k", args)
        self.assertNotIn("--insecure", args)

    def test_curl_fetch_api_keeps_bounded_total_timeout(self) -> None:
        good = subprocess.CompletedProcess(["curl"], 0, b'{"ok": true}', b"")
        with mock.patch.object(update, "_find_curl", return_value="curl.exe"), \
                mock.patch.object(update.subprocess, "run", return_value=good) as run:
            update._curl_fetch(urllib.request.Request("https://example.test/"), 20.0)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--max-time") + 1], "20")
        self.assertNotIn("--speed-limit", args)
        self.assertEqual(run.call_args.kwargs["timeout"], 25.0)

    def test_curl_fetch_download_uses_stall_limit_and_generous_cap(self) -> None:
        good = subprocess.CompletedProcess(["curl"], 0, b"blob", b"")
        with mock.patch.object(update, "_find_curl", return_value="curl.exe"), \
                mock.patch.object(update.subprocess, "run", return_value=good) as run:
            result = update._curl_fetch(
                urllib.request.Request("https://example.test/blob.bin"),
                update.DOWNLOAD_TIMEOUT, download=True,
            )
        self.assertEqual(result, b"blob")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--proto") + 1], "=https")
        self.assertEqual(args[args.index("--proto-redir") + 1], "=https")
        self.assertEqual(args[args.index("--speed-limit") + 1], str(update.DOWNLOAD_STALL_MIN_SPEED))
        self.assertEqual(args[args.index("--speed-time") + 1], str(int(update.DOWNLOAD_TIMEOUT)))
        self.assertEqual(args[args.index("--max-time") + 1], str(int(update.DOWNLOAD_MAX_TIME)))
        self.assertEqual(run.call_args.kwargs["timeout"], update.DOWNLOAD_MAX_TIME + 5.0)
        self.assertNotIn("-k", args)
        self.assertNotIn("--insecure", args)
        # 51.2 MiB DLL at 200 KiB/s (~262 s) must not hit the absolute cap.
        self.assertGreater(update.DOWNLOAD_MAX_TIME, 53_699_072 / (200 * 1024))

    def test_open_url_download_uses_download_curl_mode(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
        request = urllib.request.Request("https://example.test/blob.bin")
        with mock.patch.object(update, "_urlopen_https", side_effect=cert_err), \
                mock.patch.object(update, "_curl_fetch", return_value=b"blob") as curl_fetch:
            response = update._open_url(request, update.DOWNLOAD_TIMEOUT, download=True)
            self.assertEqual(response.read(), b"blob")
        curl_fetch.assert_called_once_with(request, update.DOWNLOAD_TIMEOUT, download=True)

    def test_curl_fetch_rejects_non_https(self) -> None:
        with mock.patch.object(update, "_find_curl", return_value="curl.exe"), \
                mock.patch.object(update.subprocess, "run") as run:
            with self.assertRaises(update.UpdateError):
                update._curl_fetch(urllib.request.Request("http://example.test/"), 5.0)
        run.assert_not_called()

    def test_curl_fetch_cert_failure_does_not_retry_insecure(self) -> None:
        cert_fail = subprocess.CompletedProcess(
            ["curl"], 60, b"", b"curl: (60) SSL certificate problem: unable to get local issuer certificate"
        )
        with mock.patch.object(update, "_find_curl", return_value="curl.exe"), \
                mock.patch.object(update.subprocess, "run", side_effect=[cert_fail, cert_fail]) as run:
            with self.assertRaises(OSError) as ctx:
                update._curl_fetch(urllib.request.Request("https://example.test/"), 5.0)
        self.assertIn("certificate", str(ctx.exception).lower())
        self.assertEqual(run.call_count, 1)
        args = run.call_args.args[0]
        self.assertNotIn("-k", args)
        self.assertNotIn("--insecure", args)

    def test_https_redirect_handler_allows_https_and_blocks_http(self) -> None:
        handler = update._HttpsOnlyRedirectHandler()
        request = urllib.request.Request("https://example.test/a")
        allowed = handler.redirect_request(request, None, 302, "Found", {}, "https://example.test/b")
        self.assertEqual(allowed.full_url, "https://example.test/b")
        with self.assertRaises(update.UpdateError):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.test/b")
        with self.assertRaises(update.UpdateError):
            handler.redirect_request(request, None, 302, "Found", {}, "ftp://example.test/b")

    def test_open_url_rejects_non_https(self) -> None:
        with mock.patch.object(update, "_urlopen_https") as urlopen:
            with self.assertRaises(update.UpdateError):
                update._open_url(urllib.request.Request("http://example.test/"), 5.0)
        urlopen.assert_not_called()

    def test_open_url_fails_closed_on_tls_error(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
        contexts: list = []

        def fake_urlopen(request, timeout, context):
            contexts.append(context)
            raise cert_err

        with mock.patch.object(update, "_urlopen_https", side_effect=fake_urlopen), \
                mock.patch.object(update, "_curl_fetch", side_effect=OSError("curl cert fail")):
            with self.assertRaises(update.UpdateError) as ctx:
                update._open_url(urllib.request.Request("https://example.test/"), 5.0)
        message = str(ctx.exception)
        self.assertIn("TLS-Zertifikats", message)
        self.assertIn("curl cert fail", message)
        self.assertIn(update.RELEASES_URL, message)
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(contexts[0].check_hostname)

    def test_open_url_missing_curl_and_trust_fails_with_manual_hint(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
        with mock.patch.object(update, "_urlopen_https", side_effect=cert_err), \
                mock.patch.object(update, "_find_curl", return_value=None):
            with self.assertRaises(update.UpdateError) as ctx:
                update._open_url(urllib.request.Request("https://example.test/"), 5.0)
        message = str(ctx.exception)
        self.assertIn("curl nicht gefunden", message)
        self.assertIn(update.RELEASES_URL, message)

    def test_check_remote_cert_failure_mentions_manual_download(self) -> None:
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
        with mock.patch.object(update, "_urlopen_https", side_effect=cert_err), \
                mock.patch.object(update, "_find_curl", return_value=None):
            with self.assertRaises(update.UpdateError) as ctx:
                update.check_remote()
        message = str(ctx.exception)
        self.assertIn("GitHub-Abfrage fehlgeschlagen", message)
        self.assertIn(update.RELEASES_URL, message)

    def test_download_file_uses_concrete_commit_sha_and_https(self) -> None:
        dest = self.base / "staging" / "README.md"
        captured: list[urllib.request.Request] = []
        options: list[tuple[float, bool]] = []

        def fake_open(request, timeout, *, download=False):
            captured.append(request)
            options.append((timeout, download))
            return _Resp(b"new readme\n")

        with mock.patch.object(update, "_open_url", side_effect=fake_open):
            update.download_file("README.md", SHA, dest)
        self.assertEqual(dest.read_bytes(), b"new readme\n")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].full_url, update.RAW_URL + SHA + "/README.md")
        self.assertNotIn(update.BRANCH + "/", captured[0].full_url)
        self.assertTrue(captured[0].full_url.startswith("https://"))
        self.assertEqual(options, [(update.DOWNLOAD_TIMEOUT, True)])

    def test_download_file_rejects_invalid_commit_sha(self) -> None:
        with mock.patch.object(update, "_open_url") as open_url:
            with self.assertRaises(update.UpdateError):
                update.download_file("README.md", "main", self.base / "README.md")
        open_url.assert_not_called()

    def test_download_file_interrupted_raises_update_error(self) -> None:
        class BrokenResp:
            def __init__(self) -> None:
                self.calls = 0

            def read(self, size: int = -1) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    return b"partial"
                raise http.client.IncompleteRead(b"partial", 100)

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> bool:
                return False

        with mock.patch.object(update, "_open_url", return_value=BrokenResp()):
            with self.assertRaises(update.UpdateError) as ctx:
                update.download_file("README.md", SHA, self.base / "README.md")
        self.assertIn("Download von README.md fehlgeschlagen", str(ctx.exception))

    def test_download_file_reports_progress_with_content_length(self) -> None:
        dest = self.base / "staging" / "app.js"
        data = b"x" * (150 * 1024 + 123)
        events: list[tuple[int, int | None]] = []
        with mock.patch.object(
            update, "_open_url", return_value=_Resp(data, {"Content-Length": str(len(data))}),
        ):
            update.download_file(
                "app/web/static/app.js", SHA, dest,
                progress=lambda done, total: events.append((done, total)),
            )
        self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(events[0], (0, len(data)))
        self.assertEqual(events[-1], (len(data), len(data)))
        self.assertGreater(len(events), 2)
        self.assertEqual({total for _, total in events}, {len(data)})
        dones = [done for done, _ in events]
        self.assertEqual(dones, sorted(dones))
        self.assertEqual(len(dones), len(set(dones)))

    def test_download_file_progress_without_or_invalid_content_length(self) -> None:
        data = b"y" * (130 * 1024)
        responses = [
            _Resp(data),
            _Resp(data, {"Content-Length": "abc"}),
            _Resp(data, {"Content-Length": "-5"}),
            _Resp(data, {"Content-Length": "0"}),
            io.BytesIO(data),
        ]
        for response in responses:
            with self.subTest(response=type(response).__name__):
                dest = self.base / "staging" / "app.js"
                events: list[tuple[int, int | None]] = []
                with mock.patch.object(update, "_open_url", return_value=response):
                    update.download_file(
                        "app/web/static/app.js", SHA, dest,
                        progress=lambda done, total: events.append((done, total)),
                    )
                self.assertEqual(dest.read_bytes(), data)
                self.assertTrue(events)
                self.assertEqual({total for _, total in events}, {None})
                self.assertEqual(events[-1][0], len(data))
                dones = [done for done, _ in events]
                self.assertEqual(dones, sorted(dones))
                self.assertEqual(len(dones), len(set(dones)))

    def test_missing_curl_and_trust_leaves_installation_untouched(self) -> None:
        root = self.base / "portable"
        _write(root / "app/main.py", "alt main\n")
        _write(root / ".realtts-commit", "a" * 40 + "\n")
        cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
        with mock.patch.object(update, "_urlopen_https", side_effect=cert_err), \
                mock.patch.object(update, "_find_curl", return_value=None):
            out = io.StringIO()
            with mock.patch.object(update, "ROOT", root), contextlib.redirect_stdout(out):
                code = update.main(["--yes"])
        self.assertEqual(code, 1)
        self.assertIn(update.RELEASES_URL, out.getvalue())
        self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((root / ".realtts-commit").read_text(encoding="utf-8").strip(), "a" * 40)

    def test_update_file_with_spaces_loads_bundle(self) -> None:
        portable = self.base / "RealTTS Portable Test"
        app_dir = portable / "app"
        (app_dir / "core").mkdir(parents=True)
        shutil.copy2(APP_DIR / "update.py", app_dir / "update.py")
        shutil.copy2(APP_DIR / "cacert.pem", app_dir / "cacert.pem")
        shutil.copy2(APP_DIR / "core" / "__init__.py", app_dir / "core" / "__init__.py")
        shutil.copy2(APP_DIR / "core" / "instance_lock.py", app_dir / "core" / "instance_lock.py")
        expected_cacert = str(app_dir / "cacert.pem")
        code = (
            "import ssl, sys\n"
            f"sys.path.insert(0, {str(app_dir)!r})\n"
            "import update\n"
            "assert update.CACERT_FILE.is_file(), update.CACERT_FILE\n"
            f"assert str(update.CACERT_FILE) == {expected_cacert!r}, update.CACERT_FILE\n"
            "assert ' ' in str(update.CACERT_FILE)\n"
            "ctx = update._ssl_context()\n"
            "assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname\n"
            "print('OK')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stdout)

    def test_mutation_during_download_never_replaces_files(self) -> None:
        root = self.base / "portable"
        local = "a" * 40
        _write(root / ".realtts-commit", local + "\n")
        _write(root / "app/main.py", "alt main\n")
        _write(root / "app/stale.py", "stale\n")
        files = [
            _entry("app/main.py", data=b"expected main"),
            _entry("app/stale.py", "removed"),
        ]
        destroyed: list[str] = []

        def tampered(rel: str, sha: str, dest: Path) -> None:
            destroyed.append(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("tampered", encoding="utf-8")

        with self.assertRaises(update.UpdateError) as ctx:
            update.apply_file_changes(root, files, SHA, downloader=tampered)
        self.assertIn("Integritätsprüfung fehlgeschlagen", str(ctx.exception))
        self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((root / "app/stale.py").read_text(encoding="utf-8"), "stale\n")
        self.assertEqual((root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        self.assertEqual(list((root / "cache").glob("update-*")), [])

    def test_all_downloads_verified_before_install(self) -> None:
        root = self.base / "portable"
        local = "a" * 40
        _write(root / ".realtts-commit", local + "\n")
        _write(root / "app/main.py", "alt main\n")
        _write(root / "app/old.py", "old\n")
        files = [
            _entry("app/main.py", data=b"good new main"),
            _entry("app/old.py", "removed"),
            _entry("README.md", data=b"expected readme"),
        ]

        def partial_tamper(rel: str, sha: str, dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if rel == "README.md":
                dest.write_text("wrong readme", encoding="utf-8")
            else:
                dest.write_text("good new main", encoding="utf-8")

        with self.assertRaises(update.UpdateError):
            update.apply_file_changes(root, files, SHA, downloader=partial_tamper)
        # Auch die zuvor korrekt geladene Datei und das Entfernen wurden nicht installiert.
        self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((root / "app/old.py").read_text(encoding="utf-8"), "old\n")
        self.assertFalse((root / "README.md").exists())
        self.assertEqual((root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        self.assertEqual(list((root / "cache").glob("update-*")), [])

    def test_missing_expected_hash_refuses_before_install(self) -> None:
        root = self.base / "portable"
        _write(root / ".realtts-commit", "a" * 40 + "\n")
        _write(root / "app/main.py", "alt main\n")
        files = [{"filename": "app/main.py", "status": "modified", "previous_filename": ""}]
        downloader = mock.Mock()
        with self.assertRaises(update.UpdateError) as ctx:
            update.apply_file_changes(root, files, SHA, downloader=downloader)
        self.assertIn("Datei-Hash", str(ctx.exception))
        downloader.assert_not_called()
        self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")

    def test_interrupted_download_never_installs_partial_file(self) -> None:
        root = self.base / "portable"
        local = "a" * 40
        _write(root / ".realtts-commit", local + "\n")
        _write(root / "app/main.py", "alt main\n")
        files = [_entry("app/main.py", data=b"new main")]

        class BrokenResp:
            def __init__(self) -> None:
                self.calls = 0

            def read(self, size: int = -1) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    return b"new "
                raise http.client.IncompleteRead(b"new ", 100)

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> bool:
                return False

        with mock.patch.object(update, "_open_url", return_value=BrokenResp()):
            with self.assertRaises(update.UpdateError):
                update.apply_file_changes(root, files, SHA)
        self.assertEqual((root / "app/main.py").read_text(encoding="utf-8"), "alt main\n")
        self.assertEqual((root / ".realtts-commit").read_text(encoding="utf-8").strip(), local)
        self.assertEqual(list((root / "cache").glob("update-*")), [])

    def test_no_insecure_tls_fallback_in_updater_source(self) -> None:
        source = (APP_DIR / "update.py").read_text(encoding="utf-8")
        self.assertNotIn("_create_unverified_context", source)
        self.assertNotIn('"-k"', source)
        self.assertNotIn("--insecure", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
