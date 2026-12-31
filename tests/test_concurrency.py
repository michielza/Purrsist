import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from interactive_ssh_mcp.__main__ import Dispatcher
from interactive_ssh_mcp.config import Limits, READ_BYTES
from interactive_ssh_mcp.errors import InvalidParams, SessionError
from interactive_ssh_mcp.output import OutputBuffer
from interactive_ssh_mcp.render import TerminalView
from interactive_ssh_mcp.sessions import SessionManager
from test_sessions import FakeTerminal

WAIT_SECONDS = 2
TIMEOUT_MS = 5000


class Responses:
    """A line-oriented stream with deterministic synchronization for the tests."""

    def __init__(self):
        self.lines = queue.Queue()
        self.pending = ""

    def write(self, text):
        self.pending += text
        if self.pending.endswith("\n"):
            self.lines.put(json.loads(self.pending))
            self.pending = ""

    def flush(self):
        pass

    def next(self):
        return self.lines.get(timeout=WAIT_SECONDS)


class ConcurrentTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SessionManager()
        self.output = Responses()
        self.server = Dispatcher(self.sessions, self.output)
        self.addCleanup(self.server.shutdown)
        self.terminal = FakeTerminal()
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=self.terminal):
            self.key = self.sessions.open("lab", TIMEOUT_MS)["session_id"]

    def send(self, key, name, **fields):
        request = {
            "jsonrpc": "2.0",
            "id": key,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"session_id": self.key, **fields}},
        }
        self.server.accept(json.dumps(request).encode())

    def start_read(self):
        entered = threading.Event()
        original = OutputBuffer.take

        def observe(buffer, eof):
            entered.set()
            return original(buffer, eof)

        with patch.object(OutputBuffer, "take", observe):
            self.send(1, "ssh_read", timeout_ms=TIMEOUT_MS)
            self.assertTrue(entered.wait(WAIT_SECONDS))

    def test_read_does_not_block_ping_write_or_close(self):
        self.start_read()
        self.server.accept(b'{"jsonrpc":"2.0","id":2,"method":"ping"}')
        self.assertEqual(self.output.next()["id"], 2)
        self.send(3, "ssh_write", text="\x03")
        self.assertEqual(self.output.next()["id"], 3)
        self.assertEqual(self.terminal.writes, [(b"\x03", TIMEOUT_MS)])
        self.send(4, "ssh_close")
        replies = [self.output.next(), self.output.next()]
        results = {reply["id"]: reply["result"] for reply in replies}
        self.assertTrue(results[1]["isError"])
        self.assertFalse(results[4]["isError"])
        self.assertTrue(self.terminal.closed)

    def test_duplicate_read_rejected_and_cancellation_preserves_data(self):
        self.start_read()
        cancelled_worker = self.server._pending[1].worker
        self.send(2, "ssh_read")
        self.assertIn("pending", self.output.next()["error"]["message"])
        self.server.accept(
            b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}'
        )
        self.terminal.output = b"next"
        self.send(3, "ssh_read")
        reply = self.output.next()
        self.assertEqual(reply["id"], 3)
        self.assertIn("next", reply["result"]["content"][0]["text"])
        cancelled_worker.join(WAIT_SECONDS)
        self.assertFalse(cancelled_worker.is_alive())
        self.assertTrue(self.output.lines.empty(), "Cancelled read sent a late reply")

    def test_next_read_can_start_as_soon_as_reply_is_visible(self):
        release = threading.Event()
        self.addCleanup(release.set)
        original = self.server.send

        def pause_after_reply(response, *args, **kwargs):
            original(response, *args, **kwargs)
            if response["id"] == 1:
                release.wait(WAIT_SECONDS)

        with patch.object(self.server, "send", pause_after_reply):
            self.terminal.output = b"first"
            self.send(1, "ssh_read")
            self.assertIn("first", self.output.next()["result"]["content"][0]["text"])
            self.terminal.output = b"second"
            self.send(2, "ssh_read")
            reply = self.output.next()
            self.assertNotIn("error", reply)
            self.assertIn("second", reply["result"]["content"][0]["text"])

    def test_snapshot_does_not_block_on_pending_read(self):
        self.start_read()
        self.send(2, "ssh_screen")
        reply = self.output.next()
        self.assertEqual(reply["id"], 2)
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["text"], "")
        self.terminal.output = b"reply"
        self.assertEqual(self.output.next()["id"], 1)

    def test_slow_frame_allows_write_and_consistent_snapshot(self):
        entered = threading.Event()
        release = threading.Event()
        original = TerminalView.format

        def render(view, result, mode):
            entered.set()
            release.wait(WAIT_SECONDS)
            return original(view, result, mode)

        with patch.object(TerminalView, "format", render):
            self.terminal.output = b"frame"
            self.send(1, "ssh_read")
            self.assertTrue(entered.wait(WAIT_SECONDS))
            try:
                self.send(2, "ssh_screen")
                self.send(3, "ssh_write", text="x")
                self.assertEqual(self.output.next()["id"], 3)
            finally:
                release.set()
            replies = [self.output.next(), self.output.next()]
            results = {reply["id"]: reply["result"] for reply in replies}
            self.assertEqual(json.loads(results[2]["content"][0]["text"])["text"], "frame")

    def test_concurrent_write_rejected_without_replay(self):
        started = threading.Event()
        release = threading.Event()

        def blocked(data, timeout_ms):
            started.set()
            release.wait(WAIT_SECONDS)
            return len(data)

        self.addCleanup(release.set)
        self.terminal.write = Mock(side_effect=blocked)
        self.send(1, "ssh_write", text="one")
        self.assertTrue(started.wait(WAIT_SECONDS))
        self.send(2, "ssh_write", text="two")
        self.assertIn("pending", self.output.next()["error"]["message"])
        release.set()
        self.assertEqual(self.output.next()["id"], 1)
        self.terminal.write.assert_called_once()

    def test_other_session_remains_readable(self):
        self.start_read()
        second = FakeTerminal()
        second.output = b"other"
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=second):
            other = self.sessions.open("other", TIMEOUT_MS)["session_id"]
        self.send(2, "ssh_read", session_id=other)
        self.assertIn("other", self.output.next()["result"]["content"][0]["text"])
        self.terminal.output = b"first"
        self.assertEqual(self.output.next()["id"], 1)


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SessionManager(Limits(sessions=1, write_bytes=2))
        self.addCleanup(self.sessions.close_all)
        self.terminal = FakeTerminal()
        factory = patch("interactive_ssh_mcp.terminal.open_terminal", return_value=self.terminal)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def test_session_and_utf8_limits(self):
        key = self.sessions.open("lab", TIMEOUT_MS)["session_id"]
        with self.assertRaisesRegex(SessionError, "limit"):
            self.sessions.open("other", TIMEOUT_MS)
        self.factory.assert_called_once()
        with self.assertRaises(InvalidParams):
            self.sessions.write(key, "\u2603", TIMEOUT_MS)
        self.assertFalse(self.terminal.writes)

    def test_reader_start_failure_releases_acquired_handle(self):
        with patch("interactive_ssh_mcp.session.Session.start", side_effect=RuntimeError):
            with self.assertRaisesRegex(SessionError, "start reader"):
                self.sessions.open("lab", TIMEOUT_MS)
        self.assertEqual(self.terminal.close_calls, 1)
        self.assertFalse(self.sessions.list_sessions())

    def test_failed_cleanup_after_open_is_reachable(self):
        self.terminal.close_error = OSError("private")
        with patch("interactive_ssh_mcp.session.Session.start", side_effect=RuntimeError):
            with self.assertRaisesRegex(SessionError, "Cleanup failed"):
                self.sessions.open("lab", TIMEOUT_MS)
        entry = self.sessions.list_sessions()[0]
        self.assertEqual(entry["state"], "close_failed")
        self.terminal.close_error = None
        self.sessions.close(entry["session_id"])

    def test_cancelled_open_releases_handle(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaisesRegex(SessionError, "cancelled"):
            self.sessions.open("lab", TIMEOUT_MS, cancelled)
        self.assertTrue(self.terminal.closed)
        self.assertFalse(self.sessions.list_sessions())

    def test_hung_close_is_bounded_and_retry_does_not_duplicate_cleanup(self):
        manager = SessionManager(Limits(close_ms=100))
        release = threading.Event()
        close = self.terminal.close

        def blocked(timeout_ms):
            release.wait(WAIT_SECONDS)
            close(timeout_ms)

        self.terminal.close = Mock(side_effect=blocked)
        key = manager.open("lab", TIMEOUT_MS)["session_id"]
        try:
            with self.assertRaisesRegex(SessionError, "timed out"):
                manager.close(key)
        finally:
            release.set()
        manager.close(key)
        self.terminal.close.assert_called_once()

    def test_shutdown_while_factory_is_opening(self):
        entered = threading.Event()
        release = threading.Event()
        failures = []

        def delayed_open(host, timeout_ms):
            entered.set()
            release.wait(WAIT_SECONDS)
            return self.terminal

        def open_session():
            try:
                self.sessions.open("lab", TIMEOUT_MS)
            except SessionError as error:
                failures.append(str(error))

        self.factory.side_effect = delayed_open
        worker = threading.Thread(target=open_session)
        worker.start()
        try:
            self.assertTrue(entered.wait(WAIT_SECONDS))
            with self.assertRaisesRegex(SessionError, "limit"):
                self.sessions.open("other", TIMEOUT_MS)
            self.sessions.close_all()
        finally:
            release.set()
            worker.join(WAIT_SECONDS)
        self.assertFalse(worker.is_alive())
        self.assertIn("cancelled", failures[0])
        self.assertTrue(self.terminal.closed)
        self.assertFalse(self.sessions.list_sessions())

    def test_reader_errors_are_distinct_and_private(self):
        for value, reason in [(b"", "nonempty"), (b"x" * (READ_BYTES + 1), "exceeds"),
                              (OSError("private"), "OSError"), (ValueError("private"), "ValueError")]:
            with self.subTest(reason=reason):
                self.terminal.read = Mock(side_effect=[value])
                key = self.sessions.open("lab", TIMEOUT_MS)["session_id"]
                with self.assertRaisesRegex(SessionError, reason) as failure:
                    self.sessions.read(key, TIMEOUT_MS)
                self.assertNotIn("private", str(failure.exception))
                self.sessions.close(key)

    def test_overflow_discards_partial_decoder_state_and_reports_loss(self):
        buffer = OutputBuffer(3)
        buffer.append(b"\xe2")
        self.assertIsNone(buffer.take(False))
        buffer.append(b"abcd")
        self.assertEqual(buffer.take(False), {"status": "overflow", "dropped_bytes": 2})
        self.assertEqual(buffer.take(True), {"status": "data", "text": "bcd"})
        self.assertEqual(buffer.take(True), {"status": "eof"})
        self.assertEqual(buffer.take(True), {"status": "eof"})

    def test_three_fragment_utf8(self):
        buffer = OutputBuffer(3)
        for fragment in [b"\xe2", b"\x98"]:
            buffer.append(fragment)
            self.assertIsNone(buffer.take(False))
        buffer.append(b"\x83")
        self.assertEqual(buffer.take(False)["text"], "\u2603")
