"""Incremental VT parsing for clean text and cursor-aware snapshots."""

from .errors import InvalidParams
from .screen import Screen

OUTPUT_MODES = ("raw", "clean", "rendered")
MAX_CSI_CHARS = 64
ESC = "\x1b"
STRING_STARTS = "]PX^_"  # OSC, DCS, SOS, PM and APC


def validate_mode(mode):
    if mode not in OUTPUT_MODES:
        raise InvalidParams(f"mode must be one of {OUTPUT_MODES}.")


class TerminalView:
    def __init__(self, columns, rows):
        self.size = (columns, rows)
        self.reset()

    def reset(self):
        self.screen = Screen(*self.size)
        self.primary = None
        self.alternate = None
        self.state = "text"
        self.params = ""

    def format(self, result, mode):
        validate_mode(mode)
        if result["status"] == "overflow":
            self.reset()
        if result["status"] != "data":
            return result

        # Feed every chunk once, even when callers switch modes mid-sequence.
        clean = self.feed(result["text"])
        if mode == "raw":
            return result
        if mode == "clean":
            return {"status": "data", "text": clean}
        return {"status": "data", **self.snapshot()}

    def snapshot(self):
        return {
            "text": self.screen.snapshot(),
            "cursor": {"row": self.screen.row + 1, "column": self.screen.col + 1},
        }

    def feed(self, text):
        clean = []
        for char in text:
            if self.state == "text" and (" " <= char <= "~" or char >= "\xa0"):
                self.screen.put(char)
                clean.append(char)
            elif self.state in ("text", "csi") and char in "\r\n\t\b\v\f":
                self.screen.control(char)
                if char in "\r\n\t":
                    clean.append(char)
            else:
                self._consume(char)
        return "".join(clean)

    def _consume(self, char):
        if char in "\x18\x1a\x9c":  # Cancel, substitute, string terminator
            self.state = "text"
        elif self.state in ("string", "string_escape"):
            self._string(char)
        elif char == ESC:
            self.state = "escape"
        elif char == "\x9b":
            self._begin_csi()
        elif char in "\x90\x98\x9d\x9e\x9f":
            self.state = "string"
        elif self.state == "escape":
            self._escape(char)
        elif self.state == "intermediate" and "0" <= char <= "~":
            self.state = "text"
        elif self.state in ("csi", "discard") and char >= " " and char != "\x7f":
            self._csi(char)

    def _string(self, char):
        # Never buffer titles, hyperlinks or other string payloads.
        if char == "\a" or (self.state == "string_escape" and char == "\\"):
            self.state = "text"
        elif char == ESC:
            self.state = "string_escape"
        elif self.state == "string_escape" and char in "[c78DME" + STRING_STARTS:
            # Resume at a recognized escape. Unknown escapes stay inside the string.
            self._escape(char)
        else:
            self.state = "string"

    def _escape(self, char):
        self.state = "text"
        if char == "[":
            self._begin_csi()
        elif char in STRING_STARTS:
            self.state = "string"
        elif " " <= char <= "/":
            self.state = "intermediate"
        elif char == "7":
            self.screen.save_cursor()
        elif char == "8":
            self.screen.restore_cursor()
        elif char in ("D", "M", "E"):
            self.screen.advance(reverse=char == "M")
            if char == "E":
                self.screen.col = 0
        elif char == "c":
            self.reset()

    def _begin_csi(self):
        self.state = "csi"
        self.params = ""

    def _csi(self, char):
        if "@" <= char <= "~":
            if self.state == "csi":
                self._dispatch(char)
            self.state = "text"
            self.params = ""
        elif self.state == "csi":
            if len(self.params) >= MAX_CSI_CHARS or char not in "0123456789;?":
                self.state = "discard"
            else:
                self.params += char

    def _dispatch(self, final):
        if final == "m":  # Text attributes do not change plain text.
            return
        if self.params.startswith("?") and final in ("h", "l"):
            for value in self.params[1:].split(";"):
                self._private_mode(value, enabled=final == "h")
        elif "?" not in self.params:
            values = [int(part or "0") for part in self.params.split(";")]
            self.screen.command(final, values)

    def _private_mode(self, value, enabled):
        if value == "6":
            self.screen.origin = enabled
            self.screen.position(0, 0)
        elif value == "7":
            self.screen.wrap = enabled
        elif value == "1048":
            if enabled:
                self.screen.save_cursor()
            else:
                self.screen.restore_cursor()
        elif value in ("47", "1047", "1049"):
            self._switch_buffer(value, enabled)

    def _switch_buffer(self, mode, enabled):
        wrap = self.screen.wrap
        if enabled and self.primary is None:
            self.primary = self.screen
            if mode == "1049" or self.alternate is None:
                self.alternate = Screen(*self.size)
            self.screen = self.alternate
        elif not enabled and self.primary is not None:
            self.screen = self.primary
            self.primary = None
            if mode == "1047":
                self.alternate = None
        self.screen.wrap = wrap
