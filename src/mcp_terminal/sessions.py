"""Async POSIX process sessions. Process resources and retained records have separate lives."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import signal
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .errors import TerminalError, integer, string
from .output_buffer import OutputBuffer

LOG = logging.getLogger(__name__)
FINAL = {"EXITED", "TERMINATED", "FAILED"}


@dataclass
class Session:
    session_id: str
    command_id: str
    cwd: str
    process: asyncio.subprocess.Process
    output: OutputBuffer
    status: str = "RUNNING"
    created_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    exit_code: int | None = None
    exit_signal: int | None = None
    termination_reason: str | None = None
    output_complete: bool = False
    output_incomplete: bool = False
    stdin_closed: bool = False
    input_uncertain: bool = False
    ended_monotonic: float | None = None
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    readers: list[asyncio.Task] = field(default_factory=list)
    tasks: list[asyncio.Task] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "session_id": self.session_id,
            "command_id": self.command_id,
            "process_id": self.process.pid,
            "status": self.status,
            "exit_code": self.exit_code,
            "exit_signal": self.exit_signal,
            "termination_reason": self.termination_reason,
            "output_complete": self.output_complete,
            "output_incomplete": self.output_incomplete,
            "stdin_closed": self.stdin_closed,
            "input_uncertain": self.input_uncertain,
            "base_cursor": self.output.base_cursor,
            "next_cursor": self.output.next_cursor,
            "created_at": self.created_at,
            "last_activity_at": self.last_activity_at,
        }


class SessionManager:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.sessions: dict[str, Session] = {}
        self.lock = asyncio.Lock()
        self.closed = False
        self.reaper: asyncio.Task | None = None
        self.operations: set[asyncio.Task] = set()

    def _track(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self.operations.add(task)
        task.add_done_callback(self.operations.discard)
        # Retrieve exceptions even if an MCP requester was cancelled after shielding the operation.
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return task

    def _get(self, session_id: str) -> Session:
        string(session_id, "session_id", 128)
        s = self.sessions.get(session_id)
        if s is None:
            raise TerminalError(
                "SESSION_NOT_FOUND", "Session is unknown or its retained record expired"
            )
        s.last_activity_at = time.time()
        return s

    def _prune(self) -> None:
        now = time.monotonic()
        for key, s in list(self.sessions.items()):
            if (
                s.finished.is_set()
                and s.ended_monotonic is not None
                and (now - s.ended_monotonic >= self.config.retention_seconds)
            ):
                del self.sessions[key]

    async def _reap(self) -> None:
        try:
            while True:
                await asyncio.sleep(min(1, self.config.retention_seconds))
                async with self.lock:
                    self._prune()
        except asyncio.CancelledError:
            return

    async def start(
        self,
        command_id: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_ms: int | None = None,
    ) -> dict:
        profile, directory, environment, timeout = self.config.execution(
            command_id, cwd, env, timeout_ms
        )
        # Cancelling a start request must not leave an untracked subprocess behind.
        task = self._track(self._start(profile, directory, environment, timeout, command_id))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:

            async def stop_cancelled_start() -> None:
                with contextlib.suppress(TerminalError):
                    result = await task
                    await self.terminate(result["session_id"])

            self._track(stop_cancelled_start())
            raise

    async def _start(self, profile, directory, environment, run_timeout_ms, command_id) -> dict:
        async with self.lock:
            if self.closed:
                raise TerminalError("SERVER_CLOSING", "Server is closing")
            self._prune()
            active = sum(not s.finished.is_set() for s in self.sessions.values())
            if active >= self.config.max_sessions:
                raise TerminalError("SESSION_LIMIT", "Active session limit reached")
            if len(self.sessions) >= self.config.max_records:
                # Do not silently evict final output before its advertised retention interval.
                raise TerminalError("RECORD_LIMIT", "Retained session record limit reached")
            try:
                proc = await asyncio.create_subprocess_exec(
                    *profile.argv,
                    cwd=str(directory),
                    env=environment,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    limit=65536,
                )
            except (OSError, ValueError) as exc:
                raise TerminalError(
                    "SPAWN_FAILED", "Approved process could not be started"
                ) from exc
            s = Session(
                uuid.uuid4().hex,
                command_id,
                str(directory),
                proc,
                OutputBuffer(self.config.buffer_bytes, self.config.buffer_records),
            )
            self.sessions[s.session_id] = s
            s.readers = [
                asyncio.create_task(self._pump(s, proc.stdout, "stdout")),
                asyncio.create_task(self._pump(s, proc.stderr, "stderr")),
            ]
            s.tasks = [
                asyncio.create_task(self._watch(s)),
                asyncio.create_task(self._timeout(s, run_timeout_ms)),
            ]
            if self.reaper is None:
                self.reaper = asyncio.create_task(self._reap())
            LOG.info("session_started id=%s", s.session_id)
            return s.snapshot()

    async def _pump(self, s: Session, reader: asyncio.StreamReader, stream: str) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while chunk := await reader.read(4096):
                text = decoder.decode(chunk)
                async with s.changed:
                    s.output.append(stream, text)
                    s.changed.notify_all()
                # Yield even when a continuously full pipe can be read without blocking.
                await asyncio.sleep(0)
            tail = decoder.decode(b"", final=True)
            if tail:
                async with s.changed:
                    s.output.append(stream, tail)
                    s.changed.notify_all()
        except asyncio.CancelledError:
            s.output_incomplete = True
            raise
        except Exception:
            s.output_incomplete = True
            LOG.warning("output_reader_failed id=%s stream=%s", s.session_id, stream)
            self._signal_group(s, signal.SIGKILL)

    @staticmethod
    def _signal_group(s: Session, sig: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(s.process.pid, sig)

    async def _watch(self, s: Session) -> None:
        try:
            # asyncio.Process.wait may wait for descendant-held pipes too. Polling returncode
            # detects the reaped leader independently, so descendants cannot block cleanup forever.
            while s.process.returncode is None:  # noqa: ASYNC110 - wait() also waits for pipe EOF
                await asyncio.sleep(0.01)
            rc = s.process.returncode
            s.exit_code = rc if rc >= 0 else None
            s.exit_signal = -rc if rc < 0 else None
            # Same-group descendants cannot outlive the leader; setsid escape is not contained.
            self._signal_group(s, signal.SIGKILL)
            if s.process.stdin is not None:
                s.process.stdin.close()
            s.stdin_closed = True
            try:
                await asyncio.wait_for(asyncio.gather(*s.readers), timeout=2)
            except TimeoutError:
                s.output_incomplete = True
            await asyncio.wait_for(s.process.wait(), timeout=2)
            s.output_complete = not s.output_incomplete
            s.status = (
                "TERMINATED"
                if s.termination_reason in {"user", "timeout", "shutdown"}
                else "EXITED"
            )
            if s.termination_reason is None:
                s.termination_reason = "natural"
        except asyncio.CancelledError:
            self._signal_group(s, signal.SIGKILL)
            s.output_incomplete = True
            s.status = "FAILED"
            s.termination_reason = "cleanup_cancelled"
            raise
        except Exception:
            self._signal_group(s, signal.SIGKILL)
            s.output_incomplete = True
            s.status = "FAILED"
            s.termination_reason = "internal_error"
            LOG.warning("session_cleanup_failed id=%s", s.session_id)
        finally:
            if s.output_incomplete:
                # asyncio Process has no public pipe-close API. Close the owned transport;
                # this bounds our descriptors, but cannot contain setsid-escaped descendants.
                s.process._transport.close()
            s.ended_monotonic = time.monotonic()
            s.finished.set()
            async with s.changed:
                s.changed.notify_all()
            LOG.info("session_finished id=%s status=%s", s.session_id, s.status)

    async def _timeout(self, s: Session, timeout_ms: int) -> None:
        try:
            await asyncio.wait_for(s.finished.wait(), timeout_ms / 1000)
        except TimeoutError:
            await self._terminate(s, 500, "timeout")

    async def read(
        self, session_id: str, cursor: int = 0, max_bytes: int = 65536, wait_ms: int = 0
    ) -> dict:
        integer(cursor, "cursor", 0, 2**63 - 1)
        integer(max_bytes, "max_bytes", 4, 65536)
        integer(wait_ms, "wait_ms", 0, 2000)
        s = self._get(session_id)
        async with s.changed:
            result = s.output.read(cursor, max_bytes)
            if not result["records"] and not s.finished.is_set() and wait_ms:
                try:
                    await asyncio.wait_for(s.changed.wait(), wait_ms / 1000)
                except TimeoutError:
                    pass
                result = s.output.read(cursor, max_bytes)
            return {
                "ok": True,
                "session_id": s.session_id,
                **result,
                "status": s.status,
                "output_complete": s.output_complete,
                "output_incomplete": s.output_incomplete,
            }

    async def write(self, session_id: str, text: str, close_stdin: bool = False) -> dict:
        if not isinstance(text, str) or type(close_stdin) is not bool:
            raise TerminalError("INVALID_ARGUMENT", "text must be string and close_stdin boolean")
        try:
            data = text.encode("utf-8")
        except UnicodeError as exc:
            raise TerminalError("INVALID_ARGUMENT", "text must be valid Unicode") from exc
        if len(data) > self.config.max_input_bytes:
            raise TerminalError("INPUT_TOO_LARGE", "Input exceeds configured byte limit")
        s = self._get(session_id)
        async with s.write_lock:
            if s.status != "RUNNING" or s.process.returncode is not None:
                raise TerminalError("SESSION_NOT_RUNNING", "Session is no longer running")
            writer = s.process.stdin
            if s.stdin_closed or writer is None or writer.is_closing():
                raise TerminalError("STDIN_CLOSED", "Session input is closed")
            try:
                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=1)
                if close_stdin:
                    s.stdin_closed = True
                    writer.close()
            except asyncio.CancelledError:
                # Bytes already queued cannot be unsent. Expose ambiguity and make replays fail.
                s.input_uncertain = True
                s.stdin_closed = True
                writer.close()
                raise
            except (BrokenPipeError, ConnectionResetError) as exc:
                s.stdin_closed = True
                raise TerminalError("STDIN_CLOSED", "Process no longer accepts input") from exc
            except TimeoutError as exc:
                s.input_uncertain = True
                s.stdin_closed = True
                writer.close()
                raise TerminalError(
                    "INPUT_BACKPRESSURE", "Input could not drain; stdin closed, do not retry bytes"
                ) from exc
            return {
                "ok": True,
                "session_id": s.session_id,
                "accepted_bytes": len(data),
                "stdin_closed": s.stdin_closed,
            }

    async def status(self, session_id: str) -> dict:
        return self._get(session_id).snapshot()

    async def terminate(self, session_id: str, grace_ms: int = 500) -> dict:
        integer(grace_ms, "grace_ms", 0, 2000)
        s = self._get(session_id)
        return await asyncio.shield(self._track(self._terminate(s, grace_ms, "user")))

    async def _terminate(self, s: Session, grace_ms: int, reason: str) -> dict:
        async with s.stop_lock:
            if s.finished.is_set():
                return s.snapshot()
            if s.process.returncode is None:
                s.status = "TERMINATING"
                s.termination_reason = reason
                self._signal_group(s, signal.SIGTERM)
                try:
                    await asyncio.wait_for(s.finished.wait(), grace_ms / 1000)
                except TimeoutError:
                    self._signal_group(s, signal.SIGKILL)
            try:
                await asyncio.wait_for(s.finished.wait(), timeout=5)
            except TimeoutError as exc:
                raise TerminalError(
                    "TERMINATION_FAILED", "Process termination was not confirmed"
                ) from exc
            return s.snapshot()

    async def close(self) -> None:
        async with self.lock:
            self.closed = True
            existing = list(self.sessions.values())
        if self.reaper is not None:
            self.reaper.cancel()
            await asyncio.gather(self.reaper, return_exceptions=True)
        await asyncio.gather(
            *(self._terminate(s, 200, "shutdown") for s in existing), return_exceptions=True
        )
        # Shielded operations must finish before the event loop shuts down.
        while self.operations:
            await asyncio.gather(*list(self.operations), return_exceptions=True)
        tasks = [task for s in existing for task in s.readers + s.tasks]
        await asyncio.gather(*tasks, return_exceptions=True)
