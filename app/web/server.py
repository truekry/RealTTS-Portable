"""Local HTTP server: static frontend + JSON API (local mode or config.yaml server-mode)."""

from __future__ import annotations

import hmac
from html import escape as _html_escape
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from core.util import exception_type as _exception_type, is_safe_wav_filename
from version import VERSION
from .service import ApiError, AppService

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 36 * 1024 * 1024  # base64 upload of up to 25 MB reference audio

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s\"]*", re.IGNORECASE)
_STREAM_BLOCK_BYTES = 64 * 1024

_STATIC_FILES = {
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/helpers.js": ("helpers.js", "text/javascript; charset=utf-8"),
    "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
}


def _parse_range(header: str, size: int) -> tuple[int, int]:
    """Parse one HTTP byte range; raise ValueError for invalid/unsatisfiable ranges."""
    unit, sep, spec = str(header).strip().partition("=")
    if not sep or unit.strip().lower() != "bytes":
        raise ValueError("invalid range unit")
    spec = spec.strip()
    if not spec or "," in spec:
        raise ValueError("invalid range spec")
    start_raw, sep, end_raw = spec.partition("-")
    if not sep:
        raise ValueError("invalid range spec")
    start_raw = start_raw.strip()
    end_raw = end_raw.strip()
    if not start_raw and not end_raw:
        raise ValueError("empty range")
    if not start_raw:
        if not end_raw.isdigit():
            raise ValueError("invalid suffix")
        suffix = int(end_raw)
        if suffix <= 0 or size <= 0:
            raise ValueError("unsatisfiable suffix")
        return max(0, size - suffix), size - 1
    if not start_raw.isdigit() or (end_raw and not end_raw.isdigit()):
        raise ValueError("invalid bounds")
    start = int(start_raw)
    if start >= size:
        raise ValueError("unsatisfiable start")
    end = size - 1 if not end_raw else min(int(end_raw), size - 1)
    if end < start:
        raise ValueError("invalid bounds")
    return start, end


def _content_disposition(disposition: str, filename: str, fallback: str) -> str:
    """ASCII-safe header value; non-ASCII names additionally use RFC 5987 filename*."""
    if filename.isascii() and not any(c in filename for c in '"\\\r\n'):
        return f'{disposition}; filename="{filename}"'
    ascii_name = filename.encode("ascii", "replace").decode("ascii")
    for bad in ('"', "\\", "\r", "\n"):
        ascii_name = ascii_name.replace(bad, "_")
    if not ascii_name.strip("_ ."):
        return f'{disposition}; filename="{fallback}"'
    return f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


def _iter_file_range(handle, start: int, length: int, block_size: int | None = None):
    if block_size is None:
        block_size = _STREAM_BLOCK_BYTES
    block_size = max(1, int(block_size))
    handle.seek(int(start))
    remaining = max(0, int(length))
    while remaining > 0:
        chunk = handle.read(min(block_size, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        yield chunk

def _repair_flag(data: dict) -> bool:
    if "repair" not in data:
        return False
    value = data["repair"]
    if not isinstance(value, bool):
        raise ApiError("Ungültiger Wert für repair (true oder false erwartet).", 400)
    return value


def _settings_request(service, data: dict) -> dict:
    if "thermal_monitoring" in data and not isinstance(data["thermal_monitoring"], bool):
        raise ApiError("Ungültiger Wert für thermal_monitoring (true oder false erwartet).", 400)
    return service.set_settings(
        data.get("volume"), data.get("speed"), data.get("temperature_limit"),
        data.get("thermal_monitoring"),
    )


# Routes that receive the raw X-Chapter-Session header value as an extra argument.
_OWNER_ROUTES = {
    "/api/speak", "/api/prepare", "/api/stop", "/api/audio/finished",
}


_POST_ROUTES = {
    "/api/audiobook/start": lambda s, d: s.audiobook_start(d),
    "/api/audiobook/action": lambda s, d: s.audiobook_action(d),
    "/api/speak": lambda s, d, o: s.speak(
        d.get("text"), d.get("voice_id"), d.get("instruct"), d.get("speed"), d.get("volume"),
        d.get("pauses_ms"), d.get("generation"), d.get("request_id"), o,
    ),
    "/api/prepare": lambda s, d, o: s.prepare(
        o, d.get("text"), d.get("voice_id"), d.get("instruct"), d.get("speed"), d.get("volume"),
        d.get("origin"), d.get("generation"), d.get("pauses_ms"), d.get("request_id"),
    ),
    "/api/files/delete": lambda s, d: s.delete_file(d.get("file_id")),
    "/api/pause": lambda s, d: s.pause_playback(),
    "/api/resume": lambda s, d: s.resume_playback(),
    "/api/stop": lambda s, d, o: s.stop_playback(d.get("request_id"), o),
    "/api/settings": lambda s, d: _settings_request(s, d),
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
    max_connections = 64
    per_ip_max_connections = 8

    def __init__(self, address, service: AppService, token: str, server_mode: bool = False) -> None:
        self.service = service
        self.token = token
        self.server_mode = bool(server_mode)
        self._connection_slots = threading.BoundedSemaphore(max(1, int(self.max_connections)))
        self._per_ip_lock = threading.Lock()
        self._per_ip_connections: dict[str, int] = {}
        super().__init__(address, RequestHandler)

    @staticmethod
    def _client_host(client_address) -> str:
        try:
            return str(client_address[0])
        except (TypeError, IndexError):
            return ""

    def _acquire_per_ip(self, host: str) -> bool:
        with self._per_ip_lock:
            count = self._per_ip_connections.get(host, 0)
            if count >= max(1, int(self.per_ip_max_connections)):
                return False
            self._per_ip_connections[host] = count + 1
            return True

    def _release_per_ip(self, host: str) -> None:
        with self._per_ip_lock:
            count = self._per_ip_connections.get(host, 0)
            if count <= 1:
                self._per_ip_connections.pop(host, None)
            else:
                self._per_ip_connections[host] = count - 1

    @staticmethod
    def _reject_connection(request) -> None:
        try:
            # Drain queued request bytes first so closing does not reset the 503 on Windows.
            request.settimeout(0.05)
            for _ in range(4):
                if not request.recv(65536):
                    break
        except OSError:
            pass
        try:
            request.settimeout(0.5)
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
        except OSError:
            pass

    def process_request(self, request, client_address) -> None:
        host = self._client_host(client_address)
        if not self._acquire_per_ip(host):
            self._reject_connection(request)
            self.shutdown_request(request)
            return
        if not self._connection_slots.acquire(blocking=False):
            self._release_per_ip(host)
            self._reject_connection(request)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connection_slots.release()
            self._release_per_ip(host)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()
            self._release_per_ip(self._client_host(client_address))


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "RealTTS-Portable"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # StreamRequestHandler.setup() applies this per connection

    # -- helpers -----------------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib API
        message = _TOKEN_QUERY_RE.sub(r"\1***", fmt % args)
        logging.debug("%s - %s", self.address_string(), message)

    @property
    def app(self) -> AppHTTPServer:
        return self.server  # type: ignore[return-value]

    def _write_headers(self, status: int, content_length: int, content_type: str, *,
                       extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(int(content_length)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _send(self, status: int, body: bytes, content_type: str, *, extra: dict | None = None) -> None:
        try:
            self._write_headers(status, len(body), content_type, extra=extra)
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

    def _token_ok(self, fallback: str = "") -> bool:
        provided = self.headers.get("X-App-Token", "") or (fallback or "")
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

    def _authorize_post(self) -> None:
        if not self._origin_ok():
            raise ApiError("Anfrage von einer fremden Herkunft wurde abgelehnt.", 403)
        self._require_token()

    def _import_epub(self) -> dict:
        self._authorize_post()
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError("Ungültige Content-Length.", 400) from None
        if not 0 < length <= 128 * 1024 * 1024:
            raise ApiError("EPUB ist leer oder überschreitet 128 MiB.", 413)
        filename = unquote(self.headers.get("X-Filename", "Buch.epub"))
        if (not filename.lower().endswith(".epub") or len(filename) > 255
                or any(c in filename for c in "/\\:") or any(ord(c) < 32 for c in filename)):
            raise ApiError("Ungültiger EPUB-Dateiname.", 400)
        self._body_read = True
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "upload.epub"
            with path.open("wb") as stream:
                while length:
                    chunk = self.rfile.read(min(length, _STREAM_BLOCK_BYTES))
                    if not chunk:
                        raise ApiError("EPUB-Upload unvollständig.", 400)
                    stream.write(chunk)
                    length -= len(chunk)
            return self.app.service.audiobook_import(path, filename)

    def _read_json(self) -> dict:
        self._authorize_post()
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

    def _send_file_audio(self, parsed, query: dict | None = None) -> None:
        query = query if query is not None else parse_qs(parsed.query)
        file_id = (query.get("id") or [""])[0]
        download = (query.get("download") or [""])[0].strip().lower() in ("1", "true", "yes")
        info = self.app.service.get_file_info(file_id)
        path = info["path"]
        size = int(info["size_bytes"])
        filename = info["filename"]
        mime_type = info.get("mime_type") or "audio/wav"
        playable = info.get("playable", True)
        if not isinstance(filename, str) or not filename:
            filename = ""
        # WAV entries keep the strict ASCII fallback; audiobook files keep umlauts via filename*.
        if mime_type == "audio/wav" and not is_safe_wav_filename(filename):
            filename = f"{info['id']}.wav"
        attachment = download or not playable or not filename
        disposition = "attachment" if attachment else "inline"
        header_name = filename if filename else f"{info['id']}.wav"
        extra = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": _content_disposition(
                disposition, header_name, f"{info['id']}.wav",
            ),
        }
        range_header = self.headers.get("Range")
        if range_header:
            try:
                start, end = _parse_range(range_header, size)
            except ValueError:
                try:
                    self._send(416, b"", "text/plain; charset=utf-8", extra={
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes */{size}",
                    })
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            status = 206
            length = end - start + 1
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        else:
            status = 200
            start = 0
            length = size
        try:
            handle = open(path, "rb")
        except OSError:
            raise ApiError("Datei nicht gefunden.", 404) from None
        try:
            self._write_headers(status, length, mime_type, extra=extra)
            if self.command == "HEAD" or length <= 0:
                return
            try:
                for block in _iter_file_range(handle, start, length):
                    self.wfile.write(block)
            except OSError:
                pass
        except OSError:
            pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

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
                html = (template.replace("__APP_TOKEN__", _html_escape(page_token, quote=True))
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
            if path == "/api/pronunciation":
                self._require_token()
                self._send_json(200, self.app.service.list_pronunciation())
                return
            if path == "/api/files/audio":
                query = parse_qs(parsed.query)
                query_token = (query.get("token") or [""])[0]
                if not self._token_ok(query_token):
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                self._send_file_audio(parsed, query)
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
        if path == "/api/files/audio":
            try:
                if not self._host_allowed():
                    self._error(403, "Dieser Host ist im lokalen Modus nicht erlaubt.")
                    return
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                query_token = (query.get("token") or [""])[0]
                if not self._token_ok(query_token):
                    self._error(403, "Ungültiges oder fehlendes App-Token. Bitte die Seite neu laden.")
                    return
                self._send_file_audio(parsed, query)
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
        if handler is None and path != "/api/audiobook/import":
            self._error(404, "Unbekannter API-Endpunkt.")
            return
        try:
            if path == "/api/audiobook/import":
                result = self._import_epub()
            else:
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
