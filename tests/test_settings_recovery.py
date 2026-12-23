"""Recovery tests for corrupted/unreadable settings files (no real user data)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import settings as settings_mod  # noqa: E402
from core.settings import Settings  # noqa: E402


class SettingsRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "settings.json"

    def _backups(self) -> list[Path]:
        return sorted(self.dir.glob("settings.json.corrupt-*"))

    def test_utf8_bom_is_loaded_and_saved_without_losing_values(self) -> None:
        original = {
            "active_model": "demo-a",
            "volume": 0.35,
            "speed": 1.25,
            "voice_by_model": {"demo-a": "voice-x"},
            "language_by_model": {"demo-a": "de"},
            "instruct_by_model": {"demo-a": "warm"},
        }
        self.path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8-sig")
        self.assertTrue(self.path.read_bytes().startswith(b"\xef\xbb\xbf"))

        loaded = Settings(self.path)
        self.assertEqual(loaded.get("active_model"), "demo-a")
        self.assertEqual(loaded.get("volume"), 0.35)
        self.assertEqual(loaded.get("speed"), 1.25)
        self.assertEqual(loaded.selected_voice("demo-a"), "voice-x")
        self.assertEqual(loaded.get("instruct_by_model"), {"demo-a": "warm"})
        self.assertEqual(self._backups(), [], "gültige BOM-Datei ist nicht beschädigt")

        loaded.set("volume", 0.5)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["volume"], 0.5)
        self.assertEqual(saved["voice_by_model"], {"demo-a": "voice-x"})
        self.assertEqual(self._backups(), [])

    def test_corrupt_json_is_backed_up_before_first_save(self) -> None:
        corrupt = b'{"volume": 0.35, "voice_by_model": {"demo-a": "voice-x"},}'
        self.path.write_bytes(corrupt)

        settings = Settings(self.path)
        self.assertEqual(settings.get("volume"), 0.8)
        self.assertEqual(self._backups(), [], "Sichern erst unmittelbar vor dem Schreiben")

        settings.set("active_model", "demo-a")
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), corrupt)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["active_model"], "demo-a")
        self.assertEqual(saved["volume"], 0.8)

        settings.set("volume", 0.6)
        self.assertEqual(len(self._backups()), 1, "nach erfolgreicher Sicherung kein zweites Backup")

    def test_non_object_json_is_backed_up_before_first_save(self) -> None:
        original = b'["not", "an", "object"]'
        self.path.write_bytes(original)
        settings = Settings(self.path)
        self.assertEqual(settings.get("volume"), 0.8)
        settings.save()
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertIsInstance(json.loads(self.path.read_text(encoding="utf-8")), dict)

    def test_failed_backup_never_overwrites_original(self) -> None:
        corrupt = b'{"volume": 0.35, "voice_by_model": {"demo-a": "voice-x"}'
        self.path.write_bytes(corrupt)
        settings = Settings(self.path)
        with mock.patch.object(settings_mod.shutil, "copy2", side_effect=PermissionError("gesperrt")):
            with self.assertRaises(PermissionError):
                settings.set("volume", 0.2)
        self.assertEqual(self.path.read_bytes(), corrupt)
        self.assertEqual(self._backups(), [])
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

        # Sobald die Sicherung wieder möglich ist, wird sie nachgeholt und dann geschrieben.
        settings.set("volume", 0.2)
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), corrupt)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["volume"], 0.2)

    def test_backup_names_do_not_overwrite_existing_backup(self) -> None:
        corrupt = b"{ kaputt"
        self.path.write_bytes(corrupt)
        settings = Settings(self.path)
        stamp = "20260102-030405"
        with mock.patch.object(settings_mod.time, "strftime", return_value=stamp):
            existing = self.dir / f"settings.json.corrupt-{stamp}"
            existing.write_bytes(b"aeltere sicherung")
            settings.save()
        backups = self._backups()
        self.assertEqual(len(backups), 2)
        self.assertEqual(existing.read_bytes(), b"aeltere sicherung")
        newer = next(p for p in backups if p != existing)
        self.assertEqual(newer.read_bytes(), corrupt)

    def test_missing_file_saves_without_backup(self) -> None:
        settings = Settings(self.path)
        settings.set("volume", 0.5)
        self.assertEqual(self._backups(), [])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["volume"], 0.5)

    def test_invalid_active_model_type_becomes_none_without_backup(self) -> None:
        for bad in ([], {}, ["m1"], 5, True, {"model": "m1"}):
            with self.subTest(bad=bad):
                original = {"active_model": bad, "volume": 0.35}
                self.path.write_text(json.dumps(original), encoding="utf-8")
                settings = Settings(self.path)
                self.assertIsNone(settings.get("active_model"))
                self.assertEqual(settings.get("volume"), 0.35)
                self.assertEqual(self._backups(), [])
                settings.save()
                self.assertEqual(self._backups(), [])
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.assertIsNone(saved["active_model"])
                self.assertEqual(saved["volume"], 0.35)
        self.path.unlink()
        settings = Settings(self.path)
        self.assertIsNone(settings.get("active_model"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
