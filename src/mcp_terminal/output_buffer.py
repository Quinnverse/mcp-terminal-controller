"""Bounded, replayable output storage for terminal sessions.

The buffer deliberately stores one Unicode code point per record.  A UTF-8
code point occupies at most four bytes, so every valid read budget can return
at least one retained record rather than getting stuck behind an oversized
chunk.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import islice

from .errors import TerminalError

_MIN_READ_BYTES = 4
_MAX_READ_BYTES = 65_536
_MAX_PAGE_RECORDS = 1024
_STREAMS = frozenset(("stdout", "stderr"))


@dataclass(frozen=True, slots=True)
class _OutputRecord:
    """A single replayable output code point and its precomputed UTF-8 size."""

    cursor: int
    stream: str
    text: str
    byte_size: int


class OutputBuffer:
    """A bounded, non-consuming output log with absolute record cursors.

    ``base_cursor`` identifies the first retained record and ``next_cursor``
    is the cursor assigned to the next appended record.  Cursors never reset
    when records are evicted, allowing callers to distinguish an expired
    cursor from an empty buffer.
    """

    def __init__(self, max_bytes: int = 1_048_576, max_records: int = 65_536) -> None:
        if not _is_plain_int(max_bytes) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        if not _is_plain_int(max_records) or max_records <= 0:
            raise ValueError("max_records must be a positive integer")

        self._max_bytes = max_bytes
        self._max_records = max_records
        self._records: deque[_OutputRecord] = deque()
        self._base_cursor = 0
        self._next_cursor = 0
        self._byte_size = 0
        self._truncated = False

    @property
    def base_cursor(self) -> int:
        """The absolute cursor of the first retained record."""

        return self._base_cursor

    @property
    def next_cursor(self) -> int:
        """The absolute cursor to use for the next appended record."""

        return self._next_cursor

    @property
    def byte_size(self) -> int:
        """Total UTF-8 payload bytes held by retained records."""

        return self._byte_size

    @property
    def record_count(self) -> int:
        """Number of retained records."""

        return len(self._records)

    @property
    def truncated(self) -> bool:
        """Whether at least one historical record has been evicted."""

        return self._truncated

    def append(self, stream: str, text: str) -> None:
        """Append output without retaining more than either configured limit.

        Empty output intentionally creates no record.  Splitting on Python
        Unicode code points also preserves stream boundaries while ensuring a
        record's UTF-8 payload is no larger than four bytes for normal text.
        """

        if stream not in _STREAMS:
            raise ValueError("stream must be 'stdout' or 'stderr'")
        if not isinstance(text, str):
            raise TypeError("text must be a string")

        for code_point in text:
            if 0xD800 <= ord(code_point) <= 0xDFFF:
                code_point = "\ufffd"
            size = _utf8_byte_size(code_point)
            self._records.append(
                _OutputRecord(
                    cursor=self._next_cursor,
                    stream=stream,
                    text=code_point,
                    byte_size=size,
                )
            )
            self._next_cursor += 1
            self._byte_size += size
            self._evict_excess()

    def read(self, cursor: int, max_bytes: int) -> dict:
        """Read retained records from ``cursor`` without consuming them.

        The returned ``next_cursor`` is the cursor after the final returned
        record; it remains equal to ``cursor`` if there is nothing to return.
        """

        self._validate_cursor(cursor)
        self._validate_max_bytes(max_bytes)

        if cursor < self._base_cursor:
            raise TerminalError(
                "CURSOR_EXPIRED",
                "cursor refers to output that has been evicted",
                base_cursor=self._base_cursor,
            )
        if cursor > self._next_cursor:
            raise TerminalError(
                "INVALID_CURSOR",
                "cursor is beyond the end of available output",
                base_cursor=self._base_cursor,
                next_cursor=self._next_cursor,
            )

        records: list[dict[str, int | str]] = []
        used_bytes = 0
        next_cursor = cursor
        has_more = False

        # deque has efficient append/popleft behavior.  islice skips directly
        # to the requested retained offset and scans only as far as this page
        # (plus the first record that establishes has_more), not all history.
        offset = cursor - self._base_cursor
        for record in islice(self._records, offset, None):
            if used_bytes + record.byte_size > max_bytes or len(records) >= _MAX_PAGE_RECORDS:
                has_more = True
                break
            records.append(
                {
                    "cursor": record.cursor,
                    "stream": record.stream,
                    "text": record.text,
                }
            )
            used_bytes += record.byte_size
            next_cursor = record.cursor + 1

        return {
            "records": records,
            "base_cursor": self._base_cursor,
            "next_cursor": next_cursor,
            "truncated": self._truncated,
            "has_more": has_more,
        }

    def _evict_excess(self) -> None:
        """Evict oldest records until both independent limits are satisfied."""

        while self._records and (
            self._byte_size > self._max_bytes or len(self._records) > self._max_records
        ):
            evicted = self._records.popleft()
            self._byte_size -= evicted.byte_size
            self._base_cursor = evicted.cursor + 1
            self._truncated = True

    @staticmethod
    def _validate_cursor(cursor: int) -> None:
        if not _is_plain_int(cursor) or cursor < 0:
            raise TerminalError(
                "INVALID_CURSOR",
                "cursor must be a non-negative integer",
            )

    @staticmethod
    def _validate_max_bytes(max_bytes: int) -> None:
        if (
            not _is_plain_int(max_bytes)
            or max_bytes < _MIN_READ_BYTES
            or max_bytes > _MAX_READ_BYTES
        ):
            raise TerminalError(
                "INVALID_MAX_BYTES",
                "max_bytes must be an integer between 4 and 65536",
                min_bytes=_MIN_READ_BYTES,
                max_bytes=_MAX_READ_BYTES,
            )


def _is_plain_int(value: object) -> bool:
    """Return true for int values while rejecting bool's implicit int subtype."""

    return isinstance(value, int) and not isinstance(value, bool)


def _utf8_byte_size(code_point: str) -> int:
    """Return encoded UTF-8 size, handling accidental lone surrogates safely."""

    try:
        return len(code_point.encode("utf-8"))
    except UnicodeEncodeError:
        # Output normally comes from an incremental decoder and contains no
        # surrogate code points.  Replacement keeps this defensive path
        # bounded and consistent with an encodable textual response.
        return len(code_point.encode("utf-8", errors="replace"))
