"""Bounded byte buffer. Its owning session serializes access."""

import codecs

from .config import READ_BYTES


class OutputBuffer:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self._pending = bytearray()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._dropped = 0
        self._finished = False

    def append(self, chunk: bytes):
        self._pending.extend(chunk)
        excess = len(self._pending) - self.capacity
        if excess > 0:
            del self._pending[:excess]
            partial, _ = self._decoder.getstate()
            self._dropped += excess + len(partial)
            self._decoder.reset()

    def preview(self, eof: bool) -> tuple[str, int]:
        """Decode a snapshot using a private decoder. Preserve even partial UTF-8."""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        decoder.setstate(self._decoder.getstate())
        return decoder.decode(self._pending, final=eof), self._dropped

    def take(self, eof: bool) -> dict | None:
        if self._dropped:
            count = self._dropped
            self._dropped = 0
            return {"status": "overflow", "dropped_bytes": count}

        if self._finished:
            return {"status": "eof"}

        chunk = self._pending[:READ_BYTES]
        del self._pending[:READ_BYTES]
        self._finished = eof and not self._pending
        text = self._decoder.decode(chunk, final=self._finished)
        if text:
            return {"status": "data", "text": text}
        if self._finished:
            return {"status": "eof"}
        return None
