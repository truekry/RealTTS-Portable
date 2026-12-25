"""HTTP/API self-tests for the browser GUI (no network, no real synthesis).

Run with the portable interpreter: python tests/test_web.py
The service uses the portable folder's config/models.json and settings; test settings are restored.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from datetime import datetime
from html import escape as html_escape
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import audiobook_files as book_files  # noqa: E402
from core import clones, designs  # noqa: E402
from core import generation as generation_mod  # noqa: E402
from core import playback as playback_mod  # noqa: E402
from core import prepared_files  # noqa: E402
from core import pronunciation  # noqa: E402
from core import settings as settings_mod  # noqa: E402
from core import thermal as thermal_mod  # noqa: E402
from engines.base import AudioChunk, LoadCancelled, Voice  # noqa: E402
from model_manager.manager import ModelManager  # noqa: E402
from version import VERSION  # noqa: E402
from web import server as server_mod  # noqa: E402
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
        mock.patch.object(thermal_mod, "read_cpu_temperature", return_value=45.0),
        mock.patch.object(thermal_mod, "read_gpu_temperatures", return_value={"0": 40.0}),
        mock.patch.object(playback_mod, "LOGS_DIR", root / "logs"),
        mock.patch.object(playback_mod, "METRICS_FILE", root / "logs" / "metrics.jsonl"),
        mock.patch("core.paths.CACHE_DIR", root / "cache"),
    ]


def _http_request(base: str, method: str, path: str, body=None, *, token: str | None = None,
                  content_type: str = "application/json", origin: str | None = None,
                  raw_body: bytes | None = None, host: str | None = None, timeout: float = 15,
                  session: str | None = None, extra_headers: dict | None = None):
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
    if session is not None:
        headers["X-Chapter-Session"] = session
    if extra_headers:
        headers.update(extra_headers)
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


def _expected_wav(pcm: bytes, sample_rate: int = 24000) -> bytes:
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1, sample_rate,
        sample_rate * 2, 2, 16, b"data", len(pcm),
    )
    return header + pcm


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

    def test_m4b_format_check_reports_other_category_hint(self) -> None:
        with mock.patch("core.audiobook_export.find_ffmpeg", return_value=None):
            with self.assertRaises(ApiError) as ctx:
                self.service._validate_export_format("m4b")
        self.assertIn("Andere/Others", ctx.exception.message)
        self.assertIn("WAV als ZIP-Archiv", ctx.exception.message)

    def test_epub_upload_checks_auth_and_removes_temporary_file(self):
        url = "/api/audiobook/import"
        body = b"epub test payload"
        paths = []

        def capture(path, filename):
            self.assertEqual(path.read_bytes(), body)
            self.assertEqual(filename, "Bücher.epub")
            paths.append(path)
            return {"id": "test"}

        with mock.patch.object(self.service, "audiobook_import", create=True, side_effect=capture):
            for kwargs in ({"token": None}, {"origin": "http://example.invalid"}):
                self.assertEqual(self.request("POST", url, raw_body=body, **kwargs)[0], 403)
            for name, expected in (("..%2FBuch.epub", 400), ("B%C3%BCcher.epub", 200)):
                response = _http_request(self.base, "POST", url, raw_body=body, token=self.token,
                                         extra_headers={"X-Filename": name})
                self.assertEqual(response[0], expected)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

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
        self.assertIn("media-src 'self' blob:", csp)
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

    def test_audiobook_places_voice_settings_before_scrollable_chapters(self) -> None:
        status, _headers, raw = self.request("GET", "/", token=None, content_type="")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        detail = html.index('id="audiobookDetail"')
        options = html.index('class="options-card audiobook-options"')
        chapters = html.index('id="audiobookChapters"')
        self.assertLess(detail, options)
        self.assertLess(options, chapters)
        self.assertIn('class="audiobook-chapters-section"', html)
        _status, _headers, css = self.request("GET", "/static/styles.css", token=None, content_type="")
        css_text = css.decode("utf-8")
        chapters_rule = re.search(r"\.audiobook-chapters\s*\{[^}]*\}", css_text)
        self.assertIsNotNone(chapters_rule)
        self.assertRegex(chapters_rule.group(0), r"overflow-y:\s*(?:auto|scroll)")
        self.assertRegex(chapters_rule.group(0), r"flex:\s*1")
        self.assertRegex(chapters_rule.group(0), r"min-height:")
        section_rule = re.search(r"\.audiobook-chapters-section\s*\{[^}]*\}", css_text)
        self.assertIsNotNone(section_rule)
        self.assertRegex(section_rule.group(0), r"display:\s*flex")
        self.assertRegex(section_rule.group(0), r"flex-direction:\s*column")
        self.assertRegex(section_rule.group(0), r"flex:\s*1")
        self.assertRegex(section_rule.group(0), r"min-height:\s*0")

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

    def test_connection_cap_answers_503_releases_slots_and_recovers(self) -> None:
        previous_limit = server_mod.AppHTTPServer.max_connections
        server_mod.AppHTTPServer.max_connections = 2
        server2 = None
        thread = None
        held: list[socket.socket] = []
        try:
            server2 = create_server(self.service, host="127.0.0.1", port=0)
            port2 = server2.server_address[1]
            base2 = f"http://127.0.0.1:{port2}"
            token2 = server2.token
            thread = threading.Thread(target=server2.serve_forever, daemon=True)
            thread.start()
            # Two peers hold incomplete headers, occupying every connection permit.
            for _ in range(2):
                sock = socket.create_connection(("127.0.0.1", port2), timeout=5)
                held.append(sock)
                sock.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\n")
            deadline = time.time() + 4.0
            while time.time() < deadline and server2._connection_slots._value != 0:
                time.sleep(0.01)
            self.assertEqual(server2._connection_slots._value, 0)
            status, payload, _headers = _http_json(
                base2, "GET", "/api/state", token=token2, content_type="", timeout=3,
            )
            self.assertEqual(status, 503)
            self.assertIsNone(payload)
            for sock in held:
                sock.close()
            held.clear()
            status, payload = None, None
            deadline = time.time() + 4.0
            while time.time() < deadline:
                status, payload, _headers = _http_json(
                    base2, "GET", "/api/state", token=token2, content_type="", timeout=2,
                )
                if status == 200:
                    break
                time.sleep(0.02)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["version"], VERSION)
            deadline = time.time() + 4.0
            while time.time() < deadline and server2._connection_slots._value != 2:
                time.sleep(0.01)
            self.assertEqual(server2._connection_slots._value, 2)
            # An exception in request handling must still release the permit.
            with mock.patch.object(server2, "finish_request", side_effect=RuntimeError("boom")), \
                    mock.patch.object(server2, "handle_error"):
                with self.assertRaises(Exception):
                    _http_json(base2, "GET", "/api/state", token=token2, content_type="", timeout=2)
            deadline = time.time() + 4.0
            while time.time() < deadline and server2._connection_slots._value != 2:
                time.sleep(0.01)
            self.assertEqual(server2._connection_slots._value, 2)
            status, payload, _headers = _http_json(
                base2, "GET", "/api/state", token=token2, content_type="", timeout=3,
            )
            self.assertEqual(status, 200, payload)
        finally:
            for sock in held:
                sock.close()
            if server2 is not None:
                server2.shutdown()
                server2.server_close()
            if thread is not None:
                thread.join(timeout=5)
            server_mod.AppHTTPServer.max_connections = previous_limit

    def test_per_ip_connection_cap_rejects_idle_sockets_without_blocking_other_clients(self) -> None:
        previous_limit = server_mod.AppHTTPServer.per_ip_max_connections
        server_mod.AppHTTPServer.per_ip_max_connections = 2
        server2 = None
        thread = None
        held: list[socket.socket] = []
        try:
            server2 = create_server(self.service, host="127.0.0.1", port=0)
            port2 = server2.server_address[1]
            base2 = f"http://127.0.0.1:{port2}"
            token2 = server2.token
            thread = threading.Thread(target=server2.serve_forever, daemon=True)
            thread.start()

            def connect_from(address: str) -> socket.socket:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(5)
                sock.bind((address, 0))
                sock.connect(("127.0.0.1", port2))
                return sock

            # One remote address holds its full per-IP allowance with incomplete headers.
            for _ in range(2):
                sock = connect_from("127.0.0.2")
                held.append(sock)
                sock.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\n")
            deadline = time.time() + 4.0
            while time.time() < deadline and server2._per_ip_connections.get("127.0.0.2") != 2:
                time.sleep(0.01)
            self.assertEqual(server2._per_ip_connections.get("127.0.0.2"), 2)
            slots_before = server2._connection_slots._value
            self.assertEqual(slots_before, server2.max_connections - 2)

            # The excess connection from that address is rejected without taking a global slot.
            extra = connect_from("127.0.0.2")
            try:
                extra.settimeout(4)
                try:
                    extra.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                except OSError:
                    pass
                response = b""
                try:
                    while True:
                        chunk = extra.recv(4096)
                        if not chunk:
                            break
                        response += chunk
                except OSError:
                    pass
                self.assertTrue(response.startswith(b"HTTP/1.1 503") or response == b"", response[:80])
            finally:
                extra.close()
            self.assertEqual(server2._connection_slots._value, slots_before)
            self.assertEqual(server2._per_ip_connections.get("127.0.0.2"), 2)

            # A different client address still gets a normal response.
            status, payload, _headers = _http_json(
                base2, "GET", "/api/state", token=token2, content_type="", timeout=3,
            )
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["version"], VERSION)

            # Closing the sockets releases per-IP and global permits; the address works again.
            for sock in held:
                sock.close()
            held.clear()
            deadline = time.time() + 4.0
            while time.time() < deadline and (
                "127.0.0.2" in server2._per_ip_connections
                or server2._connection_slots._value != server2.max_connections
            ):
                time.sleep(0.01)
            self.assertNotIn("127.0.0.2", server2._per_ip_connections)
            self.assertEqual(server2._connection_slots._value, server2.max_connections)
            sock = connect_from("127.0.0.2")
            held.append(sock)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            sock.settimeout(4)
            response = b""
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    response += chunk
            except OSError:
                pass
            self.assertTrue(response.startswith(b"HTTP/1.1 200"), response[:80])
            sock.close()
            held.clear()
            deadline = time.time() + 4.0
            while time.time() < deadline and (
                "127.0.0.2" in server2._per_ip_connections
                or server2._connection_slots._value != server2.max_connections
            ):
                time.sleep(0.01)
            self.assertNotIn("127.0.0.2", server2._per_ip_connections)

            # Exception paths still release the per-IP permit.
            with mock.patch.object(server2, "finish_request", side_effect=RuntimeError("boom")), \
                    mock.patch.object(server2, "handle_error"):
                with self.assertRaises(Exception):
                    _http_json(base2, "GET", "/api/state", token=token2, content_type="", timeout=2)
            deadline = time.time() + 4.0
            while time.time() < deadline and (
                "127.0.0.1" in server2._per_ip_connections
                or server2._connection_slots._value != server2.max_connections
            ):
                time.sleep(0.01)
            self.assertNotIn("127.0.0.1", server2._per_ip_connections)
            self.assertEqual(server2._connection_slots._value, server2.max_connections)
        finally:
            for sock in held:
                sock.close()
            if server2 is not None:
                server2.shutdown()
                server2.server_close()
            if thread is not None:
                thread.join(timeout=5)
            server_mod.AppHTTPServer.per_ip_max_connections = previous_limit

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

    def test_state_generation_capabilities_and_no_secret_leak(self) -> None:
        status, payload, _headers = self.json_request("GET", "/api/state", content_type="")
        self.assertEqual(status, 200)
        caps = payload.get("generation_capabilities")
        self.assertIsInstance(caps, dict)
        self.assertTrue(caps)
        for model in payload["models"]:
            self.assertIn(model["id"], caps)
            self.assertIsInstance(caps[model["id"]], dict)
        for model_id, cap in caps.items():
            model = next(m for m in payload["models"] if m["id"] == model_id)
            if model.get("engine") in ("omnivoice", "qwen"):
                self.assertIn("seed", cap)
                self.assertLessEqual(cap["seed"]["min"], cap["seed"]["max"])
            else:
                self.assertEqual(cap, {})
        self.assertNotIn("utterance_id", json.dumps(payload))
        self.assertNotIn("chapter_id", json.dumps(payload))

    def test_state_generation_capabilities_are_cached_and_isolated(self) -> None:
        with mock.patch("web.service.generation.capabilities",
                        side_effect=AssertionError("Capabilities dürfen nicht neu berechnet werden")) as caps:
            first = self.service.snapshot()
            second = self.service.snapshot()
            self.assertEqual(caps.call_count, 0)
        self.assertEqual(first["generation_capabilities"], second["generation_capabilities"])
        # Snapshots must not expose a shared mutable map.
        for value in first["generation_capabilities"].values():
            value["mutated"] = True
        third = self.service.snapshot()
        self.assertFalse(any("mutated" in value for value in third["generation_capabilities"].values()))
        self.assertEqual(second["generation_capabilities"], third["generation_capabilities"])
        bad_sessions = (None, "", "a" * 31, "a" * 33, "g" * 32, "a" * 30 + "-a",
                        "a" * 15 + " " + "a" * 16, "0x" + "a" * 30)
        for session in bad_sessions:
            with self.subTest(session=session):
                status, payload, _ = self.json_request(
                    "GET", "/api/chapters", content_type="", session=session,
                )
                self.assertEqual(status, 400, payload)
                self.assertFalse(payload["ok"])
                self.assertIn("Sitzung", payload["error"])
                status, payload, _ = self.json_request(
                    "POST", "/api/prepare", {"text": "Hallo Welt."}, origin=self.base, session=session,
                )
                self.assertEqual(status, 400, payload)
        # Token is still required first, even for chapter routes.
        status, _payload, _ = self.json_request(
            "GET", "/api/chapters", token=None, content_type="", session=secrets.token_hex(16),
        )
        self.assertEqual(status, 403)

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
        status, payload, _ = self.json_request("POST", "/api/feedback", {"utterance_id": "x"})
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

    def test_pronunciation_case_sensitive_variants_coexist(self) -> None:
        created: list[str] = []
        imported: list[str] = []
        try:
            for word, replacement in (("US", "U S"), ("us", "uns")):
                status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
                    "word": word, "replacement": replacement, "case_sensitive": True,
                })
                self.assertEqual(status, 200, payload)
                created.append(payload["entry"]["id"])
            status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
                "word": "US", "replacement": "doppelt", "case_sensitive": True,
            })
            self.assertEqual(status, 400, payload)
            status, payload, _headers = self.json_request("POST", "/api/pronunciation/add", {
                "word": "uS", "replacement": "gemischt", "case_sensitive": False,
            })
            self.assertEqual(status, 400, payload)
            status, payload, _headers = self.json_request("POST", "/api/pronunciation/import", {
                "export": {
                    "format": "realtts-pronunciation",
                    "version": 1,
                    "entries": [
                        {"word": "AR", "replacement": "A R", "case_sensitive": True},
                        {"word": "ar", "replacement": "ahr", "case_sensitive": True},
                    ],
                },
            })
            self.assertEqual(status, 200, payload)
            self.assertEqual(
                sorted((e["word"], e["case_sensitive"]) for e in payload["pronunciation"]),
                [("AR", True), ("ar", True)],
            )
            imported = [e["id"] for e in payload["pronunciation"]]
        finally:
            for entry_id in created + imported:
                self.json_request("POST", "/api/pronunciation/delete", {"entry_id": entry_id})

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
        self.assertNotIn("pronunciation", snap)
        status, pron, _headers = self.json_request("GET", "/api/pronunciation", content_type="")
        self.assertEqual(status, 200)
        self.assertTrue(pron["ok"])
        self.assertTrue(any(e["id"] == entry["id"] for e in pron["pronunciation"]))
        status, payload, _headers = self.json_request(
            "GET", "/api/pronunciation", token=None, content_type="",
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        status, payload, _headers = self.json_request(
            "GET", "/api/pronunciation", token="falsch", content_type="",
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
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

    def test_index_html_escapes_token_and_state_accepts_it(self) -> None:
        token = 'tok"en<&>'
        service2 = AppService()
        server2 = create_server(service2, host="127.0.0.1", port=0, token=token)
        port = server2.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server2.serve_forever, daemon=True)
        thread.start()
        try:
            status, _headers, raw = _http_request(base, "GET", "/", content_type="")
            self.assertEqual(status, 200)
            html = raw.decode("utf-8")
            escaped = html_escape(token, quote=True)
            self.assertIn(f'<meta name="app-token" content="{escaped}">', html)
            self.assertNotIn(f'content="{token}"', html)
            status, payload, _ = _http_json(base, "GET", "/api/state", token=token, content_type="")
            self.assertEqual(status, 200)
            self.assertEqual(payload["version"], VERSION)
            status, payload, _ = _http_json(base, "GET", "/api/state", token=None, content_type="")
            self.assertEqual(status, 403)
            self.assertFalse(payload["ok"])
        finally:
            try:
                service2.shutdown()
            finally:
                server2.shutdown()
                server2.server_close()
                thread.join(timeout=5)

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

    def test_selection_validation_when_model_active(self) -> None:
        status, payload, _ = self.post("/api/models/activate", {"model_id": self.model_id})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle")
        status, snap, _ = _http_json(self.base, "GET", "/api/state", token=self.token, content_type="")
        self.assertEqual(status, 200)
        self.assertEqual(snap["active_model"], self.model_id)
        status, payload, _ = self.post("/api/selection", {"language": "xx"})
        self.assertEqual(status, 400)
        self.assertIn("Sprache", payload["error"])
        status, payload, _ = self.post("/api/selection", {"voice_id": "gibt-es-nicht"})
        self.assertEqual(status, 400)
        selection = snap["selection"]
        status, payload, _ = self.post("/api/selection", {
            "language": selection["language"], "voice_id": selection["voice_id"],
        })
        self.assertEqual(status, 200, payload)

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

    def test_speak_and_prepare_save_settings_once_only_when_changed(self) -> None:
        service = self.service
        original = dict(service.snapshot()["settings"])
        self.addCleanup(service.set_settings, volume=original["volume"], speed=original["speed"])
        changed_speed = 1.5 if abs(float(service.settings.get("speed")) - 1.5) > 0.01 else 1.25
        with mock.patch.object(service.playback, "speak"), \
                mock.patch.object(service.settings, "save", wraps=service.settings.save) as save:
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt."})
            self.assertEqual(status, 200, payload)
            service._on_playback_state("idle")
            save.reset_mock()
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt."})
            self.assertEqual(status, 200, payload)
            service._on_playback_state("idle")
            save.assert_not_called()
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt.", "speed": changed_speed})
            self.assertEqual(status, 200, payload)
            service._on_playback_state("idle")
            self.assertEqual(save.call_count, 1)
        owner = secrets.token_hex(16)
        with mock.patch.object(service.playback, "prepare", return_value="chapter-test"), \
                mock.patch.object(service.settings, "save", wraps=service.settings.save) as save:
            service.prepare(owner, "Hallo Welt.")
            service._release_job_locked()
            save.reset_mock()
            service.prepare(owner, "Hallo Welt.")
            service._release_job_locked()
            save.assert_not_called()
            next_speed = 1.25 if abs(changed_speed - 1.25) > 0.01 else 1.5
            service.prepare(owner, "Hallo Welt.", speed=next_speed)
            service._release_job_locked()
            self.assertEqual(save.call_count, 1)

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

    def test_audio_owner_binding_rejects_other_session_and_allows_match(self) -> None:
        owner = secrets.token_hex(16)
        other = secrets.token_hex(16)
        request_id = secrets.token_hex(16)
        status, spoken, _headers = _http_json(
            self.base, "POST", "/api/speak",
            {"text": "Hallo Welt.", "request_id": request_id},
            token=self.token, origin=self.base, session=owner,
        )
        self.assertEqual(status, 200, spoken)
        utterance_id = spoken["utterance_id"]
        self.wait_for(
            lambda: (feed := self.service.playback._feed) is not None
            and feed.buffered_seconds() > 0,
        )
        path = f"/api/audio/next?utterance={utterance_id}&after=0&timeout=0.2"
        status, payload, _headers = _http_json(
            self.base, "GET", path, token=self.token, content_type="", session=other,
        )
        self.assertEqual(status, 403, payload)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "Diese Wiedergabe gehört zu einer anderen Sitzung.")
        status, payload, _headers = _http_json(
            self.base, "GET", path, token=self.token, content_type="", session=None,
        )
        self.assertEqual(status, 403, payload)
        status, payload, _headers = _http_json(
            self.base, "POST", "/api/audio/finished", {"utterance_id": utterance_id},
            token=self.token, origin=self.base, session=other,
        )
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["accepted"])
        status, payload, _headers = _http_json(
            self.base, "POST", "/api/audio/finished", {"utterance_id": utterance_id},
            token=self.token, origin=self.base, session=None,
        )
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["accepted"])
        status, payload, _headers = _http_json(
            self.base, "GET", path, token=self.token, content_type="", session=owner,
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload.get("seq"), 1)
        self.assertIn("pcm", payload)
        status, payload, _headers = _http_json(
            self.base, "POST", "/api/audio/finished", {"utterance_id": utterance_id},
            token=self.token, origin=self.base, session=owner,
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["accepted"])
        self.wait_for(
            lambda: self.service.state == "idle" and self.service.playback._feed is None,
        )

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

    def test_speak_rejects_text_over_prepared_limit(self) -> None:
        with mock.patch.object(self.service.playback, "speak") as speak:
            status, payload, _ = self.post("/api/speak", {
                "text": "A" * (prepared_files.MAX_PREPARED_TEXT_CHARS + 1),
            })
            self.assertEqual(status, 400, payload)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], prepared_files.TEXT_TOO_LONG_MESSAGE)
            speak.assert_not_called()
            self.assertEqual(self.service.state, "idle")
            self.assertIsNone(self.service._active_job)
            self.assertFalse(self.service.snapshot()["task_active"])

            exact = "A" * prepared_files.MAX_PREPARED_TEXT_CHARS
            status, payload, _ = self.post("/api/speak", {"text": exact})
            self.assertEqual(status, 200, payload)
            self.assertEqual(speak.call_count, 1)
            self.assertEqual(speak.call_args.args[1], exact)
            # The mocked controller never queues work: release the reservation.
            self.service._on_playback_state("idle")
        self.assertEqual(self.service.state, "idle")
        self.assertIsNone(self.service._active_job)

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

    def test_speak_pauses_and_generation_validation(self) -> None:
        for bad in (
            {"sentence": -1}, {"line": 10001}, {"paragraph": 1.5}, {"sentence": True},
            {"unbekannt": 10}, {"sentence": "100"}, [],
        ):
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt.", "pauses_ms": bad})
            self.assertEqual(status, 400, payload)
        # Unsupported generation override is rejected before queueing, validated fresh on submit.
        with mock.patch("web.service.generation.validate_generation",
                        wraps=generation_mod.validate_generation) as validate:
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt.", "generation": {"seed": 7}})
            self.assertEqual(status, 400, payload)
            self.assertGreaterEqual(validate.call_count, 1)
        self.assertIn("seed", payload["error"].lower())
        self.assertEqual(_FakeEngine.synthesize_calls, 0)
        for bad in ({"seed": True}, {"seed": -1}, {"seed": "7"}, {"seed": 2 ** 31}, {"foo": 1}, []):
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt.", "generation": bad})
            self.assertEqual(status, 400, payload)
        # Partial pauses and empty generation are accepted without a mode field.
        status, payload, _ = self.post("/api/speak", {
            "text": "Hallo Welt.", "pauses_ms": {"line": 100},
            "generation": {},
        })
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("utterance_id"))
        status, _payload, _ = self.post("/api/stop", {})
        self.assertEqual(status, 200)
        self.wait_for(lambda: self.service.state == "idle")

    def test_state_snapshot_does_not_leak_utterance_id(self) -> None:
        self.speak("Hallo Welt.")
        self.wait_for(lambda: self.service.state == "playing")
        _status, snap, _ = _http_json(self.base, "GET", "/api/state", token=self.token, content_type="")
        self.assertNotIn("utterance_id", json.dumps(snap))
        status, _payload, _ = self.post("/api/stop", {})
        self.assertEqual(status, 200)
        self.wait_for(lambda: self.service.state == "idle")


class _ChapterFakeEngine(_FakeEngine):
    render_gate: threading.Event | None = None
    render_started = threading.Event()
    generation_calls: list[dict] = []

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
                          generation=None):
        type(self).synthesize_calls += 1
        type(self).generation_calls.append(dict(generation) if generation else {})
        type(self).render_started.set()
        gate = type(self).render_gate
        if gate is not None:
            gate.wait(5.0)
        for _ in range(2):
            if cancel.is_set():
                return
            yield AudioChunk(pcm=b"\x02\x00" * 2400, sample_rate=24000)


class ChapterApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patches = _isolated_voice_patches(Path(cls._tmp.name))
        cls._patches += [
            mock.patch("core.chapter_store.CACHE_DIR", Path(cls._tmp.name) / "cache"),
            mock.patch("web.service.create_engine", side_effect=lambda model: _ChapterFakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _ChapterFakeEngine(model)),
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
        _ChapterFakeEngine.render_gate = None
        try:
            cls.service.shutdown()
        finally:
            cls.server.shutdown()
            cls.server.server_close()
            for patch in reversed(cls._patches):
                patch.stop()
            cls._tmp.cleanup()

    def setUp(self) -> None:
        _ChapterFakeEngine.render_gate = None
        _ChapterFakeEngine.render_started = threading.Event()
        _ChapterFakeEngine.synthesize_calls = 0
        _ChapterFakeEngine.generation_calls = []
        self.wait_for(lambda: self.service.playback.state() == "idle" and self.service.state == "idle")

    def wait_for(self, predicate, timeout: float = 6.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("Bedingung nicht innerhalb des Timeouts erfüllt")

    def post(self, path: str, body: dict | None = None, session: str | None = None):
        return _http_json(self.base, "POST", path, body or {}, token=self.token,
                          origin=self.base, session=session)

    def get_chapters(self, session: str):
        return _http_json(self.base, "GET", "/api/chapters", token=self.token,
                          content_type="", session=session)

    def chapter_state(self, owner: str, chapter_id: str) -> dict | None:
        status, payload, _ = self.get_chapters(owner)
        self.assertEqual(status, 200, payload)
        return next((c for c in payload["chapters"] if c["chapter_id"] == chapter_id), None)

    def wait_chapter(self, owner: str, chapter_id: str, state: str = "ready") -> dict:
        deadline = time.time() + 6.0
        last: dict | None = None
        while time.time() < deadline:
            status, payload, _ = self.get_chapters(owner)
            self.assertEqual(status, 200, payload)
            last = next((c for c in payload["chapters"] if c["chapter_id"] == chapter_id), None)
            if last is not None and last["state"] == state:
                return last
            if last is not None and last["state"] == "failed":
                self.fail(f"Kapitel fehlgeschlagen: {last}")
            time.sleep(0.02)
        self.fail(f"Kapitel nicht im Zustand {state}: {last}")

    def next_chunk(self, utterance_id: str, after: int = 0, timeout: float = 5.0, session=None):
        path = f"/api/audio/next?utterance={utterance_id}&after={after}&timeout={timeout}"
        return _http_json(self.base, "GET", path, token=self.token, content_type="", session=session)

    def finish_audio(self, utterance_id: str, session: str | None = None, timeout: float = 6.0) -> None:
        seq = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload, _ = self.next_chunk(utterance_id, seq, timeout=1.0, session=session)
            self.assertEqual(status, 200, payload)
            if payload.get("pending"):
                continue
            if payload.get("done"):
                status, finished, _ = self.post(
                    "/api/audio/finished", {"utterance_id": utterance_id}, session=session,
                )
                self.assertEqual(status, 200, finished)
                return
            seq = int(payload["seq"])
        self.fail("Audio wurde nicht rechtzeitig fertig")

    def _prepare(self, owner: str, text: str = "Hallo Welt. Zweiter Satz.\n\nDritter Absatz.",
                 origin: int = 7) -> str:
        status, payload, _ = self.post(
            "/api/prepare", {"text": text, "origin": origin}, session=owner,
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["chapter_id"])
        return str(payload["chapter_id"])

    def test_prepare_list_and_state_isolation(self) -> None:
        owner = secrets.token_hex(16)
        other = secrets.token_hex(16)
        chapter_id = self._prepare(owner, origin=13)
        chapter = self.wait_chapter(owner, chapter_id)
        self.assertEqual(chapter["origin"], 13)
        self.assertEqual(chapter["segments"], 2)
        self.assertEqual(chapter["starts"][0], 0)
        self.assertEqual(len(chapter["starts"]), 2)
        self.assertGreater(chapter["bytes"], 0)
        self.assertGreater(chapter["seconds"], 0)
        self.assertEqual(chapter["error"], "")
        # Another session sees nothing; the owner's chapter stays ready.
        status, payload, _ = self.get_chapters(other)
        self.assertEqual(status, 200)
        self.assertEqual(payload["chapters"], [])
        self.assertEqual(self.wait_chapter(owner, chapter_id)["state"], "ready")
        # Live utterance ids and chapter ids never appear in shared state.
        status, spoken, _ = self.post("/api/speak", {"text": "Hallo Welt."}, session=owner)
        self.assertEqual(status, 200, spoken)
        utterance_id = spoken["utterance_id"]
        self.wait_for(lambda: self.service.state == "playing")
        self.finish_audio(utterance_id, session=owner)
        self.wait_for(lambda: self.service.state == "idle")
        _status, snap, _ = _http_json(self.base, "GET", "/api/state", token=self.token, content_type="")
        self.assertNotIn(utterance_id, json.dumps(snap))
        self.assertNotIn("utterance_id", json.dumps(snap))
        self.assertNotIn(chapter_id, json.dumps(snap))
        metrics = snap.get("last_metrics") or {}
        self.assertIn("speech_seconds", metrics)
        self.assertNotIn("utterance_id", metrics)
        self.assertNotIn("chapter_id", metrics)

    def test_prepare_busy_state_blocks_followups_and_stop(self) -> None:
        owner = secrets.token_hex(16)
        gate = threading.Event()
        _ChapterFakeEngine.render_gate = gate
        self.addCleanup(gate.set)
        try:
            chapter_id = self._prepare(owner)
            self.assertTrue(_ChapterFakeEngine.render_started.wait(4.0))
            self.wait_for(lambda: (self.chapter_state(owner, chapter_id) or {}).get("state") == "rendering")
            # The service is busy while rendering, not idle for follow-up jobs.
            status, snap, _ = _http_json(self.base, "GET", "/api/state", token=self.token, content_type="")
            self.assertEqual(status, 200)
            self.assertEqual(snap["state"], "loading")
            self.assertFalse(snap["can_stop"])
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt."})
            self.assertEqual(status, 409, payload)
            status, payload, _ = self.post("/api/prepare", {"text": "Zweites Kapitel."}, session=owner)
            self.assertEqual(status, 409, payload)
            # /api/stop must not abort the running render job.
            status, payload, _ = self.post("/api/stop", {})
            self.assertEqual(status, 409, payload)
            time.sleep(0.1)
            self.assertEqual(self.chapter_state(owner, chapter_id)["state"], "rendering")
            gate.set()
            self.wait_chapter(owner, chapter_id)
            status, snap, _ = _http_json(self.base, "GET", "/api/state", token=self.token, content_type="")
            self.assertEqual(status, 200)
            self.assertEqual(snap["state"], "idle")
            status, payload, _ = self.post("/api/speak", {"text": "Hallo Welt."})
            self.assertEqual(status, 200, payload)
            status, _payload, _ = self.post("/api/stop", {})
            self.assertEqual(status, 200)
            self.wait_for(lambda: self.service.state == "idle")
        finally:
            _ChapterFakeEngine.render_gate = None
            gate.set()

    def test_chapter_error_paths_are_sanitized_in_api(self) -> None:
        from core.paths import ROOT

        owner = secrets.token_hex(16)
        win_path = r"C:\Users\Alice\RealTTS-Portable-1.4\models\secret.bin"
        posix_path = "/home/alice/RealTTS-Portable-1.4/models/secret.bin"
        root_path = f"{ROOT}\\models\\private.bin"
        items = [
            {"chapter_id": "ch-path", "state": "failed", "segments": 1, "seconds": 0.0,
             "bytes": 0, "origin": 0, "starts": [],
             "error": f"OmniVoice-Laufzeit fehlt: {win_path}"},
            {"chapter_id": "ch-normal", "state": "failed", "segments": 1, "seconds": 0.0,
             "bytes": 0, "origin": 0, "starts": [],
             "error": "Synthese lieferte keine Audiodaten."},
            {"chapter_id": "ch-root", "state": "failed", "segments": 1, "seconds": 0.0,
             "bytes": 0, "origin": 0, "starts": [],
             "error": f"Pfad unlesbar: {root_path} und {posix_path}"},
        ]
        with mock.patch.object(self.service.playback.chapters, "list", return_value=items):
            status, payload, _headers = self.get_chapters(owner)
        self.assertEqual(status, 200, payload)
        by_id = {c["chapter_id"]: c for c in payload["chapters"]}
        error = by_id["ch-path"]["error"]
        self.assertIn("OmniVoice-Laufzeit fehlt:", error)
        self.assertIn("<Pfad>", error)
        for private in ("C:\\Users", "Alice", "secret", "models\\secret"):
            self.assertNotIn(private, error)
        self.assertEqual(by_id["ch-normal"]["error"], "Synthese lieferte keine Audiodaten.")
        root_error = by_id["ch-root"]["error"]
        self.assertIn("<Pfad>", root_error)
        self.assertNotIn(str(ROOT), root_error)
        self.assertNotIn("alice", root_error.lower())
        self.assertNotIn("private", root_error.lower())
        with mock.patch.object(
            self.service.playback.chapters, "list",
            side_effect=ValueError(f"Kapitel beschädigt: {root_path}"),
        ):
            status, payload, _headers = self.get_chapters(owner)
        self.assertEqual(status, 409, payload)
        self.assertIn("<Pfad>", payload["error"])
        self.assertNotIn(str(ROOT), payload["error"])

    def test_prepare_validation(self) -> None:
        owner = secrets.token_hex(16)
        for origin in (-1, "5", True, 1.5):
            status, payload, _ = self.post("/api/prepare", {"text": "Hallo Welt.", "origin": origin},
                                           session=owner)
            self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/prepare", {"text": "   ", "origin": 0}, session=owner)
        self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/prepare", {
            "text": "Hallo Welt.", "origin": 0, "pauses_ms": {"line": -1},
        }, session=owner)
        self.assertEqual(status, 400, payload)
        for bad_speed in ("abc", True):
            with self.subTest(bad_speed=bad_speed):
                status, payload, _ = self.post("/api/prepare", {
                    "text": "Hallo Welt.", "origin": 0, "speed": bad_speed,
                }, session=owner)
                self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/prepare", {
            "text": "Hallo Welt.", "origin": 0, "generation": {"seed": 12},
        }, session=owner)
        self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/prepare", {"text": "   "}, session=owner)
        self.assertEqual(status, 400, payload)


class PreparedFilesApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patches = _isolated_voice_patches(Path(cls._tmp.name))
        cls._patches += [
            mock.patch("core.chapter_store.CACHE_DIR", Path(cls._tmp.name) / "cache"),
            mock.patch("web.service.create_engine", side_effect=lambda model: _ChapterFakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _ChapterFakeEngine(model)),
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
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.token = cls.server.token
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        _ChapterFakeEngine.render_gate = None
        try:
            cls.service.shutdown()
        finally:
            cls.server.shutdown()
            cls.server.server_close()
            cls.thread.join(timeout=5)
            for patch in reversed(cls._patches):
                patch.stop()
            cls._tmp.cleanup()

    def setUp(self) -> None:
        _ChapterFakeEngine.render_gate = None
        _ChapterFakeEngine.render_started = threading.Event()
        _ChapterFakeEngine.synthesize_calls = 0
        _ChapterFakeEngine.generation_calls = []
        self.wait_for(lambda: self.service.playback.state() == "idle" and self.service.state == "idle")

    def wait_for(self, predicate, timeout: float = 6.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("Bedingung nicht innerhalb des Timeouts erfüllt")

    def post(self, path: str, body: dict | None = None, *, token="default", session=None,
             origin: str | None = "", content_type: str = "application/json"):
        header_token = self.token if token == "default" else token
        return _http_json(self.base, "POST", path, body or {}, token=header_token,
                          origin=self.base if origin == "" else origin, session=session,
                          content_type=content_type)

    def wait_chapter(self, owner: str, chapter_id: str) -> dict:
        deadline = time.time() + 6.0
        last = None
        while time.time() < deadline:
            status, payload, _ = _http_json(
                self.base, "GET", "/api/chapters", token=self.token, content_type="", session=owner,
            )
            self.assertEqual(status, 200, payload)
            last = next((c for c in payload["chapters"] if c["chapter_id"] == chapter_id), None)
            if last is not None and last["state"] == "ready":
                return last
            if last is not None and last["state"] == "failed":
                self.fail(f"Kapitel fehlgeschlagen: {last}")
            time.sleep(0.02)
        self.fail(f"Kapitel nicht fertig: {last}")

    def _prepare_file(self, text: str):
        owner = secrets.token_hex(16)
        status, payload, _ = self.post("/api/prepare", {"text": text}, session=owner)
        self.assertEqual(status, 200, payload)
        chapter = self.wait_chapter(owner, payload["chapter_id"])
        self.assertEqual(chapter["segments"], len(text.split("\n\n")))
        status, listing, _ = _http_json(
            self.base, "GET", "/api/files", token=self.token, content_type="",
        )
        self.assertEqual(status, 200, listing)
        marker = text.split()[0].strip(".")
        entry = next(entry for entry in listing["files"] if marker in entry["preview"])
        self.addCleanup(lambda: self.service.playback.prepared_files.delete(entry["id"]))
        return entry

    def test_files_list_audio_download_delete_and_auth(self) -> None:
        marker = "DATEI" + secrets.token_hex(4)
        text = f"{marker}. Zweiter Satz.\n\nDritter Absatz mit {marker}."
        owner = secrets.token_hex(16)
        status, prep, _ = self.post("/api/prepare", {"text": text}, session=owner)
        self.assertEqual(status, 200, prep)
        chapter = self.wait_chapter(owner, prep["chapter_id"])
        self.assertEqual(chapter["segments"], 2)

        status, listing, _ = _http_json(
            self.base, "GET", "/api/files", token=self.token, content_type="",
            session=secrets.token_hex(16),  # no owner binding
        )
        self.assertEqual(status, 200, listing)
        entry = next(item for item in listing["files"] if marker in item["preview"])
        self.assertEqual(
            set(entry),
            {"id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes"},
        )
        self.assertRegex(entry["id"], r"^file-[0-9a-f]{16}$")
        self.assertRegex(entry["filename"], r"^\d{4}_\d{2}_\d{2}_\d{4,10}\.wav$")
        self.assertTrue(entry["filename"].startswith(datetime.now().strftime("%Y_%m_%d") + "_"))
        self.assertEqual(entry["title"], f"{marker}. Zweiter Satz. Dritter Absatz mit {marker}.")
        self.assertEqual(entry["preview"], entry["title"])
        datetime.fromisoformat(entry["created_at"])
        self.assertAlmostEqual(entry["duration_seconds"], 9600 / 24000, places=6)
        self.assertGreater(entry["size_bytes"], 0)

        # Auth / host checks for all new endpoints.
        for path in ("/api/files", f"/api/files/audio?id={entry['id']}"):
            for token in (None, "falsch"):
                status, payload, _ = _http_json(self.base, "GET", path, token=token, content_type="")
                self.assertEqual(status, 403, (path, token, payload))
                self.assertFalse(payload["ok"])
            status, payload, _ = _http_json(
                self.base, "GET", path, token=self.token, content_type="", host="evil.example",
            )
            self.assertEqual(status, 403, (path, payload))
        for token in (None, "falsch"):
            status, payload, _ = self.post(
                "/api/files/delete", {"file_id": entry["id"]}, token=token,
            )
            self.assertEqual(status, 403, (token, payload))
        status, payload, _ = self.post(
            "/api/files/delete", {"file_id": entry["id"]}, origin="https://evil.example",
        )
        self.assertEqual(status, 403, payload)

        status, headers, raw = _http_request(
            self.base, "GET", f"/api/files/audio?id={entry['id']}", token=self.token,
            content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertTrue(headers.get("Content-Disposition", "").startswith(f'inline; filename="{entry["filename"]}"'))
        with wave.open(io.BytesIO(raw), "rb") as reader:
            self.assertEqual((reader.getnchannels(), reader.getsampwidth()), (1, 2))
            self.assertEqual(reader.getframerate(), 24000)
            self.assertEqual(reader.getnframes(), 9600)
            self.assertEqual(reader.readframes(9600), b"\x02\x00" * 9600)
        self.assertEqual(len(raw), entry["size_bytes"])

        status, headers, raw_download = _http_request(
            self.base, "GET", f"/api/files/audio?id={entry['id']}&download=1", token=self.token,
            content_type="", session=secrets.token_hex(16),
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertTrue(headers.get("Content-Disposition", "").startswith("attachment;"))
        self.assertIn(f'filename="{entry["filename"]}"', headers.get("Content-Disposition", ""))
        self.assertEqual(raw_download, raw)

        status, payload, _ = self.post(
            "/api/files/delete", {"file_id": entry["id"]}, session=secrets.token_hex(16),
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload, {"ok": True})
        status, listing, _ = _http_json(self.base, "GET", "/api/files", token=self.token, content_type="")
        self.assertEqual(status, 200, listing)
        self.assertNotIn(entry["id"], [item["id"] for item in listing["files"]])
        status, payload, _ = _http_json(
            self.base, "GET", f"/api/files/audio?id={entry['id']}", token=self.token, content_type="",
        )
        self.assertEqual(status, 404, payload)
        status, payload, _ = self.post("/api/files/delete", {"file_id": entry["id"]})
        self.assertEqual(status, 404, payload)

    def test_prepare_applies_speed_and_pauses_to_file_audio(self) -> None:
        original_speed = self.service.settings.get("speed")
        self.addCleanup(lambda: self.service.playback.set_speed(original_speed))
        self.addCleanup(lambda: self.service.settings.set("speed", original_speed, save=False))
        owner = secrets.token_hex(16)
        text = "Erster Absatz.\n\nZweiter Absatz."
        status, before, _ = _http_json(self.base, "GET", "/api/files", token=self.token, content_type="")
        self.assertEqual(status, 200, before)
        before_ids = {item["id"] for item in before["files"]}
        # speed 1.0 + paragraph 200 ms: two 4800-frame segments with 4800 zero frames between.
        status, prep, _ = self.post("/api/prepare", {
            "text": text, "speed": 1.0, "pauses_ms": {"paragraph": 200},
        }, session=owner)
        self.assertEqual(status, 200, prep)
        self.wait_chapter(owner, prep["chapter_id"])
        status, listing, _ = _http_json(self.base, "GET", "/api/files", token=self.token, content_type="")
        self.assertEqual(status, 200, listing)
        entry = next(item for item in listing["files"] if item["id"] not in before_ids)
        self.assertAlmostEqual(entry["duration_seconds"], (4800 + 4800 + 4800) / 24000, places=6)
        status, _headers, raw = _http_request(
            self.base, "GET", f"/api/files/audio?id={entry['id']}", token=self.token, content_type="",
        )
        self.assertEqual(status, 200)
        with wave.open(io.BytesIO(raw), "rb") as reader:
            self.assertEqual(reader.getframerate(), 24000)
            self.assertEqual(reader.getnframes(), 4800 + 4800 + 4800)
            self.assertEqual(
                reader.readframes(reader.getnframes()),
                b"\x02\x00" * 4800 + b"\x00" * (48 * 200) + b"\x02\x00" * 4800,
            )
        # speed 2.0 without pauses: stored WAV is shorter than the raw 9600-frame speech.
        status, prep2, _ = self.post("/api/prepare", {
            "text": text, "speed": 2.0, "pauses_ms": {},
        }, session=owner)
        self.assertEqual(status, 200, prep2)
        self.wait_chapter(owner, prep2["chapter_id"])
        status, listing2, _ = _http_json(self.base, "GET", "/api/files", token=self.token, content_type="")
        self.assertEqual(status, 200, listing2)
        fast = next(item for item in listing2["files"]
                    if item["id"] not in before_ids and item["id"] != entry["id"])
        self.assertLess(fast["duration_seconds"], 9600 / 24000)
        status, _headers, raw_fast = _http_request(
            self.base, "GET", f"/api/files/audio?id={fast['id']}", token=self.token, content_type="",
        )
        self.assertEqual(status, 200)
        with wave.open(io.BytesIO(raw_fast), "rb") as reader:
            self.assertLess(reader.getnframes(), 9600)
            self.assertGreater(reader.getnframes(), 0)

    def test_files_lists_and_streams_audiobook_outputs(self) -> None:
        out_dir = book_files.output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(3)
        zip_path = out_dir / f"Hörbuch {token}.zip"
        m4b_path = out_dir / f"Hörbuch {token}.m4b"
        zip_bytes = b"PK\x03\x04" + bytes(range(256))
        m4b_bytes = b"m4b" + secrets.token_bytes(300)
        zip_path.write_bytes(zip_bytes)
        m4b_path.write_bytes(m4b_bytes)
        zip_entry = self.service.audiobook_files.register(
            zip_path, title=f"Hörbuch {token}", author="Autorin", format="wav_zip",
        )
        m4b_entry = self.service.audiobook_files.register(
            m4b_path, title=f"Hörbuch {token}", author="Autorin", format="m4b",
            duration_seconds=12.5,
        )
        self.addCleanup(lambda: self.service.audiobook_files.delete(zip_entry["id"]))
        self.addCleanup(lambda: self.service.audiobook_files.delete(m4b_entry["id"]))

        status, listing, _ = _http_json(
            self.base, "GET", "/api/files", token=self.token, content_type="",
        )
        self.assertEqual(status, 200, listing)
        by_id = {item["id"]: item for item in listing["files"]}
        self.assertEqual(by_id[zip_entry["id"]]["mime_type"], "application/zip")
        self.assertEqual(by_id[zip_entry["id"]]["format"], "wav_zip")
        self.assertFalse(by_id[zip_entry["id"]]["playable"])
        self.assertEqual(by_id[m4b_entry["id"]]["mime_type"], "audio/mp4")
        self.assertTrue(by_id[m4b_entry["id"]]["playable"])
        self.assertEqual(by_id[m4b_entry["id"]]["author"], "Autorin")

        # Legacy WAV entries keep their exact field set (no audiobook-only keys).
        wav_entry = self._prepare_file("Bestand bleibt.")
        self.assertEqual(
            set(wav_entry),
            {"id", "filename", "title", "preview", "created_at", "duration_seconds", "size_bytes"},
        )

        status, headers, raw = _http_request(
            self.base, "GET", f"/api/files/audio?id={zip_entry['id']}",
            token=self.token, content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/zip")
        disposition = headers.get("Content-Disposition", "")
        self.assertTrue(disposition.startswith("attachment;"), disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertEqual(raw, zip_bytes)
        status, headers, part = _http_request(
            self.base, "GET", f"/api/files/audio?id={zip_entry['id']}",
            token=self.token, content_type="", extra_headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(part, zip_bytes[:10])

        status, headers, raw = _http_request(
            self.base, "GET", f"/api/files/audio?id={m4b_entry['id']}",
            token=self.token, content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/mp4")
        self.assertTrue(headers.get("Content-Disposition", "").startswith("inline;"))
        self.assertEqual(raw, m4b_bytes)
        status, headers, raw = _http_request(
            self.base, "GET", f"/api/files/audio?id={m4b_entry['id']}&download=1",
            token=self.token, content_type="",
        )
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Disposition", "").startswith("attachment;"))
        self.assertEqual(raw, m4b_bytes)

        unknown = "book-" + "0" * 16
        status, payload, _ = _http_json(
            self.base, "GET", f"/api/files/audio?id={unknown}", token=self.token, content_type="",
        )
        self.assertEqual(status, 404, payload)
        for bad in ("book-123", "book-../../x", "book-" + "z" * 16):
            status, payload, _ = _http_json(
                self.base, "GET", f"/api/files/audio?id={bad}", token=self.token, content_type="",
            )
            self.assertEqual(status, 400, (bad, payload))
            status, payload, _ = self.post("/api/files/delete", {"file_id": bad})
            self.assertEqual(status, 400, (bad, payload))

        status, payload, _ = self.post("/api/files/delete", {"file_id": m4b_entry["id"]})
        self.assertEqual(status, 200, payload)
        self.assertFalse(m4b_path.exists())
        status, listing, _ = _http_json(
            self.base, "GET", "/api/files", token=self.token, content_type="",
        )
        self.assertNotIn(m4b_entry["id"], [item["id"] for item in listing["files"]])
        self.assertIn(zip_entry["id"], [item["id"] for item in listing["files"]])
        status, payload, _ = self.post("/api/files/delete", {"file_id": zip_entry["id"]})
        self.assertEqual(status, 200, payload)
        self.assertFalse(zip_path.exists())

    def test_files_unknown_and_invalid_ids(self) -> None:
        entry = self._prepare_file("Gueltiger Text.")
        unknown = "file-" + "0" * 16
        status, payload, _ = _http_json(
            self.base, "GET", f"/api/files/audio?id={unknown}", token=self.token, content_type="",
        )
        self.assertEqual(status, 404, payload)
        self.assertNotIn("Gueltiger Text", json.dumps(payload))
        status, payload, _ = self.post("/api/files/delete", {"file_id": unknown})
        self.assertEqual(status, 404, payload)
        for bad in ("../outside", "file-123", "file-" + "z" * 16, "file-../../x", "x" * 40):
            status, payload, _ = _http_json(
                self.base, "GET", f"/api/files/audio?id={bad}", token=self.token, content_type="",
            )
            self.assertEqual(status, 400, (bad, payload))
            status, payload, _ = self.post("/api/files/delete", {"file_id": bad})
            self.assertEqual(status, 400, (bad, payload))
        status, payload, _ = _http_json(
            self.base, "GET", "/api/files/audio", token=self.token, content_type="",
        )
        self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/files/delete", {})
        self.assertEqual(status, 400, payload)
        status, payload, _ = self.post("/api/files/delete", {"file_id": entry["id"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(self.service.list_files()["files"], [])

    def test_files_seed_prefix_collisions_and_duplicates_download_distinctly(self) -> None:
        store = self.service.playback.prepared_files
        fixed = datetime(2026, 12, 23, 10, 0, 0)
        name_a = playback_mod.prepared_files.prepared_filename(1234000000, fixed)
        name_b = playback_mod.prepared_files.prepared_filename(1234999999, fixed)
        self.assertEqual(name_a, "2026_12_23_1234000000.wav")
        self.assertEqual(name_b, "2026_12_23_1234999999.wav")
        payloads = {
            "a": b"\x11\x00" * 120,
            "b": b"\x22\x00" * 180,
            "c": b"\x33\x00" * 240,
        }
        def save_wav(text: str, payload: bytes, filename: str) -> dict:
            writer = store.open_writer(text, filename=filename)
            writer.write_chunk(payload, 24000)
            return writer.save()

        saved = [
            save_wav("Kollision A.", payloads["a"], name_a),
            save_wav("Kollision B.", payloads["b"], name_b),
            save_wav("Kollision C.", payloads["c"], name_a),
        ]
        for entry in saved:
            self.addCleanup(lambda file_id=entry["id"]: store.delete(file_id))
        self.assertEqual(
            [entry["filename"] for entry in saved],
            [name_a, name_b, "2026_12_23_1234000000-2.wav"],
        )
        status, listing, _ = _http_json(
            self.base, "GET", "/api/files", token=self.token, content_type="",
        )
        self.assertEqual(status, 200, listing)
        by_id = {item["id"]: item for item in listing["files"]}
        for entry, payload in zip(saved, (payloads["a"], payloads["b"], payloads["c"])):
            self.assertEqual(by_id[entry["id"]]["filename"], entry["filename"])
            status, headers, raw = _http_request(
                self.base, "GET", f"/api/files/audio?id={entry['id']}&download=1",
                token=self.token, content_type="",
            )
            self.assertEqual(status, 200)
            self.assertIn(f'filename="{entry["filename"]}"', headers.get("Content-Disposition", ""))
            self.assertEqual(raw, _expected_wav(payload, 24000))

    def test_files_audio_content_disposition_rejects_unsafe_filename(self) -> None:
        entry = self._prepare_file("Sicherer Name.")
        unsafe = 'evil"\r\nX-Injected: 1.wav'
        original = self.service.playback.prepared_files.resolve_audio

        def unsafe_info(file_id):
            info = original(file_id)
            if info is not None:
                info["filename"] = unsafe
            return info

        with mock.patch.object(
            self.service.playback.prepared_files, "resolve_audio", side_effect=unsafe_info,
        ):
            status, headers, raw = _http_request(
                self.base, "GET", f"/api/files/audio?id={entry['id']}&download=1",
                token=self.token, content_type="",
            )
        self.assertEqual(status, 200)
        self.assertTrue(raw)
        disposition = headers.get("Content-Disposition", "")
        self.assertEqual(disposition, f'attachment; filename="{entry["id"]}.wav"')
        self.assertNotIn("X-Injected", disposition)
        self.assertNotIn("evil", disposition)
        status, payload, _ = self.post("/api/files/delete", {"file_id": entry["id"]})
        self.assertEqual(status, 200, payload)

    def test_files_audio_range_requests_and_head(self) -> None:
        entry = self._prepare_file("Bereich.")
        size = entry["size_bytes"]
        status, headers, full = _http_request(
            self.base, "GET", f"/api/files/audio?id={entry['id']}", token=self.token,
            content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(headers.get("Content-Length"), str(size))
        self.assertEqual(len(full), size)
        cases = (
            ("bytes=0-9", 0, 9),
            ("bytes=0-0", 0, 0),
            ("bytes=10-", 10, size - 1),
            ("bytes=-5", size - 5, size - 1),
            ("bytes=10-999999", 10, size - 1),
        )
        for header, start, end in cases:
            with self.subTest(range=header):
                status, headers, raw = _http_request(
                    self.base, "GET", f"/api/files/audio?id={entry['id']}",
                    token=self.token, content_type="",
                    extra_headers={"Range": header},
                )
                self.assertEqual(status, 206)
                self.assertEqual(headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(headers.get("Content-Range"), f"bytes {start}-{end}/{size}")
                self.assertEqual(headers.get("Content-Length"), str(end - start + 1))
                self.assertEqual(raw, full[start:end + 1])
        for header in (
            f"bytes={size}-", "bytes=10-5", "bytes=-0", "bytes=abc", "bytes=",
            "bytes=0-1,3-4", "items=0-1",
        ):
            with self.subTest(invalid=header):
                status, headers, raw = _http_request(
                    self.base, "GET", f"/api/files/audio?id={entry['id']}",
                    token=self.token, content_type="",
                    extra_headers={"Range": header},
                )
                self.assertEqual(status, 416)
                self.assertEqual(headers.get("Content-Range"), f"bytes */{size}")
                self.assertEqual(headers.get("Accept-Ranges"), "bytes")
                self.assertEqual(raw, b"")
        status, headers, raw = _http_request(
            self.base, "HEAD", f"/api/files/audio?id={entry['id']}", token=self.token,
            content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Length"), str(size))
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertEqual(raw, b"")
        status, headers, raw = _http_request(
            self.base, "HEAD", f"/api/files/audio?id={entry['id']}", token=self.token,
            content_type="", extra_headers={"Range": "bytes=4-"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("Content-Range"), f"bytes 4-{size - 1}/{size}")
        self.assertEqual(headers.get("Content-Length"), str(size - 4))
        self.assertEqual(raw, b"")

    def test_files_audio_query_token_and_log_redaction(self) -> None:
        entry = self._prepare_file("Token.")
        path = f"/api/files/audio?id={entry['id']}"
        status, headers, raw = _http_request(
            self.base, "GET", f"{path}&token={self.token}", token=None, content_type="",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "audio/wav")
        self.assertEqual(len(raw), entry["size_bytes"])
        status, headers, raw = _http_request(
            self.base, "GET", f"{path}&token=falsch", token=None, content_type="",
        )
        self.assertEqual(status, 403)
        self.assertEqual(raw and json.loads(raw)["ok"], False)
        # Query tokens are accepted only for the audio endpoint, never for other API routes.
        status, headers, raw = _http_request(
            self.base, "GET", f"/api/files?token={self.token}", token=None, content_type="",
        )
        self.assertEqual(status, 403)
        status, headers, raw = _http_request(
            self.base, "GET", f"{path}&token={self.token}", token=None, content_type="",
            host="evil.example",
        )
        self.assertEqual(status, 403)
        with self.assertLogs(level="DEBUG") as captured:
            status, _headers, _raw = _http_request(
                self.base, "GET", f"{path}&token={self.token}", token=None, content_type="",
            )
        self.assertEqual(status, 200)
        logs = "\n".join(captured.output)
        self.assertNotIn(self.token, logs)
        self.assertIn("token=***", logs)

    def test_files_audio_single_index_lookup_and_streamed_blocks(self) -> None:
        entry = self._prepare_file("Streaming.")
        base_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        self.assertGreater(entry["size_bytes"], 4096)
        store = self.service.playback.prepared_files
        original_resolve = store.resolve_audio
        original_iter = server_mod._iter_file_range
        block_counts: list[int] = []

        def counting_iter(handle, start, length, block_size=None):
            blocks = list(original_iter(handle, start, length, block_size))
            block_counts.append(len(blocks))
            yield from blocks

        self.assertFalse(hasattr(store, "get_audio"), "whole-file getter must stay removed")
        with mock.patch.object(
            store, "_load_entries", wraps=store._load_entries,
        ) as parse, mock.patch.object(
            store, "resolve_audio", wraps=original_resolve,
        ) as resolve, mock.patch.object(
            self.service, "get_file_info", wraps=self.service.get_file_info,
        ) as file_info, mock.patch.object(
            server_mod, "_STREAM_BLOCK_BYTES", 1024,
        ), mock.patch.object(
            server_mod, "_iter_file_range", counting_iter,
        ):
            status, headers, raw = _http_request(
                self.base, "GET", f"/api/files/audio?id={entry['id']}", token=self.token,
                content_type="",
            )
        self.assertEqual(status, 200)
        self.assertEqual(len(raw), entry["size_bytes"])
        self.assertEqual(headers.get("Content-Length"), str(entry["size_bytes"]))
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(file_info.call_count, 1)
        self.assertEqual(len(block_counts), 1)
        self.assertGreater(block_counts[0], 1)
        self.assertTrue((base_dir / f"{entry['id']}.wav").is_file())
        self.assertIsNotNone(original_resolve(entry["id"]))

    def test_corrupt_index_repeated_requests_keep_one_backup(self) -> None:
        base_dir = Path(self._tmp.name) / "cache" / "prepared_files"
        index_path = base_dir / "index.json"
        original = index_path.read_bytes() if index_path.is_file() else None
        existing = set(base_dir.glob("index.json.corrupt-*")) if base_dir.is_dir() else set()
        corrupt = b'{"version": 1, "files": ['
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            index_path.write_bytes(corrupt)
            for _ in range(3):
                status, payload, _ = _http_json(
                    self.base, "GET", "/api/files", token=self.token, content_type="",
                )
                self.assertEqual(status, 500, payload)
                status, payload, _ = _http_json(
                    self.base, "GET", "/api/files/audio?id=file-" + "0" * 16,
                    token=self.token, content_type="",
                )
                self.assertEqual(status, 500, payload)
            backups = [path for path in base_dir.glob("index.json.corrupt-*") if path not in existing]
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), corrupt)
            self.assertEqual(index_path.read_bytes(), corrupt)
        finally:
            if original is None:
                try:
                    index_path.unlink()
                except OSError:
                    pass
            else:
                index_path.write_bytes(original)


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


class StartupActivationTests(unittest.TestCase):
    MODEL_ID = "piper-de-kerstin-medium"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patches = _isolated_voice_patches(self.root)
        self._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _FakeEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _FakeEngine(model)),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        _FakeEngine.load_started = threading.Event()
        _FakeEngine.load_gate = None
        _FakeEngine.chunk_count = 4
        _FakeEngine.delay = 0.0
        _FakeEngine.synthesize_calls = 0

    def _install_patch(self, *installed_ids: str):
        original = ModelManager.status
        wanted = set(installed_ids)

        def fake_status(manager, model_id: str) -> dict:
            result = dict(original(manager, model_id))
            if model_id in wanted:
                result.update(installed=True, have=result["total"],
                              complete_files=result["file_count"], part_files=0)
            return result

        return mock.patch.object(ModelManager, "status", fake_status)

    def test_fresh_start_without_saved_choice_stays_inactive(self) -> None:
        with self._install_patch(self.MODEL_ID), \
                mock.patch("core.playback.PlaybackController.preload") as preload:
            service = AppService()
            self.addCleanup(service.shutdown)
            snap = service.snapshot()
        self.assertIsNone(snap["active_model"])
        self.assertIsNone(snap["loaded_model"])
        self.assertIsNone(service.active_model_id)
        self.assertIsNone(service.playback.loaded_model_id())
        self.assertIsNone(service.settings.get("active_model"))
        preload.assert_not_called()
        self.assertFalse(_FakeEngine.load_started.is_set())

    def test_saved_installed_active_model_loads_only_on_speak(self) -> None:
        (self.root / "config").mkdir(parents=True, exist_ok=True)
        (self.root / "config" / "settings.json").write_text(
            json.dumps({"active_model": self.MODEL_ID}), encoding="utf-8",
        )
        with self._install_patch(self.MODEL_ID):
            with mock.patch("core.playback.PlaybackController.preload") as preload:
                service = AppService()
                self.addCleanup(service.shutdown)
                snap = service.snapshot()
            self.assertEqual(snap["active_model"], self.MODEL_ID)
            self.assertIsNone(snap["loaded_model"])
            self.assertEqual(service.settings.get("active_model"), self.MODEL_ID)
            preload.assert_not_called()
            self.assertFalse(_FakeEngine.load_started.is_set())
            service.speak("Hallo Welt.")
            deadline = time.time() + 5.0
            while time.time() < deadline and service.playback.loaded_model_id() != self.MODEL_ID:
                time.sleep(0.02)
            self.assertEqual(service.playback.loaded_model_id(), self.MODEL_ID)
            self.assertTrue(_FakeEngine.load_started.is_set())
            service.playback.stop()

    def test_other_category_is_never_active_but_download_verify_delete_work(self) -> None:
        config = self.root / "config"
        config.mkdir(parents=True, exist_ok=True)
        (config / "settings.json").write_text(
            json.dumps({"active_model": "ffmpeg-win64"}), encoding="utf-8",
        )
        with self._install_patch("ffmpeg-win64"), \
                mock.patch("core.playback.PlaybackController.preload") as preload:
            service = AppService()
            self.addCleanup(service.shutdown)
            snap = service.snapshot()
            self.assertIsNone(snap["active_model"])
            self.assertIsNone(service.active_model_id)
            self.assertIsNone(service.settings.get("active_model"))
            self.assertNotIn("ffmpeg-win64", service.playback._models)
            preload.assert_not_called()
            with self.assertRaises(ApiError) as ctx:
                service.activate_model("ffmpeg-win64")
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("nicht als aktives TTS-Modell", ctx.exception.message)
            self.assertIn("M4B", ctx.exception.message)
            self.assertIsNone(service.active_model_id)
            self.assertIsNone(service.settings.get("active_model"))

            not_installed = {"installed": False, "have": 0, "total": 10, "part_files": 0,
                             "complete_files": 0, "file_count": 1}
            installed = dict(not_installed, installed=True, have=10, complete_files=1)
            with mock.patch.object(service.manager, "status", return_value=not_installed), \
                    mock.patch.object(service.tasks, "start_download", return_value=True) as start_dl:
                self.assertEqual(service.start_download("ffmpeg-win64"), {"ok": True})
                start_dl.assert_called_once_with("ffmpeg-win64")
            service.task = None
            with mock.patch.object(service.manager, "status", return_value=installed), \
                    mock.patch.object(service.tasks, "start_verify", return_value=True) as start_verify:
                self.assertEqual(service.verify_model("ffmpeg-win64"), {"ok": True})
                start_verify.assert_called_once_with("ffmpeg-win64")
            service.task = None
            with mock.patch.object(service.manager, "status", return_value=installed), \
                    mock.patch.object(service.manager, "delete") as delete_model:
                self.assertEqual(service.delete_model("ffmpeg-win64"), {"ok": True})
                delete_model.assert_called_once_with("ffmpeg-win64")
            self.assertIn("gelöscht", service.status_message)

    def test_invalid_saved_active_model_type_starts_cleanly(self) -> None:
        config = self.root / "config"
        config.mkdir(parents=True, exist_ok=True)
        for bad in ([], {}):
            with self.subTest(bad=bad):
                (config / "settings.json").write_text(
                    json.dumps({"active_model": bad}), encoding="utf-8",
                )
                with mock.patch("core.playback.PlaybackController.preload") as preload:
                    service = AppService()
                    try:
                        snap = service.snapshot()
                    finally:
                        service.shutdown()
                self.assertIsNone(service.active_model_id)
                self.assertIsNone(service.settings.get("active_model"))
                self.assertIsNone(snap["active_model"])
                preload.assert_not_called()

    def test_snapshot_survives_invalid_saved_design_speeds(self) -> None:
        model_id = "qwen3-tts-1.7b-voicedesign-q4"
        config = self.root / "config"
        config.mkdir(parents=True, exist_ok=True)
        (config / "settings.json").write_text(
            json.dumps({"active_model": model_id}), encoding="utf-8",
        )
        designs_path = self.root / "voices" / "qwen" / "designs.json"
        designs_path.parent.mkdir(parents=True, exist_ok=True)
        designs_path.write_text(json.dumps({"designs": [
            {"id": "design-bad", "name": "Bad", "instruction": "Warm.", "speed": None, "engine": "qwen"},
            {"id": "design-text", "name": "Text", "instruction": "Warm.", "speed": "fast", "engine": "qwen"},
            {"id": "design-high", "name": "High", "instruction": "Warm.", "speed": 9.0, "engine": "qwen"},
        ]}), encoding="utf-8")
        with self._install_patch(model_id):
            service = AppService()
            try:
                snap = service.snapshot()
            finally:
                service.shutdown()
        info = snap["active_model_info"]
        self.assertIsNotNone(info)
        self.assertEqual(
            {d["id"]: d["speed"] for d in info["designs"]},
            {"design-bad": 1.0, "design-text": 1.0, "design-high": 2.0},
        )

    def test_snapshot_survives_invalid_saved_clone_speeds(self) -> None:
        model_id = "qwen3-tts-1.7b-base-q4"
        config = self.root / "config"
        config.mkdir(parents=True, exist_ok=True)
        (config / "settings.json").write_text(
            json.dumps({"active_model": model_id}), encoding="utf-8",
        )
        clone_dir = self.root / "voices" / "qwen" / "clones"
        clone_dir.mkdir(parents=True, exist_ok=True)
        (clone_dir / "ref.wav").write_bytes(b"RIFF")
        (self.root / "voices" / "qwen" / "clones.json").write_text(json.dumps({"clones": [
            {"id": "clone-bad", "name": "Bad", "ref_text": "", "speed": None,
             "file": "voices/qwen/clones/ref.wav"},
            {"id": "clone-text", "name": "Text", "ref_text": "", "speed": "fast",
             "file": "voices/qwen/clones/ref.wav"},
            {"id": "clone-high", "name": "High", "ref_text": "", "speed": 9.0,
             "file": "voices/qwen/clones/ref.wav"},
        ]}), encoding="utf-8")
        with self._install_patch(model_id):
            service = AppService()
            try:
                snap = service.snapshot()
            finally:
                service.shutdown()
        info = snap["active_model_info"]
        self.assertIsNotNone(info)
        self.assertEqual(
            {c["id"]: c["speed"] for c in info["clones"]},
            {"clone-bad": 1.0, "clone-text": 1.0, "clone-high": 2.0},
        )

    def test_download_finish_does_not_auto_activate(self) -> None:
        with self._install_patch(self.MODEL_ID), \
                mock.patch("core.playback.PlaybackController.preload") as preload:
            service = AppService()
            self.addCleanup(service.shutdown)
            self.assertIsNone(service.active_model_id)
            service._on_download_finished(self.MODEL_ID)
            snap = service.snapshot()
            self.assertIsNone(snap["task"])
            self.assertIn("installiert", snap["status_message"])
        self.assertIsNone(service.active_model_id)
        self.assertIsNone(snap["active_model"])
        self.assertIsNone(snap["loaded_model"])
        self.assertIsNone(service.settings.get("active_model"))
        preload.assert_not_called()
        self.assertFalse(_FakeEngine.load_started.is_set())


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

    def test_preload_failure_restores_state_and_allows_followup_actions(self) -> None:
        cache_patch = mock.patch("core.chapter_store.CACHE_DIR", Path(self._tmp.name) / "cache")
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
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
        original_preload = service.playback.preload

        def full_queue_preload(model_id):
            raise ValueError("Die Warteschlange ist voll. Bitte warten, bis laufende Aufträge beendet sind.")

        service.playback.preload = full_queue_preload
        with self.assertRaises(ApiError) as ctx:
            service.activate_model(self.MODEL_B)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("Warteschlange", ctx.exception.message)
        self.assertEqual(service.state, "idle")
        self.assertEqual(service.active_model_id, self.MODEL_A)
        self.assertIsNone(service._active_job)
        self.assertIsNone(service._activation_previous)
        self.assertFalse(service._loading_for_speak)
        self.assertFalse(service._loading_for_prepare)
        self.assertEqual(service.settings.get("active_model"), self.MODEL_A)
        self.assertEqual(settings_mod.Settings().get("active_model"), self.MODEL_A)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["active_model"], self.MODEL_A)
        self.assertIn("Warteschlange", snap["error"])
        self.assertIn("Warteschlange", snap["status_message"])

        service.playback.preload = original_preload
        with self.assertRaises(ApiError) as stop_ctx:
            service.stop_playback()
        self.assertEqual(stop_ctx.exception.status, 409)
        self.assertEqual(service.activate_model(self.MODEL_A), {"ok": True, "active_model": self.MODEL_A})
        deadline = time.time() + 5.0
        while time.time() < deadline and not (
            service.state == "idle" and service.playback.loaded_model_id() == self.MODEL_A
        ):
            time.sleep(0.02)
        self.assertEqual(service.state, "idle")
        self.assertEqual(service.playback.loaded_model_id(), self.MODEL_A)

        service.speak("Hallo Welt.")
        deadline = time.time() + 5.0
        while time.time() < deadline and service.state != "playing":
            time.sleep(0.02)
        self.assertEqual(service.state, "playing")
        service.stop_playback()
        deadline = time.time() + 5.0
        while time.time() < deadline and service.state != "idle":
            time.sleep(0.02)
        self.assertEqual(service.state, "idle")

        owner = secrets.token_hex(16)
        prepared = service.prepare(owner, "Hallo Welt.")
        self.assertTrue(prepared["ok"])
        deadline = time.time() + 5.0
        while time.time() < deadline and service.state != "idle":
            time.sleep(0.02)
        self.assertEqual(service.state, "idle")
        chapters = service.list_chapters(owner)["chapters"]
        chapter = next(c for c in chapters if c["chapter_id"] == prepared["chapter_id"])
        self.assertEqual(chapter["state"], "ready")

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

        with self.assertLogs(level="WARNING") as logs:
            service.activate_model(self.MODEL_B)
            deadline = time.time() + 5.0
            while time.time() < deadline and not (service.state == "idle" and service.error_message):
                time.sleep(0.02)

        self.assertEqual(service.state, "idle")
        self.assertEqual(service.active_model_id, self.MODEL_A)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["active_model"], self.MODEL_A)
        self.assertEqual(snap["error"], "Modell konnte nicht geladen werden.")
        self.assertNotIn("Testfehler beim Laden", json.dumps(snap))
        self.assertNotIn("Testfehler beim Laden", "\n".join(logs.output))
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

        def fake_unload(wait=False):
            self.service.playback._loaded_model_id = None
            return True

        self.service.playback.unload = mock.Mock(side_effect=fake_unload)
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

    def test_repair_reservation_blocks_speak_and_second_start_during_unload_wait(self) -> None:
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
        time.sleep(0.1)
        with self.assertRaises(ApiError) as speak_error:
            self.service.speak("Hallo während der Reparatur.")
        self.assertEqual(speak_error.exception.status, 409)
        with self.assertRaises(ApiError) as start_error:
            self.service.start_download(self.MODEL_ID, repair=True)
        self.assertEqual(start_error.exception.status, 409)
        with self.assertRaises(ApiError) as verify_error:
            self.service.verify_model(self.MODEL_ID)
        self.assertEqual(verify_error.exception.status, 409)
        self.service.tasks.start_download.assert_not_called()
        gate.set()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [{"ok": True}])
        self.assertIsNone(self.service.playback.loaded_model_id())
        self.service.tasks.start_download.assert_called_once_with(self.MODEL_ID)
        self.assertIsNone(self.service._model_reservation)
        snap = self.service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["task"]["kind"], "download")
        self.assertEqual(snap["task"]["model_id"], self.MODEL_ID)

    def test_repair_retries_unload_if_model_reloaded_during_wait(self) -> None:
        self.service.playback._loaded_model_id = self.MODEL_ID
        calls: list[bool] = []

        def flaky_unload(wait=False):
            calls.append(wait)
            if len(calls) >= 2:
                self.service.playback._loaded_model_id = None
            return True

        self.service.playback.unload = flaky_unload
        self.assertEqual(self.service.start_download(self.MODEL_ID, repair=True), {"ok": True})
        self.assertEqual(calls, [True, True])
        self.assertIsNone(self.service.playback.loaded_model_id())
        self.service.tasks.start_download.assert_called_once_with(self.MODEL_ID)
        self.assertIsNone(self.service._model_reservation)

    def test_repair_fails_cleanly_when_model_stays_loaded(self) -> None:
        self.service.playback._loaded_model_id = self.MODEL_ID
        self.service.playback.unload = mock.Mock(return_value=True)
        with self.assertRaises(ApiError) as ctx:
            self.service.start_download(self.MODEL_ID, repair=True)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("geladen", ctx.exception.message)
        self.assertIsNone(self.service.task)
        self.assertIsNone(self.service._model_reservation)
        self.service.tasks.start_download.assert_not_called()
        self.assertFalse(self.service.snapshot()["task_active"])

    def test_repair_unload_exception_clears_reservation(self) -> None:
        self.service.playback._loaded_model_id = self.MODEL_ID
        self.service.playback.unload = mock.Mock(side_effect=RuntimeError("Entladen kaputt"))
        with self.assertRaises(ApiError) as ctx:
            self.service.start_download(self.MODEL_ID, repair=True)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIsNone(self.service.task)
        self.assertIsNone(self.service._model_reservation)
        self.service.tasks.start_download.assert_not_called()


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
            self.assertIn(model["category"], ("tts", "other"), model["id"])
        ffmpeg = next(m for m in snap["models"] if m["id"] == "ffmpeg-win64")
        self.assertEqual(ffmpeg["category"], "other")
        self.assertEqual(ffmpeg["languages"], [])
        self.assertFalse(any(bool(v) for v in ffmpeg["capabilities"].values()))
        self.assertEqual(snap["generation_capabilities"]["ffmpeg-win64"], {})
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

    def test_selection_saves_once_only_when_changed(self) -> None:
        service = self.service
        service.set_selection(voice_id="vivian:de", language="de")
        with mock.patch.object(service.settings, "save", wraps=service.settings.save) as save:
            service.set_selection(voice_id="vivian:de", language="de")
            save.assert_not_called()
            service.set_selection(language="en")
            self.assertEqual(save.call_count, 1)
        persisted = settings_mod.Settings()
        self.assertEqual(persisted.get("language_by_model").get(self.MODEL_ID), "en")
        self.assertEqual(persisted.selected_voice(self.MODEL_ID), "vivian:en")

    def test_snapshot_filters_voices_by_selected_language(self) -> None:
        self.service.set_selection(voice_id="vivian:de", language="de")
        snap_de = self.service.snapshot()
        self.assertEqual([v["id"] for v in snap_de["active_model_info"]["voices"]], ["vivian:de"])
        self.assertEqual(snap_de["selection"]["language"], "de")
        self.assertEqual(snap_de["selection"]["voice_id"], "vivian:de")
        self.service.set_selection(language="en")
        snap_en = self.service.snapshot()
        self.assertEqual([v["id"] for v in snap_en["active_model_info"]["voices"]], ["vivian:en"])
        self.assertEqual(snap_en["selection"]["language"], "en")
        self.assertEqual(snap_en["selection"]["voice_id"], "vivian:en")
        # Switching by voice id changes both language and visible voices.
        self.service.set_selection(voice_id="vivian:de")
        snap_back = self.service.snapshot()
        self.assertEqual(snap_back["selection"]["language"], "de")
        self.assertEqual([v["id"] for v in snap_back["active_model_info"]["voices"]], ["vivian:de"])
        self.assertEqual(
            len(snap_back["active_model_info"]["languages"]),
            len(self.service.manager.get(self.MODEL_ID)["languages"]),
        )


class _IdentityLangEngine(_FakeEngine):
    """Multiple voices per language sharing speakers, clone and design identities."""

    def list_voices(self) -> list[Voice]:
        voices: list[Voice] = []
        for lang, name in (("de", "german"), ("en", "english"), ("fr", "french")):
            for speaker in ("vivian", "ryan"):
                voices.append(Voice(
                    id=f"{speaker}:{lang}", label=speaker.title(), language=lang,
                    language_name=name, speaker=speaker,
                ))
            # Speakers intentionally collide with another voice so identity must win over speaker.
            voices.append(Voice(
                id=f"clone:abc:{lang}", label="Clone ABC", language=lang,
                language_name=name, speaker="ryan",
            ))
            voices.append(Voice(
                id=f"design:xyz:{lang}", label="Design XYZ", language=lang,
                language_name=name, speaker="vivian",
            ))
        voices.append(Voice(
            id="solo:de", label="Solo", language="de", language_name="german", speaker="solo",
        ))
        return voices


class SelectionIdentityTests(unittest.TestCase):
    MODEL_ID = "qwen3-tts-0.6b-customvoice-q8"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        self._patches += [
            mock.patch("web.service.create_engine", side_effect=lambda model: _IdentityLangEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _IdentityLangEngine(model)),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.service.active_model_id = self.MODEL_ID
        self.service.settings.set("active_model", self.MODEL_ID, save=False)

    def test_language_switch_preserves_non_first_speaker(self) -> None:
        self.service.set_selection(voice_id="ryan:de", language="de")
        # The snapshot only exposes the current language's voices; other languages (and speakers)
        # are still available server-side for the identity-preserving switch.
        snap_de = self.service.snapshot()
        de_ids = [v["id"] for v in snap_de["active_model_info"]["voices"]]
        self.assertIn("ryan:de", de_ids)
        self.assertTrue(all(v["language"] == "de" for v in snap_de["active_model_info"]["voices"]))
        result = self.service.set_selection(language="en")
        self.assertEqual(result["selection"]["language"], "en")
        self.assertEqual(result["selection"]["voice_id"], "ryan:en")
        snap_en = self.service.snapshot()
        self.assertEqual(snap_en["selection"]["voice_id"], "ryan:en")
        self.assertTrue(all(v["language"] == "en" for v in snap_en["active_model_info"]["voices"]))

    def test_language_switch_preserves_clone_identity(self) -> None:
        self.service.set_selection(voice_id="clone:abc:de", language="de")
        result = self.service.set_selection(language="en")
        self.assertEqual(result["selection"]["voice_id"], "clone:abc:en")
        result = self.service.set_selection(language="fr")
        self.assertEqual(result["selection"]["voice_id"], "clone:abc:fr")

    def test_language_switch_preserves_design_identity(self) -> None:
        self.service.set_selection(voice_id="design:xyz:de", language="de")
        result = self.service.set_selection(language="fr")
        self.assertEqual(result["selection"]["voice_id"], "design:xyz:fr")

    def test_explicit_voice_id_still_wins(self) -> None:
        self.service.set_selection(voice_id="ryan:de", language="de")
        result = self.service.set_selection(voice_id="vivian:fr")
        self.assertEqual(result["selection"]["language"], "fr")
        self.assertEqual(result["selection"]["voice_id"], "vivian:fr")

    def test_language_switch_falls_back_to_first_voice_without_match(self) -> None:
        self.service.set_selection(voice_id="solo:de", language="de")
        result = self.service.set_selection(language="en")
        self.assertEqual(result["selection"]["voice_id"], "vivian:en")

    def test_language_switch_still_rejects_invalid_language(self) -> None:
        self.service.set_selection(voice_id="ryan:de", language="de")
        with self.assertRaises(ApiError) as ctx:
            self.service.set_selection(language="xx")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("Sprache", ctx.exception.message)
        self.assertEqual(self.service.snapshot()["selection"]["voice_id"], "ryan:de")


class _HardeningEngine(_FakeEngine):
    load_started: dict[int, threading.Event] = {}
    load_gates: dict[int, threading.Event] = {}
    load_calls: list[str] = []
    load_fail: str | None = None
    synth_started: dict[int, threading.Event] = {}
    synth_gates: dict[int, threading.Event] = {}
    synth_calls: list[dict] = []
    synth_fail_at: dict[int, str] = {}

    @classmethod
    def reset(cls) -> None:
        cls.load_started = {}
        cls.load_gates = {}
        cls.load_calls = []
        cls.load_fail = None
        cls.synth_started = {}
        cls.synth_gates = {}
        cls.synth_calls = []
        cls.synth_fail_at = {}

    def list_voices(self) -> list[Voice]:
        mid = self.model["id"]
        return [Voice(id=f"{mid}:de", label="Fake DE", language="de", language_name="german")]

    def load(self, root, cancel=None) -> None:
        cls = type(self)
        idx = len(cls.load_calls)
        cls.load_calls.append(self.model["id"])
        event = threading.Event()
        event.set()
        cls.load_started[idx] = event
        gate = cls.load_gates.get(idx)
        if gate is not None:
            gate.wait(8.0)
        if cancel is not None and cancel.is_set():
            raise LoadCancelled("Modell-Laden abgebrochen: Stopp angefordert.")
        if cls.load_fail:
            raise RuntimeError(cls.load_fail)

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event, instruct: str = "",
                          generation=None):
        cls = type(self)
        idx = len(cls.synth_calls)
        cls.synth_calls.append({"text": text, "voice": voice.id})
        event = threading.Event()
        event.set()
        cls.synth_started[idx] = event
        gate = cls.synth_gates.get(idx)
        if gate is not None:
            gate.wait(8.0)
        if idx in cls.synth_fail_at:
            raise RuntimeError(cls.synth_fail_at[idx])
        for _ in range(cls.chunk_count):
            if cancel.is_set():
                return
            yield AudioChunk(pcm=b"\x01\x00" * 2400, sample_rate=24000)


class HardeningWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patches = _isolated_voice_patches(Path(cls._tmp.name))
        cls._patches += [
            mock.patch("core.chapter_store.CACHE_DIR", Path(cls._tmp.name) / "cache"),
            mock.patch("web.service.create_engine", side_effect=lambda model: _HardeningEngine(model)),
            mock.patch("core.playback.create_engine", side_effect=lambda model: _HardeningEngine(model)),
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
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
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
            cls.thread.join(timeout=5)
            for patch in reversed(cls._patches):
                patch.stop()
            cls._tmp.cleanup()

    def setUp(self) -> None:
        _HardeningEngine.reset()
        self.wait_for(lambda: self.service.playback.state() == "idle" and self.service.state == "idle")
        with self.service._lock:
            self.service._cancel_prepare_timer_locked()
            self.service._active_job = None
            self.service._loading_for_speak = False
            self.service._loading_for_prepare = False
            self.service.state = "idle"
        self.service.playback.unload()
        self.wait_for(lambda: self.service.playback.loaded_model_id() is None)
        self.service.set_settings(volume=0.8, speed=1.0)
        self.service.error_message = ""
        self.service.status_message = "Bereit."
        self.service.active_model_id = self.model_id
        self.service.settings.set("active_model", self.model_id, save=False)
        self.service.PREPARE_ORPHAN_SECONDS = 300.0

    def wait_for(self, predicate, timeout: float = 6.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Bedingung nicht innerhalb des Timeouts erfüllt")

    def post(self, path: str, body: dict | None = None, session: str | None = None):
        return _http_json(self.base, "POST", path, body or {}, token=self.token,
                          origin=self.base, session=session)

    def get(self, path: str, session: str | None = None):
        return _http_json(self.base, "GET", path, token=self.token, content_type="", session=session)

    def state(self) -> dict:
        status, payload, _ = self.get("/api/state")
        self.assertEqual(status, 200, payload)
        return payload

    def finish_audio(self, utterance_id: str, session: str | None = None, timeout: float = 6.0) -> None:
        seq = 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload, _ = self.get(
                f"/api/audio/next?utterance={utterance_id}&after={seq}&timeout=1", session=session,
            )
            self.assertEqual(status, 200, payload)
            if payload.get("pending"):
                continue
            if payload.get("done"):
                status, finished, _ = self.post(
                    "/api/audio/finished", {"utterance_id": utterance_id}, session=session,
                )
                self.assertEqual(status, 200, finished)
                return
            seq = int(payload["seq"])
        self.fail("Audio wurde nicht rechtzeitig fertig")

    def _chapter_state(self, owner: str, chapter_id: str) -> str | None:
        for item in self.service.playback.chapters.list(owner):
            if item.get("chapter_id") == chapter_id:
                return item.get("state")
        return None

    # -- finding 7 -----------------------------------------------------------
    def test_prepare_releases_only_after_worker_idle(self) -> None:
        owner = secrets.token_hex(16)
        gate1, gate2 = threading.Event(), threading.Event()
        self.addCleanup(gate1.set)
        self.addCleanup(gate2.set)
        _HardeningEngine.load_gates = {0: gate1, 1: gate2}
        rid = secrets.token_hex(16)
        status, prep, _ = self.post(
            "/api/prepare", {"text": "Hallo Welt. Zweiter Satz.", "request_id": rid}, session=owner,
        )
        self.assertEqual(status, 200, prep)
        chapter_id = prep["chapter_id"]
        self.wait_for(lambda: 0 in _HardeningEngine.load_started)
        status, cancelled, _ = self.post("/api/stop", {"request_id": rid}, session=owner)
        self.assertEqual(status, 200, cancelled)
        self.assertTrue(cancelled["accepted"])
        # Not released early: the worker is still unwinding the cancelled load.
        snap = self.state()
        self.assertEqual(snap["state"], "loading")
        self.assertFalse(snap["can_stop"])
        status, blocked, _ = self.post(
            "/api/speak", {"text": "Neuer Text.", "request_id": secrets.token_hex(16)}, session=owner,
        )
        self.assertEqual(status, 409, blocked)
        gate1.set()
        self.wait_for(lambda: self.service.state == "idle")
        snap = self.state()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["status_message"], "Kapitelvorbereitung abgebrochen.")
        self.assertEqual(self._chapter_state(owner, chapter_id), "cancelled")

        speak_rid = secrets.token_hex(16)
        status, spoken, _ = self.post(
            "/api/speak", {"text": "Neuer Text.", "request_id": speak_rid}, session=owner,
        )
        self.assertEqual(status, 200, spoken)
        self.wait_for(lambda: 1 in _HardeningEngine.load_started)
        snap = self.state()
        self.assertEqual(snap["state"], "loading")
        self.assertTrue(snap["can_stop"])
        status, stopped, _ = self.post("/api/stop", {"request_id": speak_rid}, session=owner)
        self.assertEqual(status, 200, stopped)
        self.assertTrue(stopped["accepted"])
        gate2.set()
        self.wait_for(lambda: self.service.state == "idle")

    def test_prepare_final_status_success_failure_and_private_error(self) -> None:
        owner = secrets.token_hex(16)
        status, spoken, _ = self.post("/api/speak", {"text": "Warm up."})
        self.assertEqual(status, 200, spoken)
        self.wait_for(lambda: self.service.state == "playing")
        self.finish_audio(spoken["utterance_id"])
        self.wait_for(lambda: self.service.state == "idle")

        status, prep, _ = self.post("/api/prepare", {"text": "Hallo Welt. Zweiter Satz."}, session=owner)
        self.assertEqual(status, 200, prep)
        self.wait_for(lambda: self.service.state == "idle" and self.service.playback.state() == "idle")
        snap = self.state()
        self.assertEqual(snap["status_message"], "Kapitelvorbereitung beendet.")
        self.assertEqual(snap["error"], "")
        self.assertEqual(self._chapter_state(owner, prep["chapter_id"]), "ready")

        private = "PRIVATE-SYNTH-TOKEN-4711"
        _HardeningEngine.synth_fail_at = {len(_HardeningEngine.synth_calls): private}
        with self.assertLogs(level="ERROR") as logs:
            status, failed, _ = self.post("/api/prepare", {"text": "Fehlerfall. Zweiter Satz."}, session=owner)
            self.assertEqual(status, 200, failed)
            self.wait_for(lambda: self.service.state == "idle" and self.service.playback.state() == "idle")
        snap = self.state()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["status_message"], "Kapitelvorbereitung fehlgeschlagen.")
        self.assertEqual(snap["error"], "Kapitelvorbereitung fehlgeschlagen.")
        self.assertNotIn(private, json.dumps(snap))
        self.assertNotIn(private, "\n".join(logs.output))
        self.assertEqual(self._chapter_state(owner, failed["chapter_id"]), "failed")
        status, chapters, _ = self.get("/api/chapters", session=owner)
        self.assertEqual(status, 200, chapters)
        failed_item = next(c for c in chapters["chapters"] if c["chapter_id"] == failed["chapter_id"])
        self.assertIn(private, failed_item["error"])

    # -- finding 10 ----------------------------------------------------------
    def test_private_playback_error_not_in_logs_or_shared_snapshot(self) -> None:
        private = "PRIVATE-PLAYBACK-TOKEN-815"
        _HardeningEngine.synth_fail_at = {0: private}
        with self.assertLogs(level="ERROR") as logs:
            status, spoken, _ = self.post("/api/speak", {"text": "Hallo Welt."})
            self.assertEqual(status, 200, spoken)
            self.wait_for(lambda: self.service.state == "idle" and self.service.error_message)
        snap = self.state()
        self.assertEqual(snap["error"], "Wiedergabe fehlgeschlagen.")
        self.assertEqual(snap["status_message"], "Wiedergabe fehlgeschlagen.")
        self.assertNotIn(private, json.dumps(snap))
        self.assertNotIn(private, "\n".join(logs.output))

    # -- finding 8 -----------------------------------------------------------
    def test_settings_validation_is_atomic_and_strict(self) -> None:
        expected = {"volume": 0.8, "speed": 1.0, "temperature_limit": 87.0, "thermal_monitoring": True}
        for body in (
            {"speed": True, "volume": False},
            {"volume": "laut", "speed": 1.5},
            {"volume": 0.5, "speed": "schnell"},
            {"volume": None, "speed": "nan"},
            {"thermal_monitoring": "false", "volume": 0.3},
            {"thermal_monitoring": 0, "speed": 1.4},
            {"thermal_monitoring": 1, "temperature_limit": 75},
            {"thermal_monitoring": None, "volume": 0.3},
        ):
            status, payload, _ = self.post("/api/settings", body)
            self.assertEqual(status, 400, (body, payload))
            self.assertEqual(self.state()["settings"], expected)
        raw = b'{"speed": NaN, "volume": 0.5}'
        status, payload, _ = _http_json(
            self.base, "POST", "/api/settings", None, token=self.token, origin=self.base,
            raw_body=raw, content_type="application/json",
        )
        self.assertEqual(status, 400, payload)
        self.assertEqual(self.state()["settings"], expected)
        status, payload, _ = self.post("/api/speak", {"text": "Hallo.", "speed": 1.5, "volume": "laut"})
        self.assertEqual(status, 400, payload)
        self.assertEqual(self.state()["state"], "idle")
        self.assertEqual(self.state()["settings"], expected)
        self.assertAlmostEqual(self.service.playback.current_speed(), 1.0)
        status, payload, _ = self.post("/api/settings", {"volume": 0.4, "speed": 1.25})
        self.assertEqual(status, 200, payload)
        self.assertAlmostEqual(payload["settings"]["volume"], 0.4)
        self.assertAlmostEqual(payload["settings"]["speed"], 1.25)

    # -- finding 9 -----------------------------------------------------------
    def test_failed_reload_of_active_model_keeps_selection(self) -> None:
        private = "PRIVATE-LOAD-TOKEN-911"
        self.assertIsNone(self.service.playback.loaded_model_id())
        _HardeningEngine.load_fail = private
        with self.assertLogs(level="WARNING") as logs:
            status, payload, _ = self.post("/api/models/activate", {"model_id": self.model_id})
            self.assertEqual(status, 200, payload)
            self.wait_for(lambda: self.service.state == "idle" and self.service.error_message)
        snap = self.state()
        self.assertEqual(snap["active_model"], self.model_id)
        self.assertIsNone(snap["loaded_model"])
        self.assertEqual(snap["error"], "Modell konnte nicht geladen werden.")
        self.assertNotIn(private, json.dumps(snap))
        self.assertNotIn(private, "\n".join(logs.output))
        self.assertEqual(self.service.settings.get("active_model"), self.model_id)
        _HardeningEngine.load_fail = None
        status, payload, _ = self.post("/api/models/activate", {"model_id": self.model_id})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self.state()["loaded_model"], self.model_id)

    def test_missing_nvidia_gpu_activation_reports_clear_static_hint(self) -> None:
        from core.hardware import NVIDIA_REQUIRED_MESSAGE

        self.assertIsNone(self.service.playback.loaded_model_id())
        _HardeningEngine.load_fail = NVIDIA_REQUIRED_MESSAGE
        with self.assertLogs(level="WARNING"):
            status, payload, _ = self.post("/api/models/activate", {"model_id": self.model_id})
            self.assertEqual(status, 200, payload)
            self.wait_for(lambda: self.service.state == "idle" and self.service.error_message)
        snap = self.state()
        self.assertEqual(snap["active_model"], self.model_id)
        self.assertIsNone(snap["loaded_model"])
        self.assertEqual(snap["error"], NVIDIA_REQUIRED_MESSAGE)
        self.assertEqual(snap["status_message"], NVIDIA_REQUIRED_MESSAGE)
        self.assertIn("NVIDIA", snap["error"])
        self.assertIn("Piper", snap["error"])
        _HardeningEngine.load_fail = None
        status, payload, _ = self.post("/api/models/activate", {"model_id": self.model_id})
        self.assertEqual(status, 200, payload)
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self.state()["loaded_model"], self.model_id)

    # -- 12 / 13: request_id, scoped stop, orphan lease ----------------------
    def test_request_id_validation_and_scoped_stop_speak(self) -> None:
        owner, other = secrets.token_hex(16), secrets.token_hex(16)
        bad_requests = [
            ("/api/speak", {"text": "Hallo.", "request_id": "kurz"}, owner),
            ("/api/speak", {"text": "Hallo.", "request_id": secrets.token_hex(16)}, None),
            ("/api/prepare", {"text": "Hallo.", "request_id": "x"}, owner),
        ]
        for path, body, session in bad_requests:
            status, payload, _ = self.post(path, body, session=session)
            self.assertEqual(status, 400, (path, body, payload))

        gate = threading.Event()
        self.addCleanup(gate.set)
        _HardeningEngine.load_gates = {0: gate}
        rid = secrets.token_hex(16)
        status, spoken, _ = self.post(
            "/api/speak", {"text": "Hallo Welt.", "request_id": rid}, session=owner,
        )
        self.assertEqual(status, 200, spoken)
        self.wait_for(lambda: 0 in _HardeningEngine.load_started)
        for body, session in (
            ({"request_id": secrets.token_hex(16)}, owner),
            ({"request_id": rid}, other),
            ({"request_id": rid}, None),
            ({"request_id": "falsch"}, owner),
        ):
            status, payload, _ = self.post("/api/stop", body, session=session)
            if session is None or body["request_id"] == "falsch":
                self.assertEqual(status, 400, (body, session, payload))
            else:
                self.assertEqual(status, 200, (body, session, payload))
                self.assertFalse(payload["accepted"])
            self.assertEqual(self.service.state, "loading")
        status, stopped, _ = self.post("/api/stop", {"request_id": rid}, session=owner)
        self.assertEqual(status, 200, stopped)
        self.assertTrue(stopped["accepted"])
        gate.set()
        self.wait_for(lambda: self.service.state == "idle")
        status, stale, _ = self.post("/api/stop", {"request_id": rid}, session=owner)
        self.assertEqual(status, 200, stale)
        self.assertFalse(stale["accepted"])

        # Legacy manual /stop without request_id remains global-compatible.
        _HardeningEngine.reset()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        _HardeningEngine.load_gates = {0: gate2}
        status, legacy, _ = self.post("/api/speak", {"text": "Legacy."})
        self.assertEqual(status, 200, legacy)
        self.wait_for(lambda: 0 in _HardeningEngine.load_started)
        status, stopped, _ = self.post("/api/stop", {})
        self.assertEqual(status, 200, stopped)
        self.assertTrue(stopped["accepted"])
        gate2.set()
        self.wait_for(lambda: self.service.state == "idle")

    def test_scoped_stop_prepare_orphan_lease_and_legacy_independence(self) -> None:
        owner, other = secrets.token_hex(16), secrets.token_hex(16)
        self.service.PREPARE_ORPHAN_SECONDS = 0.5
        # Life sign from the same session keeps a browser prepare alive.
        gate = threading.Event()
        self.addCleanup(gate.set)
        _HardeningEngine.synth_gates = {0: gate}
        rid_keep = secrets.token_hex(16)
        status, prep, _ = self.post(
            "/api/prepare", {"text": "Kapitel. Zweiter Satz.", "request_id": rid_keep}, session=owner,
        )
        self.assertEqual(status, 200, prep)
        cid_keep = prep["chapter_id"]
        self.wait_for(lambda: 0 in _HardeningEngine.synth_started)
        time.sleep(0.3)
        status, listed, _ = self.get("/api/chapters", session=owner)
        self.assertEqual(status, 200, listed)
        time.sleep(0.3)
        self.assertEqual(self._chapter_state(owner, cid_keep), "rendering")
        # Stop the renewal; the lease now expires and cancels the orphaned job.
        time.sleep(0.55)
        self.assertEqual(self._chapter_state(owner, cid_keep), "cancelled")
        self.assertEqual(self.service.state, "loading")
        gate.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self.state()["status_message"], "Kapitelvorbereitung abgebrochen.")
        self.assertIsNone(self.service._prepare_timer)

        # A foreign session does not renew the lease; an explicit scoped stop works.
        self.service.PREPARE_ORPHAN_SECONDS = 0.5
        _HardeningEngine.reset()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        _HardeningEngine.synth_gates = {0: gate2}
        rid_stop = secrets.token_hex(16)
        status, prep2, _ = self.post(
            "/api/prepare", {"text": "Kapitel Zwei.", "request_id": rid_stop}, session=owner,
        )
        self.assertEqual(status, 200, prep2)
        cid2 = prep2["chapter_id"]
        self.wait_for(lambda: 0 in _HardeningEngine.synth_started)
        status, foreign, _ = self.get("/api/chapters", session=other)
        self.assertEqual(status, 200, foreign)
        status, no_stop, _ = self.post("/api/stop", {"request_id": rid_stop}, session=other)
        self.assertEqual(status, 200, no_stop)
        self.assertFalse(no_stop["accepted"])
        self.assertEqual(self._chapter_state(owner, cid2), "rendering")
        status, manual, _ = self.post("/api/stop", {})
        self.assertEqual(status, 409, manual)
        status, stopped, _ = self.post("/api/stop", {"request_id": rid_stop}, session=owner)
        self.assertEqual(status, 200, stopped)
        self.assertTrue(stopped["accepted"])
        self.assertEqual(self._chapter_state(owner, cid2), "cancelled")
        self.assertEqual(self.service.state, "loading")
        gate2.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self.state()["status_message"], "Kapitelvorbereitung abgebrochen.")

        # Legacy prepare without request_id has no orphan lease and stays independent.
        self.service.PREPARE_ORPHAN_SECONDS = 0.2
        _HardeningEngine.reset()
        gate3 = threading.Event()
        self.addCleanup(gate3.set)
        _HardeningEngine.synth_gates = {0: gate3}
        status, legacy, _ = self.post("/api/prepare", {"text": "Legacy Kapitel."}, session=owner)
        self.assertEqual(status, 200, legacy)
        self.wait_for(lambda: 0 in _HardeningEngine.synth_started)
        time.sleep(0.4)
        self.assertEqual(self._chapter_state(owner, legacy["chapter_id"]), "rendering")
        self.assertIsNone(self.service._prepare_timer)
        gate3.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self._chapter_state(owner, legacy["chapter_id"]), "ready")
        self.assertEqual(self.state()["status_message"], "Kapitelvorbereitung beendet.")

    def test_stale_pagehide_stop_does_not_abort_new_job(self) -> None:
        owner = secrets.token_hex(16)
        old_rid = secrets.token_hex(16)
        gate1 = threading.Event()
        self.addCleanup(gate1.set)
        _HardeningEngine.synth_gates = {0: gate1}
        status, prep, _ = self.post(
            "/api/prepare", {"text": "Altes Kapitel.", "request_id": old_rid}, session=owner,
        )
        self.assertEqual(status, 200, prep)
        self.wait_for(lambda: 0 in _HardeningEngine.synth_started)
        gate1.set()
        self.wait_for(lambda: self.service.state == "idle")
        self.assertEqual(self._chapter_state(owner, prep["chapter_id"]), "ready")

        _HardeningEngine.reset()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)
        _HardeningEngine.synth_gates = {0: gate2}
        new_rid = secrets.token_hex(16)
        status, spoken, _ = self.post(
            "/api/speak", {"text": "Neuer Auftrag.", "request_id": new_rid}, session=owner,
        )
        self.assertEqual(status, 200, spoken)
        self.wait_for(lambda: 0 in _HardeningEngine.synth_started)
        self.wait_for(lambda: self.service.state == "playing")
        # Delayed pagehide from the old job must be a no-op for the new job.
        status, late, _ = self.post("/api/stop", {"request_id": old_rid}, session=owner)
        self.assertEqual(status, 200, late)
        self.assertFalse(late["accepted"])
        snap = self.state()
        self.assertEqual(snap["state"], "playing")
        self.assertTrue(snap["can_stop"])
        status, stopped, _ = self.post("/api/stop", {"request_id": new_rid}, session=owner)
        self.assertEqual(status, 200, stopped)
        self.assertTrue(stopped["accepted"])
        gate2.set()
        self.wait_for(lambda: self.service.state == "idle")

class DeleteRemnantsTests(unittest.TestCase):
    MODEL_ID = "fake-remnant-model"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.fake_model = {
            "id": self.MODEL_ID, "name": "Fake", "engine": "piper", "languages": ["de"],
            "capabilities": {}, "files": [{"path": "models/fake/a.bin", "size": 4, "sha256": "x"}],
        }
        self.deleted: list[str] = []
        self.status = {"installed": False, "have": 0, "total": 4, "complete_files": 0,
                       "part_files": 0, "file_count": 1}
        service = self.service
        service.manager.models = lambda: [self.fake_model]
        service.manager.has = lambda model_id: model_id == self.MODEL_ID
        service.manager.get = lambda model_id: self.fake_model
        service.manager.status = lambda model_id: dict(self.status)
        service.manager.total_bytes = lambda model: 4
        service.manager.delete = lambda model_id: self.deleted.append(model_id)
        service.active_model_id = None

    def test_delete_partial_remnants_allowed_but_active_model_and_empty_stay_blocked(self) -> None:
        service = self.service
        for status in (
            {"installed": False, "have": 4, "part_files": 0},
            {"installed": False, "have": 0, "part_files": 1},
            {"installed": True, "have": 4, "part_files": 0},
        ):
            self.status = {**self.status, **status}
            self.deleted.clear()
            self.assertEqual(service.delete_model(self.MODEL_ID), {"ok": True})
            self.assertEqual(self.deleted, [self.MODEL_ID])
            self.assertIn("gelöscht", service.status_message)

        self.status = {**self.status, "installed": False, "have": 0, "part_files": 0}
        self.deleted.clear()
        with self.assertRaises(ApiError) as ctx:
            service.delete_model(self.MODEL_ID)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.deleted, [])

        self.status = {**self.status, "installed": True, "have": 4}
        service.active_model_id = self.MODEL_ID
        with self.assertRaises(ApiError) as ctx:
            service.delete_model(self.MODEL_ID)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("aktive Modell", ctx.exception.message)
        self.assertEqual(self.deleted, [])

    def test_delete_loaded_inactive_model_waits_for_confirmed_unload_outside_lock(self) -> None:
        service = self.service
        self.status = {**self.status, "installed": True, "have": 4, "part_files": 0}
        service.playback._loaded_model_id = self.MODEL_ID
        events: list[tuple] = []

        def fake_unload(wait=False):
            events.append(("unload", wait))
            # Simulate the worker's on_status callback needing the service lock.
            acquired = threading.Event()

            def callback():
                with service._lock:
                    acquired.set()

            worker_callback = threading.Thread(target=callback)
            worker_callback.start()
            worker_callback.join(0.5)
            if not acquired.is_set():
                return False
            events.append(("unloaded",))
            service.playback._loaded_model_id = None
            return True

        def fake_delete(model_id):
            events.append(("delete", model_id))
            self.deleted.append(model_id)

        service.playback.unload = fake_unload
        service.manager.delete = fake_delete
        self.assertEqual(service.delete_model(self.MODEL_ID), {"ok": True})
        self.assertEqual(events, [("unload", True), ("unloaded",), ("delete", self.MODEL_ID)])
        self.assertEqual(self.deleted, [self.MODEL_ID])
        self.assertIsNone(service.playback.loaded_model_id())
        self.assertIn("gelöscht", service.status_message)

    def test_delete_aborts_when_unload_refused(self) -> None:
        service = self.service
        self.status = {**self.status, "installed": True, "have": 4, "part_files": 0}
        service.playback._loaded_model_id = self.MODEL_ID
        service.playback.unload = mock.Mock(return_value=False)
        with self.assertRaises(ApiError) as ctx:
            service.delete_model(self.MODEL_ID)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("entladen", ctx.exception.message)
        service.playback.unload.assert_called_once_with(wait=True)
        self.assertEqual(self.deleted, [])
        self.assertEqual(service.playback.loaded_model_id(), self.MODEL_ID)
        self.assertEqual(self.status["installed"], True)

    def test_delete_oserror_message_and_log_do_not_leak_private_paths(self) -> None:
        service = self.service
        self.status = {**self.status, "installed": True, "have": 4, "part_files": 0}
        private = r"C:\Users\private-user\secret\model.bin"

        def failing_delete(model_id):
            raise OSError(f"[WinError 32] Datei gesperrt: {private}")

        service.manager.delete = failing_delete
        with self.assertLogs(level="ERROR") as logs:
            with self.assertRaises(ApiError) as ctx:
                service.delete_model(self.MODEL_ID)
        self.assertEqual(ctx.exception.status, 500)
        self.assertNotIn(private, ctx.exception.message)
        self.assertNotIn("Users", ctx.exception.message)
        self.assertIn("gelöscht werden", ctx.exception.message)
        self.assertNotIn(private, "\n".join(logs.output))


class ErrorSanitizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.model_id = self.service.manager.models()[0]["id"]

    def test_sanitizer_preserves_urls_and_redacts_filesystem_paths(self) -> None:
        from core.paths import ROOT
        from web.service import _sanitize_shared_error

        message = "Download von x fehlgeschlagen: HTTP 404 beim Laden (https://huggingface.co/foo/bar)."
        self.assertEqual(_sanitize_shared_error(message), message)
        urls = "Siehe http://example.com/a/b?x=1 und https://example.org/c"
        self.assertEqual(_sanitize_shared_error(urls), urls)
        cases = [
            (r"Fehler in C:\Users\Alice\secret\file.bin.", "Fehler in <Pfad>."),
            ("Fehler in /home/alice/secret/file.bin.", "Fehler in <Pfad>."),
            (r"Fehler in \\server\share\dir\file.bin.", "Fehler in <Pfad>."),
            (f"Fehler in {ROOT}\\models\\x.bin.", "Fehler in <Pfad>."),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_sanitize_shared_error(raw), expected)
        mixed = _sanitize_shared_error(
            f"HTTP 404 (https://huggingface.co/foo/bar), Datei {ROOT}\\models\\x.bin fehlt."
        )
        self.assertIn("https://huggingface.co/foo/bar", mixed)
        self.assertIn("<Pfad>", mixed)
        self.assertNotIn(str(ROOT), mixed)

    def test_download_and_verify_errors_hide_absolute_paths_in_snapshot(self) -> None:
        from core.paths import ROOT

        private_win = r"C:\Users\Alice\RealTTS-Portable-1.4\models\secret.bin"
        private_posix = "/home/alice/RealTTS-Portable-1.4/models/secret.bin"
        root_path = f"{ROOT}\\models\\private.bin"
        os_error_text = str(OSError(28, "No space left on device", private_win))
        self.assertIn("Alice", os_error_text)
        self.service._on_download_failed(
            self.model_id,
            "Schreibfehler beim Herunterladen von secret.bin: "
            f"{os_error_text}. Möglicherweise ist der Datenträger voll oder nicht beschreibbar.",
        )
        snap = self.service.snapshot()
        for field in ("error", "status_message"):
            text = snap[field]
            self.assertIn("Download fehlgeschlagen", text)
            self.assertIn("<Pfad>", text)
            self.assertNotIn("C:\\Users", text)
            self.assertNotIn("Alice", text)
            self.assertNotIn("models\\secret", text)
            self.assertNotIn(root_path, text)
        self.service._on_download_failed(
            self.model_id, f"Downloadfehler: gesperrt unter {private_posix} und {root_path}",
        )
        snap = self.service.snapshot()
        for field in ("error", "status_message"):
            text = snap[field]
            self.assertNotIn("/home/alice", text)
            self.assertNotIn("alice", text)
            self.assertNotIn(str(ROOT), text)
            self.assertIn("<Pfad>", text)
        messages = [
            f"Datei gesperrt: {private_win}",
            f"Pfad unlesbar: {private_posix}",
            "blob.bin: OK",
        ]
        self.service._on_verify_finished(self.model_id, False, messages)
        snap = self.service.snapshot()
        self.assertFalse(snap["verify_result"]["ok"])
        joined_messages = " | ".join(snap["verify_result"]["messages"])
        self.assertIn("blob.bin: OK", joined_messages)
        self.assertIn("<Pfad>", joined_messages)
        for text in (snap["error"], snap["status_message"], joined_messages):
            self.assertNotIn("Alice", text)
            self.assertNotIn("alice", text)
            self.assertNotIn("C:\\Users", text)
            self.assertNotIn("/home/", text)
            self.assertNotIn(str(ROOT), text)


class StatusCacheProgressTests(unittest.TestCase):
    MODEL_ID = "fake-progress-model"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._patches = _isolated_voice_patches(Path(self._tmp.name))
        for patch in self._patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in reversed(self._patches)])
        self.service = AppService()
        self.addCleanup(self.service.shutdown)
        self.fake_model = {
            "id": self.MODEL_ID, "name": "Fake Progress", "engine": "piper", "languages": ["de"],
            "capabilities": {}, "files": [{"path": "models/fake/a.bin", "size": 100, "sha256": "x"}],
        }
        self.status = {
            "installed": False, "have": 0, "total": 100, "complete_files": 0,
            "part_files": 0, "file_count": 1,
        }
        self.status_calls = 0
        service = self.service
        original_status = service.manager.status

        def fake_status(model_id: str) -> dict:
            if model_id == self.MODEL_ID:
                self.status_calls += 1
                return dict(self.status)
            return original_status(model_id)

        service.manager.models = lambda: [self.fake_model]
        service.manager.has = lambda model_id: model_id == self.MODEL_ID
        service.manager.get = lambda model_id: self.fake_model
        service.manager.status = fake_status
        service.manager.total_bytes = lambda model: 100
        service.active_model_id = None

    def test_progress_keeps_status_cache_and_outcomes_invalidate_it(self) -> None:
        service = self.service
        first = service.snapshot()
        self.assertFalse(first["models"][0]["installed"])
        self.assertEqual(self.status_calls, 1)
        calls = self.status_calls
        service.task = {
            "kind": "download", "model_id": self.MODEL_ID, "done": 0, "total": 100,
            "label": "Download", "percent": 0.0,
        }
        for done in (0, 10, 50, 99):
            service._on_task_progress(self.MODEL_ID, done, 100, f"{done}%")
            snap = service.snapshot()
            self.assertEqual(snap["task"]["done"], done)
            self.assertEqual(snap["task"]["percent"], float(done))
            self.assertFalse(snap["models"][0]["installed"])
        self.assertEqual(self.status_calls, calls, "progress must not re-stat model files")

        self.status.update(installed=True, have=100, complete_files=1, part_files=0)
        service._on_download_finished(self.MODEL_ID)
        snap = service.snapshot()
        self.assertTrue(snap["models"][0]["installed"])
        self.assertEqual(snap["models"][0]["have"], 100)
        self.assertIsNone(snap["task"])
        self.assertGreater(self.status_calls, calls)

        calls = self.status_calls
        self.status.update(installed=False, have=40, complete_files=0, part_files=1)
        service.task = {
            "kind": "download", "model_id": self.MODEL_ID, "done": 40, "total": 100,
            "label": "Download", "percent": 40.0,
        }
        service._on_download_failed(self.MODEL_ID, "kaputt")
        snap = service.snapshot()
        self.assertEqual(snap["models"][0]["have"], 40)
        self.assertEqual(snap["models"][0]["part_files"], 1)
        self.assertFalse(snap["models"][0]["installed"])
        self.assertGreater(self.status_calls, calls)

        calls = self.status_calls
        self.status.update(have=70, part_files=1)
        service.task = {
            "kind": "download", "model_id": self.MODEL_ID, "done": 70, "total": 100,
            "label": "Download", "percent": 70.0,
        }
        service._on_download_cancelled(self.MODEL_ID)
        snap = service.snapshot()
        self.assertEqual(snap["models"][0]["have"], 70)
        self.assertGreater(self.status_calls, calls)

    def test_download_task_publishes_hashing_label_before_work_completes(self) -> None:
        service = self.service
        gate = threading.Event()
        self.addCleanup(gate.set)

        def fake_download(model_id, progress=None, cancel=None):
            progress(0, 100, "Prüfsumme vorhandener Dateien prüfen …")
            gate.wait(5.0)

        service.manager.download = fake_download
        self.assertEqual(service.start_download(self.MODEL_ID), {"ok": True})
        deadline = time.time() + 4.0
        while time.time() < deadline:
            snap = service.snapshot()
            if snap["task"] and "Prüfsumme" in snap["task"]["label"]:
                break
            time.sleep(0.01)
        snap = service.snapshot()
        self.assertTrue(snap["task_active"])
        self.assertEqual(snap["task"]["kind"], "download")
        self.assertEqual(snap["task"]["label"], "Prüfsumme vorhandener Dateien prüfen …")
        self.assertEqual(snap["task"]["done"], 0)
        self.assertEqual(snap["task"]["total"], 100)
        gate.set()
        deadline = time.time() + 4.0
        while time.time() < deadline and service.snapshot()["task"] is not None:
            time.sleep(0.01)
        self.assertIsNone(service.snapshot()["task"])


class OmniVoiceVoiceFilterTests(unittest.TestCase):
    MODEL_ID = "omnivoice-q8"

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

    def test_snapshot_filters_omnivoice_voices_by_language_and_keeps_designs(self) -> None:
        snap = self.service.snapshot()
        info = snap["active_model_info"]
        self.assertEqual(snap["selection"]["language"], "de")
        self.assertEqual(len(info["voices"]), 6)
        self.assertTrue(all(v["language"] == "de" for v in info["voices"]))
        self.assertIn(snap["selection"]["voice_id"], [v["id"] for v in info["voices"]])
        self.assertEqual(len(info["languages"]), 20)

        result = self.service.set_selection(language="en")
        self.assertEqual(result["selection"]["language"], "en")
        snap_en = self.service.snapshot()
        info_en = snap_en["active_model_info"]
        self.assertEqual(len(info_en["voices"]), 6)
        self.assertTrue(all(v["language"] == "en" for v in info_en["voices"]))
        self.assertIn(snap_en["selection"]["voice_id"], [v["id"] for v in info_en["voices"]])
        with self.assertRaises(ApiError) as bad_lang:
            self.service.set_selection(language="xx")
        self.assertEqual(bad_lang.exception.status, 400)
        with self.assertRaises(ApiError) as bad_voice:
            self.service.set_selection(voice_id="preset:narrator_female:xx")
        self.assertEqual(bad_voice.exception.status, 400)

        saved = self.service.save_design("Testdesign", "warm, ruhig")
        design_id = saved["design"]["id"]
        snap_design = self.service.snapshot()
        info_design = snap_design["active_model_info"]
        self.assertEqual([d["id"] for d in info_design["designs"]], [design_id])
        voice_ids = [v["id"] for v in info_design["voices"]]
        self.assertIn(f"design:{design_id}:en", voice_ids)
        self.assertNotIn(f"design:{design_id}:de", voice_ids)
        self.assertEqual(len(info_design["voices"]), 7)


class SnapshotVoiceSelectionHttpTests(unittest.TestCase):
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
        self.service.active_model_id = self.MODEL_ID
        self.service.settings.set("active_model", self.MODEL_ID, save=False)
        self.server = create_server(self.service, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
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

    def test_post_selection_switches_snapshot_voices(self) -> None:
        status, snap, _headers = _http_json(
            self.base, "GET", "/api/state", token=self.token, content_type="",
        )
        self.assertEqual(status, 200, snap)
        info = snap["active_model_info"]
        self.assertEqual([v["id"] for v in info["voices"]], ["vivian:de"])
        self.assertEqual({v["language"] for v in info["voices"]}, {"de"})
        self.assertIn(snap["selection"]["voice_id"], [v["id"] for v in info["voices"]])
        self.assertEqual(
            len(info["languages"]), len(self.service.manager.get(self.MODEL_ID)["languages"]),
        )
        status, payload, _headers = _http_json(
            self.base, "POST", "/api/selection", {"language": "en"},
            token=self.token, origin=self.base,
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["selection"]["language"], "en")
        self.assertEqual(payload["selection"]["voice_id"], "vivian:en")
        status, snap_en, _headers = _http_json(
            self.base, "GET", "/api/state", token=self.token, content_type="",
        )
        self.assertEqual(status, 200, snap_en)
        info_en = snap_en["active_model_info"]
        self.assertEqual([v["id"] for v in info_en["voices"]], ["vivian:en"])
        self.assertEqual({v["language"] for v in info_en["voices"]}, {"en"})
        self.assertEqual(snap_en["selection"]["language"], "en")
        self.assertIn(snap_en["selection"]["voice_id"], [v["id"] for v in info_en["voices"]])
        self.assertEqual(len(info_en["languages"]), len(info["languages"]))
        status, bad, _headers = _http_json(
            self.base, "POST", "/api/selection", {"language": "fr"},
            token=self.token, origin=self.base,
        )
        self.assertEqual(status, 400, bad)
        status, snap_same, _headers = _http_json(
            self.base, "GET", "/api/state", token=self.token, content_type="",
        )
        self.assertEqual([v["id"] for v in snap_same["active_model_info"]["voices"]], ["vivian:en"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
