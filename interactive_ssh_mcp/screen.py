"""Fixed-size, plain-text terminal screen. Coordinates are zero-based internally."""

import unicodedata

TAB_WIDTH = 8
MAX_CELL_CHARS = 8  # Bound combining marks in a single cell.


class Screen:
    def __init__(self, columns, rows):
        for name, value in (("columns", columns), ("rows", rows)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        self.columns = columns
        self.rows = rows
        self.lines = [self.blank_line() for _ in range(rows)]
        self.row = 0
        self.col = 0
        self.top = 0
        self.bottom = rows - 1
        self.origin = False
        self.wrap = True
        self.pending_wrap = False

        self.save_cursor()

    def save_cursor(self):
        self.saved = (self.row, self.col, self.pending_wrap, self.origin)

    def restore_cursor(self):
        row, col, pending, self.origin = self.saved
        self.move(row, col)
        self.pending_wrap = pending

    def blank_line(self):
        return [" "] * self.columns

    def snapshot(self):
        lines = ["".join(line).rstrip(" ") for line in self.lines]
        return "\n".join(lines).rstrip("\n")

    def move(self, row, col):
        first = self.top if self.origin else 0
        last = self.bottom if self.origin else self.rows - 1
        self.row = max(first, min(row, last))
        self.col = max(0, min(col, self.columns - 1))
        self.pending_wrap = False

    def position(self, row, col):
        self.move(row + self.top if self.origin else row, col)

    def set_margins(self, params):
        top = (params[0] or 1) - 1
        bottom = self.rows - 1
        if len(params) > 1 and params[1]:
            bottom = min(params[1], self.rows) - 1
        if top < bottom:
            self.top = top
            self.bottom = bottom
            self.position(0, 0)

    def scroll(self, count, reverse=False, start=None):
        first = self.top if start is None else start
        end = self.bottom + 1
        count = min(count, end - first)
        blanks = [self.blank_line() for _ in range(count)]
        if reverse:
            self.lines[first:end] = blanks + self.lines[first:end - count]
        else:
            self.lines[first:end] = self.lines[first + count:end] + blanks
        self.pending_wrap = False

    def advance(self, reverse=False):
        boundary = self.top if reverse else self.bottom
        if self.row == boundary:
            self.scroll(1, reverse)
        else:
            self.move(self.row - 1 if reverse else self.row + 1, self.col)

    def vertical(self, delta, column):
        target = self.row + delta
        if self.row <= self.bottom and delta > 0:
            target = min(target, self.bottom)
        if self.row >= self.top and delta < 0:
            target = max(target, self.top)
        self.move(target, column)

    def control(self, char):
        if char == "\r":
            self.move(self.row, 0)
        elif char in "\n\v\f":
            self.advance()
        elif char == "\b":
            self.move(self.row, self.col - 1)
        elif char == "\t":
            self.move(self.row, (self.col // TAB_WIDTH + 1) * TAB_WIDTH)

    def _clear_cell(self, index):
        line = self.lines[self.row]
        if line[index] == "" and index > 0:
            line[index - 1] = " "
        if index + 1 < self.columns and line[index + 1] == "":
            line[index + 1] = " "
        line[index] = " "

    def _combine(self, char):
        index = self.col if self.pending_wrap else self.col - 1
        line = self.lines[self.row]
        if index >= 0 and line[index] == "":
            index -= 1
        if index >= 0 and len(line[index]) < MAX_CELL_CHARS:
            line[index] += char

    def put(self, char):
        category = unicodedata.category(char)
        if category == "Cf" and char != "\u200d":
            return
        if char == "\u200d" or category in ("Mn", "Me") or unicodedata.combining(char):
            self._combine(char)
            return
        width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if self.wrap and (self.pending_wrap or self.col + width > self.columns):
            self.advance()
            self.col = 0
        if self.col + width > self.columns:
            return
        self._clear_cell(self.col)
        line = self.lines[self.row]
        if width == 2:
            self._clear_cell(self.col + 1)
            line[self.col + 1] = ""
        line[self.col] = char
        self.col += width
        self.pending_wrap = self.col == self.columns
        if self.pending_wrap:
            self.col -= 1

    def erase(self, mode, display=False):
        if mode not in (0, 1, 2):
            return
        self.pending_wrap = False
        start = self.col if mode == 0 else 0
        end = self.col + 1 if mode == 1 else self.columns
        for index in range(start, end):
            self._clear_cell(index)
        if display:
            first = self.row + 1 if mode == 0 else 0
            last = self.row if mode == 1 else self.rows
            for index in range(first, last):
                if index != self.row:
                    self.lines[index] = self.blank_line()

    def edit(self, operation, count):
        self.pending_wrap = False
        count = min(count, self.columns - self.col)
        line = self.lines[self.row]
        end = self.col + count
        if operation == "X":
            for index in range(self.col, end):
                self._clear_cell(index)
            return
        # Do not split a wide character at either boundary of a shifted range.
        boundary = end if operation == "P" else self.columns - count
        for index in (self.col, boundary):
            if index < self.columns and line[index] == "":
                self._clear_cell(index)
        blanks = [" "] * count
        if operation == "P":
            line[self.col:] = line[end:] + blanks
        else:
            line[self.col:] = blanks + line[self.col:self.columns - count]

    def command(self, final, params):
        value = params[0]
        count = value or 1
        if final in ("H", "f"):
            column = params[1] if len(params) > 1 else 1
            self.position(count - 1, column - 1)
        elif final == "A":
            self.vertical(-count, self.col)
        elif final in ("B", "e"):
            self.vertical(count, self.col)
        elif final in ("C", "a"):
            self.move(self.row, self.col + count)
        elif final == "D":
            self.move(self.row, self.col - count)
        elif final == "E":
            self.vertical(count, 0)
        elif final == "F":
            self.vertical(-count, 0)
        elif final in ("G", "`"):
            self.move(self.row, count - 1)
        elif final == "d":
            self.position(count - 1, self.col)
        elif final in ("J", "K"):
            self.erase(value, display=final == "J")
        elif final in ("P", "@", "X"):
            self.edit(final, count)
        elif final in ("S", "T"):
            self.scroll(count, reverse=final == "T")
        elif final == "r":
            self.set_margins(params)
        elif final in ("L", "M"):
            if self.top <= self.row <= self.bottom:
                self.scroll(count, reverse=final == "L", start=self.row)
                self.col = 0
        elif final == "s":
            self.save_cursor()
        elif final == "u":
            self.restore_cursor()
