"""Loads config/config.yaml (server mode, bind address, port, access token)."""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from .paths import ACCESS_TOKEN_FILE, CONFIG_YAML_FILE

# Same URL-safe alphabet as secrets.token_urlsafe(); keeps tokens safe in HTML
# attributes and HTTP headers (ASCII only, no quotes, spaces or control chars).
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MIN_TOKEN_LENGTH = 12

DEFAULT_YAML_TEXT = """\
# RealTTS Portable 1.5.1 - Konfiguration
#
# server-mode: false
#   Die Weboberfläche ist nur auf diesem PC erreichbar (127.0.0.1). Der Browser öffnet
#   sie automatisch; die Audioausgabe erfolgt im Browser (Client), nicht über die
#   Lautsprecher des Servers.
#
# server-mode: true
#   Die Weboberfläche wird im lokalen Netzwerk freigegeben. Andere PCs im selben Netz
#   öffnen die unten angezeigte Adresse im Browser. Die Audioausgabe erfolgt immer auf
#   dem Client-PC, der die Weboberfläche geöffnet hat. Es bleibt eine Single-User-App
#   (eine gemeinsame Wiedergabe/Steuerung; der Zugriff ist durch das Zugriffstoken
#   geschützt).
server-mode: false

# Adresse, an die im Server-Modus gebunden wird:
#   "0.0.0.0"  = alle IPv4-Netzwerkschnittstellen (Standard)
#   "127.0.0.1" = nur lokal
#   oder eine feste LAN-IP dieses PCs, z. B. "192.168.1.20"
# Im lokalen Modus (server-mode: false) wird immer 127.0.0.1 verwendet.
bind: "0.0.0.0"

# Port der Weboberfläche (0 = automatisch einen freien Port wählen).
# Im Server-Modus empfiehlt sich ein fester Port, damit die Adresse gleich bleibt.
port: 8765

# Zugriffstoken für die Weboberfläche. Leer lassen = automatisch erzeugen; das Token
# wird dann in config/access_token.txt gespeichert und bleibt über Neustarts gleich.
# Im Server-Modus muss dieses Token beim ersten Öffnen im Browser eingegeben werden
# (oder man öffnet die in der Konsole angezeigte Adresse mit ?token=...).
access-token: ""

# Browser nach dem Start automatisch öffnen (true/false).
open-browser: true
"""


@dataclass
class AppConfig:
    server_mode: bool = False
    bind: str = "0.0.0.0"
    port: int = 8765
    access_token: str = ""
    open_browser: bool = True
    path: Path | None = None


def _parse_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "ja", "on", "an"):
            return True
        if lowered in ("0", "false", "no", "nein", "off", "aus"):
            return False
    return default


def _is_valid_token(token) -> bool:
    return (
        isinstance(token, str)
        and len(token) >= _MIN_TOKEN_LENGTH
        and bool(_TOKEN_RE.fullmatch(token))
    )


def _resolve_token(configured: str, token_file: Path) -> str:
    if configured:
        if _is_valid_token(configured):
            return configured
        logging.warning(
            "Ungültiges Zugriffstoken in config.yaml (mindestens %d Zeichen, nur ASCII-Buchstaben, "
            "Ziffern, '_' und '-' erlaubt) – es wird ignoriert.",
            _MIN_TOKEN_LENGTH,
        )
    try:
        existing = token_file.read_text(encoding="utf-8").strip()
        if existing:
            if _is_valid_token(existing):
                return existing
            logging.warning(
                "Ungültiges Zugriffstoken in %s – es wird durch ein neues Token ersetzt.",
                token_file.name,
            )
    except (OSError, ValueError):
        pass
    token = secrets.token_urlsafe(24)
    try:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text(token, encoding="utf-8")
        logging.info("Neues Zugriffstoken erzeugt und gespeichert: %s", token_file)
    except OSError as exc:
        logging.warning("Zugriffstoken konnte nicht gespeichert werden (%s); es gilt nur für diese Sitzung.", exc)
    return token


def load_config(path: Path = CONFIG_YAML_FILE, token_file: Path = ACCESS_TOKEN_FILE) -> AppConfig:
    path = Path(path)
    token_file = Path(token_file)
    raw: dict = {}
    text: str | None = None
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(DEFAULT_YAML_TEXT, encoding="utf-8")
            logging.info("Standard-Konfiguration angelegt: %s", path)
        except OSError as exc:
            logging.warning("Standard-Konfiguration konnte nicht angelegt werden (%s).", exc)
    except OSError as exc:
        logging.warning("config.yaml konnte nicht gelesen werden (%s) – Standardwerte werden verwendet.", exc)
    except ValueError as exc:
        logging.warning(
            "config.yaml ist nicht UTF-8-kodiert (%s) – Standardwerte werden verwendet.", exc,
        )

    if text is not None:
        try:
            import yaml

            loaded = yaml.safe_load(text)
            if isinstance(loaded, dict):
                raw = loaded
            elif loaded is not None:
                logging.warning("config.yaml enthält kein YAML-Objekt – Standardwerte werden verwendet.")
        except Exception as exc:  # noqa: BLE001 - corrupt YAML must not prevent startup
            logging.warning("config.yaml konnte nicht geparst werden (%s) – Standardwerte werden verwendet.", exc)

    server_mode = _parse_bool(raw.get("server-mode", False), False)
    bind = str(raw.get("bind", "0.0.0.0") or "0.0.0.0").strip() or "0.0.0.0"
    port = 8765
    port_raw = raw.get("port", 8765)
    try:
        candidate = int(port_raw)
        if 0 <= candidate <= 65535:
            port = candidate
        else:
            logging.warning("Ungültiger Port in config.yaml (%r) – verwende 8765.", port_raw)
    except (TypeError, ValueError):
        logging.warning("Ungültiger Port in config.yaml (%r) – verwende 8765.", port_raw)
    open_browser = _parse_bool(raw.get("open-browser", True), True)
    raw_token = raw.get("access-token", "")
    if isinstance(raw_token, str):
        configured_token = raw_token.strip()
    else:
        configured_token = ""
        if "access-token" in raw:
            logging.warning(
                "Ungültiges Zugriffstoken in config.yaml (Zeichenkette erwartet) – es wird ignoriert."
            )
    token = _resolve_token(configured_token, token_file)
    return AppConfig(
        server_mode=server_mode,
        bind=bind,
        port=port,
        access_token=token,
        open_browser=open_browser,
        path=path,
    )
