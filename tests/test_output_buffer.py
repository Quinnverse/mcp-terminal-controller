"""Unit tests for the bounded replayable terminal output buffer."""

from __future__ import annotations

import pytest

from mcp_terminal.errors import TerminalError
from mcp_terminal.output_buffer import OutputBuffer


def _error_code(exc_info: pytest.ExceptionInfo[TerminalError]) -> str:
    return exc_info.value.code


def test_empty_output_and_empty_read_keep_cursor_stable() -> None:
    buffer = OutputBuffer()

    buffer.append("stdout", "")
    page = buffer.read(cursor=0, max_bytes=4)

    assert page == {
        "records": [],
        "base_cursor": 0,
        "next_cursor": 0,
        "truncated": False,
        "has_more": False,
    }
    assert buffer.byte_size == 0
    assert buffer.record_count == 0


def test_read_is_non_consuming_and_same_cursor_can_be_retried() -> None:
    buffer = OutputBuffer()
    buffer.append("stdout", "ab")
    buffer.append("stderr", "!")

    first = buffer.read(cursor=0, max_bytes=4)
    retry = buffer.read(cursor=0, max_bytes=4)

    assert retry == first
    assert first["records"] == [
        {"cursor": 0, "stream": "stdout", "text": "a"},
        {"cursor": 1, "stream": "stdout", "text": "b"},
        {"cursor": 2, "stream": "stderr", "text": "!"},
    ]
    assert first["next_cursor"] == 3
    assert first["has_more"] is False
    assert buffer.base_cursor == 0
    assert buffer.next_cursor == 3


def test_byte_limit_evicts_history_and_expired_cursor_is_explicit() -> None:
    buffer = OutputBuffer(max_bytes=3, max_records=10)
    buffer.append("stdout", "abcd")

    assert buffer.base_cursor == 1
    assert buffer.next_cursor == 4
    assert buffer.byte_size == 3
    assert buffer.record_count == 3
    assert buffer.truncated is True

    with pytest.raises(TerminalError) as expired:
        buffer.read(cursor=0, max_bytes=4)
    assert _error_code(expired) == "CURSOR_EXPIRED"
    assert expired.value.details["base_cursor"] == 1

    page = buffer.read(cursor=1, max_bytes=4)
    assert [record["text"] for record in page["records"]] == ["b", "c", "d"]
    assert page["truncated"] is True


def test_record_limit_independently_evicts_history() -> None:
    buffer = OutputBuffer(max_bytes=100, max_records=2)
    buffer.append("stdout", "abcd")

    assert buffer.base_cursor == 2
    assert buffer.next_cursor == 4
    assert buffer.byte_size == 2
    assert buffer.record_count == 2
    assert [record["text"] for record in buffer.read(2, 4)["records"]] == ["c", "d"]


def test_unicode_code_point_records_always_progress_with_valid_budget() -> None:
    buffer = OutputBuffer()
    buffer.append("stdout", "中😀a")

    chinese = buffer.read(cursor=0, max_bytes=4)
    emoji = buffer.read(cursor=chinese["next_cursor"], max_bytes=4)
    ascii_record = buffer.read(cursor=emoji["next_cursor"], max_bytes=4)

    assert chinese["records"] == [{"cursor": 0, "stream": "stdout", "text": "中"}]
    assert chinese["next_cursor"] == 1
    assert chinese["has_more"] is True
    assert emoji["records"] == [{"cursor": 1, "stream": "stdout", "text": "😀"}]
    assert emoji["next_cursor"] == 2
    assert ascii_record["records"] == [{"cursor": 2, "stream": "stdout", "text": "a"}]
    assert ascii_record["next_cursor"] == 3
    assert ascii_record["has_more"] is False


@pytest.mark.parametrize("cursor", [-1, True, "0"])
def test_invalid_cursor_values_raise_terminal_error(cursor: object) -> None:
    buffer = OutputBuffer()

    with pytest.raises(TerminalError) as invalid:
        buffer.read(cursor=cursor, max_bytes=4)  # type: ignore[arg-type]
    assert _error_code(invalid) == "INVALID_CURSOR"


def test_future_cursor_raises_invalid_cursor() -> None:
    buffer = OutputBuffer()
    buffer.append("stdout", "x")

    with pytest.raises(TerminalError) as invalid:
        buffer.read(cursor=2, max_bytes=4)
    assert _error_code(invalid) == "INVALID_CURSOR"


@pytest.mark.parametrize("max_bytes", [3, 65_537, True, "4"])
def test_invalid_utf8_read_budget_is_rejected(max_bytes: object) -> None:
    buffer = OutputBuffer()

    with pytest.raises(TerminalError) as invalid:
        buffer.read(cursor=0, max_bytes=max_bytes)  # type: ignore[arg-type]
    assert _error_code(invalid) == "INVALID_MAX_BYTES"


def test_page_boundary_sets_has_more_without_advancing_past_omitted_record() -> None:
    buffer = OutputBuffer()
    buffer.append("stdout", "abcde")

    page = buffer.read(cursor=0, max_bytes=4)

    assert [record["text"] for record in page["records"]] == ["a", "b", "c", "d"]
    assert page["next_cursor"] == 4
    assert page["has_more"] is True
    assert [record["text"] for record in buffer.read(4, 4)["records"]] == ["e"]


def test_response_record_count_is_bounded_independently_of_payload_bytes():
    buffer = OutputBuffer()
    buffer.append("stdout", "a" * 5000)
    page = buffer.read(0, 65536)
    assert len(page["records"]) == 1024 and page["has_more"]
    assert page["next_cursor"] == 1024


def test_defensive_surrogate_is_replaced_with_encodable_text():
    buffer = OutputBuffer()
    buffer.append("stdout", "\ud800")
    assert buffer.read(0, 4)["records"][0]["text"] == "\ufffd"
    assert buffer.byte_size == 3
