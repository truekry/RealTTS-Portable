"""Sentence segmentation for streaming synthesis (keeps punctuation, splits long clauses)."""

from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"[.!?…]+[»«\"“”')\]]*(?=\s+|$)")
_WORD_BEFORE = re.compile(r"([A-Za-zÄÖÜäöüß0-9.]+)$")
_CLAUSE_END = re.compile(r"[,;:—–]\s")
_NON_NEWLINE = re.compile(r"[^\n]+")

_ABBREVIATIONS = {
    "z.b.", "u.a.", "d.h.", "bzw.", "usw.", "ggf.", "ca.", "evtl.", "vgl.", "sog.", "bspw.",
    "inkl.", "exkl.", "zzgl.", "mind.", "max.", "approx.", "geb.", "gem.", "abs.", "art.",
    "tel.", "str.", "hr.", "fr.", "st.", "nr.", "dr.", "prof.", "mr.", "mrs.", "ms.", "etc.",
    "e.g.", "i.e.", "vs.", "abb.", "tab.", "kap.", "s.", "sog", "u.s.w.",
}


def _clean_paragraph(paragraph: str) -> str:
    return re.sub(r"[ \t\u00a0]+", " ", paragraph).strip()


def _clean_with_map(raw: str, base: int) -> tuple[str, list[int]]:
    """Collapse whitespace like _clean_paragraph and keep each char's index in the normalized text."""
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


def _is_abbreviation(text: str, match: re.Match[str]) -> bool:
    term = match.group(0)
    if term.rstrip("»«\"“”')]") != ".":
        return False
    prefix = text[: match.start()]
    word = _WORD_BEFORE.search(prefix)
    bare = word.group(1).lower() if word else ""
    if bare + "." in _ABBREVIATIONS:
        return True
    if len(bare) == 1 and bare.isalpha():
        return True
    following = text[match.end():].lstrip()
    if bare.isdigit() and following and following[0].isupper():
        return True  # Datum/Ordinalzahl wie "3. Mai"
    return bool(following) and (following[0].islower() or following[0].isdigit())


def _split_long(sentence: str, limit: int) -> list[str]:
    parts: list[str] = []
    remaining = sentence.strip()
    while len(remaining) > limit:
        window = remaining[: limit + 1]
        cut = 0
        for clause in _CLAUSE_END.finditer(window):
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


def _split_paragraph(paragraph: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(paragraph):
        if _is_abbreviation(paragraph, match):
            continue
        candidate = paragraph[start: match.end()].strip()
        if candidate:
            sentences.append(candidate)
        start = match.end()
    rest = paragraph[start:].strip()
    if rest:
        sentences.append(rest)
    return sentences


def split_text_spans(text: str, *, max_chars: int = 220, first_max_chars: int = 140) -> list[tuple[str, int, int]]:
    """Split text into speakable segments with (text, start, end) offsets into normalized text."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    # internal entries: [piece_text, clean_paragraph_start_index, original_start, original_end, positions]
    spans: list[list] = []
    for match in _NON_NEWLINE.finditer(normalized):
        raw = match.group(0)
        base = match.start()
        paragraph, positions = _clean_with_map(raw, base)
        if not paragraph:
            continue
        sentence_cursor = 0
        for sentence in _split_paragraph(paragraph):
            sidx = paragraph.find(sentence, sentence_cursor)
            if sidx < 0:
                sidx = sentence_cursor
            sentence_cursor = sidx + len(sentence)
            piece_cursor = 0
            for piece in _split_long(sentence, max_chars):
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
        for sub in _split_long(piece_text, first_max_chars):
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


def split_text(text: str, *, max_chars: int = 220, first_max_chars: int = 140) -> list[str]:
    """Split text into speakable segments. The first segment is kept shorter for low latency."""
    return [segment for segment, _start, _end in split_text_spans(
        text, max_chars=max_chars, first_max_chars=first_max_chars)]
