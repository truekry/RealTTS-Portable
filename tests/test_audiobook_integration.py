"""End-to-end audiobook test: HTTP upload, real EPUB/export/files, fake TTS engine."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import core  # noqa: E402
from core import clones, designs, pronunciation  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from engines.base import AudioChunk, LoadCancelled, Voice  # noqa: E402
from web.server import create_server  # noqa: E402
from web.service import AppService  # noqa: E402


def _isolated_patches(root: Path) -> list:
    clone_dir = root / "voices" / "qwen" / "clones"

    def rel_tmp(path) -> str:
        return Path(os.path.relpath(Path(path).resolve(), root.resolve())).as_posix()

    def resolve_tmp(relative: str) -> Path:
        candidate = (root / relative).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Pfad verlässt Testordner: {relative}")
        return candidate

    return [
        mock.patch.object(clones, "CLONES_DIR", clone_dir),
        mock.patch.object(clones, "CLONES_FILE", root / "voices" / "qwen" / "clones.json"),
        mock.patch.object(clones, "rel", rel_tmp),
        mock.patch.object(clones, "resolve_relative", resolve_tmp),
        mock.patch.object(designs, "DESIGNS_FILE", root / "voices" / "qwen" / "designs.json"),
        mock.patch.object(pronunciation, "PRONUNCIATION_FILE", root / "voices" / "pronunciation.json"),
        mock.patch.object(settings_mod, "SETTINGS_FILE", root / "config" / "settings.json"),
        mock.patch.object(playback_mod, "LOGS_DIR", root / "logs"),
        mock.patch.object(playback_mod, "METRICS_FILE", root / "logs" / "metrics.jsonl"),
        mock.patch("core.paths.CACHE_DIR", root / "cache"),
    ]


def _epub_bytes() -> bytes:
    def xhtml(body: str) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops">'
            f"<head><title>Kapitel</title></head><body>{body}</body></html>"
        )

    container = (
        '<?xml version="1.0"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Die Reise</dc:title><dc:creator>Erika Mustermann</dc:creator>'
        '</metadata><manifest>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>'
    )
    nav = xhtml(
        '<nav epub:type="toc"><ol>'
        '<li><a href="c1.xhtml">Kapitel 1</a></li>'
        '<li><a href="c2.xhtml">Kapitel 2</a></li>'
        '</ol></nav>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/nav.xhtml", nav)
        archive.writestr("OEBPS/c1.xhtml", xhtml("<h1>Kapitel 1</h1><p>Erster Satz.</p>"))
        archive.writestr("OEBPS/c2.xhtml", xhtml("<h1>Kapitel 2</h1><p>Zweiter Satz.</p>"))
    return buffer.getvalue()


class _FakeEngine:
    hook = None

    def __init__(self, model: dict) -> None:
        self.model = model
        self.texts: list[str] = []

    def list_voices(self) -> list[Voice]:
        return [Voice(id="fake:de", label="Fake", language="de", language_name="german")]

    def load(self, root, cancel=None) -> None:
        if cancel is not None and cancel.is_set():
            raise LoadCancelled("abgebrochen")

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event,
                          instruct: str = "", generation=None):
        self.texts.append(text)
        hook = type(self).hook
        if callable(hook):
            hook(self, text, len(self.texts), cancel)
        if cancel.is_set():
            return
        yield AudioChunk(pcm=b"\x10\x00" * 2400, sample_rate=24000)

    def unload(self) -> None:
        pass


class _FakeThermal:
    limit = 87.0

    def snapshot(self) -> dict:
        return {"cpu": None, "gpus": {}, "state": "ok", "reason": "", "limit": 87.0}

    def checkpoint(self, gpu_ids=(), cancelled=None) -> None:
        if callable(cancelled) and cancelled():
            from core.thermal import ThermalCancelled
            raise ThermalCancelled("abgebrochen")

    def shutdown(self) -> None:
        pass


class AudiobookHttpIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        _FakeEngine.hook = None
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        patches = _isolated_patches(self.root) + [
            mock.patch("web.service.create_engine", side_effect=lambda model: _FakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _FakeEngine(model)),
            mock.patch("core.audiobook_jobs.create_engine", side_effect=lambda model: _FakeEngine(model)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.service = AppService()
        self.service.thermal.shutdown()
        self.service.thermal = _FakeThermal()
        self.addCleanup(self.service.shutdown)
        model = next(m for m in self.service.manager.models() if "de" in m.get("languages", []))
        self.model_id = model["id"]
        original_status = self.service.manager.status

        def installed_status(model_id: str) -> dict:
            result = dict(original_status(model_id))
            if model_id == self.model_id:
                result["installed"] = True
            return result

        self.service.manager.status = installed_status
        self.service.active_model_id = self.model_id
        self.service.settings.set("active_model", self.model_id, save=False)
        self.server = create_server(self.service, host="127.0.0.1", port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.token = self.server.token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _request(self, method: str, path: str, data: bytes | None = None,
                 headers: dict | None = None) -> tuple[int, dict, bytes]:
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-App-Token", self.token)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _json_post(self, path: str, payload: dict) -> tuple[int, dict, bytes]:
        return self._request(
            "POST", path, json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json"},
        )

    def _wait_job_state(self, job_id: str, states, timeout: float = 12.0) -> dict:
        if isinstance(states, str):
            states = {states}
        deadline = time.monotonic() + timeout
        job = None
        while time.monotonic() < deadline:
            job = next((item for item in self.service.snapshot()["audiobooks"]
                        if item["id"] == job_id), None)
            if job is not None and job["state"] in states:
                return job
            time.sleep(0.02)
        self.fail(f"Zustand {states} nicht erreicht: {job}")

    def _upload_epub(self, filename: str = "Die Reise.epub") -> dict:
        status, _headers, body = self._request(
            "POST", "/api/audiobook/import", _epub_bytes(),
            {
                "Content-Type": "application/epub+zip",
                "X-Filename": urllib.parse.quote(filename),
            },
        )
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_upload_start_export_and_files_download(self) -> None:
        status, _headers, body = self._request(
            "POST", "/api/audiobook/import", _epub_bytes(),
            {
                "Content-Type": "application/epub+zip",
                "X-Filename": urllib.parse.quote("Die Reise.epub"),
            },
        )
        self.assertEqual(status, 200, body)
        imported = json.loads(body)
        self.assertEqual(imported["title"], "Die Reise")
        self.assertEqual(imported["author"], "Erika Mustermann")
        self.assertEqual(imported["chapters"], ["Kapitel 1", "Kapitel 2"])
        self.assertEqual(imported["empty_chapters"], [])

        status, _headers, body = self._json_post("/api/audiobook/start", {
            "id": imported["id"], "chapters": [0, 1], "format": "zip",
            "voice_id": "fake:de",
        })
        self.assertEqual(status, 200, body)
        deadline = time.monotonic() + 12.0
        job = None
        while time.monotonic() < deadline:
            job = next(item for item in self.service.snapshot()["audiobooks"]
                       if item["id"] == imported["id"])
            if job["state"] in ("done", "error", "cancelled"):
                break
            time.sleep(0.02)
        self.assertIsNotNone(job)
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(job["chapter"], 1)
        self.assertGreaterEqual(job["segments"], 1)

        output = self.root / "cache" / "audiobook_files" / "Die Reise.zip"
        self.assertTrue(output.is_file())
        job_dir = self.root / "cache" / "audiobooks" / imported["id"]
        self.assertFalse(job_dir.exists())
        self.assertFalse((job_dir / "source.epub").exists())
        with zipfile.ZipFile(output) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), [
                "Die Reise_Kapitel 1.wav", "Die Reise_Kapitel 2.wav",
            ])
            for name in archive.namelist():
                with archive.open(name) as wav:
                    self.assertEqual(wav.read(4), b"RIFF")

        status, _headers, body = self._request("GET", "/api/files")
        self.assertEqual(status, 200)
        files = json.loads(body)["files"]
        self.assertEqual(len(files), 1)
        entry = files[0]
        self.assertEqual(entry["filename"], "Die Reise.zip")
        self.assertFalse(entry["playable"])
        self.assertEqual(entry["mime_type"], "application/zip")

        query = urllib.parse.urlencode({"id": entry["id"], "token": self.token})
        status, headers, body = self._request("GET", f"/api/files/audio?{query}")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/zip")
        self.assertTrue(headers.get("Content-Disposition", "").startswith("attachment"))
        self.assertTrue(body.startswith(b"PK"))
        self.assertEqual(body, output.read_bytes())


    def test_m4b_without_managed_ffmpeg_reports_hint_and_zip_still_exports(self) -> None:
        status, _headers, body = self._request(
            "POST", "/api/audiobook/import", _epub_bytes(),
            {
                "Content-Type": "application/epub+zip",
                "X-Filename": urllib.parse.quote("Ohne FFmpeg.epub"),
            },
        )
        self.assertEqual(status, 200, body)
        imported = json.loads(body)
        with mock.patch("core.audiobook_export.find_ffmpeg", return_value=None), \
                mock.patch("core.audiobook_export.find_ffprobe", return_value=None):
            status, _headers, body = self._json_post("/api/audiobook/start", {
                "id": imported["id"], "chapters": [0], "format": "m4b",
                "voice_id": "fake:de",
            })
            self.assertEqual(status, 400, body)
            error = json.loads(body).get("error", "")
            self.assertIn("„Andere“", error)
            self.assertIn("WAV als ZIP-Archiv", error)
            job = next(item for item in self.service.snapshot()["audiobooks"]
                       if item["id"] == imported["id"])
            self.assertEqual(job["state"], "imported")
            self.assertEqual(job["error"], "")
            status, _headers, body = self._json_post("/api/audiobook/start", {
                "id": imported["id"], "chapters": [0], "format": "zip",
                "voice_id": "fake:de",
            })
            self.assertEqual(status, 200, body)
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                job = next(item for item in self.service.snapshot()["audiobooks"]
                           if item["id"] == imported["id"])
                if job["state"] in ("done", "error", "cancelled"):
                    break
                time.sleep(0.02)
        self.assertEqual(job["state"], "done", job)
        self.assertTrue((self.root / "cache" / "audiobook_files" / "Die Reise.zip").is_file())

    def test_http_stop_resume_job(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        entered = threading.Event()

        def hook(engine, text, call_index, cancel):
            if call_index == 1:
                entered.set()
                gate.wait(10.0)

        _FakeEngine.hook = hook
        self.addCleanup(lambda: setattr(_FakeEngine, "hook", None))
        imported = self._upload_epub()
        status, _headers, body = self._json_post("/api/audiobook/start", {
            "id": imported["id"], "chapters": [0, 1], "format": "zip",
            "voice_id": "fake:de",
        })
        self.assertEqual(status, 200, body)
        self._wait(entered.is_set, message="Synthese nicht erreicht")

        status, _headers, body = self._json_post("/api/audiobook/action", {
            "id": imported["id"], "action": "stop",
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["state"], "stopping")
        gate.set()
        stopped = self._wait_job_state(imported["id"], "stopped")
        self.assertEqual(stopped["error"], "")
        status, _headers, body = self._json_post("/api/audiobook/action", {
            "id": imported["id"], "action": "resume",
        })
        self.assertEqual(status, 200, body)
        self.assertIn(json.loads(body)["state"], ("queued", "generating", "exporting"))
        done = self._wait_job_state(imported["id"], "done")
        self.assertEqual(done["error"], "")
        self.assertTrue((self.root / "cache" / "audiobook_files" / "Die Reise.zip").is_file())

    def test_http_cancel_keep_protection_and_removal(self) -> None:
        imported = self._upload_epub()
        job_dir = self.root / "cache" / "audiobooks" / imported["id"]
        self.assertTrue(job_dir.is_dir())
        status, _headers, body = self._json_post("/api/audiobook/action", {
            "id": imported["id"], "action": "cancel", "keep": True,
        })
        self.assertEqual(status, 400, body)
        self.assertTrue(job_dir.is_dir())
        status, _headers, body = self._json_post("/api/audiobook/action", {
            "id": imported["id"], "action": "cancel", "keep": False,
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["state"], "cancelled")
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            present = any(item["id"] == imported["id"]
                          for item in self.service.snapshot()["audiobooks"])
            if not present:
                break
            time.sleep(0.02)
        else:
            self.fail("Abgebrochener Auftrag nicht entfernt")
        self.assertFalse(job_dir.exists())

    def _wait(self, predicate, timeout: float = 10.0, message: str = "Bedingung nicht erfüllt"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.01)
        self.fail(message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
