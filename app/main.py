"""RealTTS Portable 1.1 entry point: local web server + browser GUI + client-side audio.

Run with: python_embeded\\python.exe app\\main.py
Configuration: config/config.yaml (server-mode, bind, port, access-token, open-browser).
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Offline-first and no telemetry: all caches stay inside the portable folder.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
os.environ.setdefault("HF_HUB_DISABLE_EXPERIMENTAL_WARNING", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def _setup_logging() -> None:
    from core.paths import LOG_FILE, LOGS_DIR, ensure_dirs

    ensure_dirs()
    handlers: list[logging.Handler] = [RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
    )]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _instance_lock_path(root: Path | None = None) -> Path:
    base = Path(root) if root is not None else APP_DIR.parent
    return base / "cache" / "realtts.lock"


class InstanceLock:
    """Einzelinstanz-Sperre auf eine Datei im Portable-Ordner.

    Das Betriebssystem gibt die Sperre beim Prozessende (auch bei Absturz) frei.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


def _bind_server(create_server, service, *, host: str, port: int, token: str, server_mode: bool):
    """Webserver binden. Ein belegter fester Port ist ein Fehler, kein Ausweichport."""
    try:
        return create_server(service, host=host, port=port, token=token, server_mode=server_mode)
    except OSError as exc:
        if port == 0:
            raise OSError(f"Der Webserver konnte an {host} nicht gebunden werden: {exc}") from exc
        raise OSError(
            f"Der Webserver konnte nicht an {host}:{port} gebunden werden: {exc} "
            f"Port {port} ist belegt oder nicht verfügbar. Bitte das andere Programm beenden "
            "oder in config\\config.yaml einen anderen 'port' eintragen."
        ) from exc


def _token_url(base_url: str, token: str) -> str:
    """Login-Adresse mit URL-kodiertem Token (Sonderzeichen wie &, #, ?, Leerzeichen, Umlaute)."""
    return f"{base_url}?token={urllib.parse.quote(str(token or ''), safe='')}"


def _local_host(bind_host: str) -> str:
    host = (bind_host or "").strip()
    if host in ("", "0.0.0.0", "::"):
        return "127.0.0.1"
    return host


def _lan_addresses(bind_host: str) -> list[str]:
    """Best-effort list of IPv4 addresses under which the web UI is reachable in server mode."""
    if bind_host not in ("0.0.0.0", "", "::"):
        if bind_host.startswith("127.") or bind_host in ("localhost", "::1"):
            return []
        return [bind_host]
    addresses: set[str] = set()
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            addresses.add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(str(info[4][0]))
    except OSError:
        pass
    return sorted(ip for ip in addresses if ip and not ip.startswith("127.") and ip != "0.0.0.0")


def main() -> int:
    started = time.perf_counter()
    _setup_logging()
    from version import APP_NAME, VERSION

    logging.info("%s %s startet (Python %s, %s)", APP_NAME, VERSION, sys.version.split()[0], sys.executable)

    lock = InstanceLock(_instance_lock_path())
    if not lock.acquire():
        message = (
            f"[{APP_NAME}] RealTTS Portable läuft bereits in diesem Ordner. "
            "Bitte zuerst das andere Fenster (Start.bat) schließen, bevor eine zweite Instanz gestartet wird."
        )
        logging.warning("Start abgebrochen: %s", message)
        print(f"\n{message}\n", file=sys.stderr, flush=True)
        return 1

    # Import engine modules before the server/browser starts so the first model load does not
    # stall on DLL or bytecode imports (the HTTP server runs in separate threads).
    import importlib

    for module_name in ("piper_tts", "onnxruntime", "RealtimeTTS", "qwentts_cpp"):
        try:
            importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            logging.warning("Modul %s konnte beim Start nicht vorgeladen werden", module_name, exc_info=True)

    try:
        from core.config import load_config
        from engines.piper_adapter import preload_espeak
        from web.server import create_server
        from web.service import AppService

        config = load_config()
        service = AppService()
    except Exception as exc:  # noqa: BLE001
        logging.exception("Startfehler")
        print(f"\n[{APP_NAME}] Startfehler: {exc}\nDetails stehen in logs\\app.log.", file=sys.stderr, flush=True)
        lock.release()
        return 1

    # First Piper phonemize per espeak voice costs ~0.3 s and holds the GIL; warm up known voices
    # before serving. Voice codes come from installed .onnx.json configs; otherwise the catalog
    # language code is tried (invalid ones are skipped by preload_espeak).
    try:
        import json

        from core.paths import ROOT

        espeak_codes: list[str] = []
        for model in service.manager.models():
            if model.get("engine") != "piper":
                continue
            code = ""
            for entry in model.get("files", []):
                if str(entry.get("path", "")).endswith(".onnx.json"):
                    try:
                        config_path = ROOT / entry["path"]
                        if config_path.is_file():
                            cfg = json.loads(config_path.read_text(encoding="utf-8"))
                            code = str(cfg.get("espeak", {}).get("voice", "") or "")
                    except (OSError, ValueError):
                        logging.debug("eSpeak-Konfiguration nicht lesbar: %s", entry.get("path"), exc_info=True)
            if not code and model.get("languages"):
                code = str(model["languages"][0])
            if code:
                espeak_codes.append(code)
        warmed = preload_espeak(espeak_codes)
        logging.info("eSpeak-Stimmen vorgeladen: %s", ", ".join(warmed) or "keine")
    except Exception:  # noqa: BLE001
        logging.warning("eSpeak-Vorwärmen fehlgeschlagen; erster Piper-Lauf wird etwas länger.", exc_info=True)

    server_mode = bool(config.server_mode)
    bind_host = (config.bind if server_mode else "127.0.0.1") or "127.0.0.1"
    try:
        server = _bind_server(create_server, service, host=bind_host, port=config.port,
                              token=config.access_token, server_mode=server_mode)
    except OSError as exc:
        logging.exception("Server konnte nicht gestartet werden")
        print(f"\n[{APP_NAME}] {exc}", file=sys.stderr, flush=True)
        service.shutdown()
        lock.release()
        return 1

    port = server.server_address[1]
    local_host = _local_host(bind_host) if server_mode else "127.0.0.1"
    if ":" in local_host and not local_host.startswith("["):
        local_host = f"[{local_host}]"
    local_url = f"http://{local_host}:{port}/"
    token_url = _token_url(local_url, config.access_token)
    browser_url = token_url if server_mode else local_url
    lan_urls = [_token_url(f"http://{ip}:{port}/", config.access_token) for ip in _lan_addresses(bind_host)] if server_mode else []
    threading.Thread(target=server.serve_forever, name="web-server", daemon=True).start()
    logging.info(
        "Web-Oberfläche bereit nach %.2f s: %s (Modus: %s, Bindung: %s:%s)",
        time.perf_counter() - started, local_url, "Server" if server_mode else "Lokal", bind_host, port,
    )

    print("", flush=True)
    print(f"  {APP_NAME} {VERSION}", flush=True)
    if server_mode:
        print(f"  Server-Modus aktiv (config.yaml: server-mode: true) – Bindung {bind_host}:{port}", flush=True)
        if lan_urls:
            print("  Im lokalen Netzwerk erreichbar unter:", flush=True)
            for url in lan_urls:
                print(f"    {url}", flush=True)
        else:
            print("  Keine LAN-Adresse ermittelt – nur lokaler Zugriff möglich (bind prüfen).", flush=True)
        print(f"  Lokal: {token_url}", flush=True)
        print(f"  Zugriffstoken: {config.access_token}  (auch in config\\access_token.txt)", flush=True)
        print("  Hinweis: Beim ersten Start ggf. die Windows-Firewall-Freigabe für private Netzwerke erlauben.", flush=True)
    else:
        print(f"  Oberfläche: {local_url}", flush=True)
    print("  Audio wird im Browser des Clients wiedergegeben (nicht am Server).", flush=True)
    print("  Beenden: Schaltfläche „Beenden“ in der Oberfläche oder Strg+C in diesem Fenster.", flush=True)
    print("", flush=True)

    if config.open_browser and not os.environ.get("REALTTS_NO_BROWSER"):
        try:
            webbrowser.open(browser_url)
        except Exception:  # noqa: BLE001
            logging.warning("Browser konnte nicht automatisch geöffnet werden", exc_info=True)

    try:
        while not service.stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        logging.info("Beendet durch Strg+C")
        print("", flush=True)
    finally:
        logging.info("Fahre herunter …")
        service.shutdown()
        server.shutdown()
        server.server_close()
        lock.release()
        logging.info("%s beendet.", APP_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
