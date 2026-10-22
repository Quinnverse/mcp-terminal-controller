"""Cancellable POSIX stdio adapter for the pinned official MCP SDK.

SDK 2.3.0's default stdio reader blocks in a worker-thread readline; cancelling it
while the host keeps stdin open can hang SIGTERM shutdown. These file-like streams
use asyncio fd readiness instead. The official stdio_server still owns parsing,
serialization, framing and SessionMessage conversion. One pinned internal access
(_lowlevel_server) is isolated here and regression-tested over the real wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from contextlib import asynccontextmanager

from mcp.server.stdio import stdio_server

MAX_LINE_BYTES = 1048576


class PipeInput:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buffer = bytearray()
        self.eof = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                if end + 1 > MAX_LINE_BYTES:
                    raise ValueError("MCP stdio input exceeds line limit")
                result = bytes(self.buffer[: end + 1])
                del self.buffer[: end + 1]
                return result.decode("utf-8", errors="replace")
            if self.eof:
                if self.buffer:
                    result = bytes(self.buffer)
                    self.buffer.clear()
                    return result.decode("utf-8", errors="replace")
                raise StopAsyncIteration
            if len(self.buffer) > MAX_LINE_BYTES:
                raise ValueError("MCP stdio input exceeds line limit")
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                await readiness(self.fd, writing=False)
                continue
            if chunk:
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_LINE_BYTES and b"\n" not in self.buffer[:MAX_LINE_BYTES]:
                    raise ValueError("MCP stdio input exceeds line limit")
            else:
                self.eof = True


class PipeOutput:
    def __init__(self, fd: int) -> None:
        self.fd = fd

    async def write(self, text: str) -> None:
        data = text.encode("utf-8")
        view = memoryview(data)
        while view:
            try:
                count = os.write(self.fd, view)
            except BlockingIOError:
                await readiness(self.fd, writing=True)
                continue
            view = view[count:]

    async def flush(self) -> None:
        return None


async def readiness(fd: int, writing: bool) -> None:
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def ready():
        if not future.done():
            future.set_result(None)

    add = loop.add_writer if writing else loop.add_reader
    remove = loop.remove_writer if writing else loop.remove_reader
    add(fd, ready)
    try:
        await future
    finally:
        remove(fd)


@asynccontextmanager
async def pipe_stdio():
    input_fd, output_fd = os.dup(0), os.dup(1)
    input_blocking, output_blocking = os.get_blocking(0), os.get_blocking(1)
    try:
        os.set_blocking(input_fd, False)
        os.set_blocking(output_fd, False)
        async with stdio_server(stdin=PipeInput(input_fd), stdout=PipeOutput(output_fd)) as streams:
            yield streams
    finally:
        for fd in (input_fd, output_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
        os.set_blocking(0, input_blocking)
        os.set_blocking(1, output_blocking)


async def run_stdio(server) -> None:
    async with pipe_stdio() as (read_stream, write_stream):
        protocol_server = server._lowlevel_server
        await protocol_server.run(
            read_stream, write_stream, protocol_server.create_initialization_options()
        )
