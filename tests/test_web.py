"""HTTP/API self-tests for the browser GUI (no network, no real synthesis).

Run with the portable interpreter: python tests/test_web.py
The service uses the portable folder's config/models.json and settings; test settings are restored.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import clones, designs  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import pronunciation  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from engines.base import AudioChunk, Voice  # noqa: E402
from version import VERSION  # noqa: E402
from web.server import RequestHandler, create_server  # noqa: E402
from web.service import BOOT_ID, ApiError, AppService  # noqa: E402


def _isolated_voice_patches(root: Path) -> list:
    """Redirect voice registries and settings to a temporary root."""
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
    ]


def _http_request(base: str, method: str, path: str, body=None, *, token: str | None = None,
                  content_type: str = "application/json", origin: str | None = None,
                  raw_body: bytes | None = None, host: str | None = None, timeout: float = 15):
    data = raw_body
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    headers = {"X-Real-Test": "1"}
    if token is not None:
        headers["X-App-Token"] = token
    if content_type and data is not None:
        headers["Content-Type"] = content_type
    if origin is not None:
        headers["Origin"] = origin
    if host is not None:
        headers["Host"] = host
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _http_json(base: str, method: str, path: str, body=None, **kwargs):
    status, headers, raw = _http_request(base, method, path, body, **kwargs)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        payload = None
    return status, payload, headers


class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patches = _isolated_voice_patches(Path(cls._tmp.name))
        for patch in cls._patches:
            patch.start()
        cls.service = AppService()
        cls.server = create_server(cls.service, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.token = cls.server.token
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        snap = cls.service.snapshot()
        cls.original_settings = dict(snap["settings"])
        # wait until the audio worker has sent its first callback (state settled)
        deadline = time.time() + 8
        while time.time() < deadline and cls.service.playback.state() != "idle":
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.service.shutdown()
        finally:
            cls.server.shutdown()
            cls.server.server_close()
            for patch in reversed(cls._patches):
                patch.stop()
            cls._tmp.cleanup()

    # -- helpers ---------------------------------------------------------------
    def request(self, method: str, path: str, body=None, *, token: str | None = "default",
                content_type: str = "application/json", origin: str | None = None, raw_body: bytes | None = None,
                host: str | None = None):
        header_token = self.token if token == "default" else token
        return _http_request(self.base, method, path, body, token=header_token, content_type=content_type,
                             origin=origin, raw_body=raw_body, host=host)

    def json_request(self, method: str, path: str, body=None, **kwargs):
        header_token = kwargs.pop("token", "default")
        if header_token == "default":
            header_token = self.token
        return _http_json(self.base, method, path, body, token=header_token, **kwargs)

    # -- static frontend ---------------------------------------------------------
    def test_index_html_is_served_with_token_and_security_headers(self) -> None:
        status, headers, raw = self.request("GET", "/", token=None, content_type="")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn(f'<meta name="app-token" content="{self.token}">', html)
        self.assertIn('<meta name="app-mode" content="local">', html)
        self.assertNotIn("__APP_TOKEN__", html)
        self.assertNotIn("__APP_MODE__", html)
        self.assertNotIn("__APP_VERSION__", html)
        self.assertIn(VERSION, html)
        self.assertIn("/static/styles.css", html)
        self.assertIn("/static/app.js", html)
        self.assertNotIn("http://", html)
        # The only external URL is the GitHub profile link (an anchor, not a loaded resource)
        self.assertNotIn("https://", html.replace('href="https://github.com/truekry/RealTTS-Portable"', ""))
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)

    def test_static_assets_are_local_and_typed(self) -> None:
        status, headers, css = self.request("GET", "/static/styles.css", token=None, content_type="")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("Content-Type", ""))
        self.assertIn(":root[data-theme=\"dark\"]", css.decode("utf-8"))
        status, headers, js = self.request("GET", "/static/app.js", token=None, content_type="")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertIn("prefers-color-scheme", js.decode("utf-8"))
        status, headers, icon = self.request("GET", "/static/favicon.svg", token=None, content_type="")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", headers.get("Content-Type", ""))
        self.assertIn(b"<svg", icon)

    def test_head_static_ok_and_api_rejected(self) -> None:
        status, _headers, raw = self.request("HEAD", "/", token=None, content_type="")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")
        status, _headers, raw = self.request("HEAD", "/static/app.js", token=None, content_type="")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")
        before = self.service.snapshot()["state_version"]
        status, _headers, raw = self.request("HEAD", "/api/state", token=self.token, content_type="")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")
        status, _headers, _raw = self.request("HEAD", "/api/audio/next?utterance=x&after=0&timeout=0",
                                             token=self.token, content_type="")
        self.assertEqual(status, 405)
        self.assertEqual(self.service.snapshot()["state_version"], before + 1)

    def test_read_tab_places_speed_below_voice(self) -> None:
        status, _headers, raw = self.request("GET", "/", token=None, content_type="")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        stack = html.index('<div class="option-stack">')
        voice = html.index('id="voiceField"', stack)
        speed = html.index('id="speedField"', stack)
        volume = html.index('id="volumeSlider"', stack)
        self.assertLess(voice, speed)
        self.assertLess(speed, volume)
        _status, _headers, css = self.request("GET", "/static/styles.css", token=None, content_type="")
        self.assertIn(".option-stack", css.decode("utf-8"))
        _status, _headers, js = self.request("GET", "/static/app.js", token=None, content_type="")
        body = re.search(r"async function applyVoiceSpeed\(voice\) \{(.*?)\n  \}", js.decode("utf-8"), re.S)
        self.assertIsNotNone(body)
        self.assertIn("/api/settings", body.group(1))
        self.assertNotIn("pushSettingsDebounced", body.group(1))

    def test_no_path_traversal(self) -> None:
        for path in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/../../app/main.py", "/server.py"):
            status, _headers, _raw = self.request("GET", path, token=None, content_type="")
            self.assertEqual(status, 404, path)

    # -- state endpoint ------------------------------------------------------------
    def test_state_requires_token(self) -> None:
        status, payload, _ = self.json_request("GET", "/api/state", token=None, content_type="")
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        status, _, _ = self.request("GET", "/api/state", token="falsch", content_type="")
        self.assertEqual(status, 403)
        # A non-ASCII token header must be rejected cleanly (403), not crash with 500.
        status, _, _ = self.request("GET", "/api/state", token="§", content_type="")
        self.assertEqual(status, 403)
        status, payload, _ = self.json_request("POST", "/api/shutdown", {}, token="§")
        self.assertEqual(status, 403)
        status, payload, headers = self.json_request("GET", "/api/state", content_type="")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(payload["version"], VERSION)
        self.assertIn("gpu", payload["hardware"])
        self.assertGreaterEqual(len(payload["models"]), 15)
        self.assertIn("selection", payload)
        self.assertIn("settings", payload)
        self.assertIsInstance(payload["task_active"], bool)
        for model in payload["models"]:
            for key in ("id", "name", "engine", "size", "installed", "active", "capabilities", "language_labels"):
                self.assertIn(key, model)
        if payload["active_model"]:
            self.assertIsNotNone(payload["active_model_info"])
            self.assertIn("voices", payload["active_model_info"])
            self.assertIn("languages", payload["active_model_info"])

    def test_request_handler_socket_timeout(self) -> None:
        self.assertEqual(RequestHandler.timeout, 30)

    @unittest.skipUnless(os.name == "nt", "Windows-only port exclusivity")
    def test_second_server_cannot_bind_same_port_on_windows(self) -> None:
        second = None
        try:
            with self.assertRaises(OSError):
                second = create_server(self.service, host="127.0.0.1", port=self.port)
        finally:
            if second is not None:
                second.server_close()
        status, _payload, _ = self.json_request("GET", "/api/state", content_type="")
        self.assertEqual(status, 200)

    def test_state_version_increases_and_catalog_has_english_fields(self) -> None:
        v1 = self.service.snapshot()["state_version"]
        v2 = self.service.snapshot()["state_version"]
        self.assertIsInstance(v1, int)
        self.assertGreater(v2, v1)
        status, payload, _ = self.json_request("GET", "/api/state", content_type="")
        self.assertEqual(status, 200)
        self.assertGreater(payload["state_version"], v2)
        self.assertIn("can_stop", payload)
        self.assertIsInstance(payload["can_stop"], bool)
        self.assertIn("language_labels_en", payload)
        self.assertEqual(payload["language_labels_en"].get("de"), "German")
        for model in payload["models"]:
            self.assertTrue(model.get("name_en"), model["id"])
            self.assertTrue(model.get("description_en"), model["id"])
        if payload["active_model_info"]:
            self.assertIn("name_en", payload["active_model_info"])

    # -- POST protection -------------------------------------------------------------
    def test_post_requires_token_origin_and_content_type(self) -> None:
        status, payload, _ = self.json_request("POST", "/api/speak", {"text": "Hallo"}, token=None)
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/speak", {"text": "Hallo"}, token="falsch")
        self.assertEqual(status, 403)
        status, payload, _ = self.json_request("POST", "/api/speak", {"text": "Hallo"}, origin="https://evil.example")
        self.assertEqual(status, 403)
        self.assertIn("Herkunft", payload["error"])
        status, payload, _ = self.json_request("POST", "/api/speak", {"text": "Hallo"}, content_type="text/plain", raw_body=b'{"text":"Hallo"}')
        self.assertEqual(status, 415)
        status, payload, _ = self.json_request("POST", "/api/speak", raw_body=b"{ kaputt")
        self.assertEqual(status, 400)
        self.assertIn("JSON", payload["error"])
        status, payload, _ = self.json_request("POST", "/api/speak", raw_body=b"[1,2,3]")
        self.assertEqual(status, 400)
        # same-origin POST with token is accepted by the guard and reaches the handler
        status, payload, _ = self.json_request("POST", "/api/speak", {"text": "   "}, origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(status, 400)
        self.assertIn("Text", payload["error"])

    def test_error_response_closes_keepalive_connection(self) -> None:
        body = b'{"text":"Hallo","speed":0.5}'
        request = (
            f"POST /api/speak HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "X-App-Token: falsch\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "\r\n"
        ).encode("ascii") + body
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(request)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks)
        head, _, payload_raw = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        self.assertIn(" 403 ", lines[0])
        self.assertIn("connection: close", [line.lower() for line in lines[1:]])
        payload = json.loads(payload_raw.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("Token", payload["error"])

    def test_unknown_endpoints(self) -> None:
        status, payload, _ = self.json_request("GET", "/api/does-not-exist", content_type="")
        self.assertEqual(status, 404)
        status, payload, _ = self.json_request("POST", "/api/nope", {})
        self.assertEqual(status, 404)
        status, payload, _ = self.json_request("POST", "/api/models/activate", {"model_id": "gibt-es-nicht"})
        self.assertEqual(status, 404)
        status, payload, _ = self.json_request("POST", "/api/models/download", {"model_id": "gibt-es-nicht"})
        self.assertEqual(status, 404)
        status, payload, _ = self.json_request("POST", "/api/models/verify", {"model_id": "gibt-es-nicht"})
        self.assertEqual(status, 404)
        status, payload, _ = self.json_request("POST", "/api/models/delete", {"model_id": "gibt-es-nicht"})
        self.assertEqual(status, 404)

    def test_task_conflicts_when_idle(self) -> None:
        status, payload, _ = self.json_request("POST", "/api/models/cancel", {})
        self.assertEqual(status, 409)
        self.assertIn("Download", payload["error"])
        status, payload, _ = self.json_request("GET", "/api/state", content_type="")
        if payload["state"] == "idle":
            status, payload2, _ = self.json_request("POST", "/api/pause", {})
            self.assertEqual(status, 409)
            status, payload2, _ = self.json_request("POST", "/api/stop", {})
            self.assertEqual(status, 409)

    def test_settings_update_clamps_and_persists(self) -> None:
        status, payload, _ = self.json_request("POST", "/api/settings", {"volume": 0.65, "speed": 1.1})
        self.assertEqual(status, 200)
        self.assertAlmostEqual(payload["settings"]["volume"], 0.65)
        self.assertAlmostEqual(payload["settings"]["speed"], 1.1)
        status, payload, _ = self.json_request("POST", "/api/settings", {"volume": 5, "speed": 0.01})
        self.assertEqual(status, 200)
        self.assertEqual(payload["settings"]["volume"], 1.0)
        self.assertEqual(payload["settings"]["speed"], 0.5)
        status, payload, _ = self.json_request("POST", "/api/settings", {"volume": "abc"})
        self.assertEqual(status, 400)
        # restore original values
        status, payload, _ = self.json_request("POST", "/api/settings", self.original_settings)
        self.assertEqual(status, 200)
        self.assertAlmostEqual(payload["settings"]["volume"], self.original_settings["volume"])
        self.assertAlmostEqual(payload["settings"]["speed"], self.original_settings["speed"])

    def test_voice_upload_rejects_missing_model_context_or_bad_base64(self) -> None:
        status, snap, _ = self.json_request("GET", "/api/state", content_type="")
        info = snap.get("active_model_info") or {}
        cloning = bool(info.get("cloning")) or info.get("mode") == "base"
        status, payload, _ = self.json_request("POST", "/api/voices/upload", {
            "name": "Test", "transcript": "", "filename": "ref.wav", "data": "!!!kein-base64!!!",
        })
        self.assertIn(status, (400, 409))
        self.assertFalse(payload["ok"])
        if not cloning:
            self.assertEqual(status, 409)
            self.assertIn("Voice-Cloning", payload["error"])
        else:
            self.assertEqual(status, 400)
        status, payload, _ = self.json_request("POST", "/api/voices/delete", {"clone_id": "clone-gibtesnicht"})
        self.assertIn(status, (404, 409))

    def test_design_endpoints_validation(self) -> None:
        status, snap, _ = self.json_request("GET", "/api/state", content_type="")
        info = snap.get("active_model_info") or {}
        mode = info.get("mode")
        can_design = bool(mode == "voice_design" or info.get("engine") == "omnivoice")
        status, payload, _ = self.json_request("POST", "/api/voices/designs/delete", {"design_id": "design-gibtesnicht"})
        self.assertIn(status, (404, 409))
        status, payload, _ = self.json_request("POST", "/api/voices/designs/add", {
            "name": "Teststimme API", "instruction": "female, low pitch", "speed": 1.1,
        })
        if not can_design:
            self.assertEqual(status, 409)
            self.assertIn("VoiceDesign", payload["error"])
        else:
            self.assertEqual(status, 200)
            self.assertAlmostEqual(payload["design"]["speed"], 1.1)
            design_id = payload["design"]["id"]
            status_up, payload_up, _ = self.json_request("POST", "/api/voices/designs/update", {
                "design_id": design_id, "speed": 1.25,
            })
            self.assertEqual(status_up, 200)
            self.assertAlmostEqual(payload_up["design"]["speed"], 1.25)
            status2, _, _ = self.json_request("POST", "/api/voices/designs/delete", {"design_id": design_id})
            self.assertEqual(status2, 200)

    def test_selection_validation_when_model_active(self) -> None:
        status, snap, _ = self.json_request("GET", "/api/state", content_type="")
        if not snap["active_model"] or not snap["active_model_info"]:
            self.skipTest("Kein aktives Modell installiert")
        status, payload, _ = self.json_request("POST", "/api/selection", {"language": "xx"})
        self.assertEqual(status, 400)
        self.assertIn("Sprache", payload["error"])
        status, payload, _ = self.json_request("POST", "/api/selection", {"voice_id": "gibt-es-nicht"})
        self.assertEqual(status, 400)
        # current selection can be re-applied unchanged when idle
        if snap["state"] == "idle":
            status, payload, _ = self.json_request("POST", "/api/selection", {
                "language": snap["selection"]["language"],
                "voice_id": snap["selection"]["voice_id"],
                "instruct": snap["selection"]["instruct"],
            })
            if snap["active_model_info"]["instruction"].get("supported"):
                self.assertEqual(status, 200)
            else:
                self.assertIn(status, (200, 400))


    # -- browser audio streaming endpoints -----------------------------------------
    def test_audio_next_requires_token_and_unknown_utterance_is_stale(self) -> None:
        path = "/api/audio/next?utterance=unbekannt&after=0&timeout=1"
        status, payload, _ = self.json_request("GET", path, token=None, content_type="")
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        status, _, _ = self.request("GET", path, token="falsch", content_type="")
        self.assertEqual(status, 403)
        status, payload, _ = self.json_request("GET", path, content_type="")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["stale"])
        self.assertTrue(payload["done"])

    def test_audio_finished_unknown_utterance_is_not_accepted(self) -> None:
        status, payload, _ = self.json_request("POST", "/api/audio/finished", {"utterance_id": "gibtesnicht"}, token=None)
        self.assertEqual(status, 403)
        status, payload, _ = self.json_request(
            "POST", "/api/audio/finished", {"utterance_id": "gibtesnicht"}, origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIn("Herkunft", payload["error"])
        status, payload, _ = self.json_request(
            "POST", "/api/audio/finished", raw_body=b'{"utterance_id":"gibtesnicht"}', content_type="text/plain",
        )
        self.assertEqual(status, 415)
        status, payload, _ = self.json_request("POST", "/api/audio/finished", {"utterance_id": "gibtesnicht"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["accepted"])
        status, payload, _ = self.json_request("POST", "/api/audio/finished", {"utterance_id": ""})
        self.assertEqual(status, 400)

    def test_pronunciation_dictionary_api_and_persistence(self) -> None:
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
            "word": "SQL", "replacement": "Sequel", "case_sensitive": True,
        })
        self.assertEqual(status, 200, payload)
        entry = payload["entry"]
        self.assertEqual(entry["word"], "SQL")
        self.assertEqual(entry["replacement"], "Sequel")
        self.assertTrue(entry["case_sensitive"])
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
            "word": "sql", "replacement": "es-qu-el", "case_sensitive": False,
        })
        self.assertEqual(status, 400, payload)
        status, snap, _headers = self.json_request("GET", "/api/state", content_type="")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["id"] == entry["id"] for e in snap["pronunciation"]))
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
            "word": "Dr.", "replacement": "Doktor", "case_sensitive": False,
        })
        self.assertEqual(status, 200, payload)
        second = payload["entry"]
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/export", {})
        self.assertEqual(status, 200, payload)
        export = payload["export"]
        self.assertEqual(export["format"], "realtts-pronunciation")
        self.assertEqual(len(export["entries"]), 2)
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/delete", {"entry_id": second["id"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(len(payload["pronunciation"]), 1)
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/delete", {"entry_id": second["id"]})
        self.assertEqual(status, 404, payload)
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/import", {"export": export})
        self.assertEqual(status, 200, payload)
        self.assertEqual(len(payload["pronunciation"]), 2)
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/import", {"format": "falsch", "entries": []})
        self.assertEqual(status, 400, payload)
        status, payload, _headers = self.json_request("POST", "/api/pronunciation/delete", {"entry_id": entry["id"]})
        self.assertIn(status, (200, 404))

    # -- local mode host protection ---------------------------------------------------
    def test_local_mode_rejects_foreign_host_header(self) -> None:
        status, _headers, _raw = self.request("GET", "/", token=None, content_type="", host="evil.example")
        self.assertEqual(status, 403)
        status, payload, _ = self.json_request("GET", "/api/state", content_type="", host="evil.example")
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        status, _headers, _raw = self.request(
            "GET", "/", token=None, content_type="", host=f"127.0.0.1:{self.port}",
        )
        self.assertEqual(status, 200)

    # -- server mode ---------------------------------------------------------------------
    def test_server_mode_hides_token_and_checks_origin(self) -> None:
        token = "test-token-12345"
        service2 = AppService()
        server2 = create_server(service2, host="127.0.0.1", port=0, token=token, server_mode=True)
        port = server2.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server2.serve_forever, daemon=True)
        thread.start()
        try:
            status, _headers, raw = _http_request(base, "GET", "/", content_type="")
            self.assertEqual(status, 200)
            html = raw.decode("utf-8")
            self.assertNotIn(token, html)
            self.assertNotIn("__APP_TOKEN__", html)
            self.assertNotIn("__APP_MODE__", html)
            self.assertIn('<meta name="app-token" content="">', html)
            self.assertIn('<meta name="app-mode" content="server">', html)
            # Server mode accepts a foreign Host header on GET.
            status, _headers, _raw = _http_request(
                base, "GET", "/", content_type="", host=f"realtts.local:{port}",
            )
            self.assertEqual(status, 200)

            status, payload, _ = _http_json(base, "GET", "/api/state", token=None, content_type="")
            self.assertEqual(status, 403)
            self.assertFalse(payload["ok"])
            status, payload, _ = _http_json(base, "GET", "/api/state", token="falsch", content_type="")
            self.assertEqual(status, 403)
            status, payload, _ = _http_json(base, "GET", "/api/state", token=token, content_type="")
            self.assertEqual(status, 200)
            self.assertEqual(payload["version"], VERSION)

            settings = {"volume": self.original_settings["volume"], "speed": self.original_settings["speed"]}
            status, payload, _ = _http_json(
                base, "POST", "/api/settings", settings, token=token, origin="http://192.168.1.99:8765",
            )
            self.assertEqual(status, 403)
            self.assertIn("Herkunft", payload["error"])
            status, payload, _ = _http_json(
                base, "POST", "/api/settings", settings, token=token, origin=f"http://127.0.0.1:{port}",
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            self.assertAlmostEqual(payload["settings"]["volume"], self.original_settings["volume"])
            self.assertAlmostEqual(payload["settings"]["speed"], self.original_settings["speed"])
            # Foreign Host is fine as long as Origin's netloc matches it exactly.
            host = f"realtts.local:{port}"
            status, payload, _ = _http_json(
                base, "POST", "/api/settings", settings, token=token,
                origin=f"http://{host}", host=host,
            )
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            # Unmatched Host/Origin pair is still rejected.
            status, payload, _ = _http_json(
                base, "POST", "/api/settings", settings, token=token,
                origin=f"http://{host}", host=f"127.0.0.1:{port}",
            )
            self.assertEqual(status, 403)
            self.assertIn("Herkunft", payload["error"])
        finally:
            try:
                service2.set_settings(self.original_settings["volume"], self.original_settings["speed"])
            except Exception:  # noqa: BLE001
                pass
            try:
                service2.shutdown()
            finally:
                server2.shutdown()
                server2.server_close()
                thread.join(timeout=5)


class _FakeEngine:
    engine_id = "fake"
    load_started = threading.Event()
    load_gate: threading.Event | None = None
    chunk_count = 4
    delay = 0.0
    synthesize_calls = 0

    def __init__(self, model: dict) -> None:
        self.model = model

    def list_voices(self) -> list[Voice]:
        return [Voice(id="fake:de", label="Fake", language="de", language_name="german")]

    def load(self, root, cancel=None) -> None:
        type(self).load_started.set()
        gate = type(self).load_gate
        if gate is not None:
            gate.wait(5.0)

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event, instruct: str = ""):
        type(self).synthesize_calls += 1
        for _ in range(type(self).chunk_count):
            if cancel.is_set():
                return
            if type(self).delay:
                time.sleep(type(self).delay)
            yield AudioChunk(pcm=b"\x01\x00" * 2400, sample_rate=24000)

    def stop(self) -> None:
        pass

    def unload(self) -> None:
        pass


class PlaybackApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patches = _isolated_voice_patches(Path(cls._tmp.name))
        cls._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _FakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _FakeEngine(model)),
        ]
        for patch in cls._patches:
            patch.start()
        cls.service = AppService()
        model = next(m for m in cls.service.manager.models() if "de" in m.get("languages", []))
        cls.model_id = model["id"]
        cls._original_status = cls.service.manager.status

        def fake_status(model_id: str) -> dict:
            result = dict(cls._original_status(model_id))
            if model_id == cls.model_id:
                result["installed"] = True
            return result

        cls.service.manager.status = fake_status
        cls.service.active_model_id = cls.model_id
        cls.service.settings.set("active_model", cls.model_id, save=False)
        cls.server = create_server(cls.service, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.token = cls.server.token
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.service.shutdown()
        finally:
            cls.server.shutdown()
            cls.server.server_close()
            for patch in reversed(cls._patches):
                patch.stop()
            cls._tmp.cleanup()

    def setUp(self) -> None:
        _FakeEngine.load_started = threading.Event()
        _FakeEngine.load_gate = None
        _FakeEngine.chunk_count = 4
        _FakeEngine.delay = 0.0
        _FakeEngine.synthesize_calls = 0
        self.wait_for(lambda: self.service.playback.state() == "idle" and self.service.state == "idle")
        self.service.playback.unload()
        self.wait_for(lambda: self.service.playback.loaded_model_id() is None)

    def wait_for(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("Bedingung nicht innerhalb des Timeouts erfüllt")

    def post(self, path: str, body: dict | None = None):
        return _http_json(self.base, "POST", path, body or {}, token=self.token,
                          origin=self.base)

    def next_chunk(self, utterance_id: str, after: int = 0, timeout: float = 5.0):
        path = f"/api/audio/next?utterance={utterance_id}&after={after}&timeout={timeout}"
        return _http_json(self.base, "GET", path, token=self.token, content_type="")

    def speak(self, text: str = "Hallo Welt.") -> str:
        status, payload, _headers = self.post("/api/speak", {"text": text})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("utterance_id"))
        return str(payload["utterance_id"])

    def test_speak_persists_speed_and_volume(self) -> None:
        original = dict(self.service.snapshot()["settings"])
        self.addCleanup(self.service.set_settings,
                        volume=original["volume"], speed=original["speed"])
        status, payload, _headers = self.post("/api/speak", {
            "text": "Hallo Welt.", "speed": 1.5, "volume": 0.35,
        })
        self.assertEqual(status, 200, payload)
        persisted = settings_mod.Settings()
        self.assertAlmostEqual(float(persisted.get("speed")), 1.5)
        self.assertAlmostEqual(float(persisted.get("volume")), 0.35)
        status, payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle")

    def test_speak_stream_finish_and_idle(self) -> None:
        utterance_id = self.speak()
        self.wait_for(lambda: self.service.state == "playing")
        status, payload, _headers = self.post("/api/pause", {})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("paused"))
        status, payload, _headers = self.post("/api/resume", {})
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload.get("paused"))
        sequence: list[int] = []
        after = 0
        while True:
            status, payload, _headers = self.next_chunk(utterance_id, after)
            self.assertEqual(status, 200, payload)
            if payload.get("pending"):
                continue
            if payload.get("done"):
                self.assertFalse(payload.get("cancelled"), payload)
                self.assertFalse(payload.get("error"), payload)
                break
            after = int(payload["seq"])
            sequence.append(after)
            self.assertTrue(payload.get("pcm"))
        self.assertEqual(sequence, [1, 2, 3, 4])
        status, payload, _headers = self.post("/api/audio/finished", {"utterance_id": utterance_id})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("accepted"))
        self.wait_for(lambda: self.service.state == "idle")
        snap = self.service.snapshot()
        self.assertFalse(snap["error"])
        metrics = snap["last_metrics"]
        self.assertIsNotNone(metrics)
        self.assertFalse(metrics["cancelled"])
        self.assertAlmostEqual(metrics["audio_seconds"], 0.4, delta=0.05)

    def test_stop_during_loading_aborts_synthesis(self) -> None:
        gate = threading.Event()
        _FakeEngine.load_gate = gate
        utterance_id = self.speak()
        self.assertTrue(_FakeEngine.load_started.wait(2.0))
        self.assertEqual(self.service.snapshot()["state"], "loading")
        self.assertTrue(self.service.snapshot()["can_stop"])
        status, payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 200, payload)
        gate.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(_FakeEngine.synthesize_calls, 0)
        status, payload, _headers = self.next_chunk(utterance_id, 0, timeout=0.2)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("done"))
        self.assertTrue(payload.get("stale") or payload.get("cancelled"))

    def test_stop_rejected_during_activation_preload(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        _FakeEngine.load_gate = gate
        status, payload, _headers = self.post("/api/models/activate", {"model_id": self.model_id})
        self.assertEqual(status, 200, payload)
        self.assertTrue(_FakeEngine.load_started.wait(2.0))
        snap = self.service.snapshot()
        self.assertEqual(snap["state"], "loading")
        self.assertFalse(snap["can_stop"])
        status, payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 409, payload)
        gate.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertTrue(self.service.snapshot()["can_stop"] is False)

    def test_stop_mid_stream_and_state_returns_idle(self) -> None:
        _FakeEngine.chunk_count = 200
        _FakeEngine.delay = 0.01
        utterance_id = self.speak()
        self.wait_for(lambda: self.service.state == "playing")
        status, payload, _headers = self.next_chunk(utterance_id, 0)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("seq"), 1)
        started = time.time()
        status, payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle", timeout=3.0)
        self.assertLess(time.time() - started, 3.0)
        self.assertFalse(self.service.snapshot()["error"])
        metrics = self.service.snapshot()["last_metrics"]
        self.assertTrue(metrics["cancelled"])
        status, payload, _headers = self.next_chunk(utterance_id, 1, timeout=0.2)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("done"))
        self.assertTrue(payload.get("stale") or payload.get("cancelled"))

    def test_speak_rejected_while_active_model_download_runs(self) -> None:
        feed_before = self.service.playback._feed
        with mock.patch.object(self.service.tasks, "running_kind", return_value="download"), \
                mock.patch.object(self.service, "task", {"kind": "download", "model_id": self.model_id}):
            status, payload, _headers = self.post("/api/speak", {"text": "Hallo Welt."})
        self.assertEqual(status, 409, payload)
        self.assertFalse(payload["ok"])
        time.sleep(0.05)
        self.assertEqual(self.service.state, "idle")
        self.assertEqual(_FakeEngine.synthesize_calls, 0)
        self.assertIs(self.service.playback._feed, feed_before)
        # A running download for another model does not block speaking the active model.
        with mock.patch.object(self.service.tasks, "running_kind", return_value="download"), \
                mock.patch.object(self.service, "task", {"kind": "download", "model_id": "other-model"}):
            utterance_id = self.speak()
        self.wait_for(lambda: self.service.state in ("playing", "loading"))
        status, payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle")
        self.assertTrue(utterance_id)

    def test_head_audio_next_does_not_consume_chunk(self) -> None:
        utterance_id = self.speak()
        self.wait_for(lambda: self.service.state == "playing")
        self.wait_for(lambda: (feed := self.service.playback._feed) is not None
                      and feed.buffered_seconds() > 0)
        path = f"/api/audio/next?utterance={utterance_id}&after=0&timeout=5"
        status, _payload, _headers = _http_json(
            self.base, "HEAD", path, token=self.token, content_type="",
        )
        self.assertEqual(status, 405)
        status, payload, _headers = self.next_chunk(utterance_id, 0)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("seq"), 1)
        status, _payload, _headers = self.post("/api/stop", {})
        self.assertEqual(status, 200)
        self.wait_for(lambda: self.service.state == "idle")


class ImportCloneOmniVoiceTests(unittest.TestCase):
    MODEL_ID = "omnivoice-bf16"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.service.active_model_id = self.MODEL_ID
        self.service.settings.set("active_model", self.MODEL_ID, save=False)

    def test_import_rejects_missing_transcript_for_omnivoice(self) -> None:
        for ref_text in ("", "   "):
            payload = {
                "format": "realtts-clone",
                "version": 1,
                "name": "Ohne Transkript",
                "ref_text": ref_text,
                "original_name": "ref.wav",
                "audio_base64": "AAAA",
            }
            with self.assertRaises(ApiError) as ctx:
                self.service.import_clone(payload)
            self.assertIn("Transkript", ctx.exception.message)
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(clones.list_clones(), [])
        with self.assertRaises(ApiError) as ctx:
            self.service.import_clone([])
        self.assertIn("Stimmendatei", ctx.exception.message)


class ActivationRollbackTests(unittest.TestCase):
    MODEL_A = "piper-de-kerstin-medium"
    MODEL_B = "piper-de-thorsten"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        fail_ids = {self.MODEL_B}

        class _LoadFailEngine(_FakeEngine):
            def load(self, root, cancel=None) -> None:
                if self.model.get("id") in fail_ids:
                    raise RuntimeError("Testfehler beim Laden")
                super().load(root, cancel=cancel)

        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        self._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _LoadFailEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _LoadFailEngine(model)),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])

    def test_failed_activation_rolls_back_and_saves_previous_model(self) -> None:
        service = AppService()
        self.addCleanup(service.shutdown)
        original_status = service.manager.status

        def fake_status(model_id: str) -> dict:
            result = dict(original_status(model_id))
            if model_id in (self.MODEL_A, self.MODEL_B):
                result["installed"] = True
            return result

        service.manager.status = fake_status
        service.active_model_id = self.MODEL_A
        service.settings.set("active_model", self.MODEL_A)

        service.activate_model(self.MODEL_B)
        deadline = time.time() + 5.0
        while time.time() < deadline and not (service.state == "idle" and service.error_message):
            time.sleep(0.02)

        self.assertEqual(service.state, "idle")
        self.assertEqual(service.active_model_id, self.MODEL_A)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["active_model"], self.MODEL_A)
        self.assertIn("Testfehler beim Laden", snap["error"])
        self.assertEqual(service.settings.get("active_model"), self.MODEL_A)
        self.assertEqual(settings_mod.Settings().get("active_model"), self.MODEL_A)


class ModelRepairTests(unittest.TestCase):
    MODEL_ID = "piper-de-kerstin-medium"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        original_status = self.service.manager.status

        def fake_status(model_id: str) -> dict:
            result = dict(original_status(model_id))
            if model_id == self.MODEL_ID:
                result["installed"] = True
            return result

        self.service.manager.status = fake_status
        self.service.active_model_id = self.MODEL_ID
        self.service.settings.set("active_model", self.MODEL_ID, save=False)
        self.service.tasks.start_download = mock.Mock(return_value=True)
        self.service.playback.unload = mock.Mock()
        self.server = create_server(self.service, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.token = self.server.token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        try:
            self.service.shutdown()
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    def post(self, path: str, body: dict | None = None):
        return _http_json(self.base, "POST", path, body or {}, token=self.token, origin=self.base)

    def test_installed_model_download_requires_repair_flag(self) -> None:
        status, payload, _headers = self.post("/api/models/download", {"model_id": self.MODEL_ID})
        self.assertEqual(status, 409, payload)
        self.assertIn("installiert", payload["error"])
        self.service.tasks.start_download.assert_not_called()

    def test_repair_unloads_resets_verify_and_starts_download(self) -> None:
        self.service.playback._loaded_model_id = self.MODEL_ID
        self.service.verify_result = {
            "model_id": self.MODEL_ID, "ok": False, "messages": ["SHA-256 stimmt nicht"],
        }
        self.service.error_message = "Integritätsprüfung fehlgeschlagen"
        status, payload, _headers = self.post(
            "/api/models/download", {"model_id": self.MODEL_ID, "repair": True},
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        self.service.playback.unload.assert_called_once()
        self.service.tasks.start_download.assert_called_once_with(self.MODEL_ID)
        snap = self.service.snapshot()
        self.assertIsNone(snap["verify_result"])
        self.assertEqual(snap["error"], "")
        self.assertEqual(snap["task"]["kind"], "download")
        self.assertEqual(snap["task"]["model_id"], self.MODEL_ID)
        self.service._on_download_finished(self.MODEL_ID)
        self.assertIn("SHA-256 geprüft", self.service.snapshot()["status_message"])

    def test_repair_flag_must_be_json_boolean(self) -> None:
        for bad in ("false", "true", 1, 0, None, [], {}):
            status, payload, _headers = self.post(
                "/api/models/download", {"model_id": self.MODEL_ID, "repair": bad},
            )
            self.assertEqual(status, 400, bad)
            self.assertFalse(payload["ok"])
        self.service.tasks.start_download.assert_not_called()
        status, payload, _headers = self.post(
            "/api/models/download", {"model_id": self.MODEL_ID, "repair": False},
        )
        self.assertEqual(status, 409, payload)
        self.assertIn("installiert", payload["error"])
        self.service.tasks.start_download.assert_not_called()


class _GatedUnloadEngine(_FakeEngine):
    unload_started = threading.Event()
    unload_gate: threading.Event | None = None

    def unload(self) -> None:
        type(self).unload_started.set()
        gate = type(self).unload_gate
        if gate is not None:
            gate.wait(5.0)


class RepairUnloadWaitTests(unittest.TestCase):
    MODEL_ID = "piper-de-kerstin-medium"

    def setUp(self) -> None:
        _GatedUnloadEngine.load_started = threading.Event()
        _GatedUnloadEngine.load_gate = None
        _GatedUnloadEngine.unload_started = threading.Event()
        _GatedUnloadEngine.unload_gate = None
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        self._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _GatedUnloadEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _GatedUnloadEngine(model)),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        original_status = self.service.manager.status

        def fake_status(model_id: str) -> dict:
            result = dict(original_status(model_id))
            if model_id == self.MODEL_ID:
                result["installed"] = True
            return result

        self.service.manager.status = fake_status
        self.service.active_model_id = self.MODEL_ID
        self.service.tasks.start_download = mock.Mock(return_value=True)

    def test_repair_waits_for_synchronous_unload_before_download(self) -> None:
        self.service.playback.preload(self.MODEL_ID)
        deadline = time.time() + 5.0
        while time.time() < deadline and self.service.playback.loaded_model_id() != self.MODEL_ID:
            time.sleep(0.02)
        self.assertEqual(self.service.playback.loaded_model_id(), self.MODEL_ID)
        gate = threading.Event()
        self.addCleanup(gate.set)
        _GatedUnloadEngine.unload_gate = gate
        _GatedUnloadEngine.unload_started.clear()
        results: list[dict] = []
        errors: list[BaseException] = []

        def request_repair() -> None:
            try:
                results.append(self.service.start_download(self.MODEL_ID, repair=True))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=request_repair)
        thread.start()
        self.assertTrue(_GatedUnloadEngine.unload_started.wait(2.0))
        time.sleep(0.15)
        self.service.tasks.start_download.assert_not_called()
        gate.set()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [{"ok": True}])
        self.assertIsNone(self.service.playback.loaded_model_id())
        self.service.tasks.start_download.assert_called_once_with(self.MODEL_ID)


class DeletePartialFailureTests(unittest.TestCase):
    MODEL_ID = "fake-model"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)

    def test_partial_delete_failure_invalidates_status_and_verify_cache(self) -> None:
        service = self.service
        fake_model = {
            "id": self.MODEL_ID, "name": "Fake", "engine": "piper", "languages": ["de"],
            "capabilities": {}, "files": [{"path": "models/fake/a.bin", "size": 4, "sha256": "x"}],
        }
        installed = {"value": True}
        original_status = service.manager.status

        def fake_status(model_id: str) -> dict:
            if model_id == self.MODEL_ID:
                return {"installed": installed["value"], "have": 4 if installed["value"] else 0,
                        "total": 4, "complete_files": 1 if installed["value"] else 0,
                        "part_files": 0, "file_count": 1}
            return original_status(model_id)

        def failing_delete(model_id: str) -> None:
            installed["value"] = False  # first file already removed before the lock error
            raise OSError("Datei gesperrt")

        service.manager.models = lambda: [fake_model]
        service.manager.has = lambda model_id: model_id == self.MODEL_ID
        service.manager.get = lambda model_id: fake_model
        service.manager.status = fake_status
        service.manager.total_bytes = lambda model: 4
        service.manager.delete = failing_delete
        service.active_model_id = None
        service._voices_cache[self.MODEL_ID] = [Voice(id="v", label="V", language="de", language_name="german")]
        service.verify_result = {"model_id": self.MODEL_ID, "ok": True, "messages": ["a.bin: OK"]}
        before = service.snapshot()
        self.assertTrue(before["models"][0]["installed"])
        self.assertIsNotNone(before["verify_result"])
        with self.assertRaises(ApiError) as ctx:
            service.delete_model(self.MODEL_ID)
        self.assertEqual(ctx.exception.status, 500)
        after = service.snapshot()
        self.assertFalse(after["models"][0]["installed"])
        self.assertIsNone(after["verify_result"])
        self.assertNotIn(self.MODEL_ID, service._voices_cache)


class RegistryErrorTests(unittest.TestCase):
    MODEL_ID = "omnivoice-q8"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        self._patches.append(
            mock.patch("web.service.create_engine", side_effect=lambda model: _FakeEngine(model)),
        )
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.service.active_model_id = self.MODEL_ID

    def test_unreadable_registries_do_not_break_snapshot(self) -> None:
        with mock.patch.object(clones, "list_clones", side_effect=clones.CloneError("kaputt")), \
                mock.patch.object(designs, "list_designs", side_effect=designs.DesignError("kaputt")):
            self.service._invalidate_clones()
            self.service._invalidate_designs()
            snap = self.service.snapshot()
        info = snap["active_model_info"]
        self.assertIsNotNone(info)
        self.assertEqual(info["clones"], [])
        self.assertEqual(info["designs"], [])

    def test_english_catalog_fields_boot_id_and_labels(self) -> None:
        snap = self.service.snapshot()
        self.assertRegex(snap["boot_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(snap["boot_id"], BOOT_ID)
        self.assertEqual(snap["boot_id"], self.service.snapshot()["boot_id"])
        kirstin = next(m for m in snap["models"] if m["id"] == "piper-de-kerstin-medium")
        self.assertTrue(kirstin["license_note_en"])
        self.assertEqual(kirstin["requires"]["notes_en"], "CPU, no NVIDIA driver required.")
        self.assertEqual(kirstin["language_labels"], ["Deutsch"])
        self.assertEqual(kirstin["language_labels_en"], ["German"])
        for model in snap["models"]:
            self.assertTrue(model["license_note_en"], model["id"])
            self.assertTrue(model["requires"].get("notes_en"), model["id"])
            self.assertEqual(len(model["language_labels_en"]), len(model["languages"]), model["id"])
        info = snap["active_model_info"]
        self.assertIsNotNone(info)
        de = next(item for item in info["languages"] if item["code"] == "de")
        self.assertEqual(de["label"], "Deutsch")
        self.assertEqual(de["label_en"], "German")
        self.assertEqual(snap["language_labels"]["de"], "Deutsch")
        self.assertEqual(snap["language_labels_en"]["de"], "German")
        self.assertIsNone(snap["voice_library_error"])

    def test_corrupt_registry_reports_error_recovers_and_warns_once(self) -> None:
        clones.CLONES_FILE.parent.mkdir(parents=True, exist_ok=True)
        clones.CLONES_FILE.write_text("{ kaputt", encoding="utf-8")
        self.service._invalidate_clones()
        with mock.patch("web.service.logging.warning") as warn:
            snap1 = self.service.snapshot()
            snap2 = self.service.snapshot()
            self.assertEqual(warn.call_count, 1)
        self.assertTrue(snap1["voice_library_error"])
        self.assertEqual(snap1["voice_library_error"], snap2["voice_library_error"])
        self.assertTrue(snap1["active_model_info"]["clones"] == [])
        audio = Path(self._tmp.name) / "voices" / "qwen" / "clones" / "fixed.wav"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"RIFF0000WAVE")
        clones.CLONES_FILE.write_text(json.dumps({
            "clones": [{
                "id": "clone-fixed", "name": "Fix", "ref_text": "",
                "file": "voices/qwen/clones/fixed.wav",
            }],
        }), encoding="utf-8")
        snap3 = self.service.snapshot()
        self.assertIsNone(snap3["voice_library_error"])
        self.assertEqual([c["name"] for c in snap3["active_model_info"]["clones"]], ["Fix"])

    def test_voice_list_error_is_retried_and_recovers(self) -> None:
        class _FlakyVoicesEngine(_FakeEngine):
            broken = True
            calls = 0

            def list_voices(self) -> list[Voice]:
                type(self).calls += 1
                if type(self).broken:
                    raise RuntimeError("Stimmen kaputt")
                return super().list_voices()

        self.service._voices_cache.clear()
        self.service._voices_errors.clear()
        with mock.patch("web.service.create_engine", side_effect=lambda model: _FlakyVoicesEngine(model)):
            with mock.patch("web.service.logging.warning") as warn:
                snap1 = self.service.snapshot()
                snap2 = self.service.snapshot()
                self.assertEqual(warn.call_count, 1)
            self.assertIn("Stimmen kaputt", snap1["voice_library_error"])
            self.assertEqual(snap1["active_model_info"]["voices"], [])
            self.assertIn("Stimmen kaputt", snap2["voice_library_error"])
            calls_while_broken = _FlakyVoicesEngine.calls
            _FlakyVoicesEngine.broken = False
            snap3 = self.service.snapshot()
            self.assertIsNone(snap3["voice_library_error"])
            self.assertTrue(snap3["active_model_info"]["voices"])
            self.assertGreater(_FlakyVoicesEngine.calls, calls_while_broken)


class _MultiLangEngine(_FakeEngine):
    def list_voices(self) -> list[Voice]:
        return [
            Voice(id="vivian:de", label="Vivian (DE)", language="de", language_name="german"),
            Voice(id="vivian:en", label="Vivian (EN)", language="en", language_name="english"),
        ]


class SelectionLanguageTests(unittest.TestCase):
    MODEL_ID = "qwen3-tts-0.6b-customvoice-q8"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        self._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _MultiLangEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _MultiLangEngine(model)),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.service.active_model_id = self.MODEL_ID
        self.service.settings.set("active_model", self.MODEL_ID, save=False)

    def test_language_only_selection_changes_voice_and_persists(self) -> None:
        self.service.set_selection(voice_id="vivian:de", language="de")
        self.service.set_selection(language="en")
        selection = self.service.snapshot()["selection"]
        self.assertEqual(selection["language"], "en")
        self.assertEqual(selection["voice_id"], "vivian:en")
        persisted = settings_mod.Settings()
        self.assertEqual(persisted.get("language_by_model").get(self.MODEL_ID), "en")
        self.assertEqual(persisted.selected_voice(self.MODEL_ID), "vivian:en")

    def test_language_only_rejected_when_no_voice_in_language(self) -> None:
        self.service.set_selection(voice_id="vivian:de", language="de")
        self.service.set_selection(language="en")
        with self.assertRaises(ApiError) as ctx:
            self.service.set_selection(language="fr")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("Sprache", ctx.exception.message)
        selection = self.service.snapshot()["selection"]
        self.assertEqual(selection["language"], "en")
        self.assertEqual(selection["voice_id"], "vivian:en")

    def test_language_saved_even_when_remember_selection_returns_early(self) -> None:
        self.service.settings.set("voice_by_model", {self.MODEL_ID: "vivian:de"})
        self.service.settings.set("language_by_model", {})
        self.service.set_selection(language="de")
        persisted = settings_mod.Settings()
        self.assertEqual(persisted.get("language_by_model").get(self.MODEL_ID), "de")
        self.assertEqual(persisted.selected_voice(self.MODEL_ID), "vivian:de")


if __name__ == "__main__":
    unittest.main(verbosity=2)
