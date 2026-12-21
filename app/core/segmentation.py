"""Sentence segmentation for streaming synthesis (keeps punctuation, splits long clauses)."""

from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"[.!?…]+[»«\"“”')\]]*(?=\s+|$)")
_WORD_BEFORE = re.compile(r"([A-Za-zÄÖÜäöüß0-9.]+)$")
_CLAUSE_END = re.compile(r"[,;:—–]\s")

_ABBREVIATIONS = {
    "z.b.", "u.a.", "d.h.", "bzw.", "usw.", "ggf.", "ca.", "evtl.", "vgl.", "sog.", "bspw.",
    "inkl.", "exkl.", "zzgl.", "mind.", "max.", "approx.", "geb.", "gem.", "abs.", "art.",
    "tel.", "str.", "hr.", "fr.", "st.", "nr.", "dr.", "prof.", "mr.", "mrs.", "ms.", "etc.",
    "e.g.", "i.e.", "vs.", "abb.", "tab.", "kap.", "s.", "sog", "u.s.w.",
}


def _clean_paragraph(paragraph: str) -> str:
    return re.sub(r"[ \t\u00a0]+", " ", paragraph).strip()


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


def split_text(text: str, *, max_chars: int = 220, first_max_chars: int = 140) -> list[str]:
    """Split text into speakable segments. The first segment is kept shorter for low latency."""
    segments: list[str] = []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for raw_paragraph in re.split(r"\n+", normalized):
        paragraph = _clean_paragraph(raw_paragraph)
        if not paragraph:
            continue
        for sentence in _split_paragraph(paragraph):
            segments.extend(_split_long(sentence, max_chars))
    if segments and len(segments[0]) > first_max_chars:
        segments = _split_long(segments[0], first_max_chars) + segments[1:]
    return [segment for segment in segments if segment]
