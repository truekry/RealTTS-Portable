"""Sentence segmentation for streaming synthesis (keeps punctuation, splits long clauses)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType

_SENTENCE_END = re.compile(r"[.!?…]+[»«\"“”')\]]*(?=\s+|$)")
_CLAUSE_END = re.compile(r"[,;:—–]\s")
_NON_NEWLINE = re.compile(r"[^\n]+")
_NON_COLLAPSED = re.compile(r"[^ \t\u00a0]+")
_PARAGRAPH_GAP = re.compile(r"\n[^\S\n]*\n")
_PARAGRAPH_BREAK = re.compile(r"\n(?:[^\S\n]*\n)+")
_CLOSING_MARKS = "»«\"“”')]"
PAUSE_KEYS = ("sentence", "line", "paragraph")
PAUSE_MAX_MS = 10_000
# Longest paragraph span sent to one synthesis request before splitting at sentence/clause
# boundaries (~1-2 minutes of speech; keeps one WAV response bounded in memory).
MAX_PARAGRAPH_CHARS = 1000


def validate_pauses(value: Mapping[str, object]) -> Mapping[str, int]:
    """Validate pause settings in integer milliseconds (0..10000); missing fields are zero."""
    if not isinstance(value, Mapping):
        raise ValueError("Ungültige Pauseneinstellungen (Objekt erwartet).")
    for key in value:
        if key not in PAUSE_KEYS:
            raise ValueError(f"Unbekannte Pauseneinstellung: {key!r}.")
    result: dict[str, int] = {}
    for key in PAUSE_KEYS:
        raw = value.get(key, 0)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"Pause „{key}“ muss eine ganze Zahl in Millisekunden sein.")
        if raw < 0 or raw > PAUSE_MAX_MS:
            raise ValueError(f"Pause „{key}“ muss zwischen 0 und {PAUSE_MAX_MS} ms liegen.")
        result[key] = raw
    return MappingProxyType(result)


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
    previous_end: int | None = None
    for match in _NON_COLLAPSED.finditer(raw):
        if previous_end is not None:
            chars.append(" ")
            positions.append(base + previous_end)
        chars.append(match.group(0))
        positions.extend(range(base + match.start(), base + match.end()))
        previous_end = match.end()
    return "".join(chars), positions


def _is_period_abbreviation(text: str, start: int, end: int) -> bool:
    """Abbreviation check for a period-only sentence-end match at text[start:end]."""
    i = j = start
    while i and text[i-1] in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyzÄÖÜäöüß0123456789.":
        i -= 1
    bare = text[i:j].lower()
    if bare + "." in _ABBREVIATIONS:
        return True
    if len(bare) == 1 and bare.isalpha():
        return True
    k = end
    while k < len(text) and text[k].isspace():
        k += 1
    following = text[k:k+1]
    if bare.isdigit() and following and following[0].isupper():
        return True  # Datum/Ordinalzahl wie "3. Mai"
    return bool(following) and (following[0].islower() or following[0].isdigit())


def _is_abbreviation(text: str, match: re.Match[str]) -> bool:
    term = match.group(0)
    if term.rstrip("»«\"“”')]") != ".":
        return False
    return _is_period_abbreviation(text, match.start(), match.end())


def _split_long(sentence: str, limit: int) -> list[str]:
    parts: list[str] = []
    stripped = sentence.strip()
    start = 0
    end = len(stripped)
    while end - start > limit:
        window_end = start + limit + 1
        cut = 0
        for clause in _CLAUSE_END.finditer(stripped, start, window_end):
            cut = clause.end() - start
        if cut == 0:
            space = stripped.rfind(" ", start, window_end)
            cut = space - start if space >= 0 else -1
        if cut <= limit // 3:
            cut = limit
        parts.append(stripped[start:start + cut].strip())
        start += cut
        while start < end and stripped[start].isspace():
            start += 1
    if start < end:
        parts.append(stripped[start:end])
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


def _paragraph_span(normalized: str, start: int, end: int) -> tuple[str, int, int] | None:
    raw = normalized[start:end]
    stripped = raw.strip()
    if not stripped:
        return None
    offset = start + (len(raw) - len(raw.lstrip()))
    return " ".join(stripped.split()), offset, start + len(raw.rstrip())


def _collapsed_with_positions(raw: str, base: int) -> tuple[str, list[int]]:
    """Collapse all whitespace like _paragraph_span and keep each char's index in normalized text."""
    chars: list[str] = []
    positions: list[int] = []
    previous_end: int | None = None
    for match in re.finditer(r"\S+", raw):
        if previous_end is not None:
            chars.append(" ")
            positions.append(base + previous_end)
        token = match.group(0)
        chars.extend(token)
        positions.extend(range(base + match.start(), base + match.end()))
        previous_end = match.end()
    return "".join(chars), positions


def _split_long_paragraph(normalized: str, start: int, end: int,
                          max_chars: int) -> list[tuple[str, int, int]]:
    """Split one paragraph span at sentence/clause boundaries to at most max_chars of spoken text."""
    raw = normalized[start:end]
    stripped = raw.strip()
    if not stripped:
        return []
    offset = start + (len(raw) - len(raw.lstrip()))
    end_trimmed = start + len(raw.rstrip())
    clean, positions = _collapsed_with_positions(normalized[offset:end_trimmed], offset)
    if len(clean) <= max_chars:
        return [(clean, offset, end_trimmed)]

    pieces: list[tuple[int, int]] = []
    sentence_cursor = 0
    for sentence in _split_paragraph(clean):
        sidx = clean.find(sentence, sentence_cursor)
        if sidx < 0:
            sidx = sentence_cursor
        sentence_cursor = sidx + len(sentence)
        piece_cursor = 0
        for piece in _split_long(sentence, max_chars):
            pidx = sentence.find(piece, piece_cursor)
            if pidx < 0:
                pidx = piece_cursor
            piece_cursor = pidx + len(piece)
            piece_start = sidx + pidx
            pieces.append((piece_start, piece_start + len(piece)))

    groups: list[tuple[int, int]] = []
    for piece_start, piece_end in pieces:
        if groups and piece_end - groups[-1][0] <= max_chars:
            groups[-1] = (groups[-1][0], piece_end)
        else:
            groups.append((piece_start, piece_end))
    return [
        (clean[group_start:group_end], positions[group_start], positions[group_end - 1] + 1)
        for group_start, group_end in groups
    ]


def split_paragraph_spans(text: str, *, max_chars: int | None = None) -> list[tuple[str, int, int]]:
    """Split normalized text at blank lines into whole paragraphs with (text, start, end) offsets.

    With ``max_chars`` set, paragraphs longer than that are split at sentence/clause
    boundaries into several spans with the same normalized-text offsets and spoken text.
    """
    if max_chars is not None and (isinstance(max_chars, bool) or not isinstance(max_chars, int)
                                  or max_chars <= 0):
        raise ValueError("max_chars muss eine positive Ganzzahl sein.")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    spans: list[tuple[str, int, int]] = []
    cursor = 0
    for match in _PARAGRAPH_BREAK.finditer(normalized):
        if max_chars is None:
            span = _paragraph_span(normalized, cursor, match.start())
            if span is not None:
                spans.append(span)
        else:
            spans.extend(_split_long_paragraph(normalized, cursor, match.start(), max_chars))
        cursor = match.end()
    if max_chars is None:
        span = _paragraph_span(normalized, cursor, len(normalized))
        if span is not None:
            spans.append(span)
    else:
        spans.extend(_split_long_paragraph(normalized, cursor, len(normalized), max_chars))
    return spans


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


def _period_boundary(text: str, start: int, end: int, gap: str) -> bool:
    if not gap or not gap.isspace():
        return False
    if start < 0 or end > len(text) or end <= start:
        return False
    pos = end - 1
    while pos >= start and text[pos] in _CLOSING_MARKS:
        pos -= 1
    if pos < start or text[pos] not in ".!?…":
        return False
    run_start = pos
    while run_start > start and text[run_start - 1] in ".!?…":
        run_start -= 1
    # Abbreviations, decimals and dates only end with a single period to check.
    if run_start == pos and text[pos] == ".":
        return not _is_period_abbreviation(text, run_start, end)
    return True


def boundary_after(text: str, spans: Sequence[tuple[str, int, int]], index: int) -> str:
    """Return the boundary after spans[index]: 'sentence', 'line', 'paragraph' or ''.

    ``text`` must already be LF-normalized (the representation ``split_text_spans`` uses).
    """
    if index < 0 or index + 1 >= len(spans):
        return ""
    span = spans[index]
    next_span = spans[index + 1]
    start = int(span[1])
    end = int(span[2])
    next_start = int(next_span[1])
    gap = text[end:next_start]
    if "\n" in gap:
        if _PARAGRAPH_GAP.search(gap):
            return "paragraph"
        return "line"
    if _period_boundary(text, start, end, gap):
        return "sentence"
    return ""


def boundaries(text: str, spans: Sequence[tuple[str, int, int]]) -> list[str]:
    """Return the boundary after each span: 'sentence', 'line', 'paragraph' or ''."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    span_list = list(spans)
    return [boundary_after(normalized, span_list, index) for index in range(len(span_list))]
