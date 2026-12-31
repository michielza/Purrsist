"""Launcher handshake and platform-gated local PTY tests. Never start SSH."""

import os
import sys
import time
import unittest
from unittest.mock import Mock, patch

from interactive_ssh_mcp import posix_launcher, posix_terminal

BUDGET_MS = 3000
WAIT_SECONDS = 3


class HandshakeTests(unittest.TestCase):
    def handshake(self, *chunks):
        stream = Mock()
        with patch.object(posix_terminal.select, "select", return_value=([stream], [], [])):
            with patch.object(os, "read", side_effect=chunks):
                posix_terminal._wait_for_launch(stream, time.monotonic() + WAIT_SECONDS)

    def test_split_success_marker_then_eof(self):
        self.handshake(b"re", b"ady", b"")

    def test_missing_marker_and_failed_setup(self):
        for status in (b"", b"error terminal 5", b"read"):
            with self.subTest(status=status), self.assertRaisesRegex(OSError, "controlling"):
                self.handshake(status, b"")

    def test_exec_failure_after_marker(self):
        with self.assertRaisesRegex(OSError, "execute"):
            self.handshake(b"ready", b"error exec 2", b"")

    def test_launcher_reports_failure_to_parent(self):
        with patch.object(posix_launcher, "attach_terminal", side_effect=OSError(5, "test")), \
             patch.object(os, "dup", return_value=99), patch.object(os, "close") as close, \
             patch.object(os, "write") as write, patch.object(os, "execvp") as execute:
            self.assertEqual(posix_launcher.main(["unused"]), 1)
            execute.assert_not_called()
            write.assert_called_once_with(99, b"error terminal 5")
            close.assert_called_once_with(99)


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "Requires POSIX PTYs")
class NativePtyTests(unittest.TestCase):
    def start_child(self, source):
        command = [sys.executable, "-I", "-B", "-c", source]
        terminal = posix_terminal._open_command(command, "local-test", BUDGET_MS)
        self.addCleanup(terminal.close, BUDGET_MS)
        return terminal

    def test_controlling_terminal_and_tail(self):
        terminal = self.start_child(
            "import os\n"
            "fd = os.open('/dev/tty', os.O_RDWR)\n"
            "assert os.tcgetpgrp(fd) == os.getpgrp()\n"
            "print('reply-' + input()[::-1], flush=True)\n"
            "os.close(fd)\n"
        )
        self.assertEqual(terminal.write(b"hello\n", BUDGET_MS), 6)
        output = bytearray()
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                output.extend(terminal.read(BUDGET_MS, 4096))
            except EOFError:
                break
        else:
            self.fail("PTY did not reach EOF.")
        self.assertIn(b"reply-olleh", output)
        self.assertEqual(terminal._process.wait(timeout=WAIT_SECONDS), 0)

    def test_render_local_pty_redraw(self):
        from interactive_ssh_mcp.sessions import SessionManager

        terminal = self.start_child("print('progress 10%\\rprogress 90%', flush=True)")
        manager = SessionManager()
        self.addCleanup(manager.close_all)
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=terminal):
            key = manager.open("local-test", BUDGET_MS)["session_id"]
        snapshot = ""
        for _ in range(32):
            result = manager.read(key, BUDGET_MS, mode="rendered")
            if result["status"] == "eof":
                break
            self.assertEqual(result["status"], "data")
            snapshot = result["text"]
        else:
            self.fail("Expected EOF after progress redraw.")
        self.assertEqual(snapshot.strip(), "progress 90%")

    def test_missing_program_reports_exec_failure(self):
        with self.assertRaisesRegex(OSError, "execute"):
            posix_terminal._open_command(["/nonexistent/pty-test"], "local-test", BUDGET_MS)

    def test_close_reaps_local_child(self):
        terminal = self.start_child("import time; time.sleep(30)")
        terminal.close(BUDGET_MS)
        terminal.close(BUDGET_MS)
        self.assertIsNotNone(terminal._process.poll())
