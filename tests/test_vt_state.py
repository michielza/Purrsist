"""Regression cases from the Pack renderer reviews."""

import random
import unittest

from interactive_ssh_mcp.render import TerminalView
from interactive_ssh_mcp.screen import Screen


class StateTests(unittest.TestCase):
    def test_reject_invalid_dimensions(self):
        for factory in (Screen, TerminalView):
            for bad in (0, -1, True, 1.5, None):
                with self.subTest(factory=factory, bad=bad):
                    with self.assertRaises(ValueError):
                        factory(3, bad)
                    with self.assertRaises(ValueError):
                        factory(bad, 3)

    def test_restore_delayed_wrap_but_preserve_terminal_mode(self):
        view = TerminalView(5, 3)
        view.feed("abcde\x1b7\r\x1b8Z")
        self.assertEqual(view.screen.snapshot(), "abcde\nZ")
        view.feed("\x1b7\x1b[?7l\x1b8")
        self.assertFalse(view.screen.wrap)

    def test_ignored_erase_preserves_pending_wrap(self):
        for sequence in ("\x1b[3J", "\x1b[99K"):
            view = TerminalView(5, 2)
            view.feed("abcde" + sequence + "Z")
            self.assertEqual(view.screen.snapshot(), "abcde\nZ")

    def test_screen_persistence_and_shared_wrap(self):
        for mode, expected in (("47", "tmp"), ("1047", ""), ("1049", "")):
            with self.subTest(mode=mode):
                view = TerminalView(10, 2)
                switch = "\x1b[?" + mode
                view.feed("main\x1b[?7l" + switch + "h")
                self.assertFalse(view.screen.wrap)
                view.feed("tmp\x1b[?7h" + switch + "l")
                self.assertTrue(view.screen.wrap)
                self.assertEqual(view.screen.snapshot(), "main")
                view.feed(switch + "h")
                self.assertEqual(view.screen.snapshot(), expected)

    def test_saved_positions_are_per_buffer(self):
        view = TerminalView(10, 2)
        view.feed("P\x1b7\x1b[?1049h\x1b8")
        self.assertEqual(view.screen.col, 0)
        view.feed("tmp\x1b7\x1b[?1049l\x1b8")
        self.assertEqual(view.screen.col, 1)

    def test_recover_unterminated_string_at_each_split(self):
        data = "\x1b]0;hidden\x1b[Hvisible"
        for index in range(len(data) + 1):
            view = TerminalView(10, 3)
            clean = view.feed(data[:index]) + view.feed(data[index:])
            self.assertEqual(clean, "visible")
            self.assertEqual(view.screen.snapshot(), "visible")

    def test_nested_string_stays_hidden(self):
        view = TerminalView(10, 3)
        self.assertEqual(view.feed("\x1bPsecret\x1bXhidden\x1b\\ok"), "ok")
        self.assertEqual(view.feed("\x1b]title\x1b!hidden\aend"), "end")

    def test_embedded_controls_do_not_destroy_csi(self):
        view = TerminalView(10, 3)
        view.feed("A\x1b[3\nHX")
        self.assertEqual(view.screen.snapshot(), "A\n\nX")

    def test_format_characters_take_no_extra_cells(self):
        view = TerminalView(20, 3)
        data = "A\u200dB\ufeffC\ufe0f"
        self.assertEqual(view.feed(data), data)
        self.assertEqual(view.screen.col, 3)
        self.assertIn("C\ufe0f", view.screen.snapshot())

    def test_region_scroll_and_reverse(self):
        view = TerminalView(10, 5)
        view.feed("a\r\nb\r\nc\r\nd\r\ne\x1b[2;4r\x1b[4;1H\nX")
        self.assertEqual(view.screen.snapshot(), "a\nc\nd\nX\ne")
        view.feed("\x1b[2;1H\x1bM")
        self.assertEqual(view.screen.snapshot(), "a\n\nc\nd\ne")

    def test_origin_and_line_edits(self):
        view = TerminalView(10, 5)
        view.feed("a\r\nb\r\nc\r\nd\r\ne\x1b[2;4r\x1b[?6h\x1b[1;1HX")
        self.assertEqual(view.screen.snapshot(), "a\nX\nc\nd\ne")
        view.feed("\x1b[2;1H\x1b[L")
        self.assertEqual(view.screen.snapshot(), "a\nX\n\nc\ne")
        view.feed("\x1b[M\x1b[999;1HZ")
        self.assertEqual(view.screen.snapshot(), "a\nX\nc\nZ\ne")
        view.feed("\x1b[?6lQ")
        self.assertEqual(view.screen.snapshot(), "Q\nX\nc\nZ\ne")

    def test_seeded_fragmentation_and_screen_bounds(self):
        rng = random.Random(1049)
        tokens = ["x", "\u754c", "\u0301", "\r", "\n", "\x1bM", "\x1b[2;4r",
                  "\x1b[?6h", "\x1b[?6l", "\x1b[?47h", "\x1b[?47l", "\x1b[3J",
                  "\x1b7", "\x1b8", "\x1b[2L", "\x1b[99M", "\x1b[?1049h",
                  "\x1b[?1049l", "\x1b]secret\x1b[H", "\x1b[99;99H", "\x1b[12P"]
        for width, height in ((1, 1), (2, 2), (7, 5), (80, 24)):
            stream = "".join(rng.choices(tokens, k=1000))
            reference = TerminalView(width, height)
            expected = reference.feed(stream)
            view = TerminalView(width, height)
            clean = []
            for char in stream:
                clean.append(view.feed(char))
                screen = view.screen
                self.assertTrue(0 <= screen.row < height)
                self.assertTrue(0 <= screen.col < width)
                self.assertEqual(len(screen.lines), height)
                self.assertEqual(len(screen.lines[screen.row]), width)
            self.assertEqual("".join(clean), expected)
            self.assertEqual(view.snapshot(), reference.snapshot())
