"""Adapt the Win32 process bundle to the terminal lifecycle."""

import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from threading import Lock, current_thread, get_native_id
from time import monotonic

from . import win32_conpty as win
from .config import DEFAULT_TIMEOUT_MS, MS_PER_SECOND
from .conpty import ConPtyTerminal
from .errors import BackendUnavailable


class WindowsConsoleIO:
    def __init__(self, bundle: win.ConPtyProcess):
        self.bundle = bundle
        self.natural_eof = False
        self._active = {}
        self._lock = Lock()

    @contextmanager
    def _track_io(self):
        # Open from inside the worker while its native ID is guaranteed live.
        worker = current_thread()
        value = win.kernel32().OpenThread(win.THREAD_TERMINATE, False, get_native_id())
        if not value:
            raise win.Win32CallError("OpenThread", ctypes.get_last_error())
        handle = win.OwnedHandle(value, "I/O worker")
        try:
            with self._lock:
                self._active[worker] = handle
            yield
        finally:
            with self._lock:
                self._active.pop(worker, None)
            handle.close()

    def cancel_io(self, thread):
        with self._lock:
            handle = self._active.get(thread)
            if handle is None:
                return
            if not win.kernel32().CancelSynchronousIo(handle.value):
                code = ctypes.get_last_error()
                if code != win.ERROR_NOT_FOUND:
                    raise win.Win32CallError("CancelSynchronousIo", code)

    def read_pipe(self, size):
        buffer = ctypes.create_string_buffer(size)
        count = wintypes.DWORD()
        with self._track_io():
            ok = win.kernel32().ReadFile(
                self.bundle.output_read.value, buffer, size, ctypes.byref(count), None
            )
            if not ok:
                code = ctypes.get_last_error()
                if code in (win.ERROR_BROKEN_PIPE, win.ERROR_NO_DATA):
                    raise EOFError
                raise win.Win32CallError("ReadFile", code)
        if not count.value:
            raise EOFError
        return buffer.raw[:count.value]

    def write_pipe(self, data):
        count = wintypes.DWORD()
        with self._track_io():
            ok = win.kernel32().WriteFile(
                self.bundle.input_write.value, data, len(data), ctypes.byref(count), None
            )
            if not ok:
                raise win.Win32CallError("WriteFile", ctypes.get_last_error())
        return count.value

    def wait_exit(self, timeout_ms):
        return self.bundle.process.wait(min(timeout_ms, win.INFINITE - 1))

    def terminate_child(self):
        process = self.bundle.process
        if process.wait(0):
            return
        try:
            process.terminate()
        except win.Win32CallError:
            # The child can exit between wait and terminate.
            if not process.wait(0):
                raise

    def close_console(self):
        self.bundle.close_pseudo_console()

    def release_handles(self):
        self.bundle.close_all()


def open_console(argv, timeout_ms):
    """Internal entry point for OpenSSH and local console integration tests."""
    deadline = monotonic() + timeout_ms / MS_PER_SECOND
    bundle = win.open_conpty_process(argv)
    io = WindowsConsoleIO(bundle)
    terminal = ConPtyTerminal(io)
    try:
        if win.release_pseudo_console_available():
            bundle.pseudo_console.release()
            io.natural_eof = True
        terminal.start()
        if monotonic() >= deadline:
            raise TimeoutError("Console creation exceeded the open deadline.")
        return terminal
    except BaseException:
        terminal.close(DEFAULT_TIMEOUT_MS)
        raise


def open_windows_terminal(host, timeout_ms):
    if not win.conpty_available():
        raise BackendUnavailable("Windows ConPTY is unavailable.")
    root = os.environ.get("SystemRoot")
    if not root:
        raise BackendUnavailable("Windows SystemRoot is unavailable.")
    ssh = Path(root) / "System32" / "OpenSSH" / "ssh.exe"
    if not ssh.is_file():
        raise BackendUnavailable("Windows native OpenSSH client is unavailable.")
    return open_console([str(ssh), "-tt", "--", host], timeout_ms)
