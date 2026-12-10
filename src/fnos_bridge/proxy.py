# SPDX-License-Identifier: MPL-2.0
"""Loopback HTTP/WebSocket reverse proxy for the fnOS compatibility bridge.

The proxy is deliberately narrow:

* it listens on loopback only;
* it forwards normal HTTP unchanged except for connection framing;
* it rewrites only JSON-RPC replies selected by a provider;
* it never opens block devices, changes SELinux or starts a privileged helper.
"""

from __future__ import annotations

import asyncio
import sys
import time
import urllib.parse
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from .protocol import (
    OP_CLOSE,
    OP_TEXT,
    HttpHead,
    MessageAssembler,
    dumps_rpc,
    encode_frame,
    parse_rpc_request,
    parse_rpc_response,
    read_frame,
    read_http_body,
    read_http_head,
    stream_until_eof,
)
from .providers import BridgeState, ProviderRegistry

MAX_PENDING = 4096
HANDSHAKE_TIMEOUT = 15.0
ERROR_BODY_TIMEOUT = 10.0

# fnOS frontend login / session-refresh methods.  A successful response from
# one of these is the only thing that enables synthetic replies on this
# connection.
LOGIN_METHODS = {
    "user.login",
    "user.loginVerify",
    "user.loginIntl",
    "user.tokenLogin",
    "user.authToken",
}
LOGOUT_METHODS = {"user.logout"}
# Frontend session errors: 4224 triggers a token refresh, 65534 forces a
# re-login.  Synthetic metadata must stop until a login/refresh succeeds.
AUTH_ERRNOS = {4224, 65534}
# A connection that has not carried a successful upstream RPC for this long is
# treated as stale: synthetic replies are disabled and the request is forwarded
# so the real session state is observed.
AUTH_FRESH_SECONDS = 600.0


def _is_login_method(method: str) -> bool:
    if method in LOGIN_METHODS:
        return True
    return method.endswith((".login", ".loginVerify", ".loginIntl",
                             ".tokenLogin", ".authToken"))


@dataclass
class ConnectionAuth:
    """Per-WebSocket authentication state observed by the bridge.

    The bridge cannot verify fnOS' HMAC signatures itself.  It therefore only
    synthesizes read-only metadata after the upstream has demonstrably accepted
    a login/refresh on the same connection, and it forwards (rather than
    synthesizes) whenever that evidence is missing or stale.  Upstream
    authentication failures immediately disable synthesis.
    """

    authenticated: bool = False
    last_success: float = 0.0
    # fnOS sends the login credential envelope as {"req": "encrypted", ...}
    # without a top-level reqid, so it cannot be matched by reqid.  Remember
    # that an encrypted exchange is in flight and treat its successful response
    # as the login proof.
    login_pending: bool = False

    def authorized(self) -> bool:
        if not self.authenticated:
            return False
        return (time.monotonic() - self.last_success) <= AUTH_FRESH_SECONDS

    def login_success(self) -> None:
        self.authenticated = True
        self.last_success = time.monotonic()

    def upstream_success(self) -> None:
        if self.authenticated:
            self.last_success = time.monotonic()

    def reset(self) -> None:
        self.authenticated = False
        self.last_success = 0.0


def _netloc(host: str, port: int) -> str:
    """Format a host:port pair, bracketing IPv6 literals."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _status_code(head: HttpHead) -> int:
    try:
        return int(head.start_line.split(" ", 2)[1])
    except (IndexError, ValueError):
        return 0


def _reqid_key(value) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)):
        return str(value)
    return None


def _origin_allowed(origin: str, listen_host: str, listen_port: int,
                    host_header: Optional[str] = None) -> bool:
    """Accept same-origin browser requests only.

    The bridge normally listens on loopback, so loopback origins are accepted.
    When it runs inside the container behind a port publish (the default
    storage-simulation deployment), the browser talks to a LAN address the
    bridge cannot predict.  In that case the origin must exactly match the
    request ``Host`` header, which is the standard same-origin check; a
    cross-site page cannot forge either value to match the other.
    """
    try:
        parts = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.hostname is None or parts.username or parts.password:
        return False
    if host_header:
        host_parts = urllib.parse.urlsplit("//" + host_header)
        if (host_parts.hostname and
                host_parts.hostname.lower() == parts.hostname.lower()):
            try:
                origin_port = parts.port
            except ValueError:
                return False
            if origin_port is None:
                origin_port = 443 if parts.scheme == "https" else 80
            try:
                host_port = host_parts.port
            except ValueError:
                return False
            if host_port is None:
                host_port = 80
            if origin_port == host_port:
                return True
    allowed = {"127.0.0.1", "localhost", "::1"}
    allowed.add(listen_host.lower().strip("[]"))
    if parts.hostname.lower() not in allowed:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return port == listen_port


class BridgeProxy:
    def __init__(
        self,
        listen_host: str,
        listen_port: int,
        upstream_host: str,
        upstream_port: int,
        registry: ProviderRegistry,
        state: BridgeState,
        *,
        verbose: bool = False,
    ) -> None:
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.registry = registry
        self.state = state
        self.verbose = verbose
        self._server: Optional[asyncio.AbstractServer] = None

    def log(self, message: str) -> None:
        if self.verbose:
            print(f"[bridge] {message}", file=sys.stderr)

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client, self.listen_host, self.listen_port, limit=128 * 1024
        )
        addrs = ", ".join(str(sock.getsockname()[:2]) for sock in (self._server.sockets or []))
        print(
            f"fnOS Bridge 已启动：http://{_netloc(self.listen_host, self.listen_port)}/ "
            f"-> http://{self._upstream_host_header()}/  ({addrs})"
        )
        if self.state.virtual_volume:
            print(
                f"虚拟只读卷元数据：{self.state.volume_name} -> "
                f"{self.state.volume_mount} ({self.state.volume_size} bytes)"
            )
        else:
            print("虚拟卷元数据：未启用（仅模拟网络/系统信息）")
        print("按 Ctrl-C 停止。该进程只应在一次性测试部署中使用。")

    async def serve_forever(self) -> None:
        await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader, writer) -> None:
        try:
            head = await read_http_head(reader)
            if head is None:
                return
            if head.has("connection", "upgrade") and head.has("upgrade", "websocket"):
                await self._handle_websocket(reader, writer, head)
            else:
                await self._handle_http(reader, writer, head)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        except Exception as exc:  # keep one broken page from killing the proxy
            self.log(f"connection failed: {exc!r}")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _open_upstream(self):
        return await asyncio.open_connection(
            self.upstream_host, self.upstream_port, limit=128 * 1024
        )

    def _upstream_host_header(self) -> str:
        return _netloc(self.upstream_host, self.upstream_port)

    def _upstream_origin(self) -> str:
        return f"http://{self._upstream_host_header()}"

    async def _handle_http(self, reader, writer, head: HttpHead) -> None:
        up_reader, up_writer = await self._open_upstream()
        try:
            headers = head.without(
                "connection",
                "proxy-connection",
                "keep-alive",
                "upgrade",
                "te",
                "trailer",
                "expect",
            )
            headers = [
                (key, value)
                for key, value in headers
                if key.lower() not in ("host", "content-length", "transfer-encoding")
            ]
            headers.append(("Host", self._upstream_host_header()))
            # Preserve body framing explicitly.
            if head.get("content-length"):
                headers.append(("Content-Length", head.get("content-length")))
            if head.get("transfer-encoding"):
                headers.append(("Transfer-Encoding", head.get("transfer-encoding")))
            headers.append(("Connection", "close"))
            up_writer.write(head.rendered(headers))
            await up_writer.drain()
            if head.has("expect", "100-continue"):
                # The Expect header is stripped before forwarding, so answer the
                # client ourselves; otherwise it would wait forever for a 100.
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()
            await read_http_body(reader, up_writer, head)
            await up_writer.drain()

            while True:
                response = await read_http_head(up_reader)
                if response is None:
                    return
                status = _status_code(response)
                if 100 <= status < 200 and status != 101:
                    writer.write(response.rendered(response.headers))
                    await writer.drain()
                    continue
                break
            out_headers = response.without("connection", "proxy-connection", "keep-alive", "upgrade")
            out_headers.append(("Connection", "close"))
            writer.write(response.rendered(out_headers))
            await writer.drain()
            transfer = response.get("transfer-encoding").lower()
            no_body = head.method == "HEAD" or status in (204, 304) or 100 <= status < 200
            if no_body:
                pass
            elif "chunked" in transfer or response.get("content-length"):
                await read_http_body(up_reader, writer, response)
            else:
                await stream_until_eof(up_reader, writer)
            await writer.drain()
        finally:
            up_writer.close()
            try:
                await up_writer.wait_closed()
            except Exception:
                pass

    async def _handle_websocket(self, reader, writer, head: HttpHead) -> None:
        origin = head.get("origin")
        if origin and not _origin_allowed(
                origin, self.listen_host, self.listen_port, head.get("host")):
            self.log(f"rejected websocket origin {origin!r}")
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            return
        up_reader, up_writer = await self._open_upstream()
        client_write_lock = asyncio.Lock()
        pending: Dict[str, Tuple[str, Dict]] = {}
        auth = ConnectionAuth()
        try:
            headers = [
                (key, value)
                for key, value in head.headers
                if key.lower()
                not in (
                    "host",
                    "origin",
                    "connection",
                    "upgrade",
                    "proxy-connection",
                    "sec-websocket-extensions",
                )
            ]
            headers.extend(
                [
                    ("Host", self._upstream_host_header()),
                    ("Origin", self._upstream_origin()),
                    ("Connection", "Upgrade"),
                    ("Upgrade", "websocket"),
                ]
            )
            up_writer.write(head.rendered(headers))
            await up_writer.drain()

            try:
                response = await asyncio.wait_for(
                    read_http_head(up_reader), HANDSHAKE_TIMEOUT
                )
            except asyncio.TimeoutError:
                self.log("upstream websocket handshake timed out")
                return
            if response is None:
                return
            if " 101 " not in f" {response.start_line} ":
                out_headers = response.without(
                    "connection", "proxy-connection", "keep-alive", "upgrade"
                )
                out_headers.append(("Connection", "close"))
                writer.write(response.rendered(out_headers))
                await writer.drain()
                status = _status_code(response)
                transfer = response.get("transfer-encoding").lower()
                if status in (204, 304) or 100 <= status < 200:
                    pass
                elif "chunked" in transfer or response.get("content-length"):
                    await read_http_body(up_reader, writer, response)
                else:
                    try:
                        await asyncio.wait_for(
                            stream_until_eof(up_reader, writer), ERROR_BODY_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        self.log("upstream websocket error body timed out")
                await writer.drain()
                return
            writer.write(response.rendered(self._websocket_response_headers(response, upgrade=True)))
            await writer.drain()

            tasks = [
                asyncio.create_task(
                    self._pump_client_to_upstream(
                        reader, up_writer, writer, client_write_lock, pending, auth
                    )
                ),
                asyncio.create_task(
                    self._pump_upstream_to_client(
                        up_reader, writer, client_write_lock, pending, auth
                    )
                ),
            ]
            done, still_running = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in still_running:
                task.cancel()
            if still_running:
                await asyncio.gather(*still_running, return_exceptions=True)
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc and not isinstance(exc, (asyncio.CancelledError, ConnectionError)):
                    self.log(f"websocket pump failed: {exc!r}")
        finally:
            up_writer.close()
            try:
                await up_writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    def _websocket_response_headers(response: HttpHead, *, upgrade: bool):
        headers = response.without("sec-websocket-extensions", "proxy-connection")
        if upgrade:
            headers = [
                (key, value)
                for key, value in headers
                if key.lower() not in ("connection", "upgrade")
            ]
            headers.extend([("Connection", "Upgrade"), ("Upgrade", "websocket")])
        return headers

    async def _send_text(self, writer, lock: asyncio.Lock, payload: str) -> None:
        async with lock:
            writer.write(encode_frame(OP_TEXT, payload.encode("utf-8"), fin=True, mask=False))
            await writer.drain()

    async def _pump_client_to_upstream(
        self, reader, up_writer, client_writer, client_lock, pending, auth
    ) -> None:
        assembler = MessageAssembler()
        try:
            while True:
                frame = await read_frame(reader)
                if frame is None:
                    return
                if frame.is_control:
                    up_writer.write(encode_frame(frame.opcode, frame.payload, mask=True))
                    await up_writer.drain()
                    if frame.opcode == OP_CLOSE:
                        return
                    continue
                complete = assembler.feed(frame)
                if complete is None:
                    continue
                opcode, payload = complete
                if opcode == OP_TEXT:
                    text = payload.decode("utf-8", "replace")
                    request = parse_rpc_request(text)
                    method = request.get("req") if request else None
                    reqid = request.get("reqid") if request else None
                    key = _reqid_key(reqid)
                    if method == "encrypted":
                        auth.login_pending = True
                        self.log("encrypted request observed; awaiting upstream result")
                    if method and key is not None:
                        self.log(f"request {method} ({reqid})")
                        synthetic = self.registry.immediate(
                            method, request, self.state,
                            authorized=auth.authorized(),
                        )
                        if synthetic is not None:
                            for reply in synthetic:
                                await self._send_text(client_writer, client_lock, dumps_rpc(reply))
                            self.log(f"answered {method} ({reqid}) through provider")
                            continue
                        if self.registry.is_immediate(method):
                            self.log(
                                f"forwarding {method} ({reqid}) without synthesis: "
                                "no fresh authenticated upstream login"
                            )
                        if len(pending) >= MAX_PENDING:
                            pending.pop(next(iter(pending)), None)
                        pending[key] = (method, request)
                up_writer.write(encode_frame(opcode, payload, fin=True, mask=True))
                await up_writer.drain()
        finally:
            pass

    async def _pump_upstream_to_client(
        self, reader, client_writer, client_lock, pending, auth
    ) -> None:
        assembler = MessageAssembler()
        while True:
            frame = await read_frame(reader)
            if frame is None:
                return
            if frame.is_control:
                client_writer.write(encode_frame(frame.opcode, frame.payload))
                await client_writer.drain()
                if frame.opcode == OP_CLOSE:
                    return
                continue
            complete = assembler.feed(frame)
            if complete is None:
                continue
            opcode, payload = complete
            if opcode == OP_TEXT:
                text = payload.decode("utf-8", "replace")
                response = parse_rpc_response(text)
                reqid = response.get("reqid") if response else None
                key = _reqid_key(reqid)
                info = pending.get(key) if key is not None else None
                method = None
                request = {}
                if isinstance(response, dict) and isinstance(response.get("req"), str):
                    method = response["req"]
                if info is not None:
                    method = method or info[0]
                    request = info[1]
                if (isinstance(response, dict) and auth.login_pending
                        and response.get("result") in ("succ", "fail")):
                    auth.login_pending = False
                    if response.get("result") == "succ":
                        auth.login_success()
                        self.log("authenticated upstream via encrypted login")
                    else:
                        auth.reset()
                        self.log(
                            "encrypted login failed upstream; synthesis disabled"
                        )
                if method and isinstance(response, dict):
                    result = response.get("result")
                    errno = response.get("errno")
                    if result == "fail" and errno in AUTH_ERRNOS:
                        if auth.authenticated:
                            self.log(
                                f"session rejected upstream (errno={errno}); "
                                "synthetic replies disabled"
                            )
                        auth.reset()
                    elif result == "succ" and _is_login_method(method):
                        auth.login_success()
                        self.log(f"authenticated upstream via {method}")
                    elif result == "succ" and method in LOGOUT_METHODS:
                        auth.reset()
                    elif result == "succ":
                        auth.upstream_success()
                    if result == "fail":
                        self.log(
                            f"upstream fail {method} errno={errno} "
                            f"errmsg={response.get('errmsg', '')!r}"
                        )
                    patched = self.registry.transform(method, request, response, self.state)
                    if patched is not None:
                        if patched.get("result") == "fail":
                            self.log(f"still failing after transform {method}")
                        payload = dumps_rpc(patched).encode("utf-8")
                if key is not None and isinstance(response, dict) and "result" in response:
                    pending.pop(key, None)
            client_writer.write(encode_frame(opcode, payload, fin=True, mask=False))
            await client_writer.drain()