import io
import json
import sys
import unittest
from unittest.mock import patch

from interactive_ssh_mcp.__main__ import frames, serve, write_stdout
from interactive_ssh_mcp.config import Limits
from interactive_ssh_mcp.rpc import INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, handle_line
from interactive_ssh_mcp.sessions import SessionManager


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SessionManager()

    def reply(self, **changes):
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        request.update(changes)
        return handle_line(self.sessions, json.dumps(request).encode())

    def test_invalid_ids(self):
        for value in [True, False, 1.5, None, {}, []]:
            with self.subTest(value=value):
                reply = self.reply(id=value)
                self.assertIsNone(reply["id"])
                self.assertEqual(reply["error"]["code"], INVALID_REQUEST)

    def test_unknown_and_invalid_methods(self):
        self.assertEqual(self.reply(method="unknown")["error"]["code"], METHOD_NOT_FOUND)
        self.assertEqual(self.reply(method=5)["error"]["code"], INVALID_REQUEST)
        self.assertEqual(self.reply(params=[])["error"]["code"], INVALID_PARAMS)
        self.assertEqual(self.reply(method="initialize")["error"]["code"], INVALID_PARAMS)

    def test_bad_tool_and_unpaired_surrogate(self):
        for params in [
            {"name": "unknown"},
            {"name": "ssh_list", "arguments": {"timeout_ms": 1}},
            {"name": "ssh_write", "arguments": {"session_id": "lab", "text": "\ud800"}},
        ]:
            with self.subTest(params=params):
                reply = self.reply(method="tools/call", params=params)
                self.assertEqual(reply["error"]["code"], INVALID_PARAMS)

    def test_invalid_lines_then_ping(self):
        stream = io.BytesIO(b'\xff\n\n[]\nNaN\n{"jsonrpc":"2.0","method":"ping","id":0}\n')
        output = io.StringIO()
        serve(self.sessions, stream, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r["error"]["code"] for r in replies[:-1]], [-32700, -32700, -32600, -32700])
        self.assertEqual(replies[-1]["result"], {})

    def test_frame_boundaries_and_unterminated_oversize(self):
        data = io.BytesIO(b"1234\n1234\r\n12345\n123456789\nok\n123456")
        self.assertEqual(list(frames(data, 4)), [b"1234", b"1234", None, None, b"ok", None])

    @patch("sys.stdout.fileno", return_value=1)
    def test_partial_stdout_write_sends_only_the_remaining_bytes(self, fileno):
        with patch("os.write", side_effect=[2, 2]) as write:
            write_stdout("abc\n")
        chunks = [bytes(call.args[1]) for call in write.call_args_list]
        self.assertEqual(chunks, [b"abc\n", b"c\n"])

    @patch("sys.stdout.fileno", return_value=1)
    def test_stalled_stdout_write_does_not_spin(self, fileno):
        with patch("os.write", side_effect=[0]) as write:
            with self.assertRaises(BrokenPipeError):
                write_stdout("abc\n")
        write.assert_called_once()

    def test_unsupported_platform(self):
        with patch.object(sys, "platform", "freebsd"):
            response = self.reply(method="tools/call", params={"name": "ssh_open", "arguments": {"host": "lab"}})
        self.assertIn("Unsupported", response["result"]["content"][0]["text"])

    def test_invalid_resource_limits(self):
        for value in [False, 0, -1, 0.5]:
            with self.assertRaises(ValueError):
                Limits(sessions=value)
