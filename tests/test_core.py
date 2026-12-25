"""Self-tests for core logic (no GUI, no network). Run: python tests/test_core.py"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import http.server
import io
import json
import math
import os
import random
import re
import shutil
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import wave
import zipfile
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import audio, clones, designs, hardware, paths, pronunciation, segmentation  # noqa: E402
from core.clones import CloneError  # noqa: E402
from core.config import load_config  # noqa: E402
from core.playback import AudioFeed, PlaybackCallbacks, PlaybackController, encode_chunk_response  # noqa: E402
from core.designs import DesignError  # noqa: E402
from core.settings import Settings  # noqa: E402
from engines.base import AudioChunk, Voice  # noqa: E402
from model_manager import manager as manager_module  # noqa: E402
from model_manager.catalog import load_catalog  # noqa: E402
from model_manager.manager import (  # noqa: E402
    DownloadCancelled,
    DownloadError,
    ModelManager,
    _Corrupt,
)


# --------------------------------------------------------------------------- segmentation
_REF_SENTENCE_END = re.compile(r"[.!?…]+[»«\"“”')\]]*(?=\s+|$)")
_REF_WORD_BEFORE = re.compile(r"([A-Za-zÄÖÜäöüß0-9.]+)$")
_REF_CLAUSE_END = re.compile(r"[,;:—–]\s")
_REF_NON_NEWLINE = re.compile(r"[^\n]+")
_REF_ABBREVIATIONS = {
    "z.b.", "u.a.", "d.h.", "bzw.", "usw.", "ggf.", "ca.", "evtl.", "vgl.", "sog.", "bspw.",
    "inkl.", "exkl.", "zzgl.", "mind.", "max.", "approx.", "geb.", "gem.", "abs.", "art.",
    "tel.", "str.", "hr.", "fr.", "st.", "nr.", "dr.", "prof.", "mr.", "mrs.", "ms.", "etc.",
    "e.g.", "i.e.", "vs.", "abb.", "tab.", "kap.", "s.", "sog", "u.s.w.",
}


def _ref_clean_with_map(raw: str, base: int) -> tuple[str, list[int]]:
    chars: list[str] = []
    positions: list[int] = []
    pending_space: int | None = None
    for offset, char in enumerate(raw):
        if char in " \t\u00a0":
            if pending_space is None and chars:
                pending_space = offset
            continue
        if chars and pending_space is not None:
            chars.append(" ")
            positions.append(base + pending_space)
            pending_space = None
        chars.append(char)
        positions.append(base + offset)
    return "".join(chars), positions


def _ref_is_abbreviation(text: str, match: re.Match[str]) -> bool:
    term = match.group(0)
    if term.rstrip("»«\"“”')]") != ".":
        return False
    prefix = text[: match.start()]
    word = _REF_WORD_BEFORE.search(prefix)
    bare = word.group(1).lower() if word else ""
    if bare + "." in _REF_ABBREVIATIONS:
        return True
    if len(bare) == 1 and bare.isalpha():
        return True
    following = text[match.end():].lstrip()
    if bare.isdigit() and following and following[0].isupper():
        return True
    return bool(following) and (following[0].islower() or following[0].isdigit())


def _ref_split_long(sentence: str, limit: int) -> list[str]:
    parts: list[str] = []
    remaining = sentence.strip()
    while len(remaining) > limit:
        window = remaining[: limit + 1]
        cut = 0
        for clause in _REF_CLAUSE_END.finditer(window):
            cut = clause.end()
        if cut == 0:
            cut = window.rfind(" ")
        if cut <= limit // 3:
            cut = limit
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return parts


def _ref_split_paragraph(paragraph: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for match in _REF_SENTENCE_END.finditer(paragraph):
        if _ref_is_abbreviation(paragraph, match):
            continue
        candidate = paragraph[start: match.end()].strip()
        if candidate:
            sentences.append(candidate)
        start = match.end()
    rest = paragraph[start:].strip()
    if rest:
        sentences.append(rest)
    return sentences


def _reference_split_text_spans(text: str, *, max_chars: int = 220, first_max_chars: int = 140) -> list[tuple[str, int, int]]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    spans: list[list] = []
    for match in _REF_NON_NEWLINE.finditer(normalized):
        raw = match.group(0)
        base = match.start()
        paragraph, positions = _ref_clean_with_map(raw, base)
        if not paragraph:
            continue
        sentence_cursor = 0
        for sentence in _ref_split_paragraph(paragraph):
            sidx = paragraph.find(sentence, sentence_cursor)
            if sidx < 0:
                sidx = sentence_cursor
            sentence_cursor = sidx + len(sentence)
            piece_cursor = 0
            for piece in _ref_split_long(sentence, max_chars):
                pidx = sentence.find(piece, piece_cursor)
                if pidx < 0:
                    pidx = piece_cursor
                piece_cursor = pidx + len(piece)
                clean_start = sidx + pidx
                orig_start = positions[clean_start]
                orig_end = positions[clean_start + len(piece) - 1] + 1
                spans.append([piece, clean_start, orig_start, orig_end, positions])
    if spans and len(spans[0][0]) > first_max_chars:
        first = spans[0]
        piece_text, clean_start, _orig_start, _orig_end, positions = first
        expanded: list[list] = []
        search_from = 0
        for sub in _ref_split_long(piece_text, first_max_chars):
            sub_idx = piece_text.find(sub, search_from)
            if sub_idx < 0:
                sub_idx = search_from
            search_from = sub_idx + len(sub)
            sub_clean = clean_start + sub_idx
            expanded.append([
                sub, sub_clean,
                positions[sub_clean],
                positions[sub_clean + len(sub) - 1] + 1,
                positions,
            ])
        spans = expanded + spans[1:]
    return [(item[0], int(item[2]), int(item[3])) for item in spans if item[0]]


class SegmentationTests(unittest.TestCase):
    def test_sentences_and_paragraphs(self) -> None:
        text = "Guten Tag! Wie geht es dir? Mir geht es gut.\n\nNeuer Absatz; mit Komma, und Punkt."
        parts = segmentation.split_text(text)
        self.assertEqual(
            parts,
            ["Guten Tag!", "Wie geht es dir?", "Mir geht es gut.", "Neuer Absatz; mit Komma, und Punkt."],
        )

    def test_abbreviations_stay_together(self) -> None:
        parts = segmentation.split_text("Das ist z.B. ein Test. Dr. Müller kommt um 10 Uhr. Ende.")
        self.assertEqual(parts, ["Das ist z.B. ein Test.", "Dr. Müller kommt um 10 Uhr.", "Ende."])

    def test_decimal_number_not_split(self) -> None:
        parts = segmentation.split_text("Der Wert ist 3.14 und bleibt so. Fertig.")
        self.assertEqual(parts, ["Der Wert ist 3.14 und bleibt so.", "Fertig."])

    def test_dates_and_ordinals_not_split(self) -> None:
        text = "Am 3. Mai beginnt der Kurs. Der Termin ist am 21. Juni. Ende."
        parts = segmentation.split_text(text)
        self.assertEqual(parts, ["Am 3. Mai beginnt der Kurs.", "Der Termin ist am 21. Juni.", "Ende."])

    def test_long_sentence_split_at_clause(self) -> None:
        sentence = "Dies ist ein sehr langer Satz, " + "der immer weiter läuft und weiter läuft " * 6 + "bis zum Ende."
        parts = segmentation.split_text(sentence, max_chars=120)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 121 for p in parts), [len(p) for p in parts])
        self.assertTrue("".join(parts).replace(" ", "").endswith("biszumEnde."))

    def test_empty_and_whitespace(self) -> None:
        self.assertEqual(segmentation.split_text("   \n\t  "), [])

    def test_paragraph_spans_split_at_blank_lines_and_collapse_whitespace(self) -> None:
        raw = (
            "  Eins. Zwei. Drei.  \r\n\r\n\r\n"
            "Vierte\tZeile\r\nund fünfte.  \r\n  \r\n  \r"
            "Sechster Absatz. \n"
        )
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        spans = segmentation.split_paragraph_spans(raw)
        self.assertEqual(
            [part for part, _start, _end in spans],
            ["Eins. Zwei. Drei.", "Vierte Zeile und fünfte.", "Sechster Absatz."],
        )
        for part, start, end in spans:
            self.assertEqual(part, " ".join(normalized[start:end].split()))
            self.assertFalse(normalized[start].isspace())
            self.assertFalse(normalized[end - 1].isspace())
        for left, right in zip(spans, spans[1:]):
            self.assertLess(left[2], right[1])
        # A single newline stays inside one paragraph; 'Eins. Zwei. Drei.' is one whole paragraph.
        self.assertEqual(segmentation.split_paragraph_spans("Eins. Zwei. Drei."), [("Eins. Zwei. Drei.", 0, 17)])
        self.assertEqual(segmentation.split_paragraph_spans("Zeile eins\nZeile zwei"), [("Zeile eins Zeile zwei", 0, 21)])
        self.assertEqual(segmentation.split_paragraph_spans("   \n\t  "), [])
        self.assertEqual(segmentation.split_paragraph_spans("\r\n\r\n"), [])
        multi = "A\n\n\n \nB"
        self.assertEqual([span[0] for span in segmentation.split_paragraph_spans(multi)], ["A", "B"])

    def test_paragraph_spans_offsets_and_boundaries(self) -> None:
        text = "Erster Absatz.\r\n\r\nZweiter Absatz.\n \t \nDritter Absatz."
        spans = segmentation.split_paragraph_spans(text)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        self.assertEqual([span[0] for span in spans], ["Erster Absatz.", "Zweiter Absatz.", "Dritter Absatz."])
        for part, start, end in spans:
            self.assertEqual(normalized[start:end], part)
        self.assertEqual(segmentation.boundaries(text, spans), ["paragraph", "paragraph", ""])
        self.assertEqual(
            [segmentation.boundary_after(normalized, spans, index) for index in range(len(spans))],
            ["paragraph", "paragraph", ""],
        )

    def test_spans_align_with_segments_and_source_text(self) -> None:
        text = "  Erster Satz!   Zweiter\tSatz mit   Lücken.\n\nDritter Absatz, " + "mit vielen Wörtern " * 14 + "Ende. "
        spans = segmentation.split_text_spans(text, max_chars=100, first_max_chars=60)
        self.assertTrue(spans)
        self.assertEqual([part for part, _s, _e in spans], segmentation.split_text(text, max_chars=100, first_max_chars=60))
        for segment, start, end in spans:
            fragment = text[start:end]
            self.assertEqual(" ".join(fragment.split()), " ".join(segment.split()))
            self.assertFalse(fragment[0].isspace())
            self.assertFalse(fragment[-1].isspace())
        for left, right in zip(spans, spans[1:]):
            self.assertLessEqual(left[2], right[1])

    def test_split_text_spans_matches_reference_on_seeded_fixtures(self) -> None:
        rng = random.Random(20261222)
        pieces = [
            "Das ist z.B. ein Test.",
            "Dr. Müller kommt um 10 Uhr.",
            "Am 3. Mai beginnt der Kurs.",
            "Der Termin ist am 21. Juni.",
            "Der Wert ist 3.14 und bleibt so.",
            "Sie sagte: „Hallo.“ Dann ging sie.",
            'Er rief: "Hilfe!" und lief weg.',
            "Was ist das? Keine Ahnung!",
            "Warte… gleich kommt er.",
            "Ohne Punkt am Ende",
            "u.a. auch usw. und ca. 5 Stück",
            "z.B.\tmit Tab und\u00a0geschütztem Leerzeichen.",
            "Ende.Anfang",
            "🙂 Emoji 🚀 im Satz.",
            "👩‍👩‍👧‍👦 Familie, mit Komma; und Semikolon: weiter.",
            "A" * 260,
            "sehrlangeswort" * 20,
            "1.234,56 Euro; 12:30 Uhr — Ende.",
            "e.g.",
            "i.e. test",
        ]
        separators = [" ", "  ", "\t", "\n", "\r\n", "\r", "\n\n", "\r\n\r\n", "\n \t \n", "\u00a0", " \n "]
        for _ in range(1000):
            parts = [rng.choice(pieces) for _ in range(rng.randint(1, 8))]
            text = parts[0]
            for part in parts[1:]:
                text += rng.choice(separators) + part
            if rng.random() < 0.2:
                text = rng.choice(["", " ", "\t", "\n", "\r\n"]) + text
            if rng.random() < 0.2:
                text += rng.choice(["", " ", "\n", "\u00a0"])
            for max_chars, first_max_chars in ((220, 140), (400, 400)):
                actual = segmentation.split_text_spans(text, max_chars=max_chars, first_max_chars=first_max_chars)
                expected = _reference_split_text_spans(text, max_chars=max_chars, first_max_chars=first_max_chars)
                self.assertEqual(actual, expected, msg=repr(text))

    def test_boundaries_acceptance_fixture(self) -> None:
        text = "Dr. Meyer kommt. Dann geht er.\nNeue Zeile.\n  \nLetzter Absatz."
        spans = segmentation.split_text_spans(text)
        self.assertEqual(
            [span[0] for span in spans],
            ["Dr. Meyer kommt.", "Dann geht er.", "Neue Zeile.", "Letzter Absatz."],
        )
        self.assertEqual(
            segmentation.boundaries(text, spans),
            ["sentence", "line", "paragraph", ""],
        )

    def test_boundaries_sentence_ending_punctuation(self) -> None:
        text = 'Er fragte: "Wirklich?" Sie sagte: "Ja." Dann lachte sie! Wirklich… Ende.'
        spans = segmentation.split_text_spans(text)
        self.assertEqual(
            [span[0] for span in spans],
            ['Er fragte: "Wirklich?"', 'Sie sagte: "Ja."', "Dann lachte sie!", "Wirklich…", "Ende."],
        )
        self.assertEqual(
            segmentation.boundaries(text, spans),
            ["sentence", "sentence", "sentence", "sentence", ""],
        )

    def test_boundaries_punctuation_runs_and_exclusions(self) -> None:
        cases = [
            ("Hallo! Wie geht es? Gut.", ["sentence", "sentence", ""]),
            ("Ende. Danach.", ["sentence", ""]),
            ("Ende.. Danach.", ["sentence", ""]),
            ("Ende... Danach.", ["sentence", ""]),
            ("Ende! Danach.", ["sentence", ""]),
            ("Ende?! Danach.", ["sentence", ""]),
            ("Ende!! Danach.", ["sentence", ""]),
            ("Ende… Danach.", ["sentence", ""]),
            ("Ende…! Danach.", ["sentence", ""]),
            ("Er sagte: „Nein.“ Danach.", ["sentence", ""]),
            ("Er sagte: „Nein.“) Danach.", ["sentence", ""]),
            ("Er sagte: ‚Nein.‘ Dann ging er.", [""]),
            ("Dr. Meyer kommt. Danach.", ["sentence", ""]),
            ("Das ist z.B. ein Test. Danach.", ["sentence", ""]),
            ("Am 3. Mai beginnt der Kurs. Danach.", ["sentence", ""]),
            ("Am 22.12.2026 beginnt der Kurs. Danach.", ["sentence", ""]),
            ("Der Wert ist 3.14 und bleibt so. Danach.", ["sentence", ""]),
        ]
        for text, expected in cases:
            spans = segmentation.split_text_spans(text)
            self.assertEqual(segmentation.boundaries(text, spans), expected, msg=repr(text))

    def test_boundaries_direct_abbreviation_and_date_positions_do_not_pause(self) -> None:
        cases = [
            ("Das ist z.B. ein Test", 12, 13, 0, ""),
            ("Am 3. Mai beginnt der Kurs", 5, 6, 0, ""),
            ("Am 22.12.2026 beginnt der Kurs", 14, 15, 0, ""),
        ]
        for text, end, next_start, index, expected in cases:
            spans = [(text[:end], 0, end), (text[next_start:], next_start, len(text))]
            self.assertEqual(
                segmentation.boundary_after(text, spans, index), expected, msg=repr(text),
            )

    def test_boundaries_abbreviations_dates_and_decimals(self) -> None:
        text = (
            "Das ist z.B. ein Test. Dr. Müller kommt am 3. Mai um 10 Uhr. "
            "Der Wert ist 3.14 und bleibt so. Ende."
        )
        spans = segmentation.split_text_spans(text)
        self.assertEqual(len(spans), 4, spans)
        self.assertEqual(
            segmentation.boundaries(text, spans),
            ["sentence", "sentence", "sentence", ""],
        )

    def test_boundaries_lines_paragraphs_and_crlf(self) -> None:
        text = (
            "Erster Satz.\r\nZweiter Satz.\r\n \t \r\nDritter Absatz."
            "\n\nVierter Absatz.\nFünfter Absatz."
        )
        spans = segmentation.split_text_spans(text)
        self.assertEqual(len(spans), 5, spans)
        self.assertEqual(
            segmentation.boundaries(text, spans),
            ["line", "paragraph", "paragraph", "line", ""],
        )

    def test_boundaries_newline_without_previous_punctuation(self) -> None:
        text = "Zeile ohne Punkt\nNächste Zeile\n\nNeuer Absatz."
        spans = segmentation.split_text_spans(text)
        self.assertEqual([span[0] for span in spans], ["Zeile ohne Punkt", "Nächste Zeile", "Neuer Absatz."])
        self.assertEqual(segmentation.boundaries(text, spans), ["line", "paragraph", ""])

    def test_boundaries_long_sentence_splits(self) -> None:
        sentence = "Dies ist ein sehr langer Satz, " + "der immer weiter läuft und weiter läuft " * 6 + "bis zum Ende."
        text = sentence + " Danach kommt noch etwas."
        for max_chars, first_max_chars in ((120, 120), (120, 40), (400, 140)):
            spans = segmentation.split_text_spans(text, max_chars=max_chars, first_max_chars=first_max_chars)
            kinds = segmentation.boundaries(text, spans)
            self.assertEqual(len(kinds), len(spans))
            self.assertEqual(kinds[-1], "")
            self.assertEqual(kinds.count("sentence"), 1, spans)
            self.assertEqual(kinds.index("sentence"), len(spans) - 2, spans)

    def test_boundaries_empty(self) -> None:
        self.assertEqual(segmentation.boundaries("   \n\t  ", []), [])
        self.assertEqual(segmentation.boundaries("Nur ein Satz.", []), [])

    def test_boundary_after_matches_boundaries_for_every_span_and_index(self) -> None:
        text = "Dr. Meyer kommt. Dann geht er.\nNeue Zeile.\n  \nLetzter Absatz."
        spans = segmentation.split_text_spans(text)
        kinds = segmentation.boundaries(text, spans)
        self.assertEqual(kinds, ["sentence", "line", "paragraph", ""])
        self.assertEqual(
            [segmentation.boundary_after(text, spans, index) for index in range(len(spans))],
            kinds,
        )
        # Out-of-range or missing indexes never raise and produce no boundary.
        for index in (-1, len(spans), len(spans) + 5):
            self.assertEqual(segmentation.boundary_after(text, spans, index), "")
        self.assertEqual(segmentation.boundary_after("", [], 0), "")
        single = segmentation.split_text_spans("Nur ein Satz.")
        self.assertEqual(segmentation.boundary_after("Nur ein Satz.", single, 0), "")

    def test_boundaries_crlf_uses_lf_normalized_shared_logic(self) -> None:
        crlf = "Erster Satz.\r\nZweiter Satz.\r\n \t \r\nDritter Absatz.\r\nVierter Absatz."
        spans = segmentation.split_text_spans(crlf)
        lf = crlf.replace("\r\n", "\n").replace("\r", "\n")
        expected = [segmentation.boundary_after(lf, spans, index) for index in range(len(spans))]
        self.assertEqual(expected, ["line", "paragraph", "line", ""])
        self.assertEqual(segmentation.boundaries(crlf, spans), expected)
        self.assertEqual(segmentation.boundaries(lf, spans), expected)
        cr_only = "Eins.\rZwei.\r\rDrei."
        cr_spans = segmentation.split_text_spans(cr_only)
        self.assertEqual(segmentation.boundaries(cr_only, cr_spans), ["line", "paragraph", ""])

    def test_boundary_after_matches_boundaries_on_seeded_fixtures(self) -> None:
        rng = random.Random(20261224)
        pieces = [
            "Das ist z.B. ein Test.",
            "Dr. Müller kommt um 10 Uhr.",
            "Am 3. Mai beginnt der Kurs.",
            "Der Wert ist 3.14 und bleibt so.",
            "Sie sagte: „Hallo.“ Dann ging sie.",
            "Er sagte: 'Nein.' Dann ging er.",
            "Er sagte: ‚Nein.‘ Dann ging er.",
            "Was ist das? Keine Ahnung!",
            "Warte… gleich kommt er.",
            "Ende.Anfang",
            "🙂 Emoji 🚀 im Satz.",
            "A" * 260,
            "sehrlangeswort" * 20,
            "1.234,56 Euro; 12:30 Uhr — Ende.",
            "Ohne Punkt am Ende",
            "u.a. auch usw. und ca. 5 Stück",
            "z.B.\tmit Tab und\u00a0geschütztem Leerzeichen.",
        ]
        separators = [" ", "  ", "\t", "\n", "\r\n", "\r", "\n\n", "\r\n\r\n", "\n \t \n", "\u00a0", " \n "]
        for _ in range(400):
            parts = [rng.choice(pieces) for _ in range(rng.randint(1, 8))]
            text = parts[0]
            for part in parts[1:]:
                text += rng.choice(separators) + part
            for max_chars, first_max_chars in ((220, 140), (400, 400), (60, 25)):
                spans = segmentation.split_text_spans(
                    text, max_chars=max_chars, first_max_chars=first_max_chars,
                )
                lf = text.replace("\r\n", "\n").replace("\r", "\n")
                kinds = segmentation.boundaries(text, spans)
                self.assertEqual(
                    kinds,
                    [segmentation.boundary_after(lf, spans, index) for index in range(len(spans))],
                    msg=repr(text),
                )
                self.assertEqual(segmentation.boundaries(lf, spans), kinds, msg=repr(text))

    def test_boundaries_period_and_punctuation_variants_unchanged(self) -> None:
        cases = [
            ("Ende. Danach.", ["sentence", ""]),
            ("Ende.. Danach.", ["sentence", ""]),
            ("Ende! Danach.", ["sentence", ""]),
            ("Ende?! Danach.", ["sentence", ""]),
            ("Ende… Danach.", ["sentence", ""]),
            ("Er sagte: „Nein.“ Danach.", ["sentence", ""]),
            ("Er sagte: „Nein.“) Danach.", ["sentence", ""]),
            ("Er sagte: ‚Nein.‘ Dann ging er.", [""]),
            ("Dr. Meyer kommt. Danach.", ["sentence", ""]),
            ("Das ist z.B. ein Test. Danach.", ["sentence", ""]),
        ]
        for text, expected in cases:
            spans = segmentation.split_text_spans(text)
            self.assertEqual(segmentation.boundaries(text, spans), expected, msg=repr(text))

    def test_split_long_index_matches_reference_on_tokens_and_whitespace(self) -> None:
        rng = random.Random(20261225)
        samples = [
            "a" * 2000,
            "wort " * 400,
            "Satz, " * 300 + "Ende.",
            "  \t\u00a0" + "x" * 500 + "\u2003 ",
            "a" * 219 + " " + "b" * 300,
            "a" * 220 + " " + "b" * 300,
            "a" * 221 + " " + "b" * 300,
            "ab" * 500 + ", " + "cd" * 500,
        ]
        for sample in samples:
            for limit in (1, 2, 3, 40, 120, 220, 400):
                self.assertEqual(
                    segmentation._split_long(sample, limit),
                    _ref_split_long(sample, limit),
                    msg=(limit, repr(sample)[:120]),
                )
        for _ in range(150):
            length = rng.randint(0, 400)
            sample = "".join(rng.choice("ab c,;:—–\t\u00a0.!?\u2003") for _ in range(length))
            for limit in (2, 10, 40, 120, 220, 400):
                self.assertEqual(
                    segmentation._split_long(sample, limit),
                    _ref_split_long(sample, limit),
                    msg=(limit, repr(sample)),
                )

    def test_split_text_spans_long_tokens_match_reference(self) -> None:
        for text in (
            "x" * 219,
            "x" * 220,
            "x" * 221,
            "x" * 441,
            "x" * 5000,
            "x" * 20000,
            "x" * 5000 + ". Danach.",
            "  \u00a0" + "x" * 5000 + "\u2003 ",
        ):
            for max_chars, first_max_chars in ((220, 140), (400, 400), (60, 25)):
                self.assertEqual(
                    segmentation.split_text_spans(
                        text, max_chars=max_chars, first_max_chars=first_max_chars,
                    ),
                    _reference_split_text_spans(
                        text, max_chars=max_chars, first_max_chars=first_max_chars,
                    ),
                    msg=(len(text), max_chars, first_max_chars),
                )


class PauseValidationTests(unittest.TestCase):
    def test_defaults_missing_fields_and_immutability(self) -> None:
        pauses = segmentation.validate_pauses({})
        self.assertIsInstance(pauses, Mapping)
        self.assertEqual(list(pauses), ["sentence", "line", "paragraph"])
        self.assertEqual(dict(pauses), {"sentence": 0, "line": 0, "paragraph": 0})
        self.assertTrue(all(type(value) is int for value in pauses.values()))
        with self.assertRaises(TypeError):
            pauses["sentence"] = 5  # type: ignore[index]
        partial = segmentation.validate_pauses({"line": 100})
        self.assertEqual(dict(partial), {"sentence": 0, "line": 100, "paragraph": 0})

    def test_valid_range_and_snapshot(self) -> None:
        data = {"sentence": 250, "line": 0, "paragraph": 10_000}
        pauses = segmentation.validate_pauses(data)
        self.assertEqual(dict(pauses), {"sentence": 250, "line": 0, "paragraph": 10_000})
        data["sentence"] = 0
        self.assertEqual(pauses["sentence"], 250)
        self.assertEqual(dict(segmentation.validate_pauses({"sentence": 0, "line": 10_000, "paragraph": 1})),
                         {"sentence": 0, "line": 10_000, "paragraph": 1})

    def test_invalid_values_raise_value_error(self) -> None:
        invalid_dicts = [
            {"sentence": -1},
            {"line": 10_001},
            {"paragraph": 1.5},
            {"sentence": 100.0},
            {"sentence": True},
            {"line": False},
            {"paragraph": "100"},
            {"sentence": None},
            {"unknown": 0},
            {"sentence": 0, "extra": 1},
        ]
        for value in invalid_dicts:
            with self.assertRaises(ValueError, msg=repr(value)):
                segmentation.validate_pauses(value)
        for value in (None, [], "x", 5, True):
            with self.assertRaises(ValueError, msg=repr(value)):
                segmentation.validate_pauses(value)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- audio
def _sine_pcm(seconds: float, rate: int, freq: float = 440.0) -> bytes:
    import numpy as np

    t = np.arange(int(seconds * rate)) / float(rate)
    samples = (0.4 * np.sin(2 * np.pi * freq * t) * 32767).astype("<i2")
    return samples.tobytes()


class AudioTests(unittest.TestCase):
    def test_resample_duration(self) -> None:
        pcm = _sine_pcm(1.0, 22050)
        out = audio.resample_pcm16(pcm, 22050, 24000)
        self.assertAlmostEqual(len(out) / 2 / 24000, 1.0, delta=0.01)

    def test_stretcher_tempo(self) -> None:
        import numpy as np

        pcm = _sine_pcm(2.0, 24000, 330.0)
        for speed in (0.75, 1.25, 1.5, 2.0):
            stretcher = audio.StreamingTimeStretcher(24000, speed)
            pieces = []
            step = 4096 * 2
            for pos in range(0, len(pcm), step):
                pieces.append(stretcher.feed(pcm[pos: pos + step]))
            pieces.append(stretcher.flush())
            out = b"".join(pieces)
            expected = 2.0 / speed
            actual = len(out) / 2 / 24000
            self.assertAlmostEqual(actual, expected, delta=0.06, msg=f"speed {speed}: {actual} vs {expected}")
            # Pitch must stay 330 Hz: count zero crossings of the output.
            samples = np.frombuffer(out, dtype="<i2").astype(np.float32)
            crossings = np.sum((samples[:-1] <= 0) & (samples[1:] > 0))
            measured_hz = crossings / (len(samples) / 24000.0)
            self.assertAlmostEqual(measured_hz, 330.0, delta=12.0, msg=f"speed {speed}: {measured_hz} Hz")

    def test_stretcher_one_to_one_is_noop(self) -> None:
        pcm = _sine_pcm(0.5, 24000)
        self.assertEqual(audio.time_stretch_pcm(pcm, 24000, 1.0), pcm)

    def test_stretcher_tiny_chunks(self) -> None:
        pcm = _sine_pcm(1.0, 24000)
        stretcher = audio.StreamingTimeStretcher(24000, 1.5)
        out = b"".join(stretcher.feed(pcm[i: i + 200]) for i in range(0, len(pcm), 200)) + stretcher.flush()
        self.assertAlmostEqual(len(out) / 2 / 24000, 1.0 / 1.5, delta=0.06)


# --------------------------------------------------------------------------- settings
class SettingsTests(unittest.TestCase):
    def test_roundtrip_and_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            settings = Settings(path)
            settings.set("volume", 5.0)
            settings.set("speed", 0.1)
            settings.set("active_model", "m1")
            settings.remember_selection("m1", "v1", "warm sprechen")
            again = Settings(path)
            self.assertEqual(again.get("volume"), 1.0)
            self.assertEqual(again.get("speed"), 0.5)
            self.assertEqual(again.get("active_model"), "m1")
            self.assertEqual(again.get("voice_by_model"), {"m1": "v1"})
            self.assertEqual(again.get("instruct_by_model"), {"m1": "warm sprechen"})
            self.assertEqual(again.selected_voice("m1"), "v1")

    def test_corrupt_file_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{ kaputt", encoding="utf-8")
            settings = Settings(path)
            self.assertEqual(settings.get("volume"), 0.8)

    def test_remember_selection_reports_changes_and_honors_save_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            settings = Settings(path)
            self.assertTrue(settings.remember_selection("m1", "v1", "warm", save=False))
            self.assertFalse(path.exists())
            self.assertFalse(settings.remember_selection("m1", "v1", "warm", save=False))
            with mock.patch.object(settings, "save", wraps=settings.save) as save:
                self.assertTrue(settings.remember_selection("m1", "v2", "warm", save=False))
                self.assertTrue(settings.remember_selection("m1", "v2", "kalt", save=False))
                save.assert_not_called()
                self.assertFalse(settings.remember_selection("m1", "v2", "kalt"))
                save.assert_not_called()
                self.assertTrue(settings.remember_selection("m1", "v3", "kalt"))
                save.assert_called_once_with()
            again = Settings(path)
            self.assertEqual(again.selected_voice("m1"), "v3")
            self.assertEqual(again.get("instruct_by_model"), {"m1": "kalt"})

    def test_invalid_scalar_values_fall_back_per_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text('{"volume": "loud", "speed": null, "active_model": "m1"}', encoding="utf-8")
            settings = Settings(path)
            self.assertEqual(settings.get("volume"), 0.8)
            self.assertEqual(settings.get("speed"), 1.0)
            self.assertEqual(settings.get("active_model"), "m1")
            path.write_text('{"volume": 2.0, "speed": "fast"}', encoding="utf-8")
            settings = Settings(path)
            self.assertEqual(settings.get("volume"), 1.0)
            self.assertEqual(settings.get("speed"), 1.0)


# --------------------------------------------------------------------------- catalog
class CatalogTests(unittest.TestCase):
    def test_shipped_catalog_is_valid_and_pinned(self) -> None:
        models = load_catalog(paths.CATALOG_FILE)
        self.assertGreaterEqual(len(models), 15)
        engines = {model["engine"] for model in models}
        self.assertTrue({"piper", "qwen", "omnivoice"} <= engines)
        by_id = {model["id"]: model for model in models}
        # Version 1.3.0 catalogue: larger Qwen3 models incl. VoiceDesign and Voice Cloning.
        for expected, mode in [
            ("qwen3-tts-0.6b-customvoice-q8", "custom_voice"),
            ("qwen3-tts-1.7b-customvoice-q4", "custom_voice"),
            ("qwen3-tts-1.7b-customvoice-q8", "custom_voice"),
            ("qwen3-tts-1.7b-voicedesign-q4", "voice_design"),
            ("qwen3-tts-1.7b-base-q4", "base"),
        ]:
            self.assertIn(expected, by_id, expected)
            self.assertEqual(by_id[expected]["qwen"]["mode"], mode)
        self.assertTrue(by_id["qwen3-tts-1.7b-customvoice-q4"]["capabilities"]["instruction_control"])
        self.assertFalse(by_id["qwen3-tts-0.6b-customvoice-q8"]["capabilities"]["instruction_control"])
        self.assertTrue(by_id["qwen3-tts-1.7b-base-q4"]["capabilities"]["voice_cloning"])
        self.assertTrue(by_id["qwen3-tts-1.7b-voicedesign-q4"]["capabilities"]["voice_design"])
        piper_langs = {lang for m in models if m["engine"] == "piper" for lang in m["languages"]}
        self.assertEqual(piper_langs, {"de", "en", "es", "fr"})
        shared_tokenizers = 0
        for model in models:
            caps = model["capabilities"]
            self.assertIn(model.get("category"), ("tts", "other"), model["id"])
            for key in ("streaming", "speed_control", "gpu", "voice_cloning"):
                self.assertIn(key, caps, model["id"])
            for entry in model["files"]:
                if model["engine"] == "ffmpeg":
                    self.assertIn("/releases/download/", entry["url"])
                else:
                    self.assertIn("/resolve/", entry["url"])
                self.assertIn(model["revision"], entry["url"])
                self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
                if entry["path"].endswith(".onnx"):
                    json_rel = entry["path"] + ".json"
                    self.assertIn(json_rel, [f["path"] for f in model["files"]])
            if model["engine"] == "qwen":
                self.assertIn("tokenizer", " ".join(f["path"] for f in model["files"]))
                shared_tokenizers += sum(1 for f in model["files"] if "tokenizer" in f["path"])
            if model["engine"] == "ffmpeg":
                self.assertEqual(model["category"], "other")
                self.assertEqual(model["id"], "ffmpeg-win64")
                self.assertFalse(any(bool(v) for v in caps.values()), model["id"])
                archive = model["files"][0]
                self.assertTrue(archive["path"].endswith(".zip"))
                targets = {item["path"]: item for item in archive["extract"]}
                self.assertEqual(set(targets), {
                    "models/ffmpeg/ffmpeg.exe", "models/ffmpeg/ffprobe.exe",
                    "models/ffmpeg/LICENSE.txt",
                })
                for item in targets.values():
                    self.assertTrue(item["member"].startswith("ffmpeg-9.1-essentials_build/"))
                    self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
                self.assertIn("GPL-3.0-or-later", model["license"])
                self.assertTrue(model["license_note_en"])
        self.assertGreaterEqual(shared_tokenizers, 4)  # Qwen models share the same tokenizer file

    def test_category_default_validation_and_archive_entries(self) -> None:
        base = {
            "id": "x", "engine": "piper", "name": "x", "languages": ["de"],
            "files": [{"path": "models/x.onnx", "url": "https://example.org/x", "size": 1, "sha256": "0" * 64}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            path.write_text(json.dumps({"models": [base]}), encoding="utf-8")
            self.assertEqual(load_catalog(path)[0]["category"], "tts")
            for category in ("tts", "other"):
                model = json.loads(json.dumps(base))
                model["category"] = category
                path.write_text(json.dumps({"models": [model]}), encoding="utf-8")
                self.assertEqual(load_catalog(path)[0]["category"], category)
            for bad in ("tool", None, 1, ""):
                model = json.loads(json.dumps(base))
                model["category"] = bad
                path.write_text(json.dumps({"models": [model]}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_catalog(path)
            archive = {
                "id": "ff", "engine": "ffmpeg", "category": "other", "name": "FF", "languages": [],
                "files": [{
                    "path": "models/ff/pkg.zip", "url": "https://example.org/pkg.zip",
                    "size": 10, "sha256": "a" * 64,
                    "extract": [
                        {"member": "pkg/bin/tool.exe", "path": "models/ff/tool.exe", "size": 5, "sha256": "b" * 64},
                    ],
                }],
            }
            path.write_text(json.dumps({"models": [archive]}), encoding="utf-8")
            self.assertEqual(load_catalog(path)[0]["files"][0]["extract"][0]["size"], 5)
            bad_extracts = [
                [], {"member": "../tool.exe", "path": "models/ff/tool.exe", "size": 5, "sha256": "b" * 64},
                {"member": "/tool.exe", "path": "models/ff/tool.exe", "size": 5, "sha256": "b" * 64},
                {"member": "a\\tool.exe", "path": "models/ff/tool.exe", "size": 5, "sha256": "b" * 64},
                {"member": "pkg/tool.exe", "path": "../tool.exe", "size": 5, "sha256": "b" * 64},
                {"member": "pkg/tool.exe", "path": "models/ff/tool.exe", "size": 0, "sha256": "b" * 64},
                {"member": "pkg/tool.exe", "path": "models/ff/tool.exe", "size": 5, "sha256": "abc"},
                {"member": "pkg/tool.exe", "path": "models/ff/pkg.zip", "size": 5, "sha256": "b" * 64},
            ]
            for extract in bad_extracts:
                model = json.loads(json.dumps(archive))
                model["files"][0]["extract"] = extract
                path.write_text(json.dumps({"models": [model]}), encoding="utf-8")
                with self.assertRaises(ValueError, msg=repr(extract)):
                    load_catalog(path)

    def test_rejects_http_and_parent_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            base = {
                "id": "x", "engine": "piper", "name": "x", "languages": ["de"],
                "files": [{"path": "models/x.onnx", "url": "https://example.org/x", "size": 1, "sha256": "0" * 64}],
            }
            for mutate in (
                lambda m: m["files"][0].__setitem__("url", "http://example.org/x"),
                lambda m: m["files"][0].__setitem__("path", "../x.onnx"),
                lambda m: m["files"][0].__setitem__("sha256", "abc"),
            ):
                data = {"models": [json.loads(json.dumps(base))]}
                mutate(data["models"][0])
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_catalog(path)


# --------------------------------------------------------------------------- downloads
class _BlobHandler(http.server.BaseHTTPRequestHandler):
    payload = b""
    mode = "ok"  # ok | truncated-once | slow | notfound | wrong
    seen_ranges: list[str] = []
    state = {"requests": 0}
    lock = threading.Lock()

    def log_message(self, *args) -> None:  # silence
        pass

    def do_GET(self) -> None:  # noqa: N802
        with self.lock:
            type(self).state["requests"] += 1
            request_no = type(self).state["requests"]
        if self.mode == "notfound":
            self.send_error(404, "Not Found")
            return
        payload = self.payload
        if self.mode == "wrong":
            payload = b"X" * len(payload)
        range_header = self.headers.get("Range")
        self.seen_ranges.append(range_header or "")
        start = 0
        if range_header and range_header.startswith("bytes="):
            start = int(range_header[len("bytes="):].split("-")[0])
        if start >= len(payload):
            self.send_error(416, "Range Not Satisfiable")
            return
        body = payload[start:]
        if start > 0:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            if self.mode == "truncated-once" and request_no == 1:
                self.wfile.write(body[: max(1, len(body) // 3)])
                self.wfile.flush()
                self.close_connection = True
                return
            if self.mode == "slow":
                for pos in range(0, len(body), 1024):
                    self.wfile.write(body[pos: pos + 1024])
                    self.wfile.flush()
                    time.sleep(0.02)
                return
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server:
    def __init__(self, payload: bytes, mode: str) -> None:
        handler = type("Handler", (_BlobHandler,), {
            "payload": payload, "mode": mode, "seen_ranges": [], "state": {"requests": 0},
        })
        self.handler = handler
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_Server":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/blob.bin"


class _TempModelsTestCase(unittest.TestCase):
    """Model tests write into a temporary root; the real models/ folder stays untouched."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._root_tmp = tempfile.TemporaryDirectory()
        root = Path(cls._root_tmp.name)
        (root / "models").mkdir(parents=True, exist_ok=True)
        cls._root_patches = [
            mock.patch.object(paths, "ROOT", root),
            mock.patch.object(manager_module, "ROOT", root),
            mock.patch.object(manager_module, "MODELS_DIR", root / "models"),
        ]
        for patch in cls._root_patches:
            patch.start()

    @classmethod
    def tearDownClass(cls) -> None:
        for patch in reversed(cls._root_patches):
            patch.stop()
        cls._root_tmp.cleanup()
        super().tearDownClass()


class DownloadTests(_TempModelsTestCase):
    REL = "models/_selftest/blob.bin"

    def setUp(self) -> None:
        self.dest = paths.resolve_relative(self.REL)
        self.part = ModelManager.part_file(self.REL)
        shutil.rmtree(self.dest.parent, ignore_errors=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.dest.parent, ignore_errors=True)

    @staticmethod
    def _manager(url: str, payload: bytes, sha: str | None = None, size: int | None = None) -> ModelManager:
        model = {
            "id": "selftest", "engine": "piper", "name": "Selftest", "languages": ["de"],
            "files": [{
                "path": DownloadTests.REL, "url": url,
                "size": len(payload) if size is None else size,
                "sha256": sha or hashlib.sha256(payload).hexdigest(),
            }],
        }
        manager = ModelManager.__new__(ModelManager)
        manager._models = [model]
        manager._by_id = {"selftest": model}
        return manager

    def test_fresh_download_and_status(self) -> None:
        payload = os.urandom(300_000)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            progress: list[tuple[int, int]] = []
            manager.download("selftest", progress=lambda done, total, label: progress.append((done, total)))
            self.assertTrue(server.handler.seen_ranges == [""])
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())
        self.assertTrue(manager.status("selftest")["installed"])
        self.assertEqual(progress[-1], (len(payload), len(payload)))
        ok, messages = manager.verify("selftest")
        self.assertTrue(ok, messages)

    def test_same_size_corrupt_existing_file_is_downloaded_again(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"X" * len(payload))
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            manager.download("selftest")
            self.assertEqual(len(server.handler.seen_ranges), 1)
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())
        ok, messages = manager.verify("selftest")
        self.assertTrue(ok, messages)

    def test_valid_existing_file_is_verified_and_skipped(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(payload)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            manager.download("selftest")
            self.assertEqual(server.handler.state["requests"], 0)
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertTrue(manager.verify("selftest")[0])

    def test_hashing_existing_files_reports_progress_and_final_total(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(payload)
        progress: list[tuple[int, int, str]] = []
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            manager.download(
                "selftest", progress=lambda done, total, label: progress.append((done, total, label)),
            )
            self.assertEqual(server.handler.state["requests"], 0)
        total = len(payload)
        self.assertEqual(progress[0], (0, total, "Prüfsumme vorhandener Dateien prüfen …"))
        self.assertTrue(any(
            label.startswith("Prüfsumme vorhandener Dateien prüfen:") and 0 < done <= total
            for done, _total, label in progress
        ), progress)
        self.assertEqual(progress[-1], (total, total, "blob.bin ist bereits vorhanden und geprüft"))

    def test_cancel_during_hashing_reports_incremental_progress(self) -> None:
        payload = os.urandom(manager_module._HASH_CHUNK * 2 + 123)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(payload)
        cancel = threading.Event()
        progress: list[tuple[int, int, str]] = []

        def on_progress(done, total, label):
            progress.append((done, total, label))
            if label.startswith("Prüfsumme vorhandener Dateien prüfen:") and done >= manager_module._HASH_CHUNK:
                cancel.set()

        manager = self._manager("http://127.0.0.1:9/blob.bin", payload)
        with self.assertRaises(DownloadCancelled):
            manager.download("selftest", progress=on_progress, cancel=cancel)
        self.assertTrue(any(
            label.startswith("Prüfsumme vorhandener Dateien prüfen:") and done == manager_module._HASH_CHUNK
            for done, _total, label in progress
        ), progress)
        self.assertEqual(self.dest.read_bytes(), payload)

    def test_low_disk_repair_succeeds_with_reclaimable_corrupt_file(self) -> None:
        payload = b"x" * 1000
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"y" * 1000)
        real_usage = shutil.disk_usage(paths.ROOT)

        def fake_disk_usage(_path):
            # Reclaimed space is only free once the corrupt destination is gone.
            free = manager_module._MIN_FREE_MARGIN + 500 + (len(payload) if not self.dest.exists() else 0)
            return real_usage._replace(free=free)

        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            with mock.patch("model_manager.manager.shutil.disk_usage", side_effect=fake_disk_usage):
                manager.download("selftest")
            self.assertEqual(server.handler.state["requests"], 1)
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())
        self.assertTrue(manager.verify("selftest")[0])

    def test_low_disk_without_reclaimable_space_still_fails(self) -> None:
        payload = b"x" * 1000
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"y" * 1000)
        manager = self._manager("http://127.0.0.1:9/blob.bin", payload)
        real_usage = shutil.disk_usage(paths.ROOT)

        def fake_disk_usage(_path):
            free = manager_module._MIN_FREE_MARGIN - 1 + (len(payload) if not self.dest.exists() else 0)
            return real_usage._replace(free=free)

        with mock.patch("model_manager.manager.shutil.disk_usage", side_effect=fake_disk_usage):
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest")
        self.assertIn("Speicherplatz", str(ctx.exception))
        self.assertFalse(self.dest.exists())

    def test_low_disk_repair_deletes_corrupt_file_before_space_check(self) -> None:
        payload = b"x" * 1000
        first_rel = "models/_selftest/first.bin"
        second_rel = "models/_selftest/second.bin"
        first = paths.resolve_relative(first_rel)
        second = paths.resolve_relative(second_rel)
        second.parent.mkdir(parents=True, exist_ok=True)
        second.write_bytes(b"y" * 1000)  # same size, wrong checksum
        files = [
            {"path": first_rel, "url": "http://127.0.0.1:9/first.bin", "size": len(payload),
             "sha256": hashlib.sha256(payload).hexdigest()},
            {"path": second_rel, "url": "http://127.0.0.1:9/second.bin", "size": len(payload),
             "sha256": hashlib.sha256(payload).hexdigest()},
        ]
        model = {"id": "selftest", "engine": "piper", "name": "Selftest", "languages": ["de"], "files": files}
        manager = ModelManager.__new__(ModelManager)
        manager._models = [model]
        manager._by_id = {"selftest": model}
        seen_second_present: list[bool] = []
        real_usage = shutil.disk_usage(paths.ROOT)

        def fake_disk_usage(_path):
            present = second.exists()
            seen_second_present.append(present)
            free = manager_module._MIN_FREE_MARGIN + len(payload) + (0 if present else len(payload))
            return real_usage._replace(free=free)

        with _Server(payload, "ok") as server:
            files[0]["url"] = server.url
            files[1]["url"] = server.url
            with mock.patch("model_manager.manager.shutil.disk_usage", side_effect=fake_disk_usage):
                manager.download("selftest")
            self.assertEqual(server.handler.state["requests"], 2)
        self.assertEqual(seen_second_present, [False])
        self.assertEqual(first.read_bytes(), payload)
        self.assertEqual(second.read_bytes(), payload)

    def test_oversized_part_is_not_counted_as_progress(self) -> None:
        payload = b"x" * 1000
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.part.write_bytes(b"p" * (len(payload) + 500))
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            self.assertEqual(manager.status("selftest")["have"], 0)
            fake = shutil.disk_usage(paths.ROOT)._replace(free=manager_module._MIN_FREE_MARGIN)
            with mock.patch("model_manager.manager.shutil.disk_usage", return_value=fake):
                with self.assertRaises(DownloadError) as ctx:
                    manager.download("selftest")
            self.assertIn("Speicherplatz", str(ctx.exception))
            self.assertEqual(server.handler.state["requests"], 0)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.part.exists())

    def test_valid_destination_removes_stale_part(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(payload)
        self.part.write_bytes(b"stale" * 100)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            manager.download("selftest")
            self.assertEqual(server.handler.state["requests"], 0)
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())
        self.assertTrue(manager.verify("selftest")[0])

    def test_resume_from_part_with_range(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.part.write_bytes(payload[:123_456])
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            manager.download("selftest")
            self.assertEqual(server.handler.seen_ranges, ["bytes=123456-"])
        self.assertEqual(self.dest.read_bytes(), payload)

    def test_interrupted_download_resumes(self) -> None:
        payload = os.urandom(300_000)
        with _Server(payload, "truncated-once") as server:
            manager = self._manager(server.url, payload)
            manager.download("selftest")
            self.assertGreaterEqual(len(server.handler.seen_ranges), 2)
            self.assertTrue(server.handler.seen_ranges[1].startswith("bytes="))
        self.assertEqual(self.dest.read_bytes(), payload)

    def test_checksum_mismatch_is_rejected(self) -> None:
        payload = os.urandom(300_000)
        with _Server(payload, "wrong") as server:
            manager = self._manager(server.url, payload)
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest")
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.part.exists())

    def test_cancel_keeps_partial_file(self) -> None:
        payload = os.urandom(400_000)
        with _Server(payload, "slow") as server:
            manager = self._manager(server.url, payload)
            cancel = threading.Event()

            def progress(done, total, label):
                if done >= 8000:
                    cancel.set()

            with self.assertRaises(DownloadCancelled):
                manager.download("selftest", progress=progress, cancel=cancel)
        self.assertFalse(self.dest.exists())
        self.assertTrue(self.part.exists())
        self.assertGreater(len(self.part.read_bytes()), 0)

    def test_not_found_is_permanent_error(self) -> None:
        payload = b"x" * 1000
        with _Server(payload, "notfound") as server:
            manager = self._manager(server.url, payload)
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest")
            self.assertIn("404", str(ctx.exception))
            self.assertEqual(server.handler.state["requests"], 1)

    def test_missing_disk_space_message(self) -> None:
        payload = b"x" * 1000
        manager = self._manager("http://127.0.0.1:9/blob.bin", payload)
        fake = shutil.disk_usage(paths.ROOT)._replace(free=1024)
        with mock.patch("model_manager.manager.shutil.disk_usage", return_value=fake):
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest")
        message = str(ctx.exception)
        self.assertIn("Speicherplatz", message)
        self.assertIn("auf dem Laufwerk von RealTTS Portable.", message)
        self.assertNotIn(str(paths.ROOT), message)
        self.assertNotRegex(message, r"[A-Za-z]:[\\/]")
        self.assertNotIn("Users", message)
        self.assertFalse(self.dest.exists())

    def test_corrupt_oversized_response(self) -> None:
        payload = os.urandom(5000)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, sha=hashlib.sha256(payload).hexdigest(), size=4000)
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest")
        self.assertIn("größer", str(ctx.exception))
        self.assertFalse(self.dest.exists())

    def test_transient_open_error_keeps_part_for_resume(self) -> None:
        payload = os.urandom(300_000)
        existing = payload[:123_456]
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.part.write_bytes(existing)
        real_open = open

        def locked_open(file, mode="r", *args, **kwargs):
            if Path(file).resolve() == self.part.resolve() and any(flag in mode for flag in "wa"):
                raise PermissionError("Antivirus lock")
            return real_open(file, mode, *args, **kwargs)

        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            with mock.patch("builtins.open", side_effect=locked_open), \
                 mock.patch.object(Path, "unlink", side_effect=AssertionError("unlink must not be called")):
                with self.assertRaises(DownloadError) as ctx:
                    manager.download("selftest")
            self.assertIn("Schreibfehler", str(ctx.exception))
            self.assertTrue(self.part.exists())
            self.assertEqual(self.part.read_bytes(), existing)
            manager.download("selftest")
            self.assertEqual(server.handler.seen_ranges, ["bytes=123456-", "bytes=123456-"])
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())

    def test_transient_write_error_keeps_bytes_and_resumes(self) -> None:
        payload = os.urandom(300_000)
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        real_open = open
        writes = {"count": 0}

        class FlakyWriter:
            def __init__(self, handle):
                self._handle = handle

            def __enter__(self):
                self._handle.__enter__()
                return self

            def __exit__(self, *exc):
                return self._handle.__exit__(*exc)

            def write(self, data):
                writes["count"] += 1
                if writes["count"] > 1:
                    raise OSError("Datenträger voll")
                return self._handle.write(data)

            def __getattr__(self, name):
                return getattr(self._handle, name)

        def flaky_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if Path(file).resolve() == self.part.resolve() and any(flag in mode for flag in "wa"):
                return FlakyWriter(handle)
            return handle

        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload)
            with mock.patch.object(manager_module, "_NET_CHUNK", 16), \
                 mock.patch("builtins.open", side_effect=flaky_open), \
                 mock.patch.object(Path, "unlink", side_effect=AssertionError("unlink must not be called")):
                with self.assertRaises(DownloadError) as ctx:
                    manager.download("selftest")
            self.assertIn("Schreibfehler", str(ctx.exception))
            self.assertEqual(self.part.read_bytes(), payload[:16])
            manager.download("selftest")
            self.assertEqual(server.handler.seen_ranges, ["", "bytes=16-"])
        self.assertEqual(self.dest.read_bytes(), payload)
        self.assertFalse(self.part.exists())

    def test_corrupt_cleanup_unlink_failure_preserves_original_error(self) -> None:
        payload = os.urandom(5000)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, sha=hashlib.sha256(payload).hexdigest(), size=4000)
            with mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                with self.assertRaises(DownloadError) as ctx:
                    manager.download("selftest")
        self.assertIn("größer", str(ctx.exception))

    def test_checksum_cleanup_unlink_failure_preserves_original_error(self) -> None:
        payload = os.urandom(1000)
        with _Server(payload, "wrong") as server:
            manager = self._manager(server.url, payload)
            with mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                with self.assertRaises(DownloadError) as ctx:
                    manager.download("selftest")
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertTrue(self.part.exists())


class DownloadTlsTests(unittest.TestCase):
    def test_ssl_context_enforces_verification_and_loads_bundled_bundle(self) -> None:
        context = manager_module._ssl_context()
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertTrue(manager_module.CACERT_FILE.is_file())
        self.assertEqual(manager_module.CACERT_FILE.resolve(), (paths.APP_DIR / "cacert.pem").resolve())
        self.assertGreater(context.cert_store_stats()["x509_ca"], 100)
        text = manager_module.CACERT_FILE.read_text(encoding="utf-8", errors="replace")
        self.assertIn("BEGIN CERTIFICATE", text)
        self.assertGreaterEqual(text.count("BEGIN CERTIFICATE"), 100)

    def test_ssl_context_without_bundle_still_verifies_and_rejects_broken_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing-ca.pem"
            with mock.patch.object(manager_module, "CACERT_FILE", missing):
                context = manager_module._ssl_context()
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            broken = Path(tmp) / "broken-ca.pem"
            broken.write_text("not a certificate\n", encoding="ascii")
            with mock.patch.object(manager_module, "CACERT_FILE", broken):
                with self.assertRaises(DownloadError) as ctx:
                    manager_module._ssl_context()
            self.assertIn("CA-Bundle", str(ctx.exception))

    def test_open_url_uses_tls_context_for_https_and_plain_urlopen_for_http(self) -> None:
        sentinel_context = object()
        response = object()
        https_req = urllib.request.Request("https://github.com/example/file.zip")
        with mock.patch.object(manager_module, "_ssl_context", return_value=sentinel_context) as ctx, \
                mock.patch.object(manager_module, "_urlopen_https", return_value=response) as secure, \
                mock.patch.object(manager_module, "urlopen") as plain:
            self.assertIs(manager_module._open_url(https_req, 7.5), response)
            ctx.assert_called_once_with()
            secure.assert_called_once_with(https_req, 7.5, sentinel_context)
            plain.assert_not_called()
        http_req = urllib.request.Request("http://127.0.0.1:1234/blob.bin")
        with mock.patch.object(manager_module, "_ssl_context",
                               side_effect=AssertionError("no TLS context for http")), \
                mock.patch.object(manager_module, "urlopen", return_value=response) as plain:
            self.assertIs(manager_module._open_url(http_req, 6.0), response)
            plain.assert_called_once_with(http_req, timeout=6.0)

    def test_https_redirect_handler_blocks_http_and_allows_https(self) -> None:
        handler = manager_module._HttpsOnlyRedirectHandler()
        req = urllib.request.Request("https://github.com/example/file.zip")
        with self.assertRaises(DownloadError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.test/file.zip")
        self.assertIn("HTTPS", str(ctx.exception))
        redirected = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://objects.githubusercontent.com/example/file.zip",
        )
        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.full_url, "https://objects.githubusercontent.com/example/file.zip")


class ArchiveModelTests(_TempModelsTestCase):
    ARCHIVE_REL = "models/_selftest_archive/pkg.zip"
    DIR_REL = "models/_selftest_archive"
    MEMBERS = (
        ("pkg/bin/ffmpeg.exe", "ffmpeg.exe", b"ffmpeg-binary"),
        ("pkg/bin/ffprobe.exe", "ffprobe.exe", b"ffprobe-binary"),
    )

    def setUp(self) -> None:
        self.base = paths.resolve_relative(self.DIR_REL)
        shutil.rmtree(self.base, ignore_errors=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    @staticmethod
    def _zip(entries: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        return buffer.getvalue()

    def _archive(self) -> tuple[bytes, list[dict]]:
        payload = self._zip({member: data for member, _dest, data in self.MEMBERS})
        extract = [
            {
                "member": member,
                "path": f"{self.DIR_REL}/{dest}",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            for member, dest, data in self.MEMBERS
        ]
        return payload, extract

    def _manager(self, url: str, payload: bytes, extract: list[dict]) -> ModelManager:
        model = {
            "id": "selftest-archive", "engine": "ffmpeg", "category": "other",
            "name": "Archiv", "languages": [],
            "files": [{
                "path": self.ARCHIVE_REL, "url": url,
                "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                "extract": extract,
            }],
        }
        manager = ModelManager.__new__(ModelManager)
        manager._models = [model]
        manager._by_id = {"selftest-archive": model}
        return manager

    def test_archive_download_extracts_verifies_and_deletes(self) -> None:
        payload, extract = self._archive()
        progress: list[tuple[int, int, str]] = []
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, extract)
            before = manager.status("selftest-archive")
            self.assertFalse(before["installed"])
            self.assertEqual(manager.total_bytes(manager.get("selftest-archive")), len(payload))
            manager.download(
                "selftest-archive", progress=lambda done, total, label: progress.append((done, total, label)),
            )
            self.assertEqual(server.handler.state["requests"], 1)
        self.assertEqual((self.base / "ffmpeg.exe").read_bytes(), b"ffmpeg-binary")
        self.assertEqual((self.base / "ffprobe.exe").read_bytes(), b"ffprobe-binary")
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ["ffmpeg.exe", "ffprobe.exe"])
        self.assertFalse(paths.resolve_relative(self.ARCHIVE_REL).exists())
        self.assertFalse(ModelManager.part_file(self.ARCHIVE_REL).exists())
        status = manager.status("selftest-archive")
        self.assertTrue(status["installed"])
        self.assertEqual(status["have"], len(payload))
        ok, messages = manager.verify("selftest-archive")
        self.assertTrue(ok, messages)
        self.assertEqual(messages, ["ffmpeg.exe: OK", "ffprobe.exe: OK"])
        self.assertEqual(progress[-1][:2], (len(payload), len(payload)))
        self.assertIn("entpackt", progress[-1][2])
        manager.delete("selftest-archive")
        self.assertFalse(self.base.exists())

    def test_archive_resume_from_part_and_reuse_existing_archive(self) -> None:
        payload, extract = self._archive()
        split = len(payload) // 2
        self.base.mkdir(parents=True)
        part = ModelManager.part_file(self.ARCHIVE_REL)
        part.write_bytes(payload[:split])
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, extract)
            manager.download("selftest-archive")
            self.assertEqual(server.handler.seen_ranges, [f"bytes={split}-"])
        self.assertEqual((self.base / "ffmpeg.exe").read_bytes(), b"ffmpeg-binary")
        self.assertEqual((self.base / "ffprobe.exe").read_bytes(), b"ffprobe-binary")
        self.assertFalse(part.exists())

        # A complete verified archive left on disk is extracted without a network request.
        (self.base / "ffprobe.exe").unlink()
        archive = paths.resolve_relative(self.ARCHIVE_REL)
        archive.write_bytes(payload)
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, extract)
            self.assertFalse(manager.status("selftest-archive")["installed"])
            manager.download("selftest-archive")
            self.assertEqual(server.handler.state["requests"], 0)
        self.assertEqual((self.base / "ffprobe.exe").read_bytes(), b"ffprobe-binary")
        self.assertEqual((self.base / "ffmpeg.exe").read_bytes(), b"ffmpeg-binary")
        self.assertFalse(archive.exists())

    def test_archive_cancel_during_extraction_keeps_part_and_resumes(self) -> None:
        payload, extract = self._archive()
        cancel = threading.Event()

        def stop_after_first(done, total, label):
            if label.startswith("Entpackt und geprüft:"):
                cancel.set()

        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, extract)
            with self.assertRaises(DownloadCancelled):
                manager.download("selftest-archive", progress=stop_after_first, cancel=cancel)
            self.assertEqual(server.handler.state["requests"], 1)
            self.assertFalse((self.base / "ffmpeg.exe").exists())
            self.assertFalse((self.base / "ffprobe.exe").exists())
            self.assertFalse(any(p.name.endswith(".extract.tmp") for p in self.base.iterdir()))
            self.assertTrue(ModelManager.part_file(self.ARCHIVE_REL).exists())
            manager.download("selftest-archive")
            self.assertEqual(server.handler.state["requests"], 1)
        self.assertEqual((self.base / "ffmpeg.exe").read_bytes(), b"ffmpeg-binary")
        self.assertEqual((self.base / "ffprobe.exe").read_bytes(), b"ffprobe-binary")
        self.assertFalse(ModelManager.part_file(self.ARCHIVE_REL).exists())

    def test_archive_rejects_zip_slip_missing_member_and_bad_hash(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)
        with _Server(self._zip({"../evil.txt": b"evil"}), "ok") as server:
            payload = server.handler.payload
            extract = [{
                "member": "../evil.txt", "path": f"{self.DIR_REL}/evil.txt",
                "size": 4, "sha256": hashlib.sha256(b"evil").hexdigest(),
            }]
            manager = self._manager(server.url, payload, extract)
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest-archive")
            self.assertIn("Ungültiger Archiv-Eintrag", str(ctx.exception))
        self.assertFalse((self.base / "evil.txt").exists())
        self.assertFalse((self.base.parent / "evil.txt").exists())
        shutil.rmtree(self.base, ignore_errors=True)
        payload, extract = self._archive()
        missing = dict(extract[0], member="pkg/bin/missing.exe")
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, [missing])
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest-archive")
            self.assertIn("enthält die Datei", str(ctx.exception))
        self.assertFalse((self.base / "ffmpeg.exe").exists())
        self.assertFalse(any(p.name.endswith(".extract.tmp") for p in self.base.iterdir()))

        payload, extract = self._archive()
        bad = dict(extract[0], sha256=hashlib.sha256(b"other-binary").hexdigest())
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, [bad])
            with self.assertRaises(DownloadError) as ctx:
                manager.download("selftest-archive")
            self.assertIn("beschädigt", str(ctx.exception))
        self.assertFalse((self.base / "ffmpeg.exe").exists())
        self.assertFalse(any(p.name.endswith(".extract.tmp") for p in self.base.iterdir()))

    def test_archive_status_partial_verify_corrupt_and_redelete(self) -> None:
        payload, extract = self._archive()
        with _Server(payload, "ok") as server:
            manager = self._manager(server.url, payload, extract)
            manager.download("selftest-archive")
        (self.base / "ffmpeg.exe").write_bytes(b"X" * len(b"ffmpeg-binary"))
        ok, messages = manager.verify("selftest-archive")
        self.assertFalse(ok)
        self.assertTrue(any("ffmpeg.exe: SHA-256" in message for message in messages), messages)
        (self.base / "ffprobe.exe").unlink()
        status = manager.status("selftest-archive")
        self.assertFalse(status["installed"])
        self.assertGreater(status["have"], 0)
        manager.delete("selftest-archive")
        self.assertFalse(self.base.exists())


def _wav_bytes(seconds: float, rate: int = 24000, freq: float = 330.0) -> bytes:
    frames = bytearray()
    for i in range(int(seconds * rate)):
        value = int(0.25 * math.sin(2 * math.pi * freq * i / rate) * 32767)
        frames += struct.pack("<h", value)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


class SharedFilesDeleteTests(_TempModelsTestCase):
    def setUp(self) -> None:
        self.dir = paths.resolve_relative("models/_selftest_shared")
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def _manager(self, create_files: bool = True) -> ModelManager:
        shared = {"path": "models/_selftest_shared/tokenizer.bin", "url": "https://example.org/t", "size": 5, "sha256": "0" * 64}
        models = [
            {"id": "a", "engine": "qwen", "name": "A", "languages": ["de"],
             "files": [{"path": "models/_selftest_shared/a.bin", "url": "https://example.org/a", "size": 3, "sha256": "0" * 64}, dict(shared)]},
            {"id": "b", "engine": "qwen", "name": "B", "languages": ["de"],
             "files": [{"path": "models/_selftest_shared/b.bin", "url": "https://example.org/b", "size": 3, "sha256": "0" * 64}, dict(shared)]},
        ]
        if create_files:
            (self.dir / "tokenizer.bin").write_bytes(b"12345")
            (self.dir / "a.bin").write_bytes(b"aaa")
            (self.dir / "b.bin").write_bytes(b"bbb")
        manager = ModelManager.__new__(ModelManager)
        manager._models = models
        manager._by_id = {m["id"]: m for m in models}
        return manager

    def test_delete_keeps_shared_files_of_installed_models(self) -> None:
        manager = self._manager()
        manager.delete("a")
        self.assertFalse((self.dir / "a.bin").exists())
        self.assertTrue((self.dir / "b.bin").exists())
        self.assertTrue((self.dir / "tokenizer.bin").exists(), "gemeinsam genutzter Tokenizer muss erhalten bleiben")
        self.assertTrue(manager.status("b")["installed"])
        manager.delete("b")
        self.assertFalse((self.dir / "b.bin").exists())
        self.assertFalse((self.dir / "tokenizer.bin").exists())

    def test_delete_keeps_shared_file_of_partially_downloaded_model(self) -> None:
        manager = self._manager()
        (self.dir / "b.bin").unlink()
        (self.dir / "b.bin.part").write_bytes(b"bb")
        self.assertFalse(manager.status("b")["installed"])
        manager.delete("a")
        self.assertFalse((self.dir / "a.bin").exists())
        self.assertTrue((self.dir / "tokenizer.bin").exists(), "Tokenizer des Teil-Downloads muss erhalten bleiben")

    def test_delete_keeps_shared_part_of_partially_downloaded_model(self) -> None:
        manager = self._manager()
        (self.dir / "b.bin").unlink()
        (self.dir / "tokenizer.bin").unlink()
        (self.dir / "tokenizer.bin.part").write_bytes(b"12")
        self.assertFalse(manager.status("b")["installed"])
        manager.delete("a")
        self.assertFalse((self.dir / "a.bin").exists())
        self.assertTrue((self.dir / "tokenizer.bin.part").exists(), "Teil-Download des Tokenizers muss erhalten bleiben")

    def test_delete_after_restart_removes_shared_files(self) -> None:
        manager = self._manager()
        manager.delete("a")
        self.assertFalse((self.dir / "a.bin").exists())
        self.assertTrue((self.dir / "tokenizer.bin").exists(), "Tokenizer wird noch von B gebraucht")
        restarted = self._manager(create_files=False)
        restarted.delete("b")
        self.assertFalse((self.dir / "b.bin").exists())
        self.assertFalse((self.dir / "tokenizer.bin").exists(), "Tokenizer muss nach dem Löschen beider Modelle weg sein")


class CloneRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.created: list[str] = []
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        clone_dir = root / "voices" / "qwen" / "clones"
        clone_file = root / "voices" / "qwen" / "clones.json"

        def rel_tmp(path) -> str:
            return Path(os.path.relpath(Path(path).resolve(), root.resolve())).as_posix()

        def resolve_tmp(relative: str) -> Path:
            candidate = (root / relative).resolve()
            if candidate != root and root not in candidate.parents:
                raise ValueError(f"Pfad verlässt Testordner: {relative}")
            return candidate

        self._patches = [
            mock.patch.object(clones, "CLONES_DIR", clone_dir),
            mock.patch.object(clones, "CLONES_FILE", clone_file),
            mock.patch.object(clones, "rel", rel_tmp),
            mock.patch.object(clones, "resolve_relative", resolve_tmp),
        ]
        for patch in self._patches:
            patch.start()
        self._patches = list(self._patches)

    def tearDown(self) -> None:
        for clone_id in self.created:
            try:
                clones.delete_clone(clone_id)
            except Exception:  # noqa: BLE001
                pass
        for patch in self._patches:
            patch.stop()
        self._tmp.cleanup()

    def test_add_list_delete_and_adapter_voices(self) -> None:
        from engines.qwen_adapter import QwenAdapter

        entry = clones.add_clone("Teststimme", "Hallo, das ist ein Test.", "referenz.wav", _wav_bytes(1.2))
        self.created.append(entry["id"])
        self.assertTrue(Path(entry["abs_path"]).is_file())
        self.assertAlmostEqual(entry["duration_s"], 1.2, delta=0.05)
        listed = [c["id"] for c in clones.list_clones()]
        self.assertIn(entry["id"], listed)
        public = clones.public_clone(entry)
        self.assertNotIn("abs_path", public)
        self.assertEqual(public["name"], "Teststimme")
        self.assertAlmostEqual(public["speed"], 1.0)
        updated = clones.update_clone(entry["id"], speed=1.25, name="Teststimme Neu")
        self.assertEqual(updated["name"], "Teststimme Neu")
        self.assertAlmostEqual(clones.public_clone(updated)["speed"], 1.25)
        exported = clones.export_clone(entry["id"])
        self.assertEqual(exported["format"], "realtts-clone")
        self.assertEqual(exported["name"], "Teststimme Neu")
        self.assertAlmostEqual(exported["speed"], 1.25)
        self.assertTrue(exported["audio_base64"])
        imported = clones.import_clone(exported)
        self.created.append(imported["id"])
        self.assertNotEqual(imported["id"], entry["id"])
        self.assertEqual(imported["name"], "Teststimme Neu")
        self.assertEqual(imported["ref_text"], "Hallo, das ist ein Test.")
        self.assertAlmostEqual(clones.public_clone(imported)["speed"], 1.25)
        with self.assertRaises(CloneError) as ctx:
            clones.import_clone({"format": "etwas-anderes"})
        self.assertIn("realtts-clone", str(ctx.exception))
        clones.delete_clone(imported["id"])
        self.created.remove(imported["id"])

        models = {m["id"]: m for m in load_catalog(paths.CATALOG_FILE)}
        adapter = QwenAdapter(models["qwen3-tts-1.7b-base-q4"])
        voices = [v for v in adapter.list_voices() if v.id == f"clone:{entry['id']}:de"]
        self.assertEqual(len(voices), 1)
        self.assertEqual(voices[0].ref_text, "Hallo, das ist ein Test.")
        self.assertTrue(Path(voices[0].ref_audio).is_file())
        self.assertEqual(voices[0].language, "de")
        self.assertEqual(voices[0].language_name, "german")

        clones.delete_clone(entry["id"])
        self.created.remove(entry["id"])
        self.assertFalse(Path(entry["abs_path"]).exists())
        self.assertNotIn(entry["id"], [c["id"] for c in clones.list_clones()])

    def test_unreadable_registry_is_not_overwritten(self) -> None:
        clones.CLONES_FILE.parent.mkdir(parents=True, exist_ok=True)
        for broken in ('{"clones": [kaputt', '{"clones": "keine Liste"}', '[]'):
            with self.subTest(broken=broken):
                clones.CLONES_FILE.write_text(broken, encoding="utf-8")
                with self.assertRaises(CloneError):
                    clones.list_clones()
                with self.assertRaises(CloneError):
                    clones.add_clone("Teststimme", "", "referenz.wav", _wav_bytes(1.0))
                with self.assertRaises(CloneError):
                    clones.update_clone("clone-12345678", speed=1.2)
                with self.assertRaises(CloneError):
                    clones.delete_clone("clone-12345678")
                self.assertEqual(clones.CLONES_FILE.read_text(encoding="utf-8"), broken)

    def test_non_utf8_registry_file_is_reported_as_corrupt(self) -> None:
        clones.CLONES_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = '{"clones": [{"id": "clone-1", "name": "Grüße", "file": "a.wav"}]}'
        for data in (payload.encode("utf-16"), payload.encode("cp1252")):
            with self.subTest(encoding=len(data)):
                clones.CLONES_FILE.write_bytes(data)
                with self.assertRaises(CloneError) as ctx:
                    clones.list_clones()
                self.assertIn("konnte nicht gelesen werden", str(ctx.exception))
                with self.assertRaises(CloneError):
                    clones.add_clone("Teststimme", "", "referenz.wav", _wav_bytes(1.0))
                with self.assertRaises(CloneError):
                    clones.update_clone("clone-12345678", speed=1.2)
                with self.assertRaises(CloneError):
                    clones.delete_clone("clone-12345678")
                self.assertEqual(clones.CLONES_FILE.read_bytes(), data)

    def test_entry_without_name_is_ignored_and_public_clone_is_safe(self) -> None:
        valid = clones.add_clone("Gueltig", "", "a.wav", _wav_bytes(1.2))
        self.created.append(valid["id"])
        data = json.loads(clones.CLONES_FILE.read_text(encoding="utf-8"))
        data["clones"].append({"id": "clone-ohne-name", "file": valid["file"]})
        data["clones"].append({"id": "clone-leer-name", "name": "   ", "file": valid["file"]})
        clones.CLONES_FILE.write_text(json.dumps(data), encoding="utf-8")
        listed = clones.list_clones()
        self.assertEqual([c["id"] for c in listed], [valid["id"]])
        public = [clones.public_clone(c) for c in listed]
        self.assertEqual(public[0]["name"], "Gueltig")
        fallback = clones.public_clone({"id": "clone-ohne-name", "file": valid["file"]})
        self.assertEqual(fallback["name"], "clone-ohne-name")

    def test_invalid_saved_speeds_are_clamped_or_fallback(self) -> None:
        valid = clones.add_clone("Gueltig", "", "a.wav", _wav_bytes(1.2))
        self.created.append(valid["id"])
        data = json.loads(clones.CLONES_FILE.read_text(encoding="utf-8"))
        cases = [
            ("clone-bad-null", "Null", None, 1.0),
            ("clone-bad-text", "Text", "fast", 1.0),
            ("clone-bad-true", "BoolWahr", True, 1.0),
            ("clone-bad-false", "BoolFalsch", False, 1.0),
            ("clone-bad-high", "Hoch", 9.0, 2.0),
            ("clone-bad-low", "Niedrig", 0.1, 0.5),
            ("clone-good", "Gut", 1.25, 1.25),
        ]
        for clone_id, name, speed, _expected in cases:
            data["clones"].append({
                "id": clone_id, "name": name, "ref_text": "", "file": valid["file"], "speed": speed,
            })
        clones.CLONES_FILE.write_text(json.dumps(data), encoding="utf-8")
        listed = {entry["id"]: entry for entry in clones.list_clones()}
        for clone_id, _name, speed, expected in cases:
            with self.subTest(clone_id=clone_id):
                self.assertIn(clone_id, listed)
                self.assertAlmostEqual(listed[clone_id]["speed"], expected)
                self.assertAlmostEqual(clones.public_clone(listed[clone_id])["speed"], expected)
                self.assertAlmostEqual(
                    clones.public_clone({"id": clone_id, "speed": speed})["speed"], expected,
                )
        self.assertAlmostEqual(clones.export_clone("clone-bad-null")["speed"], 1.0)
        self.assertAlmostEqual(clones.export_clone("clone-bad-high")["speed"], 2.0)

    def test_failed_registry_save_removes_orphan_audio(self) -> None:
        existing = clones.add_clone("Bestehend", "", "a.wav", _wav_bytes(1.2))
        self.created.append(existing["id"])
        before = clones.CLONES_FILE.read_text(encoding="utf-8")
        with mock.patch.object(clones, "_save_registry", side_effect=OSError("Datenträger voll")):
            with self.assertRaises(OSError):
                clones.add_clone("Neu", "", "b.wav", _wav_bytes(1.2))
        self.assertEqual(clones.CLONES_FILE.read_text(encoding="utf-8"), before)
        files = sorted(path.name for path in clones.CLONES_DIR.iterdir())
        self.assertEqual(files, [Path(existing["abs_path"]).name])

    def test_validation_rules(self) -> None:
        wav = _wav_bytes(1.0)
        for name, transcript, filename, data, fragment in [
            ("", "", "a.wav", wav, "Namen"),
            ("X" * 41, "", "a.wav", wav, "40 Zeichen"),
            ("Test", "", "a.mp3", wav, "WAV"),
            ("Test", "", "a.wav", b"", "leer"),
            ("Test", "", "a.wav", _wav_bytes(0.3), "zu kurz"),
            ("Test", "", "a.wav", b"kein audio", "nicht gelesen"),
            ("Test", "x" * 2001, "a.wav", wav, "Transkript"),
        ]:
            with self.subTest(filename=filename, fragment=fragment):
                with self.assertRaises(CloneError) as ctx:
                    clones.add_clone(name, transcript, filename, data)
                self.assertIn(fragment, str(ctx.exception))
        with self.assertRaises(CloneError):
            clones.delete_clone("clone-gibtesnicht")


class DesignRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.created: list[str] = []
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(designs, "DESIGNS_FILE", Path(self._tmp.name) / "designs.json")
        self._patch.start()

    def tearDown(self) -> None:
        for design_id in self.created:
            try:
                designs.delete_design(design_id)
            except Exception:  # noqa: BLE001
                pass
        self._patch.stop()
        self._tmp.cleanup()

    def test_add_list_delete_and_persistence(self) -> None:
        instruction = "Eine warme, freundliche Erzählstimme mit ruhigem Tempo."
        entry = designs.add_design("Teststimme Warm", instruction)
        self.created.append(entry["id"])
        self.assertEqual(entry["instruction"], instruction)
        listed = designs.list_designs()
        self.assertTrue(any(d["id"] == entry["id"] and d["name"] == "Teststimme Warm" for d in listed))
        # stored as JSON inside the portable folder -> survives restarts
        stored = json.loads(designs.DESIGNS_FILE.read_text(encoding="utf-8"))
        self.assertTrue(any(d["id"] == entry["id"] for d in stored["designs"]))
        public = designs.public_design(entry)
        self.assertEqual(set(public), {"id", "name", "instruction", "speed", "engine", "created"})
        self.assertAlmostEqual(public["speed"], 1.0)
        self.assertEqual(public["engine"], "qwen")
        updated = designs.update_design(entry["id"], speed=1.3)
        self.assertAlmostEqual(updated["speed"], 1.3)
        omni = designs.add_design("Teststimme Omni", "female, low pitch", speed=1.1, engine="omnivoice")
        self.created.append(omni["id"])
        self.assertEqual(designs.public_design(omni)["engine"], "omnivoice")
        self.assertAlmostEqual(designs.public_design(omni)["speed"], 1.1)
        # The same name is allowed for a different engine, but not twice in the same engine.
        same_name_omni = designs.add_design("teststimme warm", "female, low pitch", engine="omnivoice")
        self.created.append(same_name_omni["id"])
        with self.assertRaises(DesignError) as ctx:
            designs.add_design("teststimme warm", "Andere Beschreibung.")
        self.assertIn("existiert bereits", str(ctx.exception))
        second = designs.add_design("Zweitname", "Beschreibung", engine="qwen")
        self.created.append(second["id"])
        with self.assertRaises(DesignError):
            designs.update_design(second["id"], name="teststimme warm")
        designs.delete_design(entry["id"])
        self.created.remove(entry["id"])
        self.assertFalse(any(d["id"] == entry["id"] for d in designs.list_designs()))
        with self.assertRaises(DesignError):
            designs.delete_design(entry["id"])

    def test_invalid_saved_speeds_are_clamped_or_fallback(self) -> None:
        cases = [
            ("design-bad-null", None, 1.0),
            ("design-bad-text", "fast", 1.0),
            ("design-bad-true", True, 1.0),
            ("design-bad-false", False, 1.0),
            ("design-bad-high", 9.0, 2.0),
            ("design-bad-low", 0.1, 0.5),
            ("design-good", 1.25, 1.25),
        ]
        payload = {"designs": [
            {"id": design_id, "name": design_id, "instruction": "Warm.", "speed": speed,
             "engine": "qwen", "created": ""}
            for design_id, speed, _expected in cases
        ]}
        designs.DESIGNS_FILE.parent.mkdir(parents=True, exist_ok=True)
        designs.DESIGNS_FILE.write_text(json.dumps(payload), encoding="utf-8")
        listed = {entry["id"]: entry for entry in designs.list_designs()}
        for design_id, speed, expected in cases:
            with self.subTest(design_id=design_id):
                self.assertIn(design_id, listed)
                self.assertAlmostEqual(listed[design_id]["speed"], expected)
                self.assertAlmostEqual(designs.public_design(listed[design_id])["speed"], expected)
                self.assertAlmostEqual(
                    designs.public_design({"id": design_id, "speed": speed})["speed"], expected,
                )

    def test_unreadable_registry_is_not_overwritten(self) -> None:
        designs.DESIGNS_FILE.parent.mkdir(parents=True, exist_ok=True)
        for broken in ('{kaputt', '{"designs": "keine Liste"}', '[]'):
            with self.subTest(broken=broken):
                designs.DESIGNS_FILE.write_text(broken, encoding="utf-8")
                with self.assertRaises(DesignError):
                    designs.list_designs()
                with self.assertRaises(DesignError):
                    designs.add_design("Teststimme", "Eine warme Stimme.")
                with self.assertRaises(DesignError):
                    designs.update_design("design-12345678", speed=1.2)
                with self.assertRaises(DesignError):
                    designs.delete_design("design-12345678")
                self.assertEqual(designs.DESIGNS_FILE.read_text(encoding="utf-8"), broken)

    def test_non_utf8_registry_file_is_reported_as_corrupt(self) -> None:
        designs.DESIGNS_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = '{"designs": [{"id": "design-1", "name": "Grüße", "instruction": "Warm."}]}'
        for data in (payload.encode("utf-16"), payload.encode("cp1252")):
            with self.subTest(encoding=len(data)):
                designs.DESIGNS_FILE.write_bytes(data)
                with self.assertRaises(DesignError) as ctx:
                    designs.list_designs()
                self.assertIn("konnte nicht gelesen werden", str(ctx.exception))
                with self.assertRaises(DesignError):
                    designs.add_design("Teststimme", "Eine warme Stimme.")
                with self.assertRaises(DesignError):
                    designs.update_design("design-12345678", speed=1.2)
                with self.assertRaises(DesignError):
                    designs.delete_design("design-12345678")
                self.assertEqual(designs.DESIGNS_FILE.read_bytes(), data)

    def test_validation_rules(self) -> None:
        for name, instruction, fragment in [
            ("", "Eine warme Stimme.", "Namen"),
            ("Teststimme " + "X" * 40, "Eine warme Stimme.", "40 Zeichen"),
            ("Teststimme Leer", "   ", "Stimmbeschreibung"),
            ("Teststimme Lang", "x" * 601, "600 Zeichen"),
        ]:
            with self.subTest(fragment=fragment):
                with self.assertRaises(DesignError) as ctx:
                    designs.add_design(name, instruction)
                self.assertIn(fragment, str(ctx.exception))


class HardwareTests(unittest.TestCase):
    def test_missing_nvidia_message_keeps_omnivoice_neutral(self) -> None:
        with mock.patch("core.hardware.subprocess.run", side_effect=FileNotFoundError()):
            gpu = hardware.detect_gpu()
        self.assertFalse(gpu.available)
        self.assertIn("NVIDIA", gpu.summary())
        self.assertIn("Piper", gpu.summary())
        self.assertIn("OmniVoice", gpu.summary())
        self.assertIn("Vulkan", gpu.error)


# --------------------------------------------------------------------------- config
class ConfigTests(unittest.TestCase):
    @staticmethod
    def _paths(tmp: str) -> tuple[Path, Path]:
        return Path(tmp) / "config" / "config.yaml", Path(tmp) / "config" / "access_token.txt"

    def test_missing_file_writes_defaults_and_token_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg = load_config(cfg_path, token_path)
            self.assertTrue(cfg_path.is_file())
            self.assertIn("server-mode: false", cfg_path.read_text(encoding="utf-8"))
            self.assertFalse(cfg.server_mode)
            self.assertEqual(cfg.bind, "0.0.0.0")
            self.assertEqual(cfg.port, 8765)
            self.assertTrue(cfg.open_browser)
            self.assertEqual(cfg.path, cfg_path)
            self.assertGreaterEqual(len(cfg.access_token), 12)
            self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)
            again = load_config(cfg_path, token_path)
            self.assertEqual(again.access_token, cfg.access_token)
            self.assertFalse(again.server_mode)
            self.assertEqual(again.port, 8765)

    def test_custom_values_and_token_from_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text(
                'server-mode: true\nbind: "127.0.0.1"\nport: 9001\n'
                'access-token: "yaml-token-123456"\nopen-browser: false\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, token_path)
            self.assertTrue(cfg.server_mode)
            self.assertEqual(cfg.bind, "127.0.0.1")
            self.assertEqual(cfg.port, 9001)
            self.assertEqual(cfg.access_token, "yaml-token-123456")
            self.assertFalse(cfg.open_browser)
            self.assertFalse(token_path.exists())

    def test_string_booleans_and_invalid_port_fall_back(self) -> None:
        for raw, expected in [
            ("yes", True), ("nein", False), ("on", True), ("off", False),
            ("1", True), ("0", False), ("ja", True), ("aus", False),
        ]:
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(
                    f'server-mode: "{raw}"\nopen-browser: "{raw}"\n', encoding="utf-8",
                )
                cfg = load_config(cfg_path, token_path)
                self.assertIs(cfg.server_mode, expected)
                self.assertIs(cfg.open_browser, expected)
        for port_text in ("99999", "-1", "abc"):
            with self.subTest(port=port_text), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(f"port: {port_text}\n", encoding="utf-8")
                cfg = load_config(cfg_path, token_path)
                self.assertEqual(cfg.port, 8765)

    def test_local_host_for_fixed_bind_address(self) -> None:
        import main as app_main

        self.assertEqual(app_main._local_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(app_main._local_host("::"), "127.0.0.1")
        self.assertEqual(app_main._local_host(""), "127.0.0.1")
        self.assertEqual(app_main._local_host("192.168.1.20"), "192.168.1.20")
        self.assertEqual(app_main._local_host("127.0.0.1"), "127.0.0.1")

    def test_non_utf8_config_falls_back_to_defaults(self) -> None:
        payload = (
            'server-mode: true\n# Grüße\nbind: "127.0.0.1"\nport: 9001\n'
            'access-token: "yaml-token-123456"\nopen-browser: false\n'
        )
        for data in (payload.encode("utf-16"), payload.encode("cp1252")):
            with self.subTest(encoding=len(data)), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_bytes(data)
                with self.assertLogs(level="WARNING") as logs:
                    cfg = load_config(cfg_path, token_path)
                self.assertFalse(cfg.server_mode)
                self.assertEqual(cfg.bind, "0.0.0.0")
                self.assertEqual(cfg.port, 8765)
                self.assertTrue(cfg.open_browser)
                self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
                self.assertGreaterEqual(len(cfg.access_token), 12)
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)
                self.assertIn("config.yaml", "\n".join(logs.output))
                self.assertEqual(cfg_path.read_bytes(), data)

    def test_non_utf8_token_file_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text('access-token: ""\n', encoding="utf-8")
            token_path.write_bytes("token-mit-umlaut-123456\n".encode("utf-16"))
            cfg = load_config(cfg_path, token_path)
            self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
            self.assertGreaterEqual(len(cfg.access_token), 12)
            self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)

    def test_invalid_configured_tokens_fall_back_to_valid_token_file(self) -> None:
        invalid_tokens = [
            'bad"quote', "emoji😀", "space token", "tab\ttoken", "ctrl\x01token", "ümlaut",
            "a", "12345678901",
        ]
        for raw in invalid_tokens:
            with self.subTest(token=raw), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(
                    f"access-token: {json.dumps(raw, ensure_ascii=False)}\n", encoding="utf-8",
                )
                token_path.write_text("file-token-1234567890\n", encoding="utf-8")
                with self.assertLogs(level="WARNING") as logs:
                    cfg = load_config(cfg_path, token_path)
                self.assertEqual(cfg.access_token, "file-token-1234567890")
                self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)
                self.assertIn("Ungültiges Zugriffstoken", "\n".join(logs.output))

    def test_valid_configured_token_is_preserved_without_touching_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text('access-token: "yaml-token-123456"\n', encoding="utf-8")
            token_path.write_text("file-token-1234567890\n", encoding="utf-8")
            cfg = load_config(cfg_path, token_path)
            self.assertEqual(cfg.access_token, "yaml-token-123456")
            self.assertEqual(token_path.read_text(encoding="utf-8").strip(), "file-token-1234567890")

    def test_configured_token_requires_minimum_length_and_string_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text('access-token: "123456789012"\n', encoding="utf-8")
            cfg = load_config(cfg_path, token_path)
            self.assertEqual(cfg.access_token, "123456789012")
            self.assertFalse(token_path.exists())
        invalid_yaml = [
            ('"a"', "a"),
            ('"12345678901"', "12345678901"),
            ("1234", "1234"),
            ("1234567890123", "1234567890123"),
            ('["token-123456"]', "token-123456"),
            ("true", "True"),
            ("null", "None"),
        ]
        for yaml_value, rejected in invalid_yaml:
            with self.subTest(yaml_value=yaml_value), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(f"access-token: {yaml_value}\n", encoding="utf-8")
                token_path.write_text("file-token-1234567890\n", encoding="utf-8")
                with self.assertLogs(level="WARNING"):
                    cfg = load_config(cfg_path, token_path)
                self.assertEqual(cfg.access_token, "file-token-1234567890")
                self.assertNotEqual(cfg.access_token, rejected)
                self.assertEqual(
                    token_path.read_text(encoding="utf-8").strip(), "file-token-1234567890",
                )
        for yaml_value, rejected in [
            ('"a"', "a"),
            ("1234", "1234"),
            ("1234567890123", "1234567890123"),
            ('["token-123456"]', "token-123456"),
            ("true", "True"),
            ("null", "None"),
        ]:
            with self.subTest(generate=yaml_value), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(f"access-token: {yaml_value}\n", encoding="utf-8")
                with self.assertLogs(level="WARNING"):
                    cfg = load_config(cfg_path, token_path)
                self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
                self.assertGreaterEqual(len(cfg.access_token), 12)
                self.assertNotEqual(cfg.access_token, rejected)
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)

    def test_token_file_short_or_invalid_is_replaced(self) -> None:
        for existing in ("a", "short", "12345678901", 'bad"token', "ümlaut-token-123456"):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text('access-token: ""\n', encoding="utf-8")
                token_path.write_text(existing, encoding="utf-8")
                with self.assertLogs(level="WARNING") as logs:
                    cfg = load_config(cfg_path, token_path)
                self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
                self.assertGreaterEqual(len(cfg.access_token), 12)
                self.assertNotEqual(cfg.access_token, existing)
                self.assertIn("Ungültiges Zugriffstoken", "\n".join(logs.output))
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)

    def test_valid_token_file_at_minimum_length_is_reused(self) -> None:
        token = "b" * 12
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path, token_path = self._paths(tmp)
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text('access-token: ""\n', encoding="utf-8")
            token_path.write_text(token, encoding="utf-8")
            cfg = load_config(cfg_path, token_path)
            self.assertEqual(cfg.access_token, token)
            self.assertEqual(token_path.read_text(encoding="utf-8").strip(), token)

    def test_invalid_configured_token_regenerates_when_no_valid_token_file_exists(self) -> None:
        cases = [
            ('bad"quote', None),
            ("emoji😀", 'bad"token'),
            ("space token", "emoji😀"),
            ("ctrl\x01token", "short"),
            ("ümlaut", ""),
        ]
        for raw, file_content in cases:
            with self.subTest(token=raw, token_file=file_content), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(
                    f"access-token: {json.dumps(raw, ensure_ascii=False)}\n", encoding="utf-8",
                )
                if file_content is not None:
                    token_path.write_text(file_content, encoding="utf-8")
                with self.assertLogs(level="WARNING"):
                    cfg = load_config(cfg_path, token_path)
                self.assertRegex(cfg.access_token, r"^[A-Za-z0-9_-]+$")
                self.assertGreaterEqual(len(cfg.access_token), 12)
                self.assertNotEqual(cfg.access_token, raw.strip())
                if file_content is not None:
                    self.assertNotEqual(cfg.access_token, file_content.strip())
                self.assertEqual(token_path.read_text(encoding="utf-8").strip(), cfg.access_token)

    def test_corrupt_yaml_falls_back_to_defaults(self) -> None:
        for broken in ("server-mode: [kaputt\nport: {", "- nur\n- eine Liste\n", "access-token: [kaputt"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as tmp:
                cfg_path, token_path = self._paths(tmp)
                cfg_path.parent.mkdir(parents=True)
                cfg_path.write_text(broken, encoding="utf-8")
                cfg = load_config(cfg_path, token_path)
                self.assertFalse(cfg.server_mode)
                self.assertEqual(cfg.bind, "0.0.0.0")
                self.assertEqual(cfg.port, 8765)
                self.assertTrue(cfg.open_browser)
                self.assertGreaterEqual(len(cfg.access_token), 12)
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), broken)


class VoiceLibraryErrorTests(unittest.TestCase):
    def test_non_utf8_voice_registries_surface_errors_without_raising(self) -> None:
        from web.service import AppService

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clone_file = root / "clones.json"
            design_file = root / "designs.json"
            pron_file = root / "pronunciation.json"
            for path, payload in (
                (clone_file, {"clones": []}),
                (design_file, {"designs": []}),
                (pron_file, {"entries": []}),
            ):
                path.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-16"))
            service = AppService.__new__(AppService)
            service._lock = threading.RLock()
            service._clones_cache = None
            service._clones_error = None
            service._designs_cache = None
            service._designs_error = None
            service._pronunciation_cache = None
            service._pronunciation_error = None
            service._voices_errors = {}
            service._warn_times = {}
            with mock.patch.object(clones, "CLONES_FILE", clone_file), \
                    mock.patch.object(designs, "DESIGNS_FILE", design_file), \
                    mock.patch.object(pronunciation, "PRONUNCIATION_FILE", pron_file):
                error = service._voice_library_error_locked()
            self.assertIsNotNone(error)
            self.assertIn("konnte nicht gelesen werden", error)


# --------------------------------------------------------------------------- chunk processor
class ChunkProcessorTests(unittest.TestCase):
    @staticmethod
    def _run(pcm: bytes, rate: int, speed: float, step: int = 4096) -> bytes:
        processor = audio.ChunkProcessor(speed)
        pieces = [processor.process(pcm[pos:pos + step], rate) for pos in range(0, len(pcm), step)]
        pieces.append(processor.flush())
        return b"".join(pieces)

    def test_24k_input_at_speed_1_is_unchanged(self) -> None:
        pcm = _sine_pcm(0.5, 24000)
        processor = audio.ChunkProcessor(1.0)
        self.assertEqual(processor.process(pcm[:24000], 24000), pcm[:24000])
        self.assertEqual(processor.process(pcm[24000:], 24000), pcm[24000:])
        self.assertEqual(processor.flush(), b"")

    def test_resamples_22050_to_24000(self) -> None:
        import numpy as np

        pcm = _sine_pcm(1.0, 22050, 440.0)
        out = self._run(pcm, 22050, 1.0)
        self.assertAlmostEqual(audio.pcm_duration(out, 24000), 1.0, delta=0.02)
        samples = np.frombuffer(out, dtype="<i2").astype(np.float32)
        crossings = np.sum((samples[:-1] <= 0) & (samples[1:] > 0))
        hz = crossings / (len(samples) / 24000.0)
        self.assertAlmostEqual(hz, 440.0, delta=12.0)

    def test_speed_1_5_shortens_total_duration(self) -> None:
        pcm = _sine_pcm(2.0, 24000, 330.0)
        out = self._run(pcm, 24000, 1.5)
        self.assertAlmostEqual(audio.pcm_duration(out, 24000), 2.0 / 1.5, delta=0.08)

    def test_speed_1_25_and_0_75(self) -> None:
        pcm = _sine_pcm(2.0, 24000, 330.0)
        for speed in (1.25, 0.75):
            with self.subTest(speed=speed):
                out = self._run(pcm, 24000, speed)
                actual = audio.pcm_duration(out, 24000)
                self.assertAlmostEqual(actual, 2.0 / speed, delta=0.08, msg=f"speed {speed}: {actual}")

    def test_flush_returns_tail_once(self) -> None:
        pcm = _sine_pcm(1.0, 24000, 330.0)
        processor = audio.ChunkProcessor(1.5)
        first = processor.process(pcm, 24000)
        tail = processor.flush()
        self.assertTrue(first)
        self.assertTrue(tail)
        self.assertEqual(processor.flush(), b"")
        self.assertAlmostEqual(audio.pcm_duration(first + tail, 24000), 1.0 / 1.5, delta=0.08)

    def test_live_speed_change_and_clamp(self) -> None:
        pcm = _sine_pcm(1.0, 24000, 330.0)
        processor = audio.ChunkProcessor(1.0)
        self.assertEqual(processor.speed, 1.0)
        first = processor.process(pcm[:24000], 24000)
        processor.set_speed(1.5)
        self.assertEqual(processor.speed, 1.5)
        second = processor.process(pcm[24000:], 24000)
        tail = processor.flush()
        self.assertTrue(first)
        self.assertAlmostEqual(audio.pcm_duration(second + tail, 24000), 0.5 / 1.5, delta=0.06)
        processor.set_speed(99.0)
        self.assertEqual(processor.speed, 2.0)
        processor.set_speed(0.01)
        self.assertEqual(processor.speed, 0.5)


# --------------------------------------------------------------------------- audio feed
class AudioFeedTests(unittest.TestCase):
    @staticmethod
    def _pcm(seconds: float = 0.05, rate: int = 24000, value: int = 1000) -> bytes:
        return struct.pack("<h", value) * int(round(seconds * rate))

    def test_order_seq_and_after_seq(self) -> None:
        feed = AudioFeed("u1")
        self.assertIsNone(feed.first_fetch_time)
        a, b, c = struct.pack("<h", 1), struct.pack("<h", 2), struct.pack("<h", 3)
        for chunk in (a, b, c):
            self.assertTrue(feed.push(chunk, 24000))
        self.assertIsNone(feed.first_fetch_time)
        r1 = feed.next_chunk(0, 0.1)
        self.assertEqual(
            (r1["seq"], r1["pcm"], r1["sample_rate"], r1["done"], r1["pending"], r1["stale"]),
            (1, a, 24000, False, False, False),
        )
        self.assertIsNotNone(feed.first_fetch_time)
        r2 = feed.next_chunk(1, 0.1)
        self.assertEqual((r2["seq"], r2["pcm"]), (2, b))
        r3 = feed.next_chunk(2, 0.1)
        self.assertEqual((r3["seq"], r3["pcm"]), (3, c))
        r4 = feed.next_chunk(3, 0.05)
        self.assertTrue(r4["pending"])
        self.assertFalse(r4["done"])
        self.assertFalse(r4["stale"])

    def test_after_seq_skips_older_chunks(self) -> None:
        feed = AudioFeed("u2")
        for value in range(4):
            feed.push(struct.pack("<h", value), 24000)
        result = feed.next_chunk(2, 0.1)
        self.assertEqual(result["seq"], 3)
        self.assertEqual(result["pcm"], struct.pack("<h", 2))
        self.assertAlmostEqual(feed.buffered_seconds(), 1 / 24000.0, delta=1e-6)

    def test_pending_timeout_does_not_set_first_fetch(self) -> None:
        feed = AudioFeed("u3")
        result = feed.next_chunk(0, 0.05)
        self.assertTrue(result["pending"])
        self.assertFalse(result["done"])
        self.assertFalse(result["stale"])
        self.assertIsNone(feed.first_fetch_time)

    def test_close_returns_done_after_queued_chunks(self) -> None:
        feed = AudioFeed("u4")
        chunk = self._pcm(0.01)
        feed.push(chunk, 24000)
        feed.close()
        first = feed.next_chunk(0, 0.1)
        self.assertEqual((first["seq"], first["pcm"]), (1, chunk))
        done = feed.next_chunk(1, 0.1)
        self.assertTrue(done["done"])
        self.assertFalse(done["pending"])
        self.assertFalse(done["cancelled"])
        self.assertEqual(done["error"], "")
        self.assertFalse(feed.push(chunk, 24000))

    def test_cancel_clears_queue_and_reports_cancelled(self) -> None:
        feed = AudioFeed("u5")
        feed.push(self._pcm(0.01), 24000)
        feed.push(self._pcm(0.01), 24000)
        feed.cancel()
        self.assertEqual(feed.buffered_seconds(), 0.0)
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["pending"])
        self.assertIsNone(feed.first_fetch_time)
        self.assertFalse(feed.push(self._pcm(0.01), 24000))

    def test_error_is_passed_through_and_clears_queue(self) -> None:
        feed = AudioFeed("u6")
        feed.push(self._pcm(0.01), 24000)
        feed.close(error="Synthese kaputt")
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertEqual(result["error"], "Synthese kaputt")
        self.assertFalse(result["cancelled"])
        feed2 = AudioFeed("u7")
        feed2.push(self._pcm(0.01), 24000)
        feed2.close(cancelled=True, error="abgebrochen")
        result2 = feed2.next_chunk(0, 0.1)
        self.assertTrue(result2["done"])
        self.assertTrue(result2["cancelled"])
        self.assertEqual(result2["error"], "abgebrochen")

    def test_backpressure_blocks_producer_until_consumed(self) -> None:
        feed = AudioFeed("u8", max_buffer_seconds=0.1)
        chunk = self._pcm(0.05)
        # A chunk larger than the buffer is still accepted while the queue is empty.
        self.assertTrue(AudioFeed("u8b", max_buffer_seconds=0.01).push(self._pcm(0.1), 24000))
        self.assertTrue(feed.push(chunk, 24000))
        self.assertTrue(feed.push(chunk, 24000))
        self.assertGreaterEqual(feed.buffered_seconds(), 0.1 - 1e-9)
        outcome: dict = {}

        def producer() -> None:
            started = time.monotonic()
            outcome["ok"] = feed.push(chunk, 24000)
            outcome["waited"] = time.monotonic() - started

        thread = threading.Thread(target=producer, daemon=True)
        thread.start()
        time.sleep(0.25)
        self.assertTrue(thread.is_alive(), "push muss bei vollem Puffer blockieren")
        first = feed.next_chunk(0, 0.5)
        self.assertEqual(first["seq"], 1)
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome["ok"])
        self.assertGreaterEqual(outcome["waited"], 0.2)
        second = feed.next_chunk(1, 0.5)
        third = feed.next_chunk(2, 0.5)
        self.assertEqual((second["seq"], third["seq"]), (2, 3))

    def test_blocked_push_unblocks_on_cancel(self) -> None:
        feed = AudioFeed("u9", max_buffer_seconds=0.1)
        chunk = self._pcm(0.05)
        feed.push(chunk, 24000)
        feed.push(chunk, 24000)
        outcome: dict = {}

        def producer() -> None:
            outcome["ok"] = feed.push(chunk, 24000)

        thread = threading.Thread(target=producer, daemon=True)
        thread.start()
        time.sleep(0.15)
        self.assertTrue(thread.is_alive())
        feed.cancel()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertIs(outcome.get("ok"), False)
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertTrue(result["cancelled"])

    def test_no_consumer_timeout_cancels_blocked_push(self) -> None:
        feed = AudioFeed("u9b", max_buffer_seconds=0.05, consumer_timeout=0.15)
        chunk = self._pcm(0.05)
        self.assertTrue(feed.push(chunk, 24000))
        started = time.monotonic()
        self.assertFalse(feed.push(chunk, 24000))
        self.assertGreaterEqual(time.monotonic() - started, 0.1)
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertTrue(result["cancelled"])
        self.assertIn("abgerufen", result["error"])
        self.assertEqual(feed.buffered_seconds(), 0.0)

    def test_paused_feed_does_not_time_out(self) -> None:
        paused = {"value": True}
        feed = AudioFeed("u9c", max_buffer_seconds=0.05, consumer_timeout=0.1,
                         is_paused=lambda: paused["value"])
        chunk = self._pcm(0.05)
        self.assertTrue(feed.push(chunk, 24000))
        outcome: dict = {}

        def producer() -> None:
            outcome["ok"] = feed.push(chunk, 24000)

        thread = threading.Thread(target=producer, daemon=True)
        thread.start()
        time.sleep(0.25)
        self.assertTrue(thread.is_alive(), "pausierte Wiedergabe darf nicht als Client-Verlust gelten")
        paused["value"] = False
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertIs(outcome.get("ok"), False)
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertTrue(result["cancelled"])

    def test_paused_feed_expires_after_paused_grace(self) -> None:
        feed = AudioFeed("u-paused-grace", max_buffer_seconds=0.05, consumer_timeout=10.0,
                         is_paused=lambda: True, paused_grace=0.1)
        chunk = self._pcm(0.05)
        self.assertTrue(feed.push(chunk, 24000))
        started = time.monotonic()
        self.assertFalse(feed.push(chunk, 24000))
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.08)
        self.assertLess(elapsed, 2.0)
        result = feed.next_chunk(0, 0.1)
        self.assertTrue(result["done"])
        self.assertTrue(result["cancelled"])
        self.assertEqual(feed.buffered_seconds(), 0.0)

    def test_unpausing_restarts_consumer_timeout(self) -> None:
        paused = {"value": True}
        feed = AudioFeed("u-unpause", max_buffer_seconds=0.05, consumer_timeout=0.4,
                         is_paused=lambda: paused["value"], paused_grace=5.0)
        chunk = self._pcm(0.05)
        self.assertTrue(feed.push(chunk, 24000))
        outcome: dict = {}

        def producer() -> None:
            outcome["ok"] = feed.push(chunk, 24000)

        thread = threading.Thread(target=producer, daemon=True)
        thread.start()
        time.sleep(0.6)  # longer than consumer_timeout, but within paused_grace
        self.assertTrue(thread.is_alive())
        paused["value"] = False
        time.sleep(0.15)  # shorter than consumer_timeout after unpausing
        self.assertTrue(thread.is_alive(), "Consumer-Timeout muss nach dem Fortsetzen neu starten")
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertIs(outcome.get("ok"), False)

    def test_encode_chunk_response(self) -> None:
        import base64

        feed = AudioFeed("u10")
        pcm = struct.pack("<4h", 123, -456, 789, -321)
        feed.push(pcm, 24000)
        encoded = encode_chunk_response(feed.next_chunk(0, 0.1))
        self.assertEqual(encoded["ok"], True)
        self.assertFalse(encoded["done"])
        self.assertFalse(encoded["pending"])
        self.assertFalse(encoded["stale"])
        self.assertEqual(encoded["seq"], 1)
        self.assertEqual(encoded["sample_rate"], 24000)
        self.assertEqual(base64.b64decode(encoded["pcm"]), pcm)
        pending = encode_chunk_response(feed.next_chunk(1, 0.01))
        self.assertEqual((pending["ok"], pending["pending"], pending["done"], pending["stale"]), (True, True, False, False))
        stale = encode_chunk_response({"stale": True, "done": True, "pending": False})
        self.assertEqual((stale["ok"], stale["stale"], stale["done"], stale["pending"]), (True, True, True, False))
        meta = {"index": 2, "start": 10, "end": 25, "text": "Ein Satz."}
        feed2 = AudioFeed("u11")
        feed2.push(pcm, 24000, meta)
        encoded_meta = encode_chunk_response(feed2.next_chunk(0, 0.1))
        self.assertEqual(encoded_meta["segment"], meta)
        done = encode_chunk_response({"done": True, "pending": False, "stale": False, "cancelled": True, "error": "kaputt"})
        self.assertEqual(
            (done["ok"], done["done"], done["pending"], done["stale"], done["cancelled"], done["error"]),
            (True, True, False, False, True, "kaputt"),
        )


class _FakeEngine:
    engine_id = "fake"
    load_started = threading.Event()
    load_gate: threading.Event | None = None
    raise_on_cancel = False
    last_load_cancel: threading.Event | None = None
    unload_started = threading.Event()
    unload_gate: threading.Event | None = None
    unloaded = threading.Event()
    chunk_count = 4
    delay = 0.0

    def __init__(self, model: dict) -> None:
        self.model = model

    def list_voices(self) -> list[Voice]:
        return [Voice(id="fake:de", label="Fake", language="de", language_name="german")]

    def load(self, root, cancel=None) -> None:
        type(self).last_load_cancel = cancel
        type(self).load_started.set()
        gate = type(self).load_gate
        if gate is not None:
            gate.wait(5.0)
        if type(self).raise_on_cancel and cancel is not None and cancel.is_set():
            raise RuntimeError("Modellladen abgebrochen")

    def synthesize_stream(self, text: str, voice: Voice, cancel: threading.Event, instruct: str = ""):
        for _ in range(type(self).chunk_count):
            if cancel.is_set():
                return
            if type(self).delay:
                time.sleep(type(self).delay)
            yield AudioChunk(pcm=b"\x01\x00" * 2400, sample_rate=24000)

    def stop(self) -> None:
        pass

    def unload(self) -> None:
        type(self).unload_started.set()
        gate = type(self).unload_gate
        if gate is not None:
            gate.wait(5.0)
        type(self).unloaded.set()


class PronunciationDictionaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(
            pronunciation, "PRONUNCIATION_FILE", Path(self._tmp.name) / "pronunciation.json"
        )
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_add_list_delete_export_import(self) -> None:
        entry = pronunciation.add_entry("SQL", "Sequel", case_sensitive=True)
        self.assertEqual(entry["word"], "SQL")
        self.assertTrue(entry["case_sensitive"])
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("sql", "anders")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("", "x")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("x", " ")
        exported = pronunciation.export_data()
        self.assertEqual(exported["format"], "realtts-pronunciation")
        self.assertEqual(exported["entries"][0]["word"], "SQL")
        pronunciation.delete_entry(entry["id"])
        self.assertEqual(pronunciation.list_entries(), [])
        imported = pronunciation.import_data(exported)
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]["word"], "SQL")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.import_data({"format": "wrong", "entries": []})
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.import_data({"entries": [{"word": "a", "replacement": "b"}, {"word": "A", "replacement": "c"}]})

    def test_non_utf8_dictionary_file_is_reported_as_corrupt(self) -> None:
        path = pronunciation.PRONUNCIATION_FILE
        payload = '{"entries": [{"id": "pron-1", "word": "Grüße", "replacement": "Grüsse"}]}'
        for data in (payload.encode("utf-16"), payload.encode("cp1252")):
            with self.subTest(encoding=len(data)):
                path.write_bytes(data)
                with self.assertRaises(pronunciation.PronunciationError) as ctx:
                    pronunciation.list_entries()
                self.assertIn("konnte nicht gelesen werden", str(ctx.exception))
                with self.assertRaises(pronunciation.PronunciationError):
                    pronunciation.add_entry("Test", "Test")
                self.assertEqual(path.read_bytes(), data)

    def test_case_sensitive_rules_with_different_case_coexist(self) -> None:
        upper = pronunciation.add_entry("US", "U S", case_sensitive=True)
        lower = pronunciation.add_entry("us", "uns", case_sensitive=True)
        self.assertEqual([e["word"] for e in pronunciation.list_entries()], ["US", "us"])
        self.assertEqual((upper["word"], lower["word"]), ("US", "us"))
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("US", "anders", case_sensitive=True)
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("Us", "anders", case_sensitive=False)
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("US", "anders", case_sensitive=False)
        exported = pronunciation.export_data()
        self.assertEqual([e["word"] for e in exported["entries"]], ["US", "us"])
        self.assertEqual(
            exported["entries"],
            [
                {"word": "US", "replacement": "U S", "case_sensitive": True},
                {"word": "us", "replacement": "uns", "case_sensitive": True},
            ],
        )

    def test_case_insensitive_rule_conflicts_with_case_sensitive_entry(self) -> None:
        pronunciation.add_entry("Abc", "x", case_sensitive=False)
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("abc", "y", case_sensitive=True)
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("ABC", "z", case_sensitive=False)

    def test_import_allows_case_sensitive_variants_and_rejects_conflicts(self) -> None:
        imported = pronunciation.import_data({
            "format": "realtts-pronunciation",
            "version": 1,
            "entries": [
                {"word": "US", "replacement": "U S", "case_sensitive": True},
                {"word": "us", "replacement": "uns", "case_sensitive": True},
            ],
        })
        self.assertEqual(
            [(e["word"], e["replacement"], e["case_sensitive"]) for e in imported],
            [("US", "U S", True), ("us", "uns", True)],
        )
        conflicting = [
            [
                {"word": "US", "replacement": "U S", "case_sensitive": True},
                {"word": "us", "replacement": "uns", "case_sensitive": False},
            ],
            [
                {"word": "US", "replacement": "U S", "case_sensitive": False},
                {"word": "us", "replacement": "uns", "case_sensitive": True},
            ],
            [
                {"word": "US", "replacement": "U S"},
                {"word": "us", "replacement": "uns"},
            ],
            [
                {"word": "US", "replacement": "U S", "case_sensitive": True},
                {"word": "US", "replacement": "anders", "case_sensitive": True},
            ],
        ]
        for entries in conflicting:
            with self.subTest(entries=entries):
                with self.assertRaises(pronunciation.PronunciationError):
                    pronunciation.import_data({"entries": entries})

    def test_duplicate_check_uses_matching_case_fold(self) -> None:
        for pair in (
            ({"word": "i", "replacement": "eins"}, {"word": "ı", "replacement": "zwei"}),
            ({"word": "i", "replacement": "eins"}, {"word": "İ", "replacement": "zwei"}),
            ({"word": "ı", "replacement": "eins"}, {"word": "İ", "replacement": "zwei"}),
        ):
            with self.subTest(pair=pair):
                with self.assertRaises(pronunciation.PronunciationError):
                    pronunciation.import_data({"entries": list(pair)})

        pronunciation.add_entry("i", "eins")
        listed = pronunciation.list_entries()
        self.assertEqual(pronunciation.apply_dictionary("i I ı İ", listed), "eins eins eins eins")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("ı", "zwei")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("İ", "drei")
        for entry in listed:
            pronunciation.delete_entry(entry["id"])

        pronunciation.add_entry("i", "eins", case_sensitive=True)
        pronunciation.add_entry("ı", "zwei", case_sensitive=True)
        listed = pronunciation.list_entries()
        self.assertEqual(sorted(e["word"] for e in listed), sorted(["i", "ı"]))
        self.assertEqual(pronunciation.apply_dictionary("i ı İ", listed), "eins zwei İ")
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.add_entry("i", "anders", case_sensitive=False)
        for entry in listed:
            pronunciation.delete_entry(entry["id"])

        imported = pronunciation.import_data({"entries": [
            {"word": "ß", "replacement": "scharfes S", "case_sensitive": False},
            {"word": "SS", "replacement": "Doppel S", "case_sensitive": False},
        ]})
        self.assertEqual([e["word"] for e in imported], ["ß", "SS"])
        self.assertEqual(pronunciation.apply_dictionary("ß SS", imported), "scharfes S Doppel S")

    def test_only_boolean_true_is_case_sensitive(self) -> None:
        for value in ("false", "true", 1, 0, None, [], {}, "yes"):
            with self.subTest(value=value):
                imported = pronunciation.import_data({"entries": [
                    {"word": "Abc", "replacement": "x", "case_sensitive": value},
                ]})
                self.assertIs(imported[0]["case_sensitive"], False)
                listed = pronunciation.list_entries()
                self.assertIs(listed[0]["case_sensitive"], False)
                self.assertEqual(pronunciation.apply_dictionary("abc ABC", listed), "x x")
                self.assertIs(pronunciation.export_data()["entries"][0]["case_sensitive"], False)

        imported = pronunciation.import_data({"entries": [
            {"word": "Abc", "replacement": "x", "case_sensitive": True},
        ]})
        self.assertIs(imported[0]["case_sensitive"], True)
        listed = pronunciation.list_entries()
        self.assertIs(listed[0]["case_sensitive"], True)
        self.assertEqual(pronunciation.apply_dictionary("Abc abc", listed), "x abc")
        self.assertIs(pronunciation.export_data()["entries"][0]["case_sensitive"], True)

        for word, value in (("Wort1", "false"), ("Wort2", "true"), ("Wort3", 1), ("Wort4", None)):
            with self.subTest(add_word=word, value=value):
                added = pronunciation.add_entry(word, "W", case_sensitive=value)
                self.assertIs(added["case_sensitive"], False)
        self.assertIs(pronunciation.add_entry("Wort5", "W", case_sensitive=True)["case_sensitive"], True)

        pronunciation.PRONUNCIATION_FILE.write_text(json.dumps({"entries": [
            {"id": "pron-legacy", "word": "Alt", "replacement": "Neu", "case_sensitive": "false"},
        ]}), encoding="utf-8")
        listed = pronunciation.list_entries()
        self.assertIs(listed[0]["case_sensitive"], False)
        self.assertEqual(pronunciation.apply_dictionary("alt ALT", listed), "Neu Neu")
        self.assertIs(pronunciation.export_data()["entries"][0]["case_sensitive"], False)

    def test_apply_case_boundaries_longest_and_no_cascade(self) -> None:
        entries = [
            {"word": "SQL", "replacement": "Sequel", "case_sensitive": False},
            {"word": "Dr.", "replacement": "Doktor", "case_sensitive": True},
            {"word": "New York", "replacement": "NYC", "case_sensitive": True},
            {"word": "York", "replacement": "Y", "case_sensitive": True},
            {"word": "A", "replacement": "B", "case_sensitive": True},
            {"word": "B", "replacement": "C", "case_sensitive": True},
        ]
        self.assertEqual(
            pronunciation.apply_dictionary("SQL and sql, Drama, Dr. Dr.ino, New York, York, A", entries),
            "Sequel and Sequel, Drama, Doktor Dr.ino, NYC, Y, B",
        )
        self.assertEqual(
            pronunciation.apply_dictionary("SQL", [{"word": "sql", "replacement": "X", "case_sensitive": True}]),
            "SQL",
        )
        self.assertEqual(
            pronunciation.apply_dictionary("sql", [{"word": "sql", "replacement": "X", "case_sensitive": True}]),
            "X",
        )

    def test_apply_matches_legacy_regex_semantics(self) -> None:
        def legacy_apply(text: str, entries: list[dict]) -> str:
            usable = [
                e for e in entries
                if isinstance(e, dict) and str(e.get("word", "")).strip()
                and str(e.get("replacement", "")).strip()
            ]
            usable.sort(key=lambda e: len(str(e.get("word", ""))), reverse=True)
            parts: list[str] = []
            replacements: list[str] = []
            for index, entry in enumerate(usable):
                word = str(entry.get("word", "")).strip()
                body = re.escape(word)
                if not entry.get("case_sensitive", False):
                    body = f"(?i:{body})"
                parts.append(rf"(?P<e{index}>(?<!\w){body}(?!\w))")
                replacements.append(str(entry.get("replacement", "")))
            if not parts:
                return text
            pattern = re.compile("|".join(parts))

            def replace(match: re.Match[str]) -> str:
                return replacements[int(match.lastgroup[1:])]

            return pattern.sub(replace, text)

        entries = [
            {"word": "New York", "replacement": "NYC", "case_sensitive": True},
            {"word": "New", "replacement": "N", "case_sensitive": True},
            {"word": "York", "replacement": "Y", "case_sensitive": True},
            {"word": "Dr.", "replacement": "Doktor", "case_sensitive": True},
            {"word": "SQL", "replacement": "Sequel", "case_sensitive": False},
            {"word": "sql", "replacement": "X", "case_sensitive": True},
            {"word": "A", "replacement": "B", "case_sensitive": True},
            {"word": "B", "replacement": "C", "case_sensitive": True},
            {"word": "foo_bar", "replacement": "F", "case_sensitive": False},
            {"word": "Straße", "replacement": "Strasse", "case_sensitive": False},
            {"word": "SS", "replacement": "DoppelS", "case_sensitive": False},
            {"word": "C++", "replacement": "Cplus", "case_sensitive": True},
            {"word": "C", "replacement": "See", "case_sensitive": False},
        ]
        texts = [
            "New York, New, York, Dr. Dr.ino, SQL and sql, A B A, foo_bar baz, "
            "Straße STRASSE SS, C++ C.",
            "New-York New\nYork new york",
            "SQLSequel sql; Straße; STRASSE; SS; ß",
            "C++ C c++ C+ C.",
            "foo_bar foo bar _foo_bar",
            "",
            "no match here",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(pronunciation.apply_dictionary(text, entries), legacy_apply(text, entries))

    def test_apply_large_dictionary_is_fast(self) -> None:
        entries = [
            {"word": f"Wort{i}", "replacement": f"Ersatz{i}", "case_sensitive": bool(i % 2)}
            for i in range(500)
        ]
        entries.extend([
            {"word": "New York", "replacement": "NYC", "case_sensitive": False},
            {"word": "Dr.", "replacement": "Doktor", "case_sensitive": True},
            {"word": "Beispieltext", "replacement": "Textbeispiel", "case_sensitive": False},
        ])
        text = "Dies ist ein langer deutscher Beispieltext mit vielen Wörtern und Sätzen. " * 1400
        self.assertGreater(len(text), 90_000)
        started = time.perf_counter()
        result = pronunciation.apply_dictionary(text, entries)
        elapsed = time.perf_counter() - started
        self.assertEqual(result, text.replace("Beispieltext", "Textbeispiel"))
        self.assertLess(elapsed, 2.0)

    def test_import_and_entry_limits_are_enforced_early(self) -> None:
        entries = [
            {"word": f"Wort{i}", "replacement": f"Ersatz{i}", "case_sensitive": False}
            for i in range(1500)
        ]
        started = time.perf_counter()
        imported = pronunciation.import_data({"format": "realtts-pronunciation", "version": 1, "entries": entries})
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertEqual(len(imported), 1500)

        too_many = [
            {"word": f"ZuViel{i}", "replacement": "x"}
            for i in range(pronunciation.MAX_DICTIONARY_ENTRIES + 1)
        ]
        started = time.perf_counter()
        with self.assertRaises(pronunciation.PronunciationError) as ctx:
            pronunciation.import_data({"entries": too_many})
        self.assertLess(time.perf_counter() - started, 0.2)
        self.assertIn(str(pronunciation.MAX_DICTIONARY_ENTRIES), str(ctx.exception))

        full = [
            {"word": f"Eintrag{i}", "replacement": "x"}
            for i in range(pronunciation.MAX_DICTIONARY_ENTRIES)
        ]
        pronunciation.import_data({"entries": full})
        with self.assertRaises(pronunciation.PronunciationError) as ctx:
            pronunciation.add_entry("Zusätzlich", "y")
        self.assertIn(str(pronunciation.MAX_DICTIONARY_ENTRIES), str(ctx.exception))

        phrases = [
            {"word": f"Satz {i}", "replacement": "x"}
            for i in range(pronunciation.MAX_PHRASE_ENTRIES)
        ]
        pronunciation.import_data({"entries": phrases})
        with self.assertRaises(pronunciation.PronunciationError) as ctx:
            pronunciation.add_entry("Noch ein Satz", "y")
        self.assertIn("Phrasen", str(ctx.exception))
        with self.assertRaises(pronunciation.PronunciationError):
            pronunciation.import_data({"entries": phrases + [{"word": "Zu viel", "replacement": "y"}]})


class TaskControllerTests(unittest.TestCase):
    def test_completion_callback_runs_before_running_state_is_cleared(self) -> None:
        from core.tasks import TaskCallbacks, TaskController

        seen: dict = {}
        done = threading.Event()
        manager = mock.Mock()
        manager.download.return_value = None
        callbacks = TaskCallbacks(
            on_download_finished=lambda model_id: (seen.setdefault("kind", controller.running_kind()), done.set()),
        )
        controller = TaskController(manager, callbacks)
        self.assertTrue(controller.start_download("m1"))
        self.assertTrue(done.wait(2.0))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and controller.running_kind() is not None:
            time.sleep(0.01)
        self.assertEqual(seen.get("kind"), "download")
        self.assertIsNone(controller.running_kind())

    def test_fast_failure_emits_true_then_false_and_clears_state(self) -> None:
        from core.tasks import TaskCallbacks, TaskController

        states: list[bool] = []
        finished = threading.Event()
        manager = mock.Mock()
        manager.download.side_effect = DownloadError("Kaum Speicherplatz")
        callbacks = TaskCallbacks(
            on_state_changed=lambda running: (
                states.append(running),
                finished.set() if not running else None,
            ),
            on_download_failed=lambda model_id, message: None,
        )
        controller = TaskController(manager, callbacks)
        self.assertTrue(controller.start_download("m1"))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(states, [True, False])
        self.assertIsNone(controller.running_kind())

    def test_immediate_cancellation_emits_true_then_false(self) -> None:
        from core.tasks import TaskCallbacks, TaskController

        states: list[bool] = []
        cancelled: list[str] = []
        finished = threading.Event()
        worker_cancel = threading.Event()

        def download(model_id, progress=None, cancel=None):
            worker_cancel.set()
            cancel.set()
            raise DownloadCancelled()

        manager = mock.Mock()
        manager.download.side_effect = download
        callbacks = TaskCallbacks(
            on_state_changed=lambda running: (
                states.append(running),
                finished.set() if not running else None,
            ),
            on_download_cancelled=lambda model_id: cancelled.append(model_id),
        )
        controller = TaskController(manager, callbacks)
        self.assertTrue(controller.start_download("m1"))
        self.assertTrue(finished.wait(2.0))
        self.assertTrue(worker_cancel.is_set())
        self.assertEqual(cancelled, ["m1"])
        self.assertEqual(states, [True, False])
        self.assertIsNone(controller.running_kind())

    def test_immediate_verify_failure_emits_true_then_false(self) -> None:
        from core.tasks import TaskCallbacks, TaskController

        states: list[bool] = []
        verified: list[tuple] = []
        finished = threading.Event()
        manager = mock.Mock()
        manager.verify.side_effect = RuntimeError("Datei fehlt")
        callbacks = TaskCallbacks(
            on_state_changed=lambda running: (
                states.append(running),
                finished.set() if not running else None,
            ),
            on_verify_finished=lambda model_id, ok, messages: verified.append((model_id, ok, messages)),
        )
        controller = TaskController(manager, callbacks)
        self.assertTrue(controller.start_verify("m1"))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(verified[0][0], "m1")
        self.assertFalse(verified[0][1])
        self.assertEqual(states, [True, False])
        self.assertIsNone(controller.running_kind())

    def test_thread_start_failure_resets_state_and_emits_true_then_false(self) -> None:
        from core import tasks as tasks_module
        from core.tasks import TaskCallbacks, TaskController

        states: list[bool] = []
        finished = threading.Event()
        manager = mock.Mock()
        manager.download.return_value = None
        callbacks = TaskCallbacks(
            on_state_changed=lambda running: (
                states.append(running),
                finished.set() if not running else None,
            ),
        )
        controller = TaskController(manager, callbacks)

        class FailingThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("Threadstart fehlgeschlagen")

        with mock.patch.object(tasks_module.threading, "Thread", FailingThread):
            self.assertFalse(controller.start_download("m1"))
        self.assertEqual(states, [True, False])
        self.assertIsNone(controller.running_kind())

        finished.clear()
        self.assertTrue(controller.start_download("m2"))
        self.assertTrue(finished.wait(2.0))
        self.assertEqual(states, [True, False, True, False])
        self.assertIsNone(controller.running_kind())

    def test_delayed_old_false_does_not_clobber_newer_task_state(self) -> None:
        from core.tasks import TaskCallbacks, TaskController

        states: list[bool] = []
        first_false = threading.Event()
        release_first = threading.Event()
        final_false = threading.Event()
        new_gate = threading.Event()
        self.addCleanup(release_first.set)
        self.addCleanup(new_gate.set)

        def on_state(running: bool) -> None:
            states.append(running)
            if not running:
                if states.count(False) == 1:
                    first_false.set()
                    release_first.wait(2.0)
                else:
                    final_false.set()

        def download(model_id, progress=None, cancel=None):
            if model_id == "new":
                new_gate.wait(2.0)

        manager = mock.Mock()
        manager.download.side_effect = download
        controller = TaskController(manager, TaskCallbacks(on_state_changed=on_state))
        self.assertTrue(controller.start_download("old"))
        self.assertTrue(first_false.wait(2.0))

        results: list[bool] = []
        starter = threading.Thread(target=lambda: results.append(controller.start_download("new")))
        starter.start()
        starter.join(0.05)
        self.assertTrue(starter.is_alive())
        release_first.set()
        starter.join(2.0)
        self.assertEqual(results, [True])
        self.assertEqual(controller.running_kind(), "download")
        self.assertEqual(states, [True, False, True])
        new_gate.set()
        self.assertTrue(final_false.wait(2.0))
        self.assertEqual(states, [True, False, True, False])
        self.assertIsNone(controller.running_kind())

    def test_state_callback_does_not_deadlock_with_service_lock_held(self) -> None:
        from core.tasks import TaskCallbacks, TaskController
        from web.service import AppService

        service = AppService.__new__(AppService)
        service._lock = threading.RLock()
        service._status_cache = {"cached": True}
        states: list[bool] = []
        false_done = threading.Event()

        def on_state(running: bool) -> None:
            states.append(running)
            service._on_task_state_changed(running)
            if not running:
                false_done.set()

        manager = mock.Mock()
        manager.download.side_effect = DownloadError("sofort fehlgeschlagen")
        controller = TaskController(manager, TaskCallbacks(on_state_changed=on_state))
        with service._lock:
            self.assertTrue(controller.start_download("m1"))
            self.assertTrue(false_done.wait(2.0))
        self.assertEqual(states, [True, False])
        self.assertIsNone(service._status_cache)


class PlaybackControllerTests(unittest.TestCase):
    MODEL = {
        "id": "fake", "name": "Fake", "engine": "fake", "languages": ["de"],
        "playback_buffer_seconds": 0.05,
        "segmentation": {"max_chars": 220, "first_max_chars": 140},
    }

    def setUp(self) -> None:
        _FakeEngine.load_started = threading.Event()
        _FakeEngine.load_gate = None
        _FakeEngine.raise_on_cancel = False
        _FakeEngine.last_load_cancel = None
        _FakeEngine.unload_started = threading.Event()
        _FakeEngine.unload_gate = None
        _FakeEngine.unloaded = threading.Event()
        _FakeEngine.chunk_count = 4
        _FakeEngine.delay = 0.0
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._patches = [
            mock.patch("core.playback.create_engine", side_effect=lambda model: _FakeEngine(model)),
            mock.patch("core.playback.LOGS_DIR", root),
            mock.patch("core.playback.METRICS_FILE", root / "metrics.jsonl"),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        self._tmp.cleanup()

    def _controller(self, events: dict) -> PlaybackController:
        callbacks = PlaybackCallbacks(
            on_state=lambda state: events.setdefault("states", []).append(state),
            on_error=lambda message: events.setdefault("errors", []).append(message),
            on_status=lambda message: events.setdefault("status", []).append(message),
            on_metrics=lambda metrics: events.setdefault("metrics", []).append(metrics),
            on_model_load_failed=lambda model_id, message: events.setdefault("load_failed", []).append((model_id, message)),
        )
        return PlaybackController([dict(self.MODEL)], callbacks)

    @staticmethod
    def _finished(events: dict) -> bool:
        terminal_statuses = {"Wiedergabe gestoppt.", "Fertig vorgelesen."}
        return bool(events.get("metrics") or events.get("errors")
                    or terminal_statuses.intersection(events.get("status", [])))

    def _wait_finished(self, controller: PlaybackController, events: dict, timeout: float = 4.0) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if self._finished(events) and controller.state() == "idle":
                return
            time.sleep(0.02)
        self.fail(f"Wiedergabe wurde nicht beendet: {events}")

    def test_no_consumer_timeout_ends_worker_with_error(self) -> None:
        events: dict = {}
        controller = self._controller(events)
        controller.CONSUMER_TIMEOUT_SECONDS = 0.2
        try:
            controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="u-timeout")
            self._wait_finished(controller, events)
            self.assertTrue(any("abgerufen" in message for message in events.get("errors", [])))
            self.assertTrue(events["metrics"][-1]["cancelled"])
            self.assertEqual(controller.state(), "idle")
        finally:
            controller.shutdown()

    def test_stop_during_loading_aborts_after_load(self) -> None:
        gate = threading.Event()
        _FakeEngine.load_gate = gate
        events: dict = {}
        controller = self._controller(events)
        try:
            controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="u-loading")
            self.assertTrue(_FakeEngine.load_started.wait(2.0))
            self.assertEqual(controller.state(), "loading")
            controller.stop()
            gate.set()
            self._wait_finished(controller, events)
            self.assertIn("Wiedergabe gestoppt.", events.get("status", []))
            self.assertEqual(events.get("errors", []), [])
            self.assertEqual(controller.state(), "idle")
            result = controller.audio_next("u-loading", 0, 0.1)
            self.assertTrue(result.get("done"))
            self.assertTrue(result.get("stale") or result.get("cancelled"))
        finally:
            controller.shutdown()

    def test_client_finish_while_paused_expires_after_paused_grace(self) -> None:
        _FakeEngine.chunk_count = 2
        events: dict = {}
        controller = self._controller(events)
        controller.CLIENT_FINISH_GRACE_SECONDS = 10.0
        controller.PAUSED_GRACE_SECONDS = 0.2
        try:
            controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="u-paused")
            seq = 0
            deadline = time.perf_counter() + 4.0
            while time.perf_counter() < deadline:
                result = controller.audio_next("u-paused", seq, 0.2)
                if result.get("pending"):
                    continue
                if result.get("done"):
                    break
                seq = result["seq"]
            controller.pause()
            # audio_finished() wird absichtlich nie aufgerufen; die Pause-Grenze muss greifen.
            self._wait_finished(controller, events, timeout=5.0)
            self.assertEqual(events.get("errors", []), [])
            self.assertEqual(controller.state(), "idle")
            self.assertTrue(events["metrics"][-1]["cancelled"])
        finally:
            controller.shutdown()

    def test_stop_before_load_prevents_engine_load(self) -> None:
        events: dict = {}
        controller = self._controller(events)
        try:
            controller._cancel.set()
            controller._do_speak({
                "model_id": "fake", "text": "Hallo Welt.", "voice_id": "fake:de",
                "speed": 1.0, "instruct": "", "utterance_id": "u-cancel-before-load",
            })
            self.assertFalse(_FakeEngine.load_started.is_set(), "engine.load() darf nicht laufen")
            self.assertIsNone(controller.loaded_model_id())
            self.assertEqual(controller.state(), "idle")
            self.assertIn("Wiedergabe gestoppt.", events.get("status", []))
            self.assertEqual(events.get("errors", []), [])
            result = controller.audio_next("u-cancel-before-load", 0, 0.1)
            self.assertTrue(result.get("done"))
            self.assertTrue(result.get("stale"))
        finally:
            controller.shutdown()

    def test_cancel_before_preload_prevents_engine_load(self) -> None:
        events: dict = {}
        controller = self._controller(events)
        try:
            controller._cancel.set()
            controller._do_preload("fake")
            self.assertFalse(_FakeEngine.load_started.is_set(), "engine.load() darf nicht laufen")
            self.assertIsNone(controller.loaded_model_id())
            self.assertEqual(controller.state(), "idle")
        finally:
            controller.shutdown()

    def test_unload_wait_blocks_until_engine_unloaded(self) -> None:
        gate = threading.Event()
        _FakeEngine.unload_gate = gate
        events: dict = {}
        controller = self._controller(events)
        try:
            controller.preload("fake")
            self.assertTrue(_FakeEngine.load_started.wait(2.0))
            deadline = time.perf_counter() + 2.0
            while controller.loaded_model_id() != "fake" and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertEqual(controller.loaded_model_id(), "fake")
            outcome: dict = {}
            worker = threading.Thread(
                target=lambda: outcome.setdefault("done", controller.unload(wait=True)), daemon=True,
            )
            worker.start()
            self.assertTrue(_FakeEngine.unload_started.wait(2.0))
            time.sleep(0.15)
            self.assertTrue(worker.is_alive(), "unload(wait=True) muss bis zum Ende des Entladens warten")
            self.assertNotIn("done", outcome)
            gate.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            self.assertIs(outcome.get("done"), True)
            self.assertIsNone(controller.loaded_model_id())
            self.assertTrue(_FakeEngine.unloaded.is_set())
        finally:
            gate.set()
            controller.shutdown()

    def test_stop_during_load_that_raises_cancel_is_not_error(self) -> None:
        gate = threading.Event()
        _FakeEngine.load_gate = gate
        _FakeEngine.raise_on_cancel = True
        events: dict = {}
        controller = self._controller(events)
        try:
            controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="u-load-cancel")
            self.assertTrue(_FakeEngine.load_started.wait(2.0))
            self.assertIs(_FakeEngine.last_load_cancel, controller._cancel)
            controller.stop()
            gate.set()
            self._wait_finished(controller, events)
            self.assertIn("Wiedergabe gestoppt.", events.get("status", []))
            self.assertEqual(events.get("errors", []), [])
            self.assertEqual(controller.state(), "idle")
            result = controller.audio_next("u-load-cancel", 0, 0.1)
            self.assertTrue(result.get("done"))
            self.assertTrue(result.get("stale") or result.get("cancelled"))
        finally:
            gate.set()
            controller.shutdown()

    def test_cancel_during_preload_load_is_not_error(self) -> None:
        gate = threading.Event()
        _FakeEngine.load_gate = gate
        _FakeEngine.raise_on_cancel = True
        events: dict = {}
        controller = self._controller(events)
        worker = threading.Thread(target=controller._do_preload, args=("fake",), daemon=True)
        try:
            worker.start()
            self.assertTrue(_FakeEngine.load_started.wait(2.0))
            controller.stop()
            gate.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(controller.state(), "idle")
            self.assertEqual(events.get("errors", []), [])
            self.assertEqual(events.get("load_failed", []), [])
            self.assertIsNone(controller.loaded_model_id())
        finally:
            gate.set()
            controller.shutdown()

    def test_preload_clears_stale_cancel(self) -> None:
        events: dict = {}
        controller = self._controller(events)
        try:
            controller._cancel.set()
            controller.preload("fake")
            self.assertTrue(_FakeEngine.load_started.wait(2.0))
            self.assertEqual(controller.loaded_model_id(), "fake")
        finally:
            controller.shutdown()

    def test_client_finish_timeout_cancels_utterance(self) -> None:
        _FakeEngine.chunk_count = 2
        events: dict = {}
        controller = self._controller(events)
        controller.CLIENT_FINISH_GRACE_SECONDS = 0.1
        try:
            controller.speak("fake", "Hallo Welt.", "fake:de", 1.0, utterance_id="u-finish")
            seq = 0
            deadline = time.perf_counter() + 4.0
            while time.perf_counter() < deadline:
                result = controller.audio_next("u-finish", seq, 0.2)
                if result.get("pending"):
                    continue
                if result.get("done"):
                    break
                seq = result["seq"]
            # audio_finished() wird absichtlich nie aufgerufen (Browser-Tab verschwunden).
            self._wait_finished(controller, events)
            self.assertEqual(controller.state(), "idle")
            self.assertTrue(events["metrics"][-1]["cancelled"])
        finally:
            controller.shutdown()

    def test_client_finish_waits_remaining_audio_not_total_duration(self) -> None:
        events: dict = {}
        controller = self._controller(events)
        controller.CLIENT_FINISH_GRACE_SECONDS = 0.15
        chunk = struct.pack("<h", 1000) * 12000  # 0.5 s at 24 kHz
        try:
            consumed = AudioFeed("u-long-consumed", max_buffer_seconds=30.0, consumer_timeout=30.0)
            consumed.push(chunk, 24000)
            self.assertEqual(consumed.next_chunk(0, 0.1)["seq"], 1)
            consumed.close()
            deadline = time.monotonic() + 1.0
            started = time.monotonic()
            cancelled = controller._wait_for_client_finish(
                consumed, 3600.0, lambda: time.monotonic() >= deadline,
            )
            elapsed = time.monotonic() - started
            self.assertTrue(cancelled)
            self.assertLess(elapsed, 0.8)

            queued = AudioFeed("u-long-queued", max_buffer_seconds=30.0, consumer_timeout=30.0)
            queued.push(chunk, 24000)
            queued.close()
            deadline = time.monotonic() + 1.5
            started = time.monotonic()
            cancelled = controller._wait_for_client_finish(
                queued, 3600.0, lambda: time.monotonic() >= deadline,
            )
            elapsed = time.monotonic() - started
            self.assertTrue(cancelled)
            self.assertLess(elapsed, 1.3)
            self.assertGreaterEqual(elapsed, 0.45)  # remaining 0.5 s + 0.15 s grace
        finally:
            controller.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
