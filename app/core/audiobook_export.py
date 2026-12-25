"""Audiobook export: chapter WAVs -> <title>.zip (WAV archive) or <title>.m4b (AAC)."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import wave
import zipfile
from pathlib import Path
from typing import NamedTuple

from . import paths
from .epub import safe_name
from .util import is_link_path

FORMAT_WAV_ZIP = "wav_zip"
FORMAT_M4B = "m4b"
SUPPORTED_FORMATS = (FORMAT_WAV_ZIP, FORMAT_M4B)
_FORMAT_ALIASES = {
    "wav_zip": FORMAT_WAV_ZIP,
    "wav-zip": FORMAT_WAV_ZIP,
    "zip": FORMAT_WAV_ZIP,
    "wav": FORMAT_WAV_ZIP,
    "m4b": FORMAT_M4B,
}
MAX_WAV_FILENAME_CHARS = 120
M4B_BITRATE = "64k"
_M4B_CHAPTER_TOLERANCE_SECONDS = 0.05
_M4B_DURATION_TOLERANCE_SECONDS = 0.5
_TOOL_TIMEOUT_SECONDS = 30
_AAC_ENCODER_RE = re.compile(r"^\s*[A-Z.]{6}\s+aac\b", re.MULTILINE)


class ExportError(RuntimeError):
    """The export cannot be completed; the message is meant for the user."""


class _WavInfo(NamedTuple):
    path: Path
    frames: int
    rate: int
    channels: int
    sampwidth: int
    size_bytes: int


class _Chapter(NamedTuple):
    title: str
    path: Path
    info: _WavInfo


# -- format / tool checks --------------------------------------------------------


def _find_tool(name: str) -> str | None:
    env = (os.environ.get("REALTTS_" + name.upper()) or "").strip()
    if env:
        candidate = Path(env)
        if candidate.is_file():
            return str(candidate)
    exe = name + (".exe" if os.name == "nt" else "")
    for rel in ((f"bin/ffmpeg/{exe}", f"bin/ffmpeg/bin/{exe}")):
        bundled = Path(paths.ROOT) / rel
        if bundled.is_file():
            return str(bundled)
    return shutil.which(name)


def find_ffmpeg() -> str | None:
    return _find_tool("ffmpeg")


def find_ffprobe() -> str | None:
    return _find_tool("ffprobe")


def _run_tool(cmd: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_TOOL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExportError(f"{Path(cmd[0]).name} konnte nicht ausgeführt werden: {exc}") from None


def _require_m4b_tools() -> tuple[str, str]:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ExportError(
            "FFmpeg wurde nicht gefunden. Der M4B-Export ist erst verfügbar, wenn FFmpeg "
            "bereitsteht; WAV als ZIP-Archiv funktioniert auch ohne FFmpeg."
        )
    ffprobe = find_ffprobe()
    if not ffprobe:
        raise ExportError(
            "FFprobe wurde nicht gefunden; der erzeugte M4B-Export könnte nicht geprüft "
            "werden. WAV als ZIP-Archiv funktioniert auch ohne FFmpeg."
        )
    result = _run_tool([ffmpeg, "-hide_banner", "-nostdin", "-encoders"])
    if result.returncode != 0:
        raise ExportError(
            "FFmpeg konnte nicht geprüft werden: " + _tail(result.stderr, 300)
        )
    if not _AAC_ENCODER_RE.search(result.stdout or ""):
        raise ExportError(
            "Das gefundene FFmpeg unterstützt den AAC-Encoder nicht; M4B-Export ist nicht möglich."
        )
    return ffmpeg, ffprobe


def check_format(format: object) -> str:
    """Validate the output format before a job starts; returns the canonical name."""
    canonical = _FORMAT_ALIASES.get(str(format).strip().lower()) if isinstance(format, str) else None
    if canonical is None:
        raise ExportError(
            f"Unbekanntes Ausgabeformat: {format!r}. Unterstützt werden "
            f"{' und '.join(SUPPORTED_FORMATS)}."
        )
    if canonical == FORMAT_M4B:
        _require_m4b_tools()
    return canonical


# -- WAV validation --------------------------------------------------------------


def _inspect_wav(path_value: object, label: str) -> _WavInfo:
    try:
        path = Path(path_value)
    except TypeError:
        raise ExportError(f"Ungültiger Audiodateipfad für Kapitel {label!r}.") from None
    try:
        if not path.is_file():
            raise ExportError(f"Audiodatei für Kapitel {label!r} fehlt: {path}")
        with wave.open(str(path), "rb") as reader:
            channels = reader.getnchannels()
            sampwidth = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.getnframes()
        size_bytes = path.stat().st_size
    except ExportError:
        raise
    except (OSError, wave.Error, EOFError) as exc:
        raise ExportError(
            f"Audiodatei für Kapitel {label!r} ist keine lesbare PCM-WAV-Datei: {path}"
        ) from None
    if frames <= 0 or size_bytes <= 0:
        raise ExportError(f"Kapitel {label!r} enthält keine Audiodaten: {path}")
    if channels <= 0 or rate <= 0 or sampwidth not in (1, 2, 3, 4):
        raise ExportError(f"Kapitel {label!r} hat ungültige Audioeigenschaften: {path}")
    return _WavInfo(path=path, frames=frames, rate=rate, channels=channels,
                    sampwidth=sampwidth, size_bytes=size_bytes)


def _normalize_chapters(chapters) -> list[_Chapter]:
    if isinstance(chapters, (str, bytes)):
        raise ExportError("chapters muss geordnete (Titel, WAV-Pfad)-Paare enthalten.")
    try:
        items = list(chapters)
    except TypeError:
        raise ExportError("chapters muss geordnete (Titel, WAV-Pfad)-Paare enthalten.") from None
    if not items:
        raise ExportError("Es sind keine Kapitel zum Export vorhanden.")
    result: list[_Chapter] = []
    for index, item in enumerate(items, start=1):
        try:
            raw_title, raw_path = item
        except (TypeError, ValueError):
            raise ExportError(
                f"Kapitel {index} ist kein (Titel, WAV-Pfad)-Paar."
            ) from None
        fallback = f"Kapitel_{index:03d}"
        title = " ".join(str(raw_title).split()) if raw_title is not None else ""
        title = title or fallback
        info = _inspect_wav(raw_path, title)
        result.append(_Chapter(title=title, path=info.path, info=info))
    first = result[0]
    for chapter in result[1:]:
        props = (chapter.info.channels, chapter.info.sampwidth, chapter.info.rate)
        expected = (first.info.channels, first.info.sampwidth, first.info.rate)
        if props != expected:
            raise ExportError(
                f"Kapitel {chapter.title!r} hat andere Audioeigenschaften als "
                f"Kapitel {first.title!r}; alle Kapitel müssen gleiche Abtastrate, "
                "Kanäle und Bittiefe haben."
            )
    return result


# -- WAV ZIP ---------------------------------------------------------------------


def _wav_archive_name(book_name: str, chapter_title: str, suffix: str) -> str:
    budget = MAX_WAV_FILENAME_CHARS - len(".wav") - len(suffix) - 1
    title_room = min(len(book_name), max(20, budget // 2))
    chapter_room = max(1, budget - title_room)
    title_part = book_name[:title_room].rstrip(" .") or "Buch"
    chapter_part = chapter_title[:chapter_room].rstrip(" .") or "Kapitel"
    return f"{title_part}_{chapter_part}{suffix}.wav"


def _wav_archive_names(book_title: str, chapter_titles: list[str]) -> list[str]:
    book_name = safe_name(book_title, "Ohne_Titel")
    used: set[str] = set()
    names: list[str] = []
    for index, raw_title in enumerate(chapter_titles, start=1):
        chapter_name = safe_name(raw_title, f"Kapitel_{index:03d}")
        suffix = ""
        counter = 2
        name = _wav_archive_name(book_name, chapter_name, suffix)
        while name.casefold() in used:
            suffix = f"_{counter}"
            counter += 1
            name = _wav_archive_name(book_name, chapter_name, suffix)
        used.add(name.casefold())
        names.append(name)
    return names


def _validate_zip(archive_path: Path, names: list[str], chapters: list[_Chapter]) -> None:
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            bad = archive.testzip()
            if bad is not None:
                raise ExportError(f"Das erstellte ZIP-Archiv ist beschädigt ({bad}).")
            if archive.namelist() != names:
                raise ExportError(
                    "Das erstellte ZIP-Archiv enthält nicht genau die erwarteten Kapitel."
                )
            for name, chapter in zip(names, chapters):
                if archive.getinfo(name).file_size != chapter.info.size_bytes:
                    raise ExportError(f"Kapitel {chapter.title!r} ist im ZIP unvollständig.")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ExportError(f"Das erstellte ZIP-Archiv ist nicht lesbar: {exc}") from None


def _export_zip(book_title: str, chapters: list[_Chapter], final_path: Path,
                output_dir: Path, checkpoint) -> Path:
    names = _wav_archive_names(book_title, [c.title for c in chapters])
    temp = _temp_path(output_dir, final_path.name)
    try:
        _checkpoint(checkpoint)
        try:
            with open(temp, "wb") as raw:
                with zipfile.ZipFile(
                    raw, "w", compression=zipfile.ZIP_DEFLATED,
                    allowZip64=True, strict_timestamps=False,
                ) as archive:
                    for name, chapter in zip(names, chapters):
                        _checkpoint(checkpoint)
                        archive.write(chapter.path, arcname=name)
                raw.flush()
                os.fsync(raw.fileno())
        except OSError as exc:
            raise ExportError(
                f"ZIP-Archiv konnte nicht geschrieben werden: {exc.strerror or exc}"
            ) from None
        _checkpoint(checkpoint)
        _validate_zip(temp, names, chapters)
        _checkpoint(checkpoint)
        _publish(temp, final_path)
        temp = None
        return final_path
    finally:
        if temp is not None:
            _unlink_quiet(temp)


# -- M4B -------------------------------------------------------------------------


def _ffmeta_escape(value: str) -> str:
    text = " ".join(str(value).split())
    for char in ("\\", "=", ";", "#"):
        text = text.replace(char, "\\" + char)
    return text


def _chapter_plan(chapters: list[_Chapter]) -> list[tuple[str, int, int]]:
    cumulative = 0
    plan: list[tuple[str, int, int]] = []
    for chapter in chapters:
        start = cumulative
        cumulative += chapter.info.frames
        plan.append((chapter.title, start, cumulative))
    return plan


def _ffmetadata(book_title: str, author: str, plan: list[tuple[str, int, int]],
                rate: int) -> str:
    lines = [";FFMETADATA1", f"title={_ffmeta_escape(book_title)}"]
    if author:
        lines.append(f"artist={_ffmeta_escape(author)}")
    for title, start, end in plan:
        lines.extend([
            "[CHAPTER]",
            f"TIMEBASE=1/{int(rate)}",
            f"START={int(start)}",
            f"END={int(end)}",
            f"title={_ffmeta_escape(title)}",
        ])
    return "\n".join(lines) + "\n"


def _ffconcat_script(chapters: list[_Chapter]) -> str:
    lines = ["ffconcat version 1.0"]
    for chapter in chapters:
        path = str(chapter.path.resolve()).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{path}'")
    return "\n".join(lines) + "\n"


def _tail(text: str | None, limit: int = 500) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[-limit:] if len(cleaned) > limit else cleaned


def _run_ffmpeg(ffmpeg: str, work_dir: Path, chapters: list[_Chapter], book_title: str,
                author: str, plan: list[tuple[str, int, int]], temp: Path) -> None:
    concat_path = work_dir / "chapters.ffconcat"
    meta_path = work_dir / "metadata.txt"
    concat_path.write_text(_ffconcat_script(chapters), encoding="utf-8")
    meta_path.write_text(
        _ffmetadata(book_title, author, plan, chapters[0].info.rate), encoding="utf-8"
    )
    first = chapters[0].info
    cmd = [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_path),
        "-i", str(meta_path),
        "-map", "0:a:0", "-map_metadata", "1", "-map_chapters", "1",
        "-c:a", "aac", "-b:a", M4B_BITRATE,
        "-ar", str(first.rate), "-ac", str(first.channels),
        "-movflags", "+faststart", "-f", "ipod", str(temp),
    ]
    try:
        result = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        raise ExportError(f"FFmpeg konnte nicht gestartet werden: {exc}") from None
    if result.returncode != 0:
        detail = _tail(result.stderr) or _tail(result.stdout)
        raise ExportError("M4B-Kodierung mit FFmpeg fehlgeschlagen: " + (detail or "unbekannter Fehler"))


def _validate_m4b(ffprobe: str, path: Path, book_title: str, author: str,
                  chapters: list[_Chapter], plan: list[tuple[str, int, int]]) -> None:
    result = _run_tool([
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", str(path),
    ])
    if result.returncode != 0:
        raise ExportError(
            "Das erzeugte M4B konnte nicht geprüft werden: "
            + (_tail(result.stderr) or "FFprobe-Fehler")
        )
    try:
        data = json.loads(result.stdout or "")
    except ValueError:
        raise ExportError("FFprobe lieferte keine gültige Ausgabe für die M4B-Prüfung.") from None
    if not isinstance(data, dict):
        raise ExportError("FFprobe lieferte keine gültige Ausgabe für die M4B-Prüfung.")
    streams = [s for s in (data.get("streams") or []) if isinstance(s, dict)]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio or audio[0].get("codec_name") != "aac":
        raise ExportError("Das erzeugte M4B enthält keinen AAC-Audiostrom.")
    actual = [c for c in (data.get("chapters") or []) if isinstance(c, dict)]
    if len(actual) != len(plan):
        raise ExportError(
            f"Das erzeugte M4B enthält {len(actual)} Kapitelmarken statt {len(plan)}."
        )
    rate = chapters[0].info.rate
    for index, (marker, (title, start, end)) in enumerate(zip(actual, plan), start=1):
        try:
            actual_start = float(marker.get("start_time"))
            actual_end = float(marker.get("end_time"))
        except (TypeError, ValueError):
            raise ExportError(f"Kapitelmarke {index} im M4B hat keine gültigen Zeitmarken.") from None
        if (abs(actual_start - start / rate) > _M4B_CHAPTER_TOLERANCE_SECONDS
                or abs(actual_end - end / rate) > _M4B_CHAPTER_TOLERANCE_SECONDS):
            raise ExportError(
                f"Kapitelmarke {index} im M4B stimmt nicht mit den tatsächlichen "
                "Audiolängen überein."
            )
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    format_names = str(fmt.get("format_name") or "")
    if not any(name in format_names for name in ("mp4", "m4a", "m4b", "ipod")):
        raise ExportError("Die erzeugte M4B-Datei hat kein MP4-kompatibles Format.")
    total_seconds = sum(c.info.frames for c in chapters) / float(rate)
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        raise ExportError("Die Dauer des erzeugten M4B konnte nicht geprüft werden.") from None
    if abs(duration - total_seconds) > _M4B_DURATION_TOLERANCE_SECONDS:
        raise ExportError(
            "Die Dauer des erzeugten M4B stimmt nicht mit der Gesamtlänge der Kapitel überein."
        )
    tags = {str(k).lower(): v for k, v in (fmt.get("tags") or {}).items()}
    if "title" in tags and tags["title"] != book_title:
        raise ExportError("Der Titel im erzeugten M4B wurde nicht korrekt übernommen.")
    if author and "artist" in tags and tags["artist"] != author:
        raise ExportError("Der Autor im erzeugten M4B wurde nicht korrekt übernommen.")


def _export_m4b(book_title: str, author: str, chapters: list[_Chapter],
                final_path: Path, output_dir: Path, checkpoint) -> Path:
    ffmpeg, ffprobe = _require_m4b_tools()
    plan = _chapter_plan(chapters)
    temp = _temp_path(output_dir, final_path.name)
    work_dir: Path | None = None
    try:
        _checkpoint(checkpoint)
        work_dir = Path(tempfile.mkdtemp(prefix=".export-", dir=str(output_dir)))
        _run_ffmpeg(ffmpeg, work_dir, chapters, book_title, author, plan, temp)
        _checkpoint(checkpoint)
        _validate_m4b(ffprobe, temp, book_title, author, chapters, plan)
        _checkpoint(checkpoint)
        _publish(temp, final_path)
        temp = None
        return final_path
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        if temp is not None:
            _unlink_quiet(temp)


# -- publishing / entry point ----------------------------------------------------


def _temp_path(output_dir: Path, final_name: str) -> Path:
    return output_dir / f".{final_name}.{secrets.token_hex(4)}.tmp"


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _checkpoint(checkpoint) -> None:
    if checkpoint is not None:
        checkpoint()


def _publish(temp: Path, final_path: Path) -> None:
    try:
        os.link(temp, final_path)
    except FileExistsError:
        raise ExportError(
            f"Die Datei {final_path.name} existiert bereits und wird nicht ohne "
            "Bestätigung überschrieben."
        ) from None
    except OSError:
        if final_path.exists() or is_link_path(final_path):
            raise ExportError(
                f"Die Datei {final_path.name} existiert bereits und wird nicht ohne "
                "Bestätigung überschrieben."
            ) from None
        os.replace(temp, final_path)
    else:
        _unlink_quiet(temp)


def export_book(title, author, chapters, format, output_dir, checkpoint) -> Path:
    """Export ordered (chapter title, WAV path) pairs as <title>.zip or <title>.m4b.

    Writes only a temporary file inside output_dir, validates it completely and then
    publishes it atomically as the final file. Existing final files are never
    overwritten. checkpoint() is called before each costly step; it may block or raise
    to cancel, in which case no final file is left behind.
    """
    if checkpoint is not None and not callable(checkpoint):
        raise ExportError("checkpoint muss aufrufbar sein oder None.")
    canonical = check_format(format)
    if is_link_path(Path(output_dir)):
        raise ExportError("Das Ausgabeverzeichnis ist ungültig (Verknüpfung nicht erlaubt).")
    out_dir = Path(output_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError(
            f"Ausgabeverzeichnis konnte nicht angelegt werden: {exc.strerror or exc}"
        ) from None
    if not out_dir.is_dir():
        raise ExportError("Das Ausgabeverzeichnis ist kein Ordner.")
    raw_title = " ".join(str(title).split()) if title is not None else ""
    book_title = raw_title or "Ohne_Titel"
    clean_author = " ".join(str(author).split()) if author is not None else ""
    safe_title = safe_name(book_title, "Ohne_Titel")
    extension = ".zip" if canonical == FORMAT_WAV_ZIP else ".m4b"
    room = MAX_WAV_FILENAME_CHARS - len(extension)
    if len(safe_title) > room:
        safe_title = safe_title[:room].rstrip(" .") or "Titel"
    final_path = out_dir / f"{safe_title}{extension}"
    if final_path.exists() or is_link_path(final_path):
        raise ExportError(
            f"Die Datei {final_path.name} existiert bereits und wird nicht ohne "
            "Bestätigung überschrieben."
        )
    normalized = _normalize_chapters(chapters)
    _checkpoint(checkpoint)
    if canonical == FORMAT_WAV_ZIP:
        return _export_zip(book_title, normalized, final_path, out_dir, checkpoint)
    return _export_m4b(book_title, clean_author, normalized, final_path, out_dir, checkpoint)
