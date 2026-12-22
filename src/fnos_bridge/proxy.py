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

# fnOS frontend login / session-refresh methods.  This set is exact on
# purpose: matching a method suffix would let any RPC ending in ".login"
# establish authentication.  The frontend encrypts exactly these methods
# (observed in index-D1auxRov.js) and all of them are authenticated here.
LOGIN_METHODS = frozenset({
    "user.login",
    "user.loginVerify",
    "user.loginIntl",
    "user.tokenLogin",
    "user.authToken",
    "user.2fa.loginVerify",
    "user.2fa.resetPassword",
})
LOGOUT_METHODS = frozenset({"user.logout"})
# Responses that carry the visible subject identity used to authorize
# user-scoped storage synthesis.
IDENTITY_METHODS = frozenset({"user.info", "user.isAdmin"})
# Frontend session errors: 4224 triggers a token refresh, 65534 forces a
# re-login.  Synthetic metadata must stop until a login/refresh succeeds.
AUTH_ERRNOS = {4224, 65534}
# Methods whose upstream handler is expected to fail inside the container
# because it asks for hardware the host does not expose (trim, reserved
# partition).  For these, a non-auth upstream failure is the normal outcome
# and the synthetic reply completes the missing data.  Every other synthetic
# method is only answered after the upstream itself returns success, so an
# upstream that rejects the request (wrong signature, expired session) never
# receives fabricated data.
SYNTHESIZE_ON_FAILURE = frozenset({
    "appcgi.sysinfo.getNetInfo",
    "appcgi.sysinfo.getTrimDisk",
    "appcgi.sysinfo.getTrimMachineFeature",
    "appcgi.sysinfo.getReservedPartition",
})


async def refresh_user_directories():
    """Wait for a local database refresh, without passing user-controlled data."""
    async def refresh():
        reader, writer = await asyncio.open_unix_connection("/run/fnos-volume-access/refresh.sock")
        try:
            await reader.read(1)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        await asyncio.wait_for(refresh(), timeout=2)
    except (OSError, asyncio.TimeoutError):
        # The native handler always runs and owns the response.
        pass


def _is_login_method(method: str) -> bool:
    return method in LOGIN_METHODS


def synthetic_release_verdict(response, method, authorized: bool) -> str:
    """Decide a deferred synthetic reply from the upstream verdict.

    ``send``    release the synthetic replies (upstream accepted the request,
                or the handler is expected to fail for missing hardware)
    ``wait``    the frame has no verdict yet (observable update); keep the
                client waiting for the result-bearing frame
    ``forward`` forward the upstream frame and never fabricate data

    A wrong signature, an expired token or any other authentication failure
    takes the ``forward`` branch, so synthetic metadata is only ever produced
    after fnOS itself accepted the same request.
    """
    if not isinstance(response, dict) or "result" not in response:
        return "wait"
    result = response.get("result")
    errno = response.get("errno")
    accepted = result == "succ" or (
        result == "fail"
        and errno not in AUTH_ERRNOS
        and method in SYNTHESIZE_ON_FAILURE
    )
    if accepted and authorized:
        return "send"
    return "forward"


def encrypted_login_verdict(response, key, info, auth):
    """Classify an upstream response as the encrypted login verdict.

    Returns ``"succ"``, ``"fail"`` or ``None`` (not the login response).  The
    encrypted request carries no outer reqid, so the only strictly attributable
    login response is one whose reqid is unknown to the bridge.  A response for
    a known forwarded request is never login proof, even if a concurrent
    request succeeded.  A successful verdict additionally needs the encrypted
    login payload (``aes``), a login request name, or a token.
    """
    if not isinstance(response, dict) or not auth.login_pending:
        return None
    result = response.get("result")
    if result not in ("succ", "fail"):
        return None
    if key is not None and info is not None:
        return None
    if result == "fail":
        return "fail"
    proof = (
        _is_login_method(str(response.get("req") or "")) or
        isinstance(response.get("aes"), str) or
        isinstance(response.get("token"), str)
    )
    return "succ" if proof else None


@dataclass
class ConnectionAuth:
    """Per-WebSocket authentication and identity state.

    The bridge cannot verify fnOS' HMAC signatures itself and cannot decrypt
    the login response (the AES key is generated by the browser).  It only
    synthesizes metadata after the upstream has accepted a login on the same
    connection, and it associates the encrypted login response strictly:

    * the encrypted login request is the only request whose inner reqid the
      bridge never sees, so a successful response carrying an unknown reqid is
      the login response;
    * a successful login response must additionally carry the AES payload
      (``aes``) or a login method name, otherwise a concurrent request's
      success is not accepted as proof;
    * there is no fixed freshness window.  Session expiry, logout and token
      revocation are observed from the upstream and disable synthesis
      immediately.  Every synthetic method is forwarded upstream first, and
      its reply is released only after the upstream accepts the same request,
      so an expired session or a wrong signature is never masked by
      fabricated metadata.

    ``uid`` and ``admin`` are learned from a successful ``user.info`` response
    on the same connection (and from top-level login fields when present).
    Until they are known, user-scoped storage responses are not synthesized.
    """

    authenticated: bool = False
    login_pending: bool = False
    uid: Optional[int] = None
    admin: Optional[bool] = None

    def authorized(self) -> bool:
        return self.authenticated

    def context(self) -> dict:
        return {
            "uid": self.uid,
            "admin": self.admin,
            "authenticated": self.authenticated,
        }

    def login_success(self) -> None:
        self.authenticated = True

    def reset(self) -> None:
        self.authenticated = False
        self.uid = None
        self.admin = None

    def learn_identity(self, payload: dict) -> None:
        """Record the subject identity from a visible upstream payload.

        fnOS wraps the visible subject differently across versions and
        endpoints (``data``, ``userInfo``, ``data.userInfo``).  Scan a small
        bounded set of mappings instead of assuming one exact shape; an
        unrecognised payload leaves the previous identity untouched.
        """
        if not isinstance(payload, dict):
            return
        queue = [payload]
        seen = set()
        while queue and len(seen) < 8:
            source = queue.pop(0)
            if id(source) in seen:
                continue
            seen.add(id(source))
            uid = source.get("uid")
            if isinstance(uid, int) and not isinstance(uid, bool) and uid >= 0:
                self.uid = uid
            for key in ("admin", "isAdmin", "is_admin"):
                value = source.get(key)
                if isinstance(value, bool):
                    self.admin = value
                elif isinstance(value, int) and value in (0, 1):
                    self.admin = bool(value)
            groups = source.get("groups")
            if isinstance(groups, list) and self.admin is None:
                # fnOS reports the administrators group as gid 0 in the
                # observed user.info payload; keep this only as a hint.
                if any(isinstance(g, int) and g == 0 for g in groups):
                    self.admin = True
            for key in ("data", "userInfo", "user", "info"):
                nested = source.get(key)
                if isinstance(nested, dict) and id(nested) not in seen:
                    queue.append(nested)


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
        browser_host = "localhost" if self.listen_host == "127.0.0.1" else self.listen_host
        print(
            f"fnOS Bridge 已启动：http://{_netloc(browser_host, self.listen_port)}/ "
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
                        reader, up_writer, pending, auth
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
        self, reader, up_writer, pending, auth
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
                        if method == "stor.setUserStorage" and auth.authorized() and auth.admin:
                            await refresh_user_directories()
                        synthetic = self.registry.immediate(
                            method, request, self.state,
                            authorized=auth.authorized(),
                            context=auth.context(),
                        )
                        if synthetic is not None:
                            self.log(
                                f"deferring synthetic {method} ({reqid}) until "
                                "the upstream accepts the request"
                            )
                        elif self.registry.is_immediate(method):
                            self.log(
                                f"forwarding {method} ({reqid}) without synthesis: "
                                "no fresh authenticated upstream login or no "
                                "authorization for this subject"
                            )
                        if len(pending) >= MAX_PENDING:
                            pending.pop(next(iter(pending)), None)
                        pending[key] = {
                            "method": method,
                            "request": request,
                            "synthetic": synthetic,
                            "sent": False,
                        }
                # Every request is still forwarded upstream.  A synthesized
                # reply is not written to the client yet: the upstream must
                # see the same request first.  That round trip is what proves
                # the request was accepted by fnOS (valid signature, live
                # session, authorized subject); only then is the synthetic
                # data released.  A rejection is forwarded verbatim instead.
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
            suppress = False
            if opcode == OP_TEXT:
                text = payload.decode("utf-8", "replace")
                response = parse_rpc_response(text)
                reqid = response.get("reqid") if response else None
                key = _reqid_key(reqid)
                info = pending.get(key) if key is not None else None
                if info is not None and info.get("synthetic") is not None \
                        and info.get("done"):
                    # Trailing observable frame for a request the client has
                    # already received (synthetic or genuine failure).  Keep
                    # the tombstone so it cannot arrive as a duplicate reply.
                    continue
                method = None
                request = {}
                synthetic = None
                if isinstance(response, dict) and isinstance(response.get("req"), str):
                    method = response["req"]
                if info is not None:
                    method = method or info["method"]
                    request = info["request"]
                    synthetic = info.get("synthetic")
                if isinstance(response, dict):
                    result = response.get("result")
                    errno = response.get("errno")
                    # The encrypted login response is the only upstream
                    # response whose reqid the bridge never saw (the inner
                    # request is encrypted), so an unknown reqid while a login
                    # is pending is the actual login verdict.  A response for a
                    # known forwarded request is never accepted as login proof,
                    # even if some concurrent request succeeded.
                    verdict = encrypted_login_verdict(response, key, info, auth)
                    if verdict == "succ":
                        auth.login_pending = False
                        auth.login_success()
                        auth.learn_identity(response)
                        self.log("authenticated upstream via encrypted login")
                    elif verdict == "fail":
                        auth.login_pending = False
                        auth.reset()
                        self.log(
                            "encrypted login failed upstream; synthesis disabled"
                        )
                    # A success without login evidence is not the login
                    # response; leave the pending flag set and forward it.
                    if result == "fail" and errno in AUTH_ERRNOS:
                        if auth.authenticated:
                            self.log(
                                f"session rejected upstream (errno={errno}); "
                                "synthetic replies disabled"
                            )
                        auth.reset()
                    elif result == "succ" and method and _is_login_method(method):
                        auth.login_success()
                        auth.learn_identity(response)
                        self.log(f"authenticated upstream via {method}")
                    elif result == "succ" and method in LOGOUT_METHODS:
                        auth.reset()
                        self.log("logout observed upstream; synthesis disabled")
                    elif result == "succ" and method in IDENTITY_METHODS:
                        # The visible identity response is the authoritative
                        # source for the uid/admin context used by storage
                        # providers.
                        auth.learn_identity(response)
                    if result == "fail":
                        self.log(
                            f"upstream fail {method} errno={errno} "
                            f"errmsg={response.get('errmsg', '')!r}"
                        )
                    if synthetic is not None:
                        # Deferred synthesis: the upstream's verdict decides
                        # whether the request was legitimate.  A wrong HMAC or
                        # a revoked session therefore always reaches the client
                        # as the genuine upstream failure, never as fabricated
                        # metadata.
                        decision = synthetic_release_verdict(
                            response, method, auth.authorized(),
                        )
                        if decision == "wait":
                            # Observable update without a verdict; the final
                            # result-bearing frame carries the decision.
                            suppress = True
                        elif decision == "send":
                            if not info.get("sent"):
                                for reply in synthetic:
                                    await self._send_text(
                                        client_writer, client_lock,
                                        dumps_rpc(reply),
                                    )
                                info["sent"] = True
                            suppress = True
                        else:
                            if result == "succ":
                                self.log(
                                    f"upstream authorized {method} but the "
                                    "connection is no longer authenticated"
                                )
                            suppress = False
                    elif method:
                        patched = self.registry.transform(
                            method, request, response, self.state,
                            context=auth.context(),
                        )
                        if patched is not None:
                            if patched.get("result") == "fail":
                                self.log(f"still failing after transform {method}")
                            payload = dumps_rpc(patched).encode("utf-8")
                if key is not None and isinstance(response, dict) and "result" in response:
                    if info is not None and info.get("synthetic") is not None:
                        info["done"] = True
                    else:
                        pending.pop(key, None)
            if not suppress:
                client_writer.write(encode_frame(opcode, payload, fin=True, mask=False))
                await client_writer.drain()
