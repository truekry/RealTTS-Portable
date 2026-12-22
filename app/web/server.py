"""Local HTTP server: static frontend + JSON API (local mode or config.yaml server-mode)."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from version import VERSION
from .service import ApiError, AppService

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 36 * 1024 * 1024  # base64 upload of up to 25 MB reference audio

_SAFE_FILENAME_RE = re.compile(r"^[0-9A-Za-z_-]{1,120}\.wav$")

_STATIC_FILES = {
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/helpers.js": ("helpers.js", "text/javascript; charset=utf-8"),
    "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

def _repair_flag(data: dict) -> bool:
    if "repair" not in data:
        return False
    value = data["repair"]
    if not isinstance(value, bool):
        raise ApiError("Ungültiger Wert für repair (true oder false erwartet).", 400)
    return value


# Routes that receive the raw X-Chapter-Session header value as an extra argument.
_OWNER_ROUTES = {
    "/api/speak", "/api/prepare", "/api/replay", "/api/stop",
    "/api/audio/finished", "/api/feedback", "/api/chapter-compatible",
    "/api/cancel-chapter", "/api/delete-chapter",
}


def _exception_type(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if name.isascii() and name.isidentifier() else "Exception"


_POST_ROUTES = {
    "/api/speak": lambda s, d, o: s.speak(
        d.get("text"), d.get("voice_id"), d.get("instruct"), d.get("speed"), d.get("volume"),
        d.get("mode"), d.get("pauses_ms"), d.get("generation"), d.get("request_id"), o,
    ),
    "/api/feedback": lambda s, d, o: s.feedback(
        d.get("utterance_id"), d.get("report_seq"), d.get("lead"), d.get("pending"),
        d.get("last_seq"), d.get("suspended"), d.get("gaps"), o,
    ),
    "/api/prepare": lambda s, d, o: s.prepare(
        o, d.get("text"), d.get("voice_id"), d.get("instruct"), d.get("speed"), d.get("volume"),
        d.get("origin"), d.get("generation"), d.get("pauses_ms"), d.get("request_id"),
    ),
    "/api/replay": lambda s, d, o: s.replay(
        o, str(d.get("chapter_id") or ""), d.get("segment_index"), d.get("speed"), d.get("pauses_ms"),
        d.get("request_id"),
    ),
    "/api/chapter-compatible": lambda s, d, o: s.chapter_compatible(
        o, d.get("chapter_id"), d.get("voice_id"),
    ),
    "/api/cancel-chapter": lambda s, d, o: s.cancel_chapter(o, str(d.get("chapter_id") or "")),
    "/api/delete-chapter": lambda s, d, o: s.delete_chapter(o, str(d.get("chapter_id") or "")),
    "/api/files/delete": lambda s, d: s.delete_file(d.get("file_id")),
    "/api/pause": lambda s, d: s.pause_playback(),
    "/api/resume": lambda s, d: s.resume_playback(),
    "/api/stop": lambda s, d, o: s.stop_playback(d.get("request_id"), o),
    "/api/settings": lambda s, d: s.set_settings(d.get("volume"), d.get("speed")),
    "/api/selection": lambda s, d: s.set_selection(d.get("voice_id"), d.get("language"), d.get("instruct")),
    "/api/audio/finished": lambda s, d, o: s.audio_finished(str(d.get("utterance_id") or ""), owner=o),
    "/api/models/download": lambda s, d: s.start_download(
        str(d.get("model_id") or ""), repair=_repair_flag(d)
    ),
    "/api/models/cancel": lambda s, d: s.cancel_download(),
    "/api/models/activate": lambda s, d: s.activate_model(str(d.get("model_id") or "")),
    "/api/models/verify": lambda s, d: s.verify_model(str(d.get("model_id") or "")),
    "/api/models/delete": lambda s, d: s.delete_model(str(d.get("model_id") or "")),
    "/api/voices/upload": lambda s, d: s.upload_clone(d.get("name"), d.get("transcript"), d.get("filename"), d.get("data")),
    "/api/voices/delete": lambda s, d: s.delete_clone(str(d.get("clone_id") or "")),
    "/api/voices/export": lambda s, d: s.export_clone(str(d.get("clone_id") or "")),
    "/api/voices/import": lambda s, d: s.import_clone(d.get("export") if isinstance(d.get("export"), dict) else d),
    "/api/voices/update": lambda s, d: s.update_clone(d.get("clone_id"), d.get("speed"), d.get("name")),
    "/api/voices/designs/add": lambda s, d: s.save_design(d.get("name"), d.get("instruction"), d.get("speed")),
    "/api/voices/designs/update": lambda s, d: s.update_design(d.get("design_id"), d.get("speed"), d.get("name")),
    "/api/voices/designs/delete": lambda s, d: s.delete_design(str(d.get("design_id") or "")),
    "/api/pronunciation/add": lambda s, d: s.add_pronunciation(
        d.get("word"), d.get("replacement"), d.get("case_sensitive") is True
    ),
    "/api/pronunciation/delete": lambda s, d: s.delete_pronunciation(str(d.get("entry_id") or "")),
    "/api/pronunciation/export": lambda s, d: s.export_pronunciation(),
    "/api/pronunciation/import": lambda s, d: s.import_pronunciation(
        d.get("export") if isinstance(d.get("export"), dict) else d
    ),
}


class AppHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second process bind a port that is already listening;
    # keep it off there so the free-port fallback in main.py works.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64

    def __init__(self, address, service: AppService, token: str, server_mode: bool = False) -> None:
        self.service = service
        self.token = token
        self.server_mode = bool(server_mode)
        super().__init__(address, RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "RealTTS-Portable"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # StreamRequestHandler.setup() applies this per connection

    # -- helpers -----------------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib API
        logging.debug("%s - %s", self.address_string(), fmt % args)

    @property
    def app(self) -> AppHTTPServer:
        return self.server  # type: ignore[return-value]

    def _send(self, status: int, body: bytes, content_type: str, *, extra: dict | None = None) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_json(self, status: int, payload: dict, *, extra: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra=extra)

    def _error(self, status: int, message: str) -> None:
        self.close_connection = True
        self._send_json(status, {"ok": False, "error": message}, extra={"Connection": "close"})
        self._discard_unread_body()

    def _discard_unread_body(self) -> None:
        """Drain an unread POST body before closing (avoids a TCP reset on Windows)."""
        if self.command != "POST" or getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if length <= 0:
            return
        try:
            self.connection.settimeout(1.0)
        except OSError:
            return
        remaining = min(length, MAX_BODY_BYTES + 1)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _token_ok(self) -> bool:
        provided = self.headers.get("X-App-Token", "")
        token = self.app.token or ""
        return bool(provided) and hmac.compare_digest(
            provided.encode("utf-8", "replace"), token.encode("utf-8", "replace")
        )

    def _host_allowed(self) -> bool:
        """Local mode only accepts loopback Host headers (DNS-rebinding protection)."""
        if self.app.server_mode:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            hostname = host[1:].split("]", 1)[0]
        else:
            hostname = host.split(":", 1)[0]
        return hostname in ("127.0.0.1", "localhost", "::1")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            origin_netloc = urlparse(origin).netloc.lower()
        except ValueError:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        return bool(origin_netloc) and origin_netloc == host

    def _read_json(self) -> dict:
        if not self._origin_ok():
            raise ApiError("Anfrage von einer fremden Herkunft wurde abgelehnt.", 403)
        if not self._token_ok():
            raise ApiError("Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.", 403)
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError("Content-Type muss application/json sein.", 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError("Ungültige Content-Length.", 400) from None
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError("Anfrage ist zu groß (maximal 36 MB).", 413)
        self._body_read = True
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError("Ungültige Anfrage (kein gültiges JSON).", 400) from None
        if not isinstance(data, dict):
            raise ApiError("Ungültige Anfrage (JSON-Objekt erwartet).", 400)
        return data

    def _require_token(self) -> None:
        if not self._token_ok():
            raise ApiError("Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.", 403)

    def _send_file_audio(self, parsed) -> None:
        query = parse_qs(parsed.query)
        file_id = (query.get("id") or [""])[0]
        download = (query.get("download") or [""])[0].strip().lower() in ("1", "true", "yes")
        filename = self.app.service.get_file_filename(file_id)
        audio_bytes = self.app.service.get_file_audio(file_id)
        if not _SAFE_FILENAME_RE.fullmatch(filename):
            filename = f"{file_id}.wav"
        disposition = "attachment" if download else "inline"
        self._send(200, audio_bytes, "audio/wav", extra={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
        })

    # -- GET -----------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if not self._host_allowed():
                self._error(403, "Dieser Host ist im lokalen Modus nicht erlaubt.")
                return
            if path in ("/", "/index.html"):
                template = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
                # In server mode the token is never embedded in the page; the user enters it
                # in the browser (or opens the tokenised URL printed on the server console).
                page_token = "" if self.app.server_mode else self.app.token
                page_mode = "server" if self.app.server_mode else "local"
                html = (template.replace("__APP_TOKEN__", page_token)
                        .replace("__APP_MODE__", page_mode)
                        .replace("__APP_VERSION__", VERSION))
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", extra={
                    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                    "X-Frame-Options": "DENY",
                })
                return
            if path in _STATIC_FILES:
                filename, content_type = _STATIC_FILES[path]
                body = (STATIC_DIR / filename).read_bytes()
                self._send(200, body, content_type)
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path == "/api/state":
                if not self._token_ok():
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                self._send_json(200, self.app.service.snapshot())
                return
            if path == "/api/audio/next":
                if not self._token_ok():
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                query = parse_qs(parsed.query)
                utterance = (query.get("utterance") or [""])[0]
                after_raw = (query.get("after") or ["0"])[0]
                timeout_raw = (query.get("timeout") or ["20"])[0]
                try:
                    after = int(after_raw)
                except ValueError:
                    raise ApiError("Ungültiger after-Wert.") from None
                try:
                    timeout = float(timeout_raw)
                except ValueError:
                    timeout = 20.0
                result = self.app.service.audio_next(
                    utterance, after, timeout, owner=self.headers.get("X-Chapter-Session"),
                )
                self._send_json(200, result)
                return
            if path == "/api/chapters":
                if not self._token_ok():
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                self._send_json(200, self.app.service.list_chapters(
                    self.headers.get("X-Chapter-Session"),
                ))
                return
            if path == "/api/files":
                self._require_token()
                self._send_json(200, self.app.service.list_files())
                return
            if path == "/api/files/audio":
                self._require_token()
                self._send_file_audio(parsed)
                return
            if path.startswith("/api/"):
                self._error(404, "Unbekannter API-Endpunkt.")
                return
            self._send(404, b"Nicht gefunden", "text/plain; charset=utf-8")
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception as exc:  # noqa: BLE001
            logging.error("Interner Serverfehler bei GET (%s)", _exception_type(exc))
            self._error(500, "Interner Serverfehler. Details stehen in logs/app.log.")

    def do_HEAD(self) -> None:  # noqa: N802
        # Reject API routes with side effects (notably /api/audio/next pops a chunk).
        # /api/state may be probed without advancing the snapshot version.
        path = urlparse(self.path).path
        if path == "/api/state":
            try:
                if not self._host_allowed():
                    self._error(403, "Dieser Host ist im lokalen Modus nicht erlaubt.")
                    return
                if not self._token_ok():
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                self._send_json(200, self.app.service.snapshot(advance_version=False))
            except ApiError as exc:
                self._error(exc.status, exc.message)
            except Exception as exc:  # noqa: BLE001
                logging.error("Interner Serverfehler bei HEAD (%s)", _exception_type(exc))
                self._error(500, "Interner Serverfehler. Details stehen in logs/app.log.")
            return
        if path == "/api" or path.startswith("/api/"):
            self._error(405, "HEAD wird für API-Endpunkte nicht unterstützt.")
            return
        self.do_GET()

    # -- POST ----------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802 - stdlib API
        path = urlparse(self.path).path
        self._body_read = False
        if not self._host_allowed():
            self._error(403, "Dieser Host ist im lokalen Modus nicht erlaubt.")
            return
        if path == "/api/shutdown":
            try:
                self._read_json()
            except ApiError as exc:
                self._error(exc.status, exc.message)
                return
            self._send_json(200, {"ok": True, "message": "RealTTS Portable wird beendet."})
            self.app.service.stop_event.set()
            return
        handler = _POST_ROUTES.get(path)
        if handler is None:
            self._error(404, "Unbekannter API-Endpunkt.")
            return
        try:
            data = self._read_json()
            if path in _OWNER_ROUTES:
                result = handler(self.app.service, data, self.headers.get("X-Chapter-Session"))
            else:
                result = handler(self.app.service, data)
            payload = {"ok": True}
            if isinstance(result, dict):
                payload.update(result)
            self._send_json(200, payload)
        except ApiError as exc:
            self._error(exc.status, exc.message)
        except Exception as exc:  # noqa: BLE001
            logging.error("Interner Serverfehler bei POST (%s)", _exception_type(exc))
            self._error(500, "Interner Serverfehler. Details stehen in logs/app.log.")


def create_server(service: AppService, host: str = "127.0.0.1", port: int = 0,
                  token: str | None = None, server_mode: bool = False) -> AppHTTPServer:
    token = token or secrets.token_urlsafe(24)
    return AppHTTPServer((host, port), service, token, server_mode=server_mode)
