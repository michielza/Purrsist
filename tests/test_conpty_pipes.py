"""Real pipe and child-process tests. These do not emulate console rendering."""

import subprocess
import sys
import unittest

from interactive_ssh_mcp.conpty import ConPtyTerminal

BUDGET_MS = 3000
CHILD = """
import sys
data = sys.stdin.buffer.readline()
sys.stdout.buffer.write(b"received:" + data)
sys.stdout.buffer.flush()
sys.stdout.buffer.write(b"tail")
"""


class LocalPipes:
    natural_eof = True

    def __init__(self):
        self.child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", CHILD],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        )

    def read_pipe(self, size):
        data = self.child.stdout.read(size)
        if not data:
            raise EOFError
        return data

    def write_pipe(self, data):
        return self.child.stdin.write(data)

    def wait_exit(self, timeout_ms):
        try:
            self.child.wait(timeout=timeout_ms / 1000)
        except subprocess.TimeoutExpired:
            return False
        return True

    def close_console(self):
        self.child.stdin.close()

    def terminate_child(self):
        self.child.terminate()

    def cancel_io(self, thread):
        # This fixture relies on child exit to unblock the pipe.
        pass

    def release_handles(self):
        self.child.stdout.close()


class LocalPipeTests(unittest.TestCase):
    def setUp(self):
        self.pipes = LocalPipes()
        self.term = ConPtyTerminal(self.pipes)
        self.addCleanup(self.cleanup_child)
        self.addCleanup(self.term.close, BUDGET_MS)
        self.term.start()

    def cleanup_child(self):
        child = self.pipes.child
        if child.poll() is None:
            child.kill()
            child.wait(timeout=BUDGET_MS / 1000)
        child.stdin.close()
        child.stdout.close()

    def test_round_trip_and_tail_in_small_reads(self):
        data = b"ping\x03\xe2\x98\x83\n"
        self.assertEqual(self.term.write(data, BUDGET_MS), len(data))
        received = bytearray()
        for _ in range(64):
            try:
                received.extend(self.term.read(BUDGET_MS, 2))
            except EOFError:
                break
        else:
            self.fail("Pipe did not reach EOF.")
        self.assertEqual(received, b"received:" + data + b"tail")
        self.term.close(BUDGET_MS)
        self.assertEqual(self.pipes.child.returncode, 0)

    def test_close_while_child_waits_for_input(self):
        self.term.close(BUDGET_MS)
        self.assertTrue(self.pipes.child.stdout.closed)
        self.assertTrue(self.pipes.child.stdin.closed)
        self.assertEqual(self.pipes.child.returncode, 0)
