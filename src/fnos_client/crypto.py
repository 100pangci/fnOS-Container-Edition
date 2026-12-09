# SPDX-License-Identifier: MPL-2.0
"""Pure-Python primitives for the fnOS login envelope.

fnOS' web front end protects the login request with two layers:

* a random 32-character key (``a-z0-9A-Z``) is encrypted with the server's
  RSA public key (PKCS#1 v1.5 by default, RSA-OAEP/SHA-256 when the envelope
  carries ``v: 1``);
* the JSON payload is encrypted with AES-256-CBC under that key and a random
  16-byte IV.

The same key/IV pair is reused to decrypt an optional ``aes`` response field.
Everything here is implemented with the standard library only so the login
test tool can run in a bare container or CI image without extra packages.

This module is test/automation code: it is not a hardened cryptographic
library.  Do not use it to protect data beyond the short-lived fnOS login
handshake.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Optional, Tuple

# ---------------------------------------------------------------------------
# DER / SubjectPublicKeyInfo parsing
# ---------------------------------------------------------------------------

_RSA_OID = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1


class CryptoError(ValueError):
    """Raised when a key or envelope cannot be parsed or constructed."""


def _read_tlv(data: bytes, offset: int) -> Tuple[int, bytes, int]:
    """Return ``(tag, value, next_offset)`` for one DER TLV."""
    if offset + 2 > len(data):
        raise CryptoError("truncated DER element")
    tag = data[offset]
    length = data[offset + 1]
    cursor = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or cursor + count > len(data):
            raise CryptoError("unsupported DER length")
        length = int.from_bytes(data[cursor:cursor + count], "big")
        cursor += count
    end = cursor + length
    if end > len(data):
        raise CryptoError("truncated DER value")
    return tag, data[cursor:end], end


def _expect(data: bytes, offset: int, tag: int) -> Tuple[bytes, int]:
    got, value, nxt = _read_tlv(data, offset)
    if got != tag:
        raise CryptoError(f"expected DER tag 0x{tag:02x}, got 0x{got:02x}")
    return value, nxt


def parse_rsa_public_key(der: bytes) -> Tuple[int, int]:
    """Parse a DER SubjectPublicKeyInfo and return ``(n, e)``."""
    spki, _ = _expect(der, 0, 0x30)
    algorithm, offset = _expect(spki, 0, 0x30)
    oid, _ = _expect(algorithm, 0, 0x06)
    if oid != _RSA_OID:
        raise CryptoError("public key is not RSA")
    bits, _ = _expect(spki, offset, 0x03)
    if not bits or bits[0] != 0:
        raise CryptoError("unsupported BIT STRING padding")
    rsa_key, _ = _expect(bits[1:], 0, 0x30)
    modulus, offset = _expect(rsa_key, 0, 0x02)
    exponent, _ = _expect(rsa_key, offset, 0x02)
    n = int.from_bytes(modulus, "big")
    e = int.from_bytes(exponent, "big")
    if n <= 0 or e <= 0:
        raise CryptoError("invalid RSA public key")
    return n, e


def load_public_key(pem_or_der: str, *, is_pem: bool = True) -> Tuple[int, int]:
    """Load a public key from PEM text (default) or base64 DER text."""
    if isinstance(pem_or_der, bytes):
        return parse_rsa_public_key(pem_or_der)
    text = pem_or_der
    if is_pem:
        text = (
            text.replace("-----BEGIN PUBLIC KEY-----", "")
            .replace("-----END PUBLIC KEY-----", "")
        )
    text = "".join(text.split())
    try:
        der = base64.b64decode(text, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise CryptoError("public key is not valid base64") from exc
    return parse_rsa_public_key(der)


# ---------------------------------------------------------------------------
# RSA encryption
# ---------------------------------------------------------------------------


def _mgf1(seed: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    return bytes(out[:length])


def rsa_encrypt_pkcs1_v15(message: bytes, n: int, e: int) -> bytes:
    """RSAES-PKCS1-v1_5 encryption with a random non-zero padding string."""
    k = (n.bit_length() + 7) // 8
    if len(message) > k - 11:
        raise CryptoError("message too long for RSA PKCS#1 v1.5")
    ps_len = k - len(message) - 3
    ps = bytearray()
    while len(ps) < ps_len:
        byte = secrets.token_bytes(1)
        if byte != b"\x00":
            ps += byte
    encoded = b"\x00\x02" + bytes(ps) + b"\x00" + message
    m = int.from_bytes(encoded, "big")
    c = pow(m, e, n)
    return c.to_bytes(k, "big")


def rsa_encrypt_oaep_sha256(message: bytes, n: int, e: int, label: bytes = b"") -> bytes:
    """RSAES-OAEP encryption using SHA-256 and MGF1-SHA-256."""
    k = (n.bit_length() + 7) // 8
    h_len = hashlib.sha256().digest_size
    if len(message) > k - 2 * h_len - 2:
        raise CryptoError("message too long for RSA-OAEP")
    l_hash = hashlib.sha256(label).digest()
    ps = b"\x00" * (k - len(message) - 2 * h_len - 2)
    db = l_hash + ps + b"\x01" + message
    seed = secrets.token_bytes(h_len)
    db_mask = _mgf1(seed, k - h_len - 1)
    masked_db = bytes(a ^ b for a, b in zip(db, db_mask))
    seed_mask = _mgf1(masked_db, h_len)
    masked_seed = bytes(a ^ b for a, b in zip(seed, seed_mask))
    encoded = b"\x00" + masked_seed + masked_db
    m = int.from_bytes(encoded, "big")
    if m >= n:
        raise CryptoError("OAEP encoding out of range")
    return pow(m, e, n).to_bytes(k, "big")


def rsa_encrypt(message: bytes, n: int, e: int, *, oaep: bool = False) -> bytes:
    if oaep:
        return rsa_encrypt_oaep_sha256(message, n, e)
    return rsa_encrypt_pkcs1_v15(message, n, e)


def random_login_key() -> str:
    """Return the 32-character key fnOS generates with ``yWe(32)``."""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(secrets.choice(alphabet) for _ in range(32))


# ---------------------------------------------------------------------------
# AES (encryption and decryption are both needed for tests/response handling)
# ---------------------------------------------------------------------------

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    a <<= 1
    if a & 0x100:
        a ^= 0x11B
    return a & 0xFF


def _mul(a: int, b: int) -> int:
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = _xtime(a)
        b >>= 1
    return result


def _expand_key(key: bytes) -> Tuple[list, int]:
    if len(key) not in (16, 24, 32):
        raise CryptoError("AES key must be 16, 24 or 32 bytes")
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (rounds + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[x] for x in temp]
            temp[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[x] for x in temp]
        words.append([a ^ b for a, b in zip(words[i - nk], temp)])
    schedule = []
    for r in range(rounds + 1):
        block = []
        for w in words[4 * r:4 * r + 4]:
            block.extend(w)
        schedule.append(block)
    return schedule, rounds


def _add_round_key(state, round_key) -> None:
    for i in range(16):
        state[i] ^= round_key[i]


def _sub_bytes(state, box) -> None:
    for i in range(16):
        state[i] = box[state[i]]


def _shift_rows(state) -> None:
    # state is column-major: state[4*c + r]
    for r in range(1, 4):
        row = [state[4 * c + r] for c in range(4)]
        row = row[r:] + row[:r]
        for c in range(4):
            state[4 * c + r] = row[c]


def _inv_shift_rows(state) -> None:
    for r in range(1, 4):
        row = [state[4 * c + r] for c in range(4)]
        row = row[-r:] + row[:-r]
        for c in range(4):
            state[4 * c + r] = row[c]


def _mix_columns(state) -> None:
    for c in range(4):
        a = state[4 * c:4 * c + 4]
        state[4 * c + 0] = _mul(a[0], 2) ^ _mul(a[1], 3) ^ a[2] ^ a[3]
        state[4 * c + 1] = a[0] ^ _mul(a[1], 2) ^ _mul(a[2], 3) ^ a[3]
        state[4 * c + 2] = a[0] ^ a[1] ^ _mul(a[2], 2) ^ _mul(a[3], 3)
        state[4 * c + 3] = _mul(a[0], 3) ^ a[1] ^ a[2] ^ _mul(a[3], 2)


def _inv_mix_columns(state) -> None:
    for c in range(4):
        a = state[4 * c:4 * c + 4]
        state[4 * c + 0] = _mul(a[0], 14) ^ _mul(a[1], 11) ^ _mul(a[2], 13) ^ _mul(a[3], 9)
        state[4 * c + 1] = _mul(a[0], 9) ^ _mul(a[1], 14) ^ _mul(a[2], 11) ^ _mul(a[3], 13)
        state[4 * c + 2] = _mul(a[0], 13) ^ _mul(a[1], 9) ^ _mul(a[2], 14) ^ _mul(a[3], 11)
        state[4 * c + 3] = _mul(a[0], 11) ^ _mul(a[1], 13) ^ _mul(a[2], 9) ^ _mul(a[3], 14)


def aes_encrypt_block(block: bytes, schedule, rounds: int) -> bytes:
    state = list(block)
    _add_round_key(state, schedule[0])
    for r in range(1, rounds):
        _sub_bytes(state, _SBOX)
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, schedule[r])
    _sub_bytes(state, _SBOX)
    _shift_rows(state)
    _add_round_key(state, schedule[rounds])
    return bytes(state)


def aes_decrypt_block(block: bytes, schedule, rounds: int) -> bytes:
    state = list(block)
    _add_round_key(state, schedule[rounds])
    for r in range(rounds - 1, 0, -1):
        _inv_shift_rows(state)
        _sub_bytes(state, _INV_SBOX)
        _add_round_key(state, schedule[r])
        _inv_mix_columns(state)
    _inv_shift_rows(state)
    _sub_bytes(state, _INV_SBOX)
    _add_round_key(state, schedule[0])
    return bytes(state)


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise CryptoError("invalid AES-CBC ciphertext length")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise CryptoError("invalid PKCS#7 padding")
    return data[:-pad]


def aes_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    if len(iv) != 16:
        raise CryptoError("AES-CBC IV must be 16 bytes")
    schedule, rounds = _expand_key(key)
    out = bytearray()
    previous = iv
    padded = _pkcs7_pad(plaintext)
    for offset in range(0, len(padded), 16):
        block = bytes(a ^ b for a, b in zip(padded[offset:offset + 16], previous))
        previous = aes_encrypt_block(block, schedule, rounds)
        out += previous
    return bytes(out)


def aes_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    if len(iv) != 16 or len(ciphertext) % 16:
        raise CryptoError("invalid AES-CBC input")
    schedule, rounds = _expand_key(key)
    out = bytearray()
    previous = iv
    for offset in range(0, len(ciphertext), 16):
        block = ciphertext[offset:offset + 16]
        plain = aes_decrypt_block(block, schedule, rounds)
        out += bytes(a ^ b for a, b in zip(plain, previous))
        previous = block
    return _pkcs7_unpad(bytes(out))


# ---------------------------------------------------------------------------
# Envelope helpers
# ---------------------------------------------------------------------------


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise CryptoError("invalid base64") from exc


def hmac_sha256_b64(payload: str, secret_b64: str) -> str:
    """HMAC-SHA256 over the JSON string, keyed by the base64-decoded secret."""
    digest = hmac.new(b64decode(secret_b64), payload.encode("utf-8"), hashlib.sha256).digest()
    return b64encode(digest)


def sign_payload(payload: str, secret_b64: Optional[str]) -> str:
    if not secret_b64:
        return payload
    return hmac_sha256_b64(payload, secret_b64) + payload