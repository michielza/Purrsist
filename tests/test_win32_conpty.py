"""Local console-child tests for win32_conpty (no SSH, no network).

Run:  python -B -m unittest discover -s tests -p test_win32_conpty.py

The whole module skips on non-Windows platforms and on Windows without ConPTY.
All children are harmless local processes (cmd.exe / python.exe).
"""

import contextlib
import ctypes
import os
import subprocess
import sys
import threading
import time
import unittest
from ctypes import wintypes
from unittest.mock import patch

from interactive_ssh_mcp import win32_conpty as wc

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONPTY_AVAILABLE = wc.conpty_available()
SKIP_REASON = "ConPTY is not available on this platform (Windows 10 1809+ required)."

TEST_READ_BYTES = 4096
OUTPUT_TIMEOUT_S = 8.0
PROCESS_TIMEOUT_MS = 5000
POLL_INTERVAL_S = 0.05
SLEEP_CHILD_SECONDS = 30
ECHO_MARKER = b"conpty-echo-marker"
RELEASE_MARKER = b"conpty-release-marker"
STDOUT_LEAK_MARKER = "leak-probe-marker"


def _test_kernel32():
    k32 = wc.kernel32()
    k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessHandleCount.restype = wintypes.BOOL
    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    return k32


def current_handle_count() -> int:
    k32 = _test_kernel32()
    count = wintypes.DWORD(0)
    if not k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    return count.value


class OutputCollector:
    """Test-owned blocking reader for a bundle's output_read handle."""

    def __init__(self, read_handle: wc.OwnedHandle):
        self._handle = read_handle
        self._k32 = wc.kernel32()
        self._lock = threading.Lock()
        self._data = bytearray()
        self.finished = threading.Event()
        self.last_error = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def join(self, timeout_s: float) -> bool:
        self._thread.join(timeout_s)
        return not self._thread.is_alive()

    def _run(self):
        buffer = ctypes.create_string_buffer(TEST_READ_BYTES)
        count = wintypes.DWORD(0)
        while True:
            ok = self._k32.ReadFile(self._handle.value, buffer, TEST_READ_BYTES,
                                    ctypes.byref(count), None)
            if not ok:
                self.last_error = ctypes.get_last_error()
                break
            if count.value == 0:
                break
            with self._lock:
                self._data.extend(buffer.raw[:count.value])
        self.finished.set()

    def data(self) -> bytes:
        with self._lock:
            return bytes(self._data)

    def wait_for(self, needle: bytes, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if needle in self.data():
                return True
            if self.finished.wait(POLL_INTERVAL_S):
                return needle in self.data()
        return needle in self.data()


def force_cleanup(bundle: wc.ConPtyProcess) -> None:
    """Terminate a still-running child and close every handle; never raises."""
    try:
        if not bundle.process.closed and bundle.process.exit_code() is None:
            bundle.process.terminate(1)
            bundle.process.wait(PROCESS_TIMEOUT_MS)
    except Exception:
        pass
    try:
        bundle.pseudo_console.close()
    except Exception:
        pass
    try:
        bundle.close_all()
    except Exception:
        pass


@contextlib.contextmanager
def opened_process(argv, **kwargs):
    bundle = wc.open_conpty_process(argv, **kwargs)
    try:
        yield bundle
    finally:
        force_cleanup(bundle)


def python_sleep_argv(seconds: int):
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


@unittest.skipUnless(CONPTY_AVAILABLE, SKIP_REASON)
class BindingTests(unittest.TestCase):
    def test_feature_detection_reports_this_platform(self):
        self.assertTrue(wc.conpty_available())
        self.assertIsInstance(wc.release_pseudo_console_available(), bool)

    def test_structure_sizes_match_windows_abi(self):
        pointer_size = ctypes.sizeof(ctypes.c_void_p)
        if pointer_size == 8:
            expected = {"COORD": 4, "STARTUPINFOW": 104, "STARTUPINFOEXW": 112,
                        "PROCESS_INFORMATION": 24}
        else:
            expected = {"COORD": 4, "STARTUPINFOW": 68, "STARTUPINFOEXW": 72,
                        "PROCESS_INFORMATION": 16}
        structures = {"COORD": wc.COORD, "STARTUPINFOW": wc.STARTUPINFOW,
                      "STARTUPINFOEXW": wc.STARTUPINFOEXW,
                      "PROCESS_INFORMATION": wc.PROCESS_INFORMATION}
        for name, size in expected.items():
            with self.subTest(structure=name):
                self.assertEqual(ctypes.sizeof(structures[name]), size)

    def test_command_line_quoting(self):
        self.assertEqual(wc.build_command_line(["ssh.exe", "example.com"]),
                         "ssh.exe example.com")
        self.assertEqual(
            wc.build_command_line([r"C:\Program Files\OpenSSH\ssh.exe", "host"]),
            r'"C:\Program Files\OpenSSH\ssh.exe" host')

    def test_invalid_arguments_are_rejected(self):
        bad_argv_values = ["", [], ["", "x"], ["cmd", 1], ["cmd\x00", "x"],
                           ["cmd", "a\x00b"], "cmd.exe", b"cmd", ["x" * 40000]]
        for value in bad_argv_values:
            with self.subTest(argv=value), self.assertRaises(ValueError):
                wc.build_command_line(value)
        for bad_size in [-1, "x", True]:
            with self.subTest(buffer_size=bad_size), self.assertRaises(ValueError):
                wc.create_pipe(bad_size)
        for bad_cols in [0, -1, 32768, "80", True]:
            with self.subTest(cols=bad_cols), self.assertRaises(ValueError):
                wc.create_pseudo_console(bad_cols, 30, None, None)
        with self.assertRaises(ValueError):
            wc.create_pseudo_console(80, 30, None, None, flags=-1)
        with self.assertRaises(ValueError):
            wc.spawn_attached_process("", wc.PseudoConsoleHandle(1))
        with self.assertRaises(ValueError):
            wc.open_conpty_process([])

    def test_create_pipe_returns_two_owned_handles(self):
        read_handle, write_handle = wc.create_pipe()
        try:
            self.assertNotEqual(read_handle.value, write_handle.value)
            self.assertFalse(read_handle.closed)
            self.assertFalse(write_handle.closed)
        finally:
            read_handle.close()
            write_handle.close()
        self.assertTrue(read_handle.closed)
        read_handle.close()  # idempotent
        with self.assertRaises(ValueError):
            _ = read_handle.value


@unittest.skipUnless(CONPTY_AVAILABLE, SKIP_REASON)
class ProcessCreationTests(unittest.TestCase):
    def test_missing_program_fails_cleanly_without_handle_leak(self):
        baseline = current_handle_count()
        with self.assertRaises(wc.Win32CallError) as caught:
            wc.open_conpty_process(["definitely-not-a-real-program-9f3a.exe"])
        self.assertEqual(caught.exception.operation, "CreateProcessW")
        self.assertEqual(caught.exception.winerror, 2)  # ERROR_FILE_NOT_FOUND
        self.assertEqual(current_handle_count(), baseline)

    def test_partial_failure_after_pseudoconsole_creation_cleans_up(self):
        baseline = current_handle_count()
        simulated = wc.Win32CallError("CreateProcessW", 2, "simulated failure")
        with patch.object(wc, "spawn_attached_process", side_effect=simulated):
            with self.assertRaises(wc.Win32CallError):
                wc.open_conpty_process(["cmd.exe", "/d", "/c", "echo never"])
        self.assertEqual(current_handle_count(), baseline)

    def test_echo_child_output_arrives_and_process_is_reaped(self):
        baseline = current_handle_count()
        bundle = wc.open_conpty_process(["cmd.exe", "/d", "/c", f"echo {ECHO_MARKER.decode()}"])
        collector = OutputCollector(bundle.output_read).start()
        try:
            self.assertTrue(collector.wait_for(ECHO_MARKER, OUTPUT_TIMEOUT_S),
                            f"marker not seen in output: {collector.data()!r}")
            self.assertTrue(bundle.process.wait(PROCESS_TIMEOUT_MS))
            self.assertEqual(bundle.process.exit_code(), 0)
        finally:
            bundle.pseudo_console.close()
            self.assertTrue(collector.join(OUTPUT_TIMEOUT_S),
                            "reader did not finish after ClosePseudoConsole")
            bundle.close_all()
        self.assertTrue(collector.finished.is_set())
        self.assertIn(collector.last_error, (None, 0, wc.ERROR_BROKEN_PIPE, wc.ERROR_NO_DATA))
        self.assertEqual(current_handle_count(), baseline)

    def test_child_output_does_not_leak_to_host_stdout(self):
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from interactive_ssh_mcp import win32_conpty as wc\n"
            "bundle = wc.open_conpty_process(['cmd.exe', '/d', '/c', 'echo leak-probe-marker'])\n"
            "try:\n"
            "    bundle.process.wait(5000)\n"
            "    bundle.pseudo_console.close()\n"
            "finally:\n"
            "    bundle.close_all()\n"
            "print('host-stdout-clean')\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, HERE],
            capture_output=True, text=True, timeout=OUTPUT_TIMEOUT_S * 2, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("host-stdout-clean", result.stdout)
        self.assertNotIn(STDOUT_LEAK_MARKER, result.stdout)

    def test_repeated_open_close_does_not_leak_handles(self):
        baseline = current_handle_count()
        for _ in range(5):
            bundle = wc.open_conpty_process(["cmd.exe", "/d", "/c", "echo cycle"])
            try:
                self.assertTrue(bundle.process.wait(PROCESS_TIMEOUT_MS))
            finally:
                bundle.close_all()
        self.assertEqual(current_handle_count(), baseline)

    def test_process_wait_timeout_exit_code_and_terminate(self):
        with opened_process(python_sleep_argv(SLEEP_CHILD_SECONDS)) as bundle:
            self.assertFalse(bundle.process.wait(200))
            self.assertIsNone(bundle.process.exit_code())
            bundle.process.terminate(7)
            self.assertTrue(bundle.process.wait(PROCESS_TIMEOUT_MS))
            self.assertEqual(bundle.process.exit_code(), 7)

    def test_terminate_after_exit_raises_win32_error(self):
        with opened_process(["cmd.exe", "/d", "/c", "exit 0"]) as bundle:
            self.assertTrue(bundle.process.wait(PROCESS_TIMEOUT_MS))
            self.assertEqual(bundle.process.exit_code(), 0)
            with self.assertRaises(wc.Win32CallError) as caught:
                bundle.process.terminate(1)
            self.assertEqual(caught.exception.operation, "TerminateProcess")
            self.assertEqual(caught.exception.winerror, 5)  # ERROR_ACCESS_DENIED

    def test_close_pseudoconsole_unblocks_blocked_read(self):
        baseline = current_handle_count()
        bundle = wc.open_conpty_process(python_sleep_argv(SLEEP_CHILD_SECONDS))
        collector = OutputCollector(bundle.output_read).start()
        try:
            time.sleep(0.4)  # let the collector block inside ReadFile
            self.assertFalse(collector.finished.is_set())
            bundle.pseudo_console.close()
            self.assertTrue(collector.join(OUTPUT_TIMEOUT_S),
                            "reader did not unblock after ClosePseudoConsole")
            self.assertIn(collector.last_error,
                          (None, 0, wc.ERROR_BROKEN_PIPE, wc.ERROR_NO_DATA))
        finally:
            force_cleanup(bundle)
        self.assertEqual(current_handle_count(), baseline)


@unittest.skipUnless(wc.release_pseudo_console_available(),
                     "ReleasePseudoConsole requires Windows 11 24H2 (build 26100+).")
class ReleaseTests(unittest.TestCase):
    def test_release_gives_natural_eof_without_close(self):
        baseline = current_handle_count()
        bundle = wc.open_conpty_process(["cmd.exe", "/d", "/c", f"echo {RELEASE_MARKER.decode()}"])
        collector = OutputCollector(bundle.output_read).start()
        try:
            bundle.pseudo_console.release()
            self.assertTrue(bundle.pseudo_console.released)
            bundle.pseudo_console.release()  # idempotent
            self.assertTrue(collector.finished.wait(OUTPUT_TIMEOUT_S),
                            "no natural EOF after release + child exit")
            self.assertIn(RELEASE_MARKER, collector.data())
            self.assertEqual(collector.last_error, wc.ERROR_BROKEN_PIPE)
            self.assertTrue(bundle.process.wait(PROCESS_TIMEOUT_MS))
        finally:
            bundle.pseudo_console.close()
            collector.join(OUTPUT_TIMEOUT_S)
            bundle.close_all()
        self.assertEqual(current_handle_count(), baseline)


if __name__ == "__main__":
    unittest.main(verbosity=2)
