"""Windows terminal lifetime, independent of the native handle bindings."""

from dataclasses import dataclass
from threading import Condition, Event, Lock, Thread, TIMEOUT_MAX
from time import monotonic
from typing import Protocol

from .config import MS_PER_SECOND, READ_BYTES

WATCH_INTERVAL_MS = 50
GRACEFUL_CLOSE_FRACTION = 0.5


class ConsoleIO(Protocol):
    """One spawned child. The native adapter owns and validates all handles."""

    natural_eof: bool  # True only after successful pseudoconsole ownership release.

    def read_pipe(self, size: int) -> bytes:
        """Blocking read. Raise EOFError after delivering the last bytes."""
        ...

    def write_pipe(self, data: bytes) -> int:
        """One synchronous write, never replayed."""
        ...

    def cancel_io(self, thread: Thread) -> None:
        """Best effort. Target only this worker's live I/O, never a recycled ID."""
        ...

    def wait_exit(self, timeout_ms: int) -> bool:
        """Return True once the child exits. Keep the process handle valid."""
        ...

    def terminate_child(self) -> None:
        """Stop only the owned child. Tolerate concurrent natural exit."""
        ...

    def close_console(self) -> None:
        """Consume the console handle once. May block while the pipe drains."""
        ...

    def release_handles(self) -> None:
        """Close remaining handles. A retry must skip previously freed handles."""
        ...


def remaining(deadline):
    return max(0.0, deadline - monotonic())


@dataclass
class WriteAttempt:
    count: int | None = None
    failure: Exception | None = None
    abandoned: bool = False


class ConPtyTerminal:
    """One pipe reader, one child watcher, and at most one live write."""

    def __init__(self, io: ConsoleIO):
        self._io = io
        self._changed = Condition()
        self._closing = Event()
        self._closed = False
        self._close_lock = Lock()
        self._chunk = b""
        self._eof = False
        self._failure = ""
        self._reader = Thread(target=self._drain, name="conpty-reader", daemon=True)
        self._watcher = Thread(target=self._watch, name="conpty-watcher", daemon=True)
        self._writer: Thread | None = None
        self._writing = False
        self._console_worker: Thread | None = None
        self._console_failure = ""
        self._child_exited = Event()

    def start(self):
        """Call once. The factory must close this object if startup fails."""
        self._reader.start()
        self._watcher.start()

    def _fail(self, operation, error):
        with self._changed:
            self._failure = f"{operation} failed ({type(error).__name__})."
            self._changed.notify_all()

    def _drain(self):
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: not self._chunk or self._closing.is_set())
                chunk = self._io.read_pipe(READ_BYTES)
                if not isinstance(chunk, bytes) or not 0 < len(chunk) <= READ_BYTES:
                    raise OSError("Invalid console pipe read size.")
                with self._changed:
                    # Explicit shutdown still drains the pipe so console close can finish.
                    if not self._closing.is_set():
                        self._chunk = chunk
                        self._changed.notify_all()
        except EOFError:
            with self._changed:
                self._eof = True
                self._changed.notify_all()
        except Exception as error:
            self._fail("Console read", error)

    def _watch(self):
        try:
            while not self._io.wait_exit(WATCH_INTERVAL_MS):
                if self._closing.is_set():
                    return
            self._child_exited.set()
            if not self._io.natural_eof:
                self._begin_console_close()
        except Exception as error:
            self._fail("Process watch", error)

    def read(self, timeout_ms: int, max_bytes: int) -> bytes:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer.")
        deadline = self._deadline(timeout_ms)
        with self._changed:
            while not self._chunk:
                if self._closing.is_set() or self._eof:
                    raise EOFError
                if self._failure:
                    raise OSError(self._failure)
                if not self._changed.wait(remaining(deadline)):
                    raise TimeoutError("Console read timed out.")
            chunk = self._chunk[:max_bytes]
            self._chunk = self._chunk[max_bytes:]
            self._changed.notify_all()
            return chunk

    @staticmethod
    def _deadline(timeout_ms):
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ValueError("timeout_ms must be a positive integer.")
        if timeout_ms > TIMEOUT_MAX * MS_PER_SECOND:
            raise ValueError("Timeout exceeds the platform limit.")
        return monotonic() + timeout_ms / MS_PER_SECOND

    def _write_once(self, attempt, data):
        count = None
        failure = None
        try:
            with self._changed:
                if attempt.abandoned or self._closing.is_set():
                    return
            count = self._io.write_pipe(data)
            if type(count) is not int or not 0 <= count <= len(data):
                raise OSError("Invalid console write count.")
        except Exception as error:
            failure = error
        finally:
            with self._changed:
                attempt.count = count
                attempt.failure = failure
                self._writing = False
                self._changed.notify_all()

    def _start_write(self, attempt, data):
        if self._closing.is_set() or self._child_exited.is_set() or self._eof:
            raise EOFError("Console is no longer writable.")
        if self._failure:
            raise OSError(self._failure)
        if self._writing:
            raise OSError("Previous console write still in flight.")
        worker = Thread(target=self._write_once, args=(attempt, data),
                        name="conpty-writer", daemon=True)
        worker.start()
        self._writer = worker
        self._writing = True
        return worker

    def write(self, data: bytes, timeout_ms: int) -> int:
        deadline = self._deadline(timeout_ms)
        if not isinstance(data, bytes) or not data:
            raise ValueError("Expected nonempty bytes.")
        attempt = WriteAttempt()
        with self._changed:
            worker = self._start_write(attempt, data)
            self._changed.wait_for(
                lambda: attempt.count is not None or attempt.failure or self._closing.is_set(),
                remaining(deadline),
            )
            if attempt.failure:
                raise OSError("Console write failed.") from attempt.failure
            if attempt.count is not None:
                return attempt.count
            attempt.abandoned = True
        if self._closing.is_set():
            raise OSError("Console closed during write. Delivery unknown.")
        self._cancel(worker)
        raise TimeoutError("Console write timed out. Delivery unknown.")

    def _cancel(self, worker):
        if worker and worker.is_alive():
            try:
                self._io.cancel_io(worker)
            except OSError:
                # Cancellation is advisory. The live worker still blocks another write.
                pass

    def _begin_console_close(self):
        with self._changed:
            if self._console_worker is not None:
                return
            worker = Thread(target=self._close_console, name="conpty-close", daemon=True)
            worker.start()
            self._console_worker = worker

    def _close_console(self):
        try:
            self._io.close_console()
        except Exception as error:
            self._console_failure = type(error).__name__
            self._fail("Console close", error)

    def _stop_child(self, deadline):
        if self._child_exited.is_set():
            return
        grace_ms = int(remaining(deadline) * GRACEFUL_CLOSE_FRACTION * MS_PER_SECOND)
        if not self._io.wait_exit(grace_ms):
            self._io.terminate_child()
            if not self._io.wait_exit(int(remaining(deadline) * MS_PER_SECOND)):
                raise TimeoutError("Console child did not exit.")
        self._child_exited.set()

    @staticmethod
    def _join(worker, deadline):
        if worker and worker.is_alive():
            worker.join(remaining(deadline))
            if worker.is_alive():
                raise TimeoutError(f"{worker.name} did not stop.")

    def close(self, timeout_ms: int) -> None:
        deadline = self._deadline(timeout_ms)
        if not self._close_lock.acquire(timeout=remaining(deadline)):
            raise TimeoutError("Another close is still running.")
        try:
            if not self._closed:
                self._shutdown(deadline)
        finally:
            self._close_lock.release()

    def _shutdown(self, deadline):
        with self._changed:
            self._closing.set()
            self._chunk = b""
            self._changed.notify_all()
        self._cancel(self._writer)
        self._begin_console_close()
        self._stop_child(deadline)
        self._join(self._watcher, deadline)
        self._join(self._console_worker, deadline)
        if self._console_failure:
            raise OSError(f"Console close failed ({self._console_failure}).")
        self._cancel(self._reader)
        self._join(self._reader, deadline)
        self._join(self._writer, deadline)
        self._io.release_handles()
        self._closed = True
