"""Resource budgets shared by the transport and terminal layer."""

from dataclasses import dataclass, fields
from sys import maxsize
from threading import TIMEOUT_MAX

MS_PER_SECOND = 1000
KIB = 1024
MIB = KIB * KIB
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 120000
READ_BYTES = 16 * KIB
READER_POLL_MS = 250
WINDOWS_SIZE = (120, 30)
POSIX_SIZE = (80, 24)


@dataclass(frozen=True)
class Limits:
    sessions: int = 16
    request_bytes: int = MIB
    write_bytes: int = 256 * KIB
    buffer_bytes: int = MIB
    close_ms: int = DEFAULT_TIMEOUT_MS

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer.")
        if self.request_bytes > maxsize - len(b"\r\n"):
            raise ValueError("request_bytes exceeds the platform stream limit.")
        if self.close_ms > TIMEOUT_MAX * MS_PER_SECOND:
            raise ValueError("close_ms exceeds the platform timeout limit.")
