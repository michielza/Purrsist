"""Screen behavior and MCP mode selection, with no SSH connections."""

import json
import unittest
from unittest.mock import patch

from interactive_ssh_mcp.render import MAX_CSI_CHARS, TerminalView
from interactive_ssh_mcp.rpc import handle_line
from interactive_ssh_mcp.sessions import SessionManager
from test_sessions import FakeTerminal, request


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.view = TerminalView(40, 4)

    def draw(self, text):
        self.view.feed(text)
        return self.view.screen.snapshot()

    def test_router_prompt_repaint(self):
        prompt = "[user@router] > "
        self.draw(prompt + "prin")
        self.assertEqual(self.draw("\r\x1b[32m" + prompt + "print\x1b[0m"), prompt + "print")
        self.assertEqual(self.draw("\x1b[5Dprint "), prompt + "print")
        self.assertEqual(self.draw("\r\x1b[2K" + prompt), prompt.rstrip())

    def test_split_sequences_at_every_boundary(self):
        data = "abc\x1b[2D\x1b[31mZ\x1b[m\x1b]0;title\x1b\\!\r\nok"
        for index in range(len(data) + 1):
            with self.subTest(index=index):
                view = TerminalView(20, 3)
                clean = view.feed(data[:index]) + view.feed(data[index:])
                self.assertEqual(clean, "abcZ!\r\nok")
                self.assertEqual(view.screen.snapshot(), "aZ!\nok")

    def test_discard_control_strings_and_charsets(self):
        text = "\x1b(B\x1b]0;title\aA\x1bPdata\x1b\\B\x9dtitle\x9cC\x9b31mD"
        self.assertEqual(self.view.feed(text), "ABCD")
        self.assertEqual(self.view.screen.snapshot(), "ABCD")

    def test_bounded_parser_and_clamped_moves(self):
        self.draw("\x1b[" + "9" * 2000)
        self.assertLessEqual(len(self.view.params), MAX_CSI_CHARS)
        self.assertEqual(self.draw("HX\x1b[99999;99999HY"), "X\n\n\n" + " " * 39 + "Y")
        self.assertEqual(self.draw("\x1b[2J\x1b[Hok"), "ok")

    def test_cursor_and_clear_to_end(self):
        self.draw("first\r\nsecond\r\nthird")
        self.assertEqual(self.draw("\x1b[2;3H\x1b[J"), "first\nse")
        self.assertEqual(self.draw("\x1b[1A\x1b[1K"), "   st\nse")

    def test_alternate_screen_and_cursor_restore(self):
        self.draw("shell> \x1b7\x1b[?1049h")
        self.assertEqual(self.draw("temporary"), "temporary")
        self.assertEqual(self.draw("\x1b[?1049l\x1b8ok"), "shell> ok")

    def test_editing(self):
        self.assertEqual(self.draw("abc\bD\x1b[2D\x1b[@X"), "aXbD")
        self.assertEqual(self.draw("\x1b[P"), "aXD")
        self.assertEqual(self.draw("\x1b[X"), "aX")

    def test_wrap_scroll_and_overwrite(self):
        self.view = TerminalView(4, 2)
        self.assertEqual(self.draw("abcd\rXY"), "XYcd")
        self.assertEqual(self.draw("\r\n12345"), "1234\n5")
        self.assertEqual(self.draw("\x1b[H\x1bM"), "\n1234")

    def test_combining_and_wide_cells(self):
        self.assertEqual(self.draw("e\u0301\u754c!"), "e\u0301\u754c!")
        self.assertEqual(self.view.screen.col, 4)
        self.assertEqual(self.draw("\x1b[3GX"), "e\u0301 X!")

    def test_overflow_resets_incomplete_command_and_screen(self):
        self.draw("stale\x1b[")
        overflow = {"status": "overflow", "dropped_bytes": 5}
        self.assertEqual(self.view.format(overflow, "rendered"), overflow)
        self.assertEqual(self.draw("fresh"), "fresh")


class ReadModeTests(unittest.TestCase):
    def setUp(self):
        self.manager = SessionManager()
        self.addCleanup(self.manager.close_all)
        self.terminal = FakeTerminal()
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=self.terminal):
            self.key = self.manager.open("lab", 1000)["session_id"]

    def read(self, **fields):
        arguments = {"session_id": self.key, **fields}
        response = handle_line(self.manager, request("ssh_read", arguments))
        return json.loads(response["result"]["content"][0]["text"])

    def test_schema_exposes_optional_modes(self):
        message = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
        tools = handle_line(self.manager, message)["result"]["tools"]
        read = next(tool for tool in tools if tool["name"] == "ssh_read")
        schema = read["inputSchema"]
        self.assertEqual(schema["required"], ["session_id"])
        self.assertEqual(schema["properties"]["mode"]["default"], "raw")
        self.assertEqual(schema["properties"]["mode"]["enum"], ["raw", "clean", "rendered"])

    def test_modes_share_one_stream_and_screen(self):
        self.terminal.output = b"prompt> prin\x1b["
        self.assertEqual(self.read()["text"], "prompt> prin\x1b[")
        self.assertEqual(self.read(mode="rendered", timeout_ms=10)["status"], "timeout")
        self.terminal.output = b"4D\x1b[32mprint\x1b[0m"
        self.assertEqual(self.read(mode="clean")["text"], "print")
        self.terminal.output = b"\r\nOK"
        result = self.read(mode="rendered")
        self.assertEqual(result["text"], "prompt> print\nOK")
        self.assertEqual(result["cursor"], {"row": 2, "column": 3})
        self.terminal.exited = True
        self.assertEqual(self.read(mode="rendered"), {"status": "eof"})

    def test_invalid_mode_does_not_consume_output(self):
        self.terminal.output = b"still here"
        for mode in ("bad", 1, [], None):
            args = {"session_id": self.key, "mode": mode}
            response = handle_line(self.manager, request("ssh_read", args))
            self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(self.read(mode="raw")["text"], "still here")

    def test_direct_invalid_mode_preserves_data(self):
        self.terminal.output = b"untouched"
        with self.assertRaises(ValueError):
            self.manager.read(self.key, 500, mode="invalid")
        self.assertEqual(self.read()["text"], "untouched")

    def snapshot(self):
        message = request("ssh_screen", {"session_id": self.key})
        reply = handle_line(self.manager, message)
        return json.loads(reply["result"]["content"][0]["text"])

    def test_snapshot_previews_queued_bytes_without_consuming_them(self):
        self.terminal.output = b"old\r\x1b[2Knew"
        self.terminal.exited = True
        session = self.manager._lookup(self.key)
        with session._changed:
            self.assertTrue(session._changed.wait_for(
                lambda: session.describe()["state"] == "eof", 2))
        self.assertEqual(self.snapshot()["text"], "new")
        self.assertEqual(self.read(mode="raw")["text"], "old\r\x1b[2Knew")
        self.assertEqual(self.read(), {"status": "eof"})
        self.assertEqual(self.snapshot()["text"], "new")

    def test_snapshot_preserves_partial_utf8_and_escape_sequence(self):
        self.terminal.output = b"old\r\x1b["
        self.read()
        self.terminal.output = b"2K\xe2"
        self.read(mode="clean")
        self.assertEqual(self.snapshot()["text"], "")
        self.terminal.output = b"\x98\x83"
        self.assertEqual(self.read(mode="rendered")["text"], "\u2603")
        self.assertEqual(self.snapshot()["text"], "\u2603")

    def test_snapshot_preserves_overflow_notice(self):
        from interactive_ssh_mcp.config import Limits

        self.manager = SessionManager(Limits(buffer_bytes=3))
        self.addCleanup(self.manager.close_all)
        terminal = FakeTerminal()
        terminal.output = b"abcdef"
        terminal.exited = True
        with patch("interactive_ssh_mcp.terminal.open_terminal", return_value=terminal):
            self.key = self.manager.open("lab", 1000)["session_id"]
        session = self.manager._lookup(self.key)
        session._reader.join(2)
        self.assertFalse(session._reader.is_alive())
        for _ in range(2):
            preview = self.snapshot()
            self.assertEqual(preview["text"], "def")
            self.assertEqual(preview["dropped_bytes"], 3)
        self.assertEqual(self.read(), {"status": "overflow", "dropped_bytes": 3})
        self.assertEqual(self.read()["text"], "def")
