"""Stable, safe application errors; raw OS exception messages are never returned."""

from typing import Any


class TerminalError(Exception):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message, **self.details}}


def integer(value: object, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise TerminalError("INVALID_ARGUMENT", f"{name} must be an integer in [{low}, {high}]")
    return value


def string(value: object, name: str, maximum: int = 4096) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or len(value) > maximum:
        raise TerminalError(
            "INVALID_ARGUMENT", f"{name} must be a non-empty bounded string without NUL"
        )
    return value
