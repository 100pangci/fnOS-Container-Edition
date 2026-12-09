# SPDX-License-Identifier: MPL-2.0
"""Small HTTP/WebSocket primitives used by the fnOS compatibility bridge.

The bridge deliberately depends only on the Python standard library.  It is a
loopback reverse proxy: browsers talk to it instead of the fnOS HTTP port, and
selected JSON-RPC replies are rewritten or synthesised before they reach the
page.  No fnOS binary is modified and no block device is touched.
"""

from __future__ import annotations

import json
import os
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

MAX_HEAD = 64 * 1024
MAX_MESSAGE = 64 * 1024 * 1024

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


@dataclass
class HttpHead:
    start_line: str
    headers: List[Tuple[str, str]]
    body_rest: bytes = b""

    @property
    def method(self) -> str:
        return self.start_line.split(" ", 1)[0]

    @property
    def path(self) -> str:
        parts = self.start_line.split(" ")
        return parts[1] if len(parts) > 1 else "/"

    def get(self, name: str) -> str:
        wanted = name.lower()
        for key, value in self.headers:
            if key.lower() == wanted:
                return value
        return ""

    def has(self, name: str, token: str) -> bool:
        return token.lower() in self.get(name).lower()

    def without(self, *names: str) -> List[Tuple[str, str]]:
        drop = {name.lower() for name in names}
        return [(key, value) for key, value in self.headers if key.lower() not in drop]

    def rendered(self, headers: Optional[List[Tuple[str, str]]] = None) -> bytes:
        lines = [self.start_line]
        for key, value in headers if headers is not None else self.headers:
            lines.append(f"{key}: {value}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def read_http_head(reader) -> Optional[HttpHead]:
    """Read one HTTP request/response head from *reader*."""
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio_errors():
        return None
    if len(raw) > MAX_HEAD:
        return None
    try:
        text = raw.decode("latin-1")
    except UnicodeDecodeError:
        return None
    lines = text[:-4].split("\r\n")
    if not lines or not lines[0]:
        return None
    headers: List[Tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers.append((name.strip(), value.strip()))
    return HttpHead(lines[0], headers)


async def read_http_body(reader, writer, head: HttpHead) -> None:
    """Stream an HTTP body from *reader* to *writer*, honouring framing."""
    transfer = head.get("transfer-encoding").lower()
    if "chunked" in transfer:
        while True:
            line = await reader.readline()
            if not line:
                return
            writer.write(line)
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                raise ConnectionError("malformed chunk size")
            if size < 0:
                raise ConnectionError("negative chunk size")
            if size == 0:
                while True:
                    trailer = await reader.readline()
                    if not trailer:
                        return
                    writer.write(trailer)
                    if trailer in (b"\r\n", b"\n"):
                        return
            remaining = size
            while remaining:
                chunk = await reader.read(min(65536, remaining))
                if not chunk:
                    raise ConnectionError("truncated chunk body")
                writer.write(chunk)
                await writer.drain()
                remaining -= len(chunk)
            trailer = await reader.readexactly(2)
            writer.write(trailer)
        return

    length = head.get("content-length")
    if length:
        try:
            remaining = int(length)
        except ValueError:
            return
        while remaining > 0:
            chunk = await reader.read(min(65536, remaining))
            if not chunk:
                raise ConnectionError("truncated content-length body")
            writer.write(chunk)
            await writer.drain()
            remaining -= len(chunk)


async def stream_until_eof(reader, writer) -> None:
    while True:
        chunk = await reader.read(65536)
        if not chunk:
            return
        writer.write(chunk)
        await writer.drain()


@dataclass
class WsFrame:
    fin: bool
    opcode: int
    payload: bytes
    masked: bool = False

    @property
    def is_control(self) -> bool:
        return (self.opcode & 0x8) != 0


def encode_frame(opcode: int, payload: bytes, *, fin: bool = True, mask: bool = False) -> bytes:
    if len(payload) > MAX_MESSAGE:
        raise ValueError("websocket payload too large")
    first = (0x80 if fin else 0) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first, (0x80 if mask else 0) | length)
    elif length < 65536:
        header = struct.pack("!BBH", first, (0x80 if mask else 0) | 126, length)
    else:
        header = struct.pack("!BBQ", first, (0x80 if mask else 0) | 127, length)
    if not mask:
        return header + payload
    key = os.urandom(4)
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return header + key + masked


async def read_frame(reader) -> Optional[WsFrame]:
    try:
        first, second = await reader.readexactly(2)
    except asyncio_errors():
        return None
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    if length > MAX_MESSAGE:
        return None
    if (opcode & 0x8) and (not fin or length > 125):
        return None
    key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length else b""
    if masked:
        payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return WsFrame(fin=fin, opcode=opcode, payload=payload, masked=masked)


class MessageAssembler:
    """Reassembles one fragmented data message; control frames pass through."""

    def __init__(self) -> None:
        self._opcode: Optional[int] = None
        self._parts: List[bytes] = []
        self._size = 0

    def feed(self, frame: WsFrame) -> Optional[Tuple[int, bytes]]:
        if frame.is_control:
            return None
        if frame.opcode == OP_CONTINUATION:
            if self._opcode is None:
                return None
            self._parts.append(frame.payload)
            self._size += len(frame.payload)
        else:
            self._opcode = frame.opcode
            self._parts = [frame.payload]
            self._size = len(frame.payload)
        if self._size > MAX_MESSAGE:
            self._opcode = None
            self._parts = []
            self._size = 0
            return None
        if not frame.fin:
            return None
        opcode = self._opcode
        payload = b"".join(self._parts)
        self._opcode = None
        self._parts = []
        self._size = 0
        return opcode, payload


def parse_rpc_request(text: str) -> Optional[Dict]:
    """Parse a signed or unsigned fnOS RPC request.

    Signed requests prepend a base64 HMAC (44 characters for SHA-256) to the
    JSON object.  We only need the JSON envelope for reqid/method routing; the
    original bytes are forwarded untouched when no override applies.
    """
    start = text.find("{")
    if start < 0:
        return None
    try:
        value = json.loads(text[start:])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def parse_rpc_response(text: str) -> Optional[Dict]:
    start = text.find("{")
    if start < 0:
        return None
    try:
        value = json.loads(text[start:])
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def dumps_rpc(value: Dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def asyncio_errors():
    """Return the exception tuple that means a closed/short asyncio stream."""
    import asyncio

    return (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError)