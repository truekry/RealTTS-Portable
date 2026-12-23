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
MAX_DICTIONARY_ENTRIES = 10000
MAX_PHRASE_ENTRIES = 500

_LOCK = threading.RLock()
_WORD_TOKEN = re.compile(r"\w+")
_CHAR_FOLD: dict[str, str] = {}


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


def _is_case_sensitive(value) -> bool:
    """Only the JSON boolean true enables case-sensitive matching."""
    return value is True


def public_entry(entry: dict) -> dict:
    return {
        "id": entry["id"],
        "word": entry["word"],
        "replacement": entry["replacement"],
        "case_sensitive": _is_case_sensitive(entry.get("case_sensitive")),
        "created": entry.get("created", ""),
    }


def list_entries() -> list[dict]:
    with _LOCK:
        return [public_entry(e) for e in _load_registry()]


class _ConflictIndex:
    """O(1) duplicate check matching _fold_word() case-folding semantics."""

    __slots__ = ("_exact_sensitive", "_folded_sensitive", "_folded_insensitive")

    def __init__(self) -> None:
        self._exact_sensitive: set[str] = set()
        self._folded_sensitive: set[str] = set()
        self._folded_insensitive: set[str] = set()

    def conflicts(self, word: str, case_sensitive: bool) -> bool:
        folded = _fold_word(word)
        if case_sensitive:
            return word in self._exact_sensitive or folded in self._folded_insensitive
        return folded in self._folded_sensitive or folded in self._folded_insensitive

    def add(self, word: str, case_sensitive: bool) -> None:
        if case_sensitive:
            self._exact_sensitive.add(word)
            self._folded_sensitive.add(_fold_word(word))
        else:
            self._folded_insensitive.add(_fold_word(word))


def _fold_char(ch: str) -> str:
    # Match Python re.IGNORECASE simple case folding, not full casefold (ß != SS).
    if ch in "İı":
        return "i"
    folded = ch.casefold()
    if len(folded) == 1:
        return folded
    lower = ch.lower()
    return lower if len(lower) == 1 else ch


def _fold_word(word: str) -> str:
    if word.isascii():
        return word.lower()
    chars: list[str] = []
    for ch in word:
        mapped = _CHAR_FOLD.get(ch)
        if mapped is None:
            mapped = _fold_char(ch)
            _CHAR_FOLD[ch] = mapped
        chars.append(mapped)
    return "".join(chars)


def _is_phrase(word: str) -> bool:
    return _WORD_TOKEN.fullmatch(word) is None


def add_entry(word, replacement, case_sensitive: bool = False) -> dict:
    word_value = _validate_word(word)
    replacement_value = _validate_replacement(replacement)
    sensitive = _is_case_sensitive(case_sensitive)
    with _LOCK:
        entries = _load_registry()
        if len(entries) >= MAX_DICTIONARY_ENTRIES:
            raise PronunciationError(
                f"Das Aussprache-Wörterbuch darf höchstens {MAX_DICTIONARY_ENTRIES} Einträge enthalten."
            )
        seen = _ConflictIndex()
        phrases = 0
        for e in entries:
            stored_word = str(e.get("word", "")).strip()
            stored_sensitive = _is_case_sensitive(e.get("case_sensitive"))
            seen.add(stored_word, stored_sensitive)
            if _is_phrase(stored_word):
                phrases += 1
        if _is_phrase(word_value) and phrases >= MAX_PHRASE_ENTRIES:
            raise PronunciationError(
                f"Das Aussprache-Wörterbuch darf höchstens {MAX_PHRASE_ENTRIES} Phrasen "
                "(Einträge mit Leerzeichen oder Sonderzeichen) enthalten."
            )
        if seen.conflicts(word_value, sensitive):
            raise PronunciationError("Dieser Aussprache-Eintrag existiert bereits.")
        used = {e["id"] for e in entries}
        entry_id = "pron-" + secrets.token_hex(4)
        while entry_id in used:
            entry_id = "pron-" + secrets.token_hex(4)
        entry = {
            "id": entry_id,
            "word": word_value,
            "replacement": replacement_value,
            "case_sensitive": sensitive,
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
                "case_sensitive": _is_case_sensitive(e.get("case_sensitive")),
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
    if len(raw_entries) > MAX_DICTIONARY_ENTRIES:
        raise PronunciationError(
            f"Die Wörterbuch-Datei enthält zu viele Einträge "
            f"(höchstens {MAX_DICTIONARY_ENTRIES} erlaubt)."
        )
    cleaned: list[dict] = []
    seen = _ConflictIndex()
    phrases = 0
    for item in raw_entries:
        if not isinstance(item, dict):
            raise PronunciationError("Ungültiger Eintrag in der Wörterbuch-Datei.")
        word_value = _validate_word(item.get("word"))
        replacement_value = _validate_replacement(item.get("replacement"))
        sensitive = _is_case_sensitive(item.get("case_sensitive"))
        if _is_phrase(word_value):
            phrases += 1
            if phrases > MAX_PHRASE_ENTRIES:
                raise PronunciationError(
                    f"Die Wörterbuch-Datei enthält zu viele Phrasen "
                    f"(höchstens {MAX_PHRASE_ENTRIES} erlaubt)."
                )
        if seen.conflicts(word_value, sensitive):
            raise PronunciationError(f"Doppelter Eintrag in der Wörterbuch-Datei: {word_value!r}")
        seen.add(word_value, sensitive)
        cleaned.append({
            "word": word_value,
            "replacement": replacement_value,
            "case_sensitive": sensitive,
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


class _DictionaryApplier:
    def __init__(self, entries: list[dict]) -> None:
        usable = [
            e for e in entries
            if isinstance(e, dict) and str(e.get("word", "")).strip()
            and str(e.get("replacement", "")).strip()
        ]
        usable.sort(key=lambda e: len(str(e.get("word", ""))), reverse=True)
        self._sensitive: dict[str, tuple[int, str]] = {}
        self._insensitive: dict[str, tuple[int, str]] = {}
        phrases: list[dict] = []
        for order, entry in enumerate(usable):
            word = str(entry.get("word", "")).strip()
            replacement = str(entry.get("replacement", ""))
            case_sensitive = _is_case_sensitive(entry.get("case_sensitive"))
            if _is_phrase(word):
                phrases.append({"word": word, "replacement": replacement,
                                "case_sensitive": case_sensitive})
            elif case_sensitive:
                self._sensitive.setdefault(word, (order, replacement))
            else:
                self._insensitive.setdefault(_fold_word(word), (order, replacement))
        self._phrase_replacements: list[str] = []
        parts: list[str] = []
        for index, entry in enumerate(phrases):
            body = re.escape(entry["word"])
            if not entry["case_sensitive"]:
                body = f"(?i:{body})"
            parts.append(f"(?P<p{index}>{body})")
            self._phrase_replacements.append(entry["replacement"])
        if not parts and not self._sensitive and not self._insensitive:
            self._pattern: re.Pattern[str] | None = None
            return
        alternatives = []
        if parts:
            alternatives.append(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)")
        alternatives.append(r"(?P<tok>\w+)")
        self._pattern = re.compile("|".join(alternatives))

    def apply(self, text: str) -> str:
        if self._pattern is None or not text:
            return text

        def replace(match: re.Match[str]) -> str:
            name = match.lastgroup
            if name == "tok":
                token = match.group(0)
                candidate = self._sensitive.get(token)
                if self._insensitive:
                    other = self._insensitive.get(_fold_word(token))
                    if other is not None and (candidate is None or other[0] < candidate[0]):
                        candidate = other
                return candidate[1] if candidate is not None else token
            if name:
                return self._phrase_replacements[int(name[1:])]
            return match.group(0)

        return self._pattern.sub(replace, text)


def compile_dictionary(entries: list[dict]):
    return _DictionaryApplier(entries)


def apply_dictionary(text: str, entries: list[dict]) -> str:
    return compile_dictionary(entries).apply(text)
