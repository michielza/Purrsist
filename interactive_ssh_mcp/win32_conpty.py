"""Win32 ctypes bindings and ConPTY process-creation layer for Purrsist.

Scope of this module:
  - Win32 structures, constants and explicit function signatures.
  - Feature detection for ConPTY and ReleasePseudoConsole.
  - Anonymous pipe and pseudoconsole creation.
  - CreateProcessW attached to a pseudoconsole via PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE.
  - Handle ownership and partial-failure cleanup, returned as a ConPtyProcess bundle.

Not in this module (owned by the lifecycle layer):
  - Reader/writer threads, buffering, deadlines, cancellation, the process watcher
    and the shutdown state machine.

Python 3.10+, standard library only. Importing on a non-Windows platform is safe:
conpty_available() returns False and entry points raise ConPtyUnavailable.
"""

import ctypes
import subprocess
import sys
from ctypes import wintypes
from dataclasses import dataclass

from .config import WINDOWS_SIZE

__all__ = [
    "ConPtyProcess",
    "ConPtyUnavailable",
    "OwnedHandle",
    "ProcessHandle",
    "PseudoConsoleHandle",
    "Win32CallError",
    "build_command_line",
    "conpty_available",
    "create_pipe",
    "create_pseudo_console",
    "kernel32",
    "open_conpty_process",
    "release_pseudo_console_available",
    "spawn_attached_process",
]

# --------------------------------------------------------------------------- constants

# CreateProcessW creation flags.
EXTENDED_STARTUPINFO_PRESENT = 0x00080000

# STARTUPINFOW.dwFlags: take standard handles from hStdInput/hStdOutput/hStdError
# (we set them to NULL so the child uses the pseudoconsole's console handles).
STARTF_USESTDHANDLES = 0x00000100

# Proc thread attribute key: ProcThreadAttributeValue(22, FALSE, TRUE, FALSE).
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016

# CreatePseudoConsole flag value used by default (no special behaviour).
NO_PSEUDOCONSOLE_FLAGS = 0

# GetLastError codes the lifecycle layer needs to recognise.
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_OPERATION_ABORTED = 995
ERROR_NOT_FOUND = 1168

# WaitForSingleObject results and process status.
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
STILL_ACTIVE = 259

# OpenThread access right needed by CancelSynchronousIo.
THREAD_TERMINATE = 0x0001

# Input limits and defaults.
MAX_SHORT = 32767
DEFAULT_COLS, DEFAULT_ROWS = WINDOWS_SIZE
SYSTEM_DEFAULT_PIPE_BYTES = 0
MAX_PIPE_BYTES = 1024 * 1024
MAX_COMMAND_LINE_CHARS = 32767
ATTRIBUTE_COUNT = 1

# --------------------------------------------------------------------------- errors


class ConPtyUnavailable(RuntimeError):
    """ConPTY (or a requested ConPTY feature) is not available on this platform."""


class Win32CallError(OSError):
    """A Win32 call failed. Carries the operation name and the Windows error code."""

    def __init__(self, operation: str, error_code: int, detail: str = ""):
        if error_code:
            message = f"{operation} failed with Windows error {error_code}"
        else:
            message = f"{operation} failed"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)
        # Set after OSError.__init__, which resets winerror when given one argument.
        self.operation = operation
        self.winerror = error_code


def _win32_error(operation: str, detail: str = "") -> Win32CallError:
    """Build an error from the last error recorded by ctypes (use_last_error=True)."""
    return Win32CallError(operation, ctypes.get_last_error(), detail)


# --------------------------------------------------------------------------- structures


class COORD(ctypes.Structure):
    _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


# --------------------------------------------------------------------------- bindings

_kernel32 = None


def _set_signature(function, argtypes, restype):
    function.argtypes = argtypes
    function.restype = restype


def _optional_function(dll, name):
    """Return an exported function, or None when this Windows does not export it."""
    try:
        return getattr(dll, name)
    except AttributeError:
        return None


def _bind_required_functions(dll):
    handle = wintypes.HANDLE
    dword = wintypes.DWORD
    size_t = ctypes.c_size_t

    _set_signature(dll.CreatePipe,
                   [ctypes.POINTER(handle), ctypes.POINTER(handle), ctypes.c_void_p, dword],
                   wintypes.BOOL)
    _set_signature(dll.CloseHandle, [handle], wintypes.BOOL)
    _set_signature(dll.InitializeProcThreadAttributeList,
                   [ctypes.c_void_p, dword, dword, ctypes.POINTER(size_t)],
                   wintypes.BOOL)
    _set_signature(dll.UpdateProcThreadAttribute,
                   [ctypes.c_void_p, dword, size_t, ctypes.c_void_p, size_t,
                    ctypes.c_void_p, ctypes.c_void_p],
                   wintypes.BOOL)
    _set_signature(dll.DeleteProcThreadAttributeList, [ctypes.c_void_p], None)
    _set_signature(dll.CreateProcessW,
                   [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                    wintypes.BOOL, dword, ctypes.c_void_p, wintypes.LPCWSTR,
                    ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION)],
                   wintypes.BOOL)
    _set_signature(dll.ReadFile,
                   [handle, ctypes.c_void_p, dword, ctypes.POINTER(dword), ctypes.c_void_p],
                   wintypes.BOOL)
    _set_signature(dll.WriteFile,
                   [handle, ctypes.c_void_p, dword, ctypes.POINTER(dword), ctypes.c_void_p],
                   wintypes.BOOL)
    _set_signature(dll.WaitForSingleObject, [handle, dword], dword)
    _set_signature(dll.GetExitCodeProcess, [handle, ctypes.POINTER(dword)], wintypes.BOOL)
    _set_signature(dll.TerminateProcess, [handle, ctypes.c_uint], wintypes.BOOL)
    _set_signature(dll.CancelSynchronousIo, [handle], wintypes.BOOL)
    _set_signature(dll.OpenThread, [dword, wintypes.BOOL, dword], handle)


def _bind_optional_functions(dll):
    """Bind ConPTY exports only when present (Windows 10 1809+)."""
    create = _optional_function(dll, "CreatePseudoConsole")
    if create is not None:
        _set_signature(create,
                       [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                        ctypes.POINTER(wintypes.HANDLE)],
                       ctypes.c_long)
    close = _optional_function(dll, "ClosePseudoConsole")
    if close is not None:
        _set_signature(close, [wintypes.HANDLE], None)
    release = _optional_function(dll, "ReleasePseudoConsole")
    if release is not None:
        _set_signature(release, [wintypes.HANDLE], ctypes.c_long)


def kernel32():
    """Return kernel32.dll with explicit signatures for every function this package uses."""
    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    if sys.platform != "win32":
        raise ConPtyUnavailable(f"ConPTY requires Windows; this platform is {sys.platform}.")
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    _bind_required_functions(dll)
    _bind_optional_functions(dll)
    _kernel32 = dll
    return _kernel32


def conpty_available() -> bool:
    """True when this platform is Windows and kernel32 exports CreatePseudoConsole."""
    if sys.platform != "win32":
        return False
    return _optional_function(kernel32(), "CreatePseudoConsole") is not None


def release_pseudo_console_available() -> bool:
    """True when ConPTY is available and ReleasePseudoConsole is exported (Windows 11 24H2+)."""
    if not conpty_available():
        return False
    return _optional_function(kernel32(), "ReleasePseudoConsole") is not None


def _require_conpty() -> None:
    if conpty_available():
        return
    if sys.platform != "win32":
        raise ConPtyUnavailable(f"ConPTY requires Windows; this platform is {sys.platform}.")
    raise ConPtyUnavailable(
        "This Windows does not export CreatePseudoConsole. "
        "Windows 10 version 1809 (build 17763) or newer is required."
    )


def _require_export(name: str):
    function = _optional_function(kernel32(), name)
    if function is None:
        raise ConPtyUnavailable(f"This Windows does not export {name}.")
    return function


# --------------------------------------------------------------------------- handles


class OwnedHandle:
    """One Win32 HANDLE owned by this module. close() is idempotent."""

    def __init__(self, value: int, name: str):
        if type(value) is not int or value == 0:
            raise ValueError(f"Handle {name} needs a non-zero integer value; got {value!r}.")
        self._value = value
        self._name = name
        self._closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def value(self) -> int:
        if self._closed:
            raise ValueError(f"Handle {self._name} is closed.")
        return self._value

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        if not kernel32().CloseHandle(self._value):
            raise _win32_error(f"CloseHandle({self._name})")
        self._closed = True

    def __repr__(self) -> str:
        return f"OwnedHandle(name={self._name!r}, value={self._value:#x}, closed={self._closed})"


class PseudoConsoleHandle:
    """One HPCON. close() calls ClosePseudoConsole exactly once and is idempotent.

    On Windows builds before 11 24H2 (26100), ClosePseudoConsole waits until the
    pseudoconsole has exited and cannot be timed out; the lifecycle layer should
    call it from a helper thread while still draining the output pipe.
    release() is only available on 24H2+ and relinquishes HPCON ownership so the
    session can end once every client disconnects; close() must still be called
    afterwards to free the HPCON memory.
    """

    def __init__(self, value: int):
        if type(value) is not int or value == 0:
            raise ValueError(f"HPCON needs a non-zero integer value; got {value!r}.")
        self._value = value
        self._closed = False
        self._released = False

    @property
    def value(self) -> int:
        if self._closed:
            raise ValueError("Pseudoconsole is closed.")
        return self._value

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._closed:
            raise ValueError("Pseudoconsole is closed.")
        if self._released:
            return
        release = _optional_function(kernel32(), "ReleasePseudoConsole")
        if release is None:
            raise ConPtyUnavailable(
                "ReleasePseudoConsole is not exported by this Windows "
                "(requires Windows 11 24H2, build 26100 or newer)."
            )
        hr = release(self._value)
        if hr != 0:
            code = hr & 0xFFFFFFFF
            raise Win32CallError("ReleasePseudoConsole", code, f"HRESULT 0x{code:08X}")
        self._released = True

    def close(self) -> None:
        if self._closed:
            return
        close = _optional_function(kernel32(), "ClosePseudoConsole")
        if close is None:
            raise ConPtyUnavailable("This Windows does not export ClosePseudoConsole.")
        self._closed = True
        close(self._value)

    def __repr__(self) -> str:
        return (f"PseudoConsoleHandle(value={self._value:#x}, closed={self._closed}, "
                f"released={self._released})")


class ProcessHandle:
    """Owns the child's process handle (hProcess). hThread is closed at spawn."""

    def __init__(self, handle: OwnedHandle, pid: int):
        self._handle = handle
        self.pid = pid

    @property
    def name(self) -> str:
        return self._handle.name

    @property
    def handle_value(self) -> int:
        return self._handle.value

    @property
    def closed(self) -> bool:
        return self._handle.closed

    def close(self) -> None:
        self._handle.close()

    def wait(self, timeout_ms: int) -> bool:
        """Return True if the process exited within timeout_ms, False on timeout."""
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= INFINITE:
            raise ValueError(f"timeout_ms must be an integer from 0 to {INFINITE}.")
        result = kernel32().WaitForSingleObject(self._handle.value, timeout_ms)
        if result == WAIT_OBJECT_0:
            return True
        if result == WAIT_TIMEOUT:
            return False
        raise _win32_error("WaitForSingleObject")

    def exit_code(self) -> int | None:
        """Return the exit code, or None while the process is still running."""
        code = wintypes.DWORD(0)
        if not kernel32().GetExitCodeProcess(self._handle.value, ctypes.byref(code)):
            raise _win32_error("GetExitCodeProcess")
        if code.value == STILL_ACTIVE:
            return None
        return code.value

    def terminate(self, exit_code: int = 1) -> None:
        if type(exit_code) is not int or not 0 <= exit_code <= 0xFFFFFFFF:
            raise ValueError("exit_code must be an integer from 0 to 4294967295.")
        if not kernel32().TerminateProcess(self._handle.value, exit_code):
            raise _win32_error("TerminateProcess")

    def __repr__(self) -> str:
        return f"ProcessHandle(pid={self.pid}, handle={self._handle!r})"


# --------------------------------------------------------------------------- argument checks


def _validate_positive_short(name: str, value: int) -> None:
    if type(value) is not int or not 1 <= value <= MAX_SHORT:
        raise ValueError(f"{name} must be an integer from 1 to {MAX_SHORT}; got {value!r}.")


def build_command_line(argv) -> str:
    """Validate argv and build a CreateProcessW command line (quoted, never a shell)."""
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise ValueError("argv must be a non-empty list or tuple of strings.")
    if not argv:
        raise ValueError("argv must contain at least the program name.")
    for index, item in enumerate(argv):
        if not isinstance(item, str):
            raise ValueError(f"argv[{index}] must be a string; got {type(item).__name__}.")
        if not item:
            raise ValueError(f"argv[{index}] must not be empty.")
        if "\x00" in item:
            raise ValueError(f"argv[{index}] must not contain a NUL character.")
    command_line = subprocess.list2cmdline(list(argv))
    if len(command_line.encode("utf-16-le")) // 2 + 1 > MAX_COMMAND_LINE_CHARS:
        raise ValueError(f"Command line exceeds {MAX_COMMAND_LINE_CHARS} characters.")
    return command_line


# --------------------------------------------------------------------------- creation


def create_pipe(buffer_size: int = SYSTEM_DEFAULT_PIPE_BYTES) -> tuple[OwnedHandle, OwnedHandle]:
    """Create one anonymous, non-inheritable pipe. Returns (read end, write end)."""
    if type(buffer_size) is not int or not 0 <= buffer_size <= MAX_PIPE_BYTES:
        raise ValueError(f"buffer_size must be an integer from 0 to {MAX_PIPE_BYTES}.")
    read_handle = wintypes.HANDLE()
    write_handle = wintypes.HANDLE()
    if not kernel32().CreatePipe(ctypes.byref(read_handle), ctypes.byref(write_handle),
                                 None, buffer_size):
        raise _win32_error("CreatePipe")
    return (OwnedHandle(read_handle.value, "pipe read end"),
            OwnedHandle(write_handle.value, "pipe write end"))


def create_pseudo_console(cols: int, rows: int, input_read: OwnedHandle,
                          output_write: OwnedHandle,
                          flags: int = NO_PSEUDOCONSOLE_FLAGS) -> PseudoConsoleHandle:
    """Create a pseudoconsole attached to the given pipe ends (synchronous handles)."""
    _validate_positive_short("cols", cols)
    _validate_positive_short("rows", rows)
    if type(flags) is not int or flags < 0:
        raise ValueError(f"flags must be a non-negative integer; got {flags!r}.")
    create = _require_export("CreatePseudoConsole")
    hpc = wintypes.HANDLE()
    hr = create(COORD(cols, rows), input_read.value, output_write.value, flags,
                ctypes.byref(hpc))
    if hr != 0:
        code = hr & 0xFFFFFFFF
        raise Win32CallError("CreatePseudoConsole", code, f"HRESULT 0x{code:08X}")
    return PseudoConsoleHandle(hpc.value)


class _AttributeList:
    """Owns a PROC_THREAD_ATTRIBUTE_LIST carrying PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE."""

    def __init__(self, k32, pseudo_console_value: int):
        self._k32 = k32
        self._buffer = None
        self._pointer = None
        self._initialized = False
        self._allocate(pseudo_console_value)

    def _allocate(self, pseudo_console_value: int):
        size = ctypes.c_size_t(0)
        # The first call is expected to fail and report the required byte size.
        self._k32.InitializeProcThreadAttributeList(None, ATTRIBUTE_COUNT, 0,
                                                    ctypes.byref(size))
        size_error = ctypes.get_last_error()
        if size.value == 0:
            raise Win32CallError("InitializeProcThreadAttributeList", size_error,
                                 "size query returned 0 bytes")

        element_size = ctypes.sizeof(ctypes.c_size_t)
        element_count = (size.value + element_size - 1) // element_size
        # A c_size_t array gives pointer alignment for the opaque attribute list.
        self._buffer = (ctypes.c_size_t * element_count)()
        pointer = ctypes.cast(self._buffer, ctypes.c_void_p)

        if not self._k32.InitializeProcThreadAttributeList(pointer, ATTRIBUTE_COUNT, 0,
                                                           ctypes.byref(size)):
            raise _win32_error("InitializeProcThreadAttributeList")
        self._initialized = True
        self._pointer = pointer

        updated = self._k32.UpdateProcThreadAttribute(
            pointer, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
            ctypes.c_void_p(pseudo_console_value), ctypes.sizeof(wintypes.HANDLE),
            None, None)
        if not updated:
            error = _win32_error("UpdateProcThreadAttribute")
            self.close()
            raise error

    @property
    def pointer(self):
        if self._pointer is None:
            raise ValueError("Attribute list is closed.")
        return self._pointer

    def close(self) -> None:
        if self._initialized:
            self._k32.DeleteProcThreadAttributeList(self._pointer)
            self._initialized = False
        self._pointer = None
        self._buffer = None


def spawn_attached_process(command_line: str,
                           pseudo_console: PseudoConsoleHandle) -> ProcessHandle:
    """CreateProcessW attached to pseudo_console; returns the process handle (hThread closed)."""
    if not isinstance(command_line, str) or not command_line:
        raise ValueError("command_line must be a non-empty string.")
    if "\x00" in command_line:
        raise ValueError("command_line must not contain a NUL character.")
    if len(command_line.encode("utf-16-le")) // 2 + 1 > MAX_COMMAND_LINE_CHARS:
        raise ValueError(f"command_line exceeds {MAX_COMMAND_LINE_CHARS} characters.")
    if pseudo_console.closed:
        raise ValueError("pseudo_console is closed.")

    k32 = kernel32()
    attribute_list = _AttributeList(k32, pseudo_console.value)
    try:
        return _create_process_attached(k32, command_line, attribute_list.pointer)
    finally:
        attribute_list.close()


def _create_process_attached(k32, command_line: str, attribute_pointer) -> ProcessHandle:
    startup_info = STARTUPINFOEXW()
    startup_info.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
    # STARTF_USESTDHANDLES with NULL handles: the child's standard handles come
    # from the pseudoconsole console instead of being copied from this process.
    startup_info.StartupInfo.dwFlags = STARTF_USESTDHANDLES
    startup_info.StartupInfo.hStdInput = None
    startup_info.StartupInfo.hStdOutput = None
    startup_info.StartupInfo.hStdError = None
    startup_info.lpAttributeList = attribute_pointer

    command_buffer = ctypes.create_unicode_buffer(command_line)
    process_info = PROCESS_INFORMATION()
    created = k32.CreateProcessW(
        None, command_buffer, None, None, False, EXTENDED_STARTUPINFO_PRESENT,
        None, None, ctypes.byref(startup_info), ctypes.byref(process_info))
    if not created:
        raise _win32_error("CreateProcessW")

    if not k32.CloseHandle(process_info.hThread):
        thread_error = _win32_error("CloseHandle(thread handle)")
        k32.CloseHandle(process_info.hProcess)
        raise thread_error
    return ProcessHandle(OwnedHandle(process_info.hProcess, "process"),
                         process_info.dwProcessId)


@dataclass(frozen=True)
class ConPtyProcess:
    """Resource bundle returned by open_conpty_process().

    Ownership (all four are owned by the caller through this bundle):
      pseudo_console — HPCON. close_pseudo_console() calls ClosePseudoConsole once
                       (idempotent; may block on builds before Windows 11 24H2).
                       release() (24H2+) lets the session end when all clients exit.
      input_write    — our end of the pseudoconsole input pipe. Write child input here.
      output_read    — our end of the pseudoconsole output pipe. Read child output here.
                       A FALSE ReadFile with ERROR_BROKEN_PIPE (109) or ERROR_NO_DATA (232),
                       or a 0-byte read, means end of output.
      process        — the spawned child (hProcess only; hThread was closed at spawn).

    The bundle does not order teardown; the lifecycle layer decides that.
    close_all() is for cleanup and tests: it closes pseudo_console, input_write,
    output_read and process in that order and reports every failure.
    """

    pseudo_console: PseudoConsoleHandle
    input_write: OwnedHandle
    output_read: OwnedHandle
    process: ProcessHandle

    def close_pseudo_console(self) -> None:
        self.pseudo_console.close()

    def close_input(self) -> None:
        self.input_write.close()

    def close_output(self) -> None:
        self.output_read.close()

    def close_process(self) -> None:
        self.process.close()

    def close_all(self) -> None:
        failures = []
        closers = (
            ("pseudo_console", self.close_pseudo_console),
            ("input_write", self.close_input),
            ("output_read", self.close_output),
            ("process", self.close_process),
        )
        for name, closer in closers:
            try:
                closer()
            except Exception as error:
                failures.append(f"{name}: {type(error).__name__}: {error}")
        if failures:
            raise Win32CallError("close_all", 0, "; ".join(failures))


def open_conpty_process(argv, *, cols: int = DEFAULT_COLS, rows: int = DEFAULT_ROWS,
                        flags: int = NO_PSEUDOCONSOLE_FLAGS) -> ConPtyProcess:
    """Create pipes + pseudoconsole + child process, cleaning up on any failure."""
    command_line = build_command_line(argv)
    _validate_positive_short("cols", cols)
    _validate_positive_short("rows", rows)
    _require_conpty()

    cleanup_targets = []
    pseudo_console = None
    try:
        input_read, input_write = create_pipe()
        cleanup_targets.extend([input_read, input_write])
        output_read, output_write = create_pipe()
        cleanup_targets.extend([output_read, output_write])

        pseudo_console = create_pseudo_console(cols, rows, input_read, output_write, flags)
        process = spawn_attached_process(command_line, pseudo_console)
        cleanup_targets.append(process)

        # The pseudoconsole holds its own duplicates of these two ends; our copies
        # must be closed after CreateProcessW or the output pipe never breaks.
        for creation_end in (input_read, output_write):
            creation_end.close()
            cleanup_targets.remove(creation_end)
    except BaseException as error:
        cleanup_failures = _cleanup_after_failed_open(pseudo_console, cleanup_targets)
        if cleanup_failures:
            raise Win32CallError("open_conpty_process cleanup", 0,
                                 "; ".join(cleanup_failures)) from error
        raise

    return ConPtyProcess(pseudo_console=pseudo_console, input_write=input_write,
                         output_read=output_read, process=process)


def _cleanup_after_failed_open(pseudo_console, cleanup_targets) -> list[str]:
    """Close everything acquired so far; return human-readable failures, if any."""
    failures = []
    if pseudo_console is not None:
        try:
            pseudo_console.close()
        except Exception as error:
            failures.append(f"pseudo_console: {type(error).__name__}: {error}")
    for target in cleanup_targets:
        try:
            target.close()
        except Exception as error:
            name = getattr(target, "name", type(target).__name__)
            failures.append(f"{name}: {type(error).__name__}: {error}")
    return failures
