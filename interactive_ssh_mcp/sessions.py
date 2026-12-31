"""Bounded registry. Reserve capacity before starting a terminal."""

from threading import Lock
from time import monotonic
from uuid import uuid4

from . import terminal
from .config import Limits, MS_PER_SECOND
from .errors import BackendUnavailable, InvalidParams, SessionError
from .session import Session


class SessionManager:
    def __init__(self, limits=Limits()):
        self.limits = limits
        self._sessions: dict[str, Session] = {}
        self._lock = Lock()
        self._opening = 0
        self._stopping = False

    def _reserve(self):
        with self._lock:
            if self._stopping:
                raise SessionError("Server is shutting down.")
            if len(self._sessions) + self._opening >= self.limits.sessions:
                raise SessionError(f"Session limit reached ({self.limits.sessions}).")
            self._opening += 1

    def open(self, host: str, timeout_ms: int, cancel=None) -> dict:
        key = uuid4().hex
        self._reserve()
        try:
            session = Session(key, host, self.limits)
            session.attach(self._acquire(host, timeout_ms))
            self._register(session, cancel)
            return {"session_id": key, "host": host}
        finally:
            with self._lock:
                self._opening -= 1

    @staticmethod
    def _acquire(host, timeout_ms):
        try:
            return terminal.open_terminal(host, timeout_ms)
        except BackendUnavailable as error:
            raise SessionError(f"Cannot open {host}: {error}") from error
        except TimeoutError as error:
            raise SessionError(f"Opening {host} timed out after {timeout_ms} ms.") from error
        except Exception as error:
            raise SessionError(f"Cannot open {host}: {type(error).__name__}.") from error

    def _register(self, session, cancel):
        try:
            with self._lock:
                if self._stopping or (cancel is not None and cancel.is_set()):
                    raise SessionError(f"Opening {session.host} cancelled.")
                session.start()
                self._sessions[session.key] = session
        except Exception as error:
            # Keep a failed cleanup reachable for an explicit retry.
            try:
                session.begin_close()
                session.wait_closed(self._close_deadline())
            except SessionError as cleanup:
                with self._lock:
                    self._sessions[session.key] = session
                raise SessionError(f"Cannot start {session.host}. {cleanup}") from error
            if isinstance(error, SessionError):
                raise
            raise SessionError(f"Cannot start reader for {session.host}.") from error

    def list_sessions(self) -> list:
        with self._lock:
            sessions = list(self._sessions.values())
        return [session.describe() for session in sessions]

    def _lookup(self, key: str) -> Session:
        with self._lock:
            session = self._sessions.get(key)
        if session is None:
            raise SessionError(f"Unknown session {key}.")
        return session

    def wake_reader(self, session_id):
        with self._lock:
            session = self._sessions.get(session_id)
        if session is not None:
            session.wake_reader()

    def screen(self, session_id: str) -> dict:
        return self._lookup(session_id).screen()

    def read(self, session_id: str, timeout_ms: int, cancel=None, mode="raw") -> dict:
        return self._lookup(session_id).read(timeout_ms, cancel, mode)

    def write(self, session_id: str, text: str, timeout_ms: int) -> dict:
        data = text.encode("utf-8")
        if len(data) > self.limits.write_bytes:
            raise InvalidParams(f"Write exceeds {self.limits.write_bytes} UTF-8 bytes.")
        return self._lookup(session_id).write(data, timeout_ms)

    def _close_deadline(self):
        return monotonic() + self.limits.close_ms / MS_PER_SECOND

    def _finish_close(self, session, deadline):
        session.wait_closed(deadline)
        with self._lock:
            self._sessions.pop(session.key, None)

    def close(self, session_id: str) -> dict:
        session = self._lookup(session_id)
        deadline = self._close_deadline()
        session.begin_close()
        self._finish_close(session, deadline)
        return {"closed": session_id}

    def close_all(self) -> list[str]:
        with self._lock:
            self._stopping = True
            sessions = list(self._sessions.values())
        failures = []
        closing = []
        deadline = self._close_deadline()
        for session in sessions:
            try:
                session.begin_close()
                closing.append(session)
            except SessionError as error:
                failures.append(str(error))
        for session in closing:
            try:
                self._finish_close(session, deadline)
            except SessionError as error:
                failures.append(str(error))
        return failures
