from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from mcp_terminal.config import CommandProfile, Config
from mcp_terminal.errors import TerminalError
from mcp_terminal.sessions import SessionManager

PYTHON = str(Path(sys.executable).resolve())
pytestmark = pytest.mark.integration


async def finish(manager, sid):
    async with asyncio.timeout(10):
        while True:
            result = await manager.status(sid)
            if result["status"] in {"EXITED", "TERMINATED", "FAILED"}:
                return result
            await asyncio.sleep(0.02)


@pytest.fixture
async def manager(tmp_path):
    m = SessionManager(Config.defaults(tmp_path))
    try:
        yield m
    finally:
        await m.close()


async def test_retained_tail_and_exit(manager):
    start = await manager.start("exit7")
    end = await finish(manager, start["session_id"])
    assert end["exit_code"] == 7 and end["status"] == "EXITED"
    assert end["output_complete"]
    page = await manager.read(start["session_id"])
    text = "".join(r["text"] for r in page["records"])
    assert "stdout-tail" in text and "stderr-tail" in text
    terminated = await manager.terminate(start["session_id"])
    queried = await manager.status(start["session_id"])
    for field in ("status", "exit_code", "exit_signal", "termination_reason", "output_complete"):
        assert terminated[field] == queried[field]


async def test_limit_and_retention(tmp_path):
    config = replace(Config.defaults(tmp_path), max_sessions=1, max_records=1, retention_seconds=1)
    m = SessionManager(config)
    try:
        first = await m.start("long")
        with pytest.raises(TerminalError, match="Active"):
            await m.start("long")
        await m.terminate(first["session_id"])
        with pytest.raises(TerminalError, match="Retained"):
            await m.start("empty")
        await asyncio.sleep(1.1)
        second = await m.start("empty")
        assert first["session_id"] != second["session_id"]
        with pytest.raises(TerminalError) as exc:
            await m.status(first["session_id"])
        assert exc.value.code == "SESSION_NOT_FOUND"
    finally:
        await m.close()


async def test_timeout_and_escalation(manager):
    start = await manager.start("ignore-term", timeout_ms=300)
    final = await finish(manager, start["session_id"])
    assert final["termination_reason"] == "timeout"
    assert final["status"] == "TERMINATED" and final["exit_signal"] == signal.SIGKILL


async def test_no_secret_environment(manager, monkeypatch):
    monkeypatch.setenv("TEST_SECRET", "FAKE-TEST-MARKER")
    manager.config.commands["env-check"] = CommandProfile(
        (
            PYTHON,
            "-I",
            "-u",
            "-c",
            "import os; print(os.getenv('TEST_SECRET', 'ABSENT')); print(os.getenv('DEMO_VALUE', 'ABSENT'))",
        ),
        allowed_env=("DEMO_VALUE",),
    )
    result = await manager.start("env-check", env={"DEMO_VALUE": "SAFE"})
    await finish(manager, result["session_id"])
    text = "".join(r["text"] for r in (await manager.read(result["session_id"]))["records"])
    assert "ABSENT" in text and "SAFE" in text and "FAKE-TEST-MARKER" not in text
    for env in ({"TEST_SECRET": "x"}, {"PATH": "/tmp"}, {"PYTHONPATH": "/tmp"}):
        with pytest.raises(TerminalError) as exc:
            await manager.start("env-check", env=env)
        assert exc.value.code == "ENV_DENIED"


async def test_invalid_cwd_and_spawn(manager, tmp_path):
    for path, code in ((str(tmp_path / "missing"), "INVALID_CWD"), ("/", "CWD_DENIED")):
        with pytest.raises(TerminalError) as exc:
            await manager.start("empty", cwd=path)
        assert exc.value.code == code
    link = tmp_path / "escape"
    link.symlink_to("/", target_is_directory=True)
    with pytest.raises(TerminalError) as exc:
        await manager.start("empty", cwd=str(link))
    assert exc.value.code == "CWD_DENIED"
    manager.config.commands["missing"] = CommandProfile((str(tmp_path / "no-executable"),))
    with pytest.raises(TerminalError) as exc:
        await manager.start("missing")
    assert exc.value.code == "SPAWN_FAILED" and not manager.sessions


async def test_cancel_read_does_not_kill(manager):
    start = await manager.start("long")
    sid = start["session_id"]
    await asyncio.sleep(0.1)
    cursor = (await manager.status(sid))["next_cursor"]
    read = asyncio.create_task(manager.read(sid, cursor, wait_ms=2000))
    await asyncio.sleep(0.03)
    read.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await read
    assert (await manager.status(sid))["status"] == "RUNNING"


async def test_cancel_start_is_cleaned(manager):
    request = asyncio.create_task(manager.start("long"))
    await asyncio.sleep(0)
    request.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await request
    await asyncio.sleep(0.3)
    assert all(s.finished.is_set() for s in manager.sessions.values())


async def test_close_rejects_new_sessions(manager):
    await manager.start("long")
    await manager.close()
    with pytest.raises(TerminalError) as exc:
        await manager.start("empty")
    assert exc.value.code == "SERVER_CLOSING"
    assert all(s.finished.is_set() for s in manager.sessions.values())


async def test_input_limit_and_final_write(manager):
    result = await manager.start("interactive")
    sid = result["session_id"]
    with pytest.raises(TerminalError) as exc:
        await manager.write(sid, "x" * (manager.config.max_input_bytes + 1))
    assert exc.value.code == "INPUT_TOO_LARGE"
    await manager.write(sid, "exit\n")
    await finish(manager, sid)
    with pytest.raises(TerminalError) as exc:
        await manager.write(sid, "again")
    assert exc.value.code == "SESSION_NOT_RUNNING"


async def test_descendant_held_pipe_does_not_hang(manager):
    manager.config.commands["orphan-pipe"] = CommandProfile(
        (
            PYTHON,
            "-I",
            "-u",
            "-c",
            "import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); print(p.pid)",
        ),
    )
    result = await manager.start("orphan-pipe")
    final = await finish(manager, result["session_id"])
    assert final["status"] == "EXITED" and final["output_complete"]
    text = "".join(r["text"] for r in (await manager.read(result["session_id"]))["records"])
    child_pid = int(text.strip())
    async with asyncio.timeout(3):
        while True:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.05)


async def test_cancel_inflight_write_closes_stdin_and_marks_uncertain(manager, monkeypatch):
    started = await manager.start("interactive")
    sid = started["session_id"]
    writer = manager.sessions[sid].process.stdin
    queued = asyncio.Event()

    async def blocked_drain():
        queued.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(writer, "drain", blocked_drain)
    writing = asyncio.create_task(manager.write(sid, "once\n"))
    await queued.wait()
    writing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await writing
    state = await manager.status(sid)
    assert state["stdin_closed"] and state["input_uncertain"]
    with pytest.raises(TerminalError) as exc:
        await manager.write(sid, "once\n")
    assert exc.value.code in {"STDIN_CLOSED", "SESSION_NOT_RUNNING"}


async def test_input_backpressure_is_bounded_and_non_replayable(manager, monkeypatch):
    started = await manager.start("long")
    sid = started["session_id"]

    async def blocked_drain():
        await asyncio.Event().wait()

    monkeypatch.setattr(manager.sessions[sid].process.stdin, "drain", blocked_drain)
    with pytest.raises(TerminalError) as exc:
        await manager.write(sid, "bounded")
    assert exc.value.code == "INPUT_BACKPRESSURE"
    assert (await manager.status(sid))["input_uncertain"]
