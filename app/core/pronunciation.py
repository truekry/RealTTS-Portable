"""Server-side pronunciation dictionary (word/phrase replacements applied before synthesis)."""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time

from . import registry
from .paths import VOICES_DIR

PRONUNCIATION_FILE = VOICES_DIR / "pronunciation.json"
MAX_WORD_CHARS = 200
MAX_REPLACEMENT_CHARS = 500

_LOCK = threading.RLock()


class PronunciationError(ValueError):
    """Validation or storage error with a user-facing German message."""


def _load_registry() -> list[dict]:
    return registry.load_entries(
        PRONUNCIATION_FILE, "entries", error_cls=PronunciationError,
        accept=lambda e: bool(e.get("id") and str(e.get("word", "")).strip()
                              and str(e.get("replacement", "")).strip()),
        label="Das Aussprache-Wörterbuch",
    )


def _save_registry(entries: list[dict]) -> None:
    registry.save_entries(PRONUNCIATION_FILE, "entries", entries)


def _validate_word(word) -> str:
    value = str(word or "").strip()
    if not value:
        raise PronunciationError("Bitte ein Wort oder eine Phrase für den Aussprache-Eintrag angeben.")
    if len(value) > MAX_WORD_CHARS:
        raise PronunciationError(
            f"Der Aussprache-Eintrag darf höchstens {MAX_WORD_CHARS} Zeichen lang sein."
        )
    return value


def _validate_replacement(replacement) -> str:
    value = str(replacement or "").strip()
    if not value:
        raise PronunciationError("Bitte angeben, wie der Eintrag ausgesprochen oder gelesen werden soll.")
    if len(value) > MAX_REPLACEMENT_CHARS:
        raise PronunciationError(
            f"Die Aussprache darf höchstens {MAX_REPLACEMENT_CHARS} Zeichen lang sein."
        )
    return value


def public_entry(entry: dict) -> dict:
    return {
        "id": entry["id"],
        "word": entry["word"],
        "replacement": entry["replacement"],
        "case_sensitive": bool(entry.get("case_sensitive", False)),
        "created": entry.get("created", ""),
    }


def list_entries() -> list[dict]:
    with _LOCK:
        return [public_entry(e) for e in _load_registry()]


def add_entry(word, replacement, case_sensitive: bool = False) -> dict:
    word_value = _validate_word(word)
    replacement_value = _validate_replacement(replacement)
    with _LOCK:
        entries = _load_registry()
        if any(str(e.get("word", "")).strip().casefold() == word_value.casefold() for e in entries):
            raise PronunciationError("Dieser Aussprache-Eintrag existiert bereits.")
        used = {e["id"] for e in entries}
        entry_id = "pron-" + secrets.token_hex(4)
        while entry_id in used:
            entry_id = "pron-" + secrets.token_hex(4)
        entry = {
            "id": entry_id,
            "word": word_value,
            "replacement": replacement_value,
            "case_sensitive": bool(case_sensitive),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        entries.append(entry)
        _save_registry(entries)
        logging.info("Aussprache-Eintrag %s (%s) gespeichert", entry_id, word_value)
        return public_entry(entry)


def delete_entry(entry_id: str) -> None:
    with _LOCK:
        entries = _load_registry()
        if not any(e.get("id") == entry_id for e in entries):
            raise PronunciationError("Dieser Aussprache-Eintrag existiert nicht (mehr).")
        _save_registry([e for e in entries if e.get("id") != entry_id])
        logging.info("Aussprache-Eintrag %s gelöscht", entry_id)


def export_data() -> dict:
    return {
        "format": "realtts-pronunciation",
        "version": 1,
        "entries": [
            {
                "word": e["word"],
                "replacement": e["replacement"],
                "case_sensitive": bool(e.get("case_sensitive", False)),
            }
            for e in list_entries()
        ],
    }


def import_data(payload) -> list[dict]:
    if not isinstance(payload, dict):
        raise PronunciationError("Ungültige Wörterbuch-Datei (JSON-Objekt erwartet).")
    if "format" in payload and str(payload.get("format")) != "realtts-pronunciation":
        raise PronunciationError("Ungültige Wörterbuch-Datei (Format „realtts-pronunciation“ erwartet).")
    try:
        version = int(payload.get("version", 1))
    except (TypeError, ValueError):
        version = 0
    if version != 1:
        raise PronunciationError("Nicht unterstützte Version der Wörterbuch-Datei.")
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list):
        raise PronunciationError("Die Wörterbuch-Datei enthält keine Eintragsliste.")
    cleaned: list[dict] = []
    seen_words: set[str] = set()
    for item in raw_entries:
        if not isinstance(item, dict):
            raise PronunciationError("Ungültiger Eintrag in der Wörterbuch-Datei.")
        word_value = _validate_word(item.get("word"))
        replacement_value = _validate_replacement(item.get("replacement"))
        folded = word_value.casefold()
        if folded in seen_words:
            raise PronunciationError(f"Doppelter Eintrag in der Wörterbuch-Datei: {word_value!r}")
        seen_words.add(folded)
        cleaned.append({
            "word": word_value,
            "replacement": replacement_value,
            "case_sensitive": bool(item.get("case_sensitive", False)),
        })
    with _LOCK:
        used = {e["id"] for e in _load_registry()}
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        entries = []
        for item in cleaned:
            entry_id = "pron-" + secrets.token_hex(4)
            while entry_id in used:
                entry_id = "pron-" + secrets.token_hex(4)
            used.add(entry_id)
            entries.append({
                "id": entry_id,
                "word": item["word"],
                "replacement": item["replacement"],
                "case_sensitive": item["case_sensitive"],
                "created": now,
            })
        _save_registry(entries)
        logging.info("Aussprache-Wörterbuch mit %d Einträgen importiert", len(entries))
        return [public_entry(e) for e in entries]


def _word_boundary_pattern(entry: dict) -> str:
    word = str(entry.get("word", "")).strip()
    body = re.escape(word)
    if not entry.get("case_sensitive", False):
        body = f"(?i:{body})"
    return r"(?<!\w)" + body + r"(?!\w)"


class _DictionaryApplier:
    def __init__(self, entries: list[dict]) -> None:
        usable = [
            e for e in entries
            if isinstance(e, dict) and str(e.get("word", "")).strip()
            and str(e.get("replacement", "")).strip()
        ]
        usable.sort(key=lambda e: len(str(e.get("word", ""))), reverse=True)
        self._replacements: list[str] = []
        parts: list[str] = []
        for index, entry in enumerate(usable):
            parts.append(f"(?P<e{index}>{_word_boundary_pattern(entry)})")
            self._replacements.append(str(entry.get("replacement", "")))
        self._pattern = re.compile("|".join(parts)) if parts else None

    def apply(self, text: str) -> str:
        if self._pattern is None or not text:
            return text

        def replace(match: re.Match[str]) -> str:
            name = match.lastgroup
            if not name:
                return match.group(0)
            return self._replacements[int(name[1:])]

        return self._pattern.sub(replace, text)


def compile_dictionary(entries: list[dict]):
    return _DictionaryApplier(entries)


def apply_dictionary(text: str, entries: list[dict]) -> str:
    return compile_dictionary(entries).apply(text)
