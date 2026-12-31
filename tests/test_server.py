import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from interactive_ssh_mcp.sessions import SessionManager
from interactive_ssh_mcp.tools import call_tool

EXIT_TIMEOUT_SECONDS = 5


class ServerTests(unittest.TestCase):
    def test_closed_response_pipe_stops_server_even_with_stdin_open(self):
        requests = [
            {"method": "ping"},
            {"method": "tools/call", "params": {
                "name": "ssh_read", "arguments": {"session_id": "missing"},
            }},
        ]
        for request in requests:
            with self.subTest(method=request["method"]):
                self.check_disconnect(request)

    def check_disconnect(self, request):
        message = {"jsonrpc": "2.0", "id": 1, **request}
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "interactive_ssh_mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as server:
            server.stdout.close()
            try:
                server.stdin.write(json.dumps(message).encode() + b"\n")
                server.stdin.flush()
                server.wait(timeout=EXIT_TIMEOUT_SECONDS)
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=EXIT_TIMEOUT_SECONDS)
            self.assertEqual(server.stderr.read().splitlines(), [b"MCP output stream failed."])
            self.assertEqual(server.returncode, 1)

    def test_stdio_round_trip(self):
        requests = [
            '{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}',
            '{"jsonrpc":"2.0","method":"notifications/initialized"}',
            '{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
            '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ssh_list"}}',
            'broken',
            '{"jsonrpc":"2.0","id":3,"method":"ping"}',
        ]
        process = subprocess.run(
            [sys.executable, "-B", "-m", "purrsist"],
            input="\n".join(requests) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(process.stderr, "")
        replies = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [0, 1, 2, None, 3])
        self.assertIn("tools", replies[0]["result"]["capabilities"])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "purrsist")
        names = [tool["name"] for tool in replies[1]["result"]["tools"]]
        self.assertCountEqual(names, ["ssh_list", "ssh_open", "ssh_read", "ssh_screen", "ssh_write", "ssh_close"])
        self.assertEqual(replies[2]["result"]["content"][0]["text"], "[]")
        self.assertEqual(replies[3]["error"]["code"], -32700)
        self.assertEqual(replies[4]["result"], {})

    def test_invalid_arguments(self):
        for arguments in [{}, None, {"host": "-V"}, {"host": "a b"}, {"host": "a", "extra": 1}]:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                call_tool(SessionManager(), "ssh_open", arguments)

    def test_invalid_timeout(self):
        for value in [True, 0, -1, 120001, "50", None]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                call_tool(SessionManager(), "ssh_read", {"session_id": "example", "timeout_ms": value})

    @patch("interactive_ssh_mcp.posix_terminal.open_posix_terminal")
    def test_posix_routing(self, factory):
        from interactive_ssh_mcp.terminal import open_terminal

        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                self.assertIs(open_terminal("example", 50), factory.return_value)
                factory.assert_called_with("example", 50)

    @patch("interactive_ssh_mcp.terminal.open_terminal", side_effect=TimeoutError)
    def test_open_timeout(self, open_terminal):
        response = call_tool(SessionManager(), "ssh_open", {"host": "example", "timeout_ms": 15})
        self.assertTrue(response["isError"])
        self.assertIn("15 ms", response["content"][0]["text"])
