"""Current official SDK Client, independent stdio subprocess, not in-process testing."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from jsonschema import validate
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.e2e


def params():
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_terminal", "stdio"],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"},
    )


async def test_v2_real_stdio_handshake_discovery_output_schema():
    async with Client(params()) as client:
        assert client.protocol_version and client.server_info.name == "MCP Terminal Controller"
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert len(tools) == 5
        result = await client.call_tool("terminal_start", {"command_id": "exit7"})
        assert not result.is_error
        validate(result.structured_content, tools["terminal_start"].output_schema)
        sid = result.structured_content["session_id"]
        async with asyncio.timeout(5):
            while True:
                final = (
                    await client.call_tool("terminal_status", {"session_id": sid})
                ).structured_content
                if final["status"] == "EXITED":
                    break
                await asyncio.sleep(0.02)
        assert final["exit_code"] == 7 and final["output_complete"]
        read = await client.call_tool("terminal_read", {"session_id": sid})
        validate(read.structured_content, tools["terminal_read"].output_schema)
        assert "stdout-tail" in "".join(r["text"] for r in read.structured_content["records"])


async def test_v2_raw_types_unknown_params_and_error_schema():
    async with Client(params()) as client:
        for name, args in (
            ("terminal_start", {"command_id": "empty", "argv": ["unapproved"]}),
            ("terminal_read", {"session_id": "unknown", "cursor": True}),
            ("terminal_read", {"session_id": "unknown", "cursor": "0"}),
            ("terminal_status", {"session_id": "unknown"}),
            ("not-a-tool", {}),
        ):
            result = await client.call_tool(name, args)
            assert result.is_error
            assert result.structured_content["ok"] is False
            assert result.structured_content["error"]["code"] in {
                "INVALID_ARGUMENT",
                "SESSION_NOT_FOUND",
                "UNKNOWN_TOOL",
            }
