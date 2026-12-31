"""One terminal and its reader. Never hold the state lock during backend I/O."""

import sys
from copy import deepcopy
from enum import Enum
from threading import Condition, Event, Lock, Thread
from time import monotonic

from .config import DEFAULT_TIMEOUT_MS, Limits, MS_PER_SECOND, POSIX_SIZE, READ_BYTES, READER_POLL_MS, WINDOWS_SIZE
from .errors import SessionError
from .output import OutputBuffer
from .render import TerminalView, validate_mode
from .terminal import Terminal


class State(str, Enum):
    OPEN = "open"
    EOF = "eof"
    READ_FAILED = "read_failed"
    CLOSING = "closing"
    CLOSE_FAILED = "close_failed"
    CLOSED = "closed"


class Session:
    def __init__(self, key: str, host: str, limits: Limits):
        self.key = key
        self.host = host
        self._handle: Terminal
        self._limits = limits
        self._state = State.OPEN
        self._changed = Condition()
        self._read_owner: Event | None = None
        self._rendering = False
        self._writing = Lock()
        self._output = OutputBuffer(limits.buffer_bytes)
        size = WINDOWS_SIZE if sys.platform == "win32" else POSIX_SIZE
        self._view = TerminalView(*size)
        self._read_error = ""
        self._close_error = ""
        self._reader = Thread(target=self._pump, name=f"read-{key}", daemon=True)
        self._cleanup_running = False

    def attach(self, handle: Terminal):
        self._handle = handle

    def start(self):
        self._reader.start()

    def describe(self) -> dict:
        with self._changed:
            return {"session_id": self.key, "host": self.host, "state": self._state.value}

    def _pump(self):
        while True:
            with self._changed:
                if self._state != State.OPEN:
                    return
            try:
                chunk = self._handle.read(READER_POLL_MS, READ_BYTES)
            except TimeoutError:
                continue
            except EOFError:
                self._finish_reader()
                return
            except Exception as error:
                self._finish_reader(type(error).__name__)
                return

            if not isinstance(chunk, bytes) or not chunk:
                self._finish_reader("expected nonempty bytes")
                return
            if len(chunk) > READ_BYTES:
                self._finish_reader(f"chunk exceeds {READ_BYTES} bytes")
                return
            with self._changed:
                self._output.append(chunk)
                self._changed.notify_all()

    def _finish_reader(self, failure=""):
        with self._changed:
            if self._state == State.OPEN:
                self._read_error = failure
                self._state = State.READ_FAILED if failure else State.EOF
            self._changed.notify_all()

    def wake_reader(self):
        with self._changed:
            self._changed.notify_all()

    def read(self, timeout_ms: int, cancel: Event | None, mode="raw") -> dict:
        validate_mode(mode)
        owner = cancel if cancel is not None else Event()
        deadline = monotonic() + timeout_ms / MS_PER_SECOND
        with self._changed:
            if self._read_owner is not None and not self._read_owner.is_set():
                raise SessionError(f"Session {self.key} already has a pending read.")
            self._read_owner = owner

        try:
            with self._changed:
                result = self._wait_for_output(timeout_ms, deadline, owner)
                if result["status"] not in ("data", "overflow"):
                    return result
                self._rendering = True
            return self._render_frame(result, mode)
        finally:
            with self._changed:
                # A retry may already own the slot when a cancelled read wakes.
                if self._read_owner is owner:
                    self._read_owner = None

    def _render_frame(self, result, mode):
        # Only snapshots and the next read need to wait for this frame.
        try:
            return self._view.format(result, mode)
        finally:
            with self._changed:
                self._rendering = False
                self._changed.notify_all()

    def _wait_for_output(self, timeout_ms, deadline, cancel):
        while True:
            if cancel.is_set():
                raise SessionError(f"Read cancelled for {self.key}.")
            if self._state not in (State.OPEN, State.EOF, State.READ_FAILED):
                raise SessionError(f"Cannot read {self.key} in state {self._state.value}.")
            if not self._rendering:
                result = self._output.take(self._state == State.EOF)
                if result is not None:
                    return result
                if self._read_error:
                    raise SessionError(f"Read failed for {self.key}: {self._read_error}.")
            remaining = deadline - monotonic()
            if remaining <= 0:
                return {"status": "timeout", "timeout_ms": timeout_ms}
            self._changed.wait(min(remaining, READER_POLL_MS / MS_PER_SECOND))

    def _snapshot_ready(self):
        return not self._rendering or self._state in (State.CLOSING, State.CLOSED, State.CLOSE_FAILED)

    def screen(self) -> dict:
        with self._changed:
            if not self._changed.wait_for(self._snapshot_ready, DEFAULT_TIMEOUT_MS / MS_PER_SECOND):
                raise SessionError(f"Screen update timed out for {self.key}.")
            if self._state not in (State.OPEN, State.EOF, State.READ_FAILED):
                raise SessionError(f"Cannot inspect {self.key} in state {self._state.value}.")
            view = deepcopy(self._view)
            text, dropped = self._output.preview(self._state == State.EOF)
            state = self._state.value

        # Replay only the unread tail on a private copy, outside the session lock.
        if dropped:
            view.reset()
        view.feed(text)
        result = {"state": state, **view.snapshot()}
        if dropped:
            result["dropped_bytes"] = dropped
        return result

    def write(self, data: bytes, timeout_ms: int) -> dict:
        if not self._writing.acquire(blocking=False):
            raise SessionError(f"Session {self.key} already has a pending write.")
        try:
            with self._changed:
                if self._state != State.OPEN:
                    raise SessionError(f"Cannot write to {self.key} in state {self._state.value}.")
            return self._send(data, timeout_ms)
        finally:
            self._writing.release()

    def _send(self, data, timeout_ms):
        try:
            written = self._handle.write(data, timeout_ms)
        except Exception as error:
            reason = type(error).__name__
            if isinstance(error, TimeoutError):
                reason = f"timeout after {timeout_ms} ms"
            raise SessionError(
                f"Write failed for {self.key} ({reason}). "
                "Delivery unknown. Check output before retrying."
            ) from error

        if type(written) is not int or not 0 <= written <= len(data):
            raise SessionError(f"Invalid write count for {self.key}. Delivery unknown.")
        if written != len(data):
            raise SessionError(
                f"Session {self.key} accepted {written} of {len(data)} bytes. "
                "Input was not replayed."
            )
        return {"bytes_written": written}

    def begin_close(self):
        with self._changed:
            if self._cleanup_running or self._state == State.CLOSED:
                return
            self._state = State.CLOSING
            self._changed.notify_all()
            self._cleanup_running = True
            try:
                Thread(target=self._cleanup, name=f"close-{self.key}", daemon=True).start()
            except RuntimeError as error:
                self._cleanup_running = False
                self._state = State.CLOSE_FAILED
                raise SessionError(f"Cannot start cleanup for {self.key}.") from error

    def _cleanup(self):
        failure = ""
        try:
            self._handle.close(self._limits.close_ms)
            # Callers have their own deadline. Even a late backend return
            # must allow the interrupted reader and writer to unwind.
            deadline = monotonic() + self._limits.close_ms / MS_PER_SECOND
            if self._reader.is_alive():
                self._reader.join(max(0, deadline - monotonic()))
            if self._reader.is_alive():
                failure = "reader did not stop"
            elif self._writing.acquire(timeout=max(0, deadline - monotonic())):
                self._writing.release()
            else:
                failure = "writer did not stop"
        except Exception as error:
            failure = type(error).__name__

        with self._changed:
            self._close_error = failure
            self._state = State.CLOSE_FAILED if failure else State.CLOSED
            self._cleanup_running = False
            self._changed.notify_all()

    def wait_closed(self, deadline: float):
        with self._changed:
            remaining = max(0, deadline - monotonic())
            if not self._changed.wait_for(lambda: not self._cleanup_running, remaining):
                self._state = State.CLOSE_FAILED
                raise SessionError(f"Cleanup timed out for {self.key}. Retry close.")
            if self._state != State.CLOSED:
                raise SessionError(f"Cleanup failed for {self.key}: {self._close_error}.")
