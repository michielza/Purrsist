import io
import json
import unittest
from threading import Condition
from unittest.mock import patch

from interactive_ssh_mcp.__main__ import serve
from interactive_ssh_mcp.rpc import handle_line
from interactive_ssh_mcp.output import READ_BYTES
from interactive_ssh_mcp.sessions import SessionManager


class FakeTerminal:
    def __init__(self):
        self.changed = Condition()
        self._output = b""
        self._exited = False
        self.closed = False
        self.writes = []
        self.write_limit = None
        self.write_error = None
        self.close_error = None
        self.close_calls = 0

    @property
    def output(self):
        return self._output

    @output.setter
    def output(self, value):
        with self.changed:
            self._output += value
            self.changed.notify_all()

    @property
    def exited(self):
        return self._exited

    @exited.setter
    def exited(self, value):
        with self.changed:
            self._exited = value
            self.changed.notify_all()

    def read(self, timeout_ms, max_bytes):
        with self.changed:
            ready = self.changed.wait_for(
                lambda: self.output or self.exited or self.closed, timeout_ms / 1000
            )
            if not ready:
                raise TimeoutError
            if self.output:
                chunk = self.output[:max_bytes]
                self._output = self.output[max_bytes:]
                return chunk
            raise EOFError

    def write(self, data, timeout_ms):
        self.writes.append((data, timeout_ms))
        if self.write_error:
            raise self.write_error
        return len(data[:self.write_limit])

    def close(self, timeout_ms):
        self.close_calls += 1
        if self.close_error:
            raise self.close_error
        with self.changed:
            self.closed = True
            self.changed.notify_all()


def request(name, arguments):
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    return json.dumps(message).encode("utf-8") + b"\n"


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SessionManager()
        self.first = FakeTerminal()
        self.second = FakeTerminal()
        factory = patch("interactive_ssh_mcp.terminal.open_terminal",
                        side_effect=[self.first, self.second])
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.addCleanup(self.sessions.close_all)
        self.key = self.call("ssh_open", host="lab", timeout_ms=90)["session_id"]
        self.factory.assert_called_once_with("lab", 90)

    def call(self, name, expect_error=False, **arguments):
        response = handle_line(self.sessions, request(name, arguments))
        result = response["result"]
        self.assertEqual(result["isError"], expect_error, response)
        text = result["content"][0]["text"]
        if expect_error:
            return text
        return json.loads(text)

    def test_same_host_sessions_are_independent(self):
        other = self.call("ssh_open", host="lab")["session_id"]
        self.assertNotEqual(self.key, other)
        self.first.output = b"first"
        self.second.output = b"second"
        self.assertEqual(self.call("ssh_read", session_id=other)["text"], "second")
        self.call("ssh_close", session_id=other)
        self.assertEqual(self.call("ssh_read", session_id=self.key)["text"], "first")
        self.assertEqual(len(self.call("ssh_list")), 1)
        self.call("ssh_close", session_id=other, expect_error=True)
        self.assertEqual(self.second.close_calls, 1)

    def test_timeout_then_drain_before_eof(self):
        idle = self.call("ssh_read", session_id=self.key, timeout_ms=2)
        self.assertEqual(idle, {"status": "timeout", "timeout_ms": 2})
        chunk = "x" * READ_BYTES
        self.first.output = (chunk + "\u2603").encode()
        self.first.exited = True
        self.assertEqual(self.call("ssh_read", session_id=self.key)["text"], chunk)
        self.assertEqual(self.call("ssh_read", session_id=self.key)["text"], "\u2603")
        self.assertEqual(self.call("ssh_read", session_id=self.key)["status"], "eof")
        self.call("ssh_write", session_id=self.key, text="x", expect_error=True)
        self.assertEqual(self.first.writes, [])

    def test_split_character_survives_timeout(self):
        self.first.output = b"\xe2"
        self.assertEqual(self.call("ssh_read", session_id=self.key, timeout_ms=25)["status"], "timeout")
        self.first.output = b"\x98\x83"
        self.assertEqual(self.call("ssh_read", session_id=self.key)["text"], "\u2603")

    def test_incomplete_final_character_is_flushed_once(self):
        self.first.output = b"\xe2"
        self.first.exited = True
        self.assertEqual(self.call("ssh_read", session_id=self.key)["text"], "\ufffd")
        self.assertEqual(self.call("ssh_list")[0]["state"], "eof")
        self.call("ssh_write", session_id=self.key, text="x", expect_error=True)
        self.assertFalse(self.first.writes)
        self.assertEqual(self.call("ssh_read", session_id=self.key)["status"], "eof")

    def test_exact_input(self):
        text = "\x03\x1b[A\t\r\n\u2603"
        result = self.call("ssh_write", session_id=self.key, text=text, timeout_ms=10)
        self.assertEqual(self.first.writes, [(text.encode(), 10)])
        self.assertEqual(result["bytes_written"], len(text.encode()))

    def test_short_write_never_replays(self):
        self.first.write_limit = 1
        message = self.call("ssh_write", session_id=self.key, text="\u2603", expect_error=True)
        self.assertIn("1 of 3 bytes", message)
        self.assertEqual(len(self.first.writes), 1)

    def test_write_failures_hide_input(self):
        for error in [TimeoutError(), BrokenPipeError("sensitive")]:
            self.first.write_error = error
            message = self.call("ssh_write", session_id=self.key, text="sensitive", expect_error=True)
            self.assertNotIn("sensitive", message)
            self.assertIn("Delivery unknown", message)
        self.assertEqual(len(self.first.writes), 2)

    def test_close_failure_is_retryable(self):
        self.first.close_error = OSError("busy")
        self.call("ssh_close", session_id=self.key, expect_error=True)
        self.assertEqual(self.call("ssh_list")[0]["state"], "close_failed")
        self.call("ssh_read", session_id=self.key, expect_error=True)
        self.first.close_error = None
        self.call("ssh_close", session_id=self.key)
        self.assertEqual(self.call("ssh_list"), [])

    def test_shutdown_continues_after_failure(self):
        self.first.close_error = RuntimeError("busy")
        self.call("ssh_open", host="lab")
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            serve(self.sessions, io.BytesIO(), io.StringIO())
        self.assertIn(self.key, errors.getvalue())
        self.assertEqual(self.second.close_calls, 1)
        self.first.close_error = None

    def test_output_failure_still_closes_terminal(self):
        stream = io.StringIO()
        stream.close()
        with self.assertRaises(ValueError):
            serve(self.sessions, io.BytesIO(request("ssh_list", {})), stream)
        self.assertEqual(self.first.close_calls, 1)


    def test_close_backend_error_is_private_and_retryable(self):
        for kind in [ValueError, RuntimeError, OSError]:
            with self.subTest(kind=kind):
                self.first.close_error = kind("private")
                message = self.call("ssh_close", session_id=self.key, expect_error=True)
                self.assertIn(self.key, message)
                self.assertNotIn("private", message)
                self.call("ssh_write", session_id=self.key, text="x", expect_error=True)
        self.first.close_error = None
        self.call("ssh_close", session_id=self.key)

    def test_failed_open_preserves_context(self):
        self.factory.side_effect = ValueError("private")
        message = self.call("ssh_open", host="lab2", expect_error=True)
        self.assertIn("lab2", message)
        self.assertNotIn("private", message)
