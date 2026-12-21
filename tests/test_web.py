"""HTTP/API self-tests for the browser GUI (no network, no real synthesis).

Run with the portable interpreter: python tests/test_web.py
The service uses the portable folder's config/models.json and settings; test settings are restored.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from version import VERSION  # noqa: E402
from web.server import create_server  # noqa: E402
from web.service import AppService  # noqa: E402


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
        import time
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
            self.assertIn(status, (200, 409))
            if status == 200:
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
