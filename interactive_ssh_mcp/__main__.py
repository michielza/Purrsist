"""MCP stdio transport. One input loop, bounded workers, serialized output."""

import argparse
import json
import os
import sys
from dataclasses import dataclass
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic

from .config import Limits, MS_PER_SECOND, READER_POLL_MS
from .rpc import INVALID_REQUEST, SERVER_BUSY, error_response, parse, respond
from .sessions import SessionManager

# Reserve a separate set of slots for close so stalled I/O cannot exhaust them.
IO_PER_SESSION = 4  # open, read, write, screen
LINE_END_BYTES = len(b"\r\n")
END_OF_INPUT = object()


def frames(stream, limit):
    """Drain each oversized line without accumulating it in memory."""
    size = limit + LINE_END_BYTES
    while True:
        line = stream.readline(size)
        if not line:
            return
        body = line.removesuffix(b"\n").removesuffix(b"\r")
        if len(body) <= limit:
            yield body
            continue
        while line and not line.endswith(b"\n"):
            line = stream.readline(size)
        yield None


def read_stdin(inbox, limit):
    # Use a private buffer. A client can abandon stdout with this thread
    # still reading, and interpreter shutdown needs sys.stdin's own lock.
    try:
        with open(sys.stdin.fileno(), "rb", closefd=False) as stream:
            for line in frames(stream, limit):
                inbox.put(line)
    except Exception as error:
        inbox.put(error)
    else:
        inbox.put(END_OF_INPUT)


def stdin_frames(limit, broken):
    # One queued frame limits read-ahead while the dispatcher is busy.
    inbox = Queue(maxsize=1)
    reader = Thread(target=read_stdin, args=(inbox, limit), name="mcp-stdin", daemon=True)
    reader.start()
    while not broken.is_set():
        try:
            item = inbox.get(timeout=READER_POLL_MS / MS_PER_SECOND)
        except Empty:
            continue
        if item is END_OF_INPUT:
            return
        if isinstance(item, Exception):
            raise item
        yield item


def write_stdout(line):
    # Avoid a second buffered flush at interpreter exit after a pipe failure.
    remaining = memoryview(line.encode("utf-8"))
    while remaining:
        written = os.write(sys.stdout.fileno(), remaining)
        if not written:
            raise BrokenPipeError("No progress writing MCP response.")
        remaining = remaining[written:]


@dataclass
class Pending:
    worker: Thread
    cancel: Event
    name: str
    session_id: str | None


class Dispatcher:
    def __init__(self, sessions, output=None):
        self.sessions = sessions
        self.output = output
        self._output_lock = Lock()
        self._lock = Lock()
        self._pending = {}
        self._sending = None
        self._broken = Event()
        self.output_failed = False

    def send(self, response, *, from_worker=False):
        with self._output_lock:
            if self._broken.is_set():
                return
            if from_worker:
                # Release the operation before the client can see its reply.
                # Only one writer can be here. Shutdown must still join it.
                with self._lock:
                    self._sending = self._pending.pop(response["id"])
            try:
                line = json.dumps(response) + "\n"
                if self.output is None:
                    write_stdout(line)
                else:
                    self.output.write(line)
                    self.output.flush()
            except (OSError, ValueError):
                self.output_failed = True
                self._broken.set()
                raise
            finally:
                if from_worker:
                    with self._lock:
                        self._sending = None

    def accept(self, line):
        if self._broken.is_set():
            raise BrokenPipeError("MCP output stream is unavailable.")
        if line is None:
            self.send(error_response(None, INVALID_REQUEST, "Request exceeds byte limit."))
            return
        request, error = parse(line)
        if error:
            self.send(error)
            return
        if "id" not in request:
            self._notify(request)
            return
        self._dispatch(request)

    def _notify(self, request):
        params = request.get("params")
        if request["method"] != "notifications/cancelled" or not isinstance(params, dict):
            return
        key = params.get("requestId")
        if type(key) not in (str, int):
            return
        with self._lock:
            task = self._pending.get(key)
            if task is None or task.name not in ("ssh_read", "ssh_open"):
                return
            task.cancel.set()
        if task.name == "ssh_read" and task.session_id:
            self.sessions.wake_reader(task.session_id)

    def _dispatch(self, request):
        params = request.get("params")
        name = None
        if request["method"] == "tools/call" and isinstance(params, dict):
            name = params.get("name")
        with self._lock:
            duplicate = request["id"] in self._pending
        if duplicate:
            self.send(error_response(request["id"], INVALID_REQUEST, "Duplicate pending id."))
        elif name in ("ssh_open", "ssh_read", "ssh_write", "ssh_close", "ssh_screen"):
            self._start(request, name)
        else:
            self.send(respond(self.sessions, request))

    def _admit(self, key, task):
        """Only one outstanding operation of each kind per session."""
        closing = task.name == "ssh_close"
        limit = self.sessions.limits.sessions
        if not closing:
            limit *= IO_PER_SESSION

        with self._lock:
            busy = 0
            for pending in self._pending.values():
                same_session = task.session_id and pending.session_id == task.session_id
                # A cancelled read still counts toward the worker limit until exit.
                retiring = pending.name == "ssh_read" and pending.cancel.is_set()
                if same_session and pending.name == task.name and not retiring:
                    return f"Session already has a pending {task.name}."
                pending_close = pending.name == "ssh_close"
                if pending_close == closing:
                    busy += 1
            if busy >= limit:
                return "Too many pending operations."
            self._pending[key] = task
        return None

    def _start(self, request, name):
        key = request["id"]
        cancel = Event()
        worker = Thread(target=self._run, args=(request, cancel), daemon=True)
        arguments = request["params"].get("arguments", {})
        session_id = arguments.get("session_id") if isinstance(arguments, dict) else None
        if not isinstance(session_id, str):
            session_id = None
        task = Pending(worker, cancel, name, session_id)
        error = self._admit(key, task)
        if error:
            self.send(error_response(key, SERVER_BUSY, error))
            return
        try:
            worker.start()
        except RuntimeError:
            with self._lock:
                del self._pending[key]
            self.send(error_response(key, SERVER_BUSY, "Cannot start request worker."))

    def _run(self, request, cancel):
        try:
            response = respond(self.sessions, request, cancel)
            # A late cancellation must not hide a successful open or consumed data.
            result = response.get("result", {})
            if cancel.is_set() and result.get("isError"):
                return
            self.send(response, from_worker=True)
        except (OSError, ValueError):
            # The CLI observes the broken pipe and runs shutdown itself.
            if self.output is not None:
                print("MCP output stream failed.", file=sys.stderr)
                for failure in self.sessions.close_all():
                    print(failure, file=sys.stderr)
        finally:
            with self._lock:
                # Cancelled or failed before sending. The ID may already be reused.
                task = self._pending.get(request["id"])
                if task is not None and task.cancel is cancel:
                    del self._pending[request["id"]]

    def shutdown(self):
        deadline = monotonic() + self.sessions.limits.close_ms / MS_PER_SECOND
        for failure in self.sessions.close_all():
            print(failure, file=sys.stderr)
        with self._lock:
            pending = list(self._pending.values())
            if self._sending is not None:
                pending.append(self._sending)
        for task in pending:
            task.worker.join(max(0, deadline - monotonic()))
            if task.worker.is_alive():
                print(f"Shutdown timeout during {task.name}.", file=sys.stderr)
        self._broken.set()


def serve(sessions, input_stream, output_stream):
    dispatcher = Dispatcher(sessions, output_stream)
    try:
        for line in frames(input_stream, sessions.limits.request_bytes):
            dispatcher.accept(line)
    finally:
        dispatcher.shutdown()


def run_stdio(sessions):
    dispatcher = Dispatcher(sessions)
    try:
        for line in stdin_frames(sessions.limits.request_bytes, dispatcher._broken):
            dispatcher.accept(line)
    except (OSError, ValueError):
        if not dispatcher.output_failed:
            print("MCP input stream failed.", file=sys.stderr)
            return 1
    finally:
        dispatcher.shutdown()
    if dispatcher.output_failed:
        print("MCP output stream failed.", file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Interactive SSH MCP server over stdio.")
    defaults = Limits()
    parser.add_argument("--sessions", type=int, default=defaults.sessions)
    parser.add_argument("--request-bytes", type=int, default=defaults.request_bytes)
    parser.add_argument("--write-bytes", type=int, default=defaults.write_bytes)
    parser.add_argument("--buffer-bytes", type=int, default=defaults.buffer_bytes)
    parser.add_argument("--close-ms", type=int, default=defaults.close_ms)
    options = parser.parse_args()
    try:
        limits = Limits(**vars(options))
    except ValueError as error:
        parser.error(str(error))
    return run_stdio(SessionManager(limits))


if __name__ == "__main__":
    sys.exit(main())
