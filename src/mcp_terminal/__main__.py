"""Standalone stdio entry point. Never print ordinary data to protocol stdout."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import sys
from pathlib import Path

from . import __version__
from .config import Config
from .errors import TerminalError
from .server import create_server
from .transport import run_stdio


async def serve(config: Config) -> None:
    server = create_server(config)
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopped.set)
    task = asyncio.create_task(run_stdio(server))
    stop = asyncio.create_task(stopped.wait())
    try:
        done, _ = await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        else:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    finally:
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Restricted POSIX MCP terminal server (stdio only)"
    )
    parser.add_argument("transport", nargs="?", default="stdio", choices=["stdio"])
    parser.add_argument(
        "--config", type=Path, help="Owner-controlled JSON config; omitted = safe demo profiles"
    )
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s"
    )
    try:
        config = Config.load(args.config) if args.config else Config.defaults()
        asyncio.run(serve(config))
    except TerminalError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2) from None
    except ExceptionGroup:
        error = TerminalError(
            "PROTOCOL_STREAM_FAILED",
            "Protocol stream closed after an invalid frame or transport failure",
        )
        print(json.dumps(error.to_dict()), file=sys.stderr)
        raise SystemExit(2) from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
