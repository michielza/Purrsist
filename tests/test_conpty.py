"""Exercise the Windows lifecycle without opening a console or running SSH."""

import queue
import threading
import unittest
from unittest.mock import patch

from interactive_ssh_mcp.conpty import ConPtyTerminal
from interactive_ssh_mcp.sessions import SessionManager

WAIT_SECONDS = 2
BUDGET_MS = 1000
SHORT_MS = 25


class FakeConsole:
    natural_eof = True

    def __init__(self):
        self.output = queue.Queue()
        self.exited = threading.Event()
        self.writing = threading.Event()
        self.allow_write = threading.Event()
        self.allow_write.set()
        self.allow_close = threading.Event()
        self.allow_close.set()
        self.close_started = threading.Event()
        self.cancelled = []
        self.writes = []
        self.close_calls = 0
        self.release_calls = 0
        self.terminated = False
        self.stop_on_close = True

    def read_pipe(self, size):
        value = self.output.get(timeout=WAIT_SECONDS)
        if isinstance(value, Exception):
            raise value
        return value

    def write_pipe(self, data):
        self.writes.append(data)
        self.writing.set()
        if not self.allow_write.wait(WAIT_SECONDS):
            raise TimeoutError
        return len(data)

    def cancel_io(self, worker):
        self.cancelled.append(worker.name)

    def wait_exit(self, timeout_ms):
        return self.exited.wait(timeout_ms / 1000)

    def terminate_child(self):
        self.terminated = True
        self.exited.set()

    def close_console(self):
        self.close_calls += 1
        self.close_started.set()
        if self.stop_on_close:
            self.exited.set()
        if not self.allow_close.wait(WAIT_SECONDS):
            raise TimeoutError
        self.output.put(EOFError())

    def release_handles(self):
        self.release_calls += 1


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.io = FakeConsole()
        self.term = ConPtyTerminal(self.io)
        self.addCleanup(self.term.close, BUDGET_MS)
        self.addCleanup(self.io.allow_close.set)
        self.addCleanup(self.io.allow_write.set)
        self.term.start()

    def test_deliver_tail_after_child_exit_then_repeat_eof(self):
        self.io.exited.set()
        self.io.output.put(b"tail")
        self.io.output.put(EOFError())
        self.assertEqual(self.term.read(BUDGET_MS, 2), b"ta")
        self.assertEqual(self.term.read(BUDGET_MS, 2), b"il")
        for _ in range(2):
            with self.assertRaises(EOFError):
                self.term.read(BUDGET_MS, 2)
        self.assertEqual(self.io.close_calls, 0)

    def test_legacy_exit_drives_eof_and_close_once(self):
        self.io.natural_eof = False
        self.io.output.put(b"last")
        self.io.exited.set()
        self.assertTrue(self.io.close_started.wait(WAIT_SECONDS))
        self.assertEqual(self.term.read(BUDGET_MS, 4), b"last")
        with self.assertRaises(EOFError):
            self.term.read(BUDGET_MS, 4)
        self.term.close(BUDGET_MS)
        self.term.close(BUDGET_MS)
        self.assertEqual(self.io.close_calls, 1)
        self.assertEqual(self.io.release_calls, 1)

    def test_write_timeout_blocks_replay_until_worker_exits(self):
        self.io.allow_write.clear()
        with self.assertRaises(TimeoutError):
            self.term.write(b"first", SHORT_MS)
        self.assertTrue(self.io.writing.wait(WAIT_SECONDS))
        self.assertIn("conpty-writer", self.io.cancelled)
        with self.assertRaisesRegex(OSError, "in flight"):
            self.term.write(b"second", BUDGET_MS)
        self.assertEqual(self.io.writes, [b"first"])
        self.io.allow_write.set()
        self.term.close(BUDGET_MS)
        self.assertEqual(self.io.release_calls, 1)

    def test_close_timeout_retains_handles_until_writer_finishes(self):
        self.io.allow_write.clear()
        errors = []

        def write():
            try:
                self.term.write(b"blocked", BUDGET_MS)
            except OSError as error:
                errors.append(error)

        worker = threading.Thread(target=write)
        worker.start()
        self.assertTrue(self.io.writing.wait(WAIT_SECONDS))
        with self.assertRaisesRegex(TimeoutError, "writer"):
            self.term.close(SHORT_MS)
        worker.join(WAIT_SECONDS)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.io.release_calls, 0)
        self.io.allow_write.set()
        self.term.close(BUDGET_MS)
        self.assertEqual(self.io.release_calls, 1)

    def test_stalled_console_close_reuses_worker(self):
        self.io.allow_close.clear()
        with self.assertRaisesRegex(TimeoutError, "conpty-close"):
            self.term.close(SHORT_MS)
        self.assertEqual(self.io.release_calls, 0)
        self.io.allow_close.set()
        self.term.close(BUDGET_MS)
        self.assertEqual(self.io.close_calls, 1)
        self.assertEqual(self.io.release_calls, 1)

    def test_terminate_only_if_child_outlives_grace(self):
        self.io.stop_on_close = False
        self.term.close(300)
        self.assertTrue(self.io.terminated)
        self.assertEqual(self.io.release_calls, 1)

    def test_handle_release_failure_is_retryable(self):
        with patch.object(self.io, "release_handles", side_effect=OSError):
            with self.assertRaises(OSError):
                self.term.close(BUDGET_MS)
        self.term.close(BUDGET_MS)
        self.assertEqual(self.io.close_calls, 1)
        self.assertEqual(self.io.release_calls, 1)

    def test_read_timeout_and_failure(self):
        with self.assertRaises(TimeoutError):
            self.term.read(SHORT_MS, 4)
        self.io.output.put(OSError("private"))
        with self.assertRaisesRegex(OSError, "Console read failed") as caught:
            self.term.read(BUDGET_MS, 4)
        self.assertNotIn("private", str(caught.exception))

    def test_shutdown_drains_even_when_session_stops_reading(self):
        drained = threading.Event()
        original = self.io.close_console

        def close_after_output():
            self.io.output.put(b"tail")
            self.io.output.put(EOFError())
            if not drained.wait(WAIT_SECONDS):
                raise TimeoutError
            original()

        def observe_read(size):
            item = self.io.output.get(timeout=WAIT_SECONDS)
            if isinstance(item, EOFError):
                drained.set()
                raise item
            return item

        # Wake the initial blocked read after installing the observer.
        self.io.read_pipe = observe_read
        self.io.close_console = close_after_output
        self.io.output.put(b"queued")
        self.term.close(BUDGET_MS)
        self.assertTrue(drained.is_set())
        self.assertEqual(self.io.release_calls, 1)

    def test_close_interrupts_waiting_reader(self):
        stopped = threading.Event()

        def read():
            try:
                self.term.read(BUDGET_MS, 1)
            except EOFError:
                stopped.set()

        thread = threading.Thread(target=read)
        thread.start()
        self.term.close(BUDGET_MS)
        thread.join(WAIT_SECONDS)
        self.assertTrue(stopped.is_set())

    def test_sequential_and_partial_writes(self):
        for _ in range(20):
            self.assertEqual(self.term.write(b"line", BUDGET_MS), 4)
        with patch.object(self.io, "write_pipe", return_value=2) as write:
            self.assertEqual(self.term.write(b"line", BUDGET_MS), 2)
            write.assert_called_once_with(b"line")

    def test_session_integration(self):
        manager = SessionManager()
        self.addCleanup(manager.close_all)
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=self.term):
            key = manager.open("lab", BUDGET_MS)["session_id"]
        manager.write(key, "\x03", BUDGET_MS)
        self.assertEqual(self.io.writes, [b"\x03"])
        self.io.output.put(b"line\r\n")
        self.assertEqual(manager.read(key, BUDGET_MS)["text"], "line\r\n")
        manager.close(key)
        self.assertFalse(manager.list_sessions())
        self.assertEqual(self.io.release_calls, 1)
