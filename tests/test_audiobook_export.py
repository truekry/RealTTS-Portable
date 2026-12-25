"""Self-tests for audiobook export (WAV/ZIP, M4B) and the audiobook file store.

Run: python tests/test_audiobook_export.py
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import audiobook_export as exporter  # noqa: E402
from core import audiobook_files as book_files  # noqa: E402
from core.epub import safe_name  # noqa: E402

HAVE_FFMPEG = bool(exporter.find_ffmpeg() and exporter.find_ffprobe())


def _write_wav(path: Path, frames: int = 2400, rate: int = 24000, value: int = 500) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(struct.pack("<h", value) * frames)
    return path


class SafeNameTests(unittest.TestCase):
    def test_keeps_umlauts_and_replaces_invalid_chars(self) -> None:
        self.assertEqual(safe_name("Größe & Maß"), "Größe & Maß")
        self.assertEqual(safe_name('Die Reise: Teil 1/2? "Test"'), "Die Reise Teil 1 2 Test")
        self.assertEqual(safe_name("a\x00b\tc"), "a b c")

    def test_strips_trailing_dots_and_spaces(self) -> None:
        self.assertEqual(safe_name("  Name...   "), "Name")
        self.assertEqual(safe_name("Titel . . "), "Titel")

    def test_reserved_windows_names(self) -> None:
        self.assertEqual(safe_name("CON"), "_CON")
        self.assertEqual(safe_name("nul.txt"), "_nul.txt")
        self.assertEqual(safe_name("COM1"), "_COM1")
        self.assertEqual(safe_name("lpt9"), "_lpt9")

    def test_empty_and_long_values(self) -> None:
        self.assertEqual(safe_name(""), "Unbenannt")
        self.assertEqual(safe_name(None), "Unbenannt")
        self.assertEqual(safe_name("... "), "Unbenannt")
        self.assertEqual(safe_name("???", "Kapitel_001"), "Kapitel_001")
        long_name = safe_name("ä" * 200)
        self.assertLessEqual(len(long_name), 120)
        self.assertFalse(long_name.endswith((" ", ".")))


class FormatCheckTests(unittest.TestCase):
    def test_aliases(self) -> None:
        self.assertEqual(exporter.check_format("zip"), exporter.FORMAT_WAV_ZIP)
        self.assertEqual(exporter.check_format("WAV_ZIP"), exporter.FORMAT_WAV_ZIP)
        self.assertEqual(exporter.check_format("wav-zip"), exporter.FORMAT_WAV_ZIP)
        with mock.patch.object(exporter, "find_ffmpeg", return_value=None):
            with self.assertRaises(exporter.ExportError) as ctx:
                exporter.check_format("m4b")
        self.assertIn("FFmpeg", str(ctx.exception))
        self.assertIn("Andere/Others", str(ctx.exception))
        with mock.patch.object(exporter, "find_ffmpeg", return_value="ffmpeg"), \
             mock.patch.object(exporter, "find_ffprobe", return_value=None):
            with self.assertRaises(exporter.ExportError) as ctx:
                exporter.check_format("m4b")
        self.assertIn("FFprobe", str(ctx.exception))
        self.assertIn("Andere/Others", str(ctx.exception))

    def test_lookup_uses_only_managed_ffmpeg_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin" / "ffmpeg"
            fake_bin.mkdir(parents=True)
            bin_ffmpeg = fake_bin / "ffmpeg.exe"
            bin_ffmpeg.write_bytes(b"MZ")
            path_dir = root / "path"
            path_dir.mkdir()
            path_ffmpeg = path_dir / "ffmpeg.exe"
            path_ffmpeg.write_bytes(b"MZ")
            env_ffmpeg = root / "env-ffmpeg.exe"
            env_ffmpeg.write_bytes(b"MZ")
            with mock.patch.object(exporter.paths, "ROOT", root), \
                 mock.patch.dict("os.environ", {
                     "PATH": str(path_dir),
                     "REALTTS_FFMPEG": str(env_ffmpeg),
                     "REALTTS_FFPROBE": str(env_ffmpeg),
                 }), \
                 mock.patch.object(exporter.shutil, "which", side_effect=AssertionError("PATH lookup forbidden")):
                self.assertIsNone(exporter.find_ffmpeg())
                self.assertIsNone(exporter.find_ffprobe())
                managed = root / "models" / "ffmpeg"
                managed.mkdir(parents=True)
                (managed / "ffmpeg.exe").write_bytes(b"MZ")
                self.assertEqual(exporter.find_ffmpeg(), str(managed / "ffmpeg.exe"))
                self.assertIsNone(exporter.find_ffprobe())
                (managed / "ffprobe.exe").write_bytes(b"MZ")
                self.assertEqual(exporter.find_ffprobe(), str(managed / "ffprobe.exe"))

    def test_unknown_format_rejected(self) -> None:
        for bad in ("mp3", "", None, "wav2"):
            with self.assertRaises(exporter.ExportError):
                exporter.check_format(bad)

    def test_missing_aac_encoder_rejected(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="Encoders:\n V..... mp3\n", stderr="")
        with mock.patch.object(exporter, "find_ffmpeg", return_value="ffmpeg"), \
             mock.patch.object(exporter, "find_ffprobe", return_value="ffprobe"), \
             mock.patch.object(exporter, "_run_tool", return_value=completed):
            with self.assertRaises(exporter.ExportError) as ctx:
                exporter.check_format("m4b")
        self.assertIn("AAC", str(ctx.exception))


class ZipExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.chapters_dir = self.base / "chapters"
        self.out_dir = self.base / "out"
        self.wavs = [
            _write_wav(self.chapters_dir / "c1.wav", 2400, value=111),
            _write_wav(self.chapters_dir / "c2.wav", 4800, value=222),
            _write_wav(self.chapters_dir / "c3.wav", 1200, value=333),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zip_names_order_and_content(self) -> None:
        chapters = [
            ("Kapitel 1", self.wavs[0]),
            ("Kapitel 1", self.wavs[1]),
            ("", self.wavs[2]),
        ]
        result = exporter.export_book(
            "Die Reise: Größe", "Autorin", chapters, "wav_zip", self.out_dir, lambda: None,
        )
        self.assertEqual(result, self.out_dir / "Die Reise Größe.zip")
        self.assertEqual(sorted(p.name for p in self.out_dir.iterdir()), [result.name])
        expected = [
            "Die Reise Größe_Kapitel 1.wav",
            "Die Reise Größe_Kapitel 1_2.wav",
            "Die Reise Größe_Kapitel_003.wav",
        ]
        with zipfile.ZipFile(result) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), expected)
            for name, wav in zip(expected, self.wavs):
                self.assertEqual(archive.read(name), wav.read_bytes())

    def test_duplicate_chapter_names_case_insensitive(self) -> None:
        chapters = [("Teil", self.wavs[0]), ("teil", self.wavs[1]), ("TEIL", self.wavs[2])]
        result = exporter.export_book("Buch", None, chapters, "zip", self.out_dir, None)
        with zipfile.ZipFile(result) as archive:
            self.assertEqual(archive.namelist(), [
                "Buch_Teil.wav", "Buch_teil_2.wav", "Buch_TEIL_3.wav",
            ])

    def test_refuses_to_overwrite_existing_output(self) -> None:
        self.out_dir.mkdir(parents=True)
        existing = self.out_dir / "Buch.zip"
        existing.write_bytes(b"alter Inhalt")
        with self.assertRaises(exporter.ExportError) as ctx:
            exporter.export_book("Buch", "", [("K", self.wavs[0])], "zip", self.out_dir, None)
        self.assertIn("existiert bereits", str(ctx.exception))
        self.assertEqual(existing.read_bytes(), b"alter Inhalt")
        self.assertEqual([p.name for p in self.out_dir.iterdir()], ["Buch.zip"])

    def test_rejects_invalid_chapters_without_leaving_files(self) -> None:
        corrupt = self.chapters_dir / "kaputt.wav"
        corrupt.write_bytes(b"kein wav")
        empty = self.chapters_dir / "leer.wav"
        _write_wav(empty, frames=0)
        other_rate = self.chapters_dir / "rate.wav"
        _write_wav(other_rate, frames=100, rate=16000)
        cases = [
            ([], "keine Kapitel"),
            ([("K", self.chapters_dir / "fehlt.wav")], "fehlt"),
            ([("K", corrupt)], "keine lesbare"),
            ([("K", empty)], "keine Audiodaten"),
            ([("A", self.wavs[0]), ("B", other_rate)], "Audioeigenschaften"),
            (["falsch"], "Paar"),
        ]
        for chapters, needle in cases:
            with self.subTest(chapters=chapters):
                with self.assertRaises(exporter.ExportError) as ctx:
                    exporter.export_book("Buch", "", chapters, "zip", self.out_dir, None)
                self.assertIn(needle, str(ctx.exception))
                self.assertFalse(self.out_dir.exists() and any(self.out_dir.iterdir()))

    def test_long_names_are_truncated(self) -> None:
        title = "Ü" * 120
        chapters = [("K" * 120, self.wavs[0]), ("K" * 120, self.wavs[1])]
        result = exporter.export_book(title, "", chapters, "zip", self.out_dir, None)
        self.assertLessEqual(len(result.name), exporter.MAX_WAV_FILENAME_CHARS)
        with zipfile.ZipFile(result) as archive:
            names = archive.namelist()
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(names)), 2)
        for name in names:
            self.assertLessEqual(len(name), exporter.MAX_WAV_FILENAME_CHARS)
            self.assertTrue(name.endswith(".wav"))

    def test_checkpoint_blocks_and_abort_cleans_up(self) -> None:
        gate = threading.Event()
        entered = threading.Event()
        release_after = {"count": 0}

        def blocking():
            release_after["count"] += 1
            if release_after["count"] == 2:
                entered.set()
                gate.wait(5)

        result: list[Path] = []
        thread = threading.Thread(target=lambda: result.append(exporter.export_book(
            "Buch", "", [("A", self.wavs[0])], "zip", self.out_dir, blocking,
        )))
        thread.start()
        self.assertTrue(entered.wait(3))
        time.sleep(0.1)
        self.assertEqual(result, [])
        gate.set()
        thread.join(5)
        self.assertEqual(result, [self.out_dir / "Buch.zip"])

        out2 = self.base / "out2"

        def abort():
            raise RuntimeError("Abbruch")

        with self.assertRaises(RuntimeError):
            exporter.export_book("Buch", "", [("A", self.wavs[0])], "zip", out2, abort)
        self.assertFalse(out2.exists() and any(out2.iterdir()))

    def test_publish_race_does_not_overwrite(self) -> None:
        self.out_dir.mkdir(parents=True)
        original_publish = exporter._publish

        def racing_publish(temp, final):
            final.write_bytes(b"parallel angelegt")
            original_publish(temp, final)

        with mock.patch.object(exporter, "_publish", side_effect=racing_publish):
            with self.assertRaises(exporter.ExportError):
                exporter.export_book("Buch", "", [("A", self.wavs[0])], "zip", self.out_dir, None)
        self.assertEqual((self.out_dir / "Buch.zip").read_bytes(), b"parallel angelegt")
        self.assertEqual([p.name for p in self.out_dir.iterdir()], ["Buch.zip"])


class M4bExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.chapters_dir = self.base / "chapters"
        self.out_dir = self.base / "out"
        self.wavs = [
            _write_wav(self.chapters_dir / "c1.wav", 24000, value=400),
            _write_wav(self.chapters_dir / "c2.wav", 12000, value=800),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_ffmpeg_fails_before_output(self) -> None:
        with mock.patch.object(exporter, "find_ffmpeg", return_value=None):
            with self.assertRaises(exporter.ExportError) as ctx:
                exporter.export_book(
                    "Buch", "Autor", [("A", self.wavs[0])], "m4b", self.out_dir, None,
                )
        self.assertIn("FFmpeg", str(ctx.exception))
        self.assertIn("Andere/Others", str(ctx.exception))
        self.assertIn("WAV als ZIP-Archiv funktioniert", str(ctx.exception))
        self.assertFalse(self.out_dir.exists() and any(self.out_dir.iterdir()))

    def test_wav_zip_exports_without_any_ffmpeg(self) -> None:
        with mock.patch.object(exporter, "find_ffmpeg", return_value=None), \
             mock.patch.object(exporter, "find_ffprobe", return_value=None):
            result = exporter.export_book(
                "Buch", "Autor", [("A", self.wavs[0])], "wav_zip", self.out_dir, None,
            )
        self.assertEqual(result, self.out_dir / "Buch.zip")
        self.assertTrue(result.is_file())

    def test_checkpoint_abort_before_encoding(self) -> None:
        def abort():
            raise RuntimeError("Abbruch")

        with self.assertRaises(RuntimeError):
            exporter.export_book(
                "Buch", "Autor", [("A", self.wavs[0])], "m4b", self.out_dir, abort,
            )
        self.assertFalse(self.out_dir.exists() and any(self.out_dir.iterdir()))

    @unittest.skipUnless(HAVE_FFMPEG, "FFmpeg/FFprobe nicht verfügbar")
    def test_m4b_chapters_metadata_and_validation(self) -> None:
        title = 'Größe; Teil=1 #Test "Zitat"'
        author = "Jörg Müller"
        chapters = [("Erstes Kapitel", self.wavs[0]), ("Zweites = Kapitel", self.wavs[1])]
        result = exporter.export_book(title, author, chapters, "m4b", self.out_dir, None)
        self.assertEqual(result.suffix, ".m4b")
        self.assertEqual(result.parent, self.out_dir)
        self.assertTrue(result.is_file())
        self.assertEqual([p.name for p in self.out_dir.iterdir()], [result.name])

        probe = subprocess.run(
            [exporter.find_ffprobe(), "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", "-show_chapters", str(result)],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        data = json.loads(probe.stdout)
        audio = [s for s in data["streams"] if s.get("codec_type") == "audio"]
        self.assertTrue(audio)
        self.assertEqual(audio[0]["codec_name"], "aac")
        markers = data["chapters"]
        self.assertEqual(len(markers), 2)
        self.assertAlmostEqual(float(markers[0]["start_time"]), 0.0, places=2)
        self.assertAlmostEqual(float(markers[0]["end_time"]), 1.0, places=2)
        self.assertAlmostEqual(float(markers[1]["start_time"]), 1.0, places=2)
        self.assertAlmostEqual(float(markers[1]["end_time"]), 1.5, places=2)
        self.assertEqual(markers[0]["tags"]["title"], "Erstes Kapitel")
        self.assertEqual(markers[1]["tags"]["title"], "Zweites = Kapitel")
        tags = {k.lower(): v for k, v in data["format"].get("tags", {}).items()}
        self.assertEqual(tags.get("title"), title)
        self.assertEqual(tags.get("artist"), author)

    @unittest.skipUnless(HAVE_FFMPEG, "FFmpeg/FFprobe nicht verfügbar")
    def test_m4b_validation_rejects_missing_chapter(self) -> None:
        fake_probe = subprocess.CompletedProcess(
            [], 0,
            stdout=json.dumps({
                "streams": [{"codec_type": "audio", "codec_name": "aac"}],
                "format": {"format_name": "ipod", "duration": "1.5", "tags": {}},
                "chapters": [{"start_time": 0.0, "end_time": 1.0}],
            }),
            stderr="",
        )
        chapters = exporter._normalize_chapters(
            [("A", self.wavs[0]), ("B", self.wavs[1])]
        )
        with mock.patch.object(exporter, "_run_tool", return_value=fake_probe):
            with self.assertRaises(exporter.ExportError) as ctx:
                exporter._validate_m4b(
                    "ffprobe", self.base / "x.m4b", "Buch", "",
                    chapters, exporter._chapter_plan(chapters),
                )
        self.assertIn("Kapitelmarken", str(ctx.exception))


class AudiobookFileStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name) / "audiobook_files"
        self.base.mkdir(parents=True)
        self.store = book_files.AudiobookFileStore(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_register_list_resolve_delete(self) -> None:
        zip_path = self.base / "Mein Buch.zip"
        zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        m4b_path = self.base / "Mein Buch.m4b"
        m4b_path.write_bytes(b"m4b-inhalt")
        zip_entry = self.store.register(zip_path, title="Mein Buch", author="Anna", format="zip")
        m4b_entry = self.store.register(
            m4b_path, title="Mein Buch", author="Anna", format="m4b", duration_seconds=90.5,
        )
        self.assertRegex(zip_entry["id"], r"^book-[0-9a-f]{16}$")
        self.assertEqual(zip_entry["filename"], "Mein Buch.zip")
        self.assertEqual(zip_entry["format"], "wav_zip")
        self.assertEqual(zip_entry["mime_type"], "application/zip")
        self.assertFalse(zip_entry["playable"])
        self.assertEqual(m4b_entry["mime_type"], "audio/mp4")
        self.assertTrue(m4b_entry["playable"])
        self.assertEqual(m4b_entry["duration_seconds"], 90.5)
        self.assertEqual(m4b_entry["preview"], "Hörbuch · Anna")

        listed = self.store.list()
        self.assertEqual([e["id"] for e in listed], [m4b_entry["id"], zip_entry["id"]])
        self.assertEqual(set(listed[0]), set(book_files.PUBLIC_FIELDS))
        info = self.store.resolve(zip_entry["id"])
        self.assertEqual(info["path"], zip_path)
        self.assertEqual(info["mime_type"], "application/zip")
        self.assertFalse(info["playable"])

        with self.assertRaises(ValueError):
            self.store.register(zip_path, title="Nochmal", format="zip")
        for bad in ("../x", "book-123", "file-" + "0" * 16, ""):
            with self.assertRaises(ValueError):
                self.store.resolve(bad)
        self.assertIsNone(self.store.resolve("book-" + "0" * 16))

        self.assertTrue(self.store.delete(zip_entry["id"]))
        self.assertFalse(zip_path.exists())
        self.assertFalse(self.store.delete(zip_entry["id"]))
        self.assertEqual([e["id"] for e in self.store.list()], [m4b_entry["id"]])

    def test_register_rejects_outside_and_bad_names(self) -> None:
        outside = Path(self._tmp.name) / "draussen.zip"
        outside.write_bytes(b"x")
        with self.assertRaises(ValueError):
            self.store.register(outside, title="X", format="zip")
        wrong_ext = self.base / "Buch.zip"
        wrong_ext.write_bytes(b"x")
        with self.assertRaises(ValueError):
            self.store.register(wrong_ext, title="X", format="m4b")
        with self.assertRaises(ValueError):
            self.store.register(wrong_ext, title="X", format="mp3")

    def test_stale_temp_files_cleaned_and_corrupt_index_reported(self) -> None:
        (self.base / ".Buch.zip.abc123.tmp").write_bytes(b"temp")
        (self.base / "Buch.zip").write_bytes(b"keep")
        store = book_files.AudiobookFileStore(self.base)
        self.assertFalse((self.base / ".Buch.zip.abc123.tmp").exists())
        self.assertTrue((self.base / "Buch.zip").exists())
        (self.base / "index.json").write_text("{kaputt", encoding="utf-8")
        with self.assertRaises(book_files.AudiobookFileIndexError):
            store.list()

    def test_default_output_dir_uses_cache_dir(self) -> None:
        with mock.patch("core.paths.CACHE_DIR", Path(self._tmp.name) / "cache"):
            self.assertEqual(book_files.output_dir(), Path(self._tmp.name) / "cache" / "audiobook_files")


if __name__ == "__main__":
    unittest.main(verbosity=2)
