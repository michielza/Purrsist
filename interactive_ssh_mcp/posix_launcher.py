"""Isolated child entry point. Run after Popen has created a new session."""

import os
import sys


def attach_terminal():
    import fcntl
    import termios

    # stdin is the existing slave descriptor. Never reopen a device by pathname.
    fcntl.ioctl(sys.stdin.fileno(), termios.TIOCSCTTY, 0)
    if os.tcgetpgrp(sys.stdin.fileno()) != os.getpgrp():
        raise OSError("The launcher is not the foreground terminal process group.")


def main(command):
    # stdout is a private status pipe until replaced with the PTY slave.
    # os.dup returns a non-inheritable fd, closed automatically on successful exec.
    status = os.dup(sys.stdout.fileno())
    stage = "terminal"
    try:
        attach_terminal()
        os.dup2(sys.stdin.fileno(), sys.stdout.fileno())
        stage = "exec"
        os.write(status, b"ready")
        os.execvp(command[0], command)
    except Exception as error:
        code = getattr(error, "errno", None)
        os.write(status, f"error {stage} {code}".encode("ascii"))
        return 1
    finally:
        os.close(status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
