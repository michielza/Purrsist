"""Platform boundary for native OpenSSH terminal implementations."""

import sys
from typing import Protocol

from .errors import BackendUnavailable


class Terminal(Protocol):
    """One reader and one writer may run concurrently. Honor all deadlines.

    Opening a terminal does not imply login succeeded. The backend owns
    process reaping, including after exit while output remains buffered.
    """

    def write(self, data: bytes, timeout_ms: int) -> int:
        """Return accepted byte count, including short writes. Never replay input."""
        ...

    def read(self, timeout_ms: int, max_bytes: int) -> bytes:
        """Return 1 through max_bytes bytes, buffering excess for the next call.

        Handle transient wakeups internally. Never return empty bytes.
        Raise TimeoutError on expiry. Deliver final bytes before raising
        EOFError on a subsequent call.
        """
        ...

    def close(self, timeout_ms: int) -> None:
        """Interrupt concurrent I/O and release handles within the budget.

        Repeated calls are safe. Raise TimeoutError if recovery is needed.
        """
        ...


def open_terminal(host: str, timeout_ms: int) -> Terminal:
    """Release any partially allocated resources before raising on failure."""
    if sys.platform == "win32":
        from .windows_terminal import open_windows_terminal

        return open_windows_terminal(host, timeout_ms)
    if sys.platform in ("linux", "darwin"):
        from .posix_terminal import open_posix_terminal

        return open_posix_terminal(host, timeout_ms)
    raise BackendUnavailable(f"Unsupported terminal platform: {sys.platform}")
