"""Self-tests for startup link encoding, single-instance lock and port binding in app/main.py.

Run: python tests/test_main.py
"""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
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


class InstanceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "cache" / "realtts.lock"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_second_acquire_fails_until_release(self) -> None:
        first = main.InstanceLock(self.path)
        second = main.InstanceLock(self.path)
        self.assertTrue(first.acquire())
        try:
            self.assertFalse(second.acquire())
        finally:
            first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_shared_lock_path_is_same_for_app_and_updater(self) -> None:
        import update

        self.assertEqual(main.InstanceLock, update.InstanceLock)
        self.assertEqual(update.lock_path(self.root), self.path)
        first = main.InstanceLock(self.path)
        second = update.InstanceLock(update.lock_path(self.root))
        self.assertTrue(first.acquire())
        try:
            self.assertFalse(second.acquire())
        finally:
            first.release()

    def test_lock_is_released_when_holding_process_dies(self) -> None:
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "import main\n"
            f"lock = main.InstanceLock({str(self.path)!r})\n"
            "print('LOCKED' if lock.acquire() else 'BUSY', flush=True)\n"
            "sys.stdin.readline()\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            line = child.stdout.readline().strip()
            self.assertEqual(line, "LOCKED")
            contender = main.InstanceLock(self.path)
            self.assertFalse(contender.acquire())
            # Prozess ohne release() beenden (wie bei Absturz): OS gibt die Sperre frei.
            child.kill()
            child.wait(timeout=10)
            self.assertTrue(contender.acquire())
            contender.release()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
            if child.stdin is not None:
                child.stdin.close()
            if child.stdout is not None:
                child.stdout.close()


class PortBindingTests(unittest.TestCase):
    def _service(self):
        return object()

    def test_busy_fixed_port_fails_without_fallback(self) -> None:
        calls: list[tuple[str, int]] = []

        def failing(service, *, host: str, port: int, token: str, server_mode: bool):
            calls.append((host, port))
            raise OSError("address already in use")

        with self.assertRaises(OSError) as ctx:
            main._bind_server(failing, self._service(), host="127.0.0.1", port=8765,
                              token="t", server_mode=False)
        self.assertEqual(calls, [("127.0.0.1", 8765)])
        message = str(ctx.exception)
        self.assertIn("8765", message)
        self.assertIn("belegt", message)
        self.assertIn("config\\config.yaml", message)

    def test_explicit_port_zero_is_only_attempted_once(self) -> None:
        calls: list[tuple[str, int]] = []

        def failing(service, *, host: str, port: int, token: str, server_mode: bool):
            calls.append((host, port))
            raise OSError("kein Port frei")

        with self.assertRaises(OSError):
            main._bind_server(failing, self._service(), host="127.0.0.1", port=0,
                              token="t", server_mode=False)
        self.assertEqual(calls, [("127.0.0.1", 0)])

    def test_real_os_busy_port_does_not_fall_back_to_other_port(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        calls: list[int] = []

        def raw_bind(service, *, host: str, port: int, token: str, server_mode: bool):
            calls.append(port)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((host, port))
            except OSError:
                sock.close()
                raise
            return sock

        try:
            with self.assertRaises(OSError) as ctx:
                main._bind_server(raw_bind, self._service(), host="127.0.0.1", port=port,
                                  token="t", server_mode=False)
        finally:
            blocker.close()
        self.assertEqual(calls, [port])
        self.assertIn(str(port), str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
