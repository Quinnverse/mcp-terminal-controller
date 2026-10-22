"""Safe subprocess fixtures for the MCP terminal controller end-to-end tests.

This module is deliberately a process fixture rather than a controller mock.  The
server's default command configuration may point at ``python -m
mcp_terminal.demo_process <mode>``; each mode uses only its own stdio and, for
``children``, a short-lived child process in the same process group.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable


def _line(text: str, *, stream: object = sys.stdout) -> None:
    """Write one line promptly, without touching files or external services."""
    print(text, file=stream, flush=True)


def stream() -> int:
    """Emit separated stdout/stderr records over time, then exit normally."""
    for index, label in enumerate(("one", "two", "three"), start=1):
        _line(f"STREAM:{label}")
        _line(f"STREAM_ERR:{label}", stream=sys.stderr)
        if index < 3:
            time.sleep(0.35)
    return 0


def interactive() -> int:
    """Echo complete input lines, preserving Unicode, until the ``exit`` line."""
    _line("READY")
    for raw_line in sys.stdin:
        line = raw_line.rstrip("\r\n")
        _line(f"ECHO:{line}")
        if line == "exit":
            _line("BYE")
            return 0
    return 0


def long() -> int:
    """Remain alive after signalling readiness so controller timeout/kill paths run."""
    _line("READY")
    while True:
        signal.pause()


def unicode_output() -> int:
    _line("UNICODE:中文🙂")
    _line("UNICODE_ERR:雪❄️", stream=sys.stderr)
    return 0


def flood() -> int:
    """Produce bounded (~1.7 MiB) output that exceeds the contractual buffer default."""
    payload = "x" * 180
    for index in range(9_000):
        _line(f"FLOOD:{index:05d}:{payload}")
    return 0


def exit7() -> int:
    _line("EXIT7:stdout-tail")
    _line("EXIT7:stderr-tail", stream=sys.stderr)
    return 7


def empty() -> int:
    return 0


def children() -> int:
    """Start a real same-process-group descendant and wait for controller cleanup."""
    child_code = "import signal\nwhile True:\n    signal.pause()\n"
    child = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    _line(f"CHILD_PID={child.pid}")
    # Do not reap the child ourselves: the controller must terminate the whole
    # process group.  A default SIGTERM ends both the parent and this child.
    while True:
        signal.pause()


def closed_stdin() -> int:
    """Close fd 0 before announcing readiness, then remain available to terminate."""
    try:
        os.close(0)
    except OSError:
        pass
    _line("READY")
    while True:
        signal.pause()


def split_utf8() -> int:
    """Write Chinese and emoji bytes across separate writes for incremental decoding."""
    fd = sys.stdout.fileno()
    parts = (
        b"SPLIT:",
        "中".encode()[:1],
        "中".encode()[1:],
        "文".encode(),
        "🙂".encode()[:2],
        "🙂".encode()[2:],
        b"\n",
    )
    for part in parts:
        os.write(fd, part)
        time.sleep(0.08)
    return 0


def invalid_utf8() -> int:
    """Exercise the server decoder's replacement path without malformed protocol data."""
    os.write(sys.stdout.fileno(), b"INVALID:\xff\xfe\n")
    return 0


def eof() -> int:
    """Do not produce output until the controller closes the process stdin pipe."""
    sys.stdin.buffer.read()
    _line("EOF")
    return 0


def ignore_term() -> int:
    """Require the controller's bounded TERM-to-KILL escalation path."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    _line("READY")
    while True:
        signal.pause()


MODES: dict[str, Callable[[], int]] = {
    "stream": stream,
    "interactive": interactive,
    "long": long,
    "unicode": unicode_output,
    "flood": flood,
    "exit7": exit7,
    "empty": empty,
    "children": children,
    "closed-stdin": closed_stdin,
    "split-utf8": split_utf8,
    "invalid-utf8": invalid_utf8,
    "eof": eof,
    "ignore-term": ignore_term,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MCP terminal-controller safe demo")
    parser.add_argument("mode", choices=sorted(MODES))
    namespace = parser.parse_args(argv)
    return MODES[namespace.mode]()


if __name__ == "__main__":
    raise SystemExit(main())
