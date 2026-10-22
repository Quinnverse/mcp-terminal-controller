"""The official MCP SDK owns handshake, discovery, schemas and stdio framing."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import anyio
from jsonschema import Draft202012Validator
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StrictBool, StrictInt, StrictStr

from . import __version__
from .config import Config
from .errors import TerminalError
from .sessions import SessionManager

ID = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Cursor = Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]
ReadBytes = Annotated[StrictInt, Field(ge=4, le=65536)]
Wait = Annotated[StrictInt, Field(ge=0, le=2000)]
Timeout = Annotated[StrictInt, Field(ge=100, le=3600000)]
Directory = Annotated[StrictStr, Field(min_length=1, max_length=4096)]
Environment = Annotated[
    dict[StrictStr, Annotated[StrictStr, Field(max_length=4096)]], Field(max_length=32)
]
InputText = Annotated[StrictStr, Field(max_length=1048576)]


def error_result(error: TerminalError) -> CallToolResult:
    payload = error.to_dict()
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=True,
    )


async def _result(awaitable) -> dict[str, Any]:
    try:
        return await awaitable
    except TerminalError as exc:
        return error_result(exc)


def create_server(config: Config) -> MCPServer:
    validators = {}

    async def validate_raw(ctx, call_next):
        if ctx.method == "tools/call":
            params = ctx.params
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return error_result(TerminalError("INVALID_ARGUMENT", "Tool name is required"))
            name = params["name"]
            if not validators:
                for tool in await mcp.list_tools():
                    schema = dict(tool.input_schema)
                    schema["additionalProperties"] = False
                    validators[tool.name] = Draft202012Validator(schema)
            if name not in validators:
                return error_result(TerminalError("UNKNOWN_TOOL", "Tool is not registered"))
            arguments = params.get("arguments", {})
            if not validators[name].is_valid(arguments):
                # Do not expose jsonschema/Pydantic errors containing the caller's raw values.
                return error_result(
                    TerminalError("INVALID_ARGUMENT", "Arguments do not match tool schema")
                )
        return await call_next(ctx)

    @asynccontextmanager
    async def lifespan(server: MCPServer) -> AsyncIterator[SessionManager]:
        manager = SessionManager(config)
        try:
            yield manager
        finally:
            # SDK shutdown runs inside an AnyIO cancellation scope. Cleanup must survive it.
            with anyio.CancelScope(shield=True):
                await manager.close()

    mcp = MCPServer(
        "MCP Terminal Controller",
        version=__version__,
        lifespan=lifespan,
        log_level="WARNING",
        instructions="Restricted real POSIX process sessions. Use approved command_id profiles only. "
        "Read incrementally using next_cursor; CURSOR_EXPIRED means a visible output gap. "
        "Pipes are not a PTY. No arbitrary shell, remote access, or restart recovery.",
        middleware=[validate_raw],
    )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    async def terminal_start(
        command_id: ID,
        ctx: Context[SessionManager],
        cwd: Directory | None = None,
        env: Environment | None = None,
        timeout_ms: Timeout | None = None,
    ) -> dict[str, Any]:
        """Start a real approved process and immediately return its persistent session ID.

        Default profiles: stream, interactive, long, unicode, flood, exit7, empty, children,
        closed-stdin, split-utf8, invalid-utf8, eof, ignore-term. Owner config replaces profiles.
        No client argv or shell substitution is accepted. cwd must remain under approved roots.
        """
        return await _result(
            ctx.request_context.lifespan_context.start(command_id, cwd, env, timeout_ms)
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True, idempotent_hint=True, open_world_hint=False
        )
    )
    async def terminal_read(
        session_id: ID,
        ctx: Context[SessionManager],
        cursor: Cursor = 0,
        max_bytes: ReadBytes = 65536,
        wait_ms: Wait = 0,
    ) -> dict[str, Any]:
        """Read non-consuming output records starting at cursor, with a bounded optional wait.

        Cursor is an absolute record sequence, not a byte index. Continue with next_cursor.
        Old cursors return CURSOR_EXPIRED with base_cursor, never silent loss. stdout/stderr
        retain stream labels. output_complete only becomes true after tail output is drained.
        """
        return await _result(
            ctx.request_context.lifespan_context.read(session_id, cursor, max_bytes, wait_ms)
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    async def terminal_write(
        session_id: ID,
        text: InputText,
        ctx: Context[SessionManager],
        close_stdin: StrictBool = False,
    ) -> dict[str, Any]:
        """Write exact UTF-8 text to the running process; append newline yourself if needed.

        Optionally close stdin after writing. accepted_bytes means transport acceptance, not
        application acknowledgement. Never retry blindly after INPUT_BACKPRESSURE.
        """
        return await _result(
            ctx.request_context.lifespan_context.write(session_id, text, close_stdin)
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True, idempotent_hint=True, open_world_hint=False
        )
    )
    async def terminal_status(session_id: ID, ctx: Context[SessionManager]) -> dict[str, Any]:
        """Query lifecycle, real exit code/signal, termination reason and output availability."""
        return await _result(ctx.request_context.lifespan_context.status(session_id))

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
        )
    )
    async def terminal_terminate(
        session_id: ID, ctx: Context[SessionManager], grace_ms: Wait = 500
    ) -> dict[str, Any]:
        """Idempotently terminate the session process group: TERM, grace, KILL, confirm exit.

        Final output and status remain readable for the configured retention interval.
        """
        return await _result(ctx.request_context.lifespan_context.terminate(session_id, grace_ms))

    return mcp
