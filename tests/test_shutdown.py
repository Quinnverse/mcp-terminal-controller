"""Raw JSON-RPC stdio tests for process ownership and protocol-only stdout."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.e2e


def gone(pid: int, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.03)
    pytest.fail(f"Owned process still exists after shutdown: {pid}")


class Wire:
    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcp_terminal", "stdio"],
            cwd=ROOT,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.responses = queue.Queue()
        self.lines = []
        self.stderr = []

        def reader():
            for line in self.proc.stdout:
                self.lines.append(line)
                try:
                    self.responses.put(json.loads(line))
                except json.JSONDecodeError:
                    self.responses.put({"bad_line": line})

        def error_reader():
            for line in self.proc.stderr:
                self.stderr.append(line)

        self.thread = threading.Thread(target=reader, daemon=True)
        self.err_thread = threading.Thread(target=error_reader, daemon=True)
        self.thread.start()
        self.err_thread.start()
        self.ident = 0

    def send(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params):
        self.ident += 1
        ident = self.ident
        self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            reply = self.responses.get(timeout=max(0.01, deadline - time.monotonic()))
            assert "bad_line" not in reply, reply
            if reply.get("id") == ident:
                assert "error" not in reply, reply
                return reply["result"]
        raise TimeoutError("No JSON-RPC response")

    def initialize(self):
        result = self.call(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "terminal-shutdown-test", "version": "0.1"},
            },
        )
        assert result["protocolVersion"]
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tool(self, name, args):
        result = self.call("tools/call", {"name": name, "arguments": args})
        assert not result.get("isError"), result
        return result["structuredContent"]

    def cleanup(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        self.thread.join(timeout=1)
        self.err_thread.join(timeout=1)
        for handle in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if handle is not None and not handle.closed:
                handle.close()


@pytest.mark.parametrize("shutdown", ["eof", "sigterm"])
def test_real_stdio_shutdown_cleans_leader_and_descendant(shutdown):
    wire = Wire()
    try:
        wire.initialize()
        started = wire.tool("terminal_start", {"command_id": "children"})
        sid = started["session_id"]
        text = ""
        cursor = 0
        deadline = time.monotonic() + 5
        while "CHILD_PID=" not in text or "\n" not in text:
            assert time.monotonic() < deadline
            read = wire.tool("terminal_read", {"session_id": sid, "cursor": cursor, "wait_ms": 500})
            cursor = read["next_cursor"]
            text += "".join(r["text"] for r in read["records"])
        child_pid = int(text.split("CHILD_PID=", 1)[1].splitlines()[0])
        if shutdown == "eof":
            wire.proc.stdin.close()
        else:
            wire.proc.terminate()
        assert wire.proc.wait(timeout=8) == 0
        gone(started["process_id"])
        gone(child_pid)
        wire.thread.join(timeout=1)
        assert wire.lines and all(json.loads(line).get("jsonrpc") == "2.0" for line in wire.lines)
    finally:
        wire.cleanup()


def test_oversized_raw_stdio_frame_is_rejected_before_json_parsing():
    result = subprocess.run(
        [sys.executable, "-m", "mcp_terminal", "stdio"],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src")},
        input="x" * (1048576 + 100) + "\n",
        text=True,
        capture_output=True,
        timeout=8,
    )
    assert result.returncode == 2
    assert "PROTOCOL_STREAM_FAILED" in result.stderr
    assert result.stdout == ""
