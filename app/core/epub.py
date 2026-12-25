"""EPUB import: validate the container, resolve metadata/spine/TOC and extract chapter text."""

from __future__ import annotations

import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

MAX_SAFE_NAME_CHARS = 120
MAX_ARCHIVE_ENTRIES = 20_000
MAX_TOTAL_UNCOMPRESSED = 1024 ** 3
MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_TOTAL_TEXT_BYTES = 128 * 1024 * 1024

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WHITESPACE = re.compile(r"\s+")
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in "123456789¹²³"),
    *(f"LPT{i}" for i in "123456789¹²³"),
}
_NAV_TYPES = {"toc", "landmarks", "page-list"}
_FONT_SUFFIXES = (".otf", ".ttf", ".woff", ".woff2")


class EpubError(ValueError):
    """Validation or parse error with a user-facing German message."""


def safe_name(value: object, fallback: str = "Unbenannt") -> str:
    """Return a single Windows-safe filename component, keeping umlauts and readable text."""
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFC", text)
    text = _INVALID_FILENAME_CHARS.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip(" .")
    if len(text) > MAX_SAFE_NAME_CHARS:
        text = text[:MAX_SAFE_NAME_CHARS].rstrip(" .")
    if not text:
        return fallback
    stem = text.split(".", 1)[0].strip(" .").upper()
    if stem in _RESERVED_NAMES:
        text = "_" + text
        if len(text) > MAX_SAFE_NAME_CHARS:
            text = text[:MAX_SAFE_NAME_CHARS].rstrip(" .")
    return text


def _clean_text(value: str) -> str:
    return _WHITESPACE.sub(" ", value.replace("\u200b", "").replace("\ufeff", "")).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _iter(element: ET.Element, name: str) -> list[ET.Element]:
    return [node for node in element.iter() if _local(node.tag) == name]


def _is_safe_entry_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or ":" in name or name.startswith("/"):
        return False
    parts = name.rstrip("/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _parse_href(base_file: str, href: object) -> tuple[str | None, str]:
    if not isinstance(href, str):
        return None, ""
    raw = href.strip()
    if not raw:
        return None, ""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", raw):
        return None, ""  # external scheme, never fetched
    path_part, _, fragment = raw.partition("#")
    path_part = path_part.split("?", 1)[0]
    fragment = unquote(fragment)
    if not path_part:
        return base_file, fragment
    decoded = unquote(path_part)
    if "\x00" in decoded or "\\" in decoded:
        raise EpubError("EPUB enthält einen unsicheren Verweis.")
    base_dir = posixpath.dirname(base_file)
    normalized = posixpath.normpath(posixpath.join(base_dir, decoded) if base_dir else decoded)
    if (
        normalized in (".", "..")
        or normalized.startswith("../")
        or normalized.startswith("/")
        or ":" in normalized
    ):
        raise EpubError("EPUB enthält einen unsicheren Verweis.")
    return normalized, fragment


def _decode_markup(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    match = re.match(rb"\s*<\?xml[^>]*encoding=[\"']([A-Za-z0-9._-]+)[\"']", data)
    if match:
        try:
            return data.decode(match.group(1).decode("ascii"), errors="replace")
        except LookupError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


class _Reader:
    def __init__(self, archive: zipfile.ZipFile, names: dict[str, str]) -> None:
        self.archive = archive
        self.names = names
        self.total = 0

    def find(self, path: str) -> str | None:
        if path in self.names:
            return path
        return None

    def read(self, name: str, missing_message: str) -> bytes:
        actual = self.find(name)
        if actual is None:
            raise EpubError(missing_message)
        info = self.archive.getinfo(actual)
        if info.file_size > MAX_DOCUMENT_BYTES:
            raise EpubError("EPUB enthält eine übermäßig große Datei (mögliche ZIP-Bombe).")
        try:
            with self.archive.open(info, "r") as handle:
                data = handle.read(MAX_DOCUMENT_BYTES + 1)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, OSError) as exc:
            raise EpubError("EPUB ist beschädigt oder verwendet ein nicht unterstütztes Verfahren.") from exc
        if len(data) > MAX_DOCUMENT_BYTES:
            raise EpubError("EPUB enthält eine übermäßig große Datei (mögliche ZIP-Bombe).")
        self.total += len(data)
        if self.total > MAX_TOTAL_TEXT_BYTES:
            raise EpubError("EPUB enthält zu viel Text (mögliche ZIP-Bombe).")
        return data


def _open_archive(path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path, "r")
    except FileNotFoundError as exc:
        raise EpubError("EPUB-Datei wurde nicht gefunden.") from exc
    except PermissionError as exc:
        raise EpubError("EPUB-Datei kann nicht gelesen werden (kein Zugriff).") from exc
    except (zipfile.BadZipFile, OSError) as exc:
        raise EpubError("Keine gültige EPUB-Datei (ZIP-Container beschädigt oder kein ZIP).") from exc


def _validate_archive(archive: zipfile.ZipFile) -> dict[str, str]:
    infos = archive.infolist()
    if not infos:
        raise EpubError("Keine gültige EPUB-Datei (leerer ZIP-Container).")
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise EpubError("EPUB enthält zu viele Dateien (mögliche ZIP-Bombe).")
    total = 0
    names: dict[str, str] = {}
    folded: dict[str, str] = {}
    for info in infos:
        name = info.filename
        if not _is_safe_entry_name(name):
            raise EpubError("EPUB enthält einen unsicheren Dateipfad.")
        if info.flag_bits & 0x1:
            raise EpubError("EPUB ist verschlüsselt oder DRM-geschützt und wird nicht unterstützt.")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise EpubError("EPUB verwendet ein nicht unterstütztes Kompressionsverfahren.")
        total += info.file_size
        if total > MAX_TOTAL_UNCOMPRESSED:
            raise EpubError("EPUB überschreitet die zulässige Größe (mögliche ZIP-Bombe).")
        names[name] = name
        folded.setdefault(name.casefold(), name)
    for key, actual in folded.items():
        names.setdefault(key, actual)
    return names


def _check_drm(reader: _Reader, entries: set[str]) -> None:
    if "META-INF/rights.xml" in entries:
        raise EpubError("EPUB ist DRM-geschützt und wird nicht unterstützt.")
    if "META-INF/encryption.xml" not in entries:
        return
    data = reader.read("META-INF/encryption.xml", "EPUB ist unvollständig (Verschlüsselungsliste fehlt).")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise EpubError("EPUB enthält eine unlesbare Verschlüsselungsliste (DRM oder beschädigt).") from exc
    for encrypted in _iter(root, "EncryptedData"):
        references = [ref.get("URI") or "" for ref in _iter(encrypted, "CipherReference")]
        if not references:
            raise EpubError("EPUB enthält verschlüsselte Inhalte (DRM-geschützt).")
        for uri in references:
            path = unquote(uri.split("#", 1)[0].split("?", 1)[0]).lower()
            if not path.endswith(_FONT_SUFFIXES):
                raise EpubError("EPUB enthält verschlüsselte Inhalte (DRM-geschützt).")


class _NavParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.navs: list[dict[str, object]] = []
        self._stack: list[dict[str, object]] = []
        self._anchor: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        if tag == "nav":
            nav = {"type": attr.get("epub:type", ""), "entries": []}
            self.navs.append(nav)
            self._stack.append(nav)
        elif tag == "a" and self._stack:
            self._anchor = {"href": attr.get("href", ""), "parts": []}

    def handle_data(self, data: str) -> None:
        if self._anchor is not None:
            self._anchor["parts"].append(data)  # type: ignore[union-attr]

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._close_anchor()
        elif tag == "nav" and self._stack:
            self._close_anchor()
            self._stack.pop()

    def close(self) -> None:
        super().close()
        self._close_anchor()

    def _close_anchor(self) -> None:
        if self._anchor is None:
            return
        anchor, self._anchor = self._anchor, None
        href = str(anchor["href"]).strip()
        title = _clean_text("".join(anchor["parts"]))  # type: ignore[arg-type]
        if href and self._stack:
            entries = self._stack[-1]["entries"]
            entries.append((href, title))  # type: ignore[union-attr]


def _parse_nav(data: bytes) -> list[tuple[str, str]]:
    parser = _NavParser()
    try:
        parser.feed(_decode_markup(data))
        parser.close()
    except Exception:
        return []
    if not parser.navs:
        return []
    selected = next(
        (nav for nav in parser.navs if "toc" in str(nav["type"]).lower().split()),
        None,
    )
    if selected is None:
        selected = next((nav for nav in parser.navs if nav["entries"]), parser.navs[0])
    return list(selected["entries"])  # type: ignore[arg-type]


def _parse_ncx(data: bytes) -> list[tuple[str, str]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    nav_map = next(iter(_iter(root, "navMap")), None)
    if nav_map is None:
        return []
    entries: list[tuple[str, str]] = []

    def walk(element: ET.Element) -> None:
        for child in element:
            if _local(child.tag) != "navPoint":
                continue
            label = ""
            for nav_label in _children(child, "navLabel"):
                texts = _children(nav_label, "text")
                if texts:
                    label = _clean_text("".join(texts[0].itertext()))
                    break
            contents = _children(child, "content")
            src = (contents[0].get("src") or "").strip() if contents else ""
            if src:
                entries.append((src, label))
            walk(child)

    walk(nav_map)
    return entries


_SKIP_TAGS = {"head", "title", "script", "style", "noscript", "template", "svg", "math", "rt", "rp", "nav"}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
    "source", "track", "wbr",
}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "body", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
    "html", "li", "main", "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th",
    "thead", "tr", "ul",
}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BR = "\u2028"
_INLINE_SPACE = re.compile(r"[ \t\r\n\f\v\xa0\u200b]+")


def _normalize_block(raw: str) -> str:
    lines: list[str] = []
    for line in raw.replace("\u200b", "").split(_BR):
        cleaned = _INLINE_SPACE.sub(" ", line).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _is_hidden(attrs: dict[str, str]) -> bool:
    if "hidden" in attrs:
        return True
    if attrs.get("aria-hidden", "").strip().lower() == "true":
        return True
    if _HIDDEN_STYLE.search(attrs.get("style", "")):
        return True
    kinds = set(attrs.get("epub:type", "").lower().split())
    if kinds & _NAV_TYPES:
        return True
    role = attrs.get("role", "").strip().lower()
    return role in {"doc-toc", "doc-pagelist"}


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, object]] = []
        self._buffer: list[str] = []
        self._skip_depth = 0
        self._heading: int | None = None
        self._pending: list[str] = []
        self._inline: list[tuple[str, int]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        if self._skip_depth:
            if tag not in _VOID_TAGS:
                self._skip_depth += 1
            return
        if tag in _SKIP_TAGS or _is_hidden(attr):
            if tag not in _VOID_TAGS:
                self._skip_depth = 1
            return
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag == "br":
            self._buffer.append(_BR)
            return
        anchor = attr.get("id") or (attr.get("name") if tag == "a" else "")
        if anchor:
            self._register_anchor(anchor)
        if tag in _HEADING_TAGS:
            self._heading = int(tag[1])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._skip_depth:
            if tag not in _VOID_TAGS:
                self._skip_depth -= 1
            return
        if tag in _BLOCK_TAGS:
            self._flush()
            if tag in _HEADING_TAGS:
                self._heading = None

    def handle_data(self, data: str) -> None:
        if not self._skip_depth and data:
            self._buffer.append(data)

    def close(self) -> None:
        super().close()
        self._flush()

    def _register_anchor(self, value: str) -> None:
        visible = bool(_normalize_block("".join(self._buffer)))
        if visible:
            self._inline.append((value, sum(len(part) for part in self._buffer)))
        else:
            self._pending.append(value)

    def _flush(self) -> None:
        raw = "".join(self._buffer)
        self._buffer.clear()
        inline, self._inline = self._inline, []
        text = _normalize_block(raw)
        if not text:
            self._pending.extend(name for name, _ in inline)
            return
        anchors: list[tuple[str, int]] = [(name, 0) for name in self._pending]
        self._pending = []
        for name, position in inline:
            prefix = _normalize_block(raw[:position])
            offset = len(prefix) if prefix and text.startswith(prefix) else 0
            anchors.append((name, min(offset, len(text))))
        self.blocks.append({"text": text, "heading": self._heading, "anchors": anchors})

    def finish(self) -> dict[str, object]:
        parts: list[str] = []
        anchors: dict[str, int] = {}
        headings: list[tuple[int, int, str]] = []
        offset = 0
        for block in self.blocks:
            text = str(block["text"])
            if parts:
                offset += 2
            start = offset
            for name, relative in block["anchors"]:  # type: ignore[union-attr]
                anchors.setdefault(name, min(start + relative, start + len(text)))
            heading = block["heading"]
            if isinstance(heading, int):
                title = _clean_text(text.replace("\n", " "))
                if title:
                    headings.append((start, heading, title))
            parts.append(text)
            offset += len(text)
        document = "\n\n".join(parts)
        for name in self._pending:
            anchors.setdefault(name, len(document))
        return {"text": document, "anchors": anchors, "headings": headings}


def _parse_document(data: bytes) -> dict[str, object]:
    parser = _TextParser()
    try:
        parser.feed(_decode_markup(data))
        parser.close()
    except Exception:
        parser.blocks.clear()
    return parser.finish()


def _is_document_item(item: dict[str, object]) -> bool:
    media_type = str(item["media_type"]).lower()
    path = str(item["path"]).lower()
    return (
        media_type in {"application/xhtml+xml", "text/html", "application/x-dtbook+xml"}
        or path.endswith((".xhtml", ".html", ".htm"))
    )


def parse_epub(path: str | Path, filename: str | None = None) -> dict[str, object]:
    """Parse an EPUB into {"title", "author", "chapters": [{"title", "text"}]}."""
    source = Path(path)
    archive = _open_archive(source)
    with archive:
        entries = _validate_archive(archive)
        entry_names = set(archive.namelist())
        reader = _Reader(archive, entries)
        _check_drm(reader, entry_names)

        container_data = reader.read("META-INF/container.xml", "EPUB ist unvollständig (META-INF/container.xml fehlt).")
        try:
            container = ET.fromstring(container_data)
        except ET.ParseError as exc:
            raise EpubError("META-INF/container.xml ist beschädigt.") from exc
        opf_path = ""
        for rootfile in _iter(container, "rootfile"):
            candidate = (rootfile.get("full-path") or "").strip()
            if candidate:
                if not _is_safe_entry_name(candidate) or ".." in candidate.split("/"):
                    raise EpubError("EPUB enthält einen unsicheren Verweis.")
                opf_path = posixpath.normpath(candidate)
                break
        if not opf_path:
            raise EpubError("EPUB ist unvollständig (kein OPF-Paket in container.xml).")
        actual_opf = reader.find(opf_path)
        if actual_opf is None:
            raise EpubError("EPUB ist unvollständig (OPF-Paket fehlt).")
        opf_path = actual_opf
        opf_data = reader.read(opf_path, "EPUB ist unvollständig (OPF-Paket fehlt).")
        try:
            opf = ET.fromstring(opf_data)
        except ET.ParseError as exc:
            raise EpubError("OPF-Paket ist beschädigt.") from exc

        metadata = next(iter(_children(opf, "metadata")), None)
        title = ""
        author = ""
        if metadata is not None:
            for node in _iter(metadata, "title"):
                title = _clean_text("".join(node.itertext()))
                if title:
                    break
            creators: list[str] = []
            for node in _iter(metadata, "creator"):
                name = _clean_text("".join(node.itertext()))
                if name and name not in creators:
                    creators.append(name)
            author = ", ".join(creators)
        if not title:
            fallback_name = filename if filename else source.name
            title = Path(str(fallback_name)).stem.strip() or "Unbenannt"

        manifest: dict[str, dict[str, object]] = {}
        for item in _iter(opf, "item"):
            item_id = (item.get("id") or "").strip()
            href = item.get("href")
            if not item_id or not href:
                continue
            resolved, _ = _parse_href(opf_path, href)
            if resolved is None:
                continue
            canonical = reader.find(resolved) or resolved
            manifest[item_id] = {
                "path": canonical,
                "media_type": item.get("media-type") or "",
                "properties": set((item.get("properties") or "").lower().split()),
            }

        spine_element = next(iter(_iter(opf, "spine")), None)
        if spine_element is None:
            raise EpubError("EPUB enthält keine Lesereihenfolge (Spine).")
        spine_items: list[dict[str, object]] = []
        for itemref in _children(spine_element, "itemref"):
            idref = (itemref.get("idref") or "").strip()
            item = manifest.get(idref)
            if item is None:
                raise EpubError("EPUB-Spine verweist auf ein unbekanntes Dokument.")
            spine_items.append(item)
        if not spine_items:
            raise EpubError("EPUB enthält keine Lesereihenfolge (leere Spine).")

        nav_item = next(
            (item for item in manifest.values() if "nav" in item["properties"]),  # type: ignore[operator]
            None,
        )
        nav_path = str(nav_item["path"]) if nav_item is not None else None

        table_of_contents: list[tuple[str, str]] = []
        toc_base = nav_path
        if nav_path and reader.find(nav_path):
            toc_entries = _parse_nav(reader.read(nav_path, "Navigation fehlt."))
            if toc_entries:
                table_of_contents = toc_entries
        if not table_of_contents:
            ncx_toc_id = (spine_element.get("toc") or "").strip()
            ncx_item = manifest.get(ncx_toc_id) if ncx_toc_id else None
            if ncx_item is None:
                ncx_item = next(
                    (
                        item for item in manifest.values()
                        if str(item["media_type"]).lower() == "application/x-dtbncx+xml"
                    ),
                    None,
                )
            if ncx_item is not None and reader.find(str(ncx_item["path"])):
                toc_base = str(ncx_item["path"])
                table_of_contents = _parse_ncx(reader.read(toc_base, "Inhaltsverzeichnis fehlt."))

        documents: list[dict[str, object]] = []
        for item in spine_items:
            doc_path = str(item["path"])
            if doc_path == nav_path or not _is_document_item(item):
                continue
            if reader.find(doc_path) is None:
                raise EpubError("EPUB ist unvollständig (Spine-Dokument fehlt).")
            data = reader.read(doc_path, "EPUB ist unvollständig (Spine-Dokument fehlt).")
            parsed = _parse_document(data)
            parsed["path"] = doc_path
            documents.append(parsed)
        if not documents:
            raise EpubError("EPUB enthält keine lesbaren Kapitel.")

        global_parts: list[str] = []
        global_offset = 0
        starts: list[int] = []
        anchors: list[dict[str, int]] = []
        headings: list[tuple[int, int, str]] = []
        for doc in documents:
            text = str(doc["text"])
            if not text:
                starts.append(global_offset)
                anchors.append({})
                continue
            if global_parts:
                global_offset += 2
            starts.append(global_offset)
            local_anchors = doc["anchors"]
            anchors.append({name: global_offset + offset for name, offset in local_anchors.items()})  # type: ignore[union-attr]
            for offset, level, heading_text in doc["headings"]:  # type: ignore[union-attr]
                headings.append((global_offset + offset, level, heading_text))
            global_parts.append(text)
            global_offset += len(text)
        full_text = "\n\n".join(global_parts)

        spine_index_by_path: dict[str, int] = {}
        for index, doc in enumerate(documents):
            spine_index_by_path.setdefault(str(doc["path"]), index)

        cuts: list[tuple[int, str]] = []
        seen_cuts: set[tuple[int, int, str]] = set()
        for href, label in table_of_contents:
            target_path, fragment = _parse_href(toc_base or opf_path, href)
            if target_path is None:
                continue
            doc_index = spine_index_by_path.get(target_path)
            if doc_index is None:
                lowered = next(
                    (idx for path, idx in spine_index_by_path.items() if path.casefold() == target_path.casefold()),
                    None,
                )
                if lowered is None:
                    continue
                doc_index = lowered
            if fragment:
                local_offset = anchors[doc_index].get(fragment)
                if local_offset is None:
                    continue
                position = local_offset
            else:
                position = starts[doc_index]
            key = (doc_index, position, fragment)
            if key in seen_cuts:
                continue
            seen_cuts.add(key)
            cuts.append((position, _clean_text(label)))

        if cuts:
            cuts.sort(key=lambda entry: entry[0])
            chapters = _chapters_from_cuts(full_text, cuts, headings)
        else:
            chapters = _fallback_chapters(documents, full_text, headings)
        return {"title": title, "author": author, "chapters": chapters}


def _first_heading(headings: list[tuple[int, int, str]], start: int, end: int) -> str:
    for offset, _level, title in headings:
        if start <= offset < end:
            return title
    return ""


def _chapters_from_cuts(
    full_text: str,
    cuts: list[tuple[int, str]],
    headings: list[tuple[int, int, str]],
) -> list[dict[str, str]]:
    chapters: list[dict[str, str]] = []
    first_position = cuts[0][0]
    if first_position > 0:
        leading = full_text[:first_position].strip()
        if leading:
            title = _first_heading(headings, 0, first_position)
            chapters.append({"title": title or "Kapitel_001", "text": leading})
    for index, (start, label) in enumerate(cuts):
        end = cuts[index + 1][0] if index + 1 < len(cuts) else len(full_text)
        text = full_text[start:end].strip()
        title = label or _first_heading(headings, start, end)
        if not title:
            title = f"Kapitel_{len(chapters) + 1:03d}"
        chapters.append({"title": title, "text": text})
    return chapters


def _fallback_chapters(
    documents: list[dict[str, object]],
    full_text: str,
    headings: list[tuple[int, int, str]],
) -> list[dict[str, str]]:
    if headings:
        counts = Counter(level for _offset, level, _title in headings)
        chosen = next((level for level in range(1, 7) if counts[level] >= 2), min(counts))
        cuts = [(offset, title) for offset, level, title in headings if level == chosen]
        cuts.sort(key=lambda entry: entry[0])
        return _chapters_from_cuts(full_text, cuts, headings)
    chapters: list[dict[str, str]] = []
    for index, doc in enumerate(documents):
        text = str(doc["text"]).strip()
        title = ""
        if doc["headings"]:  # type: ignore[truthy-bool]
            title = next(iter(doc["headings"]))[2]  # type: ignore[index]
        if not title:
            title = f"Kapitel_{index + 1:03d}"
        chapters.append({"title": title, "text": text})
    return chapters
