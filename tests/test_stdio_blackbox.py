"""Black-box stdio tests. Exercise the local server through pipes without SSH."""

import json
import os
import queue
import subprocess
import sys
import threading
import unittest
from pathlib import Path

STDOUT_EOF = object()
MIB = 1024 * 1024
REQUEST_LIMIT_BYTES = MIB  # mirrors config.Limits.request_bytes default
RESPONSE_TIMEOUT_S = 10.0  # generous; 1 MiB lines process in milliseconds
WRITE_TIMEOUT_S = 10.0     # bounded stdin write; guards against a wedged server
FAST_FAIL_TIMEOUT_S = 2.0  # a dead server must fail reads in seconds, not ten
PUMP_JOIN_TIMEOUT_S = 2.0  # pumps end on EOF; this only bounds a wedged pump
SHUTDOWN_TIMEOUT_S = 5.0
SHORT_TIMEOUT_S = 1.0      # fast bounds for harness-robustness probes
STDERR_KEEP_LINES = 200
SLEEP_STANDIN_CODE = "import time; time.sleep(60)"  # never reads stdin

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


class ServerUnresponsive(Exception):
    """The server stopped consuming stdin; a bounded write gave up."""


def repo_root():
    """Always test the working tree containing this test file."""
    return Path(__file__).resolve().parents[1]


def padded_ping(request_id, total_bytes):
    """A ping request whose JSON text is exactly total_bytes UTF-8 bytes.

    The pad is plain ASCII so byte count equals character count; the
    self-check below fails loudly if that ever stops being true.
    """
    envelope = {"jsonrpc": "2.0", "id": request_id, "method": "ping",
                "params": {"pad": ""}}
    overhead = len(json.dumps(envelope).encode("utf-8"))
    pad_length = total_bytes - overhead
    if pad_length < 0:
        raise ValueError(f"Cannot pad a ping request down to {total_bytes} bytes.")
    envelope["params"]["pad"] = "x" * pad_length
    line = json.dumps(envelope).encode("utf-8")
    if len(line) != total_bytes:
        raise AssertionError(f"Padding drift: built {len(line)} bytes, wanted {total_bytes}.")
    return line


class ServerProcess:
    """One live server subprocess: piped stdio, pump threads, bounded writes."""

    def __init__(self, root, argv=None):
        main_py = root / "interactive_ssh_mcp" / "__main__.py"
        if not main_py.is_file():
            raise FileNotFoundError(
                f"Server repo not found at {root} (missing {main_py}). "
            )
        self._argv = argv or [sys.executable, "-B", "-m", "interactive_ssh_mcp"]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        self.proc = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(root),
            env=env,
        )
        self._out = queue.Queue()
        self._writer = None
        self._unresponsive = threading.Event()
        self.stderr_lines = []
        self._stdout_pump = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_pump = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_pump.start()
        self._stderr_pump.start()

    def _pump_stdout(self):
        try:
            for raw in self.proc.stdout:
                self._out.put(raw)
        except OSError:
            pass  # pipe closed underneath during cleanup
        finally:
            # Queue EOF behind all replies so a fast exit cannot hide the last one.
            self._out.put(STDOUT_EOF)

    def _pump_stderr(self):
        # Drained continuously so a chatty stderr can never fill the pipe.
        try:
            for raw in self.proc.stderr:
                self.stderr_lines.append(raw.decode("utf-8", "replace").rstrip())
                del self.stderr_lines[:-STDERR_KEEP_LINES]
        except OSError:
            pass  # pipe closed underneath during cleanup

    def send_line(self, content, timeout=WRITE_TIMEOUT_S):
        """Write one request line; the newline itself is added here.

        The write runs on a helper thread and gives up after `timeout`:
        a server that stops consuming stdin must never wedge the harness.
        """
        payload = content + b"\n"
        finished = threading.Event()
        failure = []

        def write():
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except (OSError, ValueError) as error:
                failure.append(error)
            finally:
                finished.set()

        self._writer = threading.Thread(target=write, daemon=True, name="stdin-writer")
        self._writer.start()
        if not finished.wait(timeout):
            self._unresponsive.set()  # close() must kill before touching stdin
            raise ServerUnresponsive(
                f"stdin write not accepted within {timeout}s; "
                "the server stopped consuming."
            )
        if failure:
            raise failure[0]

    def recv_line(self, timeout):
        """Next stdout line; raises queue.Empty on timeout or after stdout EOF."""
        line = self._out.get(timeout=timeout)
        if line is STDOUT_EOF:
            self._out.put(STDOUT_EOF)
            raise queue.Empty
        return line

    def stderr_tail(self):
        return " | ".join(self.stderr_lines[-3:]) or "(stderr empty)"

    def close(self):
        """Deterministic cleanup: close pipes, join pumps, kill if wedged."""
        if self._unresponsive.is_set():
            # The wedged writer thread holds the stdin lock; killing first
            # breaks the pipe so the blocked write fails and cleanup proceeds.
            self._kill_if_alive()
        if self._writer:
            self._writer.join(PUMP_JOIN_TIMEOUT_S)
            if self._writer.is_alive():
                raise ServerUnresponsive("Writer still holds stdin after child termination.")
        self._close_stdin()
        self._wait_for_exit()
        self._join_pumps()
        self._close_output_pipes()

    def _kill_if_alive(self):
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError as error:
                if self.proc.poll() is None:
                    raise ServerUnresponsive("Could not terminate stalled test child.") from error

    def _close_stdin(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def _wait_for_exit(self):
        try:
            self.proc.wait(timeout=SHUTDOWN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=SHUTDOWN_TIMEOUT_S)

    def _join_pumps(self):
        # After exit the pumps see EOF and end by themselves; the join
        # timeout only bounds a wedged pump (daemon threads never block
        # interpreter exit).
        for pump in (self._stdout_pump, self._stderr_pump):
            pump.join(PUMP_JOIN_TIMEOUT_S)
            if pump.is_alive():
                raise ServerUnresponsive(f"Pipe reader {pump.name} failed to stop.")

    def _close_output_pipes(self):
        # Explicit close: without this, GC of the Popen file objects
        # raises ResourceWarning under warnings-enabled runs.
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


class ServerTestCase(unittest.TestCase):
    """Fresh server process per test; helpers for the JSON-line exchange."""

    def setUp(self):
        self.server = ServerProcess(repo_root())

    def tearDown(self):
        self.server.close()

    def recv_json(self, timeout=RESPONSE_TIMEOUT_S):
        try:
            raw = self.server.recv_line(timeout)
        except queue.Empty:
            self._fail_no_response(timeout)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            self.fail(f"Non-JSON stdout line {raw[:120]!r}: {error}")

    def _fail_no_response(self, timeout):
        exit_code = self.server.proc.poll()
        if exit_code is not None:
            self.fail(
                f"Server exited (code {exit_code}) without responding. "
                f"stderr: {self.server.stderr_tail()}"
            )
        self.fail(
            f"No response within {timeout}s; server still running. "
            f"stderr: {self.server.stderr_tail()}"
        )

    def assert_error(self, response, code, request_id=None):
        self.assertEqual(response.get("jsonrpc"), "2.0", response)
        self.assertIn("error", response, response)
        self.assertEqual(response["error"]["code"], code, response)
        if request_id is not None:
            self.assertEqual(response.get("id"), request_id, response)

    def assert_result(self, response, request_id):
        self.assertEqual(response.get("id"), request_id, response)
        self.assertIn("result", response, response)
        return response["result"]

    def ping(self, request_id):
        self.server.send_line(
            json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "ping"}).encode()
        )
        return self.recv_json()


class MalformedJsonTests(ServerTestCase):
    def test_garbage_line_then_recovery(self):
        self.server.send_line(b"this is not json")
        response = self.recv_json()
        self.assert_error(response, PARSE_ERROR)
        self.assertIsNone(response["id"])
        self.assertEqual(self.assert_result(self.ping(1), 1), {})

    def test_truncated_json_then_recovery(self):
        self.server.send_line(b'{"jsonrpc": "2.0", "id": 5, "meth')
        self.assert_error(self.recv_json(), PARSE_ERROR)
        self.assertEqual(self.assert_result(self.ping(6), 6), {})

    def test_invalid_utf8_then_recovery(self):
        self.server.send_line(b"\xff\xfe\x00\x01 not utf8")
        self.assert_error(self.recv_json(), PARSE_ERROR)
        self.assertEqual(self.assert_result(self.ping(7), 7), {})

    def test_non_finite_json_constants_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                line = ('{"jsonrpc":"2.0","id":8,"method":"ping",'
                        f'"params":{{"x":{constant}}}}}').encode()
                self.server.send_line(line)
                self.assert_error(self.recv_json(), PARSE_ERROR)

    def test_json_array_is_invalid_request(self):
        self.server.send_line(b"[1, 2, 3]")
        self.assert_error(self.recv_json(), INVALID_REQUEST)

    def test_wrong_jsonrpc_version_is_invalid_request(self):
        self.server.send_line(b'{"jsonrpc": "1.0", "id": 9, "method": "ping"}')
        self.assert_error(self.recv_json(), INVALID_REQUEST)


class InvalidIdTests(ServerTestCase):
    def test_boolean_ids_rejected(self):
        for value in ("true", "false"):
            with self.subTest(value=value):
                line = f'{{"jsonrpc":"2.0","id":{value},"method":"ping"}}'.encode()
                self.server.send_line(line)
                response = self.recv_json()
                self.assert_error(response, INVALID_REQUEST)
                self.assertIsNone(response["id"])

    def test_float_id_rejected(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":1.5,"method":"ping"}')
        response = self.recv_json()
        self.assert_error(response, INVALID_REQUEST)
        self.assertIsNone(response["id"])

    def test_null_id_with_method_rejected(self):
        # A present-but-null id is an invalid request, not a notification.
        self.server.send_line(b'{"jsonrpc":"2.0","id":null,"method":"ping"}')
        response = self.recv_json()
        self.assert_error(response, INVALID_REQUEST)
        self.assertIsNone(response["id"])

    def test_container_ids_rejected(self):
        for value in ("[]", "{}"):
            with self.subTest(value=value):
                line = f'{{"jsonrpc":"2.0","id":{value},"method":"ping"}}'.encode()
                self.server.send_line(line)
                self.assert_error(self.recv_json(), INVALID_REQUEST)

    def test_string_and_integer_ids_accepted(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":"abc-1","method":"ping"}')
        self.assertEqual(self.assert_result(self.recv_json(), "abc-1"), {})
        self.server.send_line(b'{"jsonrpc":"2.0","id":42,"method":"ping"}')
        self.assertEqual(self.assert_result(self.recv_json(), 42), {})

    def test_missing_method_echoes_id(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":7}')
        self.assert_error(self.recv_json(), INVALID_REQUEST, request_id=7)

    def test_notification_gets_no_response(self):
        self.server.send_line(b'{"jsonrpc":"2.0","method":"ping"}')
        self.server.send_line(b'{"jsonrpc":"2.0","id":8,"method":"ping"}')
        # The first reply must be the ping's; a stray notification reply fails here.
        self.assertEqual(self.assert_result(self.recv_json(), 8), {})


class UnknownToolTests(ServerTestCase):
    def test_unknown_tool_returns_invalid_params(self):
        line = b'{"jsonrpc":"2.0","id":10,"method":"tools/call",' \
               b'"params":{"name":"ssh_explode"}}'
        self.server.send_line(line)
        self.assert_error(self.recv_json(), INVALID_PARAMS, request_id=10)

    def test_missing_or_non_string_tool_name(self):
        for params in (b"{}", b'{"name": null}', b'{"name": 5}'):
            with self.subTest(params=params):
                line = (b'{"jsonrpc":"2.0","id":11,"method":"tools/call",'
                        b'"params":' + params + b"}")
                self.server.send_line(line)
                self.assert_error(self.recv_json(), INVALID_PARAMS, request_id=11)

    def test_tools_call_params_not_object(self):
        line = b'{"jsonrpc":"2.0","id":12,"method":"tools/call","params":"ssh_list"}'
        self.server.send_line(line)
        self.assert_error(self.recv_json(), INVALID_PARAMS, request_id=12)

    def test_unknown_tool_creates_no_session(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":13,"method":"tools/call",'
                              b'"params":{"name":"nope"}}')
        self.assert_error(self.recv_json(), INVALID_PARAMS, request_id=13)
        self.server.send_line(b'{"jsonrpc":"2.0","id":14,"method":"tools/call",'
                              b'"params":{"name":"ssh_list"}}')
        result = self.assert_result(self.recv_json(), 14)
        self.assertEqual(json.loads(result["content"][0]["text"]), [])

    def test_unknown_method_returns_method_not_found(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":15,"method":"tools/explode"}')
        self.assert_error(self.recv_json(), METHOD_NOT_FOUND, request_id=15)


class OversizedLineTests(ServerTestCase):
    """The request limit counts content bytes; the newline is excluded."""

    def test_line_at_exactly_one_mib_is_accepted(self):
        self.server.send_line(padded_ping(40, REQUEST_LIMIT_BYTES))
        self.assertEqual(self.assert_result(self.recv_json(), 40), {})

    def test_one_mib_plus_crlf_is_accepted(self):
        line = padded_ping(41, REQUEST_LIMIT_BYTES)
        self.server.send_line(line + b"\r")  # trailing CR before the newline
        self.assertEqual(self.assert_result(self.recv_json(), 41), {})

    def test_oversized_valid_json_rejected_then_recovery(self):
        self.server.send_line(padded_ping(42, REQUEST_LIMIT_BYTES + 1))
        response = self.recv_json()
        self.assert_error(response, INVALID_REQUEST)
        self.assertIsNone(response["id"])
        self.assertEqual(self.assert_result(self.ping(43), 43), {})

    def test_oversized_garbage_is_size_rejected_not_parse_rejected(self):
        # Size gating happens before parsing: -32600, never -32700.
        self.server.send_line(b"x" * (REQUEST_LIMIT_BYTES + 100))
        response = self.recv_json()
        self.assert_error(response, INVALID_REQUEST)
        self.assertIsNone(response["id"])
        self.assertEqual(self.assert_result(self.ping(44), 44), {})

    def test_consecutive_oversized_lines_then_recovery(self):
        # Each oversized line must be drained without swallowing the next.
        for index in range(3):
            self.server.send_line(b"x" * (REQUEST_LIMIT_BYTES + 1 + index))
            self.assert_error(self.recv_json(), INVALID_REQUEST)
        self.assertEqual(self.assert_result(self.ping(45), 45), {})


class HarnessRobustnessTests(ServerTestCase):
    """The harness must fail fast with context and never wedge."""

    def test_repo_root_points_at_a_real_server(self):
        root = repo_root()
        self.assertTrue(
            (root / "interactive_ssh_mcp" / "__main__.py").is_file(),
            f"repo_root() resolved to {root}",
        )

    def test_dead_server_recv_fails_fast_with_exit_code(self):
        self.server.send_line(b'{"jsonrpc":"2.0","id":60,"method":"ping"}')
        self.assertEqual(self.assert_result(self.recv_json(), 60), {})
        self.server.proc.kill()
        self.server.proc.wait(timeout=SHUTDOWN_TIMEOUT_S)
        with self.assertRaises(AssertionError) as caught:
            self.recv_json(timeout=FAST_FAIL_TIMEOUT_S)
        message = str(caught.exception)
        self.assertIn("exited", message)
        self.assertIn(str(self.server.proc.returncode), message)

    def test_exit_preserves_queued_reply_before_eof(self):
        child = ServerProcess(repo_root(), [sys.executable, "-B", "-c", "print('last reply')"])
        self.addCleanup(child.close)
        child.proc.wait(timeout=SHUTDOWN_TIMEOUT_S)
        child._join_pumps()
        self.assertEqual(child.recv_line(SHORT_TIMEOUT_S).strip(), b"last reply")
        for _ in range(2):
            with self.assertRaises(queue.Empty):
                child.recv_line(SHORT_TIMEOUT_S)

    def test_unresponsive_server_write_is_bounded(self):
        # A stand-in that never reads stdin: an oversized write must give
        # up after the timeout instead of blocking the test run forever.
        standin = ServerProcess(
            repo_root(),
            argv=[sys.executable, "-B", "-c", SLEEP_STANDIN_CODE],
        )
        try:
            with self.assertRaises(ServerUnresponsive):
                standin.send_line(b"x" * (2 * MIB), timeout=SHORT_TIMEOUT_S)
        finally:
            standin.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
