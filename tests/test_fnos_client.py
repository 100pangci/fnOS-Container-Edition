# SPDX-License-Identifier: MPL-2.0
"""Tests for the standardised fnOS login client.

The suite runs without an fnOS installation: a mock WebSocket server performs
the server half of the real handshake (RSA public key, encrypted login
envelope, HMAC-signed requests).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_bridge.protocol import encode_frame, read_frame  # noqa: E402
from fnos_client.client import (  # noqa: E402
    FnOSClient,
    LoginError,
    websocket_url,
)
from fnos_client.crypto import (  # noqa: E402
    CryptoError,
    aes_cbc_decrypt,
    aes_cbc_encrypt,
    b64decode,
    b64encode,
    load_public_key,
    rsa_encrypt,
    sign_payload,
)
from fnos_client.ws import WS_GUID  # noqa: E402


# ---------------------------------------------------------------------------
# Small RSA key generation for the mock server (test-only, not production)
# ---------------------------------------------------------------------------


def _is_probable_prime(n: int, rounds: int = 24) -> bool:
    if n < 2:
        return False
    small = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)
    for p in small:
        if n % p == 0:
            return n == p
    d = n - 1
    s = 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(bits: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if candidate % 65537 == 0:
            continue
        if _is_probable_prime(candidate):
            return candidate


def generate_rsa(bits: int = 1024):
    e = 65537
    while True:
        p = _gen_prime(bits // 2)
        q = _gen_prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e == 0:
            continue
        n = p * q
        d = pow(e, -1, phi)
        return n, e, d


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    body = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _der(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def _der_int(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der(0x02, raw)


def public_key_pem(n: int, e: int) -> str:
    rsa_key = _der(0x30, _der_int(n) + _der_int(e))
    spki = _der(
        0x30,
        _der(0x30, _der(0x06, bytes.fromhex("2a864886f70d010101")) + _der(0x05, b""))
        + _der(0x03, b"\x00" + rsa_key),
    )
    body = base64.b64encode(spki).decode("ascii")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----"


def rsa_pkcs1_v15_decrypt(ciphertext: bytes, n: int, d: int) -> bytes:
    k = (n.bit_length() + 7) // 8
    message = pow(int.from_bytes(ciphertext, "big"), d, n).to_bytes(k, "big")
    if message[0] != 0 or message[1] != 2:
        raise ValueError("bad PKCS#1 v1.5 block")
    separator = message.find(b"\x00", 2)
    if separator < 0:
        raise ValueError("missing PKCS#1 v1.5 separator")
    return message[separator + 1:]


# ---------------------------------------------------------------------------
# Crypto unit tests
# ---------------------------------------------------------------------------


class CryptoTests(unittest.TestCase):
    def test_aes_128_known_vector(self):
        from fnos_client import crypto

        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plain = bytes.fromhex("00112233445566778899aabbccddeeff")
        schedule, rounds = crypto._expand_key(key)
        self.assertEqual(
            crypto.aes_encrypt_block(plain, schedule, rounds).hex(),
            "69c4e0d86a7b0430d8cdb78070b4c55a",
        )

    def test_aes_256_cbc_known_vector(self):
        key = bytes.fromhex(
            "603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4"
        )
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        plain = bytes.fromhex(
            "6bc1bee22e409f96e93d7e117393172a"
            "ae2d8a571e03ac9c9eb76fac45af8e51"
            "30c81c46a35ce411e5fbc1191a0a52ef"
            "f69f2445df4f9b17ad2b417be66c3710"
        )
        ciphertext = aes_cbc_encrypt(key, iv, plain)
        self.assertEqual(
            ciphertext[:64].hex(),
            "f58c4c04d6e5f1ba779eabfb5f7bfbd6"
            "9cfc4e967edb808d679f777bc6702c7d"
            "39f23369a9d9bacfa530e26304231461"
            "b2eb05e2c39be9fcda6c19078c6a9d1b",
        )
        self.assertEqual(aes_cbc_decrypt(key, iv, ciphertext), plain)

    def test_rsa_roundtrip_and_der_parsing(self):
        n, e, d = generate_rsa()
        pem = public_key_pem(n, e)
        parsed_n, parsed_e = load_public_key(pem)
        self.assertEqual((parsed_n, parsed_e), (n, e))
        message = b"0123456789abcdefghijklmnopqrstuv"
        ciphertext = rsa_encrypt(message, n, e)
        self.assertEqual(rsa_pkcs1_v15_decrypt(ciphertext, n, d), message)

    def test_rsa_oaep_roundtrip_shape(self):
        n, e, d = generate_rsa()
        message = b"oaep-test-payload"
        ciphertext = rsa_encrypt(message, n, e, oaep=True)
        k = (n.bit_length() + 7) // 8
        encoded = pow(int.from_bytes(ciphertext, "big"), d, n).to_bytes(k, "big")
        self.assertEqual(encoded[0], 0)
        hash_len = hashlib.sha256().digest_size
        seed_mask = encoded[1:1 + hash_len]
        db_mask = encoded[1 + hash_len:]
        # Recover the seed and database masks to validate the OAEP structure.
        from fnos_client.crypto import _mgf1

        seed = bytes(a ^ b for a, b in zip(seed_mask, _mgf1(db_mask, hash_len)))
        db = bytes(a ^ b for a, b in zip(db_mask, _mgf1(seed, len(db_mask))))
        self.assertEqual(db[:hash_len], hashlib.sha256(b"").digest())
        self.assertEqual(db[-len(message):], message)

    def test_hmac_signature_matches_js_construction(self):
        secret = b64encode(b"server-issued-secret")
        payload = '{"reqid":"1","req":"stor.listStor"}'
        expected = base64.b64encode(
            hmac.new(b"server-issued-secret", payload.encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(sign_payload(payload, secret), expected + payload)

    def test_websocket_url_from_http_and_prefix(self):
        self.assertEqual(
            websocket_url("http://127.0.0.1:5666"),
            "ws://127.0.0.1:5666/websocket?type=main",
        )
        self.assertEqual(
            websocket_url("https://nas.example/trim"),
            "wss://nas.example/trim/websocket?type=main",
        )


# ---------------------------------------------------------------------------
# Mock fnOS server
# ---------------------------------------------------------------------------


class MockFnOSServer:
    def __init__(self, n: int, e: int, d: int, expected_user="tester", expected_password="s3cret"):
        self.n = n
        self.e = e
        self.d = d
        self.pem = public_key_pem(n, e)
        self.expected_user = expected_user
        self.expected_password = expected_password
        self.secret = b64encode(b"mock-session-secret")
        self.server = None
        self.requests = []

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def handle(self, reader, writer):
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            headers = {}
            for line in raw.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            key = headers.get("sec-websocket-key", "")
            accept = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode()).digest()
            ).decode()
            writer.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            while True:
                frame = await read_frame(reader)
                if frame is None:
                    break
                if frame.is_control:
                    continue
                reply = self.dispatch(frame.payload.decode("utf-8"))
                if reply is not None:
                    writer.write(encode_frame(0x1, json.dumps(reply).encode(), mask=False))
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def dispatch(self, text: str):
        if text.startswith("{"):
            request = json.loads(text)
            reqid = request.get("reqid")
            if request.get("req") == "util.crypto.getRSAPub":
                return {"reqid": reqid, "result": "succ", "pub": self.pem, "si": "si-test"}
            if request.get("req") == "encrypted":
                return self.handle_login(request)
            return {"reqid": reqid, "result": "fail", "errno": 1, "errmsg": "unsigned"}
        # Signed request: 44-character base64 HMAC prefix.
        signature, payload = text[:44], text[44:]
        expected = base64.b64encode(
            hmac.new(b64decode(self.secret), payload.encode(), hashlib.sha256).digest()
        ).decode()
        if not hmac.compare_digest(signature, expected):
            return {"result": "fail", "errno": 401, "errmsg": "bad signature"}
        request = json.loads(payload)
        self.requests.append(request["req"])
        return {"reqid": request["reqid"], "result": "succ", "data": {"echo": request["req"]}}

    def handle_login(self, envelope):
        key_string = rsa_pkcs1_v15_decrypt(b64decode(envelope["rsa"]), self.n, self.d)
        iv = b64decode(envelope["iv"])
        plain = aes_cbc_decrypt(key_string, iv, b64decode(envelope["aes"]))
        login = json.loads(plain.decode("utf-8"))
        if login.get("user") != self.expected_user or login.get("password") != self.expected_password:
            return {
                "reqid": login.get("reqid"),
                "result": "fail",
                "errno": 131075,
                "errmsg": "password error",
            }
        if login.get("si") != "si-test":
            return {"reqid": login.get("reqid"), "result": "fail", "errno": 400, "errmsg": "bad si"}
        return {
            "reqid": login.get("reqid"),
            "result": "succ",
            "token": "token-value",
            "secret": b64encode(aes_cbc_encrypt(key_string, iv, b64decode(self.secret))),
            "longToken": "long-token-value",
            "machineId": "machine-1",
            "uid": 1000,
            "admin": True,
        }


class LoginFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.n, self.e, self.d = generate_rsa()
        self.server = MockFnOSServer(self.n, self.e, self.d)
        self.port = await self.server.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self):
        await self.server.stop()

    async def test_login_and_signed_rpc(self):
        client = FnOSClient(self.base_url)
        try:
            await client.connect()
            result = await client.login("tester", "s3cret")
            self.assertTrue(result.admin)
            self.assertEqual(result.uid, 1000)
            self.assertEqual(result.token, "token-value")
            self.assertEqual(result.long_token, "long-token-value")
            self.assertTrue(result.secret)
            response = await client.request("stor.listStor")
            self.assertEqual(response["result"], "succ")
            self.assertEqual(response["data"]["echo"], "stor.listStor")
            self.assertEqual(self.server.requests, ["stor.listStor"])
        finally:
            await client.close()

    async def test_wrong_password_reports_server_error(self):
        client = FnOSClient(self.base_url)
        try:
            await client.connect()
            with self.assertRaises(LoginError) as caught:
                await client.login("tester", "wrong")
            self.assertEqual(caught.exception.errno, 131075)
        finally:
            await client.close()

    async def test_probe_returns_public_key_without_login(self):
        client = FnOSClient(self.base_url)
        try:
            await client.connect()
            response = await client.fetch_public_key()
            self.assertEqual(response["si"], "si-test")
            self.assertIn("BEGIN PUBLIC KEY", response["pub"])
            self.assertEqual(client.secret, None)
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()