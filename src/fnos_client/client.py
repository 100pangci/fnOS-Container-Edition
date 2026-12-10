# SPDX-License-Identifier: MPL-2.0
"""Reusable fnOS WebSocket login and JSON-RPC client.

The fnOS web UI authenticates in three steps, all over
``/websocket?type=main``:

1. ``util.crypto.getRSAPub`` (unsigned) returns the server's RSA public key
   and a per-connection ``si`` value.
2. ``user.login`` is wrapped in an ``encrypted`` envelope: a random
   32-character AES key is RSA-encrypted and the JSON payload is encrypted
   with AES-256-CBC.
3. The response carries a base64 ``secret``; later requests are prefixed with
   ``base64(HMAC-SHA256(json, base64_decode(secret)))``.

This module mirrors that flow so integration tests do not have to reimplement
it.  Credentials are never stored by the client; callers pass them in.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .crypto import (
    CryptoError,
    aes_cbc_decrypt,
    aes_cbc_encrypt,
    b64decode,
    b64encode,
    load_public_key,
    random_login_key,
    rsa_encrypt,
    sign_payload,
)

# fnOS encrypts the login response ``secret`` with the same AES key/IV that
# encrypted the login request.  The plaintext is the raw HMAC key; the web
# client stores ``base64(plaintext)`` as ``fnos-Secret`` and HMACs with
# ``base64_decode(secret)``.
from .ws import WebSocket, WebSocketError

DEFAULT_TIMEOUT = 30.0


class FnOSError(Exception):
    """Base class for protocol failures."""


class LoginError(FnOSError):
    def __init__(self, message: str, response: Optional[dict] = None):
        super().__init__(message)
        self.response = response or {}
        self.errno = self.response.get("errno")
        self.errmsg = self.response.get("errmsg") or message


class TwoFactorRequired(LoginError):
    """Raised when the account needs ``user.2fa.loginVerify``."""

    def __init__(self, response: dict):
        super().__init__("account requires two-factor verification", response)
        self.ticket = response.get("ticket") or response.get("accessToken") or ""


@dataclass
class LoginResult:
    user: str
    uid: Optional[int] = None
    admin: bool = False
    token: str = ""
    long_token: str = ""
    secret: str = ""
    machine_id: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    def summary(self) -> dict:
        """Sanitised view safe to print in test logs."""
        return {
            "user": self.user,
            "uid": self.uid,
            "admin": self.admin,
            "token": f"<{len(self.token)} chars>" if self.token else "",
            "long_token": f"<{len(self.long_token)} chars>" if self.long_token else "",
            "secret": "<set>" if self.secret else "",
            "machine_id": self.machine_id,
        }


def websocket_url(base_url: str) -> str:
    """Turn ``http(s)://host:port[/prefix]`` into the main fnOS socket URL."""
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https", "ws", "wss"):
        raise ValueError(f"unsupported URL scheme: {parts.scheme!r}")
    scheme = "wss" if parts.scheme in ("https", "wss") else "ws"
    path = parts.path.rstrip("/")
    if not path.endswith("/websocket"):
        path = (path or "") + "/websocket"
    return urllib.parse.urlunsplit((scheme, parts.netloc, path, "type=main", ""))


class FnOSClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:5666",
        *,
        insecure: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        origin: Optional[str] = None,
        cookie: Optional[str] = None,
    ) -> None:
        self.base_url = base_url
        self.insecure = insecure
        self.timeout = timeout
        self.origin = origin
        self.cookie = cookie
        self.ws: Optional[WebSocket] = None
        self.secret: Optional[str] = None
        self.token = ""
        self.si = ""
        self.back_id = "0000000000000000"
        self._counter = 0
        self._pending: Dict[str, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._last_notification: Optional[dict] = None
        self.notifications: list = []
        self._notification_event = asyncio.Event()

    # -- lifecycle ---------------------------------------------------------

    async def connect(self) -> "FnOSClient":
        headers = {}
        if self.origin:
            headers["Origin"] = self.origin
        if self.cookie:
            headers["Cookie"] = self.cookie
        self.ws = await WebSocket.connect(
            websocket_url(self.base_url),
            insecure=self.insecure,
            timeout=self.timeout,
            headers=headers,
        )
        self._reader_task = asyncio.create_task(self._reader_loop())
        return self

    async def __aenter__(self) -> "FnOSClient":
        return await self.connect()

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(FnOSError("connection closed"))
        self._pending.clear()
        if self.ws is not None:
            await self.ws.close()
            self.ws = None

    # -- protocol ----------------------------------------------------------

    def next_reqid(self) -> str:
        seconds = format(int(time.time()), "x")[-8:].rjust(8, "0")
        self._counter = (self._counter + 1) & 0xFFFF
        return f"{seconds}{self.back_id}{self._counter:04x}"

    async def _reader_loop(self) -> None:
        assert self.ws is not None
        try:
            while True:
                message = await self.ws.recv_message()
                if message is None:
                    break
                opcode, payload = message
                if opcode not in (0x1, 0x2):
                    continue
                try:
                    value = json.loads(payload.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                if isinstance(value.get("backId"), str):
                    self.back_id = value["backId"]
                reqid = value.get("reqid")
                key = str(reqid) if isinstance(reqid, (str, int)) and not isinstance(reqid, bool) else None
                if key is not None and key in self._pending:
                    future = self._pending.pop(key)
                    if not future.done():
                        future.set_result(value)
                    continue
                if value.get("res") == "pong":
                    continue
                self._last_notification = value
                self.notifications.append(value)
                del self.notifications[:-512]
                self._notification_event.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # surface transport errors to waiters
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(exc)
            self._pending.clear()

    async def _exchange(self, text: str, reqid: str, timeout: Optional[float]) -> dict:
        if self.ws is None:
            raise FnOSError("client is not connected")
        loop = asyncio.get_event_loop()
        future = loop.create_future()
        self._pending[reqid] = future
        try:
            await self.ws.send_text(text)
            return await asyncio.wait_for(future, timeout or self.timeout)
        except asyncio.TimeoutError as exc:
            raise FnOSError(f"request {reqid} timed out") from exc
        finally:
            self._pending.pop(reqid, None)

    async def request(
        self,
        req: str,
        params: Optional[dict] = None,
        *,
        signed: bool = True,
        timeout: Optional[float] = None,
    ) -> dict:
        reqid = self.next_reqid()
        payload = {"reqid": reqid, "req": req}
        if params:
            payload.update(params)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if signed and self.secret:
            text = sign_payload(text, self.secret)
        return await self._exchange(text, reqid, timeout)

    async def wait_notification(
        self,
        predicate,
        *,
        timeout: float = 30.0,
        start: int = 0,
    ):
        """Wait for a server-initiated message matching ``predicate``.

        ``start`` is an index into ``self.notifications``; pass the length
        captured before issuing the command so stale messages cannot match.
        Returns the matching dict, or ``None`` on timeout.
        """
        index = start
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            while index < len(self.notifications):
                value = self.notifications[index]
                index += 1
                if predicate(value):
                    return value
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                return None
            self._notification_event.clear()
            # Re-check after clear to close the set-before-wait race.
            if index < len(self.notifications):
                continue
            try:
                await asyncio.wait_for(self._notification_event.wait(), remaining)
            except asyncio.TimeoutError:
                return None

    # -- login -------------------------------------------------------------

    async def fetch_public_key(self) -> dict:
        response = await self.request("util.crypto.getRSAPub", signed=False)
        if response.get("result") not in (None, "succ"):
            raise LoginError("could not fetch RSA public key", response)
        si = response.get("si")
        if isinstance(si, str) and si:
            self.si = si
        else:
            si_response = await self.request("util.getSI", signed=False)
            if isinstance(si_response.get("si"), str):
                self.si = si_response["si"]
        if not isinstance(response.get("pub"), str) or not response["pub"]:
            raise LoginError("server did not return an RSA public key", response)
        return response

    async def login(
        self,
        user: str,
        password: str,
        *,
        device_name: str = "fnos-container-test",
        device_type: int = 1,
        stay: bool = True,
        did: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> LoginResult:
        if self.ws is None:
            await self.connect()
        pub_response = await self.fetch_public_key()
        try:
            n, e = load_public_key(pub_response["pub"])
        except CryptoError as exc:
            raise LoginError(f"invalid server public key: {exc}", pub_response) from exc

        key_string = random_login_key()
        key_bytes = key_string.encode("utf-8")
        iv = os.urandom(16)
        reqid = self.next_reqid()
        inner = {
            "reqid": reqid,
            "req": "user.login",
            "user": user,
            "password": password,
            "deviceName": device_name,
            "deviceType": device_type,
            "stay": stay,
            "did": did or self.device_id(),
            "si": self.si,
        }
        plaintext = json.dumps(inner, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        envelope = {
            "req": "encrypted",
            "iv": b64encode(iv),
            "rsa": b64encode(rsa_encrypt(key_bytes, n, e)),
            "aes": b64encode(aes_cbc_encrypt(key_bytes, iv, plaintext)),
        }
        response = await self._exchange(
            json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            reqid,
            timeout or 60.0,
        )
        decrypted = self._maybe_decrypt(response, key_bytes, iv)
        if decrypted.get("result") not in ("succ", None):
            raise LoginError(decrypted.get("errmsg") or "login failed", decrypted)
        if decrypted.get("ticket") and not decrypted.get("secret"):
            raise TwoFactorRequired(decrypted)
        secret = decrypted.get("secret")
        if not isinstance(secret, str) or not secret:
            raise LoginError("login response did not include a secret", decrypted)
        # Current fnOS builds return the HMAC key AES-encrypted with the
        # login envelope key/IV; the browser decrypts it and re-encodes the
        # raw bytes as base64 for ``fnos-Secret``.  Older builds return the
        # base64 key directly, so fall back when decryption does not apply.
        try:
            secret = b64encode(aes_cbc_decrypt(key_bytes, iv, b64decode(secret)))
        except (CryptoError, ValueError):
            pass
        try:
            secret_bytes = b64decode(secret)
        except Exception as exc:  # binascii.Error and friends
            raise LoginError(f"login secret is not valid base64: {exc}", decrypted) from exc
        self.secret = secret
        self.secret_bytes = secret_bytes
        self.token = decrypted.get("token") or ""
        return LoginResult(
            user=decrypted.get("user") or user,
            uid=decrypted.get("uid"),
            admin=bool(decrypted.get("admin")),
            token=self.token,
            long_token=decrypted.get("longToken") or "",
            secret=self.secret,
            machine_id=str(decrypted.get("machineId") or ""),
            raw=decrypted,
        )

    @staticmethod
    def device_id() -> str:
        return secrets.token_hex(8)

    @staticmethod
    def _maybe_decrypt(response: dict, key: bytes, iv: bytes) -> dict:
        encrypted = response.get("aes")
        if not isinstance(encrypted, str):
            return response
        try:
            plain = aes_cbc_decrypt(key, iv, b64decode(encrypted))
            inner = json.loads(plain.decode("utf-8"))
        except (CryptoError, ValueError, UnicodeDecodeError):
            return response
        if not isinstance(inner, dict):
            return response
        merged = dict(response)
        merged.pop("aes", None)
        merged.update(inner)
        return merged


async def login_and_call(
    base_url: str,
    user: str,
    password: str,
    calls: Optional[list] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """One-shot helper for integration tests.

    Returns ``{"login": summary, "results": {method: response}}``.
    """
    client = FnOSClient(base_url, insecure=kwargs.pop("insecure", False))
    results: Dict[str, Any] = {}
    try:
        await client.connect()
        login = await client.login(user, password, **kwargs)
        for item in calls or []:
            if isinstance(item, str):
                method, params = item, None
            else:
                method, params = item
            results[method] = await client.request(method, params)
        return {"login": login.summary(), "results": results}
    finally:
        await client.close()