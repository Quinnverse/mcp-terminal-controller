"""End-to-end MCP client tests; every scenario spawns a fresh stdio server process.

These tests deliberately reuse only the external-client probe in
``scripts.verify_mcp``.  They do not import SessionManager or invoke server
methods directly, so a passing test demonstrates the actual MCP handshake and
tool wire protocol of ``python -m mcp_terminal stdio``.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
for candidate in (str(PROJECT_ROOT), str(SOURCE_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

# The project declares MCP as a dependency.  Skipping only when that external
# dependency has not been installed keeps a bare source checkout importable;
# once MCP exists, a missing/broken server must fail rather than being skipped.
pytest.importorskip("mcp", reason="official MCP client dependency is not installed")

from scripts.verify_mcp import run_scenarios  # noqa: E402

pytestmark = pytest.mark.e2e


def _evidence_for(scenario: str):
    """Run exactly one scenario against its own independently spawned server."""
    evidence = asyncio.run(run_scenarios([scenario]))
    assert evidence.scenarios == [scenario]
    assert evidence.success, json.dumps(evidence.as_dict(), ensure_ascii=False, indent=2)
    assert evidence.failure is None
    assert evidence.protocol_version
    assert any(call.method == "initialize" for call in evidence.calls)
    return evidence


def test_mcp_handshake_and_five_tool_schemas() -> None:
    evidence = _evidence_for("handshake_schema")
    assert {tool["name"] for tool in evidence.tools} == set(
        {
            "terminal_start",
            "terminal_read",
            "terminal_write",
            "terminal_status",
            "terminal_terminate",
        }
    )


def test_mcp_real_continuous_stdout_stderr_read_in_parts() -> None:
    evidence = _evidence_for("streaming")
    reads = [call for call in evidence.calls if call.method == "terminal_read"]
    assert len(reads) >= 2


def test_mcp_interactive_unicode_input_and_echo() -> None:
    _evidence_for("interactive_unicode")


def test_mcp_status_terminate_and_idempotent_termination() -> None:
    _evidence_for("status_terminate_idempotent")


def test_mcp_exit7_keeps_tail_output() -> None:
    _evidence_for("exit7_tail")


def test_mcp_empty_output_has_no_synthetic_records() -> None:
    _evidence_for("empty_output")


def test_mcp_invalid_parameters_reject_bool_and_numeric_strings() -> None:
    _evidence_for("invalid_parameters")


def test_mcp_two_sessions_are_concurrent_and_isolated() -> None:
    _evidence_for("concurrent_sessions")


def test_mcp_controller_timeout_terminates_real_process() -> None:
    _evidence_for("timeout")


def test_mcp_buffer_truncation_reports_recovery_cursor() -> None:
    _evidence_for("truncation_recovery")


def test_mcp_write_rejects_child_that_closed_stdin() -> None:
    _evidence_for("closed_stdin")


def test_mcp_incremental_utf8_and_invalid_bytes() -> None:
    _evidence_for("utf8_decoding")


def test_mcp_unicode_fixture_preserves_stdout_and_stderr() -> None:
    _evidence_for("unicode_output")


def test_mcp_termination_reaps_known_child_process() -> None:
    _evidence_for("children_cleanup")


def test_mcp_close_stdin_delivers_eof_to_process() -> None:
    _evidence_for("stdin_eof")


def test_mcp_term_escalation_stops_term_ignoring_process() -> None:
    _evidence_for("term_escalation")


def test_verify_script_runs_from_an_unrelated_current_directory(tmp_path: Path) -> None:
    """The CLI derives project paths from its own location, not the caller's cwd."""
    output = tmp_path / "evidence.json"
    command = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "verify_mcp.py"),
        "--output",
        str(output),
        "--scenario",
        "handshake_schema",
    ]
    environment = {"PATH": "/usr/bin:/bin"}
    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["success"] is True
    assert evidence["scenarios"] == ["handshake_schema"]
    assert evidence["protocol_version"]
    assert len(evidence["tools"]) == 5
    assert any(call["method"] == "tools/list" for call in evidence["calls"])
