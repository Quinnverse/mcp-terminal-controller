#!/usr/bin/env python3
"""Independent, evidence-producing MCP v2 client verification for this project.

Run from any current working directory, with the project environment active::

    python /path/to/scripts/verify_mcp.py --output /tmp/mcp-evidence.json

The script always starts the actual server command ``python -m mcp_terminal
stdio`` through the official MCP ``StdioServerParameters`` transport.  It does
not import or invoke SessionManager in-process.  The JSON evidence is made only
from responses observed on that wire protocol; it is written on both success
and failure, and failure exits non-zero.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import traceback
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    # The real verification path below uses the official v2 SDK directly.
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except Exception as exc:  # pragma: no cover - only a dependency/bootstrap failure
    # Keep --output useful in a bare checkout: this is not a fallback transport,
    # and __aenter__ will record a genuine failure instead of claiming success.
    _MCP_IMPORT_FAILURE: Exception | None = exc
    ClientSession = Any  # type: ignore[misc,assignment]
    StdioServerParameters = Any  # type: ignore[misc,assignment]
    stdio_client = None  # type: ignore[assignment]
else:
    _MCP_IMPORT_FAILURE = None

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
FINAL_STATUSES = frozenset({"EXITED", "TERMINATED", "FAILED"})
STATUS_FIELDS = frozenset(
    {
        "session_id",
        "status",
        "process_id",
        "exit_code",
        "exit_signal",
        "termination_reason",
        "output_complete",
        "output_incomplete",
        "stdin_closed",
        "base_cursor",
        "next_cursor",
        "created_at",
        "last_activity_at",
    }
)
EXPECTED_TOOL_PROPERTIES = {
    "terminal_start": {"command_id", "cwd", "env", "timeout_ms"},
    "terminal_read": {"session_id", "cursor", "max_bytes", "wait_ms"},
    "terminal_write": {"session_id", "text", "close_stdin"},
    "terminal_status": {"session_id"},
    "terminal_terminate": {"session_id", "grace_ms"},
}


class VerificationFailure(AssertionError):
    """An assertion intentionally kept in the JSON evidence before failing."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _plain(value: Any) -> Any:
    """Convert MCP/Pydantic values to JSON-compatible, evidence-safe primitives."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _plain(model_dump(mode="json"))
        except TypeError:
            return _plain(model_dump())
    as_dict = getattr(value, "dict", None)
    if callable(as_dict):
        return _plain(as_dict())
    return str(value)


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """Read a field across Pydantic camelCase/snake_case SDK versions."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _json_payload(result: Any) -> tuple[Any, str | None]:
    """Return structured content if available, otherwise parse the first text block."""
    structured = _get(result, "structuredContent", "structured_content")
    if structured is not None:
        return _plain(structured), None
    content = _get(result, "content", default=[]) or []
    text_values: list[str] = []
    for block in content:
        text = _get(block, "text")
        if isinstance(text, str):
            text_values.append(text)
    text = "\n".join(text_values) if text_values else None
    if text is None:
        return None, None
    try:
        return json.loads(text), text
    except json.JSONDecodeError:
        return None, text


@dataclass
class CallObservation:
    method: str
    arguments: dict[str, Any] | None
    is_error: bool | None
    response: Any
    response_text: str | None = None
    exception: str | None = None
    at: str = field(default_factory=_now)

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "method": self.method,
            "arguments": _plain(self.arguments),
            "is_error": self.is_error,
            "response": _plain(self.response),
            "response_text": self.response_text,
            "exception": self.exception,
        }


@dataclass
class ToolResponse:
    payload: Any
    is_error: bool
    raw: Any
    text: str | None


@dataclass
class Evidence:
    started_at: str = field(default_factory=_now)
    project_root: str = str(PROJECT_ROOT)
    server_command: list[str] = field(
        default_factory=lambda: [sys.executable, "-m", "mcp_terminal", "stdio"]
    )
    protocol_version: str | None = None
    server_info: Any = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    calls: list[CallObservation] = field(default_factory=list)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    scenarios: list[str] = field(default_factory=list)
    finished_at: str | None = None
    success: bool = False
    failure: dict[str, str] | None = None

    def assertion(self, condition: bool, description: str, **observed: Any) -> None:
        item = {"description": description, "passed": bool(condition)}
        if observed:
            item["observed"] = _plain(observed)
        self.assertions.append(item)
        if not condition:
            raise VerificationFailure(description)

    def as_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "success": self.success,
            "project_root": self.project_root,
            "server_command": self.server_command,
            "protocol_version": self.protocol_version,
            "server_info": _plain(self.server_info),
            "tools": _plain(self.tools),
            "calls": [call.as_dict() for call in self.calls],
            "assertions": _plain(self.assertions),
            "scenarios": self.scenarios,
            "failure": self.failure,
        }


class MCPProbe:
    """One real stdio-connected MCP client and its auditable call recorder."""

    def __init__(self, evidence: Evidence) -> None:
        self.evidence = evidence
        self._stdio_cm: Any = None
        self._session_cm: Any = None
        self.session: ClientSession | None = None

    async def __aenter__(self) -> MCPProbe:
        """Open the official stdio transport and always unwind a failed handshake."""
        if _MCP_IMPORT_FAILURE is not None:
            raise RuntimeError(
                "official MCP client dependency is unavailable: "
                f"{type(_MCP_IMPORT_FAILURE).__name__}: {_MCP_IMPORT_FAILURE}"
            )
        try:
            source = str(SOURCE_ROOT)
            server_env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": source, "LANG": "C.UTF-8"}
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "mcp_terminal", "stdio"],
                env=server_env,
                cwd=str(PROJECT_ROOT),
            )
            self._stdio_cm = stdio_client(parameters)
            read_stream, write_stream = await self._stdio_cm.__aenter__()
            self._session_cm = ClientSession(read_stream, write_stream)
            self.session = await self._session_cm.__aenter__()
            initialized = await self.session.initialize()
        except BaseException as exc:
            self.evidence.calls.append(
                CallObservation(
                    method="initialize",
                    arguments=None,
                    is_error=None,
                    response=None,
                    exception=f"{type(exc).__name__}: {exc}",
                )
            )
            await self._close(type(exc), exc, exc.__traceback__)
            raise
        initialized_plain = _plain(initialized)
        self.evidence.calls.append(
            CallObservation(
                method="initialize",
                arguments=None,
                is_error=False,
                response=initialized_plain,
            )
        )
        self.evidence.protocol_version = _get(initialized, "protocolVersion", "protocol_version")
        self.evidence.server_info = _get(initialized, "serverInfo", "server_info")
        self.evidence.assertion(
            isinstance(self.evidence.protocol_version, str)
            and bool(self.evidence.protocol_version),
            "initialize returned a negotiated protocol version",
            protocol_version=self.evidence.protocol_version,
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._close(exc_type, exc, tb)

    async def _close(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Close partially opened contexts in the same task that entered them."""
        if self._session_cm is not None:
            with suppress(BaseException):
                await self._session_cm.__aexit__(exc_type, exc, tb)
            self._session_cm = None
            self.session = None
        if self._stdio_cm is not None:
            with suppress(BaseException):
                await self._stdio_cm.__aexit__(exc_type, exc, tb)
            self._stdio_cm = None

    async def list_tools(self) -> list[dict[str, Any]]:
        if self.session is None:
            raise RuntimeError("MCPProbe is not connected")
        try:
            result = await self.session.list_tools()
        except Exception as exc:
            self.evidence.calls.append(
                CallObservation(
                    method="tools/list",
                    arguments=None,
                    is_error=None,
                    response=None,
                    exception=f"{type(exc).__name__}: {exc}",
                )
            )
            raise
        raw = _plain(result)
        self.evidence.calls.append(CallObservation("tools/list", None, False, raw))
        tools = [_plain(tool) for tool in (_get(result, "tools", default=[]) or [])]
        self.evidence.tools = tools
        return tools

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResponse:
        if self.session is None:
            raise RuntimeError("MCPProbe is not connected")
        try:
            result = await self.session.call_tool(name, arguments)
        except Exception as exc:
            self.evidence.calls.append(
                CallObservation(
                    method=name,
                    arguments=arguments,
                    is_error=None,
                    response=None,
                    exception=f"{type(exc).__name__}: {exc}",
                )
            )
            raise
        payload, text = _json_payload(result)
        is_error = bool(_get(result, "isError", "is_error", default=False))
        raw = _plain(result)
        self.evidence.calls.append(
            CallObservation(
                name, arguments, is_error, payload if payload is not None else raw, text
            )
        )
        return ToolResponse(payload=payload, is_error=is_error, raw=raw, text=text)

    def require(self, condition: bool, description: str, **observed: Any) -> None:
        self.evidence.assertion(condition, description, **observed)


def require_ok(probe: MCPProbe, response: ToolResponse, context: str) -> dict[str, Any]:
    payload = response.payload
    probe.require(
        not response.is_error, f"{context}: tool response is not an error", raw=response.raw
    )
    probe.require(
        isinstance(payload, dict) and payload.get("ok") is True,
        f"{context}: successful response is JSON with ok=true",
        payload=payload,
        text=response.text,
    )
    return payload


def require_error(probe: MCPProbe, response: ToolResponse, context: str) -> dict[str, Any]:
    payload = response.payload
    probe.require(
        response.is_error, f"{context}: invalid request is an MCP tool error", raw=response.raw
    )
    probe.require(
        isinstance(payload, dict)
        and payload.get("ok") is False
        and isinstance(payload.get("error"), dict)
        and isinstance(payload["error"].get("code"), str),
        f"{context}: error content has the contractual JSON shape",
        payload=payload,
        text=response.text,
    )
    return payload


def require_status(probe: MCPProbe, status: dict[str, Any], context: str) -> None:
    missing = sorted(STATUS_FIELDS - set(status))
    probe.require(
        not missing,
        f"{context}: status contains all contractual status fields",
        missing=missing,
        status=status,
    )


async def wait_for_final(
    probe: MCPProbe, session_id: str, *, timeout_s: float = 8.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = require_ok(
            probe,
            await probe.call("terminal_status", {"session_id": session_id}),
            f"status polling for {session_id}",
        )
        require_status(probe, last, f"status polling for {session_id}")
        if last.get("status") in FINAL_STATUSES:
            return last
        await asyncio.sleep(0.08)
    probe.require(
        False, f"session {session_id} reached a final state before timeout", last_status=last
    )
    raise AssertionError("unreachable")


async def wait_for_output_complete(
    probe: MCPProbe, session_id: str, *, timeout_s: float = 8.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = require_ok(
            probe,
            await probe.call("terminal_status", {"session_id": session_id}),
            f"output-completion polling for {session_id}",
        )
        require_status(probe, last, f"output-completion polling for {session_id}")
        if last.get("status") in FINAL_STATUSES and last.get("output_complete") is True:
            probe.require(
                last.get("output_incomplete") is False,
                f"session {session_id} drained output without incomplete flag",
                status=last,
            )
            return last
        await asyncio.sleep(0.08)
    probe.require(
        False, f"session {session_id} drained stdout/stderr before timeout", last_status=last
    )
    raise AssertionError("unreachable")


async def read_until_fragments(
    probe: MCPProbe,
    session_id: str,
    fragments: list[str],
    *,
    cursor: int = 0,
    timeout_s: float = 7.0,
    wait_ms: int = 600,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Read from advancing absolute cursors until all text fragments have arrived."""
    deadline = time.monotonic() + timeout_s
    responses: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    text = ""
    next_cursor = cursor
    while time.monotonic() < deadline:
        payload = require_ok(
            probe,
            await probe.call(
                "terminal_read",
                {
                    "session_id": session_id,
                    "cursor": next_cursor,
                    "max_bytes": 65536,
                    "wait_ms": wait_ms,
                },
            ),
            f"read session {session_id}",
        )
        responses.append(payload)
        batch = payload.get("records")
        probe.require(
            isinstance(batch, list),
            f"read session {session_id}: records is a list",
            payload=payload,
        )
        for record in batch:
            probe.require(
                isinstance(record, dict)
                and isinstance(record.get("cursor"), int)
                and record.get("stream") in {"stdout", "stderr"}
                and isinstance(record.get("text"), str),
                f"read session {session_id}: record has cursor/stream/text shape",
                record=record,
            )
        records.extend(batch)
        text += "".join(record["text"] for record in batch if isinstance(record, dict))
        returned_cursor = payload.get("next_cursor")
        probe.require(
            isinstance(returned_cursor, int) and returned_cursor >= next_cursor,
            f"read session {session_id}: next_cursor is a monotonic absolute cursor",
            requested_cursor=next_cursor,
            returned_cursor=returned_cursor,
        )
        next_cursor = returned_cursor
        if all(fragment in text for fragment in fragments):
            return responses, records, next_cursor
        await asyncio.sleep(0.03)
    probe.require(
        False,
        f"read session {session_id} received all expected output fragments",
        wanted=fragments,
        received=text,
    )
    raise AssertionError("unreachable")


async def start_session(probe: MCPProbe, command_id: str, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"command_id": command_id}
    arguments.update(overrides)
    started = require_ok(
        probe, await probe.call("terminal_start", arguments), f"start {command_id}"
    )
    for field_name in ("session_id", "status", "process_id", "command_id"):
        probe.require(
            field_name in started,
            f"start {command_id}: response contains {field_name}",
            response=started,
        )
    probe.require(
        isinstance(started["session_id"], str) and bool(started["session_id"]),
        f"start {command_id}: session_id is nonempty string",
        response=started,
    )
    return started


async def terminate_and_drain(
    probe: MCPProbe, session_id: str, *, grace_ms: int = 200
) -> dict[str, Any]:
    terminated = require_ok(
        probe,
        await probe.call("terminal_terminate", {"session_id": session_id, "grace_ms": grace_ms}),
        f"terminate {session_id}",
    )
    final = await wait_for_final(probe, session_id)
    probe.require(
        final.get("status") == "TERMINATED",
        f"terminate {session_id}: final status is TERMINATED",
        status=final,
        terminate_response=terminated,
    )
    return await wait_for_output_complete(probe, session_id)


async def scenario_handshake_and_schema(probe: MCPProbe) -> None:
    tools = await probe.list_tools()
    names = [tool.get("name") for tool in tools]
    probe.require(
        set(names) == set(EXPECTED_TOOL_PROPERTIES) and len(names) == 5,
        "tools/list exposes exactly the five terminal tools",
        names=names,
    )
    for tool in tools:
        name = tool.get("name")
        if name not in EXPECTED_TOOL_PROPERTIES:
            continue
        schema = tool.get("inputSchema", tool.get("input_schema"))
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        missing = sorted(EXPECTED_TOOL_PROPERTIES[name] - set(properties))
        probe.require(
            isinstance(schema, dict) and not missing,
            f"{name} schema advertises every contractual parameter",
            schema=schema,
            missing=missing,
        )


async def scenario_streaming(probe: MCPProbe) -> None:
    started = await start_session(probe, "stream")
    session_id = started["session_id"]
    reads, records, _ = await read_until_fragments(
        probe, session_id, ["STREAM:one", "STREAM:two", "STREAM:three", "STREAM_ERR:one"]
    )
    probe.require(
        len(reads) >= 2,
        "stream fixture required multiple terminal_read calls rather than a synthetic final blob",
        read_count=len(reads),
    )
    probe.require(
        any(record.get("stream") == "stdout" for record in records)
        and any(record.get("stream") == "stderr" for record in records),
        "stream fixture preserves independent stdout and stderr records",
        records=records,
    )
    await wait_for_final(probe, session_id)
    await wait_for_output_complete(probe, session_id)


async def scenario_interactive_unicode(probe: MCPProbe) -> None:
    started = await start_session(probe, "interactive")
    session_id = started["session_id"]
    _, _, cursor = await read_until_fragments(probe, session_id, ["READY"])
    echoed = "你好🙂"
    require_ok(
        probe,
        await probe.call("terminal_write", {"session_id": session_id, "text": echoed + "\n"}),
        "write Unicode interactive input",
    )
    _, _, cursor = await read_until_fragments(probe, session_id, ["ECHO:" + echoed], cursor=cursor)
    require_ok(
        probe,
        await probe.call("terminal_write", {"session_id": session_id, "text": "exit\n"}),
        "write interactive exit input",
    )
    await read_until_fragments(probe, session_id, ["ECHO:exit", "BYE"], cursor=cursor)
    final = await wait_for_final(probe, session_id)
    probe.require(final.get("exit_code") == 0, "interactive fixture exits cleanly", status=final)
    await wait_for_output_complete(probe, session_id)


async def scenario_status_terminate_idempotent(probe: MCPProbe) -> None:
    started = await start_session(probe, "long")
    session_id = started["session_id"]
    await read_until_fragments(probe, session_id, ["READY"])
    running = require_ok(
        probe,
        await probe.call("terminal_status", {"session_id": session_id}),
        "status while long fixture runs",
    )
    require_status(probe, running, "status while long fixture runs")
    probe.require(
        running.get("status") in {"RUNNING", "TERMINATING"},
        "long fixture reports a non-final running status before termination",
        status=running,
    )
    final = await terminate_and_drain(probe, session_id)
    repeated = require_ok(
        probe,
        await probe.call("terminal_terminate", {"session_id": session_id, "grace_ms": 200}),
        "repeat terminate on an already terminated session",
    )
    probe.require(
        repeated.get("status") == "TERMINATED" or repeated.get("session_id") == session_id,
        "terminal_terminate is idempotent after final termination",
        response=repeated,
    )
    probe.require(
        final.get("status") == "TERMINATED", "termination status remains stable", status=final
    )


async def scenario_exit7_tail(probe: MCPProbe) -> None:
    started = await start_session(probe, "exit7")
    session_id = started["session_id"]
    final = await wait_for_final(probe, session_id)
    await wait_for_output_complete(probe, session_id)
    _, records, _ = await read_until_fragments(
        probe, session_id, ["EXIT7:stdout-tail", "EXIT7:stderr-tail"]
    )
    probe.require(
        final.get("status") == "EXITED",
        "exit7 is an exited process, not a transport failure",
        status=final,
    )
    probe.require(final.get("exit_code") == 7, "exit7 retains its non-zero exit code", status=final)
    probe.require(
        any(record.get("stream") == "stderr" for record in records),
        "exit7 stderr tail remains readable after process exit",
        records=records,
    )


async def scenario_empty_output(probe: MCPProbe) -> None:
    started = await start_session(probe, "empty")
    session_id = started["session_id"]
    final = await wait_for_final(probe, session_id)
    await wait_for_output_complete(probe, session_id)
    read = require_ok(
        probe,
        await probe.call(
            "terminal_read",
            {"session_id": session_id, "cursor": 0, "max_bytes": 65536, "wait_ms": 0},
        ),
        "read empty-output session",
    )
    probe.require(
        read.get("records") == [], "empty fixture has no fabricated output records", response=read
    )
    probe.require(final.get("exit_code") == 0, "empty fixture exits with zero", status=final)


async def scenario_invalid_parameters(probe: MCPProbe) -> None:
    started = await start_session(probe, "long")
    session_id = started["session_id"]
    try:
        invalid_calls = [
            (
                "bool cursor is not an integer",
                "terminal_read",
                {"session_id": session_id, "cursor": True},
            ),
            (
                "string max_bytes is not an integer",
                "terminal_read",
                {"session_id": session_id, "max_bytes": "16"},
            ),
            (
                "string timeout_ms is not an integer",
                "terminal_start",
                {"command_id": "empty", "timeout_ms": "200"},
            ),
            (
                "bool grace_ms is not an integer",
                "terminal_terminate",
                {"session_id": session_id, "grace_ms": False},
            ),
            (
                "string close_stdin is not a boolean",
                "terminal_write",
                {"session_id": session_id, "text": "ignored", "close_stdin": "false"},
            ),
        ]
        for description, name, arguments in invalid_calls:
            require_error(probe, await probe.call(name, arguments), description)
    finally:
        await terminate_and_drain(probe, session_id)


async def scenario_concurrent_sessions(probe: MCPProbe) -> None:
    first, second = await asyncio.gather(
        start_session(probe, "interactive"), start_session(probe, "interactive")
    )
    first_id, second_id = first["session_id"], second["session_id"]
    probe.require(
        first_id != second_id,
        "concurrent starts create distinct sessions",
        first=first_id,
        second=second_id,
    )
    try:
        await asyncio.gather(
            read_until_fragments(probe, first_id, ["READY"]),
            read_until_fragments(probe, second_id, ["READY"]),
        )
        first_write, second_write = await asyncio.gather(
            probe.call("terminal_write", {"session_id": first_id, "text": "alpha\n"}),
            probe.call("terminal_write", {"session_id": second_id, "text": "βeta🙂\n"}),
        )
        require_ok(probe, first_write, "write to first concurrent session")
        require_ok(probe, second_write, "write to second concurrent session")
        _, first_records, _ = await read_until_fragments(probe, first_id, ["ECHO:alpha"])
        _, second_records, _ = await read_until_fragments(probe, second_id, ["ECHO:βeta🙂"])
        first_text = "".join(record["text"] for record in first_records)
        second_text = "".join(record["text"] for record in second_records)
        probe.require(
            "βeta🙂" not in first_text,
            "first concurrent session did not receive second input",
            text=first_text,
        )
        probe.require(
            "alpha" not in second_text,
            "second concurrent session did not receive first input",
            text=second_text,
        )
    finally:
        await asyncio.gather(
            terminate_and_drain(probe, first_id), terminate_and_drain(probe, second_id)
        )


async def scenario_timeout(probe: MCPProbe) -> None:
    started = await start_session(probe, "long", timeout_ms=250)
    session_id = started["session_id"]
    await read_until_fragments(probe, session_id, ["READY"])
    final = await wait_for_final(probe, session_id, timeout_s=6.0)
    await wait_for_output_complete(probe, session_id)
    probe.require(
        final.get("status") == "TERMINATED",
        "controller timeout terminates long fixture",
        status=final,
    )
    probe.require(
        "timeout" in str(final.get("termination_reason", "")).lower(),
        "controller records timeout as termination reason",
        status=final,
    )


async def scenario_truncation_recovery(probe: MCPProbe) -> None:
    started = await start_session(probe, "flood")
    session_id = started["session_id"]
    await wait_for_final(probe, session_id, timeout_s=15.0)
    final = await wait_for_output_complete(probe, session_id, timeout_s=15.0)
    stale = await probe.call(
        "terminal_read",
        {"session_id": session_id, "cursor": 0, "max_bytes": 65536, "wait_ms": 0},
    )
    expired = require_error(probe, stale, "read evicted flood history from cursor zero")
    error = expired["error"]
    probe.require(
        error.get("code") == "CURSOR_EXPIRED" and isinstance(error.get("base_cursor"), int),
        "expired cursor reports CURSOR_EXPIRED and a recovery base_cursor",
        error=error,
    )
    base_cursor = error["base_cursor"]
    recovered = require_ok(
        probe,
        await probe.call(
            "terminal_read",
            {
                "session_id": session_id,
                "cursor": base_cursor,
                "max_bytes": 65536,
                "wait_ms": 0,
            },
        ),
        "recover flood output from the reported base_cursor",
    )
    probe.require(
        recovered.get("base_cursor") == base_cursor
        and recovered.get("truncated") is True
        and bool(recovered.get("records")),
        "recovery cursor yields retained records with truncation metadata",
        response=recovered,
    )
    probe.require(
        "FLOOD:" in "".join(record.get("text", "") for record in recovered["records"]),
        "recovered records are actual flood fixture output",
        records=recovered["records"],
    )
    probe.require(
        final.get("output_complete") is True,
        "flood session completed output draining before truncation check",
        status=final,
    )


async def scenario_closed_stdin(probe: MCPProbe) -> None:
    started = await start_session(probe, "closed-stdin")
    session_id = started["session_id"]
    try:
        await read_until_fragments(probe, session_id, ["READY"])
        response = await probe.call(
            "terminal_write", {"session_id": session_id, "text": "must-fail\n"}
        )
        require_error(probe, response, "write to fixture that has already closed stdin")
    finally:
        await terminate_and_drain(probe, session_id)


async def scenario_utf8_decoding(probe: MCPProbe) -> None:
    split = await start_session(probe, "split-utf8")
    split_id = split["session_id"]
    await wait_for_final(probe, split_id)
    await wait_for_output_complete(probe, split_id)
    _, split_records, _ = await read_until_fragments(probe, split_id, ["SPLIT:中文🙂"])
    split_text = "".join(record["text"] for record in split_records)
    probe.require(
        "\ufffd" not in split_text,
        "incremental UTF-8 decoding preserved split Chinese/emoji without replacement",
        text=split_text,
    )

    invalid = await start_session(probe, "invalid-utf8")
    invalid_id = invalid["session_id"]
    await wait_for_final(probe, invalid_id)
    await wait_for_output_complete(probe, invalid_id)
    _, invalid_records, _ = await read_until_fragments(probe, invalid_id, ["INVALID:", "\ufffd"])
    invalid_text = "".join(record["text"] for record in invalid_records)
    probe.require(
        "\ufffd" in invalid_text,
        "invalid UTF-8 bytes are represented with replacement instead of crashing output capture",
        text=invalid_text,
    )


async def scenario_unicode_output(probe: MCPProbe) -> None:
    started = await start_session(probe, "unicode")
    session_id = started["session_id"]
    await wait_for_final(probe, session_id)
    await wait_for_output_complete(probe, session_id)
    _, records, _ = await read_until_fragments(
        probe, session_id, ["UNICODE:中文🙂", "UNICODE_ERR:雪❄️"]
    )
    streams = {record.get("stream") for record in records}
    probe.require(
        streams == {"stdout", "stderr"},
        "unicode fixture text remains readable on its original stdout/stderr streams",
        records=records,
    )


def _process_state(pid: int) -> str | None:
    """Return a short ps state, or None only once this known fixture pid is gone."""
    completed = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    state = completed.stdout.strip()
    return state or None


async def scenario_children_cleanup(probe: MCPProbe) -> None:
    started = await start_session(probe, "children")
    session_id = started["session_id"]
    _, records, _ = await read_until_fragments(probe, session_id, ["CHILD_PID="])
    joined = "".join(record["text"] for record in records)
    marker = "CHILD_PID="
    suffix = joined.split(marker, 1)[1]
    digits = "".join(character for character in suffix if character.isdigit())
    probe.require(
        digits.isdigit(), "children fixture published a numeric descendant PID", text=joined
    )
    child_pid = int(digits)
    await terminate_and_drain(probe, session_id, grace_ms=200)

    # macOS can expose a just-killed process as Z briefly.  It is never a pass
    # while present: success requires disappearance, and a RUNNING state fails.
    deadline = time.monotonic() + 5.0
    latest_state: str | None = _process_state(child_pid)
    while latest_state is not None and time.monotonic() < deadline:
        if "Z" not in latest_state:
            probe.require(
                False,
                "child descendant is not left RUNNING after process-group cleanup",
                child_pid=child_pid,
                ps_state=latest_state,
            )
        await asyncio.sleep(0.08)
        latest_state = _process_state(child_pid)
    probe.require(
        latest_state is None,
        "child descendant disappeared after any transient macOS zombie state",
        child_pid=child_pid,
        final_ps_state=latest_state,
    )


async def scenario_stdin_eof(probe: MCPProbe) -> None:
    started = await start_session(probe, "eof")
    session_id = started["session_id"]
    require_ok(
        probe,
        await probe.call(
            "terminal_write",
            {"session_id": session_id, "text": "", "close_stdin": True},
        ),
        "close stdin to deliver EOF to fixture",
    )
    final = await wait_for_final(probe, session_id)
    await wait_for_output_complete(probe, session_id)
    _, _, _ = await read_until_fragments(probe, session_id, ["EOF"])
    probe.require(
        final.get("stdin_closed") is True, "status records stdin EOF closure", status=final
    )
    probe.require(
        final.get("exit_code") == 0, "EOF fixture exits normally after stdin close", status=final
    )


async def scenario_term_escalation(probe: MCPProbe) -> None:
    started = await start_session(probe, "ignore-term")
    session_id = started["session_id"]
    await read_until_fragments(probe, session_id, ["READY"])
    final = await terminate_and_drain(probe, session_id, grace_ms=100)
    probe.require(
        final.get("status") == "TERMINATED",
        "TERM-ignoring fixture is still stopped by bounded escalation",
        status=final,
    )


SCENARIOS: dict[str, Callable[[MCPProbe], Awaitable[None]]] = {
    "handshake_schema": scenario_handshake_and_schema,
    "streaming": scenario_streaming,
    "interactive_unicode": scenario_interactive_unicode,
    "status_terminate_idempotent": scenario_status_terminate_idempotent,
    "exit7_tail": scenario_exit7_tail,
    "empty_output": scenario_empty_output,
    "invalid_parameters": scenario_invalid_parameters,
    "concurrent_sessions": scenario_concurrent_sessions,
    "timeout": scenario_timeout,
    "truncation_recovery": scenario_truncation_recovery,
    "closed_stdin": scenario_closed_stdin,
    "utf8_decoding": scenario_utf8_decoding,
    "unicode_output": scenario_unicode_output,
    "children_cleanup": scenario_children_cleanup,
    "stdin_eof": scenario_stdin_eof,
    "term_escalation": scenario_term_escalation,
}


async def run_scenarios(names: list[str]) -> Evidence:
    """Execute requested scenarios against one independently spawned MCP server."""
    evidence = Evidence()
    try:
        async with MCPProbe(evidence) as probe:
            for name in names:
                evidence.scenarios.append(name)
                await SCENARIOS[name](probe)
    except BaseException as exc:
        evidence.failure = {
            "type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exc(),
        }
    else:
        evidence.success = True
    finally:
        evidence.finished_at = _now()
    return evidence


def write_evidence(path: Path, evidence: Evidence) -> None:
    """Atomically persist observed evidence; never replace it with a success claim."""
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(evidence.as_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Required JSON evidence output path (written for both pass and failure).",
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        action="append",
        help="Run only this named scenario; repeat to select several. Defaults to all.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = parse_args(argv)
    names = arguments.scenario or list(SCENARIOS)
    evidence = asyncio.run(run_scenarios(names))
    write_evidence(arguments.output, evidence)
    if not evidence.success:
        failure = evidence.failure or {"type": "UnknownFailure", "message": "no details"}
        print(
            f"MCP verification failed: {failure['type']}: {failure['message']}\n"
            f"Evidence: {arguments.output.expanduser().resolve()}",
            file=sys.stderr,
        )
        return 1
    print(f"MCP verification passed. Evidence: {arguments.output.expanduser().resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
