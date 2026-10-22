#!/usr/bin/env python3
"""Generate a local, absolute-path Owner configuration for this checkout.

This helper intentionally serializes Config.defaults() only.  It is not a
command-registration interface and does not allow a caller to open arbitrary
client commands.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from mcp_terminal.config import Config  # noqa: E402


def export_dataclass(value: Any) -> Any:
    """Convert dataclass fields, Path values and containers to JSON primitives."""
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: export_dataclass(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return {str(key): export_dataclass(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [export_dataclass(item) for item in value]
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Owner JSON output path (parent directories are created if necessary).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Allowed/default working root; defaults to the current working directory.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Config validates that root exists and is an allowed POSIX working directory.
    config = Config.defaults(args.root)
    payload = export_dataclass(config)

    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
