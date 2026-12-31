"""Fake-transport regression tests for the POSIX terminal.

Safety net: setUp() patches subprocess.Popen to fail loudly, and always replaces
_load_posix_modules() with fake modules. Open-path tests substitute an explicit
fake Popen factory inside that guard. No test can start ssh or allocate a real
PTY, including when executed on Linux or macOS.
"""

import errno
import io
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from interactive_ssh_mcp import posix_terminal as mod

real_read, real_write, real_close, real_pipe = os.read, os.write, os.close, os.pipe
SIGKILL = getattr(signal, "SIGKILL", 9)
SIGTERM = getattr(signal, "SIGTERM", 15)


class FakeProcess:
    def __init__(self, pid=4321, ignore_term=False, never_die=False, exit_delay=0.0):
        self.stdout = io.BytesIO()
        self.pid = pid
        self.returncode = None
        self.signals = []
        self.polls = 0
        self.ignore_term = ignore_term
        self.never_die = never_die
        self.exit_delay = exit_delay

    def poll(self):
        self.polls += 1
        return self.returncode

    def wait(self, timeout=None):
        end = time.monotonic() + (timeout or 0)
        if self.returncode is None and self.exit_delay:
            if self.exit_delay > (timeout or 0):
                raise subprocess.TimeoutExpired([], timeout)
            time.sleep(self.exit_delay)
            self.returncode = 0
        while time.monotonic() < end:
            if self.returncode is not None:
                return self.returncode
            time.sleep(0.002)
        if self.returncode is not None:
            return self.returncode
        raise subprocess.TimeoutExpired([], timeout)

    def signal(self, sig):
        self.signals.append(sig)
        if sig == SIGTERM and self.ignore_term:
            return
        if sig == SIGKILL and self.never_die:
            return
        self.returncode = -sig


class FakeFcntl:
    def __init__(self, harness):
        self.harness = harness

    def ioctl(self, fd, request, arg):
        self.harness.ioctl_calls.append((fd, request, arg))


class FakeTermios:
    TIOCSWINSZ = 0x5413
    TIOCSCTTY = 0x540C


class FakePty:
    def __init__(self, harness):
        self.harness = harness

    def openpty(self):
        return self.harness.openpty()


class Harness:
    def __init__(self, process=None):
        self.process = process or FakeProcess()
        self.master_fd = 7001
        self.slave_fd = 7002
        self.incoming = b""
        self.eio = False
        self.write_capacity = None
        self.writes_remaining = None
        self.written = b""
        self.wake_event = threading.Event()
        self.release_event = threading.Event()
        self.block_wake = False
        self.fail_set_blocking_fd = None
        self.fail_pipe = False
        self.fail_spawn = False
        self.closed_fds = []
        self.ioctl_calls = []
        self.spawn_calls = []
        self.term = None
        self.fcntl = FakeFcntl(self)
        self.termios = FakeTermios()
        self.pty = FakePty(self)

    def openpty(self):
        return self.master_fd, self.slave_fd

    def set_blocking(self, fd, blocking):
        if self.fail_set_blocking_fd == fd:
            raise OSError(errno.EINVAL, "Invalid argument")
        return None

    def pipe(self):
        if self.fail_pipe:
            raise OSError(errno.EMFILE, "Too many open files")
        return real_pipe()

    def fake_popen(self, command, **kwargs):
        self.spawn_calls.append({"command": list(command), "kwargs": kwargs})
        if self.fail_spawn:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        return self.process

    def killpg(self, pid, sig):
        self.process.signal(sig)

    def select(self, read_fds, write_fds, _exc, timeout):
        deadline = time.monotonic() + timeout
        wait_event = self.release_event if self.block_wake else self.wake_event
        while True:
            if not self.block_wake and self.wake_event.is_set() and self.term:
                if self.term._wake_r in read_fds:
                    return ([self.term._wake_r], [], [])
            if self.master_fd in read_fds and (self.incoming or self.eio):
                return ([self.master_fd], [], [])
            if self.master_fd in write_fds and self.write_capacity and (
                self.writes_remaining is None or self.writes_remaining > 0
            ):
                return ([], [self.master_fd], [])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ([], [], [])
            wait_event.wait(min(0.002, remaining))

    def read(self, fd, count):
        if fd != self.master_fd:
            return real_read(fd, count)
        if self.eio:
            raise OSError(errno.EIO, "Input/output error")
        data, self.incoming = self.incoming[:count], self.incoming[count:]
        return data

    def write(self, fd, data):
        if self.term and fd == self.term._wake_w:
            self.wake_event.set()
            return real_write(fd, data)
        if fd != self.master_fd:
            return real_write(fd, data)
        if self.write_capacity is None:
            raise BlockingIOError
        count = min(self.write_capacity, len(data))
        if self.writes_remaining is not None:
            self.writes_remaining -= 1
        self.written += bytes(data[:count])
        return count

    def close(self, fd):
        if fd in (self.master_fd, self.slave_fd):
            self.closed_fds.append(fd)
            return
        real_close(fd)


class PosixTerminalTests(unittest.TestCase):
    def setUp(self):
        self.harness = Harness()
        self.addCleanup(self._close_real_wake_pipes)

        # Hard guard: no test can spawn a real process, even on POSIX.
        self.spawn_guard = patch.object(
            mod.subprocess, "Popen",
            side_effect=AssertionError("Live process spawn is forbidden in tests."),
        )
        self.spawn_guard.start()
        self.addCleanup(self.spawn_guard.stop)

        patches = (
            patch.object(mod.signal, "SIGKILL", SIGKILL, create=True),
            patch.object(mod, "_wait_for_launch"),
            patch.object(mod, "_load_posix_modules",
                         return_value=(self.harness.fcntl, self.harness.pty, self.harness.termios)),
            patch.object(mod.os, "set_blocking", side_effect=self.harness.set_blocking),
            patch.object(mod.os, "pipe", side_effect=self.harness.pipe),
            patch.object(mod.os, "read", side_effect=self.harness.read),
            patch.object(mod.os, "write", side_effect=self.harness.write),
            patch.object(mod.os, "close", side_effect=self.harness.close),
            patch.object(mod.select, "select", side_effect=self.harness.select),
            patch.object(mod.os, "killpg", side_effect=self.harness.killpg, create=True),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _close_real_wake_pipes(self):
        term = self.harness.term
        if term is None:
            return
        for fd in (term._wake_r, term._wake_w):
            if isinstance(fd, int) and fd not in (self.harness.master_fd, self.harness.slave_fd):
                try:
                    real_close(fd)
                except OSError:
                    pass

    @contextmanager
    def _fake_spawn(self):
        with patch.object(mod.subprocess, "Popen", side_effect=self.harness.fake_popen):
            yield

    def _open(self):
        with self._fake_spawn():
            term = mod.open_posix_terminal("lab", 100)
            self.harness.term = term
            return term

    def test_live_spawn_guard_is_active(self):
        with self.assertRaises(AssertionError):
            mod.subprocess.Popen(["ssh", "lab"])

    def test_open_rejects_invalid_inputs(self):
        for bad in ["", "-V", "a b", "a\nb", 12]:
            with self.subTest(host=bad), self.assertRaises(ValueError):
                mod.open_posix_terminal(bad, 100)
        for bad in [True, 0, -5, "50", None]:
            with self.subTest(timeout=bad), self.assertRaises(ValueError):
                mod.open_posix_terminal("lab", bad)
        with self.assertRaises(ValueError):
            mod.open_posix_terminal("lab", 100, ssh_binary="")
        self.assertEqual(self.harness.closed_fds, [])
        self.assertEqual(self.harness.spawn_calls, [])

    def test_set_blocking_failure_releases_both_pty_descriptors(self):
        self.harness.fail_set_blocking_fd = self.harness.master_fd
        with self.assertRaises(OSError) as context:
            mod.open_posix_terminal("lab", 100)
        self.assertIn("Cannot open terminal for lab", str(context.exception))
        self.assertCountEqual(
            self.harness.closed_fds,
            [self.harness.master_fd, self.harness.slave_fd],
        )
        self.assertEqual(self.harness.spawn_calls, [])

    def test_popen_failure_releases_both_pty_descriptors(self):
        self.harness.fail_spawn = True
        with self.assertRaises(OSError):
            self._open()
        self.assertCountEqual(
            self.harness.closed_fds,
            [self.harness.master_fd, self.harness.slave_fd],
        )

    def test_partial_init_failure_releases_resources_and_reaps_child(self):
        self.harness.fail_pipe = True
        with self.assertRaises(OSError):
            self._open()
        self.assertCountEqual(
            self.harness.closed_fds,
            [self.harness.master_fd, self.harness.slave_fd],
        )
        self.assertIsNotNone(self.harness.process.returncode)

    def test_wake_pipe_init_failure_closes_both_wake_fds(self):
        original_set_blocking = self.harness.set_blocking
        wake_fds = []
        def pipe_then_fail():
            read_fd, write_fd = real_pipe()
            wake_fds.extend([read_fd, write_fd])
            return read_fd, write_fd

        def fail_on_wake(fd, blocking):
            if wake_fds and fd == wake_fds[1]:
                raise OSError(errno.EINVAL, "Invalid argument")
            return original_set_blocking(fd, blocking)

        with patch.object(mod.os, "pipe", side_effect=pipe_then_fail), \
             patch.object(mod.os, "set_blocking", side_effect=fail_on_wake):
            with self._fake_spawn():
                with self.assertRaises(OSError):
                    mod.open_posix_terminal("lab", 100)

        self.assertEqual(len(wake_fds), 2)
        for fd in wake_fds:
            with self.assertRaises(OSError):
                os.fstat(fd)
        self.assertIsNotNone(self.harness.process.returncode)

    def test_open_command_preserves_batch_mode_and_sets_ctty(self):
        term = self._open()
        call = self.harness.spawn_calls[0]
        self.assertEqual(call["command"][-4:], ["ssh", "-tt", "--", "lab"])
        self.assertTrue(call["kwargs"]["start_new_session"])
        self.assertTrue(call["kwargs"]["close_fds"])
        self.assertNotIn("preexec_fn", call["kwargs"])
        self.assertIn(str(mod.LAUNCHER), call["command"])
        self.assertTrue(self.harness.process.stdout.closed)
        term.close(100)

    def test_launcher_timeout_cleans_up(self):
        with patch.object(mod, "_wait_for_launch", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self._open()
        self.assertTrue(self.harness.process.stdout.closed)
        self.assertIsNotNone(self.harness.process.returncode)
        self.assertCountEqual(self.harness.closed_fds, [self.harness.master_fd, self.harness.slave_fd])

    def test_eof_does_not_kill_a_slow_child(self):
        term = self._open()
        self.harness.eio = True
        with patch.object(mod.threading, "Thread") as reaper:
            with self.assertRaises(EOFError):
                term.read(25, 16)
            reaper.return_value.start.assert_called_once()
        self.assertFalse(self.harness.process.signals)
        term.close(100)

    def test_close_does_not_close_master_while_io_active(self):
        self.harness.block_wake = True
        term = self._open()
        errors = []

        def reader():
            try:
                term.read(5000, 16)
                errors.append("NO ERROR")
            except Exception as error:
                errors.append(error)

        th = threading.Thread(target=reader)
        th.start()
        deadline = time.monotonic() + 2
        while term._active_io == 0 and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertEqual(term._active_io, 1)

        with self.assertRaises(TimeoutError) as context:
            term.close(80)
        self.assertIn("io_drained=False", str(context.exception))
        self.assertEqual(term._master_fd, self.harness.master_fd)
        self.assertNotIn(self.harness.master_fd, self.harness.closed_fds)
        self.assertEqual(term._active_io, 1)

        self.harness.block_wake = False
        self.harness.release_event.set()
        th.join(timeout=2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OSError)

        term.close(100)
        self.assertIn(self.harness.master_fd, self.harness.closed_fds)
        self.assertIsNone(term._master_fd)

    def test_read_timeout_data_and_natural_eof_reaps_child(self):
        self.harness.process.exit_delay = 0.02
        term = self._open()
        with self.assertRaises(TimeoutError):
            term.read(20, 16)
        self.harness.incoming = b"hello"
        self.assertEqual(term.read(100, 16), b"hello")
        self.harness.eio = True
        with self.assertRaises(EOFError):
            term.read(200, 16)
        self.assertIsNotNone(self.harness.process.returncode)
        term.close(100)

    def test_close_interrupts_blocked_read(self):
        term = self._open()
        errors = []

        def reader():
            try:
                term.read(5000, 16)
                errors.append("NO ERROR")
            except Exception as error:
                errors.append(error)

        th = threading.Thread(target=reader)
        th.start()
        time.sleep(0.05)
        begin = time.monotonic()
        term.close(300)
        elapsed = (time.monotonic() - begin) * 1000
        th.join(timeout=2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OSError)
        self.assertIn("closed during read", str(errors[0]))
        self.assertLess(elapsed, 500)
        self.assertIsNotNone(self.harness.process.returncode)

    def test_close_interrupts_blocked_write(self):
        self.harness.write_capacity = 0
        term = self._open()
        errors = []

        def writer():
            try:
                term.write(b"abc", 5000)
                errors.append("NO ERROR")
            except Exception as error:
                errors.append(error)

        th = threading.Thread(target=writer)
        th.start()
        time.sleep(0.05)
        term.close(300)
        th.join(timeout=2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OSError)
        self.assertIn("0 of 3 bytes", str(errors[0]))

    def test_short_write_never_replays(self):
        self.harness.write_capacity = 1
        self.harness.writes_remaining = 1
        term = self._open()
        self.assertEqual(term.write(b"abcd", 200), 1)
        self.assertEqual(self.harness.written, b"a")
        term.close(100)

    def test_bounded_close_preserves_monotonic_budget(self):
        self.harness.process.ignore_term = True
        term = self._open()
        begin = time.monotonic()
        term.close(200)
        elapsed = (time.monotonic() - begin) * 1000
        self.assertIn(SIGTERM, self.harness.process.signals)
        self.assertIn(SIGKILL, self.harness.process.signals)
        self.assertLess(elapsed, 400)

    def test_close_retryable_after_unreapable_child(self):
        self.harness.process.ignore_term = True
        self.harness.process.never_die = True
        term = self._open()
        with self.assertRaises(TimeoutError) as context:
            term.close(80)
        self.assertIn("process_reaped=False", str(context.exception))
        self.assertNotIn(self.harness.master_fd, self.harness.closed_fds)
        with self.assertRaises(TimeoutError):
            term.close(80)
        self.assertEqual(self.harness.process.signals.count(SIGKILL), 2)


if __name__ == "__main__":
    unittest.main()
