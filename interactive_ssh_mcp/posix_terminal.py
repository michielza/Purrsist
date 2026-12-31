"""Nonblocking POSIX PTY with a close wakeup pipe and isolated launcher."""

import errno
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import MS_PER_SECOND, POSIX_SIZE

LAUNCHER = Path(__file__).with_name("posix_launcher.py")
STATUS_BYTES = 128
DEFAULT_COLS, DEFAULT_ROWS = POSIX_SIZE
WAKE_BYTE = b"\x00"
SIGTERM_BUDGET_SHARE = 0.5
DRAIN_BUDGET_SHARE = 0.5
CLEANUP_GRACE_MS = 100
DEFAULT_SSH_BINARY = "ssh"


def _validate_timeout_ms(timeout_ms):
    if type(timeout_ms) is not int or timeout_ms < 1:
        raise ValueError("timeout_ms must be a positive integer.")


def _validate_host(host):
    if not isinstance(host, str) or not host:
        raise ValueError("host must be a non-empty string.")
    try:
        host.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("host must be valid UTF-8 text.") from error
    if any(char.isspace() or not char.isprintable() for char in host):
        raise ValueError("host cannot contain whitespace or control characters.")
    if host.startswith("-"):
        raise ValueError("host cannot start with '-' (SSH option injection).")


def _load_posix_modules():
    if sys.platform not in ("linux", "darwin"):
        raise NotImplementedError(f"POSIX PTY is unsupported on {sys.platform}.")
    import fcntl
    import pty
    import termios

    return fcntl, pty, termios


def _remaining_seconds(deadline):
    return max(0.0, deadline - time.monotonic())


def _cleanup_deadline(deadline):
    """Bounded recovery allowance when the original deadline has already passed."""
    return max(deadline, time.monotonic() + CLEANUP_GRACE_MS / MS_PER_SECOND)


def _close_fd(fd):
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        # Best-effort close while unwinding a partial failure.
        pass


def _set_window_size(slave_fd, fcntl, termios):
    try:
        winsize = struct.pack("HHHH", DEFAULT_ROWS, DEFAULT_COLS, 0, 0)
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
    except OSError:
        # Cosmetic; some PTY implementations reject this ioctl.
        pass


def _wait_for_launch(stream, deadline):
    """Only an explicit ready marker followed by pipe EOF indicates exec."""
    status = bytearray()
    while len(status) < STATUS_BYTES:
        remaining = _remaining_seconds(deadline)
        if not remaining or not select.select([stream], [], [], remaining)[0]:
            raise TimeoutError("Timed out waiting for the terminal launcher.")
        chunk = os.read(stream.fileno(), STATUS_BYTES)
        if not chunk:
            break
        status.extend(chunk)
    if status != b"ready":
        if b"error exec" in status:
            raise OSError("Cannot execute terminal program.")
        raise OSError("Cannot acquire the controlling terminal.")


def _build_ssh_command(ssh_binary, host):
    # No "-o BatchMode=...": keep the host's existing SSH configuration intact.
    return [ssh_binary, "-tt", "--", host]


def _signal_process_group(process, sig):
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def _wait_for_exit(process, timeout_s):
    try:
        return process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None


def _terminate_process(process, deadline):
    """Signal the owned group and reap its direct child within the budget."""
    _signal_process_group(process, signal.SIGTERM)
    term_budget = _remaining_seconds(deadline) * SIGTERM_BUDGET_SHARE
    if _wait_for_exit(process, term_budget) is not None:
        return True
    _signal_process_group(process, signal.SIGKILL)
    return _wait_for_exit(process, _remaining_seconds(deadline)) is not None


def _cleanup_partial_open(process, master_fd, slave_fd, deadline):
    try:
        if process is None:
            return
        if not _terminate_process(process, _cleanup_deadline(deadline)):
            threading.Thread(target=process.wait, name="pty-reaper", daemon=True).start()
            raise TimeoutError("Child cleanup exceeded the open recovery deadline.")
    finally:
        _close_fd(master_fd)
        _close_fd(slave_fd)


def open_posix_terminal(host, timeout_ms, ssh_binary=DEFAULT_SSH_BINARY):
    """Spawn OpenSSH on a fresh PTY. Success does not imply remote login."""
    _validate_host(host)
    _validate_timeout_ms(timeout_ms)
    if not isinstance(ssh_binary, str) or not ssh_binary:
        raise ValueError("ssh_binary must be a non-empty string.")

    return _open_command(_build_ssh_command(ssh_binary, host), host, timeout_ms)


def _open_command(command, host, timeout_ms):
    fcntl, pty, termios = _load_posix_modules()
    deadline = time.monotonic() + timeout_ms / MS_PER_SECOND

    master_fd, slave_fd = pty.openpty()
    process = None
    try:
        os.set_blocking(master_fd, False)
        _set_window_size(slave_fd, fcntl, termios)
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(LAUNCHER), *command],
            stdin=slave_fd,
            stdout=subprocess.PIPE,
            stderr=slave_fd,
            start_new_session=True,
            close_fds=True,
        )
        _close_fd(slave_fd)
        slave_fd = None
        with process.stdout as status:
            _wait_for_launch(status, deadline)
        terminal = PosixPtyTerminal(master_fd, process, host)
        master_fd = None
    except TimeoutError:
        _cleanup_partial_open(process, master_fd, slave_fd, deadline)
        raise
    except OSError as error:
        _cleanup_partial_open(process, master_fd, slave_fd, deadline)
        raise OSError(f"Cannot open terminal for {host}: {error}") from error
    except BaseException:
        _cleanup_partial_open(process, master_fd, slave_fd, deadline)
        raise

    return terminal


class PosixPtyTerminal:
    """One OpenSSH child attached to a POSIX PTY master."""

    def __init__(self, master_fd, process, host):
        self._master_fd = master_fd
        self._process = process
        self._host = host
        self._wake_r, self._wake_w = os.pipe()
        try:
            os.set_blocking(self._wake_w, False)
        except OSError:
            _close_fd(self._wake_r)
            _close_fd(self._wake_w)
            self._wake_r = None
            self._wake_w = None
            raise

        self._state_lock = threading.Lock()
        self._io_done = threading.Condition(self._state_lock)
        self._close_lock = threading.Lock()
        self._active_io = 0
        self._closing = False
        self._closed = False

    def _enter_io(self):
        with self._io_done:
            if self._closing or self._closed:
                raise OSError(f"Terminal for {self._host} is closed.")
            self._active_io += 1

    def _exit_io(self):
        with self._io_done:
            self._active_io -= 1
            if self._active_io == 0:
                self._io_done.notify_all()

    def _wake(self):
        if self._wake_w is None:
            return
        try:
            os.write(self._wake_w, WAKE_BYTE)
        except OSError:
            # A pending wake byte is already enough to release select().
            pass

    def _reap_if_exited(self):
        # Popen.poll() performs waitpid(WNOHANG), avoiding zombies on data reads.
        return self._process.poll()

    def _reap_after_eof(self, deadline):
        """Closing the slave does not imply the process has finished exiting."""
        if _wait_for_exit(self._process, _remaining_seconds(deadline)) is None:
            threading.Thread(
                target=self._process.wait, name="pty-reaper", daemon=True
            ).start()

    def read(self, timeout_ms, max_bytes):
        _validate_timeout_ms(timeout_ms)
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer.")

        self._enter_io()
        try:
            return self._read_loop(timeout_ms, max_bytes)
        finally:
            self._exit_io()

    def _read_loop(self, timeout_ms, max_bytes):
        master_fd = self._master_fd
        wake_r = self._wake_r
        deadline = time.monotonic() + timeout_ms / MS_PER_SECOND

        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("PTY read deadline expired.")
            if self._closing or self._closed:
                raise OSError(f"Terminal for {self._host} closed during read.")
            try:
                readable, _, _ = select.select(
                    [master_fd, wake_r], [], [], _remaining_seconds(deadline)
                )
            except InterruptedError:
                continue
            if wake_r in readable or self._closing:
                raise OSError(f"Terminal for {self._host} closed during read.")
            if master_fd not in readable:
                self._reap_if_exited()
                raise TimeoutError(f"Read timed out after {timeout_ms} ms.")

            try:
                chunk = os.read(master_fd, max_bytes)
            except BlockingIOError:
                continue
            except InterruptedError:
                continue
            except OSError as error:
                if error.errno == errno.EIO:
                    self._reap_after_eof(deadline)
                    raise EOFError(f"Terminal for {self._host} reached EOF.") from error
                raise OSError(f"Read failed for {self._host}: {error.strerror}") from error

            if not chunk:
                self._reap_after_eof(deadline)
                raise EOFError(f"Terminal for {self._host} reached EOF.")
            self._reap_if_exited()
            return chunk

    def write(self, data, timeout_ms):
        _validate_timeout_ms(timeout_ms)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ValueError("data must be bytes-like.")
        view = memoryview(data)
        if not view:
            return 0

        self._enter_io()
        try:
            return self._write_loop(view, timeout_ms)
        finally:
            self._exit_io()

    def _write_loop(self, view, timeout_ms):
        master_fd = self._master_fd
        wake_r = self._wake_r
        deadline = time.monotonic() + timeout_ms / MS_PER_SECOND
        total = len(view)
        sent = 0

        while sent < total:
            if time.monotonic() >= deadline:
                return sent
            if self._closing or self._closed:
                raise OSError(
                    f"Terminal for {self._host} closed during write after "
                    f"{sent} of {total} bytes; delivery unknown."
                )
            try:
                readable, writable, _ = select.select(
                    [wake_r], [master_fd], [], _remaining_seconds(deadline)
                )
            except InterruptedError:
                continue
            if readable or self._closing:
                raise OSError(
                    f"Terminal for {self._host} closed during write after "
                    f"{sent} of {total} bytes; delivery unknown."
                )
            if master_fd not in writable:
                return sent
            try:
                accepted = os.write(master_fd, view[sent:])
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as error:
                raise OSError(
                    f"Write failed for {self._host} after {sent} of {total} bytes: "
                    f"{error.strerror}; delivery unknown."
                ) from error
            if accepted == 0:
                return sent
            sent += accepted
        return sent

    def close(self, timeout_ms):
        """Bounded, idempotent-on-success shutdown. Raises TimeoutError if unreaped."""
        _validate_timeout_ms(timeout_ms)
        deadline = time.monotonic() + timeout_ms / MS_PER_SECOND
        if not self._close_lock.acquire(timeout=_remaining_seconds(deadline)):
            raise TimeoutError(f"Close already in progress for {self._host}.")
        try:
            if self._closed:
                return
            drain_deadline = time.monotonic() + _remaining_seconds(deadline) * DRAIN_BUDGET_SHARE

            with self._io_done:
                self._closing = True
                self._wake()
                drained = self._io_done.wait_for(
                    lambda: self._active_io == 0,
                    timeout=_remaining_seconds(drain_deadline),
                )

            reaped = _terminate_process(self._process, deadline)
            if not drained:
                with self._io_done:
                    drained = self._io_done.wait_for(
                        lambda: self._active_io == 0,
                        timeout=_remaining_seconds(deadline),
                    )
            if not reaped or not drained:
                # Keep the master fd open so a retry cannot race on a reused fd.
                raise TimeoutError(
                    f"Cannot finish closing {self._host} within {timeout_ms} ms "
                    f"(process_reaped={reaped}, io_drained={drained})."
                )

            _close_fd(self._master_fd)
            self._master_fd = None
            _close_fd(self._wake_r)
            self._wake_r = None
            _close_fd(self._wake_w)
            self._wake_w = None
            with self._io_done:
                self._closing = False
                self._closed = True
                self._io_done.notify_all()
        finally:
            self._close_lock.release()
