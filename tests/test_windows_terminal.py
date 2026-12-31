"""Native Windows lifecycle checks with local children only."""

import sys
import time
import unittest
from unittest.mock import patch

from interactive_ssh_mcp import win32_conpty as win
from interactive_ssh_mcp.windows_terminal import open_console
from interactive_ssh_mcp.sessions import SessionManager
from test_win32_conpty import current_handle_count

TIMEOUT_MS = 5000
SLEEP = "import time; time.sleep(30)"


@unittest.skipUnless(win.conpty_available(), "Requires Windows ConPTY")
class WindowsTests(unittest.TestCase):
    def child(self, source):
        command = [sys.executable, "-I", "-B", "-c", source]
        terminal = open_console(command, TIMEOUT_MS)
        self.addCleanup(terminal.close, TIMEOUT_MS)
        return terminal

    def drain(self, terminal):
        data = bytearray()
        deadline = time.monotonic() + TIMEOUT_MS / 1000
        while time.monotonic() < deadline:
            try:
                data.extend(terminal.read(TIMEOUT_MS, 4096))
            except EOFError:
                return bytes(data)
        self.fail("Console did not reach EOF.")

    def test_render_real_console_redraw(self):
        terminal = self.child(
            "import time\n"
            "print('progress 10%', end='', flush=True)\n"
            "time.sleep(0.1)\n"
            "print('\\rprogress 90%', end='', flush=True)\n"
        )
        manager = SessionManager()
        self.addCleanup(manager.close_all)
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=terminal):
            key = manager.open("local-test", TIMEOUT_MS)["session_id"]
        snapshot = ""
        for _ in range(32):
            result = manager.read(key, TIMEOUT_MS, mode="rendered")
            if result["status"] == "eof":
                break
            self.assertEqual(result["status"], "data")
            snapshot = result["text"]
        else:
            self.fail("Expected EOF after progress redraw.")
        self.assertEqual(snapshot.strip(), "progress 90%")

    def test_input_and_output_through_console(self):
        terminal = self.child("print('RESULT-' + input()[::-1], flush=True)")
        self.assertEqual(terminal.write(b"hello\r", TIMEOUT_MS), 6)
        self.assertIn(b"RESULT-olleh", self.drain(terminal))

    def test_open_via_session_manager_uses_alias_and_preserves_config(self):
        manager = SessionManager()
        self.addCleanup(manager.close_all)
        real_spawn = win.open_conpty_process

        def local_child(argv):
            self.assertTrue(argv[0].endswith("ssh.exe"))
            self.assertEqual(argv[1:], ["-tt", "--", "test-alias"])
            return real_spawn([sys.executable, "-I", "-B", "-c", "print('reply-' + input())"])

        with patch("interactive_ssh_mcp.windows_terminal.Path.is_file", return_value=True):
            with patch.object(win, "open_conpty_process", side_effect=local_child):
                key = manager.open("test-alias", TIMEOUT_MS)["session_id"]
        manager.write(key, "ready\r", TIMEOUT_MS)
        output = []
        for _ in range(32):
            result = manager.read(key, TIMEOUT_MS)
            if result["status"] == "eof":
                break
            self.assertEqual(result["status"], "data")
            output.append(result["text"])
        else:
            self.fail("Expected EOF after the local child exited.")
        self.assertIn("reply-ready", "".join(output))
        manager.close(key)

    def test_legacy_watcher_closes_console(self):
        with patch.object(win, "release_pseudo_console_available", return_value=False):
            terminal = self.child("print('legacy-marker')")
        self.assertIn(b"legacy-marker", self.drain(terminal))

    def test_repeat_lifecycle_releases_handles(self):
        baseline = current_handle_count()
        for _ in range(3):
            terminal = self.child("print('tail-marker')")
            self.assertIn(b"tail-marker", self.drain(terminal))
            terminal.close(TIMEOUT_MS)
        self.assertEqual(current_handle_count(), baseline)

    def test_stalled_write_cancel_and_close(self):
        baseline = current_handle_count()
        terminal = self.child(SLEEP)
        with patch.object(win.kernel32(), "CancelSynchronousIo",
                          wraps=win.kernel32().CancelSynchronousIo) as cancel:
            with self.assertRaises(TimeoutError):
                terminal.write(b"x" * (1024 * 1024), 200)
            self.assertTrue(cancel.called)
        # Prove cancellation stopped the writer independently of console teardown.
        terminal._writer.join(TIMEOUT_MS / 1000)
        self.assertFalse(terminal._writer.is_alive())
        terminal.close(TIMEOUT_MS)
        self.assertEqual(current_handle_count(), baseline)

    def test_handle_close_failure_retains_ownership(self):
        handle, other = win.create_pipe()
        self.addCleanup(handle.close)
        self.addCleanup(other.close)
        with patch.object(win.kernel32(), "CloseHandle", return_value=False):
            with self.assertRaises(win.Win32CallError):
                handle.close()
        self.assertFalse(handle.closed)
        handle.close()
        self.assertTrue(handle.closed)
