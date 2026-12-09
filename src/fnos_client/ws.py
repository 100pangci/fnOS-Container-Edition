# SPDX-License-Identifier: MPL-2.0
"""Minimal asyncio WebSocket client used by the fnOS login test tool.

Only the subset fnOS needs is implemented: a text/binary data channel,
continuation reassembly, ping/pong and close.  Frame encoding/decoding is
shared with the compatibility bridge so both sides of the project follow the
same limits and validation rules.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import urllib.parse
from typing import Optional, Tuple

from fnos_bridge.protocol import (
    OP_CLOSE,
    OP_CONTINUATION,
    OP_PING,
    OP_PONG,
    OP_TEXT,
    MessageAssembler,
    encode_frame,
    read_frame,
    read_http_head,
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(ConnectionError):
    """WebSocket handshake or transport failure."""


class WebSocket:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.closed = False
        self._write_lock = asyncio.Lock()

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        insecure: bool = False,
        timeout: float = 10.0,
        headers: Optional[dict] = None,
    ) -> "WebSocket":
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise WebSocketError(f"unsupported WebSocket scheme: {parts.scheme!r}")
        host = parts.hostname
        if not host:
            raise WebSocketError("WebSocket URL has no host")
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query

        context = None
        if parts.scheme == "wss":
            context = ssl.create_default_context()
            if insecure:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context), timeout
        )
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            default_origin = f"{'https' if parts.scheme == 'wss' else 'http'}://{host}:{port}"
            lines = [
                f"GET {target} HTTP/1.1",
                f"Host: {host}:{port}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
                f"Origin: {default_origin}",
            ]
            for name, value in (headers or {}).items():
                lines.append(f"{name}: {value}")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()

            response = await asyncio.wait_for(read_http_head(reader), timeout)
            if response is None:
                raise WebSocketError("no WebSocket handshake response")
            status_line = response.start_line
            pieces = status_line.split(" ", 2)
            status = int(pieces[1]) if len(pieces) > 1 and pieces[1].isdigit() else 0
            if status != 101:
                raise WebSocketError(f"WebSocket upgrade rejected: {status_line}")
            accept = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            if response.get("sec-websocket-accept") != accept:
                raise WebSocketError("invalid Sec-WebSocket-Accept")
        except BaseException:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise
        return cls(reader, writer)

    async def send_text(self, text: str) -> None:
        await self.send_frame(OP_TEXT, text.encode("utf-8"))

    async def send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            raise WebSocketError("WebSocket is closed")
        async with self._write_lock:
            self.writer.write(encode_frame(opcode, payload, fin=True, mask=True))
            await self.writer.drain()

    async def recv_message(self) -> Optional[Tuple[int, bytes]]:
        """Return one complete data message, or ``None`` when the peer closed."""
        assembler = MessageAssembler()
        while True:
            frame = await read_frame(self.reader)
            if frame is None:
                self.closed = True
                return None
            if frame.is_control:
                if frame.opcode == OP_PING:
                    await self.send_frame(OP_PONG, frame.payload)
                elif frame.opcode == OP_CLOSE:
                    try:
                        await self.send_frame(OP_CLOSE, frame.payload[:125])
                    except Exception:
                        pass
                    self.closed = True
                    return None
                continue
            if frame.opcode == OP_CONTINUATION:
                complete = assembler.feed(frame)
            else:
                complete = assembler.feed(frame)
            if complete is None:
                if frame.opcode not in (OP_CONTINUATION, OP_TEXT, 0x2):
                    continue
                continue
            return complete

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            async with self._write_lock:
                self.writer.write(encode_frame(OP_CLOSE, b"", mask=True))
                await self.writer.drain()
        except Exception:
            pass
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass