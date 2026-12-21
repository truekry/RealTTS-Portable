"""Self-tests for startup link encoding in app/main.py. Run: python tests/test_main.py"""

from __future__ import annotations

import sys
import unittest
import urllib.parse
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import main  # noqa: E402


class TokenUrlTests(unittest.TestCase):
    def test_special_characters_are_encoded_in_query(self) -> None:
        tokens = ["a&b", "a#b", "a?b=1", "a b", "grüße&ä?ß#!", "token-123_ABC"]
        for token in tokens:
            with self.subTest(token=token):
                url = main._token_url("http://127.0.0.1:8765/", token)
                split = urllib.parse.urlsplit(url)
                self.assertEqual(split.query, "token=" + urllib.parse.quote(token, safe=""))
                self.assertEqual(split.fragment, "")
                self.assertEqual(urllib.parse.parse_qs(split.query)["token"], [token])
                self.assertNotIn(" ", url)


if __name__ == "__main__":
    unittest.main(verbosity=2)
