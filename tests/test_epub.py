"""Self-tests for EPUB import and safe filenames. Run: python tests/test_epub.py"""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from core import epub  # noqa: E402
from core.epub import EpubError, parse_epub, safe_name  # noqa: E402


def xhtml(body: str, *, title: str = "Dokument") -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<!DOCTYPE html>"
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        f"<head><title>{title}</title></head><body>{body}</body></html>"
    )


def build_opf(
    items: list[tuple[str, str, str, str]],
    spine: list[str],
    *,
    title: str | None = "Die Reise",
    creator: str | None = "Erika Mustermann",
    spine_attrs: str = "",
) -> str:
    metadata = ""
    if title is not None:
        metadata += f"<dc:title>{title}</dc:title>"
    if creator is not None:
        metadata += f"<dc:creator>{creator}</dc:creator>"
    manifest = "".join(
        f'<item id="{iid}" href="{href}" media-type="{media}"'
        + (f' properties="{props}"' if props else "")
        + "/>"
        for iid, href, media, props in items
    )
    spine_xml = "".join(f'<itemref idref="{sid}"/>' for sid in spine)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">{metadata}</metadata>'
        f"<manifest>{manifest}</manifest>"
        f"<spine{spine_attrs}>{spine_xml}</spine>"
        "</package>"
    )


def nav_doc(entries: list[tuple[str, str]], *, extra_nav: str = "") -> str:
    links = "".join(f'<li><a href="{href}">{label}</a></li>' for href, label in entries)
    return xhtml(f'{extra_nav}<nav epub:type="toc"><ol>{links}</ol></nav>')


def ncx_doc(points: list[tuple[str, str, list[tuple[str, str]]]]) -> str:
    def point(title: str, src: str, children: list[tuple[str, str]]) -> str:
        nested = "".join(
            f'<navPoint id="n{i}"><navLabel><text>{child_title}</text></navLabel>'
            f'<content src="{child_src}"/></navPoint>'
            for i, (child_title, child_src) in enumerate(children)
        )
        return (
            "<navPoint><navLabel><text>"
            + title
            + "</text></navLabel><content src=\""
            + src
            + '"/>'
            + nested
            + "</navPoint>"
        )

    body = "".join(point(title, src, children) for title, src, children in points)
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f"<navMap>{body}</navMap></ncx>"
    )


class EpubTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_epub(
        self,
        files: dict[str, str | bytes],
        name: str = "book.epub",
        *,
        opf_path: str = "OEBPS/content.opf",
        container_xml: str | None = None,
        include_container: bool = True,
    ) -> Path:
        path = self.tmp / name
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            if include_container:
                if container_xml is None:
                    container_xml = (
                        '<?xml version="1.0" encoding="utf-8"?>'
                        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
                        "<rootfiles>"
                        f'<rootfile full-path="{opf_path}" media-type="application/oebps-package+xml"/>'
                        "</rootfiles></container>"
                    )
                archive.writestr("META-INF/container.xml", container_xml)
            for file_name, content in files.items():
                archive.writestr(file_name, content)
        return path


class SafeNameTests(unittest.TestCase):
    def test_keeps_umlauts_and_readable_names(self) -> None:
        self.assertEqual(safe_name("Die Reise_Kapitel 1"), "Die Reise_Kapitel 1")
        self.assertEqual(safe_name("Über Höhen, Straßen & Träume"), "Über Höhen, Straßen & Träume")
        self.assertEqual(safe_name("Band 1 – Der Anfang"), "Band 1 – Der Anfang")
        self.assertEqual(safe_name("e\u0301"), "\u00e9")

    def test_replaces_windows_invalid_and_control_characters(self) -> None:
        self.assertEqual(safe_name('a<b>c:d"e/f\\g|h?i*j'), "a b c d e f g h i j")
        self.assertEqual(safe_name("Ka\tpitel\x00\n1"), "Ka pitel 1")

    def test_strips_trailing_dots_and_spaces(self) -> None:
        self.assertEqual(safe_name("  Kapitel 1 . .  "), "Kapitel 1")
        self.assertEqual(safe_name("..."), "Unbenannt")
        self.assertEqual(safe_name(" . "), "Unbenannt")

    def test_reserved_device_names_get_prefix(self) -> None:
        for name in ("CON", "PRN", "AUX", "NUL", "COM1", "COM9", "LPT1", "LPT9"):
            self.assertEqual(safe_name(name), "_" + name)
        self.assertEqual(safe_name("con.txt"), "_con.txt")
        self.assertEqual(safe_name("CONSOLE"), "CONSOLE")
        self.assertEqual(safe_name("COM10"), "COM10")

    def test_empty_and_none_fall_back(self) -> None:
        self.assertEqual(safe_name(""), "Unbenannt")
        self.assertEqual(safe_name("   "), "Unbenannt")
        self.assertEqual(safe_name(None), "Unbenannt")

    def test_limits_length_without_trailing_dot_or_space(self) -> None:
        self.assertEqual(len(safe_name("x" * 300)), 120)
        truncated = safe_name("a" * 118 + ". .")
        self.assertLessEqual(len(truncated), 120)
        self.assertFalse(truncated.endswith((".", " ")))
        reserved_long = safe_name("CON." + "x" * 200)
        self.assertLessEqual(len(reserved_long), 120)
        self.assertTrue(reserved_long.startswith("_CON"))
        self.assertEqual(safe_name("CON" + "x" * 200), "CON" + "x" * 117)


class ParseEpubTests(EpubTestCase):
    def test_epub3_nav_metadata_fragments_and_cleanup(self) -> None:
        ch1 = xhtml(
            "<h1>Kapitel 1</h1>"
            "<p>Der Anfang – mit Umlauten: Äpfel, Öl, Übung, Straße.</p>"
            "<p>Zweiter Absatz &amp; mehr.<br/>Neue Zeile.</p>"
            "<script>alert('weg')</script><style>p{color:red}</style>"
            "<nav>Nur Navigation</nav><p hidden>Geheim</p>"
            '<p>Fußnote bleibt<span style="display: none">unsichtbar</span> erhalten.</p>'
            '<img src="https://example.invalid/bild.png" alt="Bild"/>'
        )
        ch2 = xhtml(
            '<h2 id="k2">Kapitel 2</h2><p>Text zwei.</p>'
            '<h2 id="k3">Kapitel 3</h2><p>Text drei.</p>'
        )
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("ch1", "ch1.xhtml", "application/xhtml+xml", ""),
                    ("ch2", "ch2.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch1", "ch2"],
            ),
            "OEBPS/nav.xhtml": nav_doc(
                [
                    ("ch1.xhtml", "Kapitel 1"),
                    ("ch2.xhtml#k2", "Kapitel 2"),
                    ("ch2.xhtml#k3", "Kapitel 3"),
                    ("https://example.invalid/x", "Extern"),
                ]
            ),
            "OEBPS/ch1.xhtml": ch1,
            "OEBPS/ch2.xhtml": ch2,
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual(result["title"], "Die Reise")
        self.assertEqual(result["author"], "Erika Mustermann")
        chapters = result["chapters"]
        self.assertEqual([c["title"] for c in chapters], ["Kapitel 1", "Kapitel 2", "Kapitel 3"])
        first = chapters[0]["text"]
        self.assertIn("Äpfel, Öl, Übung, Straße.", first)
        self.assertIn("Zweiter Absatz & mehr.\nNeue Zeile.", first)
        self.assertIn("Fußnote bleibt erhalten.", first)
        self.assertNotIn("weg", first)
        self.assertNotIn("color:red", first)
        self.assertNotIn("Nur Navigation", first)
        self.assertNotIn("Geheim", first)
        self.assertNotIn("unsichtbar", first)
        self.assertEqual(chapters[1]["text"], "Kapitel 2\n\nText zwei.")
        self.assertEqual(chapters[2]["text"], "Kapitel 3\n\nText drei.")

    def test_epub2_ncx_nested_navigation_and_filename_title_fallback(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
                    ("ch1", "ch1.xhtml", "application/xhtml+xml", ""),
                    ("ch2", "ch2.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch1", "ch2"],
                title=None,
                creator=None,
                spine_attrs=' toc="ncx"',
            ),
            "OEBPS/toc.ncx": ncx_doc(
                [
                    (
                        "Erster Teil",
                        "ch1.xhtml",
                        [("Abschnitt A", "ch1.xhtml#a")],
                    ),
                    ("Abschnitt B", "ch2.xhtml", []),
                ]
            ),
            "OEBPS/ch1.xhtml": xhtml('<p>Vorwort.</p><h2 id="a">Abschnitt A</h2><p>A-Text.</p>'),
            "OEBPS/ch2.xhtml": xhtml("<p>B-Text.</p>"),
        }
        path = self.write_epub(files, name="upload.tmp")
        result = parse_epub(path, filename="Mein Upload.epub")
        self.assertEqual(result["title"], "Mein Upload")
        self.assertEqual(result["author"], "")
        self.assertEqual([c["title"] for c in result["chapters"]], ["Erster Teil", "Abschnitt A", "Abschnitt B"])
        self.assertEqual(result["chapters"][0]["text"], "Vorwort.")
        self.assertEqual(result["chapters"][1]["text"], "Abschnitt A\n\nA-Text.")
        self.assertEqual(result["chapters"][2]["text"], "B-Text.")
        self.assertEqual(parse_epub(path)["title"], "upload")

    def test_nav_prefers_toc_over_landmarks(self) -> None:
        landmarks = (
            '<nav epub:type="landmarks"><ol><li><a href="ch2.xhtml">Landmarke</a></li></ol></nav>'
        )
        toc = (
            '<nav epub:type="toc"><ol>'
            '<li><a href="ch1.xhtml">Kapitel Eins</a></li>'
            '<li><a href="ch2.xhtml">Kapitel Zwei</a></li>'
            "</ol></nav>"
        )
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("ch1", "ch1.xhtml", "application/xhtml+xml", ""),
                    ("ch2", "ch2.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch1", "ch2"],
            ),
            "OEBPS/nav.xhtml": xhtml(landmarks + toc),
            "OEBPS/ch1.xhtml": xhtml("<p>Eins.</p>"),
            "OEBPS/ch2.xhtml": xhtml("<p>Zwei.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Kapitel Eins", "Kapitel Zwei"])

    def test_chapter_spans_multiple_spine_files(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("a", "ch1a.xhtml", "application/xhtml+xml", ""),
                    ("b", "ch1b.xhtml", "application/xhtml+xml", ""),
                    ("c", "ch2.xhtml", "application/xhtml+xml", ""),
                ],
                ["a", "b", "c"],
            ),
            "OEBPS/nav.xhtml": nav_doc([("ch1a.xhtml", "Kapitel 1"), ("ch2.xhtml", "Kapitel 2")]),
            "OEBPS/ch1a.xhtml": xhtml("<p>Teil eins.</p>"),
            "OEBPS/ch1b.xhtml": xhtml("<p>Teil zwei.</p>"),
            "OEBPS/ch2.xhtml": xhtml("<p>Nächstes Kapitel.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Kapitel 1", "Kapitel 2"])
        self.assertEqual(result["chapters"][0]["text"], "Teil eins.\n\nTeil zwei.")
        self.assertEqual(result["chapters"][1]["text"], "Nächstes Kapitel.")

    def test_empty_toc_chapters_visible_and_unnamed_title_from_heading(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("empty", "empty.xhtml", "application/xhtml+xml", ""),
                    ("titled", "titled.xhtml", "application/xhtml+xml", ""),
                ],
                ["empty", "titled"],
            ),
            "OEBPS/nav.xhtml": nav_doc([("empty.xhtml", "Leerer Teil"), ("titled.xhtml", "")]),
            "OEBPS/empty.xhtml": xhtml('<div><img src="cover.jpg" alt="Cover"/></div>'),
            "OEBPS/titled.xhtml": xhtml("<h1>Aus Überschrift</h1><p>Inhalt.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual(
            [(c["title"], c["text"]) for c in result["chapters"]],
            [("Leerer Teil", ""), ("Aus Überschrift", "Aus Überschrift\n\nInhalt.")],
        )

    def test_url_encoded_href_and_fragment(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("ch", "chapter one.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch"],
            ),
            "OEBPS/nav.xhtml": nav_doc(
                [
                    ("chapter%20one.xhtml", "Start"),
                    ("chapter%20one.xhtml#abs%2D1", "Mitte"),
                ]
            ),
            "OEBPS/chapter one.xhtml": xhtml(
                '<p>Anfang.</p><h2 id="abs-1">Mitte</h2><p>Schluss.</p>'
            ),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Start", "Mitte"])
        self.assertEqual(result["chapters"][0]["text"], "Anfang.")
        self.assertEqual(result["chapters"][1]["text"], "Mitte\n\nSchluss.")

    def test_fallback_headings_single_file_keeps_leading_content(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [("ch", "book.xhtml", "application/xhtml+xml", "")],
                ["ch"],
            ),
            "OEBPS/book.xhtml": xhtml(
                "<h1>Buch</h1><p>Vorwort.</p>"
                "<h2>Erstes Kapitel</h2><p>Eins.</p>"
                "<h2>Zweites Kapitel</h2><p>Zwei.</p>"
            ),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual(
            [c["title"] for c in result["chapters"]],
            ["Buch", "Erstes Kapitel", "Zweites Kapitel"],
        )
        self.assertEqual(result["chapters"][0]["text"], "Buch\n\nVorwort.")
        self.assertEqual(result["chapters"][1]["text"], "Erstes Kapitel\n\nEins.")

    def test_fallback_headings_across_spine_documents(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("a", "a.xhtml", "application/xhtml+xml", ""),
                    ("b", "b.xhtml", "application/xhtml+xml", ""),
                ],
                ["a", "b"],
            ),
            "OEBPS/a.xhtml": xhtml("<h1>Alpha</h1><p>A.</p>"),
            "OEBPS/b.xhtml": xhtml("<h1>Beta</h1><p>B.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Alpha", "Beta"])
        self.assertEqual([c["text"] for c in result["chapters"]], ["Alpha\n\nA.", "Beta\n\nB."])

    def test_fallback_spine_documents_without_headings_numbered_and_empty(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("a", "a.xhtml", "application/xhtml+xml", ""),
                    ("b", "b.xhtml", "application/xhtml+xml", ""),
                    ("c", "c.xhtml", "application/xhtml+xml", ""),
                ],
                ["a", "b", "c"],
            ),
            "OEBPS/a.xhtml": xhtml("<p>Nur Text eins.</p>"),
            "OEBPS/b.xhtml": xhtml("<p>Nur Text zwei.</p>"),
            "OEBPS/c.xhtml": xhtml(""),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual(
            [(c["title"], c["text"]) for c in result["chapters"]],
            [
                ("Kapitel_001", "Nur Text eins."),
                ("Kapitel_002", "Nur Text zwei."),
                ("Kapitel_003", ""),
            ],
        )

    def test_broken_toc_falls_back_to_headings(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                    ("ch", "ch.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch"],
            ),
            "OEBPS/nav.xhtml": nav_doc(
                [("missing.xhtml", "Weg"), ("ch.xhtml#nicht-da", "Auch weg")]
            ),
            "OEBPS/ch.xhtml": xhtml("<h1>Gerettet</h1><p>Text.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Gerettet"])

    def test_linear_no_footnotes_are_not_dropped(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [
                    ("ch", "ch.xhtml", "application/xhtml+xml", ""),
                    ("fn", "footnotes.xhtml", "application/xhtml+xml", ""),
                ],
                ["ch", "fn"],
            ),
            "OEBPS/ch.xhtml": xhtml("<h1>Kapitel</h1><p>Text mit Fußnote.</p>"),
            "OEBPS/footnotes.xhtml": xhtml("<h1>Fußnoten</h1><p>Anmerkung eins.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual([c["title"] for c in result["chapters"]], ["Kapitel", "Fußnoten"])
        self.assertIn("Anmerkung eins.", result["chapters"][1]["text"])

    def test_font_obfuscation_allowed_content_encryption_rejected(self) -> None:
        def encryption_xml(uri: str) -> str:
            return (
                '<?xml version="1.0"?>'
                '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                "<EncryptedData>"
                '<EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>'
                f'<CipherData><CipherReference URI="{uri}"/></CipherData>'
                "</EncryptedData></encryption>"
            )

        base_files = {
            "OEBPS/content.opf": build_opf(
                [("ch", "ch.xhtml", "application/xhtml+xml", "")], ["ch"]
            ),
            "OEBPS/ch.xhtml": xhtml("<h1>Kapitel</h1><p>Text.</p>"),
            "OEBPS/fonts/font.otf": b"dummy",
        }
        allowed = dict(base_files)
        allowed["META-INF/encryption.xml"] = encryption_xml("OEBPS/fonts/font.otf")
        self.assertEqual(parse_epub(self.write_epub(allowed))["chapters"][0]["title"], "Kapitel")

        blocked = dict(base_files)
        blocked["META-INF/encryption.xml"] = encryption_xml("OEBPS/ch.xhtml")
        with self.assertRaises(EpubError) as context:
            parse_epub(self.write_epub(blocked))
        self.assertIn("DRM", str(context.exception))

        rights = dict(base_files)
        rights["META-INF/rights.xml"] = "<rights/>"
        with self.assertRaises(EpubError):
            parse_epub(self.write_epub(rights))

    def test_invalid_zips_and_packages_rejected(self) -> None:
        not_a_zip = self.tmp / "kaputt.epub"
        not_a_zip.write_bytes(b"kein zip")
        with self.assertRaises(EpubError):
            parse_epub(not_a_zip)
        with self.assertRaises(EpubError):
            parse_epub(self.tmp / "fehlt.epub")

        no_container = self.write_epub({}, include_container=False)
        with self.assertRaises(EpubError):
            parse_epub(no_container)

        missing_opf = self.write_epub({"OEBPS/x.txt": "x"})
        with self.assertRaises(EpubError):
            parse_epub(missing_opf)

        bad_opf = self.write_epub({"OEBPS/content.opf": "<package><unclosed>"})
        with self.assertRaises(EpubError):
            parse_epub(bad_opf)

        no_spine = self.write_epub(
            {
                "OEBPS/content.opf": (
                    '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf">'
                    "<metadata/><manifest/></package>"
                )
            }
        )
        with self.assertRaises(EpubError):
            parse_epub(no_spine)

        missing_doc = self.write_epub(
            {
                "OEBPS/content.opf": build_opf(
                    [("ch", "ch.xhtml", "application/xhtml+xml", "")], ["ch"]
                )
            }
        )
        with self.assertRaises(EpubError):
            parse_epub(missing_doc)

        only_image = self.write_epub(
            {
                "OEBPS/content.opf": build_opf(
                    [("img", "cover.jpg", "image/jpeg", "")], ["img"]
                ),
                "OEBPS/cover.jpg": b"jpg",
            }
        )
        with self.assertRaises(EpubError):
            parse_epub(only_image)

    def test_path_traversal_rejected(self) -> None:
        traversal_entry = self.write_epub({"../evil.xhtml": xhtml("<p>boese</p>")})
        with self.assertRaises(EpubError):
            parse_epub(traversal_entry)

        backslash_entry = self.write_epub({"OEBPS\\evil.xhtml": xhtml("<p>boese</p>")})
        with self.assertRaises(EpubError):
            parse_epub(backslash_entry)

        bad_manifest = self.write_epub(
            {
                "OEBPS/content.opf": build_opf(
                    [("ch", "../../evil.xhtml", "application/xhtml+xml", "")], ["ch"]
                ),
                "evil.xhtml": xhtml("<p>boese</p>"),
            }
        )
        with self.assertRaises(EpubError):
            parse_epub(bad_manifest)

        bad_container = self.write_epub(
            {
                "../content.opf": build_opf(
                    [("ch", "ch.xhtml", "application/xhtml+xml", "")], ["ch"]
                ),
                "OEBPS/ch.xhtml": xhtml("<p>Text</p>"),
            },
            container_xml=(
                '<?xml version="1.0"?>'
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="../content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>'
            ),
        )
        with self.assertRaises(EpubError):
            parse_epub(bad_container)

        bad_toc = self.write_epub(
            {
                "OEBPS/content.opf": build_opf(
                    [
                        ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                        ("ch", "ch.xhtml", "application/xhtml+xml", ""),
                    ],
                    ["ch"],
                ),
                "OEBPS/nav.xhtml": nav_doc([("../../evil.xhtml", "Boese")]),
                "OEBPS/ch.xhtml": xhtml("<h1>Kapitel</h1><p>Text</p>"),
            }
        )
        with self.assertRaises(EpubError):
            parse_epub(bad_toc)

    def test_zip_bomb_limits(self) -> None:
        files = {
            "OEBPS/content.opf": build_opf(
                [("ch", "ch.xhtml", "application/xhtml+xml", "")], ["ch"]
            ),
            "OEBPS/ch.xhtml": xhtml("<p>" + "x" * 500 + "</p>"),
        }
        path = self.write_epub(files)
        with mock.patch.object(epub, "MAX_DOCUMENT_BYTES", 200):
            with self.assertRaises(EpubError):
                parse_epub(path)
        with mock.patch.object(epub, "MAX_ARCHIVE_ENTRIES", 2):
            with self.assertRaises(EpubError):
                parse_epub(path)
        with mock.patch.object(epub, "MAX_TOTAL_UNCOMPRESSED", 10):
            with self.assertRaises(EpubError):
                parse_epub(path)

    def test_chapter_titles_keep_unicode_and_multiple_authors(self) -> None:
        files = {
            "OEBPS/content.opf": (
                '<?xml version="1.0"?>'
                '<package xmlns="http://www.idpf.org/2007/opf">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>  Über   die Reise  </dc:title>"
                "<dc:creator>Eins</dc:creator><dc:creator>Zwei</dc:creator>"
                "<dc:creator>Eins</dc:creator></metadata>"
                '<manifest><item id="ch" href="ch.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="ch"/></spine></package>'
            ),
            "OEBPS/ch.xhtml": xhtml("<p>Inhalt.</p>"),
        }
        result = parse_epub(self.write_epub(files))
        self.assertEqual(result["title"], "Über die Reise")
        self.assertEqual(result["author"], "Eins, Zwei")


if __name__ == "__main__":
    unittest.main(verbosity=2)
